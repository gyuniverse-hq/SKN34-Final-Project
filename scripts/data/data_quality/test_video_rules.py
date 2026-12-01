"""Offline regression tests for video/lookup/curation quality rules."""

import copy
import unittest

from video_rules import PROJECTION, audit_video_projection, build_codebook

VIDEO = "abcdefghijk"
CODEBOOK = build_codebook(
    {
        "rubric_version": "fixture",
        "scores": ["score"],
        "groups": [["test", [["tone", "Tone", {"warm": "Warm", "none": "None"}, False]]]],
    }
)


def fixture():
    data = {table: [] for table in PROJECTION}
    data["products"] = [{"id": "oy-a1", "tags": []}]
    data["shades"] = [
        {
            "product_id": "oy-a1",
            "id": "A1-01",
            "name": "Red",
            "hex": "#AA0000",
            "measure_method": None,
            "color_source": None,
        }
    ]
    data["raw_oy_product"] = [{"goods_no": "A1"}, {"goods_no": "A2"}]
    data["raw_oy_product_option"] = [
        {
            "option_id": "A1-01",
            "goods_no": "A1",
            "shade_code": "01",
            "shade_name": "Red",
            "delisted_at": None,
        },
        {
            "option_id": "A2-01",
            "goods_no": "A2",
            "shade_code": "01",
            "shade_name": "Red",
            "delisted_at": None,
        },
    ]
    data["raw_yt_product"] = [
        {
            "yt_product_id": "yt1",
            "brand_name": "Sample",
            "product_name": "Sample",
            "price_krw": None,
            "hex_code": None,
        }
    ]
    data["raw_yt_product_mention"] = [
        {
            "source_row_id": "s1",
            "yt_product_id": "yt1",
            "source_product_record_id": "r1",
            "source": "style",
            "video_id": VIDEO,
            "mention_number": 1,
            "source_payload": None,
        }
    ]
    data["youtube_videos"] = [{"id": "v1", "video_id": VIDEO, "start_seconds": 0}]
    data["yt_oy_product_match"] = [
        {
            "match_id": 1,
            "yt_product_id": "yt1",
            "oy_goods_no": "A1",
            "oy_option_id": "A1-01",
            "candidate_rank": 1,
            "match_method": "manual",
            "similarity_score": None,
            "decision_status": "confirmed",
            "reviewer": "fixture reviewer",
            "decided_at": "2026-11-30T00:00:00+00:00",
        }
    ]
    data["makeup_looks"] = [
        {
            "id": "l1",
            "video_id": "v1",
            "look_type": "style",
            "style_group": "Sample",
            "style_tag": "#tag",
            "celebrity_id": None,
            "catalog_title": "Sample",
            "catalog_position": 1,
            "catalog_start_seconds": None,
            "catalog_link_status": None,
            "is_catalog_published": True,
        }
    ]
    data["look_products"] = [
        {
            "id": "lp1",
            "look_id": "l1",
            "product_id": "oy-a1",
            "shade_id": "A1-01",
            "verified": False,
        }
    ]
    data["look_ar_settings"] = [
        {
            "look_id": "l1",
            "makeup_zone": "lip",
            "hex": "#AA0000",
            "intensity": 0.5,
            "texture": "matte",
        }
    ]
    data["look_video_tags"] = [
        {
            "video_id": "v1",
            "review_status": "ai_merged",
            "rubric_version": "fixture",
            "attributes": {"tone": ["warm"]},
            "free_tags": [],
            "evidence": {},
            "score": 4,
        }
    ]
    return data


