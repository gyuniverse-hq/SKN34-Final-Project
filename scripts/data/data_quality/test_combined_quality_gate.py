"""Cross-domain projected review tests using invented data only."""

import copy
import unittest

from combined_quality_gate import KIND, review_combined
from test_quality_gate import batch, change, product, shade
from test_troubleshooting_gate import base as trouble_base
from test_video_gate import RAW_BOOK
from test_video_gate import baseline as video_base


def combined_base():
    p, s = product("oy-a1"), shade("oy-a1", "A1-01")
    return {
        "format_version": 1,
        "kind": KIND,
        "catalog": {"format_version": 1, "tables": {"products": [p], "shades": [s]}},
        "video": video_base(),
        "troubleshooting": trouble_base(),
    }


def inserted_product(pid):
    row = product(pid)
    row.update(category="tool", makeup_zone=None, texture=None, tags=["youtube", "tool"])
    return change(
        "products",
        "insert",
        {"id": pid},
        {k: v for k, v in row.items() if k not in ("id", "search_text")},
    )


class CombinedQualityTests(unittest.TestCase):
    def test_new_catalog_product_and_link_checked_together(self):
        base = combined_base()
        old = copy.deepcopy(base)
        link = change(
            "yt_catalog_product_link",
            "insert",
            {"source_yt_product_id": "yt1", "serving_product_id": "yt-new"},
            {"link_type": "direct", "evidence_url": "synthetic"},
        )
        report = review_combined(base, batch(base, inserted_product("yt-new"), link), RAW_BOOK)
        self.assertEqual(report["status"], "REVIEW_REQUIRED")
        self.assertEqual(report["counts"]["ERROR"], 0)
        self.assertEqual(base, old)
        missing = review_combined(base, batch(base, link), RAW_BOOK)
        self.assertEqual(missing["status"], "BLOCKED")

    def test_drift_between_catalog_and_video_refs_blocked(self):
        base = combined_base()
        base["video"]["tables"]["shades"][0]["hex"] = "#000000"
        with self.assertRaisesRegex(ValueError, "reference snapshots differ"):
            review_combined(base, batch(base, inserted_product("p2")), RAW_BOOK)

    def test_invalid_catalog_does_not_authorize_dependent_video(self):
        base = combined_base()
        invalid = inserted_product("new")
        invalid["values"]["price_krw"] = -1
        report = review_combined(base, batch(base, invalid), RAW_BOOK)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIsNotNone(report["dependent_skip"])
        self.assertNotIn("video", report["reports"])

    def test_historical_48_insert_shape(self):
        base = combined_base()
        changes = []
        raw = base["video"]["tables"]["raw_yt_product"][0]
        mention = base["video"]["tables"]["raw_yt_product_mention"][0]
        match = base["video"]["tables"]["yt_oy_product_match"][0]
        for i in range(14):
            pid = f"yt-new-{i}"
            changes.append(
                change(
                    "raw_yt_product",
                    "insert",
                    {"yt_product_id": pid},
                    {k: v for k, v in raw.items() if k != "yt_product_id"},
                )
            )
        for i in range(20):
            row = {k: v for k, v in mention.items() if k != "source_row_id"}
            row.update(
                yt_product_id=f"yt-new-{i % 14}",
                source_product_record_id=f"fixture-r{i}",
                mention_number=i + 2,
            )
            changes.append(
                change("raw_yt_product_mention", "insert", {"source_row_id": f"fixture-m{i}"}, row)
            )
        for i in range(11):
            row = {k: v for k, v in match.items() if k != "match_id"}
            row["yt_product_id"] = f"yt-new-{i + 3}"
            changes.append(change("yt_oy_product_match", "insert", {"match_id": i + 100}, row))
        changes.extend(inserted_product(f"yt-new-{i}") for i in range(3))
        self.assertEqual(len(changes), 48)
        result = review_combined(base, batch(base, *changes), RAW_BOOK)
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["counts"]["ERROR"], 0)
        self.assertEqual(
            result["submitted_changes_by_domain"], {"catalog": 3, "video": 45, "troubleshooting": 0}
        )


if __name__ == "__main__":
    unittest.main()
