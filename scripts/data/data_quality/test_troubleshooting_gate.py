"""Projected approval/evidence change tests; no data or API writes."""

import copy
import unittest

from quality_gate import digest
from test_quality_gate import batch, change
from test_troubleshooting_rules import fixture
from troubleshooting_gate import KIND, review_troubleshooting_changes
from troubleshooting_rules import (
    PRIMARY_KEYS,
    PROJECTION,
    SEVIDENCE,
    SITUATION,
    SOURCE,
    audit_troubleshooting,
)


def base():
    tables = fixture()
    return {
        "format_version": 1,
        "kind": KIND,
        "tables": tables,
        "serving_keys": audit_troubleshooting(tables)["serving_keys"],
    }


class TroubleshootingGateTests(unittest.TestCase):
    def test_source_withdrawal_predicts_serving_removal_and_requires_review(self):
        original = base()
        before = digest(original)
        row = change(
            SOURCE,
            "update",
            {"dataset_version": "fixture-v1", "source_id": "S1"},
            {"usage_status": "withdrawn"},
        )
        result = review_troubleshooting_changes(original, batch(original, row))
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["expected_serving_removed"], [["fixture-v1", "LIP-01-S01"]])
        self.assertEqual(digest(original), before)

    def test_approved_without_reviewer_blocked(self):
        original = base()
        row = change(
            SITUATION,
            "update",
            {"dataset_version": "fixture-v1", "situation_id": "LIP-01-S01"},
            {"reviewed_by": None},
        )
        self.assertEqual(
            review_troubleshooting_changes(original, batch(original, row))["status"], "BLOCKED"
        )

    def test_reference_remains_required(self):
        original = base()
        row = change(
            SEVIDENCE,
            "update",
            {
                "dataset_version": "fixture-v1",
                "situation_id": "LIP-01-S01",
                "reference_position": 1,
            },
            {"source_id": "unknown"},
        )
        self.assertEqual(
            review_troubleshooting_changes(original, batch(original, row))["status"], "BLOCKED"
        )

    def test_manual_review_is_not_approval_and_stale_detected(self):
        original = base()
        changed = change(
            SITUATION,
            "update",
            {"dataset_version": "fixture-v1", "situation_id": "LIP-01-S01"},
            {"solution_draft": "new invented sentence"},
            {"reference": "fixture", "note": "not approved"},
        )
        result = review_troubleshooting_changes(original, batch(original, changed))
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        stale = copy.deepcopy(original)
        stale["serving_keys"] = []
        with self.assertRaisesRegex(ValueError, "serving projection"):
            review_troubleshooting_changes(stale, batch(stale, changed))

    def test_real_model_projection_contract(self):
        from app.models.makeup_troubleshooting import (
            MakeupTroubleshootingProblemEvidenceRow,
            MakeupTroubleshootingProblemRow,
            MakeupTroubleshootingReleaseRow,
            MakeupTroubleshootingSituationEvidenceRow,
            MakeupTroubleshootingSituationRow,
            MakeupTroubleshootingSourceRow,
        )

        models = (
            MakeupTroubleshootingProblemEvidenceRow,
            MakeupTroubleshootingProblemRow,
            MakeupTroubleshootingReleaseRow,
            MakeupTroubleshootingSituationEvidenceRow,
            MakeupTroubleshootingSituationRow,
            MakeupTroubleshootingSourceRow,
        )
        self.assertEqual({m.__table__.name for m in models}, set(PROJECTION))
        for model in models:
            table = model.__table__
            with self.subTest(table=table.name):
                self.assertTrue(set(PROJECTION[table.name]) <= set(table.columns.keys()))
                self.assertEqual(
                    tuple(c.name for c in table.primary_key.columns), PRIMARY_KEYS[table.name]
                )


if __name__ == "__main__":
    unittest.main()
