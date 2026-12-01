"""Capture only the local video-quality reference projection; no database writes."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
from pathlib import Path

from capture_catalog_baseline import DATABASE, HOST, PORT, USER
from projection_capture import capture_projection
from quality_gate import MAX_INPUT_BYTES, VERSION, digest, load, require
from video_gate import KIND, columns
from video_rules import PRIMARY_KEYS, PROJECTION, audit_video_projection, build_codebook


async def capture(conn, raw_codebook):
    book = build_codebook(raw_codebook)
    scope = {t: columns(t, book) for t in PROJECTION}
    tables, metadata = await capture_projection(conn, scope, PRIMARY_KEYS)
    # Verify projection envelopes and produce current read-only findings. They
    # are not assumed to be all new or to require automatic correction.
    audit_video_projection(tables, book)
    return {
        "format_version": VERSION,
        "kind": KIND,
        "codebook_sha256": digest(raw_codebook),
        "capture": metadata,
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
