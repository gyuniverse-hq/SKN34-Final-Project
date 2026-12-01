"""Offline tests of the local ingest scope, review sheet, operations and seed comparison."""

import copy
import unittest

from ingest import (
    build_operations,
    other_operations,
    review_items,
    seed_drift,
    side_effect_body,
    split_changes,
    validate_review,
)
from quality_gate import digest, review_changes
from test_quality_gate import baseline, batch, change, product, shade

EVIDENCE = {"reference": "test", "note": "synthetic"}


def report_with(findings=(), planned=(), status="REVIEW_REQUIRED"):
    return {
        "status": status,
        "reports": {"video": {"findings": list(findings), "planned": list(planned)}},
    }


def finding(code="semantic_evidence", severity="REVIEW"):
    return {
        "severity": severity,
        "code": code,
        "table": "yt_oy_product_match",
        "key": [1],
        "field": None,
        "message": "check",
    }


def filled(report, notes):
    return {
        "report_sha256": digest(report),
        "reviewer": "tester",
        "reviewed_at": "2026-12-01T00:00:00+09:00",
        "decisions": [{**i, "basis": "checked"} for i in review_items(report, notes)],
    }


class ScopeTests(unittest.TestCase):
    def test_tables_and_operations(self):
        for entry, phrase in (
            (
                change("raw_oy_product_option", "update", {"option_id": "x"}, {"a": 1}),
                "not writable",
            ),
            (change("members", "update", {"id": 1}, {"a": 1}), "not writable"),
            (
                change("yt_oy_product_match", "insert", {"match_id": 1}, {"oy_option_id": "o"}),
                "only UPDATE",
            ),
            (
                change("yt_oy_product_match", "update", {"match_id": 1}, {"match_reason": "n"}),
                "only change",
            ),
        ):
            with self.assertRaisesRegex(ValueError, phrase):
                split_changes([entry])

    def test_notes_leave_the_gate_batch(self):
        entry = change(
            "yt_oy_product_match",
            "update",
            {"match_id": 1},
            {"oy_option_id": "o1", "match_reason": "reviewed"},
            EVIDENCE,
        )
        gate, notes = split_changes([entry])
        self.assertEqual(gate[0]["values"], {"oy_option_id": "o1"})
        self.assertEqual(
            notes,
            [
                {
                    "table": "yt_oy_product_match",
                    "key": {"match_id": 1},
                    "values": {"match_reason": "reviewed"},
                }
            ],
        )


class ReviewTests(unittest.TestCase):
    def test_every_item_needs_a_basis(self):
        notes = [
            {
                "table": "yt_oy_product_match",
                "key": {"match_id": 1},
                "values": {"match_reason": "n"},
            }
        ]
        report = report_with([finding()])
        review = filled(report, notes)
        validate_review(report, notes, review)
        self.assertEqual(len(review["decisions"]), 2)
        empty = copy.deepcopy(review)
        empty["decisions"][1]["basis"] = " "
        with self.assertRaisesRegex(ValueError, "Missing basis"):
            validate_review(report, notes, empty)
        short = copy.deepcopy(review)
        short["decisions"].pop()
        with self.assertRaisesRegex(ValueError, "missing"):
            validate_review(report, notes, short)
        unnamed = {**review, "reviewer": ""}
        with self.assertRaisesRegex(ValueError, "reviewer"):
            validate_review(report, notes, unnamed)
        stale = {**review, "report_sha256": digest("other")}
        with self.assertRaisesRegex(ValueError, "belong"):
            validate_review(report, notes, stale)

    def test_blocked_reports_cannot_be_reviewed_away(self):
        for report in (report_with(status="BLOCKED"), report_with([finding("legacy_issue")])):
            with self.assertRaises(ValueError):
                validate_review(report, [], filled(report, []))


