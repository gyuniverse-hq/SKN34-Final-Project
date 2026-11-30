# ruff: noqa: E501
"""Read-only PostgreSQL migration manifest: compare application rows, schema and sequences.

The output contains table names, counts and hashes, not member records, vectors or credentials.
Run on the frozen source and the restored target before enabling writers.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import os
import ssl
from pathlib import Path


def digest(value):
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def ident(s):
    return '"' + s.replace('"', '""') + '"'


async def schema_fingerprints(conn, schemas):
    queries = {
        "relations": """SELECT n.nspname AS schema,c.relname AS name,c.relkind,c.relpersistence,
            c.relrowsecurity,c.relforcerowsecurity,CASE WHEN c.relkind='p' THEN pg_get_partkeydef(c.oid) END AS partition_key
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=ANY($1::text[]) AND c.relkind IN ('r','p','v','m','f') ORDER BY 1,2""",
        "columns": """SELECT n.nspname AS schema,c.relname AS name,row_number() over (partition by c.oid order by a.attnum) AS ordinal,a.attname,
            format_type(a.atttypid,a.atttypmod) AS type,a.attnotnull,a.attidentity,a.attgenerated,
            pg_get_expr(d.adbin,d.adrelid) AS default_expression,co.collname AS collation
            FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
            LEFT JOIN pg_collation co ON co.oid=a.attcollation
            WHERE n.nspname=ANY($1::text[]) AND c.relkind IN ('r','p','v','m','f')
              AND a.attnum>0 AND NOT a.attisdropped ORDER BY 1,2,3""",
        "constraints": """SELECT n.nspname AS schema,c.relname AS name,k.conname,k.contype,k.convalidated,
            pg_get_constraintdef(k.oid,true) AS definition
            FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=ANY($1::text[]) ORDER BY 1,2,3""",
        "indexes": """SELECT n.nspname AS schema,c.relname AS name,i.relname AS index_name,x.indisvalid,
            pg_get_indexdef(i.oid) AS definition
            FROM pg_index x JOIN pg_class c ON c.oid=x.indrelid JOIN pg_class i ON i.oid=x.indexrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=ANY($1::text[]) ORDER BY 1,2,3""",
        "views": """SELECT n.nspname AS schema,c.relname AS name,pg_get_viewdef(c.oid,true) AS definition
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=ANY($1::text[]) AND c.relkind IN ('v','m') ORDER BY 1,2""",
        "functions": """SELECT n.nspname AS schema,p.proname AS name,pg_get_function_identity_arguments(p.oid) AS args,
            pg_get_functiondef(p.oid) AS definition
            FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname=ANY($1::text[]) AND p.prokind IN ('f','p')
            AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass AND d.objid=p.oid
                            AND d.refclassid='pg_extension'::regclass AND d.deptype='e') ORDER BY 1,2,3""",
        "triggers": """SELECT n.nspname AS schema,c.relname AS name,t.tgname,t.tgenabled,pg_get_triggerdef(t.oid,true) AS definition
            FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=ANY($1::text[]) AND NOT t.tgisinternal ORDER BY 1,2,3""",
        "policies": """SELECT schemaname AS schema,tablename AS name,policyname,permissive,roles,cmd,qual,with_check
            FROM pg_policies WHERE schemaname=ANY($1::text[]) ORDER BY 1,2,3""",
        "sequence_definitions": """SELECT n.nspname AS schema,c.relname AS name,format_type(s.seqtypid,NULL) AS type,
            s.seqstart,s.seqincrement,s.seqmax,s.seqmin,s.seqcache,s.seqcycle
            FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=ANY($1::text[]) ORDER BY 1,2""",
    }
    out = {}
    for key, sql in queries.items():
        rows = [dict(r) for r in await conn.fetch(sql, schemas)]
        out[key] = {"count": len(rows), "sha256": digest(rows)}
    return out


async def capture(args):
    import asyncpg

    if args.output.exists():
        raise FileExistsError("Manifest output already exists; use a fresh path")
    connection_ssl = args.sslmode
    if args.ssl_ca:
        if args.sslmode != "verify-full":
            raise ValueError("--ssl-ca requires --sslmode verify-full")
        connection_ssl = ssl.create_default_context(cafile=str(args.ssl_ca))
    password = os.environ.get("PGPASSWORD") or getpass.getpass("PostgreSQL password: ")
    conn = await asyncpg.connect(
        host=args.host,
        port=args.port,
        database=args.database,
        user=args.user,
        password=password,
        ssl=connection_ssl,
        timeout=20,
        command_timeout=args.timeout,
        server_settings={
            "application_name": "vishue_cutover_readonly",
            "default_transaction_read_only": "on",
            "row_security": "off",
            "timezone": "UTC",
            "datestyle": "ISO, YMD",
            "intervalstyle": "iso_8601",
            "bytea_output": "hex",
            "extra_float_digits": "3",
            "search_path": "pg_catalog,public",
        },
    )
    try:
        tx = conn.transaction(isolation="repeatable_read", readonly=True)
        await tx.start()
        try:
            if await conn.fetchval("SHOW transaction_read_only") != "on":
                raise RuntimeError("Expected read-only transaction")
            # Database clock at the beginning of this read-only snapshot (UTC).
            captured_at = (await conn.fetchval("SELECT transaction_timestamp()")).isoformat()
            schemas = sorted(set(args.schema or ["public"]))
            known = {r["nspname"] for r in await conn.fetch("SELECT nspname FROM pg_namespace")}
            if not set(schemas).issubset(known):
                raise ValueError("Requested application schema missing")
            app_schema_candidates = sorted(
                s
                for s in known
                if not s.startswith("pg_")
                and s not in {"information_schema", "rdsadmin", "rds_tools"}
            )
            print("Application schema candidates:", app_schema_candidates)
            versions = [
                r["version_num"]
                for r in await conn.fetch(
                    "SELECT version_num FROM public.alembic_version ORDER BY version_num"
                )
            ]
            extensions = {
                r["extname"]: r["extversion"]
                for r in await conn.fetch(
                    "SELECT extname,extversion FROM pg_extension ORDER BY extname"
                )
            }
            # Only physical ordinary tables and populated materialized views. Partition parents
            # are represented by their leaves; ONLY avoids double-counting inherited rows.
            table_rows = await conn.fetch(
                """SELECT n.nspname,c.relname,c.relkind::text AS relkind,c.relispopulated
                FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=ANY($1::text[])
                AND c.relkind IN ('r','m') ORDER BY 1,2""",
                schemas,
            )
            result = {}
            for t in table_rows:
                name = f"{t['nspname']}.{t['relname']}"
                if t["relkind"] == "m" and not t["relispopulated"]:
                    result[name] = {
                        "rows": None,
                        "sha256": None,
                        "materialized_view_populated": False,
                    }
                    continue
                table = f"{ident(t['nspname'])}.{ident(t['relname'])}"
                relation = f"ONLY {table}" if t["relkind"] == "r" else table
                # Hash rows inside PostgreSQL (no raw data sent to client), then stream sorted
                # hashes. Duplicate rows still count, and ordering differences do not affect hash.
                sql = f"""SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') COLLATE "C" AS row_hash
                         FROM {relation} AS t ORDER BY row_hash"""
                h = hashlib.sha256()
                total = 0
                async for r in conn.cursor(sql, prefetch=1000, timeout=args.timeout):
                    h.update(bytes.fromhex(r["row_hash"]))
                    total += 1
                result[name] = {"rows": total, "sha256": h.hexdigest()}
                print(f"{name}: {total}", flush=True)
            seq = {}
            for r in await conn.fetch(
                """SELECT n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname=ANY($1::text[]) AND c.relkind='S' ORDER BY 1,2""",
                schemas,
            ):
                name = f"{r['nspname']}.{r['relname']}"
                seq[name] = dict(
                    await conn.fetchrow(
                        f"SELECT last_value,is_called FROM {ident(r['nspname'])}.{ident(r['relname'])}"
                    )
                )
            manifest = {
                "manifest_version": 1,
                "captured_at": captured_at,
                "schemas": schemas,
                "application_schema_candidates": app_schema_candidates,
                "server_version": await conn.fetchval("SHOW server_version"),
                "database": await conn.fetchval("SELECT current_database()"),
                "alembic_versions": versions,
                "extensions": extensions,
                "schema_fingerprints": await schema_fingerprints(conn, schemas),
                "tables": result,
                "sequences": seq,
            }
        finally:
            await tx.rollback()
    finally:
        await conn.close()
    with args.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    print("Snapshot captured at:", captured_at)
    print("Migration:", versions, "tables:", len(result), "sequences:", len(seq))
    print("Read-only manifest:", args.output)
    print(
        "Freeze all writers for definitive source/restore comparison, especially nontransactional sequence state."
    )


def compare(args):
    source = json.loads(args.source.read_bytes())
    target = json.loads(args.target.read_bytes())
    keys = ("schemas", "alembic_versions", "schema_fingerprints", "tables", "sequences")
    if source.get("manifest_version") != 1 or target.get("manifest_version") != 1:
        raise ValueError("Unexpected manifest version")
    changed = {}
    for k in keys:
        a, b = source[k], target[k]
        if a == b:
            continue
        if isinstance(a, dict) and isinstance(b, dict):
            changed[k] = {
                "source_only": sorted(a.keys() - b.keys()),
                "target_only": sorted(b.keys() - a.keys()),
                "different": sorted(x for x in a.keys() & b.keys() if a[x] != b[x]),
            }
        else:
            changed[k] = {"source": a, "target": b}
    # RDS can have additional managed extensions. Require every source extension/version
    # to match; report extra target extensions for review without assuming data loss.
    missing_or_changed = {
        k: v for k, v in source["extensions"].items() if target["extensions"].get(k) != v
    }
    extra_extensions = sorted(target["extensions"].keys() - source["extensions"].keys())
    print("Differences:", json.dumps(changed, ensure_ascii=False))
    print("Source extensions missing or version changed:", json.dumps(missing_or_changed))
    print("Target-only extensions:", json.dumps(extra_extensions))
    print(
        "Source/target server version:",
        source["server_version"],
        target["server_version"],
    )
    print("Source/target tables:", len(source["tables"]), len(target["tables"]))
    passed = not changed and not missing_or_changed
    print("PASS" if passed else "REVIEW REQUIRED")
    return 0 if passed else 2


def extract(args):
    lines = args.log.read_text(encoding="utf-8-sig").splitlines()
    begin = [i for i, line in enumerate(lines) if line.strip() == "CUTOVER_MANIFEST_JSON_BEGIN"]
    end = [i for i, line in enumerate(lines) if line.strip() == "CUTOVER_MANIFEST_JSON_END"]
    if len(begin) != 1 or len(end) != 1 or begin[0] >= end[0]:
        raise ValueError("Expected one complete manifest in successful Job logs")
    manifest = json.loads("\n".join(lines[begin[0] + 1 : end[0]]))
    if manifest.get("manifest_version") != 1 or manifest.get("database") != "vishue":
        raise ValueError("Unexpected RDS manifest target or version")
    required = {
        "tables",
        "schemas",
        "sequences",
        "schema_fingerprints",
        "extensions",
        "alembic_versions",
    }
    if not required.issubset(manifest):
        raise ValueError("Incomplete manifest")
    with args.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")
    print("Extracted read-only RDS manifest:", args.output)
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    cap = sub.add_parser("capture")
    cap.add_argument("--host", default="127.0.0.1")
    cap.add_argument("--port", type=int, default=15432)
    cap.add_argument("--database", default="vishue_db")
    cap.add_argument("--user", default="vishue")
    cap.add_argument(
        "--schema",
        action="append",
        help="Application schema; repeat to include additional schemas (default public)",
    )
    cap.add_argument("--sslmode", choices=("disable", "require", "verify-full"), default="disable")
    cap.add_argument("--ssl-ca", type=Path)
    cap.add_argument("--timeout", type=int, default=600)
    cap.add_argument("--output", type=Path, required=True)
    chk = sub.add_parser("compare")
    chk.add_argument("--source", type=Path, required=True)
    chk.add_argument("--target", type=Path, required=True)
    ext = sub.add_parser("extract", help="Extract a successful RDS manifest Job's JSON block")
    ext.add_argument("--log", type=Path, required=True)
    ext.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    if args.command == "capture":
        asyncio.run(capture(args))
        return 0
    if args.command == "extract":
        return extract(args)
    return compare(args)


if __name__ == "__main__":
    raise SystemExit(main())
