"""Phase 3 package and rollback preview, restricted to isolated synthetic databases.

The production table policy is a draft. This module cannot export from the
official local DB, construct an AWS write Job, or commit a change. The package
format and verification routines are reusable for a later reviewed apply tool.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import getpass
import json
from pathlib import Path

from compare_manifests import IDENT, load, require
from db_cutover_manifest import digest, ident, schema_fingerprints
from row_inventory import SETTINGS, table_columns
from row_plan import build_plan, table_hash, write_json

SOURCE_DB = "vishue_rds_sync_fixture"
TARGET_DB = "vishue_rds_sync_target_fixture"
FIXTURE_DB = {"local": SOURCE_DB, "aws": TARGET_DB}
LOGICAL_DB = {"local": "vishue_db", "aws": "vishue"}
SUPPORTED = {
    "text",
    "varchar",
    "bpchar",
    "int2",
    "int4",
    "int8",
    "bool",
    "numeric",
    "float4",
    "float8",
    "date",
    "timestamp",
    "timestamptz",
    "uuid",
    "jsonb",
}
MAX_CHANGES = 10_000
MAX_PACKAGE_BYTES = 512_000
MATCH_TABLE = "public.yt_oy_product_match"
MATCH_PK = "match_id"
MATCH_SEQ = "public.yt_oy_product_match_match_id_seq"
# Package environments. Production packages are built only by production.py after
# a fresh plan; fixture packages remain restricted to the dedicated test DBs.
ENVIRONMENTS = {
    "fixture": {"mode": "fixture_only", "source": SOURCE_DB, "target": TARGET_DB},
    "production": {"mode": "production", "source": "vishue_db", "target": "vishue"},
}
STATE_FIELDS = (
    "schemas",
    "application_schema_candidates",
    "alembic_versions",
    "tables",
    "schema_fingerprints",
    "sequences",
    "extensions",
)


async def require_fixture(conn, side):
    require(side in FIXTURE_DB, "Unknown fixture side")
    require(
        await conn.fetchval("SELECT current_database()") == FIXTURE_DB[side],
        "Phase 3 is restricted to the dedicated synthetic fixture DB",
    )
    require(conn.is_in_transaction(), "Expected explicit transaction")


def safe_table(name):
    parts = name.split(".")
    require(len(parts) == 2 and parts[0] == "public" and IDENT.fullmatch(parts[1]), "Invalid table")
    return ".".join(ident(x) for x in parts)


def sha_sql(expr):
    return f"encode(sha256(convert_to({expr},'UTF8')),'hex')"


def key_sql(pk):
    require(pk and all(IDENT.fullmatch(c) for c in pk), "Invalid PK columns")
    return sha_sql("jsonb_build_array(" + ",".join("t." + ident(c) for c in pk) + ")::text")


async def capture_state(conn, side):
    """Fixture manifest inside the caller's transaction; no row values exported."""
    await require_fixture(conn, side)
    schemas = sorted(
        r["nspname"]
        for r in await conn.fetch("SELECT nspname FROM pg_namespace")
        if not r["nspname"].startswith("pg_")
        and r["nspname"] not in {"information_schema", "rdsadmin", "rds_tools"}
    )
    require(schemas == ["public"], "Unexpected fixture schema")
    # pg_class.relkind has PostgreSQL's internal "char" type. asyncpg may
    # decode it as bytes; cast at the SQL boundary to avoid false rejection.
    names = await conn.fetch("""SELECT c.relname,c.relkind::text AS relkind
        FROM pg_class c JOIN pg_namespace n
        ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN ('r','m') ORDER BY 1""")
    tables = {}
    for r in names:
        name = "public." + r["relname"]
        require(r["relkind"] == "r", f"Unsupported fixture relation: {name} ({r['relkind']!r})")
        sql = f"SELECT {sha_sql('to_jsonb(t)::text')} AS h FROM ONLY {safe_table(name)} AS t"
        tables[name] = table_hash([x["h"] for x in await conn.fetch(sql)])
    sequences = {}
    for r in await conn.fetch("""SELECT c.relname FROM pg_class c JOIN pg_namespace n
        ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind='S' ORDER BY 1"""):
        name = "public." + r["relname"]
        sequences[name] = dict(
            await conn.fetchrow(f"SELECT last_value,is_called FROM {safe_table(name)}")
        )
    return {
        "manifest_version": 1,
        "database": LOGICAL_DB[side],
        "schemas": schemas,
        "application_schema_candidates": schemas,
        "captured_at": (await conn.fetchval("SELECT transaction_timestamp()")).isoformat(),
        "alembic_versions": [
            r["version_num"]
            for r in await conn.fetch("SELECT version_num FROM public.alembic_version ORDER BY 1")
        ],
        "tables": tables,
        "schema_fingerprints": await schema_fingerprints(conn, schemas),
        "sequences": sequences,
        "extensions": {
            r["extname"]: r["extversion"]
            for r in await conn.fetch("SELECT extname,extversion FROM pg_extension")
        },
    }