class OperationTests(unittest.TestCase):
    def test_catalog_from_projection_with_derived_search_text(self):
        base = baseline()
        proposal = batch(
            base,
            change(
                "shades", "update", {"product_id": "p1", "id": "s1"}, {"name": "Coral"}, EVIDENCE
            ),
        )
        report = {"reports": {}}
        ops, expected = build_operations({"catalog": base}, proposal, report, [])
        self.assertEqual(
            [(o["table"], o["fields"]) for o in ops],
            [("products", ["search_text"]), ("shades", ["name"])],
        )
        _, after = review_changes(base, proposal, return_projection=True)
        self.assertEqual(expected['shades|["p1", "s1"]'], after["tables"]["shades"][0])

    def test_catalog_insert_lists_every_column(self):
        base = baseline()
        p, s = product("p2"), shade("p2")
        proposal = batch(
            base,
            change(
                "shades",
                "insert",
                {"product_id": "p2", "id": "s1"},
                {k: v for k, v in s.items() if k not in ("product_id", "id")},
                EVIDENCE,
            ),
            change(
                "products",
                "insert",
                {"id": "p2"},
                {k: v for k, v in p.items() if k not in ("id", "search_text")},
                EVIDENCE,
            ),
        )
        ops, _ = build_operations({"catalog": base}, proposal, {"reports": {}}, [])
        self.assertEqual(
            [(o["table"], o["operation"]) for o in ops],
            [("products", "insert"), ("shades", "insert")],
        )
        self.assertIn("search_text", ops[0]["fields"])

    def test_other_tables_write_only_planned_fields_and_notes(self):
        changes = [
            change(
                "yt_oy_product_match",
                "update",
                {"match_id": 1},
                {"oy_option_id": "o1", "reviewer": "same"},
                EVIDENCE,
            ),
            change(
                "yt_oy_product_match", "update", {"match_id": 2}, {"reviewer": "same"}, EVIDENCE
            ),
        ]
        notes = [
            {
                "table": "yt_oy_product_match",
                "key": {"match_id": 1},
                "values": {"match_reason": "n"},
            }
        ]
        report = report_with(
            planned=[
                {
                    "table": "yt_oy_product_match",
                    "operation": "update",
                    "key": {"match_id": 1},
                    "changed_fields": ["oy_option_id"],
                },
                {
                    "table": "yt_oy_product_match",
                    "operation": "no_op",
                    "key": {"match_id": 2},
                    "changed_fields": [],
                },
            ]
        )
        ops = other_operations(report, changes, notes)
        self.assertEqual(
            ops,
            [
                {
                    "table": "yt_oy_product_match",
                    "operation": "update",
                    "key": [1],
                    "fields": ["match_reason", "oy_option_id"],
                    "row": {"match_id": 1, "match_reason": "n", "oy_option_id": "o1"},
                }
            ],
        )
        body = side_effect_body(ops)
        self.assertEqual(body["execution_order"], ["public.yt_oy_product_match"])
        self.assertEqual(
            set(body["operations"]["public.yt_oy_product_match"][0]["values"]),
            {"match_reason", "oy_option_id"},
        )

    def test_nothing_to_write_is_refused(self):
        changes = [change("yt_oy_product_match", "update", {"match_id": 2}, {"reviewer": "x"})]
        report = report_with(
            planned=[
                {
                    "table": "yt_oy_product_match",
                    "operation": "no_op",
                    "key": {"match_id": 2},
                    "changed_fields": [],
                }
            ]
        )
        proposal = {"changes": changes}
        with self.assertRaisesRegex(ValueError, "No actual changes"):
            build_operations({"catalog": baseline()}, proposal, report, [])


class SeedTests(unittest.TestCase):
    def test_reports_missing_and_changed_entries(self):
        seed = {
            "products": [
                {
                    "id": "p1",
                    "brand": "Sample",
                    "name": "Sample product",
                    "shades": [{"id": "s1", "name": "Red", "hex": "#AA0000"}],
                }
            ]
        }
        ops = [
            {"table": "products", "key": ["p1"], "row": {**product(), "name": "New"}},
            {"table": "shades", "key": ["p1", "s1"], "row": {**shade(), "name": "Coral"}},
            {"table": "products", "key": ["p2"], "row": product("p2")},
            {"table": "yt_oy_product_match", "key": [1], "row": {"match_id": 1}},
        ]
        drift = seed_drift(ops, seed)
        self.assertEqual(drift[0]["key"], ["p1"])
        self.assertIn("name", drift[0]["fields"])
        self.assertEqual((drift[1]["key"], drift[1]["missing"]), (["p1", "s1"], False))
        self.assertIn("name", drift[1]["fields"])
        self.assertTrue(drift[2]["missing"])
        self.assertEqual(len(drift), 3)


if __name__ == "__main__":
    unittest.main()
