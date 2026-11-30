"""End-to-end committed apply on two isolated synthetic DBs, with cleanup."""

from __future__ import annotations

import argparse
import asyncio
import copy
import getpass
import json
import time
from pathlib import Path

from apply_fixture import CONFIRM, apply_fixture
from compare_manifests import require
from db_cutover_manifest import digest
from delta_package import FIXTURE_DB, assert_state, export_fixture, preview_fixture
from row_inventory import SETTINGS
from row_plan import build_plan, make_scope, write_json
from verify_delta_preview_pg import (
    POLICY,
    confirm_empty,
    expect_failure,
    inventory,
    setup,
    snapshot,
)

BENCH_PRODUCTS = 9037
BENCH_SHADES = 11230
BENCH_PER_KIND = 11


def benchmark_rows():
    """Invented catalog at a similar row count, not a copy of project data."""
    products = [
        (
            f"fixture-p-{i:05d}",
            f"Fixture product {i}",
            10000 + i % 100,
            None if i % 2 else "",
            json.dumps({"fixture_index": i, "finish": "synthetic"}),
        )
        for i in range(1, BENCH_PRODUCTS + 1)
    ]
    shades = [
        (
            f"fixture-p-{(i - 1) % BENCH_PRODUCTS + 1:05d}",
            f"fixture-s-{i:05d}",
            "#AABBCC",
            None if i % 2 else '{"source":"synthetic"}',
        )
        for i in range(1, BENCH_SHADES + 1)
    ]
    return products, shades


async def add_benchmark_rows(conn, side):
    require(
        await conn.fetchval("SELECT current_database()") == FIXTURE_DB[side],
        "Wrong benchmark fixture",
    )
    products, shades = benchmark_rows()
    async with conn.transaction():
        await conn.executemany(
            "INSERT INTO public.products VALUES ($1,$2,$3,$4,$5::jsonb)", products
        )
        await conn.executemany("INSERT INTO public.shades VALUES ($1,$2,$3,$4::jsonb)", shades)
        if side == "local":
            product_keys = [r[0] for r in products[:BENCH_PER_KIND]]
            shade_keys = [r[1] for r in shades[:BENCH_PER_KIND]]
            require(
                await conn.execute(
                    "UPDATE public.products SET price=price+123 WHERE id=ANY($1::text[])",
                    product_keys,
                )
                == f"UPDATE {BENCH_PER_KIND}",
                "Synthetic product update count",
            )
            require(
                await conn.execute(
                    "UPDATE public.shades SET hex='#DDBB88' WHERE id=ANY($1::text[])", shade_keys
                )
                == f"UPDATE {BENCH_PER_KIND}",
                "Synthetic shade update count",
            )
            new_products = [
                (f"fixture-new-{i:02d}", f"New fixture {i}", 12000 + i, None, "{}")
                for i in range(BENCH_PER_KIND)
            ]
            new_shades = [(r[0], "new-shade", "#112233", None) for r in new_products]
            await conn.executemany(
                "INSERT INTO public.products VALUES ($1,$2,$3,$4,$5::jsonb)", new_products
            )
            await conn.executemany(
                "INSERT INTO public.shades VALUES ($1,$2,$3,$4::jsonb)", new_shades
            )
        else:
            await conn.executemany(
                "INSERT INTO public.members(favorite_product,note) VALUES ($1,$2)",
                [(r[0], "protected synthetic") for r in products[:20]],
            )


