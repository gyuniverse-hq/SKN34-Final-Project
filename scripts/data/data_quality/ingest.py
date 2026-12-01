"""Quality-checked changes into the official local DB: ``check``, ``preview``, ``apply``.

Run from backend/api (Windows CMD, RLT = work folder outside the repository):

    uv run --group data python -B ../../scripts/data/data_quality/ingest.py check --batch <file>
    (fill reviewer, reviewed_at and every basis in the run's review.json)
    uv run --group data python -B ../../scripts/data/data_quality/ingest.py preview
    uv run --group data python -B ../../scripts/data/data_quality/ingest.py apply

Then reflect the result to AWS with ``scripts/data/rds_sync/sync.py plan/preview/apply``.

Scope:
- products / shades: INSERT and UPDATE (the catalog gate checks whole products and derives
  search_text, which is written too).
- video-mapping, look, tag and troubleshooting tables: UPDATE of quality-checked columns,
  plus the NOTE_COLUMNS free-text notes. New rows there need columns the gates do not check,
  so they keep using the existing loaders.
- Never: deletes, PK changes, Olive Young raw tables, runtime/system tables.

Every REVIEW finding (and every note change) needs a written basis. ``preview`` always rolls
back; ``apply`` needs the matching preview and a typed confirmation, saves the touched rows'
previous values, audits independently and lists catalog rows the seed file must follow.
Runtime tables (table_policy.json ``preserve``) may change meanwhile, as in the AWS sync.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from capture_catalog_baseline import DATABASE, HOST, PORT, USER
from capture_catalog_baseline import capture as capture_catalog
from capture_troubleshooting_baseline import capture as capture_troubleshooting
from capture_video_baseline import capture as capture_video
from combined_quality_gate import KIND, review_combined, validate_combined_baseline
from quality_gate import KEYS as CATALOG_KEYS
from quality_gate import VERSION, digest, load, require, review_changes
from troubleshooting_rules import PRIMARY_KEYS as TROUBLE_KEYS
from video_gate import REFERENCES
from video_rules import PRIMARY_KEYS as VIDEO_KEYS

RDS_SYNC = Path(__file__).resolve().parents[1] / "rds_sync"
if str(RDS_SYNC) not in sys.path:
    sys.path.insert(0, str(RDS_SYNC))

from compare_manifests import flatten_policy  # noqa: E402
from compare_manifests import load as load_policy  # noqa: E402
from production import (  # noqa: E402
    WRITE_SETTINGS,
    assert_checked,
    capture_db_state,
    guard_side_effects,
    sequence_owners,
)

UPDATE_ONLY = {
    **{t: k for t, k in VIDEO_KEYS.items() if t not in REFERENCES},
    **TROUBLE_KEYS,
}
# Free-text notes the gates do not check; each note change becomes its own review item.
NOTE_COLUMNS = {"yt_oy_product_match": frozenset({"match_reason", "rule_version"})}
BLOCKING_CODES = {"legacy_issue", "search_projection_order_ambiguous"}
# The app's catalog lock (seed_catalog, admin catalog/stock writes): never write products
# while a seed reload or admin catalog change is running, and the reverse.
ADVISORY_LOCK = 7284732
CONFIRM = "apply-reviewed-changes-to-local-db"
CODEBOOK = Path("seed/look_tag_codebook_v3.json")
SEED = Path("seed/catalog.json")
POLICY = RDS_SYNC / "table_policy.json"
SEED_FIELDS = {
    "products": {
        "brand": "brand",
        "name": "name",
        "nameKo": "name_ko",
        "category": "category",
        "makeupZone": "makeup_zone",
        "texture": "texture",
        "priceKRW": "price_krw",
        "volume": "volume",
        "description": "description",
        "keyIngredients": "key_ingredients",
        "tags": "tags",
        "searchKeyword": "search_keyword",
    },
    "shades": {
        "name": "name",
        "hex": "hex",
        "measureMethod": "measure_method",
        "colorSource": "color_source",
        "colorConfidence": "color_confidence",
    },
}


def pk_of(table):
    if table in CATALOG_KEYS:
        return CATALOG_KEYS[table]
    require(table in UPDATE_ONLY, f"Table not writable by local ingest: {table}")
    return UPDATE_ONLY[table]


def ident(table, key):
    return f"{table}|{json.dumps(list(key), ensure_ascii=False)}"


def quoted(names, prefix=""):
    return ",".join(f'{prefix}"{c}"' for c in names)


# --- input and review ---------------------------------------------------------------------


def split_changes(changes):
    """(changes for the quality gates, note changes). Enforces the scope above."""
    require(isinstance(changes, list) and changes, "Empty change list")
    gate, notes = [], []
    for i, entry in enumerate(changes):
        require(
            isinstance(entry, dict)
            and set(entry) == {"table", "operation", "key", "values", "evidence"},
            f"Change {i}: expected table, operation, key, values, evidence",
        )
        table, values = entry["table"], entry["values"]
        pk_of(table)
        if table not in CATALOG_KEYS:
            require(
                entry["operation"] == "update",
                f"Change {i}: only UPDATE is supported for {table}; use the existing loader",
            )
        require(isinstance(values, dict) and values, f"Change {i}: empty values")
        note = {c: v for c, v in values.items() if c in NOTE_COLUMNS.get(table, ())}
        checked = {c: v for c, v in values.items() if c not in note}
        require(checked, f"Change {i}: a note column cannot be the only change")
        if note:
            require(
                all(v is None or isinstance(v, str) for v in note.values()),
                f"Change {i}: notes must be text or null",
            )
            notes.append({"table": table, "key": entry["key"], "values": note})
        gate.append({**entry, "values": checked})
    return gate, notes


def review_items(report, notes):
    items = [
        {
            "finding_sha256": digest(f),
            "domain": domain,
            "table": f.get("table"),
            "key": f.get("key"),
            "code": f.get("code"),
            "message": f.get("message"),
            "basis": "",
        }
        for domain, rep in report["reports"].items()
        for f in rep.get("findings", [])
        if f["severity"] == "REVIEW"
    ]
    items += [
        {
            "finding_sha256": digest({"note_change": n}),
            "domain": "note",
            "table": n["table"],
            "key": n["key"],
            "code": "note_change",
            "message": "Note text is not quality-checked: "
            + json.dumps(n["values"], ensure_ascii=False),
            "basis": "",
        }
        for n in notes
    ]
    return items


def validate_review(report, notes, review):
    require(report["status"] in ("PASS", "REVIEW_REQUIRED"), f"Quality {report['status']}")
    blocked = sorted(
        {
            f["code"]
            for rep in report["reports"].values()
            for f in rep.get("findings", [])
            if f["code"] in BLOCKING_CODES
        }
    )
    require(not blocked, f"Correct these products before loading: {', '.join(blocked)}")
    require(
        isinstance(review, dict)
        and review.get("report_sha256") == digest(report)
        and all(
            isinstance(review.get(k), str) and review[k].strip()
            for k in ("reviewer", "reviewed_at")
        ),
        "Review sheet must belong to this report and name reviewer and reviewed_at",
    )
    expected = {i["finding_sha256"]: i for i in review_items(report, notes)}
    seen = set()
    for d in review.get("decisions", []):
        sha = d.get("finding_sha256") if isinstance(d, dict) else None
        require(sha in expected and sha not in seen, "Unknown or duplicate review item")
        item = expected[sha]
        require(
            isinstance(d.get("basis"), str) and d["basis"].strip(),
            f"Missing basis: {item['table']} {item['key']} {item['code']}",
        )
        seen.add(sha)
    require(seen == set(expected), f"{len(set(expected) - seen)} review items missing")


# --- operations ---------------------------------------------------------------------------


def catalog_operations(catalog_baseline, changes):
    """Rows/fields from the catalog gate projection, including derived search_text."""
    if not changes:
        return [], {}
    _, after = review_changes(
        catalog_baseline,
        {
            "format_version": VERSION,
            "baseline_sha256": digest(catalog_baseline),
            "changes": changes,
        },
        return_projection=True,
    )
    ops, rows = [], {}
    for table in ("products", "shades"):
        pk = CATALOG_KEYS[table]
        old = {tuple(r[k] for k in pk): r for r in catalog_baseline["tables"][table]}
        new = {tuple(r[k] for k in pk): r for r in after["tables"][table]}
        require(set(old) <= set(new), "Deletion forbidden")
        for key, row in new.items():
            prior = old.get(key)
            fields = (
                sorted(set(row) - set(pk))
                if prior is None
                else sorted(c for c in row if digest(row[c]) != digest(prior[c]))
            )
            if not fields:
                continue
            require(not set(fields) & set(pk), "PK modification forbidden")
            ops.append(
                {
                    "table": table,
                    "operation": "update" if prior else "insert",
                    "key": list(key),
                    "fields": fields,
                    "row": row,
                }
            )
            rows[ident(table, key)] = row
    return ops, rows


def other_operations(report, changes, notes):
    """UPDATEs of the gate-planned changed fields, plus reviewed notes, from the batch."""
    planned = {
        ident(p["table"], [p["key"][k] for k in pk_of(p["table"])]): p["changed_fields"]
        for domain in ("video", "troubleshooting")
        for p in report["reports"].get(domain, {}).get("planned", [])
        if p["operation"] == "update"
    }
    note_by = {
        ident(n["table"], [n["key"][k] for k in pk_of(n["table"])]): n["values"] for n in notes
    }
    ops = []
    for change in changes:
        table = change["table"]
        if table in CATALOG_KEYS:
            continue
        pk = pk_of(table)
        require(set(change["key"]) == set(pk), f"Invalid PK fields for {table}")
        key = [change["key"][k] for k in pk]
        note = note_by.get(ident(table, key), {})
        fields = sorted(set(planned.get(ident(table, key), [])) | set(note))
        if fields:
            row = {**change["key"], **change["values"], **note}
            ops.append(
                {
                    "table": table,
                    "operation": "update",
                    "key": key,
                    "fields": fields,
                    "row": {c: row[c] for c in [*pk, *fields]},
                }
            )
    return ops


def build_operations(baseline, batch, report, notes):
    catalog = [c for c in batch["changes"] if c["table"] in CATALOG_KEYS]
    ops, expected = catalog_operations(baseline["catalog"], catalog)
    ops += other_operations(report, batch["changes"], notes)
    require(ops, "No actual changes to load")
    order = {"products": 0, "shades": 1}  # parents before children
    ops.sort(key=lambda o: (order.get(o["table"], 2), o["table"]))
    return ops, expected


# --- local write --------------------------------------------------------------------------


def where_pk(table, start):
    return " AND ".join(f't."{c}"=${i}' for i, c in enumerate(pk_of(table), start))


async def fetch_row(conn, op):
    raw = await conn.fetchval(
        f'SELECT to_jsonb(t)::text FROM ONLY public."{op["table"]}" t '
        f"WHERE {where_pk(op['table'], 1)}",
        *op["key"],
    )
    return None if raw is None else json.loads(raw)


async def write_and_verify(conn, op):
    table, fields, pk = op["table"], op["fields"], pk_of(op["table"])
    ref = f'public."{table}"'
    payload = json.dumps(op["row"], ensure_ascii=False, allow_nan=False)
    record = f"jsonb_populate_record(NULL::{ref},$1::jsonb)"
    if op["operation"] == "insert":
        names = [*pk, *fields]
        status = await conn.execute(
            f"INSERT INTO {ref} ({quoted(names)}) SELECT {quoted(names, 'r.')} FROM {record} r",
            payload,
        )
        require(status == "INSERT 0 1", f"Expected one insert: {table} {op['key']}")
    else:
        require(op["operation"] == "update", "Unsupported operation")
        assigns = ",".join(f'"{c}"=r."{c}"' for c in fields)
        status = await conn.execute(
            f"UPDATE ONLY {ref} t SET {assigns} FROM {record} r WHERE {where_pk(table, 2)}",
            payload,
            *op["key"],
        )
        require(status == "UPDATE 1", f"Expected one update: {table} {op['key']}")
    same = " AND ".join(f't."{c}" IS NOT DISTINCT FROM r."{c}"' for c in [*pk, *fields])
    ok = await conn.fetchval(
        f"SELECT {same} FROM ONLY {ref} t, {record} r WHERE {where_pk(table, 2)}",
        payload,
        *op["key"],
    )
    require(ok is True, f"Stored values differ from the reviewed values: {table} {op['key']}")


def side_effect_body(ops):
    targets = sorted({f"public.{o['table']}" for o in ops})
    body = {"execution_order": targets, "operations": {t: [] for t in targets}}
    for o in ops:
        body["operations"][f"public.{o['table']}"].append(
            {"operation": o["operation"], "values": dict.fromkeys(o["fields"])}
        )
    return body


def expected_after(manifest, after, targets):
    """The manifest with only the target tables replaced by their new hashes."""
    return {
        **manifest,
        "tables": {**manifest["tables"], **{t: after["tables"][t] for t in targets}},
    }


async def apply_operations(
    conn, ops, manifest, policy_map, *, database, commit, expected_catalog=None, before_path=None
):
    """Write the reviewed rows in one transaction; roll back unless ``commit``.

    Returns (result, before_rows). Runtime (``preserve``) tables may change concurrently;
    everything else must equal ``manifest`` before the write and differ only in the
    target tables afterwards.
    """
    require(not conn.is_in_transaction(), "apply_operations owns the transaction")
    body = side_effect_body(ops)
    targets = body["execution_order"]
    for t in targets:
        require(
            policy_map.get(t, {}).get("treatment") not in (None, "preserve"),
            f"Not a common-data table in table_policy.json: {t}",
        )
    before_rows = {}
    tx = conn.transaction(isolation="repeatable_read")
    await tx.start()
    try:
        require(await conn.fetchval("SELECT current_database()") == database, "Wrong database")
        await conn.execute("SET LOCAL lock_timeout = '5s'")
        require(
            await conn.fetchval("SELECT pg_try_advisory_xact_lock($1)", ADVISORY_LOCK),
            "Another catalog writer (ingest, seed or admin) is running",
        )
        await conn.execute(f"LOCK TABLE {', '.join(targets)} IN SHARE ROW EXCLUSIVE MODE NOWAIT")
        await guard_side_effects(conn, body)
        owners = await sequence_owners(conn)
        assert_checked(
            await capture_db_state(conn, database, database),
            manifest,
            policy_map,
            owners,
            "Local DB changed since check",
        )
        for op in ops:
            before_rows[ident(op["table"], op["key"])] = await fetch_row(conn, op)
            await write_and_verify(conn, op)
        await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        for op in ops:
            want = (expected_catalog or {}).get(ident(op["table"], op["key"]))
            if want is not None:
                require(
                    await fetch_row(conn, op) == want,
                    f"Row differs from the quality projection: {op['table']} {op['key']}",
                )
        after = await capture_db_state(conn, database, database)
        expected = expected_after(manifest, after, targets)
        assert_checked(after, expected, policy_map, owners, "Unexpected side effect")
    except BaseException:
        await tx.rollback()
        raise
    if not commit:
        await tx.rollback()
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            assert_checked(
                await capture_db_state(conn, database, database),
                manifest,
                policy_map,
                owners,
                "Rollback check",
            )
        return {
            "mode": "local_preview_rolled_back",
            "operations": len(ops),
            "rollback_verified": True,
        }, before_rows
    if before_path is not None:  # previous values are on disk before anything is committed
        before_path.write_text(
            json.dumps(before_rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    try:
        await tx.commit()
    except BaseException as exc:
        raise RuntimeError("COMMIT_OUTCOME_UNKNOWN: inspect the local DB; do not retry") from exc
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        assert_checked(
            await capture_db_state(conn, database, database),
            expected,
            policy_map,
            owners,
            "Independent audit",
        )
        for op in ops:
            stored = await fetch_row(conn, op)
            require(
                stored is not None
                and all(digest(stored.get(c)) == digest(op["row"][c]) for c in op["fields"]),
                f"Independent audit: {op['table']} {op['key']}",
            )
    return {
        "mode": "local_applied",
        "operations": len(ops),
        "committed": True,
        "independent_audit_verified": True,
    }, before_rows


# --- seed drift ---------------------------------------------------------------------------


def seed_drift(ops, seed):
    """Touched catalog rows whose seed entry is missing or has different values."""
    products = {p["id"]: p for p in seed["products"]}
    drift = []
    for op in ops:
        table, row = op["table"], op["row"]
        if table not in SEED_FIELDS:
            continue
        product = products.get(row["id"] if table == "products" else row["product_id"])
        item = (
            product
            if table == "products"
            else next(
                (s for s in (product or {}).get("shades", []) if s.get("id") == row["id"]), None
            )
        )
        fields = [
            s
            for s, d in SEED_FIELDS[table].items()
            if d in row and (item is None or digest(item.get(s)) != digest(row[d]))
        ]
        if fields:
            drift.append(
                {"table": table, "key": op["key"], "missing": item is None, "fields": fields}
            )
    return drift


# --- run folder and commands --------------------------------------------------------------


class Run:
    def __init__(self, folder):
        self.folder = folder
        state = folder / "run.json"
        self.state = (
            json.loads(state.read_text(encoding="utf-8"))
            if state.exists()
            else {"run_id": folder.name, "steps": []}
        )

    def path(self, name):
        return self.folder / name

    def write(self, name, value):
        self.path(name).write_text(
            json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def read(self, name):
        return load(self.path(name))

    def record(self, step, seconds, **extra):
        self.state["steps"].append({"step": step, "seconds": round(seconds, 1), **extra})
        self.write("run.json", self.state)
        print(f"  [ok] {step} ({seconds:.0f}s)")


def open_run(a):
    if a.run:
        folder = a.workdir / "ingest-runs" / a.run
        require((folder / "run.json").is_file(), f"Run not found: {a.run}")
        return Run(folder)
    runs = sorted((a.workdir / "ingest-runs").glob("*/run.json"))
    require(runs, "No ingest run found; run 'check' first")
    return Run(runs[-1].parent)


def policy_map():
    return flatten_policy(load_policy(POLICY))


def password():
    return os.environ.get("PGPASSWORD") or getpass.getpass("Local PostgreSQL password: ")


async def connect(secret, readonly):
    import asyncpg

    settings = {**WRITE_SETTINGS, "application_name": "vishue_local_ingest"}
    if readonly:
        settings["default_transaction_read_only"] = "on"
    return await asyncpg.connect(
        host=HOST,
        port=PORT,
        database=DATABASE,
        user=USER,
        password=secret,
        server_settings=settings,
        command_timeout=1800,
    )


async def capture_local(secret, codebook):
    """Combined quality baseline and full manifest from one read-only snapshot."""
    conn = await connect(secret, readonly=True)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            baseline = {
                "format_version": VERSION,
                "kind": KIND,
                "catalog": await capture_catalog(conn),
                "video": await capture_video(conn, codebook),
                "troubleshooting": await capture_troubleshooting(conn),
            }
            validate_combined_baseline(baseline)
            manifest = await capture_db_state(conn, DATABASE, DATABASE)
            owners = await sequence_owners(conn)
    finally:
        await conn.close()
    return baseline, manifest, owners


async def write_local(secret, ops, manifest, policy, **kwargs):
    conn = await connect(secret, readonly=False)
    try:
        return await apply_operations(conn, ops, manifest, policy, database=DATABASE, **kwargs)
    finally:
        await conn.close()


def cmd_check(a):
    require(a.batch.read_bytes()[:3] != b"\xef\xbb\xbf", "Save the batch as UTF-8 without BOM")
    raw = load(a.batch)
    require(
        isinstance(raw, dict)
        and set(raw) <= {"format_version", "changes", "description"}
        and raw.get("format_version") == VERSION,
        "Batch needs format_version 1 and changes",
    )
    gate_changes, notes = split_changes(raw.get("changes"))
    codebook, policy = load(a.codebook), policy_map()
    run = Run(a.workdir / "ingest-runs" / datetime.now().strftime("%Y%m%d-%H%M%S"))
    run.folder.mkdir(parents=True)
    t = time.perf_counter()
    baseline, manifest, owners = asyncio.run(capture_local(password(), codebook))
    assert_checked(manifest, manifest, policy, owners, "Table policy")
    run.record("local snapshot (read-only)", time.perf_counter() - t)
    t = time.perf_counter()
    batch = {
        "format_version": VERSION,
        "baseline_sha256": digest(baseline),
        "changes": gate_changes,
    }
    report = review_combined(baseline, batch, codebook)
    for name, value in (
        ("input.json", raw),
        ("baseline.json", baseline),
        ("local-manifest.json", manifest),
        ("batch.json", batch),
        ("notes.json", notes),
        ("report.json", report),
    ):
        run.write(name, value)
    items = review_items(report, notes)
    run.write(
        "review.json",
        {"report_sha256": digest(report), "reviewer": "", "reviewed_at": "", "decisions": items},
    )
    run.state["result"] = report["status"]
    run.record("quality gates", time.perf_counter() - t, counts=report["counts"])
    print(f"\nRun {run.state['run_id']}: {report['status']} {report['counts']}")
    findings = [(d, f) for d, rep in report["reports"].items() for f in rep.get("findings", [])]
    for domain, f in findings:
        if f["severity"] == "ERROR" or f["code"] in BLOCKING_CODES:
            print(f"  {f['severity']} {domain} {f.get('table')} {f.get('key')}: {f['message']}")
    if report["status"] == "BLOCKED" or any(f["code"] in BLOCKING_CODES for _, f in findings):
        print("Fix the batch or the products above and run check again.")
        return 2
    print(f"Fill reviewer, reviewed_at and {len(items)} basis fields in {run.path('review.json')}")
    print("Next: ingest.py preview")
    return 0


def prepare(run):
    report, review = run.read("report.json"), run.read("review.json")
    baseline, batch = run.read("baseline.json"), run.read("batch.json")
    notes = run.read("notes.json")
    require(
        digest(baseline) == batch["baseline_sha256"] == report["baseline_sha256"],
        "Run files do not belong together",
    )
    require(digest(batch) == report["batch_sha256"], "Batch changed after check")
    validate_review(report, notes, review)
    ops, expected = build_operations(baseline, batch, report, notes)
    package_sha = digest({"operations": ops, "report": digest(report), "review": digest(review)})
    return ops, expected, package_sha


def cmd_preview(a):
    run = open_run(a)
    require(
        run.state.get("result") in ("PASS", "REVIEW_REQUIRED", "PREVIEW_VERIFIED"),
        f"Run {run.state['run_id']} is {run.state.get('result')}",
    )
    ops, expected, package_sha = prepare(run)
    manifest, policy = run.read("local-manifest.json"), policy_map()
    t = time.perf_counter()
    result, _ = asyncio.run(
        write_local(password(), ops, manifest, policy, commit=False, expected_catalog=expected)
    )
    run.write("operations.json", ops)
    run.write("preview-proof.json", {**result, "package_sha256": package_sha})
    run.state["result"] = "PREVIEW_VERIFIED"
    run.record("local preview (rolled back)", time.perf_counter() - t, operations=len(ops))
    counts = {}
    for op in ops:
        name = f"{op['table']} {op['operation']}"
        counts[name] = counts.get(name, 0) + 1
    print(f"\nPreview verified and rolled back: {counts}")
    print("Next: ingest.py apply")
    return 0


def cmd_apply(a):
    run = open_run(a)
    require(run.state.get("result") == "PREVIEW_VERIFIED", "Run preview first")
    ops, expected, package_sha = prepare(run)
    proof = run.read("preview-proof.json")
    require(
        proof.get("package_sha256") == package_sha and proof.get("rollback_verified"),
        "Run preview again: the reviewed changes differ from the previewed ones",
    )
    manifest, policy = run.read("local-manifest.json"), policy_map()
    seed = json.loads(SEED.read_text(encoding="utf-8-sig")) if SEED.is_file() else None
    print(f"Run {run.state['run_id']}: {len(ops)} row changes to the official local DB.")
    print(f"Type '{CONFIRM}' to continue:")
    require(input("> ").strip() == CONFIRM, "Not confirmed; nothing changed")
    t = time.perf_counter()
    result, _ = asyncio.run(
        write_local(
            password(),
            ops,
            manifest,
            policy,
            commit=True,
            expected_catalog=expected,
            before_path=run.path("before-rows.json"),
        )
    )
    drift = None if seed is None else seed_drift(ops, seed)
    run.write("apply-result.json", {**result, "package_sha256": package_sha, "seed_drift": drift})
    run.state["result"] = "APPLIED"
    run.record("local apply (commit, audit)", time.perf_counter() - t, operations=len(ops))
    print(f"\nApplied {len(ops)} row changes; independent audit passed.")
    print(f"Previous values: {run.path('before-rows.json')}")
    if drift is None:
        print("seed/catalog.json not found; seed comparison skipped")
    elif drift:
        print(f"backend/api/seed/catalog.json needs {len(drift)} entries updated (by PR):")
        for d in drift:
            print(f"  {d['table']} {d['key']} {'(missing) ' if d['missing'] else ''}{d['fields']}")
    print("Next: reflect to AWS with ../../scripts/data/rds_sync/sync.py plan")
    return 0


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("command", choices=["check", "preview", "apply"])
    p.add_argument("--batch", type=Path, help="change file (check)")
    p.add_argument("--codebook", type=Path, default=CODEBOOK)
    p.add_argument("--run", help="run id (default: latest)")
    p.add_argument("--workdir", type=Path, default=os.environ.get("RLT"))
    a = p.parse_args()
    require(a.workdir is not None, "Set RLT or --workdir to the work folder outside the repo")
    a.workdir = Path(a.workdir).resolve()
    repo = Path(__file__).resolve().parents[3]
    require(
        a.workdir.is_dir() and not a.workdir.is_relative_to(repo),
        "The work folder must exist outside the repository",
    )
    if a.command == "check":
        require(a.batch is not None, "check needs --batch")
        return cmd_check(a)
    return cmd_preview(a) if a.command == "preview" else cmd_apply(a)


if __name__ == "__main__":
    raise SystemExit(main())
