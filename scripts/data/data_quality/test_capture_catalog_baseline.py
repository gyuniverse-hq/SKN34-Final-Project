"""Offline capture guards: never open a PostgreSQL connection."""

import unittest
from unittest.mock import AsyncMock, Mock

from capture_catalog_baseline import capture


def run_inline(coro):
    # AsyncMock completes synchronously; avoid starting an event loop/socket.
    try:
        coro.send(None)
    finally:
        coro.close()


class CaptureGuardTests(unittest.TestCase):
    def test_wrong_db_rejected_before_table_reads(self):
        conn = Mock()
        conn.fetchval = AsyncMock(return_value="wrong_database")
        conn.fetch = AsyncMock()
        with self.assertRaisesRegex(ValueError, "Wrong local database"):
            run_inline(capture(conn))
        conn.fetch.assert_not_awaited()

    def test_write_mode_rejected_before_table_reads(self):
        conn = Mock()
        conn.is_in_transaction.return_value = True
        conn.fetchval = AsyncMock(side_effect=["vishue_db", "off"])
        conn.fetch = AsyncMock()
        with self.assertRaisesRegex(ValueError, "read-only"):
            run_inline(capture(conn))
        conn.fetch.assert_not_awaited()

    def test_capture_requires_repeatable_snapshot(self):
        conn = Mock()
        conn.is_in_transaction.return_value = True
        conn.fetchval = AsyncMock(side_effect=["vishue_db", "on", "read committed"])
        conn.fetch = AsyncMock()
        with self.assertRaisesRegex(ValueError, "repeatable-read"):
            run_inline(capture(conn))
        conn.fetch.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