async def run(a):
    import asyncpg

    require(not a.output.exists(), "Choose a new proof output path")
    pw = getpass.getpass("Local PostgreSQL password: ")
    settings = {k: v for k, v in SETTINGS.items() if k != "default_transaction_read_only"}
    conns = {}
    created = []
    try:
        for side, name in FIXTURE_DB.items():
            conns[side] = await asyncpg.connect(
                host="127.0.0.1",
                port=15432,
                database=name,
                user="vishue",
                password=pw,
                server_settings=settings,
                command_timeout=600,
            )
            await confirm_empty(conns[side], side)
        setup_start = time.perf_counter()
        for side, conn in conns.items():
            await setup(conn, side)
            created.append(side)
            if a.benchmark_48:
                await add_benchmark_rows(conn, side)
        setup_seconds = time.perf_counter() - setup_start
        workflow_start = time.perf_counter()
        src, dst = conns["local"], conns["aws"]
        times = {}
        start = time.perf_counter()
        local, target = await snapshot(src, "local"), await snapshot(dst, "aws")
        scope = make_scope(local, target, POLICY)
        local_inv, aws_inv = (
            await inventory(src, scope, "local"),
            await inventory(dst, scope, "aws"),
        )
        plan = build_plan(scope, POLICY, local_inv, aws_inv)
        count = 2 + 2 * BENCH_PER_KIND if a.benchmark_48 else 2
        require(
            plan["counts"] == {"insert": count, "update": count, "target_only": 0},
            "Wrong fixture plan",
        )
        print(
            f"Fixture change plan: {count} INSERT, {count} UPDATE; tables: "
            f"products {local['tables']['public.products']['rows']}, "
            f"shades {local['tables']['public.shades']['rows']}"
        )
        times["snapshot_and_plan_seconds"] = time.perf_counter() - start
        start = time.perf_counter()
        async with src.transaction(isolation="repeatable_read", readonly=True):
            package = await export_fixture(src, scope, POLICY, local_inv, aws_inv)
        times["package_seconds"] = time.perf_counter() - start
        start = time.perf_counter()
        preview = await preview_fixture(dst, package, scope, POLICY, local_inv, aws_inv)
        times["preview_and_rollback_seconds"] = time.perf_counter() - start
        assert_state(await snapshot(dst, "aws"), target, "Before commit fixture")
        print("PASS: plan, package, preview proof; rollback confirmed before commit")

        await expect_failure(
            apply_fixture(dst, package, None, scope, POLICY, local_inv, aws_inv, CONFIRM),
            "proof required",
        )
        wrong = copy.deepcopy(preview)
        wrong["package_sha256"] = digest("different package")
        await expect_failure(
            apply_fixture(dst, package, wrong, scope, POLICY, local_inv, aws_inv, CONFIRM),
            "does not match",
        )
        assert_state(await snapshot(dst, "aws"), target, "No proof no writes")
        print("PASS: missing/mismatched preview proof blocked")

        # Hold a conflicting lock using another connection to the *fixture only*.
        lock_conn = await asyncpg.connect(
            host="127.0.0.1",
            port=15432,
            database=FIXTURE_DB["aws"],
            user="vishue",
            password=pw,
            server_settings=settings,
            command_timeout=30,
        )
        try:
            async with lock_conn.transaction():
                require(
                    await lock_conn.fetchval("SELECT current_database()") == FIXTURE_DB["aws"],
                    "Wrong lock fixture",
                )
                await lock_conn.execute("LOCK TABLE public.products IN SHARE ROW EXCLUSIVE MODE")
                try:
                    await apply_fixture(
                        dst, package, preview, scope, POLICY, local_inv, aws_inv, CONFIRM
                    )
                except asyncpg.LockNotAvailableError:
                    pass
                else:
                    raise RuntimeError("Expected existing writer lock to block fixture apply")
        finally:
            await lock_conn.close()
        assert_state(await snapshot(dst, "aws"), target, "Lock conflict target unchanged")
        print("PASS: concurrent fixture writer lock blocks apply")

        await dst.execute("UPDATE public.products SET price=19999 WHERE id='p1'")
        stale = await snapshot(dst, "aws")
        await expect_failure(
            apply_fixture(dst, package, preview, scope, POLICY, local_inv, aws_inv, CONFIRM),
            "Apply target baseline",
        )
        assert_state(await snapshot(dst, "aws"), stale, "Stale apply left target unchanged")
        await dst.execute("UPDATE public.products SET price=20000 WHERE id='p1'")
        assert_state(await snapshot(dst, "aws"), target, "Fixture restored before commit")
        print("PASS: stale target blocked before apply")

        start = time.perf_counter()
        applied = await apply_fixture(
            dst, package, preview, scope, POLICY, local_inv, aws_inv, CONFIRM
        )
        times["apply_and_independent_audit_seconds"] = time.perf_counter() - start
        require(
            applied["committed"] and applied["independent_audit_verified"],
            "Commit not independently verified",
        )
        assert_state(await snapshot(dst, "aws"), package["body"]["after"], "Committed fixture")
        print(
            f"PASS: {count} inserts and {count} updates COMMITTED in target fixture; "
            "independent audit matched"
        )

        start = time.perf_counter()
        final_local, final_target = await snapshot(src, "local"), await snapshot(dst, "aws")
        assert_state(final_local, local, "Read-only source unchanged")
        final = make_scope(final_local, final_target, POLICY)
        require(
            final["status"] == "NO_DATA_CHANGES" and not final["all_drifted_candidates"],
            "Final common-data drift",
        )
        require(
            final_target["tables"]["public.members"] == target["tables"]["public.members"]
            and final_target["sequences"] == target["sequences"],
            "Runtime fixture or sequence changed",
        )
        times["final_compare_seconds"] = time.perf_counter() - start
        print("PASS: final common-data parity; runtime FK and sequence preserved")

        await expect_failure(
            apply_fixture(dst, package, preview, scope, POLICY, local_inv, aws_inv, CONFIRM),
            "Apply target baseline",
        )
        assert_state(
            await snapshot(dst, "aws"), final_target, "Replay left committed data unchanged"
        )
        print("PASS: same package replay blocked; no duplicate insert")
        report = {
            "fixture_only": True,
            "benchmark_48": a.benchmark_48,
            "initial_table_counts": {
                side: {
                    t: m["tables"][t]["rows"]
                    for t in ("public.products", "public.shades", "public.members")
                }
                for side, m in (("local", local), ("target", target))
            },
            "package": package,
            "preview": preview,
            "apply": applied,
            "final_scope": final,
            "synthetic_timings_seconds": times,
            "normal_path_measured_seconds": sum(times.values()),
            "fixture_setup_seconds": setup_seconds,
            "verification_wall_seconds_excluding_setup_cleanup": time.perf_counter()
            - workflow_start,
            "output_artifact_count": 1,
            "new_per_run_script_count": 0,
            "note": (
                "Invented changes and reduced-column synthetic schema, local connections only. "
                "Not comparable to historical production runtime, and no production approval."
            ),
        }
        write_json(a.output, report)
    finally:
        for side, conn in conns.items():
            try:
                if side in created:
                    require(
                        await conn.fetchval("SELECT current_database()") == FIXTURE_DB[side],
                        "Wrong cleanup DB",
                    )
                    await conn.execute(
                        "DROP TABLE public.members, public.shades, public.products, "
                        "public.mixed, public.alembic_version"
                    )
            finally:
                await conn.close()
    print("PASS: isolated fixtures cleaned; no official DB or AWS access:", a.output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument(
        "--benchmark-48",
        action="store_true",
        help="48 synthetic changes at catalog-like row counts",
    )
    asyncio.run(run(p.parse_args()))