def assert_state(actual, expected, label):
    require(actual["database"] == expected["database"], f"{label}: wrong logical DB")
    for field in STATE_FIELDS:
        require(actual[field] == expected[field], f"{label}: {field} differs")


async def read_contract(conn, table):
    pk, columns = await table_columns(conn, table)
    rows = await conn.fetch(
        """SELECT a.attname AS name, t.typname AS typ, n.nspname AS type_schema,
        a.attnotnull AS not_null, a.attidentity::text AS identity,
        a.attgenerated::text AS generated,
        pg_get_expr(d.adbin,d.adrelid) AS default_expr, a.atttypmod AS typmod
        FROM pg_attribute a JOIN pg_type t ON t.oid=a.atttypid
        JOIN pg_namespace n ON n.oid=t.typnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE a.attrelid=$1::text::regclass AND a.attnum>0 AND NOT a.attisdropped
        ORDER BY a.attnum""",
        table,
    )
    require([r["name"] for r in rows] == columns, "Column inventory differs")
    fks = await conn.fetch(
        """SELECT pn.nspname || '.' || p.relname AS parent
        FROM pg_constraint k JOIN pg_class p ON p.oid=k.confrelid
        JOIN pg_namespace pn ON pn.oid=p.relnamespace
        WHERE k.conrelid=$1::text::regclass AND k.contype='f' ORDER BY 1""",
        table,
    )
    result = {
        "pk_columns": pk,
        "columns": [dict(r) for r in rows],
        "parents": sorted({r["parent"] for r in fks}),
    }
    if table == MATCH_TABLE and any(r["name"] == MATCH_PK and r["identity"] for r in rows):
        # Only the existing match identity column is eligible in this synthetic
        # experiment. pg_get_serial_sequence proves ownership, not merely a name.
        seq = await conn.fetchval("SELECT pg_get_serial_sequence($1,$2)", table, MATCH_PK)
        require(seq == MATCH_SEQ, "Unexpected match identity sequence ownership")
        definition = await conn.fetchrow(
            """SELECT format_type(s.seqtypid,NULL) AS type,s.seqincrement AS increment,
            s.seqmin AS minimum,s.seqmax AS maximum,s.seqcache AS cache,s.seqcycle AS cycle
            FROM pg_sequence s WHERE s.seqrelid=$1::text::regclass""",
            seq,
        )
        require(definition is not None, "Missing match sequence")
        result["identity_sequence"] = {"name": seq, **dict(definition)}
    return result


def validate_contract(contract, meta, has_inserts, table=None):
    required = {"pk_columns", "columns", "parents"}
    seq = contract.get("identity_sequence")
    require(
        set(contract) == required | ({"identity_sequence"} if seq is not None else set()),
        "Invalid contract",
    )
    require(
        contract["pk_columns"] == meta["pk_columns"]
        and [c["name"] for c in contract["columns"]] == meta["columns"],
        "PK/column contract differs",
    )
    if seq is not None:
        require(
            table == MATCH_TABLE
            and contract["pk_columns"] == [MATCH_PK]
            and seq
            == {
                "name": MATCH_SEQ,
                "type": "bigint",
                "increment": 1,
                "minimum": 1,
                "maximum": 9223372036854775807,
                "cache": 1,
                "cycle": False,
            },
            "Unsupported match identity sequence definition",
        )
        match = next((c for c in contract["columns"] if c["name"] == MATCH_PK), {})
        require(
            match.get("identity") in {"a", "d"}
            and match.get("typ") == "int8"
            and match.get("not_null") is True,
            "Unsupported match identity column",
        )
    for c in contract["columns"]:
        require(
            set(c)
            == {
                "name",
                "typ",
                "type_schema",
                "not_null",
                "identity",
                "generated",
                "default_expr",
                "typmod",
            },
            "Invalid column contract",
        )
        require(
            IDENT.fullmatch(c["name"])
            and c["type_schema"] == "pg_catalog"
            and c["typ"] in SUPPORTED,
            f"Unsupported column type: {c['name']}",
        )
        require(not c["generated"], f"Generated columns unsupported: {c['name']}")
        if has_inserts:
            approved_identity = seq is not None and c["name"] == MATCH_PK
            require(
                approved_identity
                or (not c["identity"] and "nextval(" not in (c["default_expr"] or "").lower()),
                "Identity/sequence-backed inserts require separate sequence review",
            )
    require(
        isinstance(contract["parents"], list)
        and len(set(contract["parents"])) == len(contract["parents"]),
        "Invalid FK parents",
    )
    for parent in contract["parents"]:
        safe_table(parent)


