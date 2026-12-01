"""Production apply path: export from the official local DB and run on AWS RDS.

Flow (each step is run by the data owner; nothing here creates AWS resources):

1. ``export-local``  official local DB, read-only -> exact change package
2. ``job --mode preview``  Job definition; the Job applies the package and always rolls back
3. ``extract``  preview proof from the Job log
4. (manual) RDS snapshot
5. ``job --mode apply``  needs the same package, its preview proof, the snapshot id and an
   explicit confirmation; the Job commits, audits independently and clears API caches

Unlike the fixture tools, runtime tables (members, orders, ...) keep changing in production.
They are excluded from the before/after comparison, and the transaction instead proves it
left them untouched. Everything else (common data, schema, revision, extensions, sequences
not owned by runtime tables) must match exactly, or the run stops.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import os
import re
from pathlib import Path

from compare_manifests import flatten_policy, load, require
from db_cutover_manifest import digest, ident, schema_fingerprints
from delta_package import (
    ENVIRONMENTS,
    MAX_PACKAGE_BYTES,
    apply_sequence_plan,
    dependency_order,
    expected_after,
    guard_contract,
    key_sql,
    read_contract,
    run_operation,
    safe_table,
    sequence_plan,
    sha_sql,
    validate_contract,
    validate_package,
    validate_values,
)
from delta_package import build_package as build_change_package
from row_plan import POLICY, build_plan, validate_scope, write_json
from snapshot import ECR_IMAGE, JOB_NAME, RDS_HOST

ROOT = Path(__file__).resolve().parent
LOCAL_DB = ENVIRONMENTS["production"]["source"]
TARGET_DB = ENVIRONMENTS["production"]["target"]
ADVISORY_LOCK = 7284731
# Same prefixes the API clears after its own catalog writes (catalog/admin/idol-look services).
CACHE_PREFIXES = ("products:", "looks", "idol-looks")
REDIS_KEY_PREFIX = "vishue:api:"
# Columns the deployed admin console edits on AWS (#331, look catalog publish/position).
# A sync must never overwrite them with local values; a difference is resolved by hand.
ADMIN_MANAGED_COLUMNS = {
    "public.makeup_looks": frozenset({"is_catalog_published", "catalog_position"}),
}
CONFIRM_APPLY = "apply-reviewed-package-to-production-rds"
SNAPSHOT_ID = re.compile(r"[a-z][a-z0-9-]{0,62}\Z")
BEGIN = "RDS_SYNC_PRODUCTION_PROOF_V1_BEGIN"
END = "RDS_SYNC_PRODUCTION_PROOF_V1_END"
MAX_CONFIGMAP_BYTES = 950_000
JOB_FILES = (
    "production.py",
    "delta_package.py",
    "compare_manifests.py",
    "db_cutover_manifest.py",
    "row_inventory.py",
    "row_plan.py",
    "snapshot.py",
    "table_policy.json",
)
WRITE_SETTINGS = {
    "application_name": "vishue_rds_sync_production",
    "row_security": "off",
    "timezone": "UTC",
    "datestyle": "ISO, YMD",
    "intervalstyle": "iso_8601",
    "bytea_output": "hex",
    "extra_float_digits": "3",
    "search_path": "pg_catalog,public",
}
READ_SETTINGS = {
    **WRITE_SETTINGS,
    "application_name": "vishue_rds_sync_export_readonly",
    "default_transaction_read_only": "on",
}


# --- state capture -----------------------------------------------------------------------


async def capture_db_state(conn, actual_db, logical_db, only=None):
    """Same table/sequence fingerprints as db_cutover_manifest, inside the caller's transaction.

    Rows are hashed in PostgreSQL and streamed, so large tables do not load into memory.
    ``only`` limits row hashing to the named tables; schema, revision, extensions and every
    sequence are still captured.
    """
    require(conn.is_in_transaction(), "Expected explicit transaction")
    require(await conn.fetchval("SELECT current_database()") == actual_db, "Unexpected database")
    known = {r["nspname"] for r in await conn.fetch("SELECT nspname FROM pg_namespace")}
    candidates = sorted(
        s
        for s in known
        if not s.startswith("pg_") and s not in {"information_schema", "rdsadmin", "rds_tools"}
    )
    schemas = ["public"]
    tables = {}
    for t in await conn.fetch("""SELECT c.relname,c.relkind::text AS relkind,c.relispopulated
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','m') ORDER BY 1"""):
        name = "public." + t["relname"]
        if only is not None and name not in only:
            continue
        if t["relkind"] == "m" and not t["relispopulated"]:
            tables[name] = {"rows": None, "sha256": None, "materialized_view_populated": False}
            continue
        relation = ("ONLY " if t["relkind"] == "r" else "") + safe_table(name)
        sql = (
            f'SELECT {sha_sql("to_jsonb(t)::text")} COLLATE "C" AS row_hash '
            f"FROM {relation} AS t ORDER BY row_hash"
        )
        h, total = hashlib.sha256(), 0
        async for r in conn.cursor(sql, prefetch=1000):
            h.update(bytes.fromhex(r["row_hash"]))
            total += 1
        tables[name] = {"rows": total, "sha256": h.hexdigest()}
    sequences = {}
    for r in await conn.fetch("""SELECT c.relname FROM pg_class c JOIN pg_namespace n
        ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind='S' ORDER BY 1"""):
        name = "public." + r["relname"]
        sequences[name] = dict(
            await conn.fetchrow(f"SELECT last_value,is_called FROM {safe_table(name)}")
        )
    return {
        "database": logical_db,
        "captured_at": (await conn.fetchval("SELECT transaction_timestamp()")).isoformat(),
        "schemas": schemas,
        "application_schema_candidates": candidates,
        "alembic_versions": [
            r["version_num"]
            for r in await conn.fetch("SELECT version_num FROM public.alembic_version ORDER BY 1")
        ],
        "extensions": {
            r["extname"]: r["extversion"]
            for r in await conn.fetch("SELECT extname,extversion FROM pg_extension")
        },
        "schema_fingerprints": await schema_fingerprints(conn, schemas),
        "tables": tables,
        "sequences": sequences,
    }


