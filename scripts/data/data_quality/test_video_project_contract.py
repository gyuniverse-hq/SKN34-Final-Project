"""Confirm projections and codebook match the real project's model contract."""

import unittest

from quality_gate import load
from test_video_rules import CODEBOOK, fixture
from video_gate import columns
from video_rules import PRIMARY_KEYS, PROJECTION, audit_video_projection, build_codebook


class VideoProjectContractTests(unittest.TestCase):
    def test_actual_resolver_accepts_exact_name_hex_evidence_only(self):
        data = fixture()
        data["look_products"] = []
        data["shades"][0]["id"] = "01"
        data["raw_oy_option_color"] = [
            {
                "option_id": "A1-01",
                "collected_at": "2026-11-30T00:00:00",
                "hex_code": "#AA0000",
                "color_method": "color_chip",
            }
        ]
        self.assertEqual(audit_video_projection(data, CODEBOOK), [])
        data["raw_oy_option_color"].append(
            {
                "option_id": "A1-01",
                "collected_at": "2026-11-30T00:00:01",
                "hex_code": None,
                "color_method": "none",
            }
        )
        findings = audit_video_projection(data, CODEBOOK)
        self.assertEqual(
            [(r["severity"], r["code"]) for r in findings],
            [("REVIEW", "unresolved_confirmed_shade")],
        )

    def test_current_model_reference_projections(self):
        from app.models.catalog import ProductRow, ShadeRow
        from app.models.idol_look import (
            LOOK_TAG_SCORE_COLUMNS,
            LookArSettingRow,
            LookProductRow,
            LookVideoTagRow,
            MakeupLookRow,
            YoutubeVideoRow,
        )
        from app.models.raw_oliveyoung import (
            RawOyOptionColorRow,
            RawOyProductOptionRow,
            RawOyProductRow,
        )
        from app.models.raw_youtube_product import (
            RawYtProductMentionRow,
            RawYtProductRow,
            YtCatalogProductLinkRow,
            YtOyProductMatchRow,
        )
        from app.services.look_tag_load_service import CODEBOOK_PATH, load_codebook

        raw = load(CODEBOOK_PATH)
        book = build_codebook(raw)
        existing = load_codebook()
        self.assertEqual(book["version"], existing.rubric_version)
        self.assertEqual(tuple(book["scores"]), tuple(LOOK_TAG_SCORE_COLUMNS))
        self.assertEqual(
            {k: v["values"] for k, v in book["fields"].items()},
            {k: set(v) for k, v in existing.fields.items()},
        )
        models = (
            ProductRow,
            ShadeRow,
            RawOyProductRow,
            RawOyProductOptionRow,
            RawOyOptionColorRow,
            RawYtProductRow,
            RawYtProductMentionRow,
            YtOyProductMatchRow,
            YtCatalogProductLinkRow,
            YoutubeVideoRow,
            MakeupLookRow,
            LookProductRow,
            LookArSettingRow,
            LookVideoTagRow,
        )
        self.assertEqual({m.__tablename__ for m in models}, set(PROJECTION))
        for model in models:
            table = model.__tablename__
            with self.subTest(table=table):
                self.assertTrue(set(columns(table, book)) <= set(model.__table__.columns.keys()))
                self.assertEqual(
                    tuple(c.name for c in model.__table__.primary_key.columns), PRIMARY_KEYS[table]
                )


if __name__ == "__main__":
    unittest.main()
