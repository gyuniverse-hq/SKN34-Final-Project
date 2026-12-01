"""Local catalog ingest rehearsal, strictly restricted to the synthetic source fixture."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

from quality_gate import COLUMNS, KEYS, VERSION, digest, index_baseline, require, review_changes

FIXTURE_DB = "vishue_rds_sync_fixture"
FIXTURE_TABLES = {"public.products", "public.shades", "public.members", "public.alembic_version"}
CONFIRM = "commit-dedicated-catalog-fixture-only"


def use_rds_modules():
    sibling = Path(__file__).resolve().parents[1] / "rds_sync"
    if not (sibling / "delta_package.py").is_file():
        # Staged script execution from backend/api.
        sibling = Path.cwd().resolve().parents[1] / "scripts" / "data" / "rds_sync"
    require((sibling / "delta_package.py").is_file(), "Run inside the repository backend/api")
    path = str(sibling)
    if path not in sys.path:
        sys.path.insert(0, path)


def validate_review(report, decision):
    require(
        report["status"] in ("PASS", "REVIEW_REQUIRED") and not report["counts"]["ERROR"],
        "Blocked quality report",
    )
    require(
        not any(
            f["code"] in {"legacy_issue", "search_projection_order_ambiguous"}
            for f in report["findings"]
        ),
        "Invalid or ambiguous aggregate needs correction before fixture ingest",
    )
    require(
        isinstance(decision, dict)
        and set(decision) == {"mode", "reviewer", "reviewed_at", "report_sha256", "decisions"},
        "Review record required",
    )
    require(
        decision["mode"] == "synthetic_fixture_only"
        and decision["report_sha256"] == digest(report),
        "Review does not match report",
    )
    require(
        all(
            isinstance(decision[k], str) and decision[k].strip()
            for k in ("reviewer", "reviewed_at")
        ),
        "Missing reviewer or timestamp",
    )
    expected = {digest(f) for f in report["findings"] if f["severity"] == "REVIEW"}
    require(isinstance(decision["decisions"], list), "Invalid decisions")
    seen = set()
    for d in decision["decisions"]:
        require(
            isinstance(d, dict) and set(d) == {"finding_sha256", "basis"}, "Invalid review decision"
        )
        key = d["finding_sha256"]
        require(
            key in expected
            and key not in seen
            and isinstance(d["basis"], str)
            and d["basis"].strip(),
            "Unknown, duplicate or unexplained review decision",
        )
        seen.add(key)
    require(seen == expected, "Unresolved quality reviews")


def build_package(baseline, batch, decision, manifest):
    require(
        set(baseline) == {"format_version", "tables"},
        "Real captured data not accepted by the synthetic ingest writer",
    )
    require(
        manifest["database"] == "vishue_db" and set(manifest["tables"]) == FIXTURE_TABLES,
        "Unexpected fixture manifest scope",
    )
    report, after = review_changes(baseline, batch, return_projection=True)
    validate_review(report, decision)
    old, new = index_baseline(baseline), index_baseline(after)
    operations = []
    for table in ("products", "shades"):
        require(set(old[table]) <= set(new[table]), "Deletion forbidden")
        for key, row in new[table].items():
            prior = old[table].get(key)
            fields = (
                sorted(set(row) - set(KEYS[table]))
                if prior is None
                else sorted(c for c in row if digest(row[c]) != digest(prior[c]))
            )
            if not fields:
                continue
            require(not set(fields) & set(KEYS[table]), "PK modification forbidden")
            operations.append(
                {
                    "table": table,
                    "operation": "insert" if prior is None else "update",
                    "key": list(key),
                    "fields": fields,
                    "row": row,
                }
            )
    require(operations, "No actual fixture changes")
    body = {
        "version": VERSION,
        "mode": "catalog_ingest_fixture_only",
        "target": FIXTURE_DB,
        "baseline": baseline,
        "batch": batch,
        "report_sha256": digest(report),
        "review": decision,
        "before_manifest": manifest,
        "after_catalog": after,
        "operations": operations,
    }
    return {"body": body, "sha256": digest(body)}


def validate_package(package):
    require(
        isinstance(package, dict)
        and set(package) == {"body", "sha256"}
        and package["sha256"] == digest(package["body"]),
        "Package checksum mismatch",
    )
    b = package["body"]
    expected = build_package(b["baseline"], b["batch"], b["review"], b["before_manifest"])
    require(expected == package, "Package differs from quality-reviewed projection")
    return b


async def fixture_guard(conn):
    require(
        await conn.fetchval("SELECT current_database()") == FIXTURE_DB,
        "Local ingest is restricted to the dedicated synthetic fixture",
    )
    require(conn.is_in_transaction(), "Fixture transaction required")


async def snapshot_catalog(conn):
    await fixture_guard(conn)
    tables = {}
    for table, pk in KEYS.items():
        order = ",".join('"' + c + '"' for c in pk)
        rows = await conn.fetch(
            f'SELECT to_jsonb(t)::text AS row FROM ONLY public."{table}" t ORDER BY {order}'
        )
        tables[table] = [json.loads(r["row"]) for r in rows]
    baseline = {"format_version": VERSION, "tables": tables}
    index_baseline(baseline)
    return baseline


async def write_operations(conn, operations):
    await fixture_guard(conn)
    require(await conn.fetchval("SHOW transaction_read_only") == "off", "Write fixture required")
    for op in operations:
        table, fields = op["table"], op["fields"]
        require(
            table in KEYS and set(fields) <= COLUMNS[table] - set(KEYS[table]),
            "Unexpected fixture write scope",
        )
        names = [*KEYS[table], *fields]
        payload = json.dumps(op["row"], ensure_ascii=False, allow_nan=False)
        ref = f'public."{table}"'
        record = f"jsonb_populate_record(NULL::{ref},$1::jsonb)"
        if op["operation"] == "insert":
            cols = ",".join('"' + c + '"' for c in names)
            vals = ",".join(f'r."{c}"' for c in names)
            status = await conn.execute(
                f"INSERT INTO {ref} ({cols}) SELECT {vals} FROM {record} r", payload
            )
            require(status == "INSERT 0 1", "Expected exactly one fixture insert")
        else:
            require(op["operation"] == "update", "Unsupported operation")
            assigns = ",".join(f'"{c}"=r."{c}"' for c in fields)
            where = " AND ".join(f't."{c}"=${i}' for i, c in enumerate(KEYS[table], 2))
            status = await conn.execute(
                f"UPDATE ONLY {ref} t SET {assigns} FROM {record} r WHERE {where}",
                payload,
                *op["key"],
            )
            require(status == "UPDATE 1", "Expected exactly one fixture update")


def assert_protected(before, after):
    use_rds_modules()
    from delta_package import assert_state

    expected = copy.deepcopy(before)
    for table in ("public.products", "public.shades"):
        expected["tables"][table] = after["tables"][table]
    assert_state(after, expected, "Protected fixture state after local ingest")


async def run_fixture(conn, package, *, preview_proof=None, confirm=None):
    use_rds_modules()
    from delta_package import assert_state, capture_state, reject_user_triggers

    body = validate_package(package)
    require(
        await conn.fetchval("SELECT current_database()") == FIXTURE_DB,
        "Local ingest is restricted to the dedicated synthetic fixture",
    )
    require(not conn.is_in_transaction(), "Fixture must own transaction")
    commit = preview_proof is not None
    if commit:
        require(
            confirm == CONFIRM
            and preview_proof["package_sha256"] == package["sha256"]
            and preview_proof["rollback_verified"] is True
            and preview_proof["mode"] == "catalog_ingest_fixture_preview",
            "Matching verified fixture preview required",
        )
    else:
        require(confirm is None, "Preview cannot request commit")
    tx = conn.transaction(isolation="repeatable_read")
    await tx.start()
    checked = False
    try:
        await conn.execute(
            "LOCK TABLE public.products, public.shades, public.members, "
            "public.alembic_version IN SHARE ROW EXCLUSIVE MODE NOWAIT"
        )
        await reject_user_triggers(conn)
        before = await capture_state(conn, "local")
        assert_state(before, body["before_manifest"], "Local fixture baseline")
        require(await snapshot_catalog(conn) == body["baseline"], "Fixture row baseline differs")
        checked = True
        await write_operations(conn, body["operations"])
        await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        require(
            await snapshot_catalog(conn) == body["after_catalog"], "Exact catalog result differs"
        )
        after = await capture_state(conn, "local")
        assert_protected(body["before_manifest"], after)
        if commit:
            assert_state(after, preview_proof["after_manifest"], "Preview and apply result")
    except BaseException:
        await tx.rollback()
        if checked:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                assert_state(
                    await capture_state(conn, "local"),
                    body["before_manifest"],
                    "Failed fixture rollback",
                )
        raise
    if not commit:
        await tx.rollback()
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            assert_state(
                await capture_state(conn, "local"),
                body["before_manifest"],
                "Independent local fixture rollback",
            )
        return {
            "mode": "catalog_ingest_fixture_preview",
            "package_sha256": package["sha256"],
            "rollback_verified": True,
            "after_manifest": after,
        }
    try:
        await tx.commit()
    except BaseException as exc:
        raise RuntimeError("FIXTURE_COMMIT_OUTCOME_UNKNOWN; do not retry blindly") from exc
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            assert_state(
                await capture_state(conn, "local"), after, "Independent local fixture audit"
            )
            require(
                await snapshot_catalog(conn) == body["after_catalog"], "Post-commit rows differ"
            )
    except BaseException as exc:
        raise RuntimeError("FIXTURE_COMMITTED_AUDIT_FAILED; inspect before retry") from exc
    return {
        "mode": "catalog_ingest_fixture_committed",
        "package_sha256": package["sha256"],
        "committed": True,
        "independent_audit_verified": True,
    }