async def sequence_owners(conn):
    """sequence -> owning table (serial/identity), for runtime sequence exclusion."""
    rows = await conn.fetch("""SELECT s.relname AS seq, t.relname AS tbl
        FROM pg_depend d
        JOIN pg_class s ON s.oid=d.objid AND s.relkind='S'
        JOIN pg_class t ON t.oid=d.refobjid
        JOIN pg_namespace n ON n.oid=s.relnamespace
        WHERE n.nspname='public' AND d.deptype IN ('a','i')""")
    return {"public." + r["seq"]: "public." + r["tbl"] for r in rows}


def runtime_tables(policy_map):
    return {t for t, v in policy_map.items() if v["treatment"] == "preserve"}


def split_state(state, policy_map, owners):
    """(checked part, runtime part). Runtime tables and their sequences are separated."""
    runtime = runtime_tables(policy_map)
    require(set(state["tables"]) == set(policy_map), "Tables differ from the reviewed policy")
    checked = {
        "database": state["database"],
        "schemas": state["schemas"],
        "application_schema_candidates": state["application_schema_candidates"],
        "alembic_versions": state["alembic_versions"],
        "extensions": state["extensions"],
        "schema_fingerprints": state["schema_fingerprints"],
        "tables": {t: v for t, v in state["tables"].items() if t not in runtime},
        "sequences": {s: v for s, v in state["sequences"].items() if owners.get(s) not in runtime},
    }
    runtime_part = {
        "tables": {t: v for t, v in state["tables"].items() if t in runtime},
        "sequences": {s: v for s, v in state["sequences"].items() if owners.get(s) in runtime},
    }
    return checked, runtime_part


