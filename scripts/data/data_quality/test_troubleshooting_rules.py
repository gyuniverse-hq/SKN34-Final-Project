"""Synthetic structural/serving tests; no content approval and no DB access."""

import copy
import unittest

from troubleshooting_rules import (
    PEVIDENCE,
    PROBLEM,
    RELEASE,
    SEVIDENCE,
    SITUATION,
    SOURCE,
    audit_troubleshooting,
)


def fixture():
    version, problem, situation = "fixture-v1", "LIP-01", "LIP-01-S01"
    review = {"reviewed_by": "fixture", "reviewed_at": "2026-11-30T00:00:00+00:00"}
    return {
        RELEASE: [
            {
                "dataset_version": version,
                "provenance": {},
                "dataset_sha256": "a" * 64,
                "publish_status": "approved",
                **review,
            }
        ],
        PROBLEM: [
            {
                "dataset_version": version,
                "problem_id": problem,
                "category_number": 1,
                "category": "fixture",
                "question": "invented",
                "clarifying_conditions": "test",
                "selection_evidence_status": "direct_occurrence",
            }
        ],
        SITUATION: [
            {
                "dataset_version": version,
                "situation_id": situation,
                "problem_id": problem,
                "selection_condition": "invented",
                "solution_draft": "not real advice",
                "original_evidence_cell": "test",
                "solution_evidence_scope": "직접",
                "safety_class": "general",
                "service_status": "approved",
                "approval_basis": "fixture only",
                **review,
            }
        ],
        SOURCE: [
            {
                "dataset_version": version,
                "source_id": "P1",
                "source_role": "problem_selection",
                "title": "invented",
                "links": [],
                "metadata": {},
                "usage_status": "pending",
                "checked_at": None,
                "reviewed_by": None,
                "reviewed_at": None,
            },
            {
                "dataset_version": version,
                "source_id": "S1",
                "source_role": "solution",
                "title": "invented",
                "links": [],
                "metadata": {},
                "usage_status": "approved",
                "checked_at": "2026-11-30T00:00:00+00:00",
                **review,
            },
        ],
        PEVIDENCE: [
            {
                "dataset_version": version,
                "problem_id": problem,
                "evidence_position": 1,
                "source_id": "P1",
                "source_role": "problem_selection",
                "relation": "direct_occurrence",
                "scope": "fixture",
                "survey_products_nonzero": None,
                "survey_products_with_data": None,
                "metadata": {},
            }
        ],
        SEVIDENCE: [
            {
                "dataset_version": version,
                "situation_id": situation,
                "reference_position": 1,
                "source_id": "S1",
                "source_role": "solution",
                "source_note": "fixture",
                "evidence_summary": "fixture",
                "applies_to": "fixture",
                "limitation": "fixture",
            }
        ],
    }


class TroubleshootingRulesTests(unittest.TestCase):
    def test_eligible_keys_and_unchanged_input(self):
        data = fixture()
        before = copy.deepcopy(data)
        report = audit_troubleshooting(data)
        self.assertEqual(report["serving_keys"], [["fixture-v1", "LIP-01-S01"]])
        self.assertEqual(report["findings"], [])
        self.assertEqual(data, before)

    def test_safety_and_draft_excluded_not_errors(self):
        data = fixture()
        data[SITUATION][0]["safety_class"] = "safety_review_required"
        data[SITUATION][0]["service_status"] = "draft"
        self.assertEqual(audit_troubleshooting(data), {"findings": [], "serving_keys": []})

    def test_withdrawn_source_excludes_approved_solution(self):
        data = fixture()
        data[SOURCE][1]["usage_status"] = "withdrawn"
        report = audit_troubleshooting(data)
        self.assertEqual(report["serving_keys"], [])
        self.assertEqual(
            [(r["severity"], r["code"]) for r in report["findings"]],
            [("REVIEW", "general_serving_excluded")],
        )

    def test_required_approved_metadata_and_role_error(self):
        data = fixture()
        data[SITUATION][0]["reviewed_by"] = None
        data[SEVIDENCE][0]["source_id"] = "P1"
        report = audit_troubleshooting(data)
        codes = {r["code"] for r in report["findings"] if r["severity"] == "ERROR"}
        self.assertTrue({"solution_review", "solution_source_role"} <= codes)
        self.assertEqual(report["serving_keys"], [])

    def test_source_missing_reference_and_multiple_active_releases(self):
        data = fixture()
        data[SOURCE].pop()
        data[RELEASE].append({**data[RELEASE][0], "dataset_version": "other"})
        codes = {r["code"] for r in audit_troubleshooting(data)["findings"]}
        self.assertTrue({"solution_source_role", "multiple_active_release"} <= codes)

    def test_incomplete_evidence_excluded_without_automatic_approval(self):
        data = fixture()
        data[SEVIDENCE][0]["limitation"] = None
        report = audit_troubleshooting(data)
        self.assertEqual(report["serving_keys"], [])
        self.assertEqual(report["findings"][0]["severity"], "REVIEW")


if __name__ == "__main__":
    unittest.main()
