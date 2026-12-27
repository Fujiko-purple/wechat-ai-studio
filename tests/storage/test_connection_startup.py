"""Connection setup retries only a journal-mode lock and respects the caller's timeout."""

from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.storage import db


class ConnectionStartup(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="wxbot-wal-startup-")
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "work.db"

    def fake(self, code, failures):
        connection = Mock()
        attempts = []
        error = sqlite3.OperationalError("simulated SQLite setup failure")
        error.sqlite_errorcode = code
        def execute(sql):
            if sql == "PRAGMA journal_mode = WAL":
                attempts.append(sql)
                if len(attempts) <= failures:
                    raise error
            return Mock()
        connection.execute.side_effect = execute
        return connection, attempts, error

    def test_busy_during_wal_setup_recovers_before_returning_connection(self):
        connection, attempts, _ = self.fake(sqlite3.SQLITE_BUSY, 1)
        with patch.object(db.sqlite3, "connect", return_value=connection), patch.object(db.time, "sleep") as sleep:
            result = db.connect(self.path, busy_timeout_ms=50)
        self.assertIs(result, connection)
        self.assertEqual(len(attempts), 2)
        sleep.assert_called_once()
        connection.close.assert_not_called()
        self.assertEqual(connection.execute.call_args_list[0].args, ("PRAGMA foreign_keys = ON",))

    def test_busy_deadline_closes_connection_and_preserves_error(self):
        connection, attempts, error = self.fake(sqlite3.SQLITE_BUSY, 100)
        with patch.object(db.sqlite3, "connect", return_value=connection), patch.object(db.time, "monotonic", side_effect=[0, 0.02]), patch.object(db.time, "sleep") as sleep:
            with self.assertRaises(sqlite3.OperationalError) as raised:
                db.connect(self.path, busy_timeout_ms=10)
        self.assertIs(raised.exception, error)
        self.assertEqual(len(attempts), 1)
        sleep.assert_not_called()
        connection.close.assert_called_once()

    def test_non_lock_error_is_not_retried(self):
        connection, attempts, error = self.fake(sqlite3.SQLITE_CORRUPT, 100)
        with patch.object(db.sqlite3, "connect", return_value=connection), patch.object(db.time, "sleep") as sleep:
            with self.assertRaises(sqlite3.OperationalError) as raised:
                db.connect(self.path)
        self.assertIs(raised.exception, error)
        self.assertEqual(len(attempts), 1)
        sleep.assert_not_called()
        connection.close.assert_called_once()

    def test_readonly_does_not_attempt_journal_change(self):
        connection, attempts, _ = self.fake(sqlite3.SQLITE_READONLY, 100)
        with patch.object(db.sqlite3, "connect", return_value=connection):
            self.assertIs(db.connect(self.path, readonly=True), connection)
        self.assertEqual(attempts, [])


if __name__ == "__main__":
    unittest.main()
