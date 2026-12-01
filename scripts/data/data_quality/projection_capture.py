"""Shared fixed-local, read-only projection collector for approved table lists."""

from __future__ import annotations

import json
import re

from capture_catalog_baseline import DATABASE
from quality_gate import require

IDENT = re.compile(r"[a-z_][a-z_0-9]*")


async def require_readonly(conn):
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


async def capture_projection(conn, columns_by_table, primary_keys):
    await require_readonly(conn)
    require(set(columns_by_table) == set(primary_keys), "Projection table/PK scope differs")
    revision = [
        r["version_num"]
        for r in await conn.fetch(
            "SELECT version_num FROM public.alembic_version ORDER BY version_num"
        )
    ]
    require(len(revision) == 1, "Expected one Alembic revision")
    tables, scope = {}, {}
    for table, fields in columns_by_table.items():
        require(
            IDENT.fullmatch(table) and fields and all(IDENT.fullmatch(x) for x in fields),
            "Invalid projection identifiers",
        )
        require(set(primary_keys[table]) <= set(fields), "Missing projected PK")
        found = await conn.fetch(
            """SELECT a.attname FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname=$1 AND c.relkind='r'
            AND a.attnum>0 AND NOT a.attisdropped""",
            table,
        )
        require(set(fields) <= {r["attname"] for r in found}, f"{table}: missing projection fields")
        pk = await conn.fetch(
            """SELECT a.attname AS name FROM pg_constraint k
            JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            CROSS JOIN LATERAL unnest(k.conkey) WITH ORDINALITY AS col(attnum,ord)
            JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=col.attnum
            WHERE n.nspname='public' AND c.relname=$1 AND k.contype='p' ORDER BY col.ord""",
            table,
        )
        require(tuple(r["name"] for r in pk) == primary_keys[table], f"{table}: PK differs")
        projection = ",".join('"' + f + '"' for f in fields)
        order = ",".join('"' + f + '"' for f in primary_keys[table])
        rows = await conn.fetch(
            f"SELECT to_jsonb(t)::text AS row FROM (SELECT {projection} "
            f'FROM ONLY public."{table}" ORDER BY {order}) t'
        )
        tables[table] = [json.loads(r["row"]) for r in rows]
        scope[table] = list(fields)
    return tables, {
        "database": DATABASE,
        "read_only": True,
        "captured_at": (await conn.fetchval("SELECT transaction_timestamp()")).isoformat(),
        "revision": revision,
        "projection_columns": scope,
    }
