"""Read-only capture of only public products and shades from the local catalog."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
from pathlib import Path

from quality_gate import COLUMNS, KEYS, MAX_INPUT_BYTES, VERSION, digest, index_baseline, require

DATABASE = "vishue_db"
HOST = "127.0.0.1"
PORT = 15432
USER = "vishue"


async def contract(conn, table):
    require(table in KEYS, "Unsupported capture table")
    rows = await conn.fetch(
        """SELECT a.attname AS name, format_type(a.atttypid,a.atttypmod) AS type,
        a.attnotnull AS not_null, a.attidentity::text AS identity,
        a.attgenerated::text AS generated
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname=$1 AND c.relkind='r'
        AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""",
        table,
    )
    columns = [dict(r) for r in rows]
    require(
        {r["name"] for r in columns} == COLUMNS[table], f"{table}: unexpected/missing DB columns"
    )
    pk = await conn.fetch(
        """SELECT a.attname AS name FROM pg_constraint k
        JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN LATERAL unnest(k.conkey) WITH ORDINALITY AS col(attnum,ord)
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=col.attnum
        WHERE n.nspname='public' AND c.relname=$1 AND k.contype='p' ORDER BY col.ord""",
        table,
    )
    require(tuple(r["name"] for r in pk) == KEYS[table], f"{table}: unexpected primary key")
    require(
        not any(r["identity"] or r["generated"] for r in columns),
        f"{table}: unsupported identity/generated column",
    )
    constraints = await conn.fetch(
        """SELECT k.conname AS name,k.contype::text AS type,
        pg_get_constraintdef(k.oid) AS definition,k.convalidated AS validated
        FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relname=$1 ORDER BY k.conname""",
        table,
    )
    return {
        "pk": list(KEYS[table]),
        "columns": columns,
        "constraints": [dict(r) for r in constraints],
    }


async def capture(conn):
    require(await conn.fetchval("SELECT current_database()") == DATABASE, "Wrong local database")
    require(conn.is_in_transaction(), "Capture requires an explicit transaction")
    require(
        await conn.fetchval("SHOW transaction_read_only") == "on",
        "Expected read-only PostgreSQL transaction",
    )
    require(
        await conn.fetchval("SHOW transaction_isolation") == "repeatable read",
        "Expected repeatable-read PostgreSQL transaction",
    )
    revision = [
        r["version_num"]
        for r in await conn.fetch(
            "SELECT version_num FROM public.alembic_version ORDER BY version_num"
        )
    ]
    require(len(revision) == 1, "Expected one Alembic revision")
    contracts, tables = {}, {}
    for table, pk in KEYS.items():
        contracts[table] = await contract(conn, table)
        # Table and key identifiers are fixed constants, not user input.
        order = ",".join('"' + c + '"' for c in pk)
        rows = await conn.fetch(
            f'SELECT to_jsonb(t)::text AS row FROM ONLY public."{table}" t ORDER BY {order}'
        )
        tables[table] = [json.loads(r["row"]) for r in rows]
    result = {
        "format_version": VERSION,
        "capture": {
            "database": DATABASE,
            "read_only": True,
            "captured_at": (await conn.fetchval("SELECT transaction_timestamp()")).isoformat(),
            "revision": revision,
            "table_contract": contracts,
        },
        "tables": tables,
    }
    index_baseline(result)
    return result


async def run(output):
    import asyncpg

    require(not output.exists(), "Use a fresh output path")
    conn = await asyncpg.connect(
        host=HOST,
        port=PORT,
        database=DATABASE,
        user=USER,
        password=getpass.getpass("Local PostgreSQL password: "),
        server_settings={
            "application_name": "vishue_catalog_quality_readonly",
            "default_transaction_read_only": "on",
            "timezone": "UTC",
            "row_security": "off",
            "search_path": "pg_catalog,public",
        },
        command_timeout=120,
    )
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            baseline = await capture(conn)
    finally:
        await conn.close()
    text = json.dumps(baseline, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    require(len(text.encode("utf-8")) <= MAX_INPUT_BYTES, "Captured baseline exceeds file limit")
    with output.open("x", encoding="utf-8", newline="\n") as file:
        file.write(text + "\n")
    print("READ ONLY", {k: len(v) for k, v in baseline["tables"].items()})
    print("revision", baseline["capture"]["revision"])
    print("baseline_sha256", digest(baseline))
    print("Catalog baseline:", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args().output))
