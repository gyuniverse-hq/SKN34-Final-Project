"""One repeatable-read local snapshot for all currently supported quality domains."""

import argparse
import asyncio
import getpass
import json
from pathlib import Path

from capture_catalog_baseline import DATABASE, HOST, PORT, USER
from capture_catalog_baseline import capture as capture_catalog
from capture_troubleshooting_baseline import capture as capture_troubleshooting
from capture_video_baseline import capture as capture_video
from combined_quality_gate import KIND, validate_combined_baseline
from quality_gate import MAX_INPUT_BYTES, VERSION, digest, load, require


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
            "application_name": "vishue_combined_quality_readonly",
            "default_transaction_read_only": "on",
            "timezone": "UTC",
            "row_security": "off",
            "search_path": "pg_catalog,public",
        },
        command_timeout=120,
    )
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            baseline = {
                "format_version": VERSION,
                "kind": KIND,
                "catalog": await capture_catalog(conn),
                "video": await capture_video(conn, raw_codebook),
                "troubleshooting": await capture_troubleshooting(conn),
            }
            validate_combined_baseline(baseline)
            stamps = {
                baseline[k]["capture"]["captured_at"]
                for k in ("catalog", "video", "troubleshooting")
            }
            require(len(stamps) == 1, "Expected one transaction snapshot")
    finally:
        await conn.close()
    payload = json.dumps(baseline, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    require(len(payload.encode("utf-8")) <= MAX_INPUT_BYTES, "Combined snapshot exceeds limit")
    with output.open("x", encoding="utf-8", newline="\n") as f:
        f.write(payload + "\n")
    print("READ ONLY: all three quality domains, single local transaction")
    print("revision", baseline["catalog"]["capture"]["revision"])
    print("serving view keys", len(baseline["troubleshooting"]["serving_keys"]))
    print("baseline_sha256", digest(baseline))
    print("Combined quality baseline:", output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--codebook", type=Path, required=True)
    a = p.parse_args()
    asyncio.run(run(a.output, a.codebook))
