"""Offline size/identity contract for the invented benchmark catalog."""

import unittest

from verify_delta_apply_pg import BENCH_PER_KIND, BENCH_PRODUCTS, BENCH_SHADES, benchmark_rows


class BenchmarkTests(unittest.TestCase):
    def test_synthetic_catalog_is_deterministic_and_fk_complete(self):
        products, shades = benchmark_rows()
        self.assertEqual(len(products), BENCH_PRODUCTS)
        self.assertEqual(len(shades), BENCH_SHADES)
        ids = {p[0] for p in products}
        self.assertEqual(len(ids), len(products))
        self.assertEqual(len({(s[0], s[1]) for s in shades}), len(shades))
        self.assertTrue(all(s[0] in ids for s in shades))
        self.assertEqual(products[0][0], "fixture-p-00001")
        self.assertEqual(4 + 4 * BENCH_PER_KIND, 48)
        self.assertEqual(benchmark_rows(), (products, shades))


if __name__ == "__main__":
    unittest.main()
