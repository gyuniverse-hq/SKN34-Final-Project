"""Read-only Phase 1 comparison of existing VISHUE PostgreSQL manifests.

Does not connect to a database, extract row values, execute jobs, or produce a
write plan. Classification is a proposal; a candidate is not an approval.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IDENT = re.compile(r"[a-z][a-z0-9_]*\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SCHEMA_FINGERPRINT_FIELDS = {
    "relations",
    "columns",
    "constraints",
    "indexes",
    "views",
    "functions",
    "triggers",
    "policies",
    "sequence_definitions",
}
TREATMENTS = {
    "data": {"candidate", "manual_review"},
    "runtime": {"preserve"},
    "system": {"check_only"},
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def flatten_policy(policy):
    require(
        policy.get("policy_version") == 1 and policy.get("schema") == "public",
        "Unsupported policy",
    )
    require(
        policy.get("status") == "draft_for_team_review_read_only",
        "Not a Phase 1 read-only policy",
    )
    require(
        isinstance(policy.get("reviewed_revision"), str)
        and re.fullmatch(r"[0-9]{4}", policy["reviewed_revision"]),
        "Missing reviewed migration revision",
    )
    result = {}
    for group in policy.get("groups", []):
        kind, treatment = group.get("kind"), group.get("treatment")
        require(
            kind in TREATMENTS and treatment in TREATMENTS[kind],
            "Invalid class/treatment pair",
        )
        require(
            isinstance(group.get("reason"), str) and group["reason"].strip(),
            "Missing policy reason",
        )
        require(isinstance(group.get("tables"), list) and group["tables"], "Empty group")
        for table in group["tables"]:
            require(isinstance(table, str) and IDENT.fullmatch(table), "Invalid table name")
            name = "public." + table
            require(name not in result, f"Duplicate policy table: {name}")
            result[name] = {
                "kind": kind,
                "treatment": treatment,
                "reason": group["reason"],
            }
    require(result, "Empty policy")
    return result


def validate_manifest(m, database):
    require(
        m.get("manifest_version") == 1 and m.get("database") == database,
        f"Wrong manifest/database: {database}",
    )
    require(m.get("schemas") == ["public"], f"Wrong schema scope: {database}")
    # Older v1 manifests do not carry a timestamp; do not invent one.
    if "captured_at" in m:
        value = m["captured_at"]
        require(isinstance(value, str), f"Invalid capture timestamp: {database}")
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"Invalid capture timestamp: {database}") from exc
        require(
            timestamp.utcoffset() == timedelta(0),
            f"Capture timestamp must be UTC: {database}",
        )
    require(
        isinstance(m.get("alembic_versions"), list) and len(m["alembic_versions"]) == 1,
        "Expected single Alembic head",
    )
    for key in ("tables", "schema_fingerprints", "sequences", "extensions"):
        require(isinstance(m.get(key), dict), f"Missing {key}: {database}")
    require(m["tables"] and m["schema_fingerprints"], f"Empty manifest: {database}")
    require(
        set(m["schema_fingerprints"]) == SCHEMA_FINGERPRINT_FIELDS,
        f"Incomplete or unknown schema fingerprint fields: {database}",
    )
    for name, result in m["tables"].items():
        require(
            name.startswith("public.") and IDENT.fullmatch(name.split(".", 1)[1]),
            f"Invalid table name: {name}",
        )
        require(
            isinstance(result, dict) and set(result) == {"rows", "sha256"},
            f"Unsupported table fingerprint: {name}",
        )
        require(
            type(result["rows"]) is int
            and result["rows"] >= 0
            and isinstance(result["sha256"], str)
            and SHA256.fullmatch(result["sha256"]),
            f"Invalid table fingerprint: {name}",
        )
    for name, result in m["schema_fingerprints"].items():
        require(
            isinstance(result, dict)
            and type(result.get("count")) is int
            and result["count"] >= 0
            and isinstance(result.get("sha256"), str)
            and SHA256.fullmatch(result["sha256"]),
            f"Invalid schema fingerprint: {name}",
        )
    for name, result in m["sequences"].items():
        require(
            name.startswith("public.")
            and IDENT.fullmatch(name.split(".", 1)[1])
            and isinstance(result, dict)
            and type(result.get("last_value")) is int
            and type(result.get("is_called")) is bool,
            f"Invalid sequence: {name}",
        )
    require(
        len(m["sequences"]) == m["schema_fingerprints"]["sequence_definitions"]["count"],
        f"Incomplete sequence inventory: {database}",
    )


def compare(local, aws, policy):
    validate_manifest(local, "vishue_db")
    validate_manifest(aws, "vishue")
    classes = flatten_policy(policy)
    local_tables, aws_tables = set(local["tables"]), set(aws["tables"])
    unknown = (local_tables | aws_tables) - classes.keys()
    absent = classes.keys() - (local_tables & aws_tables)
    blockers = []
    if unknown:
        blockers.append("Unclassified table; explicit review required")
    if absent or local_tables != aws_tables:
        blockers.append("Policy/table inventory mismatch")
    if not local["alembic_versions"] == aws["alembic_versions"] == [policy["reviewed_revision"]]:
        blockers.append("Table policy requires review for this Alembic revision")
    for key in (
        "alembic_versions",
        "application_schema_candidates",
        "schema_fingerprints",
        "extensions",
    ):
        if local.get(key) != aws.get(key):
            blockers.append(f"Metadata mismatch: {key}")
    if local.get("application_schema_candidates") != ["public"] or aws.get(
        "application_schema_candidates"
    ) != ["public"]:
        blockers.append("Additional application schema requires explicit review")
    diff = {"candidate": [], "manual_review": [], "preserve": [], "check_only": []}
    for name in sorted(local_tables & aws_tables & classes.keys()):
        local_fp, aws_fp = local["tables"][name], aws["tables"][name]
        if local_fp != aws_fp:
            policy_row = classes[name]
            diff[policy_row["treatment"]].append(
                {
                    "table": name,
                    "local_rows": local_fp["rows"],
                    "aws_rows": aws_fp["rows"],
                    "reason": policy_row["reason"],
                }
            )
    if diff["check_only"]:
        blockers.append("System or immutable archive fingerprint differs")
    if set(local["sequences"]) != set(aws["sequences"]):
        blockers.append("Sequence inventory mismatch")
    sequences = [
        {
            "sequence": name,
            "local": local["sequences"].get(name),
            "aws": aws["sequences"].get(name),
            "treatment": "review_only",
        }
        for name in sorted(local["sequences"].keys() | aws["sequences"].keys())
        if local["sequences"].get(name) != aws["sequences"].get(name)
    ]
    if blockers:
        status = "BLOCKED"
    elif diff["candidate"] or diff["manual_review"]:
        status = "DATA_DIFFERENCES_REVIEW_REQUIRED"
    elif sequences:
        status = "DATA_PARITY_SEQUENCE_REVIEW"
    else:
        status = "DATA_PARITY"
    counts = {kind: sum(v["kind"] == kind for v in classes.values()) for kind in TREATMENTS}
    common = local_tables & aws_tables
    return {
        "status": status,
        "read_only": True,
        "policy_status": policy["status"],
        "policy_reviewed_revision": policy["reviewed_revision"],
        "snapshot_captured_at": {
            "local": local.get("captured_at"),
            "aws": aws.get("captured_at"),
        },
        "snapshot_time_note": (
            "Capture times are reported for traceability; null means a legacy manifest with no "
            "recorded time. A parity result does not establish current/live parity."
        ),
        "local_revision": local["alembic_versions"],
        "aws_revision": aws["alembic_versions"],
        "local_table_count": len(local_tables),
        "aws_table_count": len(aws_tables),
        "policy_counts": counts,
        "candidate_count": sum(v["treatment"] == "candidate" for v in classes.values()),
        "manual_review_count": sum(v["treatment"] == "manual_review" for v in classes.values()),
        "exact_common_table_count": sum(local["tables"][n] == aws["tables"][n] for n in common),
        "unclassified_tables": sorted(unknown),
        "policy_missing_from_one_or_both_databases": sorted(absent),
        "table_differences": diff,
        "sequence_differences": sequences,
        "blockers": blockers,
        "note": (
            "Counts and fingerprints only. Runtime rows are never copied. "
            "Differences and candidates do not authorize any writes. "
            "Sequence differences need separate review. This is not an apply plan."
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local", type=Path, required=True)
    parser.add_argument("--aws", type=Path, required=True)
    parser.add_argument("--policy", type=Path, default=ROOT / "table_policy.json")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = compare(load(args.local), load(args.aws), load(args.policy))
    with args.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(report["status"])
    print("Snapshot capture times (UTC; None means unknown):", report["snapshot_captured_at"])
    print("Classified tables:", report["policy_counts"])
    print("Exact common table hashes:", report["exact_common_table_count"])
    print(
        "Differences by treatment:",
        {k: len(v) for k, v in report["table_differences"].items()},
    )
    print("Sequence differences requiring review:", len(report["sequence_differences"]))
    print("Report:", args.output)
    # A nonzero gate for every review-required state prevents a caller from
    # treating a successful report generation as permission to apply changes.
    return 0 if report["status"] == "DATA_PARITY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
