"""Read-only Phase 2: choose drifted data tables and compare PK/column digests.

This module does not connect to a database, emit row values/SQL or approve an
apply. A target-only key blocks the entire selected batch (no deletes or PK
changes). Inventory capture is delegated to row_inventory.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from compare_manifests import IDENT, SHA256, compare, flatten_policy, load, require

from db_cutover_manifest import digest

ROOT = Path(__file__).resolve().parent
POLICY = ROOT / "table_policy.json"
SIDES = {"local": "vishue_db", "aws": "vishue"}
MAX_ROWS = 25_000
MAX_HASH_CELLS = 225_000  # bound memory, log size and DB work for one batch/side


def write_json(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write("\n")


def make_scope(local, aws, policy, selection=None):
    comparison = compare(local, aws, policy)
    candidates = sorted(r["table"] for r in comparison["table_differences"]["candidate"])
    manual = sorted(r["table"] for r in comparison["table_differences"]["manual_review"])
    if selection is not None:
        require(isinstance(selection, list) and selection, "Empty explicit selection")
        require(len(set(selection)) == len(selection), "Duplicate selected table")
        require(set(selection) <= set(candidates), "Selection must be drifted candidate tables")
        selection = sorted(selection)
    wanted = candidates if selection is None else selection
    blockers = list(comparison["blockers"])
    if manual:
        blockers.append("Manual-review data differs; resolve it before planning")
    if candidates and not (local.get("captured_at") and aws.get("captured_at")):
        blockers.append("Capture both fresh Phase 1 manifests with recorded timestamps")
    if any(sum(m["tables"][t]["rows"] for t in wanted) > MAX_ROWS for m in (local, aws)):
        blockers.append("Selected inventory exceeds row limit; select a smaller table batch")
    status = "BLOCKED" if blockers else "READY_FOR_ROW_INVENTORY" if wanted else "NO_DATA_CHANGES"
    return {
        "scope_version": 1,
        "read_only": True,
        "status": status,
        "policy_sha256": digest(policy),
        "local_manifest": local,
        "aws_manifest": aws,
        "manifest_sha256": {"local": digest(local), "aws": digest(aws)},
        "selection": selection,
        "selected_tables": wanted if status == "READY_FOR_ROW_INVENTORY" else [],
        "all_drifted_candidates": candidates,
        "unplanned_candidates": sorted(set(candidates) - set(wanted))
        if not blockers
        else candidates,
        "manual_review_tables": manual,
        "preserved_runtime_differences": comparison["table_differences"]["preserve"],
        "sequence_differences_review_only": comparison["sequence_differences"],
        "blockers": blockers,
        "note": (
            "A scope requests hash-only reads, not writes or review approval. "
            "It does not certify live parity."
        ),
    }


def validate_scope(scope, policy):
    require(isinstance(scope, dict) and scope.get("scope_version") == 1, "Invalid scope")
    expected = make_scope(
        scope["local_manifest"], scope["aws_manifest"], policy, scope["selection"]
    )
    require(scope == expected, "Scope does not match manifests and the current policy")
    return scope


def table_hash(row_hashes):
    h = hashlib.sha256()
    for value in sorted(row_hashes):
        require(isinstance(value, str) and SHA256.fullmatch(value), "Invalid row digest")
        h.update(bytes.fromhex(value))
    return {"rows": len(row_hashes), "sha256": h.hexdigest()}


def valid_columns(columns):
    return (
        isinstance(columns, list)
        and bool(columns)
        and all(isinstance(c, str) and IDENT.fullmatch(c) for c in columns)
        and len(set(columns)) == len(columns)
    )


def validate_table_inventory(item, expected, table):
    require(
        isinstance(item, dict) and set(item) == {"pk_columns", "columns", "rows"},
        f"Invalid inventory: {table}",
    )
    pk, columns, rows = item["pk_columns"], item["columns"], item["rows"]
    require(
        valid_columns(columns) and valid_columns(pk) and set(pk) <= set(columns),
        f"Missing/invalid primary key: {table}",
    )
    require(
        isinstance(rows, list) and len(rows) == expected["rows"],
        f"Inventory count differs: {table}",
    )
    index = {}
    for entry in rows:
        require(isinstance(entry, list) and len(entry) == 3, f"Invalid digest row: {table}")
        key, row, cells = entry
        require(isinstance(key, str) and SHA256.fullmatch(key), f"Invalid PK digest: {table}")
        require(key not in index, f"Duplicate PK digest: {table}")
        require(isinstance(row, str) and SHA256.fullmatch(row), f"Invalid row digest: {table}")
        require(
            isinstance(cells, list)
            and len(cells) == len(columns)
            and all(isinstance(v, str) and SHA256.fullmatch(v) for v in cells),
            f"Invalid column digests: {table}",
        )
        index[key] = (row, cells)
    require(
        table_hash([r[0] for r in index.values()]) == expected,
        f"Table changed since Phase 1 snapshot: {table}",
    )
    return index


def validate_inventory(inv, scope, policy, side):
    validate_scope(scope, policy)
    require(scope["status"] == "READY_FOR_ROW_INVENTORY", "Scope is not ready")
    require(side in SIDES and isinstance(inv, dict), "Invalid inventory side")
    require(
        set(inv)
        == {"inventory_version", "scope_sha256", "side", "database", "captured_at", "tables"},
        "Invalid inventory envelope",
    )
    require(
        inv["inventory_version"] == 1
        and inv["scope_sha256"] == digest(scope)
        and inv["side"] == side
        and inv["database"] == SIDES[side],
        "Inventory belongs to another scope or DB",
    )
    # Captured-at format and a valid UTC value use the Phase 1 validator.
    from compare_manifests import validate_manifest

    require(isinstance(inv["captured_at"], str), "Missing inventory capture time")
    validate_manifest({**scope[f"{side}_manifest"], "captured_at": inv["captured_at"]}, SIDES[side])
    tables = inv["tables"]
    require(
        isinstance(tables, dict) and set(tables) == set(scope["selected_tables"]),
        "Inventory has missing or unexpected tables",
    )
    expected = scope[f"{side}_manifest"]["tables"]
    require(
        sum(len(tables[t]["rows"]) * (len(tables[t]["columns"]) + 2) for t in tables)
        <= MAX_HASH_CELLS,
        "Inventory exceeds hash-cell limit; use smaller batches",
    )
    classifications = flatten_policy(policy)
    require(
        all(classifications[t]["treatment"] == "candidate" for t in tables),
        "Protected table in inventory",
    )
    return {t: validate_table_inventory(item, expected[t], t) for t, item in tables.items()}


def build_plan(scope, policy, local_inventory=None, aws_inventory=None):
    validate_scope(scope, policy)
    common = {
        "plan_version": 1,
        "read_only": True,
        "scope_sha256": digest(scope),
        "manifest_sha256": scope["manifest_sha256"],
        "phase1_snapshot_times": {s: scope[f"{s}_manifest"].get("captured_at") for s in SIDES},
        "unplanned_candidates": scope["unplanned_candidates"],
        "manual_review_tables": scope["manual_review_tables"],
        "preserved_runtime_differences": scope["preserved_runtime_differences"],
        "sequence_differences_review_only": scope["sequence_differences_review_only"],
        "note": (
            "PK and value digests only. No row values, executable SQL, write approval, "
            "sequence correction or deletion."
        ),
    }
    if scope["status"] != "READY_FOR_ROW_INVENTORY":
        require(
            local_inventory is None and aws_inventory is None,
            "No row inventories needed for this scope",
        )
        return {
            **common,
            "status": scope["status"],
            "blockers": scope["blockers"],
            "tables": {},
            "counts": {"insert": 0, "update": 0, "target_only": 0},
        }
    require(
        local_inventory is not None and aws_inventory is not None, "Both row inventories required"
    )
    lhs = validate_inventory(local_inventory, scope, policy, "local")
    rhs = validate_inventory(aws_inventory, scope, policy, "aws")
    tables = {}
    totals = {"insert": 0, "update": 0, "target_only": 0}
    for table in scope["selected_tables"]:
        a, b = lhs[table], rhs[table]
        lmeta, rmeta = local_inventory["tables"][table], aws_inventory["tables"][table]
        columns, pk = lmeta["columns"], lmeta["pk_columns"]
        require(
            columns == rmeta["columns"] and pk == rmeta["pk_columns"],
            f"PK/column metadata mismatch: {table}",
        )
        added = [{"pk_sha256": k, "local_row_sha256": a[k][0]} for k in sorted(a.keys() - b.keys())]
        target_only = [
            {"pk_sha256": k, "aws_row_sha256": b[k][0]} for k in sorted(b.keys() - a.keys())
        ]
        updated = []
        for key in sorted(a.keys() & b.keys()):
            local_row, local_cells = a[key]
            aws_row, aws_cells = b[key]
            changes = [
                col for col, v, w in zip(columns, local_cells, aws_cells, strict=True) if v != w
            ]
            require(
                bool(changes) == (local_row != aws_row), f"Row/column digest disagreement: {table}"
            )
            require(not set(changes) & set(pk), f"PK column changed under same key: {table}")
            if changes:
                updated.append(
                    {
                        "pk_sha256": key,
                        "local_row_sha256": local_row,
                        "aws_row_sha256": aws_row,
                        "changed_columns": changes,
                    }
                )
        counts = {"insert": len(added), "update": len(updated), "target_only": len(target_only)}
        for kind, n in counts.items():
            totals[kind] += n
        tables[table] = {
            "pk_columns": pk,
            "columns": columns,
            "counts": counts,
            "insert_candidates": added,
            "update_candidates": updated,
            "target_only_blocked": target_only,
        }
    blockers = []
    if totals["target_only"]:
        blockers.append(
            "AWS-only PKs detected: deletion/PK replacement is unsupported; "
            "do not apply any part of this batch"
        )
    status = (
        "BLOCKED_TARGET_ONLY"
        if blockers
        else "PARTIAL_REVIEW_REQUIRED"
        if scope["unplanned_candidates"]
        else "REVIEW_REQUIRED"
    )
    return {
        **common,
        "status": status,
        "blockers": blockers,
        "counts": totals,
        "tables": tables,
        "inventory_sha256": {"local": digest(local_inventory), "aws": digest(aws_inventory)},
        "inventory_capture_times": {
            "local": local_inventory["captured_at"],
            "aws": aws_inventory["captured_at"],
        },
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    subs = p.add_subparsers(dest="command", required=True)
    s = subs.add_parser("scope")
    s.add_argument("--local", type=Path, required=True)
    s.add_argument("--aws", type=Path, required=True)
    s.add_argument(
        "--table", action="append", help="Select a qualified drifted candidate table (repeatable)"
    )
    s.add_argument("--output", type=Path, required=True)
    d = subs.add_parser("compare")
    d.add_argument("--scope", type=Path, required=True)
    d.add_argument("--local-inventory", type=Path)
    d.add_argument("--aws-inventory", type=Path)
    d.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    policy = load(POLICY)
    if a.command == "scope":
        report = make_scope(load(a.local), load(a.aws), policy, a.table)
    else:
        report = build_plan(
            load(a.scope),
            policy,
            load(a.local_inventory) if a.local_inventory else None,
            load(a.aws_inventory) if a.aws_inventory else None,
        )
    write_json(a.output, report)
    print(report["status"])
    print("Selected:", report.get("selected_tables", list(report.get("tables", {}))))
    print("Unplanned:", report["unplanned_candidates"])
    print("Blockers:", report["blockers"])
    if "counts" in report:
        print("Candidates:", report["counts"])
    print("READ ONLY; no write approval:", a.output)
    return 0 if report["status"] in {"NO_DATA_CHANGES", "READY_FOR_ROW_INVENTORY"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
