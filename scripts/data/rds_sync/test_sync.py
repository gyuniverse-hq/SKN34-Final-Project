"""Offline tests for the one-command sync orchestration (no DB, cluster or AWS)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from snapshot import JOB_NAME
from sync import Round, expired_snapshots, latest_round, summarize_plan


class SyncTests(unittest.TestCase):
    def test_job_names_are_valid_and_unique_per_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = Round(Path(tmp) / "20261201-103512")
            names = {
                r.job_name(k) for k in ("plan-aws", "rows-aws", "preview", "apply", "verify-aws")
            }
            self.assertEqual(len(names), 5)
            for name in names:
                self.assertTrue(JOB_NAME.fullmatch(name), name)

    def test_round_state_persists_and_latest_is_newest(self):
        with tempfile.TemporaryDirectory() as tmp:
            for run_id in ("20261201-090000", "20261201-103512"):
                r = Round(Path(tmp) / "rds-sync-runs" / run_id)
                r.folder.mkdir(parents=True)
                r.record("step", 1.23, status="OK")
            latest = latest_round(Path(tmp))
            self.assertEqual(latest.state["run_id"], "20261201-103512")
            self.assertEqual(latest.state["steps"][0]["seconds"], 1.2)

    def test_latest_round_requires_a_plan(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            latest_round(Path(tmp))

    def test_plan_summary_lists_changed_columns(self):
        plan = {
            "tables": {
                "public.yt_oy_product_match": {
                    "insert_candidates": [],
                    "update_candidates": [{"changed_columns": ["oy_option_id", "match_reason"]}]
                    * 2,
                }
            }
        }
        line = summarize_plan(plan)[0]
        self.assertIn("UPDATE 2", line)
        self.assertIn("match_reason, oy_option_id", line)

    def test_only_old_tool_snapshots_expire(self):
        def snap(name, created, **kw):
            return {
                "DBSnapshotIdentifier": name,
                "DBInstanceIdentifier": kw.get("db", "vishue-postgres"),
                "SnapshotType": kw.get("kind", "manual"),
                "Status": kw.get("status", "available"),
                "SnapshotCreateTime": created,
            }

        now = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)
        described = {
            "DBSnapshots": [
                snap("vishue-before-sync-20261201-103728", "2026-12-01T01:46:00+00:00"),
                snap("vishue-before-sync-20261204-090000", "2026-12-04T00:00:00+00:00"),
                snap("vishue-manual-backup", "2026-11-01T00:00:00+00:00"),
                snap("vishue-before-sync-other-db", "2026-11-01T00:00:00+00:00", db="other"),
                snap("vishue-before-sync-creating", "2026-11-01T00:00:00+00:00", status="creating"),
                snap("rds:vishue-before-sync-auto", "2026-11-01T00:00:00+00:00", kind="automated"),
            ]
        }
        self.assertEqual(expired_snapshots(described, now), ["vishue-before-sync-20261201-103728"])


if __name__ == "__main__":
    unittest.main()