def assert_checked(actual, expected_manifest, policy_map, owners, label):
    """Exact equality outside runtime tables; reports only names, never values."""
    have, _ = split_state(actual, policy_map, owners)
    want, _ = split_state(expected_manifest, policy_map, owners)
    for field in want:
        if field in ("tables", "sequences"):
            diff = sorted(
                k
                for k in set(want[field]) | set(have[field])
                if want[field].get(k) != have[field].get(k)
            )
            require(not diff, f"{label}: {field} differ: {', '.join(diff[:10])}")
        else:
            require(have[field] == want[field], f"{label}: {field} differs")


def assert_partial(actual, expected_manifest, tables, policy_map, owners, label):
    """Exact equality for the named tables plus schema, revision, extensions and sequences.

    Used after the full baseline check: once the transaction starts writing, only the
    target tables can change (no deletes, no PK changes, no triggers, rules or cascading
    FKs on them), and the final local/AWS comparison re-checks everything afterwards.
    """
    runtime = runtime_tables(policy_map)
    for field in (
        "database",
        "schemas",
        "application_schema_candidates",
        "alembic_versions",
        "extensions",
        "schema_fingerprints",
    ):
        require(actual[field] == expected_manifest[field], f"{label}: {field} differs")
    diff = sorted(
        t for t in tables if actual["tables"].get(t) != expected_manifest["tables"].get(t)
    )
    require(not diff, f"{label}: tables differ: {', '.join(diff[:10])}")
    names = set(actual["sequences"]) | set(expected_manifest["sequences"])
    seq_diff = sorted(
        s
        for s in names
        if owners.get(s) not in runtime
        and actual["sequences"].get(s) != expected_manifest["sequences"].get(s)
    )
    require(not seq_diff, f"{label}: sequences differ: {', '.join(seq_diff[:10])}")


def runtime_part(state, policy_map, owners):
    runtime = runtime_tables(policy_map)
    return {
        "tables": {t: v for t, v in state["tables"].items() if t in runtime},
        "sequences": {s: v for s, v in state["sequences"].items() if owners.get(s) in runtime},
    }


async def guard_side_effects(conn, body):
    """Reject anything that could make a target write change another table."""
    names = [t.split(".", 1)[1] for t in body["execution_order"]]
    triggers = await conn.fetchval(
        """SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND NOT t.tgisinternal AND c.relname = ANY($1::text[])""",
        names,
    )
    require(triggers == 0, "User-defined trigger on a target table needs separate review")
    rules = await conn.fetchval(
        "SELECT count(*) FROM pg_rules WHERE schemaname='public' AND tablename = ANY($1::text[])",
        names,
    )
    require(rules == 0, "Rewrite rule on a target table needs separate review")
    for table in body["execution_order"]:
        updated = {
            c
            for op in body["operations"][table]
            if op["operation"] == "update"
            for c in op["values"]
        }
        if not updated:
            continue
        cascading = {
            r["attname"]
            for r in await conn.fetch(
                """SELECT a.attname FROM pg_constraint k
                CROSS JOIN LATERAL unnest(k.confkey) AS u(attnum)
                JOIN pg_attribute a ON a.attrelid=k.confrelid AND a.attnum=u.attnum
                WHERE k.contype='f' AND k.confrelid=$1::text::regclass
                AND k.confupdtype::text NOT IN ('a','r')""",
                table,
            )
        }
        require(
            not cascading & updated,
            f"Updated column is referenced by a cascading FK: {table}",
        )


# --- package ------------------------------------------------------------------------------


