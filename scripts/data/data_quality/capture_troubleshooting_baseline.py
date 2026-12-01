"""Read-only capture of troubleshooting projections and actual serving keys."""

import argparse
import asyncio
import getpass
import json
from pathlib import Path

from capture_catalog_baseline import DATABASE, HOST, PORT, USER
from projection_capture import capture_projection
from quality_gate import MAX_INPUT_BYTES, VERSION, digest, require
from troubleshooting_gate import KIND
from troubleshooting_rules import PRIMARY_KEYS, PROJECTION, audit_troubleshooting


async def capture(conn):
    tables, metadata = await capture_projection(conn, PROJECTION, PRIMARY_KEYS)
    actual = [
        [r["dataset_version"], r["situation_id"]]
        for r in await conn.fetch(
            "SELECT dataset_version,situation_id FROM public.makeup_troubleshooting_serving "
            "ORDER BY dataset_version,situation_id"
        )
    ]
    expected = audit_troubleshooting(tables)
    require(
        actual == expected["serving_keys"],
        "Actual serving view differs from projected eligibility rules",
    )
    return {
        "format_version": VERSION,
        "kind": KIND,
        "tables": tables,
        "capture": metadata,
        "serving_keys": actual,
    }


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
            "application_name": "vishue_troubleshooting_quality_readonly",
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
    payload = json.dumps(baseline, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    require(len(payload.encode("utf-8")) <= MAX_INPUT_BYTES, "Projection exceeds file limit")
    with output.open("x", encoding="utf-8", newline="\n") as f:
        f.write(payload + "\n")
    result = audit_troubleshooting(baseline["tables"])
    counts = {s: sum(f["severity"] == s for f in result["findings"]) for s in ("ERROR", "REVIEW")}
    print("READ ONLY", {k: len(v) for k, v in baseline["tables"].items()})
    print("revision", baseline["capture"]["revision"])
    print("Exact serving view keys:", len(baseline["serving_keys"]), "existing findings:", counts)
    print("baseline_sha256", digest(baseline))
    print("Troubleshooting quality baseline:", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args().output))
