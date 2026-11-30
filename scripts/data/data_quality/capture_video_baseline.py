"""Capture only the local video-quality reference projection; no database writes."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
from pathlib import Path

from capture_catalog_baseline import DATABASE, HOST, PORT, USER
from quality_gate import MAX_INPUT_BYTES, VERSION, digest, load, require
from video_gate import KIND, columns
from video_rules import PRIMARY_KEYS, PROJECTION, audit_video_projection, build_codebook


async def capture(conn, raw_codebook):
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
    book = build_codebook(raw_codebook)
    revision = [
        r["version_num"]
        for r in await conn.fetch(
            "SELECT version_num FROM public.alembic_version ORDER BY version_num"
        )
    ]
    require(len(revision) == 1, "Expected one Alembic revision")
    tables, scope = {}, {}
    for table in PROJECTION:
        fields = columns(table, book)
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
        require(tuple(r["name"] for r in pk) == PRIMARY_KEYS[table], f"{table}: PK differs")
        # Projected fields come from fixed definitions plus the vetted codebook.
        require(
            all(f.isascii() and f.replace("_", "").isalnum() for f in fields),
            "Unexpected projection identifier",
        )
        projection = ",".join('"' + f + '"' for f in fields)
        order = ",".join('"' + f + '"' for f in PRIMARY_KEYS[table])
        rows = await conn.fetch(
            f"SELECT to_jsonb(t)::text AS row FROM (SELECT {projection} "
            f'FROM ONLY public."{table}" ORDER BY {order}) t'
        )
        tables[table] = [json.loads(r["row"]) for r in rows]
        scope[table] = list(fields)
    # Verify projection envelopes and produce current read-only findings. They
    # are not assumed to be all new or to require automatic correction.
    audit_video_projection(tables, book)
    return {
        "format_version": VERSION,
        "kind": KIND,
        "codebook_sha256": digest(raw_codebook),
        "capture": {
            "database": DATABASE,
            "read_only": True,
            "captured_at": (await conn.fetchval("SELECT transaction_timestamp()")).isoformat(),
            "revision": revision,
            "projection_columns": scope,
        },
        "tables": tables,
    }


async def run(output, codebook):
    import asyncpg

    require(not output.exists(), "Use a fresh output path")
    raw_codebook = load(codebook)
    conn = await asyncpg.connect(
        host=HOST,
        port=PORT,
        database=DATABASE,
        user=USER,
        password=getpass.getpass("Local PostgreSQL password: "),
        server_settings={
            "application_name": "vishue_video_quality_readonly",
            "default_transaction_read_only": "on",
            "timezone": "UTC",
            "row_security": "off",
            "search_path": "pg_catalog,public",
        },
        command_timeout=120,
    )
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            baseline = await capture(conn, raw_codebook)
    finally:
        await conn.close()
    payload = json.dumps(baseline, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    require(len(payload.encode("utf-8")) <= MAX_INPUT_BYTES, "Projection exceeds file limit")
    with output.open("x", encoding="utf-8", newline="\n") as f:
        f.write(payload + "\n")
    rows = {t: len(r) for t, r in baseline["tables"].items()}
    findings = audit_video_projection(baseline["tables"], build_codebook(raw_codebook))
    counts = {s: sum(f["severity"] == s for f in findings) for s in ("ERROR", "REVIEW")}
    print("READ ONLY", rows)
    print("revision", baseline["capture"]["revision"])
    print("Existing findings (not new changes):", counts)
    print("baseline_sha256", digest(baseline))
    print("Video quality baseline:", output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--codebook", type=Path, required=True)
    a = p.parse_args()
    asyncio.run(run(a.output, a.codebook))
