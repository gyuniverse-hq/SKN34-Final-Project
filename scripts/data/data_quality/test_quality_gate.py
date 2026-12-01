"""Synthetic tests of the input contract; no project DB or AWS access."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from catalog_rules import storage_types
from quality_gate import digest, load, review_changes


def product(pid="p1"):
    return {
        "id": pid,
        "position": 1,
        "brand": "Sample",
        "name": "Sample product",
        "name_ko": "샘플",
        "category": "lip",
        "makeup_zone": "lip",
        "texture": "matte",
        "price_krw": 10000,
        "volume": "",
        "description": "",
        "key_ingredients": [],
        "tags": [],
        "image_url": "https://example.org/synthetic.png",
        "search_keyword": "sample",
        "search_text": "sample old",
    }


def shade(pid="p1", sid="s1"):
    return {
        "product_id": pid,
        "id": sid,
        "name": "Red",
        "position": 1,
        "hex": "#AA0000",
        "measure_method": None,
        "color_source": None,
        "color_confidence": None,
        "finish": None,
    }


def baseline():
    return {"format_version": 1, "tables": {"products": [product()], "shades": [shade()]}}


def change(table, operation, key, values, evidence=None):
    return {
        "table": table,
        "operation": operation,
        "key": key,
        "values": values,
        "evidence": evidence,
    }


def batch(base, *changes):
    return {"format_version": 1, "baseline_sha256": digest(base), "changes": list(changes)}


def synthetic_validator(p, shades):
    issues = []
    for s in shades:
        if s["hex"] == "invalid":
            issues.append(
                {
                    "table": "shades",
                    "key": [s["product_id"], s["id"]],
                    "field": "hex",
                    "code": "hex",
                    "message": "Invalid shade",
                }
            )
    return issues, None if issues else " ".join(s["name"] for s in shades)


class GateTests(unittest.TestCase):
    def inspect(self, base, *changes):
        return review_changes(base, batch(base, *changes), synthetic_validator)

    def test_update_does_not_mutate_input_and_derives_search(self):
        base = baseline()
        snapshot = copy.deepcopy(base)
        result = self.inspect(
            base, change("shades", "update", {"product_id": "p1", "id": "s1"}, {"name": "Coral"})
        )
        self.assertEqual(base, snapshot)
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["derived_projection"][0]["after_sha256"], digest("Coral"))

    def test_no_op(self):
        result = self.inspect(
            baseline(), change("products", "update", {"id": "p1"}, {"price_krw": 10000})
        )
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["planned"][0]["operation"], "no_op")

    def test_bool_int_not_a_noop(self):
        base = baseline()
        base["tables"]["products"][0]["position"] = 1
        result = self.inspect(base, change("products", "update", {"id": "p1"}, {"position": True}))
        self.assertEqual(result["planned"][0]["changed_fields"], ["position"])

    def test_missing_parent(self):
        base = baseline()
        s = shade("missing")
        vals = {k: v for k, v in s.items() if k not in ("product_id", "id")}
        result = self.inspect(
            base, change("shades", "insert", {"product_id": "missing", "id": "s1"}, vals)
        )
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["counts"]["ERROR"], 1)

    def test_insert_parent_and_shade_in_same_batch(self):
        base = baseline()
        p = product("p2")
        s = shade("p2")
        pv = {k: v for k, v in p.items() if k not in ("id", "search_text")}
        sv = {k: v for k, v in s.items() if k not in ("product_id", "id")}
        result = self.inspect(
            base,
            change("shades", "insert", {"product_id": "p2", "id": "s1"}, sv),
            change("products", "insert", {"id": "p2"}, pv),
        )
        self.assertEqual(result["counts"]["ERROR"], 0)
        self.assertEqual(result["affected_product_count"], 1)

    def test_invalid_changed_shade_blocked_legacy_review(self):
        base = baseline()
        result = self.inspect(
            base, change("shades", "update", {"product_id": "p1", "id": "s1"}, {"hex": "invalid"})
        )
        self.assertEqual(result["status"], "BLOCKED")
        base["tables"]["shades"][0]["hex"] = "invalid"
        result = self.inspect(base, change("products", "update", {"id": "p1"}, {"position": 2}))
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["findings"][0]["code"], "legacy_issue")

    def test_forbidden_tables_and_fields(self):
        base = baseline()
        for row in (
            change("members", "update", {"id": "p1"}, {"name": "x"}),
            change("products", "delete", {"id": "p1"}, {"name": "x"}),
            change("products", "update", {"id": "p1"}, {"id": "p2"}),
            change("products", "update", {"id": "p1"}, {"search_text": "manual"}),
        ):
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.inspect(base, row)

    def test_duplicate_and_stale_rejected(self):
        base = baseline()
        row = change("products", "update", {"id": "p1"}, {"price_krw": 15000})
        with self.assertRaisesRegex(ValueError, "Duplicate change key"):
            self.inspect(base, row, row)
        changes = batch(base, row)
        base["tables"]["products"][0]["price_krw"] = 12000
        with self.assertRaisesRegex(ValueError, "Baseline checksum"):
            review_changes(base, changes, synthetic_validator)

    def test_explicit_null_and_omitted_distinguished(self):
        base = baseline()
        base["tables"]["shades"][0]["color_source"] = "official_hex"
        result = self.inspect(
            base,
            change("shades", "update", {"product_id": "p1", "id": "s1"}, {"color_source": None}),
        )
        self.assertEqual(result["planned"][0]["changed_fields"], ["color_source"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")

    def test_duplicate_json_key_and_nonfinite_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            for value in ('{"x":1,"x":2}', '{"x": NaN}'):
                path.write_text(value, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load(path)

    def test_deterministic_report(self):
        base = baseline()
        row = change("products", "update", {"id": "p1"}, {"description": "changed"})
        self.assertEqual(json.dumps(self.inspect(base, row)), json.dumps(self.inspect(base, row)))

    def test_captured_storage_and_fk_drift_block(self):
        base = baseline()
        base["tables"]["products"][0]["search_text"] = "Red"
        contracts = {}
        for table, pk in (("products", ["id"]), ("shades", ["product_id", "id"])):
            types, nullable = storage_types(table)
            constraints = [
                {
                    "name": "pk",
                    "type": "p",
                    "validated": True,
                    "definition": f"PRIMARY KEY ({', '.join(pk)})",
                }
            ]
            if table == "shades":
                constraints.append(
                    {
                        "name": "fk",
                        "type": "f",
                        "validated": True,
                        "definition": (
                            "FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE"
                        ),
                    }
                )
            contracts[table] = {
                "pk": pk,
                "columns": [
                    {
                        "name": name,
                        "type": typ,
                        "not_null": name not in nullable,
                        "identity": "",
                        "generated": "",
                    }
                    for name, typ in types.items()
                ],
                "constraints": constraints,
            }
        base["capture"] = {
            "database": "vishue_db",
            "read_only": True,
            "captured_at": "2026-11-30T00:00:00+00:00",
            "revision": ["0044"],
            "table_contract": contracts,
        }
        row = change("products", "update", {"id": "p1"}, {"position": 2})
        self.assertEqual(self.inspect(base, row)["status"], "PASS")
        wrong = copy.deepcopy(base)
        wrong["capture"]["table_contract"]["products"]["columns"][0]["type"] = "text"
        with self.assertRaisesRegex(ValueError, "storage type or nullability"):
            self.inspect(wrong, row)
        wrong = copy.deepcopy(base)
        wrong["capture"]["table_contract"]["shades"]["constraints"].pop()
        with self.assertRaisesRegex(ValueError, "changed constraint"):
            self.inspect(wrong, row)

    def test_unrelated_price_change_does_not_fix_preexisting_search_value(self):
        base = baseline()
        row = change("products", "update", {"id": "p1"}, {"price_krw": 11000})
        report, after = review_changes(
            base, batch(base, row), synthetic_validator, return_projection=True
        )
        self.assertEqual(report["derived_projection"], [])
        self.assertEqual(
            after["tables"]["products"][0]["search_text"],
            base["tables"]["products"][0]["search_text"],
        )
        self.assertIn("existing_search_projection_drift", {f["code"] for f in report["findings"]})

    def test_tied_shade_positions_do_not_create_new_search_order(self):
        base = baseline()
        base["tables"]["shades"].append(shade("p1", "s2"))
        row = change("shades", "update", {"product_id": "p1", "id": "s1"}, {"name": "Coral"})
        report, after = review_changes(
            base, batch(base, row), synthetic_validator, return_projection=True
        )
        self.assertEqual(report["derived_projection"], [])
        self.assertIn("search_projection_order_ambiguous", {f["code"] for f in report["findings"]})
        self.assertEqual(
            after["tables"]["products"][0]["search_text"],
            base["tables"]["products"][0]["search_text"],
        )


if __name__ == "__main__":
    unittest.main()
