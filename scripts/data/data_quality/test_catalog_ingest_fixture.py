"""Offline review/target guards and real catalog package verification."""

import copy
import unittest
from unittest.mock import AsyncMock, Mock

from catalog_ingest_fixture import build_package, fixture_guard, validate_package, validate_review
from quality_gate import digest, review_changes
from test_quality_gate import baseline, batch, change, synthetic_validator
from verify_catalog_ingest_pipeline_pg import synthetic_decision


def example():
    b = baseline()
    proposal = batch(
        b,
        change(
            "shades",
            "update",
            {"product_id": "p1", "id": "s1"},
            {"name": "Coral"},
            {"reference": "fixture", "note": "invented"},
        ),
    )
    return b, proposal


class IngestReviewTests(unittest.TestCase):
    def test_review_cannot_be_missing_or_stale(self):
        base, proposal = example()
        report = review_changes(base, proposal, synthetic_validator)
        decision = synthetic_decision(report)
        validate_review(report, decision)
        absent = copy.deepcopy(decision)
        absent["decisions"] = []
        with self.assertRaisesRegex(ValueError, "Unresolved quality"):
            validate_review(report, absent)
        stale = copy.deepcopy(decision)
        stale["report_sha256"] = digest("different")
        with self.assertRaisesRegex(ValueError, "does not match"):
            validate_review(report, stale)

    def test_wrong_db_guard(self):
        conn = Mock()
        conn.fetchval = AsyncMock(return_value="vishue_db")
        coro = fixture_guard(conn)
        try:
            with self.assertRaisesRegex(ValueError, "dedicated synthetic fixture"):
                coro.send(None)
        finally:
            coro.close()

    def test_derived_fields_and_mutated_payload_rejected(self):
        base, proposal = example()
        report = review_changes(base, proposal)
        manifest = {
            "database": "vishue_db",
            "tables": {
                t: {}
                for t in (
                    "public.products",
                    "public.shades",
                    "public.members",
                    "public.alembic_version",
                )
            },
        }
        package = build_package(base, proposal, synthetic_decision(report), manifest)
        operations = package["body"]["operations"]
        self.assertEqual(
            [(op["table"], op["fields"]) for op in operations],
            [("products", ["search_text"]), ("shades", ["name"])],
        )
        self.assertEqual(validate_package(package), package["body"])
        tampered = copy.deepcopy(package)
        tampered["body"]["operations"][1]["row"]["name"] = "tampered"
        tampered["sha256"] = digest(tampered["body"])
        with self.assertRaisesRegex(ValueError, "differs from quality-reviewed"):
            validate_package(tampered)


if __name__ == "__main__":
    unittest.main()