def dependency_order(contracts):
    pending = set(contracts)
    order = []
    while pending:
        ready = sorted(t for t in pending if not set(contracts[t]["parents"]) & pending)
        require(ready, "Cyclic or self-referencing FK dependency; manual review required")
        order.extend(ready)
        pending -= set(ready)
    return order


def require_candidate_plan(scope, policy, local_inv, aws_inv):
    plan = build_plan(scope, policy, local_inv, aws_inv)
    require(
        plan["status"] == "REVIEW_REQUIRED",
        "Only a complete non-deletion candidate plan is supported; this is not approval",
    )
    require(
        not plan["unplanned_candidates"] and not plan["counts"]["target_only"],
        "Partial/deletion plan blocked",
    )
    count = plan["counts"]["insert"] + plan["counts"]["update"]
    require(0 < count <= MAX_CHANGES, "Empty or oversized package")
    return plan


def sequence_plan(scope, contracts, operations):
    """Derive one fixture sequence correction from reviewed manifests and INSERT IDs."""
    contract = contracts.get(MATCH_TABLE, {})
    definition = contract.get("identity_sequence")
    inserted = [o for o in operations.get(MATCH_TABLE, []) if o["operation"] == "insert"]
    if not definition or not inserted:
        return None
    maximum = definition["maximum"]

    def next_value(state):
        require(
            isinstance(state, dict)
            and set(state) == {"last_value", "is_called"}
            and type(state["last_value"]) is int
            and type(state["is_called"]) is bool,
            "Invalid sequence state",
        )
        value = state["last_value"]
        require(1 <= value <= maximum, "Sequence value outside supported bounds")
        return value + int(state["is_called"])

    source = scope["local_manifest"]["sequences"].get(MATCH_SEQ)
    target = scope["aws_manifest"]["sequences"].get(MATCH_SEQ)
    ids = []
    for op in inserted:
        value = op["pk"][MATCH_PK]
        require(
            isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19,
            "Invalid explicit match identity",
        )
        number = int(value)
        require(str(number) == value and 1 <= number < maximum, "Match identity outside bounds")
        ids.append(number)
    before_next = next_value(target)
    desired = max(next_value(source), before_next, max(ids) + 1)
    require(desired <= maximum, "Sequence exhausted")
    return {
        "sequence": MATCH_SEQ,
        "source_state": source,
        "target_before": target,
        "next_value": desired,
        "restart_needed": desired != before_next,
        "target_after": {"last_value": desired, "is_called": False}
        if desired != before_next
        else target,
    }


def expected_after(scope, seq_plan=None):
    after = copy.deepcopy(scope["aws_manifest"])
    for t in scope["selected_tables"]:
        after["tables"][t] = copy.deepcopy(scope["local_manifest"]["tables"][t])
    if seq_plan is not None:
        after["sequences"][MATCH_SEQ] = copy.deepcopy(seq_plan["target_after"])
    return after


def validate_values(values, required, pk=()):
    require(isinstance(values, dict) and set(values) == set(required), "Unexpected row value set")
    require(
        all(v is None or isinstance(v, str) for v in values.values()),
        "Expected PostgreSQL text or SQL NULL",
    )
    require(all(values[c] is not None for c in pk), "NULL primary key")


