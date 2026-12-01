"""Read-only PK/column digest collection for an exact Phase 2 scope.

No raw PK or other column value leaves PostgreSQL. Local collection is fixed to
the official local database. AWS collection is a separately reviewed read-only
Job definition; this CLI never creates or executes a Kubernetes resource.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import gzip
import hashlib
import io
import json
import os
import ssl
from pathlib import Path
from urllib.parse import unquote, urlsplit

from compare_manifests import IDENT, load, require
from db_cutover_manifest import digest, ident, schema_fingerprints
from row_plan import MAX_HASH_CELLS, POLICY, SIDES, validate_inventory, validate_scope, write_json
from snapshot import RDS_HOST, build_job

ROOT = Path(__file__).resolve().parent
BEGIN = "RDS_SYNC_ROW_INVENTORY_V1_BEGIN"
END = "RDS_SYNC_ROW_INVENTORY_V1_END"
MAX_ENCODED = 8_000_000  # capped below a typical 10 MiB pod log rotation boundary
MAX_DECOMPRESSED = 32_000_000
JOB_RUNNER = """import subprocess
import sys
subprocess.run([sys.executable, '/job/row_inventory.py', 'capture-aws',
    '--scope', '/job/scope.json', '--output', '/tmp/row-inventory.json'], check=True)
