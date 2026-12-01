"""One-command local -> AWS data sync: ``plan``, ``preview``, ``apply``.

Run from backend/api (Windows CMD):

    uv run --group data python ../../scripts/data/rds_sync/sync.py plan
    uv run --group data python ../../scripts/data/rds_sync/sync.py preview
    uv run --group data python ../../scripts/data/rds_sync/sync.py apply

Each command chains the reviewed steps of this folder and runs the read-only / preview /
apply Jobs itself (create, wait, save log, extract, delete its own ConfigMap). People decide
at two points only: they read the plan before ``preview``, and ``apply`` asks them to type a
confirmation before it creates the RDS snapshot and commits. Every file of a round is kept
in one folder (``<workdir>/rds-sync-runs/<run id>``) with timings in ``run.json``.

The local DB password is asked once per command and only kept in this process.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from compare_manifests import compare, load, require
from db_cutover_manifest import capture as capture_manifest
from db_cutover_manifest import extract as extract_manifest
from production import (
    CONFIRM_APPLY,
    build_target_job,
    export_local,
    extract_proof,
    plan_admin_conflicts,
    validate_preview_proof,
)
from row_inventory import build_row_job, extract_inventory
from row_inventory import capture as capture_rows
from row_plan import POLICY, build_plan, make_scope, validate_inventory, write_json
from snapshot import COLLECTOR, ECR_IMAGE, build_job

NAMESPACE = "vishue"
DB_INSTANCE = "vishue-postgres"
REGION = "ap-northeast-2"
PROFILE = "vishue-shared"
CONTEXT = "vishue-shared"
POLL_SECONDS = 5
JOB_TIMEOUT = 1800
SNAPSHOT_PREFIX = "vishue-before-sync-"
SNAPSHOT_KEEP_HOURS = 72
HOME = Path(os.environ.get("USERPROFILE") or Path.home())


class Round:
    """One sync round: its folder, recorded steps and timings."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.state_path = folder / "run.json"
        self.state = (
            json.loads(self.state_path.read_text(encoding="utf-8"))
            if self.state_path.exists()
            else {"run_id": folder.name, "steps": []}
        )

    def path(self, name):
        return self.folder / name

    def job_name(self, kind):
        return f"vishue-sync-{kind}-{self.state['run_id']}"

    def record(self, step, seconds, **extra):
        self.state["steps"].append({"step": step, "seconds": round(seconds, 1), **extra})
        self.save()
        print(f"  [ok] {step} ({seconds:.0f}s)")

    def save(self):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)


