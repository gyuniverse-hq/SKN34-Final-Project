"""Run the production apply logic end to end on the two dedicated, empty fixture DBs.

The same run_target/export_rows code used by the AWS Job runs here with the fixture
environment, so runtime-table tolerance, drift blocking, advisory locking, commit,
independent audit, cache clearing and replay blocking are tested on real PostgreSQL.
The official local DB and AWS are never accessed.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import time
from pathlib import Path

from compare_manifests import flatten_policy, require
from delta_package import FIXTURE_DB, SOURCE_DB, TARGET_DB, validate_package
from production import (
    ADVISORY_LOCK,
    CACHE_PREFIXES,
    WRITE_SETTINGS,
    export_rows,
    run_target,
    sequence_owners,
    split_state,
)
from row_plan import build_plan, make_scope, write_json
from verify_delta_preview_pg import (
    POLICY,
    confirm_empty,
    expect_failure,
    inventory,
    setup,
    snapshot,
)

SNAPSHOT_ID = "fixture-before-sync"


class FakeCache:
    def __init__(self):
        self.calls = []

    async def delete_prefix(self, prefix):
        self.calls.append(prefix)
        return 1


async def checked_state(conn, side):
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        owners = await sequence_owners(conn)
        return split_state(await snapshot(conn, side), flatten_policy(POLICY), owners)


async def run(a):
    import asyncpg

    require(not a.output.exists(), "Choose a new proof output path")
    pw = getpass.getpass("Local PostgreSQL password: ")
    conns, created = {}, []

    async def connect(name):
        return await asyncpg.connect(
            host="127.0.0.1",
            port=15432,
            database=name,
            user="vishue",
            password=pw,
            server_settings=WRITE_SETTINGS,
            command_timeout=600,
        )

    try:
        for side, name in FIXTURE_DB.items():
            conns[side] = await connect(name)
            await confirm_empty(conns[side], side)
        for side, conn in conns.items():
            await setup(conn, side)
            created.append(side)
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
        require(plan["status"] == "REVIEW_REQUIRED", "Expected a reviewable plan")
        times["plan"] = time.perf_counter() - start

        start = time.perf_counter()
        async with src.transaction(isolation="repeatable_read", readonly=True):
            package = await export_rows(
                src, scope, POLICY, local_inv, aws_inv, "fixture", SOURCE_DB
            )
        validate_package(package, scope, POLICY, local_inv, aws_inv, "fixture")
        times["package"] = time.perf_counter() - start
        print("PASS: package exported with the production export path:", package["body"]["counts"])

        kwargs = {"environment": "fixture", "actual_db": TARGET_DB}
        before_checked, before_runtime = await checked_state(dst, "aws")
        start = time.perf_counter()
        proof = await run_target(dst, package, scope, POLICY, commit=False, **kwargs)
        times["preview"] = time.perf_counter() - start
        require(proof["rollback_verified"], "Preview proof missing rollback")
        require(
            await checked_state(dst, "aws") == (before_checked, before_runtime),
            "Preview changed the target",
        )
        print("PASS: preview applied, compared and rolled back; target unchanged")

        await dst.execute("UPDATE public.products SET price=price+1 WHERE id='p1'")
        await expect_failure(
            run_target(
                dst,
                package,
                scope,
                POLICY,
                commit=True,
                proof=proof,
                snapshot_id=SNAPSHOT_ID,
                cache=FakeCache(),
                **kwargs,
            ),
            "Target baseline",
        )
        await dst.execute("UPDATE public.products SET price=price-1 WHERE id='p1'")
        print("PASS: drift in common data blocks apply")

        holder = await connect(TARGET_DB)
        try:
            await holder.fetchval("SELECT pg_advisory_lock($1)", ADVISORY_LOCK)
            await expect_failure(
                run_target(
                    dst,
                    package,
                    scope,
                    POLICY,
                    commit=True,
                    proof=proof,
                    snapshot_id=SNAPSHOT_ID,
                    cache=FakeCache(),
                    **kwargs,
                ),
                "advisory lock",
            )
            await holder.fetchval("SELECT pg_advisory_unlock($1)", ADVISORY_LOCK)
        finally:
            await holder.close()
        print("PASS: concurrent sync run blocked by advisory lock")

        await dst.execute(
            "CREATE RULE fixture_side_effect AS ON UPDATE TO public.products DO ALSO NOTIFY x"
        )
        await expect_failure(
            run_target(
                dst,
                package,
                scope,
                POLICY,
                commit=True,
                proof=proof,
                snapshot_id=SNAPSHOT_ID,
                cache=FakeCache(),
                **kwargs,
            ),
            "Rewrite rule",
        )
        await dst.execute("DROP RULE fixture_side_effect ON public.products")
        print("PASS: rewrite rule on a target table blocks apply")

        await expect_failure(
            run_target(
                dst,
                package,
                scope,
                POLICY,
                commit=True,
                proof=proof,
                snapshot_id=None,
                cache=FakeCache(),
                **kwargs,
            ),
            "snapshot",
        )
        print("PASS: apply without an RDS snapshot id is refused")

        # Simulated app activity between preview and apply: a new runtime row.
        await dst.execute(
            "INSERT INTO public.members(favorite_product,note) VALUES ('p1','app activity')"
        )
        cache = FakeCache()
        start = time.perf_counter()
        result = await run_target(
            dst,
            package,
            scope,
            POLICY,
            commit=True,
            proof=proof,
            snapshot_id=SNAPSHOT_ID,
            cache=cache,
            **kwargs,
        )
        times["apply_audit_cache"] = time.perf_counter() - start
        require(result["committed"] and result["independent_audit_verified"], "Apply not verified")
        require(cache.calls == list(CACHE_PREFIXES) and result["cache"]["cleared"], "Cache")
        print("PASS: apply committed despite runtime activity; independent audit; caches cleared")

        src_checked, _ = await checked_state(src, "local")
        dst_checked, dst_runtime = await checked_state(dst, "aws")
        require(src_checked["tables"] == dst_checked["tables"], "Common data differs after apply")
        require(
            await dst.fetchval("SELECT count(*) FROM public.members") == 2,
            "Runtime rows not preserved",
        )
        print("PASS: common data equals source; both runtime rows preserved")

        await expect_failure(
            run_target(
                dst,
                package,
                scope,
                POLICY,
                commit=True,
                proof=proof,
                snapshot_id=SNAPSHOT_ID,
                cache=FakeCache(),
                **kwargs,
            ),
            "Target baseline",
        )
        print("PASS: same package replay blocked")
        write_json(
            a.output,
            {
                "fixture_only": True,
                "counts": package["body"]["counts"],
                "package_sha256": package["sha256"],
                "preview_proof": proof,
                "apply_result": result,
                "seconds": {k: round(v, 3) for k, v in times.items()},
            },
        )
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
    print("PASS: fixtures cleaned; official DB/AWS never accessed:", a.output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    asyncio.run(run(p.parse_args()))
