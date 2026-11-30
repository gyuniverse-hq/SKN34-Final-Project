"""Synthetic, offline PK/column diff tests. No real database or AWS calls."""

import copy
import unittest

from row_plan import MAX_ROWS, build_plan, make_scope, table_hash, validate_scope
from test_compare_manifests import fixture, fp, tiny_policy

from db_cutover_manifest import digest

TABLE = "public.product"
TIME = "2026-11-30T01:00:00+00:00"
COLUMNS = ["product_id", "shade_id", "name", "price", "notes"]
PK = ["product_id", "shade_id"]


def row(*values):
    return [
        digest(values[:2]),
        digest(dict(zip(COLUMNS, values, strict=True))),
        [digest(v) for v in values],
    ]


def scenario(local_rows=None, aws_rows=None):
    local_rows = (
        local_rows
        if local_rows is not None
        else [row("p1", "s1", "Rose", 15, None), row("p1", "s2", "Plum", 10, "")]
    )
    aws_rows = aws_rows if aws_rows is not None else [row("p1", "s1", "Rose", 20, "old")]
    local, r = fixture()
    local["captured_at"] = r["captured_at"] = TIME
    local["tables"][TABLE] = table_hash([x[1] for x in local_rows])
    r["tables"][TABLE] = table_hash([x[1] for x in aws_rows])
    policy = tiny_policy()
    scope = make_scope(local, r, policy)

    def inv(side, values):
        return {
            "inventory_version": 1,
            "scope_sha256": digest(scope),
            "side": side,
            "database": "vishue_db" if side == "local" else "vishue",
            "captured_at": TIME,
            "tables": {
                TABLE: {
                    "pk_columns": PK.copy(),
                    "columns": COLUMNS.copy(),
                    "rows": copy.deepcopy(values),
                }
            },
        }

    return scope, policy, inv("local", local_rows), inv("aws", aws_rows)


