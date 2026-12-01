"""Projected change gate and baseline guard tests, with invented rows only."""

import copy
import unittest
from unittest.mock import AsyncMock, Mock

from capture_video_baseline import capture
from quality_gate import digest
from test_quality_gate import batch, change
from test_video_rules import fixture
from video_gate import KIND, review_video_changes

RAW_BOOK = {
    "rubric_version": "fixture",
    "scores": ["score"],
    "groups": [["test", [["tone", "Tone", {"warm": "Warm", "none": "None"}, False]]]],
}


def baseline():
    return {
        "format_version": 1,
        "kind": KIND,
        "codebook_sha256": digest(RAW_BOOK),
        "tables": fixture(),
    }


class VideoGateTests(unittest.TestCase):
    def inspect(self, base, *changes):
        return review_video_changes(base, batch(base, *changes), RAW_BOOK)

    def test_new_wrong_option_blocks_even_if_existing(self):
        base = baseline()
        report = self.inspect(
            base,
            change("yt_oy_product_match", "update", {"match_id": 1}, {"oy_option_id": "A2-01"}),
        )
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("option_owner", {f["code"] for f in report["findings"]})

    def test_valid_multi_table_candidate_remains_review(self):
        base = baseline()
        old = copy.deepcopy(base)
        raw = {**base["tables"]["raw_yt_product"][0], "yt_product_id": "yt2"}
        mention = {
            **base["tables"]["raw_yt_product_mention"][0],
            "source_row_id": "s2",
            "source_product_record_id": "r2",
            "yt_product_id": "yt2",
            "mention_number": 2,
        }
        raw_key = raw.pop("yt_product_id")
        mention_key = mention.pop("source_row_id")
        report = self.inspect(
            base,
            change("raw_yt_product_mention", "insert", {"source_row_id": mention_key}, mention),
            change("raw_yt_product", "insert", {"yt_product_id": raw_key}, raw),
        )
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["counts"]["ERROR"], 0)
        self.assertEqual(base, old)

    def test_unchanged_legacy_findings_are_reported_not_repaired(self):
        base = baseline()
        base["tables"]["yt_oy_product_match"][0]["reviewer"] = None
        report = self.inspect(
            base, change("youtube_videos", "update", {"id": "v1"}, {"start_seconds": 9})
        )
        self.assertEqual(report["existing_untouched_findings"]["REVIEW"], 1)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")

    def test_noop_and_reference_only_write_blocked(self):
        base = baseline()
        report = self.inspect(
            base, change("youtube_videos", "update", {"id": "v1"}, {"start_seconds": 0})
        )
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["planned"][0]["operation"], "no_op")
        with self.assertRaisesRegex(ValueError, "reference-only"):
            self.inspect(base, change("products", "insert", {"id": "new"}, {}))

    def test_codebook_change_and_stale_base_rejected(self):
        base = baseline()
        row = change("youtube_videos", "update", {"id": "v1"}, {"start_seconds": 42})
        other_book = {**RAW_BOOK, "rubric_version": "wrong"}
        with self.assertRaisesRegex(ValueError, "codebook differs"):
            review_video_changes(base, batch(base, row), other_book)
        planned = batch(base, row)
        base["tables"]["youtube_videos"][0]["start_seconds"] = 1
        with self.assertRaisesRegex(ValueError, "Baseline checksum"):
            review_video_changes(base, planned, RAW_BOOK)

    def test_reject_wrong_database_before_reads(self):
        conn = Mock()
        conn.fetchval = AsyncMock(return_value="wrong_database")
        conn.fetch = AsyncMock()
        coro = capture(conn, RAW_BOOK)
        try:
            with self.assertRaisesRegex(ValueError, "Wrong local database"):
                coro.send(None)
        finally:
            coro.close()
        conn.fetch.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