async def export_rows(conn, scope, policy, local_inv, aws_inv, environment, actual_db):
    """Read exactly the planned source rows in the caller's read-only transaction."""
    require(await conn.fetchval("SELECT current_database()") == actual_db, "Unexpected source")
    require(
        await conn.fetchval("SHOW transaction_read_only") == "on",
        "Source export requires read-only transaction",
    )
    plan = build_plan(scope, policy, local_inv, aws_inv)
    require(plan["status"] == "REVIEW_REQUIRED", f"Plan is not exportable: {plan['status']}")
    require_no_admin_conflicts(plan_admin_conflicts(plan))
    policy_map = flatten_policy(policy)
    owners = await sequence_owners(conn)
    current = await capture_db_state(conn, actual_db, scope["local_manifest"]["database"])
    # The local source is quiet, so compare everything including runtime tables.
    assert_checked(current, scope["local_manifest"], policy_map, owners, "Source baseline")
    _, have_rt = split_state(current, policy_map, owners)
    _, want_rt = split_state(scope["local_manifest"], policy_map, owners)
    require(have_rt == want_rt, "Source baseline: runtime tables changed")
    contracts, rows = {}, {}
    for t, meta in plan["tables"].items():
        contract = await read_contract(conn, t)
        validate_contract(contract, meta, bool(meta["insert_candidates"]), t)
        await guard_contract(conn, t, contract)
        contracts[t] = contract
        keys = [r["pk_sha256"] for r in meta["insert_candidates"] + meta["update_candidates"]]
        pk_hash = key_sql(meta["pk_columns"])
        values = ",".join("t." + ident(c) + "::text" for c in meta["columns"])
        sql = f"""SELECT {pk_hash} AS k,{sha_sql("to_jsonb(t)::text")} AS h,ARRAY[{values}] AS v
            FROM ONLY {safe_table(t)} AS t WHERE {pk_hash}=ANY($1::text[])"""
        found = await conn.fetch(sql, keys)
        require(
            len(found) == len(keys) and len({r["k"] for r in found}) == len(keys),
            "Export key identity mismatch",
        )
        rows[t] = {
            r["k"]: {
                "row_sha256": r["h"],
                "values": dict(zip(meta["columns"], r["v"], strict=True)),
            }
            for r in found
        }
    return build_change_package(
        scope, policy, local_inv, aws_inv, contracts, rows, environment=environment
    )


def admin_managed_conflicts(updates):
    """{table: [changed column sets]} -> sorted 'table.column' a sync would overwrite."""
    found = set()
    for table, column_sets in updates.items():
        protected = ADMIN_MANAGED_COLUMNS.get(table, frozenset())
        for columns in column_sets:
            found |= {f"{table}.{c}" for c in set(columns) & protected}
    return sorted(found)


def plan_admin_conflicts(plan):
    tables = plan["tables"]
    return admin_managed_conflicts(
        {t: [e["changed_columns"] for e in m["update_candidates"]] for t, m in tables.items()}
    )


def package_admin_conflicts(body):
    return admin_managed_conflicts(
        {
            t: [op["values"] for op in ops if op["operation"] == "update"]
            for t, ops in body["operations"].items()
        }
    )


def require_no_admin_conflicts(conflicts):
    require(
        not conflicts,
        "Admin-managed values differ between local and AWS ("
        + ", ".join(conflicts)
        + "); AWS holds the admin's choice. Align the local value first, then plan again",
    )