def build_package(scope, policy, local_inv, aws_inv, contracts, source_rows, environment="fixture"):
    env = ENVIRONMENTS[environment]
    plan = require_candidate_plan(scope, policy, local_inv, aws_inv)
    require(
        set(contracts) == set(source_rows) == set(plan["tables"]), "Unexpected package table scope"
    )
    operations = {}
    for t, meta in plan["tables"].items():
        contract = contracts[t]
        validate_contract(contract, meta, bool(meta["insert_candidates"]), t)
        expected_keys = {
            r["pk_sha256"] for r in meta["insert_candidates"] + meta["update_candidates"]
        }
        require(set(source_rows[t]) == expected_keys, "Missing or extra exported row")
        ops = []
        for op, entries in (
            ("insert", meta["insert_candidates"]),
            ("update", meta["update_candidates"]),
        ):
            for e in entries:
                row = source_rows[t][e["pk_sha256"]]
                require(
                    set(row) == {"row_sha256", "values"}
                    and row["row_sha256"] == e["local_row_sha256"],
                    "Source row changed since plan",
                )
                values = row["values"]
                validate_values(values, meta["columns"], meta["pk_columns"])
                changed = meta["columns"] if op == "insert" else e["changed_columns"]
                ops.append(
                    {
                        "operation": op,
                        "pk_sha256": e["pk_sha256"],
                        "pk": {c: values[c] for c in meta["pk_columns"]},
                        "values": {c: values[c] for c in changed},
                        "expected_before_row_sha256": e.get("aws_row_sha256"),
                        "expected_after_row_sha256": e["local_row_sha256"],
                    }
                )
        operations[t] = ops
    seq_plan = sequence_plan(scope, contracts, operations)
    body = {
        "package_version": 2,
        "mode": env["mode"],
        "scope_sha256": digest(scope),
        "policy_sha256": digest(policy),
        "plan_sha256": digest(plan),
        "counts": plan["counts"],
        "source_fixture": env["source"],
        "target_fixture": env["target"],
        "before": scope["aws_manifest"],
        "after": expected_after(scope, seq_plan),
        "sequence_plan": seq_plan,
        "contracts": contracts,
        "execution_order": dependency_order(contracts),
        "operations": operations,
    }
    package = {"body": body, "sha256": digest(body)}
    validate_package(package, scope, policy, local_inv, aws_inv, environment)
    return package


def validate_package(package, scope, policy, local_inv, aws_inv, environment="fixture"):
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
    body = package["body"]
    plan = require_candidate_plan(scope, policy, local_inv, aws_inv)
    require(
        set(body)
        == {
            "package_version",
            "mode",
            "scope_sha256",
            "policy_sha256",
            "plan_sha256",
            "counts",
            "source_fixture",
            "target_fixture",
            "before",
            "after",
            "contracts",
            "execution_order",
            "operations",
            "sequence_plan",
        },
        "Invalid package envelope",
    )
    require(
        body["package_version"] == 2
        and body["mode"] == env["mode"]
        and body["source_fixture"] == env["source"]
        and body["target_fixture"] == env["target"],
        "Unsupported package environment",
    )
    require(
        body["scope_sha256"] == digest(scope)
        and body["policy_sha256"] == digest(policy)
        and body["plan_sha256"] == digest(plan)
        and body["counts"] == plan["counts"],
        "Package/plan mismatch",
    )
    require(
        set(body["contracts"]) == set(body["operations"]) == set(plan["tables"]),
        "Unexpected operation table",
    )
    require(
        body["execution_order"] == dependency_order(body["contracts"]), "FK execution order differs"
    )
    for t, meta in plan["tables"].items():
        validate_contract(body["contracts"][t], meta, bool(meta["insert_candidates"]), t)
        expected = {
            e["pk_sha256"]: (kind, e)
            for kind, items in (
                ("insert", meta["insert_candidates"]),
                ("update", meta["update_candidates"]),
            )
            for e in items
        }
        ops = body["operations"][t]
        require(isinstance(ops, list) and len(ops) == len(expected), "Unexpected operation count")
        for op in ops:
            require(
                set(op)
                == {
                    "operation",
                    "pk_sha256",
                    "pk",
                    "values",
                    "expected_before_row_sha256",
                    "expected_after_row_sha256",
                },
                "Invalid operation shape",
            )
            pair = expected.pop(op["pk_sha256"], None)
            require(pair is not None and op["operation"] == pair[0], "Unexpected PK/operation")
            e = pair[1]
            require(
                op["expected_before_row_sha256"] == e.get("aws_row_sha256")
                and op["expected_after_row_sha256"] == e["local_row_sha256"],
                "Unexpected row evidence",
            )
            validate_values(op["pk"], meta["pk_columns"], meta["pk_columns"])
            changed = meta["columns"] if pair[0] == "insert" else e["changed_columns"]
            validate_values(op["values"], changed)
            if pair[0] == "insert":
                require(all(op["values"][c] == v for c, v in op["pk"].items()), "Insert PK differs")
            else:
                require(not set(changed) & set(meta["pk_columns"]), "PK update forbidden")
        require(not expected, "Missing operation")
    seq_plan = sequence_plan(scope, body["contracts"], body["operations"])
    require(body["sequence_plan"] == seq_plan, "Unexpected sequence plan")
    require(
        body["before"] == scope["aws_manifest"]
        and body["after"] == expected_after(scope, seq_plan),
        "Unexpected expected state",
    )
    return body