class Cluster:
    def __init__(self, a):
        self.kubectl = [
            str(a.kubectl),
            "--kubeconfig",
            str(a.kubeconfig),
            "--context",
            CONTEXT,
            "-n",
            NAMESPACE,
        ]

    def run(self, *args, capture=True):
        done = subprocess.run(
            [*self.kubectl, *args], capture_output=capture, text=True, encoding="utf-8"
        )
        require(done.returncode == 0, f"kubectl {args[0]} failed: {(done.stderr or '')[:400]}")
        return done.stdout

    def api_image(self):
        pods = json.loads(self.run("get", "pods", "-o", "json"))["items"]
        digests = {
            s.get("imageID", "")
            for p in pods
            if p["metadata"]["name"].startswith("vishue-api-")
            and p.get("status", {}).get("phase") == "Running"
            for s in p["status"].get("containerStatuses", [])
        }
        require(len(digests) == 1, f"Expected one running API image digest, found {digests}")
        image = digests.pop()
        require(ECR_IMAGE.fullmatch(image), f"Unexpected API image reference: {image}")
        return image

    def run_job(self, definition_path: Path, name: str, log_path: Path):
        """Create, wait until success or failure, save logs, remove this Job's ConfigMap."""
        self.run("create", "-f", str(definition_path))
        deadline = time.monotonic() + JOB_TIMEOUT
        status = {}
        try:
            while time.monotonic() < deadline:
                status = json.loads(self.run("get", "job", name, "-o", "json"))["status"]
                if status.get("succeeded") or status.get("failed"):
                    break
                time.sleep(POLL_SECONDS)
            log = subprocess.run(
                [*self.kubectl, "logs", f"job/{name}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            log_path.write_text(log.stdout or "", encoding="utf-8")
            require(
                status.get("succeeded"),
                f"Job {name} did not succeed; see {log_path.name}"
                f" ({(log.stdout or log.stderr or '').strip()[-400:]})",
            )
        finally:
            subprocess.run(
                [*self.kubectl, "delete", "configmap", f"{name}-files", "--ignore-not-found"],
                capture_output=True,
                text=True,
            )


def ca_text(a):
    template = load(a.ca_template)
    return template["items"][0]["data"]["rds-ca.pem"]


def latest_round(workdir: Path) -> Round:
    runs = sorted((workdir / "rds-sync-runs").glob("*/run.json"))
    require(runs, "No sync round found; run 'plan' first")
    return Round(runs[-1].parent)


def ask_password():
    if not os.environ.get("PGPASSWORD"):
        os.environ["PGPASSWORD"] = getpass.getpass("Local PostgreSQL password: ")


def local_manifest(path: Path):
    asyncio.run(
        capture_manifest(
            argparse.Namespace(
                host="127.0.0.1",
                port=15432,
                database="vishue_db",
                user="vishue",
                schema=None,
                sslmode="disable",
                ssl_ca=None,
                timeout=600,
                output=path,
            )
        )
    )
    return load(path)


def aws_manifest(r: Round, cluster: Cluster, image, ca, tag):
    name = r.job_name(f"{tag}-aws")
    job_path = r.path(f"{tag}-aws-job.json")
    write_json(job_path, build_job(name, image, ca, COLLECTOR.read_text(encoding="utf-8")))
    cluster.run_job(job_path, name, r.path(f"{tag}-aws.log"))
    extract_manifest(
        SimpleNamespace(log=r.path(f"{tag}-aws.log"), output=r.path(f"{tag}-aws.json"))
    )
    return load(r.path(f"{tag}-aws.json"))


def summarize_plan(plan):
    lines = []
    for table, meta in plan["tables"].items():
        cols = sorted({c for e in meta["update_candidates"] for c in e["changed_columns"]})
        lines.append(
            f"  {table}: INSERT {len(meta['insert_candidates'])}, "
            f"UPDATE {len(meta['update_candidates'])}"
            + (f" (columns: {', '.join(cols)})" if cols else "")
        )
    return lines


def cmd_plan(a, cluster):
    started = datetime.now()
    r = Round(a.workdir / "rds-sync-runs" / started.strftime("%Y%m%d-%H%M%S"))
    r.folder.mkdir(parents=True, exist_ok=False)
    policy = load(POLICY)
    ask_password()
    r.state["snapshot_cleanup"] = cleanup_snapshots()
    total = time.perf_counter()
    t = time.perf_counter()
    image = cluster.api_image()
    r.state.update(image=image, started_at=started.isoformat(timespec="seconds"))
    r.record("API image digest", time.perf_counter() - t, image=image.rsplit("@", 1)[1][:19])
    ca = ca_text(a)

    t = time.perf_counter()
    local = local_manifest(r.path("plan-local.json"))
    r.record("local fingerprint", time.perf_counter() - t)
    t = time.perf_counter()
    aws = aws_manifest(r, cluster, image, ca, "plan")
    r.record("AWS fingerprint Job", time.perf_counter() - t)

    t = time.perf_counter()
    comparison = compare(local, aws, policy)
    write_json(r.path("plan-comparison.json"), comparison)
    scope = make_scope(local, aws, policy)
    write_json(r.path("plan-scope.json"), scope)
    r.record("compare + scope", time.perf_counter() - t, status=scope["status"])
    if scope["status"] != "READY_FOR_ROW_INVENTORY":
        r.state["result"] = scope["status"]
        r.save()
        print(f"\nResult: {scope['status']}")
        if scope["status"] == "NO_DATA_CHANGES":
            print("Common data already matches AWS; nothing to apply.")
        for b in scope["blockers"]:
            print("  BLOCKER:", b)
        print(f"Total {time.perf_counter() - total:.0f}s; files in {r.folder}")
        return 0 if scope["status"] == "NO_DATA_CHANGES" else 2

    t = time.perf_counter()
    local_inv = asyncio.run(capture_rows(scope, policy, "local"))
    write_json(r.path("plan-local-rows.json"), local_inv)
    r.record("local row digests", time.perf_counter() - t)
    t = time.perf_counter()
    name = r.job_name("rows-aws")
    write_json(r.path("plan-rows-aws-job.json"), build_row_job(name, image, ca, scope, policy))
    cluster.run_job(r.path("plan-rows-aws-job.json"), name, r.path("plan-rows-aws.log"))
    aws_inv = extract_inventory(r.path("plan-rows-aws.log").read_text(encoding="utf-8-sig"))
    validate_inventory(aws_inv, scope, policy, "aws")
    write_json(r.path("plan-aws-rows.json"), aws_inv)
    r.record("AWS row digest Job", time.perf_counter() - t)

    t = time.perf_counter()
    plan = build_plan(scope, policy, local_inv, aws_inv)
    write_json(r.path("plan.json"), plan)
    r.record("change plan", time.perf_counter() - t, status=plan["status"], counts=plan["counts"])
    r.state["result"] = plan["status"]
    r.state["plan_seconds"] = round(time.perf_counter() - total, 1)
    r.save()
    print(f"\nPlan {plan['status']}: {plan['counts']}")
    print("\n".join(summarize_plan(plan)))
    for b in plan.get("blockers", []):
        print("  BLOCKER:", b)
    print(f"Total {time.perf_counter() - total:.0f}s; round {r.state['run_id']} in {r.folder}")
    if plan["status"] != "REVIEW_REQUIRED":
        return 2
    conflicts = plan_admin_conflicts(plan)
    if conflicts:
        r.state["result"] = "ADMIN_VALUE_CONFLICT"
        r.save()
        print("  BLOCKER: admin console values differ:", ", ".join(conflicts))
        print("  AWS holds the admin's choice; align the local value first, then plan again.")
        return 2
    print("Review the plan above, then run: sync.py preview")
    return 0


def round_inputs(r: Round):
    return (
        load(POLICY),
        load(r.path("plan-scope.json")),
        load(r.path("plan-local-rows.json")),
        load(r.path("plan-aws-rows.json")),
    )


def cmd_preview(a, cluster):
    r = Round(a.workdir / "rds-sync-runs" / a.run) if a.run else latest_round(a.workdir)
    require(r.state.get("result") == "REVIEW_REQUIRED", "This round has no reviewable plan")
    require(not r.path("package.json").exists(), "This round already has a package")
    policy, scope, local_inv, aws_inv = round_inputs(r)
    ask_password()
    total = time.perf_counter()
    t = time.perf_counter()
    package = asyncio.run(
        export_local(
            SimpleNamespace(
                scope=r.path("plan-scope.json"),
                local_inventory=r.path("plan-local-rows.json"),
                aws_inventory=r.path("plan-aws-rows.json"),
            )
        )
    )
    write_json(r.path("package.json"), package)
    r.record("package from local DB", time.perf_counter() - t, package=package["sha256"][:16])
    t = time.perf_counter()
    image = cluster.api_image()
    require(image == r.state["image"], "API image changed since plan; run plan again")
    name = r.job_name("preview")
    write_json(
        r.path("preview-job.json"),
        build_target_job("preview", name, image, ca_text(a), package, scope, policy),
    )
    cluster.run_job(r.path("preview-job.json"), name, r.path("preview.log"))
    proof = extract_proof(r.path("preview.log").read_text(encoding="utf-8-sig"))
    validate_preview_proof(package, proof, "production")
    write_json(r.path("preview-proof.json"), proof)
    r.record("preview Job (rolled back)", time.perf_counter() - t)
    r.state["result"] = "PREVIEW_VERIFIED"
    r.state["preview_seconds"] = round(time.perf_counter() - total, 1)
    r.save()
    c = package["body"]["counts"]
    print(f"\nPreview verified on AWS and rolled back: {c['insert']} INSERT, {c['update']} UPDATE")
    print(f"Total {time.perf_counter() - total:.0f}s. Next: sync.py apply")
    return 0


def aws(*args):
    done = subprocess.run(
        ["aws", *args, "--region", REGION, "--profile", PROFILE],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    require(done.returncode == 0, f"aws {args[0]} {args[1]} failed: {done.stderr[:400]}")
    return done.stdout


def expired_snapshots(described, now, hours=SNAPSHOT_KEEP_HOURS):
    """Only this tool's manual snapshots of the VISHUE instance, older than ``hours``."""
    cutoff = now - timedelta(hours=hours)
    return sorted(
        s["DBSnapshotIdentifier"]
        for s in described.get("DBSnapshots", [])
        if s.get("DBSnapshotIdentifier", "").startswith(SNAPSHOT_PREFIX)
        and s.get("DBInstanceIdentifier") == DB_INSTANCE
        and s.get("SnapshotType") == "manual"
        and s.get("Status") == "available"
        and datetime.fromisoformat(s["SnapshotCreateTime"]) < cutoff
    )


def cleanup_snapshots():
    """Delete this tool's RDS snapshots older than 72 hours; report, never fail the round.

    The live DB is untouched; RDS automated backups (7 days, point-in-time) remain.
    """
    try:
        described = json.loads(
            aws(
                "rds",
                "describe-db-snapshots",
                "--db-instance-identifier",
                DB_INSTANCE,
                "--snapshot-type",
                "manual",
                "--output",
                "json",
            )
        )
        expired = expired_snapshots(described, datetime.now(UTC))
        for snapshot_id in expired:
            aws("rds", "delete-db-snapshot", "--db-snapshot-identifier", snapshot_id)
            print(f"  deleted RDS snapshot older than {SNAPSHOT_KEEP_HOURS}h: {snapshot_id}")
        return {"deleted": expired}
    except (ValueError, KeyError) as exc:
        print(f"  NOTE: old snapshot cleanup skipped ({str(exc)[:200]})")
        return {"deleted": [], "error": str(exc)[:200]}


def cmd_cleanup(a, cluster):
    result = cleanup_snapshots()
    if not result["deleted"] and "error" not in result:
        print(f"No sync snapshots older than {SNAPSHOT_KEEP_HOURS}h.")
    return 0 if "error" not in result else 2


def cmd_apply(a, cluster):
    r = Round(a.workdir / "rds-sync-runs" / a.run) if a.run else latest_round(a.workdir)
    require(r.state.get("result") == "PREVIEW_VERIFIED", "Run preview first for this round")
    policy, scope, local_inv, aws_inv = round_inputs(r)
    package, proof = load(r.path("package.json")), load(r.path("preview-proof.json"))
    validate_preview_proof(package, proof, "production")
    c = package["body"]["counts"]
    print(f"Round {r.state['run_id']}: {c['insert']} INSERT, {c['update']} UPDATE on AWS RDS")
    print("\n".join(summarize_plan(load(r.path("plan.json")))))
    print(f"An RDS snapshot is taken first. Type '{CONFIRM_APPLY}' to continue:")
    require(input("> ").strip() == CONFIRM_APPLY, "Not confirmed; nothing changed")
    total = time.perf_counter()

    t = time.perf_counter()
    snapshot_id = f"vishue-before-sync-{r.state['run_id']}"
    aws(
        "rds",
        "create-db-snapshot",
        "--db-instance-identifier",
        DB_INSTANCE,
        "--db-snapshot-identifier",
        snapshot_id,
        "--tags",
        "Key=created-by,Value=vishue-rds-sync",
    )
    for attempt in range(4):  # each AWS CLI waiter call gives up after about 10 minutes
        try:
            aws("rds", "wait", "db-snapshot-available", "--db-snapshot-identifier", snapshot_id)
            break
        except ValueError:
            require(attempt < 3, f"RDS snapshot {snapshot_id} not available after ~40 minutes")
    r.state["rds_snapshot_id"] = snapshot_id
    r.record("RDS snapshot available", time.perf_counter() - t, snapshot=snapshot_id)

    t = time.perf_counter()
    image = cluster.api_image()
    require(image == r.state["image"], "API image changed since plan; run plan again")
    name = r.job_name("apply")
    write_json(
        r.path("apply-job.json"),
        build_target_job(
            "apply", name, image, ca_text(a), package, scope, policy, proof, snapshot_id
        ),
    )
    cluster.run_job(r.path("apply-job.json"), name, r.path("apply.log"))
    result = extract_proof(r.path("apply.log").read_text(encoding="utf-8-sig"))
    write_json(r.path("apply-result.json"), result)
    r.record(
        "apply Job (commit, audit, cache)",
        time.perf_counter() - t,
        audit=result.get("independent_audit_verified"),
        cache=result.get("cache", {}).get("cleared"),
    )
    require(result.get("committed"), "Apply did not commit")
    r.state["result"] = "APPLIED"
    r.save()
    if not result.get("independent_audit_verified"):
        print("ATTENTION: committed but the independent audit failed:", result.get("audit_error"))
        return 2

    ask_password()
    t = time.perf_counter()
    local = local_manifest(r.path("verify-local.json"))
    after = aws_manifest(r, cluster, image, ca_text(a), "verify")
    comparison = compare(local, after, policy)
    write_json(r.path("verify-comparison.json"), comparison)
    differing = comparison["table_differences"]
    ok = (
        not differing["candidate"] and not differing["manual_review"] and not comparison["blockers"]
    )
    r.record("final local/AWS comparison", time.perf_counter() - t, status=comparison["status"])
    r.state["result"] = "VERIFIED" if ok else "APPLIED_VERIFY_FAILED"
    r.state["apply_seconds"] = round(time.perf_counter() - total, 1)
    files = sorted(p.name for p in r.folder.iterdir() if p.is_file())
    r.state["files"] = len(files)
    r.save()
    cache = result.get("cache", {})
    print(f"\nApplied {c['insert']} INSERT, {c['update']} UPDATE; snapshot {snapshot_id}")
    print(
        f"Independent audit: {result.get('independent_audit_verified')}; "
        f"cache cleared: {cache.get('cleared')} {cache.get('deleted', '')}"
    )
    print(
        f"Final comparison: {comparison['status']} (common data differences "
        f"{len(differing['candidate']) + len(differing['manual_review'])})"
    )
    steps = r.state["steps"]
    print(f"Round total: {sum(s['seconds'] for s in steps):.0f}s of tool time, {len(files)} files")
    return 0 if ok and cache.get("cleared") else 2


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["plan", "preview", "apply", "cleanup"])
    p.add_argument("--workdir", type=Path, default=Path(os.environ.get("RLT", ".")))
    p.add_argument("--run", help="round id (default: latest)")
    p.add_argument("--kubectl", type=Path, default=HOME / "Downloads" / "kubectl-vishue.exe")
    p.add_argument("--kubeconfig", type=Path, default=HOME / ".kube" / "vishue-shared-config")
    p.add_argument(
        "--ca-template",
        type=Path,
        help="verified Job manifest holding the public RDS CA "
        "(default: <workdir>/vishue-parity-0044-20261127-job.json)",
    )
    a = p.parse_args()
    a.workdir = a.workdir.resolve()
    require(a.workdir.is_dir(), "Set --workdir or RLT to the work folder (outside the repo)")
    require(not (a.workdir / ".git").exists(), "Work folder must be outside the Git repository")
    a.ca_template = a.ca_template or a.workdir / "vishue-parity-0044-20261127-job.json"
    require(a.ca_template.is_file(), f"RDS CA template not found: {a.ca_template}")
    cluster = Cluster(a)
    commands = {
        "plan": cmd_plan,
        "preview": cmd_preview,
        "apply": cmd_apply,
        "cleanup": cmd_cleanup,
    }
    return commands[a.command](a, cluster)


if __name__ == "__main__":
    raise SystemExit(main())
