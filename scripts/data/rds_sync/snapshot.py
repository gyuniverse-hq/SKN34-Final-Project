"""Phase 1 snapshot entrypoints reusing the reviewed read-only manifest collector.

Local capture uses only the official local target. AWS generation does not call
AWS or Kubernetes; it writes a new, read-only Job definition for manual review.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# The previously validated collector is checked in next to this entrypoint.
COLLECTOR = ROOT / "db_cutover_manifest.py"
ECR_IMAGE = re.compile(
    r"027099020675\.dkr\.ecr\.ap-northeast-2\.amazonaws\.com/vishue-api@sha256:[0-9a-f]{64}\Z"
)
JOB_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,47}[a-z0-9])?\Z")
RDS_HOST = "vishue-postgres.cpkmaq4eqdte.ap-northeast-2.rds.amazonaws.com"
RUNNER = """import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

uri = urlsplit(os.environ["DATABASE_URL"])
expected_host = os.environ["EXPECTED_RDS_HOST"]
if uri.hostname != expected_host or unquote(uri.path.lstrip("/")) != "vishue":
    raise SystemExit("Unexpected deployed database target; aborted")
if (
    uri.scheme not in {"postgresql", "postgresql+asyncpg", "postgres"}
    or not uri.username or not uri.password
):
    raise SystemExit("Unexpected database secret format; aborted")
env = {**os.environ, "PGPASSWORD": unquote(uri.password)}
env.pop("DATABASE_URL", None)
subprocess.run([
    sys.executable, "/job/db_cutover_manifest.py", "capture",
    "--host", expected_host, "--port", str(uri.port or 5432), "--database", "vishue",
    "--user", unquote(uri.username), "--sslmode", "verify-full",
    "--ssl-ca", "/job/rds-ca.pem", "--output", "/tmp/rds-manifest.json",
], env=env, check=True)
print("CUTOVER_MANIFEST_JSON_BEGIN", flush=True)
print(Path("/tmp/rds-manifest.json").read_text(encoding="utf-8"), end="", flush=True)
print("CUTOVER_MANIFEST_JSON_END", flush=True)
"""


def build_job(name, image, ca, collector):
    if not JOB_NAME.fullmatch(name) or not ECR_IMAGE.fullmatch(image):
        raise ValueError("Expected unique short Job name and exact VISHUE API ECR digest")
    if (
        "-----BEGIN CERTIFICATE-----" not in ca
        or "-----END CERTIFICATE-----" not in ca
        or "PRIVATE KEY" in ca
    ):
        raise ValueError("Expected public RDS certificate PEM only")
    if "default_transaction_read_only" not in collector or "readonly=True" not in collector:
        raise ValueError("Expected reviewed read-only manifest collector")
    files = {"db_cutover_manifest.py": collector, "rds-ca.pem": ca, "run.py": RUNNER}
    if sum(len(v.encode()) for v in files.values()) >= 262144:
        raise ValueError("Snapshot ConfigMap unexpectedly large")
    cm_name = name + "-files"
    cm = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": cm_name, "namespace": "vishue"},
        "immutable": True,
        "data": files,
    }
    container = {
        "name": "verify",
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["/app/.venv/bin/python", "/job/run.py"],
        "env": [
            {"name": "EXPECTED_RDS_HOST", "value": RDS_HOST},
            {
                "name": "DATABASE_URL",
                "valueFrom": {"secretKeyRef": {"name": "vishue-api", "key": "DATABASE_URL"}},
            },
        ],
        "resources": {
            "requests": {"cpu": "100m", "memory": "128Mi"},
            "limits": {"cpu": "500m", "memory": "512Mi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "runAsNonRoot": True,
            "runAsUser": 10001,
        },
        "volumeMounts": [{"name": "job-files", "mountPath": "/job", "readOnly": True}],
    }
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": "vishue"},
        "spec": {
            "activeDeadlineSeconds": 3600,
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": 86400,
            "template": {
                "spec": {
                    "automountServiceAccountToken": False,
                    "restartPolicy": "Never",
                    "containers": [container],
                    "volumes": [{"name": "job-files", "configMap": {"name": cm_name}}],
                }
            },
        },
    }
    return {"apiVersion": "v1", "kind": "List", "items": [cm, job]}


def load_collector():
    if not COLLECTOR.is_file():
        raise FileNotFoundError("Reviewed db_cutover_manifest.py is required")
    sys.path.insert(0, str(COLLECTOR.parent))
    import db_cutover_manifest

    return db_cutover_manifest


def main():
    p = argparse.ArgumentParser(description=__doc__)
    s = p.add_subparsers(dest="command", required=True)
    local = s.add_parser("local")
    local.add_argument("--output", type=Path, required=True)
    aws = s.add_parser("aws-job")
    aws.add_argument("--name", required=True)
    aws.add_argument("--image", required=True)
    cert = aws.add_mutually_exclusive_group(required=True)
    cert.add_argument("--rds-ca", type=Path)
    cert.add_argument(
        "--ca-template",
        type=Path,
        help="Read only the public rds-ca.pem entry from a previously verified Job manifest",
    )
    aws.add_argument("--output", type=Path, required=True)
    extract = s.add_parser("extract")
    extract.add_argument("--log", type=Path, required=True)
    extract.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    if a.command == "local":
        mod = load_collector()
        asyncio.run(
            mod.capture(
                argparse.Namespace(
                    host="127.0.0.1",
                    port=15432,
                    database="vishue_db",
                    user="vishue",
                    schema=None,
                    sslmode="disable",
                    ssl_ca=None,
                    timeout=600,
                    output=a.output,
                )
            )
        )
        return 0
    if a.command == "extract":
        return load_collector().extract(a)
    if a.rds_ca:
        ca = a.rds_ca.read_text(encoding="utf-8-sig")
    else:
        ca = json.loads(a.ca_template.read_text(encoding="utf-8-sig"))["items"][0]["data"][
            "rds-ca.pem"
        ]
    result = build_job(a.name, a.image, ca, COLLECTOR.read_text(encoding="utf-8"))
    with a.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print("Prepared read-only AWS Job locally; no AWS actions:", a.output)
    print(
        "Review the generated Job and set KCTL/KUBE to the authorized "
        "VISHUE kubectl/kubeconfig first."
    )
    command = '"%KCTL%" --kubeconfig "%KUBE%" --context vishue-shared'
    print(f'{command} create -f "{a.output}"')
    print(f"{command} wait --for=condition=complete job/{a.name} -n vishue --timeout=1800s")
    print(f"{command} logs job/{a.name} -n vishue")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