class PlanningTests(unittest.TestCase):
    def test_composite_pk_insert_and_column_changes(self):
        s, p, local, a = scenario()
        report = build_plan(s, p, local, a)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["counts"], {"insert": 1, "update": 1, "target_only": 0})
        self.assertEqual(
            report["tables"][TABLE]["update_candidates"][0]["changed_columns"], ["price", "notes"]
        )
        self.assertEqual(report["tables"][TABLE]["pk_columns"], PK)
        self.assertNotIn("Rose", str(report))
        self.assertNotIn("Plum", str(report))

    def test_same_pk_different_types_detected(self):
        s, p, local, a = scenario(
            [row("p1", "s1", "Rose", 15, "")], [row("p1", "s1", "Rose", "15", None)]
        )
        report = build_plan(s, p, local, a)
        self.assertEqual(
            report["tables"][TABLE]["update_candidates"][0]["changed_columns"], ["price", "notes"]
        )

    def test_target_only_and_pk_replacement_block_whole_batch(self):
        s, p, local, a = scenario(
            [row("p1", "s2", "Rose", 15, None)], [row("p1", "s1", "Rose", 15, None)]
        )
        report = build_plan(s, p, local, a)
        self.assertEqual(report["status"], "BLOCKED_TARGET_ONLY")
        self.assertEqual(report["counts"], {"insert": 1, "update": 0, "target_only": 1})

    def test_equal_with_runtime_and_sequences_no_data_changes(self):
        local, a = fixture()
        a["tables"]["public.member"] = fp("new member", 2)
        a["sequences"]["public.product_id_seq"]["last_value"] = 99
        s = make_scope(local, a, tiny_policy())
        report = build_plan(s, tiny_policy())
        self.assertEqual(report["status"], "NO_DATA_CHANGES")
        self.assertEqual(len(report["preserved_runtime_differences"]), 1)
        self.assertEqual(len(report["sequence_differences_review_only"]), 1)

    def test_manual_review_drift_blocks_even_when_candidate_drift_exists(self):
        s, p, _, _ = scenario()
        s["aws_manifest"]["tables"]["public.mixed"] = fp("new mixed")
        blocked = make_scope(s["local_manifest"], s["aws_manifest"], p)
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertEqual(blocked["selected_tables"], [])

    def test_legacy_time_is_not_allowed_for_planning_drift(self):
        s, p, _, _ = scenario()
        del s["aws_manifest"]["captured_at"]
        result = make_scope(s["local_manifest"], s["aws_manifest"], p)
        self.assertEqual(result["status"], "BLOCKED")

    def test_schema_change_blocks_scope(self):
        s, p, _, _ = scenario()
        s["aws_manifest"]["schema_fingerprints"]["columns"]["sha256"] = "e" * 64
        self.assertEqual(make_scope(s["local_manifest"], s["aws_manifest"], p)["status"], "BLOCKED")

    def test_policy_not_approved_scope_tamper_rejected(self):
        s, p, _, _ = scenario()
        s["selected_tables"].append("public.member")
        with self.assertRaisesRegex(ValueError, "Scope does not match"):
            validate_scope(s, p)

    def test_explicit_selection_cannot_include_runtime(self):
        s, p, _, _ = scenario()
        with self.assertRaisesRegex(ValueError, "drifted candidate"):
            make_scope(s["local_manifest"], s["aws_manifest"], p, ["public.member"])

    def test_partial_scope_is_explicit(self):
        s, p, _, _ = scenario()
        p["groups"][0]["tables"].append("extra")
        s["local_manifest"]["tables"]["public.extra"] = fp("old")
        s["aws_manifest"]["tables"]["public.extra"] = fp("new")
        result = make_scope(s["local_manifest"], s["aws_manifest"], p, [TABLE])
        self.assertEqual(result["unplanned_candidates"], ["public.extra"])

    def test_large_table_requires_limited_batch(self):
        s, p, _, _ = scenario()
        s["local_manifest"]["tables"][TABLE]["rows"] = MAX_ROWS + 1
        result = make_scope(s["local_manifest"], s["aws_manifest"], p)
        self.assertEqual(result["status"], "BLOCKED")

    def test_inventory_stale_hash_blocked(self):
        s, p, local, a = scenario()
        local["tables"][TABLE]["rows"][0][1] = digest("different row")
        with self.assertRaisesRegex(ValueError, "changed since Phase 1"):
            build_plan(s, p, local, a)

    def test_duplicate_key_rejected(self):
        s, p, local, a = scenario()
        local["tables"][TABLE]["rows"][1][0] = local["tables"][TABLE]["rows"][0][0]
        with self.assertRaisesRegex(ValueError, "Duplicate PK"):
            build_plan(s, p, local, a)

    def test_wrong_inventory_side_rejected(self):
        s, p, local, a = scenario()
        with self.assertRaisesRegex(ValueError, "another scope or DB"):
            build_plan(s, p, a, local)

    def test_missing_pk_rejected(self):
        s, p, local, a = scenario()
        local["tables"][TABLE]["pk_columns"] = []
        with self.assertRaisesRegex(ValueError, "primary key"):
            build_plan(s, p, local, a)

    def test_reordered_column_metadata_rejected(self):
        s, p, local, a = scenario()
        a["tables"][TABLE]["columns"].reverse()
        with self.assertRaisesRegex(ValueError, "metadata mismatch"):
            build_plan(s, p, local, a)

    def test_pk_change_under_same_hash_rejected(self):
        s, p, local, a = scenario()
        local["tables"][TABLE]["rows"][0][2][0] = digest("different p1")
        with self.assertRaisesRegex(ValueError, "PK column changed"):
            build_plan(s, p, local, a)

    def test_row_column_digests_must_agree(self):
        s, p, local, a = scenario()
        local["tables"][TABLE]["rows"][0][2] = a["tables"][TABLE]["rows"][0][2].copy()
        with self.assertRaisesRegex(ValueError, "Row/column digest disagreement"):
            build_plan(s, p, local, a)


if __name__ == "__main__":
    unittest.main()
