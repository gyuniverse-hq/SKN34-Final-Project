"""Run the local ingest write path end to end on the dedicated, empty source fixture DB.

The same apply_operations code used against the official local DB runs here, so preview
rollback, drift blocking, the advisory lock, runtime-table tolerance, commit, previous-value
saving, independent audit and replay blocking are tested on real PostgreSQL.
The official local DB and AWS are never accessed.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import getpass
import json
from pathlib import Path

from catalog_ingest_fixture import snapshot_catalog, use_rds_modules
from ingest import ADVISORY_LOCK, apply_operations, build_operations
from quality_gate import require
from test_quality_gate import batch, change, product, shade
from verify_catalog_ingest_pipeline_pg import POLICY, setup

use_rds_modules()

from compare_manifests import flatten_policy  # noqa: E402
from delta_package import SOURCE_DB  # noqa: E402
from production import WRITE_SETTINGS, capture_db_state  # noqa: E402
from verify_delta_preview_pg import expect_failure  # noqa: E402

EVIDENCE = {"reference": "synthetic", "note": "invented test values"}


def fixture_policy():
    policy = copy.deepcopy(POLICY)
    policy["groups"][0]["tables"].append("yt_oy_product_match")
    return flatten_policy(policy)


async def manifest(conn):
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        return await capture_db_state(conn, SOURCE_DB, SOURCE_DB)


async def run(a):
    import asyncpg

    require(not a.output.exists(), "Choose a new proof output path")
    before_path = a.output.with_name(a.output.stem + "-before-rows.json")
    require(not before_path.exists(), "Previous-value file already exists")
    password = getpass.getpass("Local PostgreSQL password: ")

    async def connect():
        return await asyncpg.connect(
            host="127.0.0.1",
            port=15432,
            database=SOURCE_DB,
            user="vishue",
            password=password,
            server_settings=WRITE_SETTINGS,
            command_timeout=600,
        )

    conn, created = await connect(), False
    try:
        await setup(conn, "local")
        created = True
        await conn.execute(
            "CREATE TABLE public.yt_oy_product_match (match_id bigint PRIMARY KEY, "
            "oy_option_id text, match_reason text);"
            "INSERT INTO public.yt_oy_product_match VALUES (1, NULL, 'old note')"
        )
        policy = fixture_policy()
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            catalog = await snapshot_catalog(conn)
        p, s = product("p2"), shade("p2")
        proposal = batch(
            catalog,
            change(
                "products",
                "insert",
                {"id": "p2"},
                {k: v for k, v in p.items() if k not in ("id", "search_text")},
                EVIDENCE,
            ),
            change(
                "shades",
                "insert",
                {"product_id": "p2", "id": "s1"},
                {k: v for k, v in s.items() if k not in ("product_id", "id")},
                EVIDENCE,
            ),
            change(
                "shades", "update", {"product_id": "p1", "id": "s1"}, {"name": "Coral"}, EVIDENCE
            ),
            change(
                "yt_oy_product_match", "update", {"match_id": 1}, {"oy_option_id": "o1"}, EVIDENCE
            ),
        )
        notes = [
            {
                "table": "yt_oy_product_match",
                "key": {"match_id": 1},
                "values": {"match_reason": "old note; reviewed"},
            }
        ]
        report = {
            "reports": {
                "video": {
                    "planned": [
                        {
                            "table": "yt_oy_product_match",
                            "operation": "update",
                            "key": {"match_id": 1},
                            "changed_fields": ["oy_option_id"],
                        },
                    ]
                }
            }
        }
        ops, expected = build_operations({"catalog": catalog}, proposal, report, notes)
        require(
            [(o["table"], o["operation"]) for o in ops]
            == [
                ("products", "update"),
                ("products", "insert"),
                ("shades", "update"),
                ("shades", "insert"),
                ("yt_oy_product_match", "update"),
            ],
            f"Unexpected operations: {[(o['table'], o['operation']) for o in ops]}",
        )
        kwargs = {"database": SOURCE_DB, "expected_catalog": expected}
        start = await manifest(conn)

        proof, _ = await apply_operations(conn, ops, start, policy, commit=False, **kwargs)
        require(proof["rollback_verified"], "Preview proof missing rollback")
        now = await manifest(conn)
        require(
            {**now, "captured_at": None} == {**start, "captured_at": None},
            "Preview changed the fixture",
        )
        print("PASS: preview wrote, verified and rolled back; fixture unchanged")

        await conn.execute("UPDATE public.products SET price_krw=price_krw+1 WHERE id='p1'")
        await expect_failure(
            apply_operations(conn, ops, start, policy, commit=True, **kwargs), "changed since"
        )
        await conn.execute("UPDATE public.products SET price_krw=price_krw-1 WHERE id='p1'")
        print("PASS: a common-data change after check blocks the write")

        holder = await connect()
        try:
            await holder.fetchval("SELECT pg_advisory_lock($1)", ADVISORY_LOCK)
            await expect_failure(
                apply_operations(conn, ops, start, policy, commit=True, **kwargs),
                "Another local ingest",
            )
            await holder.fetchval("SELECT pg_advisory_unlock($1)", ADVISORY_LOCK)
        finally:
            await holder.close()
        print("PASS: a concurrent ingest is blocked by the advisory lock")

        broken = copy.deepcopy(ops)
        broken[-1]["row"]["oy_option_id"] = None
        broken[-1]["fields"].append("missing_column")
        try:
            await apply_operations(conn, broken, start, policy, commit=True, **kwargs)
        except (ValueError, asyncpg.PostgresError):
            pass
        else:
            raise RuntimeError("Expected a failed write")
        require(
            await conn.fetchval("SELECT count(*) FROM public.products") == 1,
            "Failed write left rows behind",
        )
        print("PASS: a failing last write rolls back every earlier write")

        await conn.execute("INSERT INTO public.members(favorite_product,note) VALUES ('p1','app')")
        result, before = await apply_operations(
            conn, ops, start, policy, commit=True, before_path=before_path, **kwargs
        )
        require(result["committed"] and result["independent_audit_verified"], "Apply unverified")
        saved = json.loads(before_path.read_text(encoding="utf-8"))
        require(
            saved == before
            and saved['products|["p2"]'] is None
            and saved['shades|["p1", "s1"]']["name"] == "Red"
            and saved["yt_oy_product_match|[1]"]["match_reason"] == "old note",
            "Previous values not saved",
        )
        row = await conn.fetchrow(
            "SELECT oy_option_id, match_reason FROM public.yt_oy_product_match WHERE match_id=1"
        )
        require(tuple(row) == ("o1", "old note; reviewed"), "Update-only row not written")
        require(
            await conn.fetchval("SELECT count(*) FROM public.members") == 2, "Runtime rows changed"
        )
        print("PASS: apply committed despite runtime activity; previous values saved; audit")

        await expect_failure(
            apply_operations(conn, ops, start, policy, commit=True, **kwargs), "changed since"
        )
        print("PASS: the same run cannot be applied twice")
        a.output.write_text(
            json.dumps(
                {"fixture_only": True, "operations": len(ops), "preview": proof, "apply": result},
                indent=2,
            ),
            encoding="utf-8",
        )
    finally:
        try:
            if created:
                require(
                    await conn.fetchval("SELECT current_database()") == SOURCE_DB,
                    "Wrong cleanup DB",
                )
                await conn.execute(
                    "DROP TABLE IF EXISTS public.yt_oy_product_match, public.members, "
                    "public.shades, public.products, public.alembic_version"
                )
        finally:
            await conn.close()
    print("PASS: fixture cleaned; official DB/AWS never accessed:", a.output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    asyncio.run(run(p.parse_args()))