class VideoRulesTests(unittest.TestCase):
    def test_codebook_optional_cardinality_flags(self):
        book = build_codebook(
            {
                "rubric_version": "fixture",
                "scores": ["score"],
                "groups": [
                    [
                        "g",
                        [
                            ["short", "Short", {"x": "X"}],
                            ["multi", "Multi", {"x": "X"}, True],
                            ["summary", "Summary", {"x": "X"}, False, True],
                        ],
                    ],
                ],
            }
        )
        self.assertFalse(book["fields"]["short"]["multiple"])
        self.assertTrue(book["fields"]["multi"]["multiple"])
        self.assertFalse(book["fields"]["summary"]["multiple"])

    def codes(self, data):
        return {r["code"] for r in audit_video_projection(data, CODEBOOK)}

    def test_valid_fixture_and_unknown_raw_price(self):
        data = fixture()
        prior = copy.deepcopy(data)
        self.assertEqual(audit_video_projection(data, CODEBOOK), [])
        self.assertEqual(data, prior)

    def test_wrong_option_owner_even_if_fk_exists(self):
        data = fixture()
        data["yt_oy_product_match"][0]["oy_option_id"] = "A2-01"
        self.assertIn("option_owner", self.codes(data))

    def test_missing_serving_shade_without_evidence_is_review_only(self):
        data = fixture()
        data["look_products"] = []
        data["shades"] = []
        rows = audit_video_projection(data, CODEBOOK)
        self.assertEqual(
            [(r["severity"], r["code"]) for r in rows], [("REVIEW", "unresolved_confirmed_shade")]
        )

    def test_same_id_serving_requires_youtube_tag(self):
        data = fixture()
        data["raw_yt_product"].append({**data["raw_yt_product"][0], "yt_product_id": "yt-new"})
        data["products"].append({"id": "yt-new", "tags": []})
        self.assertIn("direct_serving_tag", self.codes(data))
        data["products"][-1]["tags"] = ["youtube"]
        self.assertNotIn("direct_serving_tag", self.codes(data))

    def test_double_confirmed_and_duplicate_business_key(self):
        data = fixture()
        other = {**data["yt_oy_product_match"][0], "match_id": 2, "oy_option_id": None}
        data["yt_oy_product_match"].append(other)
        self.assertIn("multiple_confirmations", self.codes(data))
        data["yt_oy_product_match"][1]["oy_option_id"] = "A1-01"
        self.assertIn("duplicate_business_key", self.codes(data))

    def test_missing_reviewer_is_review_not_automatic_rejection(self):
        data = fixture()
        data["yt_oy_product_match"][0]["reviewer"] = None
        rows = audit_video_projection(data, CODEBOOK)
        self.assertEqual(
            [(r["severity"], r["code"]) for r in rows], [("REVIEW", "confirmation_review")]
        )

    def test_nullable_original_payload_and_bad_payload(self):
        data = fixture()
        data["raw_yt_product_mention"][0]["source_payload"] = []
        self.assertIn("source_payload", self.codes(data))

    def test_look_draft_vs_publication_and_shade_owner(self):
        data = fixture()
        data["makeup_looks"][0]["catalog_title"] = ""
        data["look_products"][0]["shade_id"] = "A2-01"
        self.assertTrue({"publication_contract", "shade_owner"} <= self.codes(data))
        data["makeup_looks"][0]["is_catalog_published"] = False
        self.assertNotIn("publication_contract", self.codes(data))

    def test_tag_score_codebook_and_conflict(self):
        data = fixture()
        data["look_video_tags"][0]["score"] = 4.1
        data["look_video_tags"][0]["attributes"]["tone"] = ["warm", "none"]
        self.assertTrue({"tag_score", "tag_cardinality", "tag_none_conflict"} <= self.codes(data))
        data["look_video_tags"][0]["attributes"]["tone"] = ["not_in_codebook"]
        self.assertIn("tag_codebook", self.codes(data))

    def test_projection_columns_cannot_silently_disappear(self):
        data = fixture()
        data["raw_yt_product_mention"][0].pop("source_payload")
        with self.assertRaisesRegex(ValueError, "Invalid projection"):
            self.codes(data)


if __name__ == "__main__":
    unittest.main()
