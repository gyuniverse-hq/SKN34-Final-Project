"""Offline commit-gate tests. No database or AWS connection."""

import copy
import unittest
from unittest.mock import AsyncMock, Mock

from apply_fixture import CONFIRM, apply_fixture, validate_preview_proof
from db_cutover_manifest import digest
from delta_package import TARGET_DB, build_package
from test_delta_package import example


def fixture_proof(p):
    """Synthetic proof for pure gate tests, never real approval."""
    b = p["body"]
    return {
        "mode": "fixture_preview_rolled_back",
        "package_sha256": p["sha256"],
        "counts": b["counts"],
        "target_fixture": TARGET_DB,
        "rollback_verified": True,
        "expected_before_sha256": digest(b["before"]),
        "expected_after_sha256": digest(b["after"]),
        "note": "Fixture only; no permission to apply in production.",
    }


class ApplyGateTests(unittest.TestCase):
    def test_exact_proof_and_confirmation(self):
        p = build_package(*example())
        validate_preview_proof(p, fixture_proof(p), CONFIRM)

    def test_no_confirmation_rejected(self):
        p = build_package(*example())
        with self.assertRaisesRegex(ValueError, "confirmation"):
            validate_preview_proof(p, fixture_proof(p), "")

    def test_missing_and_wrong_proof_rejected(self):
        p = build_package(*example())
        with self.assertRaisesRegex(ValueError, "proof required"):
            validate_preview_proof(p, None, CONFIRM)
        for field, value in (
            ("package_sha256", "x"),
            ("expected_before_sha256", "x"),
            ("expected_after_sha256", "x"),
            ("rollback_verified", False),
            ("target_fixture", "vishue"),
            ("mode", "failed"),
        ):
            proof = copy.deepcopy(fixture_proof(p))
            proof[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "does not match"):
                validate_preview_proof(p, proof, CONFIRM)

    def test_official_target_blocked_before_transaction(self):
        args = example()
        p = build_package(*args)
        conn = Mock()
        conn.fetchval = AsyncMock(return_value="vishue")
        coroutine = apply_fixture(conn, p, fixture_proof(p), *args[:4], CONFIRM)
        try:
            with self.assertRaisesRegex(ValueError, "dedicated target fixture"):
                coroutine.send(None)
        finally:
            coroutine.close()
        conn.transaction.assert_not_called()
        conn.execute.assert_not_called()

    def test_invalid_proof_does_not_read_target(self):
        args = example()
        p = build_package(*args)
        conn = Mock()
        conn.fetchval = AsyncMock()
        coroutine = apply_fixture(conn, p, None, *args[:4], CONFIRM)
        try:
            with self.assertRaisesRegex(ValueError, "proof required"):
                coroutine.send(None)
        finally:
            coroutine.close()
        conn.fetchval.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
