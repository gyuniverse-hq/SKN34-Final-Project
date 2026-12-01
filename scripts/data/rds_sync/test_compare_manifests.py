"""Offline tests. No database or AWS access."""

import copy
import hashlib
import unittest
from pathlib import Path

from compare_manifests import SCHEMA_FINGERPRINT_FIELDS, compare, flatten_policy, load


def fp(label, rows=1):
    return {"rows": rows, "sha256": hashlib.sha256(label.encode()).hexdigest()}


def tiny_policy():
    return {
        "policy_version": 1,
        "schema": "public",
        "reviewed_revision": "0044",
        "status": "draft_for_team_review_read_only",
        "groups": [
            {"kind": kind, "treatment": treatment, "reason": name, "tables": [name]}
            for name, kind, treatment in (
                ("product", "data", "candidate"),
                ("member", "runtime", "preserve"),
                ("mixed", "data", "manual_review"),
                ("alembic_version", "system", "check_only"),
            )
        ],
    }


def fixture():
    local = {
        "manifest_version": 1,
        "database": "vishue_db",
        "schemas": ["public"],
        "application_schema_candidates": ["public"],
        "alembic_versions": ["0044"],
        "tables": {"public." + t: fp(t) for t in ("product", "member", "mixed", "alembic_version")},
        "schema_fingerprints": {
            name: {"count": 1 if name == "sequence_definitions" else 4, "sha256": "a" * 64}
            for name in SCHEMA_FINGERPRINT_FIELDS
        },
        "extensions": {"pgcrypto": "1.3"},
        "sequences": {"public.product_id_seq": {"last_value": 1, "is_called": True}},
    }
    aws = copy.deepcopy(local)
    aws["database"] = "vishue"
    return local, aws


