"""Opt-in PostgreSQL integration check on a NEW, empty, disposable fixture DB.

Never connects to vishue_db or RDS; fixture rows are invented, not copied data.
Run only after creating the dedicated vishue_rds_sync_fixture database.
"""

from __future__ import annotations

import asyncio
import getpass

from compare_manifests import require
from row_inventory import collect_tables, table_columns
from row_plan import build_plan, make_scope, table_hash

from db_cutover_manifest import digest, ident, schema_fingerprints

DB = "vishue_rds_sync_fixture"
TABLES = ("product", "member", "mixed", "alembic_version")
POLICY = {
    "policy_version": 1,
    "schema": "public",
    "reviewed_revision": "0044",
    "status": "draft_for_team_review_read_only",
    "groups": [
        {
            "kind": kind,
            "treatment": treatment,
            "reason": "synthetic test fixture",
            "tables": [table],
        }
        for table, kind, treatment in (
            ("product", "data", "candidate"),
            ("member", "runtime", "preserve"),
            ("mixed", "data", "manual_review"),
            ("alembic_version", "system", "check_only"),
        )
    ],
}


async def set_state(conn, side, target_only=False):
    require(await conn.fetchval("SELECT current_database()") == DB, "Wrong fixture DB")
    # Only synthetic tables created in the unique empty fixture DB below.
    async with conn.transaction():
        await conn.execute("TRUNCATE public.product, public.member")
        if side == "local":
            values = [
                ("p1", "s1", "로즈", 15000, None, '{"finish":"gloss"}'),
                ("p1", "s2", "Plum", 10000, "", '{"finish":"matte"}'),
            ]
        else:
            values = [("p1", "s1", "로즈", 20000, "", '{"finish":"matte"}')]
            if target_only:
                values.append(("p2", "s4", "Do not delete", 999, None, "{}"))
            await conn.execute("INSERT INTO public.member VALUES ('runtime-only-fictional')")
        await conn.executemany(
            "INSERT INTO public.product VALUES ($1,$2,$3,$4,$5,$6::jsonb)", values
        )


async def manifest(conn, side):
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        require(await conn.fetchval("SHOW transaction_read_only") == "on", "Not read-only")
        tables = {}
        for t in TABLES:
            result = await conn.fetch(f"""SELECT
                encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') AS h
                FROM ONLY public.{ident(t)} AS t""")
            tables["public." + t] = table_hash([row["h"] for row in result])
        return {
            "manifest_version": 1,
            "database": "vishue_db" if side == "local" else "vishue",
            "captured_at": (await conn.fetchval("SELECT transaction_timestamp()")).isoformat(),
            "schemas": ["public"],
            "application_schema_candidates": ["public"],
            "alembic_versions": ["0044"],
            "tables": tables,
            "sequences": {},
            "extensions": {
                r["extname"]: r["extversion"]
                for r in await conn.fetch("SELECT extname,extversion FROM pg_extension")
            },
            "schema_fingerprints": await schema_fingerprints(conn, ["public"]),
        }


async def inventory(conn, scope, side):
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        tables = await collect_tables(conn, scope, side)
        return {
            "inventory_version": 1,
            "scope_sha256": digest(scope),
            "side": side,
            "database": "vishue_db" if side == "local" else "vishue",
            "tables": tables,
            "captured_at": (await conn.fetchval("SELECT transaction_timestamp()")).isoformat(),
        }


async def case(conn, target_only=False):
    await set_state(conn, "local")
    local = await manifest(conn, "local")
    await set_state(conn, "aws", target_only)
    aws = await manifest(conn, "aws")
    scope = make_scope(local, aws, POLICY)
    require(scope["selected_tables"] == ["public.product"], "Wrong fixture scope")
    require(len(scope["preserved_runtime_differences"]) == 1, "Runtime fixture not preserved")
    aws_inv = await inventory(conn, scope, "aws")
    require(
        (await manifest(conn, "aws"))["tables"] == aws["tables"],
        "AWS fixture mutated during capture",
    )
    await set_state(conn, "local")
    local_inv = await inventory(conn, scope, "local")
    require(
        (await manifest(conn, "local"))["tables"] == local["tables"],
        "Local fixture mutated during capture",
    )
    plan = build_plan(scope, POLICY, local_inv, aws_inv)
    require(
        plan["counts"] == {"insert": 1, "update": 1, "target_only": int(target_only)},
        "Bad fixture plan counts",
    )
    require(
        plan["tables"]["public.product"]["pk_columns"] == ["product_id", "shade_id"],
        "Wrong composite PK",
    )
    require(
        plan["tables"]["public.product"]["update_candidates"][0]["changed_columns"]
        == ["price", "notes", "payload"],
        "Wrong changed columns",
    )
    require(
        plan["status"] == ("BLOCKED_TARGET_ONLY" if target_only else "REVIEW_REQUIRED"),
        "Wrong fixture decision",
    )
    print(f"PASS: synthetic PostgreSQL plan {plan['status']} {plan['counts']}")


async def main():
    import asyncpg

    conn = await asyncpg.connect(
        host="127.0.0.1",
        port=15432,
        database=DB,
        user="vishue",
        password=getpass.getpass("Local PostgreSQL password: "),
        server_settings={"timezone": "UTC", "search_path": "pg_catalog,public"},
    )
    created = False
    try:
        require(await conn.fetchval("SELECT current_database()") == DB, "Wrong fixture DB")
        existing = await conn.fetchval("""SELECT count(*) FROM pg_class c
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind IN ('r','p','m','v','f','S')""")
        require(existing == 0, "Fixture DB must be empty; refuses reuse of populated database")
        async with conn.transaction():
            await conn.execute("""CREATE TABLE public.product (
                product_id text NOT NULL, shade_id text NOT NULL, name text NOT NULL, price integer,
                notes text, payload jsonb, PRIMARY KEY(product_id,shade_id));
                CREATE TABLE public.member (id text PRIMARY KEY);
                CREATE TABLE public.mixed (id text);
                CREATE TABLE public.alembic_version (version_num text PRIMARY KEY);
                INSERT INTO public.alembic_version VALUES ('0044');""")
        created = True
        await case(conn)
        await case(conn, target_only=True)
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            try:
                await table_columns(conn, "public.mixed")
            except ValueError as exc:
                require("PK/column" in str(exc), "Unexpected no-PK error")
            else:
                raise RuntimeError("Expected no-PK table to be rejected")
        print("PASS: no-PK fixture rejected")
    finally:
        if created:
            require(await conn.fetchval("SELECT current_database()") == DB, "Wrong cleanup DB")
            await conn.execute(
                "DROP TABLE public.product, public.member, public.mixed, public.alembic_version"
            )
            print("Fixture tables cleaned up (dedicated fixture database only)")
        await conn.close()
    print("PASS: real PostgreSQL digest/plan integration; no official DB or AWS access")


if __name__ == "__main__":
    asyncio.run(main())