async def guard_contract(conn, table, contract):
    # Avoid representation ambiguity in Phase 1 hashes: nullable JSONB literal
    # null and SQL NULL have the same row JSON representation. This v1 stops.
    for c in contract["columns"]:
        if c["typ"] == "jsonb" and not c["not_null"]:
            name = ident(c["name"])
            found = await conn.fetchval(
                f"SELECT EXISTS(SELECT 1 FROM {safe_table(table)} "
                f"WHERE {name} IS NOT NULL AND {name}='null'::jsonb)"
            )
            require(not found, "Nullable JSONB literal null needs separate semantic validation")


async def reject_user_triggers(conn):
    found = await conn.fetchval("""SELECT EXISTS(SELECT 1 FROM pg_trigger t JOIN pg_class c
        ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND NOT t.tgisinternal)""")
    require(not found, "User-defined trigger requires separate side-effect review")


async def export_fixture(conn, scope, policy, local_inv, aws_inv):
    """Read exact named source fixture rows, not official DB values."""
    await require_fixture(conn, "local")
    require(
        await conn.fetchval("SHOW transaction_read_only") == "on",
        "Source export requires read-only transaction",
    )
    plan = require_candidate_plan(scope, policy, local_inv, aws_inv)
    assert_state(await capture_state(conn, "local"), scope["local_manifest"], "Source baseline")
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
    return build_package(scope, policy, local_inv, aws_inv, contracts, rows)


def bind_cast(n, name, meta):
    typ = meta[name]["typ"]
    require(typ in SUPPORTED, "Unsupported bound type")
    return f"CAST(${n}::text AS pg_catalog.{typ})"


async def run_operation(conn, table, contract, op, require_target=None):
    if require_target is None:
        await require_fixture(conn, "aws")
    else:
        await require_target(conn)
    require(
        await conn.fetchval("SHOW transaction_read_only") == "off",
        "Preview write transaction required",
    )
    meta = {c["name"]: c for c in contract["columns"]}
    pk = contract["pk_columns"]
    values = op["values"]
    if op["operation"] == "insert":
        cols = list(values)
        names = ",".join(ident(c) for c in cols)
        casts = ",".join(bind_cast(n, c, meta) for n, c in enumerate(cols, 1))
        override = " OVERRIDING SYSTEM VALUE" if contract.get("identity_sequence") else ""
        sql = f"INSERT INTO {safe_table(table)} ({names}){override} VALUES ({casts})"
        result = await conn.execute(sql, *[values[c] for c in cols])
        require(result == "INSERT 0 1", "Expected one inserted row")
    else:
        require(op["operation"] == "update" and not set(values) & set(pk), "Unsupported update")
        cols = list(values)
        assigns = ",".join(f"{ident(c)}={bind_cast(n, c, meta)}" for n, c in enumerate(cols, 1))
        where = " AND ".join(
            f"t.{ident(c)}={bind_cast(n, c, meta)}" for n, c in enumerate(pk, len(cols) + 1)
        )
        sql = (
            f"UPDATE ONLY {safe_table(table)} AS t SET {assigns} WHERE {where} "
            f"AND {sha_sql('to_jsonb(t)::text')}=${len(cols) + len(pk) + 1}"
        )
        result = await conn.execute(
            sql,
            *[values[c] for c in cols],
            *[op["pk"][c] for c in pk],
            op["expected_before_row_sha256"],
        )
        require(result == "UPDATE 1", "Expected one unchanged baseline row")
    # Verify exact PK, whole row digest, and changed text/NULL representations.
    cols = list(values)
    fields = ",".join("t." + ident(c) + "::text" for c in cols)
    sql = (
        f"SELECT {sha_sql('to_jsonb(t)::text')} AS h,ARRAY[{fields}] AS v "
        f"FROM ONLY {safe_table(table)} AS t WHERE {key_sql(pk)}=$1"
    )
    found = await conn.fetch(sql, op["pk_sha256"])
    require(
        len(found) == 1
        and found[0]["h"] == op["expected_after_row_sha256"]
        and list(found[0]["v"]) == [values[c] for c in cols],
        "Post-operation row/value evidence differs",
    )