def validate_standalone(package, scope, policy, environment):
    """Checks that need no row inventories, so they can run inside the Job.

    The full plan re-derivation (validate_package with inventories) already ran when the
    package and the Job were built; the Job pins the package SHA-256.
    """
    env = ENVIRONMENTS[environment]
    require(
        set(package) == {"body", "sha256"} and digest(package["body"]) == package["sha256"],
        "Package checksum mismatch",
    )
    require(
        len(json.dumps(package, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        <= MAX_PACKAGE_BYTES,
        "Package too large",
    )
    validate_scope(scope, policy)
    body = package["body"]
    require(
        body.get("package_version") == 2
        and body.get("mode") == env["mode"]
        and body.get("source_fixture") == env["source"]
        and body.get("target_fixture") == env["target"],
        "Unsupported package environment",
    )
    require(
        body["scope_sha256"] == digest(scope) and body["policy_sha256"] == digest(policy),
        "Package was built from a different scope or policy",
    )
    require(set(body["contracts"]) == set(body["operations"]), "Unexpected operation table")
    require(set(body["contracts"]) == set(scope["selected_tables"]), "Unexpected table scope")
    require(body["execution_order"] == dependency_order(body["contracts"]), "FK order differs")
    for t, ops in body["operations"].items():
        contract = body["contracts"][t]
        pk = contract["pk_columns"]
        meta = {"pk_columns": pk, "columns": [c["name"] for c in contract["columns"]]}
        validate_contract(contract, meta, any(o["operation"] == "insert" for o in ops), t)
        require(isinstance(ops, list) and ops, "Empty table operations")
        require(len({o["pk_sha256"] for o in ops}) == len(ops), "Duplicate PK operation")
        for op in ops:
            require(op["operation"] in {"insert", "update"}, "Unsupported operation")
            validate_values(op["pk"], pk, pk)
            if op["operation"] == "insert":
                validate_values(op["values"], meta["columns"])
                require(op["expected_before_row_sha256"] is None, "Insert row already expected")
                require(all(op["values"][c] == v for c, v in op["pk"].items()), "Insert PK differs")
            else:
                require(op["values"] and not set(op["values"]) & set(pk), "PK update forbidden")
                require(set(op["values"]) <= set(meta["columns"]), "Unknown update column")
    counts = {
        "insert": sum(
            o["operation"] == "insert" for ops in body["operations"].values() for o in ops
        ),
        "update": sum(
            o["operation"] == "update" for ops in body["operations"].values() for o in ops
        ),
    }
    require(
        all(body["counts"].get(k) == v for k, v in counts.items())
        and body["counts"].get("target_only", 0) == 0,
        "Package counts differ from operations",
    )
    seq_plan = sequence_plan(scope, body["contracts"], body["operations"])
    require(body["sequence_plan"] == seq_plan, "Unexpected sequence plan")
    require(
        body["before"] == scope["aws_manifest"]
        and body["after"] == expected_after(scope, seq_plan),
        "Unexpected expected state",
    )
    require_no_admin_conflicts(package_admin_conflicts(body))
    return body


def preview_proof(package, environment):
    body = package["body"]
    return {
        "mode": "production_preview_rolled_back",
        "environment": environment,
        "target": ENVIRONMENTS[environment]["target"],
        "package_sha256": package["sha256"],
        "counts": body["counts"],
        "rollback_verified": True,
        "expected_before_sha256": digest(body["before"]),
        "expected_after_sha256": digest(body["after"]),
    }


def validate_preview_proof(package, proof, environment):
    found = {k: v for k, v in (proof or {}).items() if k != "captured_at"}
    require(
        found == preview_proof(package, environment),
        "Preview proof does not match this exact package and a verified rollback",
    )


# --- target run (preview / apply) ---------------------------------------------------------


async def run_target(
    conn,
    package,
    scope,
    policy,
    *,
    environment,
    actual_db,
    commit,
    proof=None,
    snapshot_id=None,
    cache=None,
):
    body = validate_standalone(package, scope, policy, environment)
    if commit:
        validate_preview_proof(package, proof, environment)
        require(
            isinstance(snapshot_id, str) and SNAPSHOT_ID.fullmatch(snapshot_id),
            "RDS snapshot id required before apply",
        )
    policy_map = flatten_policy(policy)
    targets = body["execution_order"]
    require(not conn.is_in_transaction(), "Run must own the transaction")

    async def require_target(c):
        require(await c.fetchval("SELECT current_database()") == actual_db, "Wrong target")
        require(await c.fetchval("SHOW transaction_read_only") == "off", "Write tx required")

    logical = body["before"]["database"]
    tx = conn.transaction(isolation="repeatable_read")
    await tx.start()
    baseline_ok = False
    try:
        await require_target(conn)
        await conn.execute("SET LOCAL lock_timeout = '5s'")
        require(
            await conn.fetchval("SELECT pg_try_advisory_xact_lock($1)", ADVISORY_LOCK),
            "Another RDS sync run holds the advisory lock",
        )
        # Writers to the target tables wait or fail; readers (the app) keep working.
        await conn.execute(
            f"LOCK TABLE {', '.join(safe_table(t) for t in targets)} "
            "IN SHARE ROW EXCLUSIVE MODE NOWAIT"
        )
        await guard_side_effects(conn, body)
        owners = await sequence_owners(conn)
        # Full check once, before any write: nothing changed since the plan.
        current = await capture_db_state(conn, actual_db, logical)
        assert_checked(current, body["before"], policy_map, owners, "Target baseline")
        baseline_ok = True
        runtime_before = runtime_part(current, policy_map, owners)
        for t in targets:
            contract = await read_contract(conn, t)
            require(contract == body["contracts"][t], "Target column/PK/FK contract changed")
            await guard_contract(conn, t, contract)
        for t in targets:
            for op in body["operations"][t]:
                await run_operation(conn, t, body["contracts"][t], op, require_target)
        await apply_sequence_plan(conn, body["sequence_plan"])
        after = await capture_db_state(
            conn, actual_db, logical, only=set(targets) | runtime_tables(policy_map)
        )
        assert_partial(after, body["after"], targets, policy_map, owners, "Expected state")
        require(
            runtime_part(after, policy_map, owners) == runtime_before,
            "This transaction changed runtime data",
        )
    except BaseException:
        await tx.rollback()
        if baseline_ok:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                assert_partial(
                    await capture_db_state(conn, actual_db, logical, only=set(targets)),
                    body["before"],
                    targets,
                    policy_map,
                    owners,
                    "Rollback audit",
                )
        raise
    if not commit:
        await tx.rollback()
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            audit = await capture_db_state(conn, actual_db, logical, only=set(targets))
            assert_partial(audit, body["before"], targets, policy_map, owners, "Rollback audit")
        return {**preview_proof(package, environment), "captured_at": audit["captured_at"]}
    try:
        await tx.commit()
    except BaseException as exc:
        raise RuntimeError("COMMIT_OUTCOME_UNKNOWN: inspect target; do not retry blindly") from exc
    result = {
        "mode": "production_applied",
        "environment": environment,
        "target": ENVIRONMENTS[environment]["target"],
        "package_sha256": package["sha256"],
        "preview_proof_sha256": digest(proof),
        "rds_snapshot_id": snapshot_id,
        "counts": body["counts"],
        "committed": True,
        "expected_after_sha256": digest(body["after"]),
    }
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            audit = await capture_db_state(conn, actual_db, logical, only=set(targets))
            assert_partial(audit, body["after"], targets, policy_map, owners, "Independent audit")
        result["independent_audit_verified"] = True
        result["captured_at"] = audit["captured_at"]
    except BaseException as exc:
        result["independent_audit_verified"] = False
        result["audit_error"] = str(exc)[:300]
        return result
    result["cache"] = await clear_caches(cache)
    return result


async def clear_caches(cache):
    """Clear catalog caches after commit; a failure is reported, the data stays committed."""
    if cache is None:
        return {"cleared": False, "reason": "No cache configured"}
    deleted = {}
    try:
        for prefix in CACHE_PREFIXES:
            deleted[prefix] = await cache.delete_prefix(prefix)
    except Exception as exc:  # noqa: BLE001 - report and keep the committed result
        return {"cleared": False, "deleted": deleted, "error": type(exc).__name__}
    return {"cleared": True, "deleted": deleted}


class RedisPrefixCache:
    """Deletes keys exactly like the API's RedisCache.delete_prefix (vishue:api: namespace)."""

    def __init__(self, url):
        from redis.asyncio import Redis

        self._client = Redis.from_url(url, decode_responses=True)

    async def delete_prefix(self, prefix):
        keys = [k async for k in self._client.scan_iter(match=f"{REDIS_KEY_PREFIX}{prefix}*")]
        if keys:
            await self._client.delete(*keys)
        return len(keys)


# --- Job definition and log proof ---------------------------------------------------------


RUNNER = """import subprocess
import sys
subprocess.run([sys.executable, '/job/production.py', 'run'], check=True)
"""


def build_target_job(mode, name, image, ca, package, scope, policy, proof=None, snapshot_id=None):
    require(mode in {"preview", "apply"}, "Unknown mode")
    require(
        JOB_NAME.fullmatch(name) and ECR_IMAGE.fullmatch(image), "Unique Job name and API digest"
    )
    require("-----BEGIN CERTIFICATE-----" in ca and "PRIVATE KEY" not in ca, "Public RDS CA only")
    require(load(ROOT / "table_policy.json") == policy, "Job policy must be the checked-in policy")
    files = {f: (ROOT / f).read_text(encoding="utf-8") for f in JOB_FILES}
    files["run.py"] = RUNNER
    files["rds-ca.pem"] = ca
    files["package.json"] = json.dumps(package, ensure_ascii=False, separators=(",", ":"))
    files["scope.json"] = json.dumps(scope, ensure_ascii=False, separators=(",", ":"))
    env = [
        {"name": "EXPECTED_RDS_HOST", "value": RDS_HOST},
        {"name": "SYNC_MODE", "value": mode},
        {"name": "PACKAGE_SHA256", "value": package["sha256"]},
        {
            "name": "DATABASE_URL",
            "valueFrom": {"secretKeyRef": {"name": "vishue-api", "key": "DATABASE_URL"}},
        },
    ]
    if mode == "apply":
        validate_preview_proof(package, proof, "production")
        require(
            isinstance(snapshot_id, str) and SNAPSHOT_ID.fullmatch(snapshot_id),
            "RDS snapshot id required",
        )
        files["preview-proof.json"] = json.dumps(proof, ensure_ascii=False, separators=(",", ":"))
        env += [
            {"name": "RDS_SNAPSHOT_ID", "value": snapshot_id},
            {"name": "SYNC_CONFIRM", "value": CONFIRM_APPLY},
            {
                "name": "REDIS_URL",
                "valueFrom": {"secretKeyRef": {"name": "vishue-api", "key": "REDIS_URL"}},
            },
        ]
    require(
        sum(len(v.encode("utf-8")) for v in files.values()) < MAX_CONFIGMAP_BYTES,
        "Job ConfigMap too large; split the change into smaller table batches",
    )
    cm_name = name + "-files"
    container = {
        "name": "sync",
        "image": image,
        "imagePullPolicy": "IfNotPresent",
        "command": ["/app/.venv/bin/python", "/job/run.py"],
        "env": env,
        "resources": {
            "requests": {"cpu": "100m", "memory": "256Mi"},
            "limits": {"cpu": "1", "memory": "768Mi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "runAsNonRoot": True,
            "runAsUser": 10001,
        },
        "volumeMounts": [{"name": "job-files", "mountPath": "/job", "readOnly": True}],
    }
    return {
        "apiVersion": "v1",
        "kind": "List",
        "items": [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": cm_name, "namespace": "vishue"},
                "immutable": True,
                "data": files,
            },
            {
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
            },
        ],
    }


def proof_log(result):
    return "\n".join([BEGIN, json.dumps(result, ensure_ascii=False, sort_keys=True), END])


def extract_proof(log):
    lines = [s.strip() for s in log.splitlines()]
    starts = [i for i, s in enumerate(lines) if s == BEGIN]
    ends = [i for i, s in enumerate(lines) if s == END]
    require(len(starts) == len(ends) == 1 and ends[0] == starts[0] + 2, "Missing or partial proof")
    return json.loads(lines[starts[0] + 1])


# --- entry points -------------------------------------------------------------------------


async def pod_run():
    """Inside the Job only: fixed files, pinned package hash, deployed secret, RDS CA."""
    import asyncpg
    from row_inventory import aws_connection_args

    mode = os.environ["SYNC_MODE"]
    package = load(Path("/job/package.json"))
    scope = load(Path("/job/scope.json"))
    policy = load(Path("/job/table_policy.json"))
    require(package["sha256"] == os.environ["PACKAGE_SHA256"], "Package hash differs from Job")
    proof = cache = snapshot_id = None
    if mode == "apply":
        require(os.environ.get("SYNC_CONFIRM") == CONFIRM_APPLY, "Apply confirmation missing")
        proof = load(Path("/job/preview-proof.json"))
        snapshot_id = os.environ["RDS_SNAPSHOT_ID"]
        cache = RedisPrefixCache(os.environ["REDIS_URL"])
    else:
        require(mode == "preview", "Unknown mode")
    conn = await asyncpg.connect(
        **aws_connection_args(), server_settings=WRITE_SETTINGS, timeout=20, command_timeout=1800
    )
    try:
        result = await run_target(
            conn,
            package,
            scope,
            policy,
            environment="production",
            actual_db=TARGET_DB,
            commit=mode == "apply",
            proof=proof,
            snapshot_id=snapshot_id,
            cache=cache,
        )
    finally:
        await conn.close()
    print(proof_log(result), flush=True)


async def export_local(a):
    import asyncpg

    policy, scope = load(POLICY), load(a.scope)
    local_inv, aws_inv = load(a.local_inventory), load(a.aws_inventory)
    validate_scope(scope, policy)
    conn = await asyncpg.connect(
        host="127.0.0.1",
        port=15432,
        database=LOCAL_DB,
        user="vishue",
        password=os.environ.get("PGPASSWORD") or getpass.getpass("PostgreSQL password: "),
        ssl="disable",
        server_settings=READ_SETTINGS,
        timeout=20,
        command_timeout=1800,
    )
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            package = await export_rows(
                conn, scope, policy, local_inv, aws_inv, "production", LOCAL_DB
            )
    finally:
        await conn.close()
    validate_package(package, scope, policy, local_inv, aws_inv, "production")
    return package


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    e = sub.add_parser("export-local")
    for arg in ("scope", "local-inventory", "aws-inventory", "output"):
        e.add_argument("--" + arg, type=Path, required=True)
    j = sub.add_parser("job")
    j.add_argument("--mode", choices=["preview", "apply"], required=True)
    j.add_argument("--name", required=True)
    j.add_argument("--image", required=True)
    for arg in ("package", "scope", "local-inventory", "aws-inventory", "ca-template", "output"):
        j.add_argument("--" + arg, type=Path, required=True)
    j.add_argument("--preview-proof", type=Path)
    j.add_argument("--rds-snapshot")
    j.add_argument("--confirm", choices=[CONFIRM_APPLY])
    x = sub.add_parser("extract")
    x.add_argument("--log", type=Path, required=True)
    x.add_argument("--output", type=Path, required=True)
    sub.add_parser("run")
    a = p.parse_args()
    if a.command == "run":
        asyncio.run(pod_run())
        return 0
    require(not a.output.exists(), "Use a fresh output path")
    if a.command == "export-local":
        package = asyncio.run(export_local(a))
        write_json(a.output, package)
        c = package["body"]["counts"]
        print(f"Production package {package['sha256']}: {c['insert']} INSERT, {c['update']} UPDATE")
        print("Tables:", ", ".join(package["body"]["execution_order"]), "->", a.output)
    elif a.command == "job":
        policy, scope, package = load(POLICY), load(a.scope), load(a.package)
        validate_package(
            package, scope, policy, load(a.local_inventory), load(a.aws_inventory), "production"
        )
        proof = None
        if a.mode == "apply":
            require(
                a.confirm == CONFIRM_APPLY and a.preview_proof and a.rds_snapshot,
                "Apply needs --preview-proof, --rds-snapshot and --confirm",
            )
            proof = load(a.preview_proof)
        ca = load(a.ca_template)["items"][0]["data"]["rds-ca.pem"]
        job = build_target_job(
            a.mode, a.name, a.image, ca, package, scope, policy, proof, a.rds_snapshot
        )
        write_json(a.output, job)
        print(f"Prepared {a.mode} Job {a.name} for package {package['sha256']}; no AWS action")
    else:
        result = extract_proof(a.log.read_text(encoding="utf-8-sig"))
        write_json(a.output, result)
        print(
            json.dumps({k: v for k, v in result.items() if k != "audit_error"}, ensure_ascii=False)
        )
        if result.get("mode") == "production_applied" and not (
            result.get("independent_audit_verified") and result.get("cache", {}).get("cleared")
        ):
            print("ATTENTION: committed, but audit or cache clearing needs manual follow-up")
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
