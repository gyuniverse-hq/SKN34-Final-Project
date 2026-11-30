"""Integration with the real repository catalog schema; no database use."""

import unittest

from catalog_rules import validate_product
from quality_gate import COLUMNS, KEYS
from test_quality_gate import product, shade


class CatalogContractTests(unittest.TestCase):
    def test_flat_contract_matches_current_database_models(self):
        from app.models.catalog import ProductRow, ShadeRow

        for table, model in (("products", ProductRow), ("shades", ShadeRow)):
            with self.subTest(table=table):
                self.assertEqual(set(model.__table__.columns.keys()), COLUMNS[table])
                self.assertEqual(
                    tuple(c.name for c in model.__table__.primary_key.columns), KEYS[table]
                )

    def test_valid_nullable_provenance_and_search_projection(self):
        findings, text = validate_product(product(), [shade()])
        self.assertEqual(findings, [])
        self.assertIn("red", text)

    def test_existing_schema_rejects_wrong_category_hex_and_price_type(self):
        for field, value, table in (
            ("category", "not-a-category", "products"),
            ("price_krw", True, "products"),
            ("price_krw", 0, "products"),
            ("hex", "#AA", "shades"),
            ("color_confidence", True, "shades"),
            ("color_confidence", 1.2, "shades"),
        ):
            p, s = product(), shade()
            (p if table == "products" else s)[field] = value
            with self.subTest(field=field, value=value):
                findings, text = validate_product(p, [s])
                self.assertTrue(findings)
                self.assertIsNone(text)

    def test_import_rules_require_ar_shade_and_texture(self):
        p = product()
        findings, _ = validate_product(p, [])
        self.assertTrue(any(f["code"] == "import_contract" for f in findings))
        p["texture"] = None
        findings, _ = validate_product(p, [shade()])
        self.assertTrue(any(f["code"] == "import_contract" for f in findings))

    def test_storage_length_and_empty_text(self):
        p = product()
        p["brand"] = "x" * 101
        s = shade()
        s["name"] = " "
        findings, _ = validate_product(p, [s])
        self.assertTrue(any(f["code"] == "storage_length" for f in findings))
        self.assertTrue(any(f["code"] == "shade_name" for f in findings))


if __name__ == "__main__":
    unittest.main()