class ComparisonTests(unittest.TestCase):
    def test_equal(self):
        local, aws = fixture()
        result = compare(local, aws, tiny_policy())
        self.assertEqual(result["status"], "DATA_PARITY")
        self.assertTrue(result["read_only"])

    def test_snapshot_times_are_reported_not_used_as_parity_evidence(self):
        local, aws = fixture()
        local["captured_at"] = "2026-11-30T01:00:00+00:00"
        aws["captured_at"] = "2026-11-27T14:00:00Z"
        result = compare(local, aws, tiny_policy())
        self.assertEqual(result["status"], "DATA_PARITY")
        self.assertEqual(
            result["snapshot_captured_at"],
            {"local": local["captured_at"], "aws": aws["captured_at"]},
        )

    def test_legacy_manifest_capture_time_remains_unknown(self):
        local, aws = fixture()
        local["captured_at"] = "2026-11-30T01:00:00+00:00"
        result = compare(local, aws, tiny_policy())
        self.assertEqual(
            result["snapshot_captured_at"], {"local": local["captured_at"], "aws": None}
        )

    def test_invalid_or_non_utc_timestamp_rejected(self):
        for invalid in (None, "not a date", "2026-11-30", "2026-11-30T10:00:00+09:00"):
            with self.subTest(invalid=invalid):
                local, aws = fixture()
                local["captured_at"] = invalid
                with self.assertRaisesRegex(ValueError, "[Tt]imestamp"):
                    compare(local, aws, tiny_policy())

    def test_runtime_drift_not_blocking(self):
        local, aws = fixture()
        aws["tables"]["public.member"] = fp("new member", 2)
        result = compare(local, aws, tiny_policy())
        self.assertEqual(result["status"], "DATA_PARITY")
        self.assertEqual(len(result["table_differences"]["preserve"]), 1)

    def test_both_new_revision_needs_policy_review(self):
        local, aws = fixture()
        local["alembic_versions"] = aws["alembic_versions"] = ["0045"]
        result = compare(local, aws, tiny_policy())
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("Table policy requires review for this Alembic revision", result["blockers"])

    def test_incomplete_schema_manifest_rejected(self):
        local, aws = fixture()
        del aws["schema_fingerprints"]["views"]
        with self.assertRaisesRegex(ValueError, "Incomplete or unknown schema"):
            compare(local, aws, tiny_policy())

    def test_incomplete_sequence_manifest_rejected(self):
        local, aws = fixture()
        aws["sequences"] = {}
        with self.assertRaisesRegex(ValueError, "Incomplete sequence inventory"):
            compare(local, aws, tiny_policy())

    def test_equal_row_count_different_contents_detected(self):
        local, aws = fixture()
        aws["tables"]["public.product"] = fp("different values")
        result = compare(local, aws, tiny_policy())
        self.assertEqual(result["status"], "DATA_DIFFERENCES_REVIEW_REQUIRED")
        self.assertEqual(len(result["table_differences"]["candidate"]), 1)

    def test_manual_review_data_drift(self):
        local, aws = fixture()
        aws["tables"]["public.mixed"] = fp("operating switch changed")
        result = compare(local, aws, tiny_policy())
        self.assertEqual(result["status"], "DATA_DIFFERENCES_REVIEW_REQUIRED")
        self.assertEqual(len(result["table_differences"]["manual_review"]), 1)

    def test_new_table_blocks_even_if_both_sides_equal(self):
        local, aws = fixture()
        local["tables"]["public.new"] = aws["tables"]["public.new"] = fp("empty", 0)
        result = compare(local, aws, tiny_policy())
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["unclassified_tables"], ["public.new"])

    def test_missing_table_blocks(self):
        local, aws = fixture()
        del aws["tables"]["public.product"]
        self.assertEqual(compare(local, aws, tiny_policy())["status"], "BLOCKED")

    def test_schema_fingerprint_change_blocks(self):
        local, aws = fixture()
        aws["schema_fingerprints"]["columns"]["sha256"] = "b" * 64
        self.assertEqual(compare(local, aws, tiny_policy())["status"], "BLOCKED")

    def test_revision_or_system_mismatch_blocks(self):
        local, aws = fixture()
        aws["alembic_versions"] = ["0045"]
        self.assertEqual(compare(local, aws, tiny_policy())["status"], "BLOCKED")
        local, aws = fixture()
        aws["tables"]["public.alembic_version"] = fp("different revision")
        self.assertEqual(compare(local, aws, tiny_policy())["status"], "BLOCKED")

    def test_sequence_is_reported_not_silently_approved(self):
        local, aws = fixture()
        aws["sequences"]["public.product_id_seq"]["last_value"] = 2
        result = compare(local, aws, tiny_policy())
        self.assertEqual(result["status"], "DATA_PARITY_SEQUENCE_REVIEW")
        self.assertEqual(result["sequence_differences"][0]["treatment"], "review_only")

    def test_duplicate_table_policy_rejected(self):
        policy = tiny_policy()
        policy["groups"][0]["tables"].append("member")
        with self.assertRaisesRegex(ValueError, "Duplicate policy"):
            flatten_policy(policy)

    def test_wrong_database_rejected(self):
        local, aws = fixture()
        aws["database"] = "vishue_db"
        with self.assertRaisesRegex(ValueError, "Wrong manifest/database"):
            compare(local, aws, tiny_policy())

    def test_proposed_policy_explicit(self):
        policy = load(Path(__file__).with_name("table_policy.json"))
        classification = flatten_policy(policy)
        self.assertEqual(len(classification), 107)
        for name in (
            "public.members",
            "public.admin_runtime_settings",
            "public.reward_attendance",
            "public.product_admin_state",
            "public.look_posts",
            "public.skin_subscription_checkouts",
        ):
            self.assertEqual(classification[name]["treatment"], "preserve")
        for name in (
            "public.aihub_document_block",
            "public.rec_mapping",
            "public.skincare_serving",
        ):
            self.assertEqual(classification[name]["treatment"], "manual_review")
        self.assertEqual(classification["public.products"]["treatment"], "candidate")


if __name__ == "__main__":
    unittest.main()
