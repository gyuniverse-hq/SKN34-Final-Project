"""Offline log/SQL/Job contract checks. Never connects to an actual database."""

import copy
import unittest
from unittest.mock import patch

from compare_manifests import load
from row_inventory import (
    BEGIN,
    END,
    SETTINGS,
    build_row_job,
    extract_inventory,
    inventory_log,
    inventory_sql,
)
from row_plan import POLICY, make_scope
from test_row_plan import COLUMNS, PK, TIME, scenario
from test_snapshot import CA, IMAGE


class RowInventoryTests(unittest.TestCase):
    def test_sql_hashes_only_and_composite_pk(self):
        sql = inventory_sql("public.product", PK, COLUMNS)
        self.assertIn('jsonb_build_array(t."product_id",t."shade_id")', sql)
        self.assertIn("to_jsonb(t)", sql)
        self.assertIn("AS key_hash", sql)
        self.assertIn("AS row_hash", sql)
        self.assertIn("AS cell_hashes", sql)
        self.assertNotIn("UPDATE", sql)
        self.assertNotIn("DELETE", sql)
        self.assertEqual(SETTINGS["default_transaction_read_only"], "on")

    def test_sql_rejects_invalid_identifier(self):
        for table, pk, cols in (
            ("private.product", PK, COLUMNS),
            ("public.bad;sql", PK, COLUMNS),
            ("public.product", ["id;sql"], COLUMNS),
            ("public.product", [], COLUMNS),
        ):
            with self.subTest(table=table, pk=pk), self.assertRaises(ValueError):
                inventory_sql(table, pk, cols)

    def test_log_roundtrip(self):
        _, _, _, inv = scenario()
        self.assertEqual(extract_inventory("ignored\n" + inventory_log(inv) + "\nfinished"), inv)

    def test_log_truncated_and_duplicate_refused(self):
        _, _, _, inv = scenario()
        log = inventory_log(inv)
        with self.assertRaisesRegex(ValueError, "complete inventory log"):
            extract_inventory(log.replace(END, ""))
        with self.assertRaisesRegex(ValueError, "complete inventory log"):
            extract_inventory(log + "\n" + BEGIN)

    def test_log_checksum_required(self):
        _, _, _, inv = scenario()
        lines = inventory_log(inv).splitlines()
        lines[1] = "0" * 64
        with self.assertRaisesRegex(ValueError, "checksum"):
            extract_inventory("\n".join(lines))

    def test_size_bound(self):
        _, _, _, inv = scenario()
        with patch("row_inventory.MAX_ENCODED", 1), self.assertRaisesRegex(ValueError, "log limit"):
            inventory_log(inv)

    def test_real_policy_job_envelope_without_raw_values(self):
        from compare_manifests import flatten_policy
        from test_compare_manifests import fixture, fp

        policy = load(POLICY)
        local, aws = fixture()
        local["alembic_versions"] = aws["alembic_versions"] = [policy["reviewed_revision"]]
        names = flatten_policy(policy)
        local["tables"] = {name: fp(name) for name in names}
        aws["tables"] = copy.deepcopy(local["tables"])
        aws["tables"]["public.shades"] = fp("old shades")
        local["captured_at"] = aws["captured_at"] = TIME
        scope = make_scope(local, aws, policy)
        result = build_row_job("vishue-row-audit-test", IMAGE, CA, scope, policy)
        cm, job = result["items"]
        self.assertIn("row_inventory.py", cm["data"])
        self.assertIn("scope.json", cm["data"])
        self.assertTrue(cm["immutable"])
        spec = job["spec"]["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertEqual(spec["containers"][0]["image"], IMAGE)
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertEqual(job["metadata"]["namespace"], "vishue")
        self.assertIn("capture-aws", cm["data"]["run.py"])


if __name__ == "__main__":
    unittest.main()
