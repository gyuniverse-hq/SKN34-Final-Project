"""Offline package-safety tests; no DB or AWS access."""

import copy
import unittest
from unittest.mock import AsyncMock, Mock

from db_cutover_manifest import digest
from delta_package import (
    SOURCE_DB,
    build_package,
    capture_state,
    dependency_order,
    export_fixture,
    require_candidate_plan,
    validate_package,
)
from test_row_plan import COLUMNS, PK, TABLE, row, scenario


def example():
    source = [("p1", "s1", "Rose", 15, None), ("p1", "s2", "Plum", 10, "")]
    target = [("p1", "s1", "Rose", 20, "old")]
    scope, policy, local, aws = scenario([row(*v) for v in source], [row(*v) for v in target])
    contract = {
        "pk_columns": PK.copy(),
        "parents": [],
        "columns": [
            {
                "name": c,
                "type_schema": "pg_catalog",
                "typ": "int4" if c == "price" else "text",
                "not_null": c in PK,
                "identity": "",
                "generated": "",
                "default_expr": None,
                "typmod": -1,
            }
            for c in COLUMNS
        ],
    }
    rows = {
        row(*v)[0]: {
            "row_sha256": row(*v)[1],
            "values": {k: None if x is None else str(x) for k, x in zip(COLUMNS, v, strict=True)},
        }
        for v in source
    }
    return scope, policy, local, aws, {TABLE: contract}, {TABLE: rows}


class PackageTests(unittest.TestCase):
    def test_package_only_selected_columns(self):
        args = example()
        p = build_package(*args)
        ops = p["body"]["operations"][TABLE]
        updated = next(o for o in ops if o["operation"] == "update")
        inserted = next(o for o in ops if o["operation"] == "insert")
        self.assertEqual(updated["values"], {"price": "15", "notes": None})
        self.assertEqual(updated["pk"], {"product_id": "p1", "shade_id": "s1"})
        self.assertEqual(set(inserted["values"]), set(COLUMNS))
        self.assertEqual(p["body"]["before"]["sequences"], p["body"]["after"]["sequences"])
        self.assertEqual(
            p["body"]["before"]["tables"]["public.member"],
            p["body"]["after"]["tables"]["public.member"],
        )
        self.assertEqual(validate_package(p, *args[:4]), p["body"])

    def test_missing_export_row_is_rejected(self):
        args = example()
        args[-1][TABLE].pop(next(iter(args[-1][TABLE])))
        with self.assertRaisesRegex(ValueError, "Missing or extra"):
            build_package(*args)

    def test_wrong_source_row_evidence_is_rejected(self):
        args = example()
        next(iter(args[-1][TABLE].values()))["row_sha256"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "Source row changed"):
            build_package(*args)

    def test_actual_pk_update_is_rejected_even_if_rehashed(self):
        args = example()
        p = build_package(*args)
        update = next(o for o in p["body"]["operations"][TABLE] if o["operation"] == "update")
        update["values"]["product_id"] = "bad"
        p["sha256"] = digest(p["body"])
        with self.assertRaisesRegex(ValueError, "Unexpected row value set"):
            validate_package(p, *args[:4])

    def test_package_checksum_and_environment(self):
        args = example()
        p = build_package(*args)
        p["body"]["mode"] = "production"
        with self.assertRaisesRegex(ValueError, "checksum"):
            validate_package(p, *args[:4])
        p["sha256"] = digest(p["body"])
        with self.assertRaisesRegex(ValueError, "environment"):
            validate_package(p, *args[:4])

    def test_allowlisted_types_only(self):
        args = example()
        args[-2][TABLE]["columns"][1]["typ"] = "arbitrary_type"
        with self.assertRaisesRegex(ValueError, "Unsupported column type"):
            build_package(*args)

    def test_generated_and_identity_insert_blocked(self):
        for field, value, phrase in (
            ("generated", "s", "Generated"),
            ("identity", "d", "Identity/sequence"),
            ("default_expr", "nextval('seq')", "Identity/sequence"),
        ):
            args = example()
            args[-2][TABLE]["columns"][1][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, phrase):
                build_package(*args)

    def test_target_only_plan_cannot_be_packaged(self):
        args = scenario([row("p1", "s2", "Plum", 10, None)], [row("p1", "s1", "Rose", 20, None)])
        with self.assertRaisesRegex(ValueError, "complete non-deletion"):
            require_candidate_plan(*args)

    def test_execution_order_parent_before_child(self):
        self.assertEqual(
            dependency_order(
                {
                    "public.shades": {"parents": ["public.products"]},
                    "public.products": {"parents": []},
                }
            ),
            ["public.products", "public.shades"],
        )
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            dependency_order({"public.products": {"parents": ["public.products"]}})

    def test_duplicate_operations_rejected_even_if_rehashed(self):
        args = example()
        p = build_package(*args)
        ops = p["body"]["operations"][TABLE]
        ops[-1] = copy.deepcopy(ops[0])
        p["sha256"] = digest(p["body"])
        with self.assertRaisesRegex(ValueError, "Unexpected PK/operation"):
            validate_package(p, *args[:4])


class TargetGuardTests(unittest.TestCase):
    def test_official_source_rejected_before_row_export(self):
        conn = Mock()
        conn.fetchval = AsyncMock(return_value="vishue_db")
        conn.fetch = AsyncMock()
        # The mock awaits complete immediately. Do not start an event loop or
        # open a socket in this offline target-guard check.
        coroutine = export_fixture(conn, *example()[:4])
        try:
            with self.assertRaisesRegex(ValueError, "dedicated synthetic fixture"):
                coroutine.send(None)
        finally:
            coroutine.close()
        conn.fetch.assert_not_awaited()

    def test_fixture_relation_kind_cast_and_view_guard(self):
        conn = Mock()
        conn.fetchval = AsyncMock(return_value=SOURCE_DB)
        conn.is_in_transaction.return_value = True
        conn.fetch = AsyncMock(
            side_effect=[[{"nspname": "public"}], [{"relname": "unexpected_view", "relkind": "m"}]]
        )
        coroutine = capture_state(conn, "local")
        try:
            with self.assertRaisesRegex(ValueError, "Unsupported fixture relation"):
                coroutine.send(None)
        finally:
            coroutine.close()
        sql = conn.fetch.await_args_list[1].args[0]
        self.assertIn("c.relkind::text AS relkind", sql)


if __name__ == "__main__":
    unittest.main()
