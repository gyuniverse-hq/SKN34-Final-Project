"""Read-only catalog change quality gate; no database connection or writes."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from catalog_rules import storage_types, validate_product

VERSION = 1
RULESET = "catalog-v1"
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_OPERATIONS = 10_000
KEYS = {"products": ("id",), "shades": ("product_id", "id")}
PRODUCT_COLUMNS = {
    "id",
    "position",
    "brand",
    "name",
    "name_ko",
    "category",
    "makeup_zone",
    "texture",
    "price_krw",
    "volume",
    "description",
    "key_ingredients",
    "tags",
    "image_url",
    "search_keyword",
    "search_text",
}
SHADE_COLUMNS = {
    "product_id",
    "id",
    "position",
    "name",
    "hex",
    "measure_method",
    "color_source",
    "color_confidence",
    "finish",
}
COLUMNS = {"products": PRODUCT_COLUMNS, "shades": SHADE_COLUMNS}
DERIVED = {"products": {"search_text"}, "shades": set()}
REVIEW_FIELDS = {
    "products": {
        "brand",
        "name",
        "name_ko",
        "category",
        "price_krw",
        "volume",
        "image_url",
        "description",
        "key_ingredients",
        "tags",
        "makeup_zone",
        "texture",
        "search_keyword",
    },
    "shades": {"name", "hex", "measure_method", "color_source", "color_confidence", "finish"},
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    encoded = json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def load(path):
    require(path.stat().st_size <= MAX_INPUT_BYTES, "Input exceeds file size limit")

    def reject(value):
        raise ValueError(f"Unsupported numeric token: {value}")

    return json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=unique_object, parse_constant=reject
    )


def identity(table, row):
    keys = KEYS[table]
    require(
        all(isinstance(row.get(k), str) and row[k].strip() and len(row[k]) <= 64 for k in keys),
        f"Invalid {table} key",
    )
    return tuple(row[k] for k in keys)


def index_baseline(baseline):
    require(
        isinstance(baseline, dict)
        and set(baseline)
        in ({"format_version", "tables"}, {"format_version", "tables", "capture"}),
        "Invalid baseline envelope",
    )
    require(
        type(baseline["format_version"]) is int and baseline["format_version"] == VERSION,
        "Unsupported baseline version",
    )
    require(
        isinstance(baseline["tables"], dict) and set(baseline["tables"]) == set(KEYS),
        "Baseline must contain both products and shades",
    )
    if "capture" in baseline:
        meta = baseline["capture"]
        require(
            isinstance(meta, dict)
            and set(meta) == {"database", "read_only", "captured_at", "revision", "table_contract"},
            "Invalid baseline capture metadata",
        )
        require(
            meta["database"] == "vishue_db" and meta["read_only"] is True,
            "Unexpected baseline capture target",
        )
        require(
            isinstance(meta["revision"], list)
            and len(meta["revision"]) == 1
            and isinstance(meta["revision"][0], str),
            "Invalid captured revision",
        )
        require(
            isinstance(meta["captured_at"], str) and bool(meta["captured_at"]),
            "Invalid baseline capture time",
        )
        contracts = meta["table_contract"]
        require(
            isinstance(contracts, dict) and set(contracts) == set(KEYS),
            "Invalid captured table contract",
        )
        for table, c in contracts.items():
            require(
                isinstance(c, dict) and set(c) == {"pk", "columns", "constraints"},
                "Malformed captured table contract",
            )
            require(
                c["pk"] == list(KEYS[table]) and isinstance(c["columns"], list),
                "Unexpected captured primary key",
            )
            require(
                all(
                    isinstance(col, dict)
                    and set(col) == {"name", "type", "not_null", "identity", "generated"}
                    for col in c["columns"]
                ),
                "Malformed captured column contract",
            )
            require(
                {col["name"] for col in c["columns"]} == COLUMNS[table]
                and len(c["columns"]) == len(COLUMNS[table]),
                "Unexpected captured columns",
            )
            require(
                not any(col["identity"] or col["generated"] for col in c["columns"]),
                "Unsupported captured identity/generated column",
            )
            require(isinstance(c["constraints"], list), "Malformed captured constraints")
            types, nullable = storage_types(table)
            require(
                all(
                    col["type"] == types[col["name"]]
                    and col["not_null"] is (col["name"] not in nullable)
                    for col in c["columns"]
                ),
                f"{table}: storage type or nullability differs from catalog contract",
            )
            constraints = c["constraints"]
            require(
                all(
                    isinstance(item, dict)
                    and set(item) == {"name", "type", "definition", "validated"}
                    and item["validated"] is True
                    and isinstance(item["definition"], str)
                    for item in constraints
                ),
                f"{table}: malformed or unvalidated constraint",
            )
            definitions = {
                (item["type"], item["definition"].replace('"', "").replace("public.", ""))
                for item in constraints
            }
            required_constraints = {("p", f"PRIMARY KEY ({', '.join(KEYS[table])})")}
            if table == "shades":
                required_constraints.add(
                    ("f", "FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE")
                )
            require(
                definitions == required_constraints and len(constraints) == len(definitions),
                f"{table}: changed constraint contract, review required",
            )
    indexed = {}
    for table, rows in baseline["tables"].items():
        require(isinstance(rows, list), f"Invalid {table} baseline")
        indexed[table] = {}
        for row in rows:
            require(
                isinstance(row, dict) and set(row) == COLUMNS[table],
                f"Unexpected or missing {table} baseline columns",
            )
            key = identity(table, row)
            require(key not in indexed[table], f"Duplicate baseline key: {table} {key}")
            indexed[table][key] = row
    return indexed


def check_evidence(evidence):
    require(
        evidence is None
        or (
            isinstance(evidence, dict)
            and set(evidence) == {"reference", "note"}
            and all(isinstance(v, str) and v.strip() for v in evidence.values())
        ),
        "Evidence must be a nonempty reference/note pair or null",
    )


def review_changes(baseline, batch, validator=validate_product, *, return_projection=False):
    """Project exact changes onto read-only input and inspect affected product aggregates."""
    index = index_baseline(baseline)
    require(
        isinstance(batch, dict) and set(batch) == {"format_version", "baseline_sha256", "changes"},
        "Invalid change envelope",
    )
    require(
        type(batch["format_version"]) is int and batch["format_version"] == VERSION,
        "Unsupported change version",
    )
    require(batch["baseline_sha256"] == digest(baseline), "Baseline checksum differs")
    changes = batch["changes"]
    require(
        isinstance(changes, list) and 0 < len(changes) <= MAX_OPERATIONS,
        "Empty or oversized change batch",
    )
    expected = {table: dict(rows) for table, rows in index.items()}
    findings = []
    planned = []
    affected = set()
    search_affected = set()
    seen = set()

    def issue(severity, code, table, key, message, field=None):
        findings.append(
            {
                "severity": severity,
                "code": code,
                "table": table,
                "key": list(key),
                "field": field,
                "message": message,
            }
        )

    for entry in changes:
        require(
            isinstance(entry, dict)
            and set(entry) == {"table", "operation", "key", "values", "evidence"},
            "Invalid change row",
        )
        table, operation, key_map, values = (
            entry["table"],
            entry["operation"],
            entry["key"],
            entry["values"],
        )
        require(isinstance(table, str) and table in KEYS, "Unsupported change table")
        require(operation in ("insert", "update"), "Unsupported operation; no delete/PK changes")
        require(isinstance(key_map, dict) and set(key_map) == set(KEYS[table]), "Invalid PK fields")
        key = identity(table, key_map)
        require((table, key) not in seen, f"Duplicate change key: {table}, {key}")
        seen.add((table, key))
        allowed = COLUMNS[table] - set(KEYS[table]) - DERIVED[table]
        require(
            isinstance(values, dict) and values and set(values) <= allowed,
            f"Invalid or forbidden values for {table}",
        )
        check_evidence(entry["evidence"])
        existing = index[table].get(key)
        if operation == "insert":
            require(existing is None, f"INSERT key already exists: {table}, {key}")
            require(set(values) == allowed, f"INSERT must list all writable {table} fields")
            row = {**key_map, **copy.deepcopy(values)}
            if table == "products":
                row["search_text"] = None
            fields = set(values)
        else:
            require(existing is not None, f"UPDATE key not found: {table}, {key}")
            row = {**existing, **copy.deepcopy(values)}
            # Canonical JSON comparisons keep bool/int and similar typed values distinct.
            fields = {k for k in values if digest(values[k]) != digest(existing[k])}
            if not fields:
                planned.append(
                    {"table": table, "operation": "no_op", "key": key_map, "changed_fields": []}
                )
                continue
        expected[table][key] = row
        affected.add(key[0])
        search_inputs = (
            {"brand", "name", "name_ko", "description", "tags"}
            if table == "products"
            else {"name", "position"}
        )
        if operation == "insert" or fields & search_inputs:
            search_affected.add(key[0])
        planned.append(
            {
                "table": table,
                "operation": operation,
                "key": key_map,
                "changed_fields": sorted(fields),
            }
        )
        if operation == "insert" or fields & REVIEW_FIELDS[table]:
            issue(
                "REVIEW",
                "semantic_evidence",
                table,
                key,
                "Human verification of source and changed values required"
                if entry["evidence"]
                else "Evidence missing; human verification required",
            )
    before_group, after_group = defaultdict(list), defaultdict(list)
    for key, row in index["shades"].items():
        before_group[key[0]].append(row)
    for key, row in expected["shades"].items():
        after_group[key[0]].append(row)

    directly_touched = {
        (e["table"], tuple(e["key"][k] for k in KEYS[e["table"]]))
        for e in planned
        if e["operation"] != "no_op"
    }
    derived = []
    for pid in sorted(affected):
        key = (pid,)
        product = expected["products"].get(key)
        if product is None:
            issue("ERROR", "missing_parent", "products", key, "No product for affected shade")
            continue
        sorted_shades = sorted(
            after_group[pid],
            key=lambda r: (type(r["position"]) is not int, str(r["position"]), r["id"]),
        )
        # Numeric position order is used only after the position type passes.
        if all(type(r["position"]) is int for r in sorted_shades):
            sorted_shades.sort(key=lambda r: (r["position"], r["id"]))
        problems, search_text = validator(product, sorted_shades)
        original = index["products"].get(key)
        old_problems, _ = validator(original, before_group[pid]) if original else ([], None)
        old_ids = {digest(p) for p in old_problems}
        for problem in problems:
            problem_key = tuple(problem["key"])
            is_legacy = (
                digest(problem) in old_ids
                and (problem["table"], problem_key) not in directly_touched
            )
            issue(
                "REVIEW" if is_legacy else "ERROR",
                "legacy_issue" if is_legacy else problem["code"],
                problem["table"],
                problem_key,
                problem["message"],
                problem.get("field"),
            )
        if not problems and pid in search_affected:
            positions = [r["position"] for r in sorted_shades]
            if len(positions) != len(set(positions)):
                issue(
                    "REVIEW",
                    "search_projection_order_ambiguous",
                    "products",
                    key,
                    "Shade positions are tied; do not invent a search ordering",
                    "search_text",
                )
                continue
        if not problems and search_text is not None and search_text != product["search_text"]:
            if pid not in search_affected:
                issue(
                    "REVIEW",
                    "existing_search_projection_drift",
                    "products",
                    key,
                    "Preexisting search projection differs; unrelated change will not fix it",
                    "search_text",
                )
                continue
            derived.append(
                {
                    "table": "products",
                    "key": {"id": pid},
                    "field": "search_text",
                    "before_sha256": digest(product["search_text"]),
                    "after_sha256": digest(search_text),
                    "note": "Expected existing catalog search projection; no write",
                }
            )
            expected["products"][key] = {**product, "search_text": search_text}
    counts = {s: sum(f["severity"] == s for f in findings) for s in ("ERROR", "REVIEW", "INFO")}
    report = {
        "version": VERSION,
        "ruleset": RULESET,
        "read_only": True,
        "baseline_sha256": digest(baseline),
        "batch_sha256": digest(batch),
        "baseline_capture": baseline.get("capture"),
        "status": "BLOCKED"
        if counts["ERROR"]
        else "REVIEW_REQUIRED"
        if counts["REVIEW"]
        else "PASS",
        "counts": counts,
        "affected_product_count": len(affected),
        "baseline_unaffected_orphan_shades": sum(
            1
            for key in index["shades"]
            if key[0] not in affected and (key[0],) not in index["products"]
        ),
        "planned": planned,
        "derived_projection": derived,
        "findings": findings,
        "note": "Input-file validation only; not live DB evidence or approval to load.",
    }
    if return_projection:
        projected = {table: [rows[k] for k in sorted(rows)] for table, rows in expected.items()}
        return report, {"format_version": VERSION, "tables": projected}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--batch", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    require(not args.output.exists(), "Use a fresh output path")
    try:
        report = review_changes(load(args.baseline), load(args.batch))
    except (ValueError, OSError, TypeError, KeyError) as exc:
        report = {
            "version": VERSION,
            "ruleset": RULESET,
            "read_only": True,
            "status": "BLOCKED",
            "counts": {"ERROR": 1, "REVIEW": 0, "INFO": 0},
            "findings": [{"severity": "ERROR", "code": "invalid_input", "message": str(exc)}],
            "note": "Input could not be validated; no data load approval.",
        }
    with args.output.open("x", encoding="utf-8", newline="\n") as file:
        json.dump(report, file, ensure_ascii=False, allow_nan=False, indent=2)
        file.write("\n")
    print(report["status"], report["counts"], args.output)
    return 0 if report["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