async def verify_target_contracts(conn, body):
    for t in body["execution_order"]:
        contract = await read_contract(conn, t)
        require(contract == body["contracts"][t], "Target column/PK/FK contract changed")
        await guard_contract(conn, t, contract)


async def execute_fixture_operations(conn, body, label):
    # Same validated INSERT/UPDATE and expected-state checks for preview and apply.
    await require_fixture(conn, "aws")
    for t in body["execution_order"]:
        for op in body["operations"][t]:
            await run_operation(conn, t, body["contracts"][t], op)
    await apply_sequence_plan(conn, body["sequence_plan"])
    assert_state(await capture_state(conn, "aws"), body["after"], label)


async def apply_sequence_plan(conn, seq_plan):
    """Shared transactional RESTART for the single reviewed identity sequence."""
    if seq_plan is not None:
        require(
            await conn.fetchval("SELECT max(match_id) FROM public.yt_oy_product_match")
            < seq_plan["next_value"],
            "Sequence next value would collide with existing match identity",
        )
        current = dict(
            await conn.fetchrow(
                "SELECT last_value,is_called FROM public.yt_oy_product_match_match_id_seq"
            )
        )
        require(current == seq_plan["target_before"], "Match sequence drifted before restart")
        if seq_plan["restart_needed"]:
            # RESTART is transactional; nextval/setval are deliberately not used.
            # Exclusive fixture ownership is required; not an operational lock protocol.
            value = seq_plan["next_value"]
            require(
                type(value) is int and 1 <= value <= 9223372036854775807, "Invalid restart value"
            )
            await conn.execute(
                f"ALTER SEQUENCE public.yt_oy_product_match_match_id_seq RESTART WITH {value}"
            )


async def preview_fixture(conn, package, scope, policy, local_inv, aws_inv):
    body = validate_package(package, scope, policy, local_inv, aws_inv)
    require(
        await conn.fetchval("SELECT current_database()") == TARGET_DB,
        "Preview requires dedicated target fixture",
    )
    require(not conn.is_in_transaction(), "Preview must own the transaction")
    tx = conn.transaction(isolation="repeatable_read")
    await tx.start()
    baseline_verified = False
    try:
        await require_fixture(conn, "aws")
        await reject_user_triggers(conn)
        assert_state(await capture_state(conn, "aws"), body["before"], "Target baseline")
        baseline_verified = True
        await verify_target_contracts(conn, body)
        await execute_fixture_operations(conn, body, "Preview expected state")
    finally:
        await tx.rollback()
        if baseline_verified:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                assert_state(
                    await capture_state(conn, "aws"), body["before"], "Independent rollback audit"
                )
    return {
        "mode": "fixture_preview_rolled_back",
        "package_sha256": package["sha256"],
        "counts": body["counts"],
        "target_fixture": TARGET_DB,
        "rollback_verified": True,
        "expected_before_sha256": digest(body["before"]),
        "expected_after_sha256": digest(body["after"]),
        "note": "Fixture only; no permission to apply in production.",
    }


async def connect_fixture(side):
    import asyncpg

    settings = {k: v for k, v in SETTINGS.items() if k != "default_transaction_read_only"}
    return await asyncpg.connect(
        host="127.0.0.1",
        port=15432,
        database=FIXTURE_DB[side],
        user="vishue",
        password=getpass.getpass("Local PostgreSQL password: "),
        server_settings=settings,
        command_timeout=600,
    )


async def cli(a):
    require(not a.output.exists(), "Use a fresh output path")
    scope, policy = load(a.scope), load(a.policy)
    local, aws = load(a.local_inventory), load(a.aws_inventory)
    side = "local" if a.command == "export-fixture" else "aws"
    conn = await connect_fixture(side)
    try:
        if side == "local":
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                result = await export_fixture(conn, scope, policy, local, aws)
        else:
            result = await preview_fixture(conn, load(a.package), scope, policy, local, aws)
    finally:
        await conn.close()
    write_json(a.output, result)
    print("Fixture-only result:", a.output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    s = p.add_subparsers(dest="command", required=True)
    for command in ("export-fixture", "preview-fixture"):
        sub = s.add_parser(command)
        for arg in ("scope", "policy", "local-inventory", "aws-inventory", "output"):
            sub.add_argument("--" + arg, type=Path, required=True)
        if command == "preview-fixture":
            sub.add_argument("--package", type=Path, required=True)
    asyncio.run(cli(p.parse_args()))