"""
SETTINGS = {
    "application_name": "vishue_rds_sync_row_inventory_readonly",
    "default_transaction_read_only": "on",
    "row_security": "off",
    "timezone": "UTC",
    "datestyle": "ISO, YMD",
    "intervalstyle": "iso_8601",
    "bytea_output": "hex",
    "extra_float_digits": "3",
    "search_path": "pg_catalog,public",
}


def require_ready(scope, policy):
    validate_scope(scope, policy)
    require(scope["status"] == "READY_FOR_ROW_INVENTORY", "Scope is not ready for collection")


async def table_columns(conn, table):
    schema, name = table.split(".", 1)
    require(schema == "public" and IDENT.fullmatch(name), "Unsupported table identifier")
    oid = await conn.fetchval(
        """SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=$1 AND c.relname=$2 AND c.relkind='r'""",
        schema,
        name,
    )
    require(oid is not None, f"Expected ordinary table: {table}")
    columns = [
        r["attname"]
        for r in await conn.fetch(
            """SELECT attname FROM pg_attribute
        WHERE attrelid=$1::oid AND attnum>0 AND NOT attisdropped ORDER BY attnum""",
            oid,
        )
    ]
    pk = [
        r["attname"]
        for r in await conn.fetch(
            """SELECT a.attname FROM pg_constraint k
        CROSS JOIN LATERAL unnest(k.conkey) WITH ORDINALITY AS col(attnum, pos)
        JOIN pg_attribute a ON a.attrelid=k.conrelid AND a.attnum=col.attnum
        WHERE k.conrelid=$1::oid AND k.contype='p' ORDER BY col.pos""",
            oid,
        )
    ]
    from row_plan import valid_columns

    require(
        valid_columns(columns) and valid_columns(pk) and set(pk) <= set(columns),
        f"Missing or unsupported PK/column metadata: {table}",
    )
    return pk, columns


def inventory_sql(table, pk, columns):
    # Identifiers are catalog-derived and validated; output is digest-only.
    from row_plan import valid_columns

    schema, name = table.split(".", 1)
    require(schema == "public" and IDENT.fullmatch(name), "Unsupported table identifier")
    require(
        valid_columns(pk) and valid_columns(columns) and set(pk) <= set(columns),
        "Invalid column metadata",
    )
    ref = f"{ident(schema)}.{ident(name)}"
    key = "jsonb_build_array(" + ",".join("t." + ident(col) for col in pk) + ")::text"

    # Hash the exact JSONB field (including JSON null). The whole-row digest
    # is identical to Phase 1, not a hash of the column hash vector.
    def sha(expr):
        return f"encode(sha256(convert_to({expr},'UTF8')),'hex')"

    cells = ",".join(sha(f"(j.row_value->'{col}')::text") for col in columns)
    return f"""SELECT {sha(key)} AS key_hash, {sha("j.row_value::text")} AS row_hash,
        ARRAY[{cells}] AS cell_hashes
        FROM ONLY {ref} AS t CROSS JOIN LATERAL (SELECT to_jsonb(t) AS row_value) AS j"""


async def read_inventory(conn, scope, policy, side):
    require_ready(scope, policy)
    require(side in SIDES, "Invalid side")
    expected = scope[f"{side}_manifest"]
    require(
        await conn.fetchval("SHOW transaction_read_only") == "on", "Expected read-only transaction"
    )
    require(await conn.fetchval("SELECT current_database()") == SIDES[side], "Wrong database")
    captured_at = (await conn.fetchval("SELECT transaction_timestamp()")).isoformat()
    versions = [
        r["version_num"]
        for r in await conn.fetch(
            "SELECT version_num FROM public.alembic_version ORDER BY version_num"
        )
    ]
    require(versions == expected["alembic_versions"], "Migration changed since Phase 1")
    schemas = sorted(
        r["nspname"]
        for r in await conn.fetch("SELECT nspname FROM pg_namespace")
        if not r["nspname"].startswith("pg_")
        and r["nspname"] not in {"information_schema", "rdsadmin", "rds_tools"}
    )
    require(
        schemas == expected["application_schema_candidates"], "Application schema inventory changed"
    )
    extensions = {
        r["extname"]: r["extversion"]
        for r in await conn.fetch("SELECT extname,extversion FROM pg_extension")
    }
    require(extensions == expected["extensions"], "Extensions changed since Phase 1")
    require(
        await schema_fingerprints(conn, ["public"]) == expected["schema_fingerprints"],
        "Schema changed since Phase 1",
    )
    tables = await collect_tables(conn, scope, side)
    inv = {
        "inventory_version": 1,
        "scope_sha256": digest(scope),
        "side": side,
        "database": SIDES[side],
        "captured_at": captured_at,
        "tables": tables,
    }
    validate_inventory(inv, scope, policy, side)
    return inv


async def collect_tables(conn, scope, side):
    """Shared digest reader; caller must have already checked the scope/target."""
    require(
        await conn.fetchval("SHOW transaction_read_only") == "on", "Expected read-only transaction"
    )
    expected = scope[f"{side}_manifest"]
    metadata = {t: await table_columns(conn, t) for t in scope["selected_tables"]}
    cost = sum(expected["tables"][t]["rows"] * (len(cols) + 2) for t, (_, cols) in metadata.items())
    require(cost <= MAX_HASH_CELLS, "Hash-cell limit exceeded; select smaller batches")
    tables = {}
    for table, (pk, cols) in metadata.items():
        rows = []
        async for row in conn.cursor(inventory_sql(table, pk, cols), prefetch=500, timeout=600):
            rows.append([row["key_hash"], row["row_hash"], list(row["cell_hashes"])])
            require(
                len(rows) <= expected["tables"][table]["rows"],
                f"Table gained rows since Phase 1: {table}",
            )
        tables[table] = {
            "pk_columns": pk,
            "columns": cols,
            "rows": sorted(rows, key=lambda r: r[0]),
        }
    return tables


def aws_connection_args():
    # Same authorized secret/target and TLS pattern as Phase 1; never print URI.
    uri = urlsplit(os.environ["DATABASE_URL"])
    require(
        uri.hostname == RDS_HOST and unquote(uri.path.lstrip("/")) == SIDES["aws"],
        "Unexpected deployed DB target",
    )
    require(
        uri.scheme in {"postgresql", "postgresql+asyncpg", "postgres"}
        and uri.username
        and uri.password,
        "Unexpected DB secret format",
    )
    return {
        "host": RDS_HOST,
        "port": uri.port or 5432,
        "database": SIDES["aws"],
        "user": unquote(uri.username),
        "password": unquote(uri.password),
        "ssl": ssl.create_default_context(cafile="/job/rds-ca.pem"),
    }


async def capture(scope, policy, side):
    import asyncpg

    require_ready(scope, policy)
    if side == "local":
        args = {
            "host": "127.0.0.1",
            "port": 15432,
            "database": SIDES[side],
            "user": "vishue",
            "password": os.environ.get("PGPASSWORD") or getpass.getpass("PostgreSQL password: "),
            "ssl": "disable",
        }
    else:
        require(side == "aws", "Invalid side")
        args = aws_connection_args()
    conn = await asyncpg.connect(**args, server_settings=SETTINGS, timeout=20, command_timeout=600)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            return await read_inventory(conn, scope, policy, side)
    finally:
        await conn.close()


def inventory_log(inv):
    payload = json.dumps(inv, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    require(len(payload) <= MAX_DECOMPRESSED, "Inventory size exceeds limit")
    encoded = base64.b64encode(gzip.compress(payload, mtime=0)).decode("ascii")
    require(
        len(encoded) <= MAX_ENCODED, "Compressed row inventory exceeds log limit; split table scope"
    )
    return "\n".join(
        [
            BEGIN,
            hashlib.sha256(payload).hexdigest(),
            *(encoded[i : i + 4096] for i in range(0, len(encoded), 4096)),
            END,
        ]
    )


def extract_inventory(log):
    lines = log.splitlines()
    starts = [i for i, s in enumerate(lines) if s.strip() == BEGIN]
    ends = [i for i, s in enumerate(lines) if s.strip() == END]
    require(
        len(starts) == len(ends) == 1 and ends[0] > starts[0] + 2,
        "Missing or ambiguous complete inventory log",
    )
    expected = lines[starts[0] + 1].strip()
    encoded = "".join(s.strip() for s in lines[starts[0] + 2 : ends[0]])
    require(len(encoded) <= MAX_ENCODED, "Oversized encoded inventory")
    with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(encoded, validate=True))) as f:
        payload = f.read(MAX_DECOMPRESSED + 1)
    require(
        len(payload) <= MAX_DECOMPRESSED and hashlib.sha256(payload).hexdigest() == expected,
        "Inventory log checksum/size mismatch",
    )
    return json.loads(payload)


def build_row_job(name, image, ca, scope, policy):
    require_ready(scope, policy)
    # Reuse the existing reviewed pinned-image, secret, volume, timeout and
    # namespace contract. Add new read-only scripts and an exact hash-only scope.
    job = build_job(name, image, ca, (ROOT / "db_cutover_manifest.py").read_text(encoding="utf-8"))
    files = job["items"][0]["data"]
    files["run.py"] = JOB_RUNNER
    for filename in (
        "row_inventory.py",
        "row_plan.py",
        "compare_manifests.py",
        "snapshot.py",
        "table_policy.json",
    ):
        files[filename] = (ROOT / filename).read_text(encoding="utf-8")
    require(load(ROOT / "table_policy.json") == policy, "Job policy must be the checked-in policy")
    files["scope.json"] = json.dumps(scope, ensure_ascii=False, separators=(",", ":"))
    require(
        sum(len(v.encode("utf-8")) for v in files.values()) < 262144, "Row Job ConfigMap too large"
    )
    return job


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    for command in ("local", "capture-aws", "extract", "aws-job"):
        s = sub.add_parser(command)
        s.add_argument("--scope", type=Path, required=True)
        s.add_argument("--output", type=Path, required=True)
        if command == "extract":
            s.add_argument("--log", type=Path, required=True)
        elif command == "aws-job":
            s.add_argument("--name", required=True)
            s.add_argument("--image", required=True)
            cert = s.add_mutually_exclusive_group(required=True)
            cert.add_argument("--rds-ca", type=Path)
            cert.add_argument("--ca-template", type=Path)
    a = p.parse_args()
    require(not a.output.exists(), "Use a fresh output path")
    policy, scope = load(POLICY), load(a.scope)
    require_ready(scope, policy)
    if a.command == "aws-job":
        ca = (
            a.rds_ca.read_text(encoding="utf-8-sig")
            if a.rds_ca
            else load(a.ca_template)["items"][0]["data"]["rds-ca.pem"]
        )
        write_json(a.output, build_row_job(a.name, a.image, ca, scope, policy))
        print("Prepared read-only row inventory Job; no AWS actions:", a.output)
        return 0
    if a.command == "extract":
        inventory = extract_inventory(a.log.read_text(encoding="utf-8-sig"))
        validate_inventory(inventory, scope, policy, "aws")
    else:
        inventory = asyncio.run(capture(scope, policy, "local" if a.command == "local" else "aws"))
    write_json(a.output, inventory)
    if a.command == "capture-aws":
        print(inventory_log(inventory), flush=True)
    else:
        print("Read-only PK/column digest inventory:", a.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
