"""备份演练只清理当次创建的临时副本。"""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import backup_db as cli  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402


class RestoreCheckTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(folder).resolve()
        stack.enter_context(patch.object(tempfile, "tempdir", str(self.root)))
        self.source = self.root / "world.db"
        self.copies = self.root / "backups"
        conn = db.connect(self.source)
        try:
            schema_world.init(conn)
            schema_world.ensure_global_scope(conn)
        finally:
            conn.close()
        self.backup = cli.backup_mod.create_backup(self.source, self.copies).file
        self.original = self.backup.read_bytes()
        stack.enter_context(patch.object(cli, "load_config", return_value={}))
        stack.enter_context(patch.object(cli, "_paths", return_value=(self.source, self.copies)))
        self.out = stack.enter_context(redirect_stdout(io.StringIO()))

    def test_check_discards_only_own_copy(self):
        old = self.root / "wxbot-restore-existing"
        old.mkdir()
        (old / "restored-world.db").write_bytes(b"do not touch")
        before = set(self.root.iterdir())
        self.assertEqual(cli.main(["--restore-check"]), 0)
        self.assertIn("本次演练副本已清理", self.out.getvalue())
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertEqual((old / "restored-world.db").read_bytes(), b"do not touch")
        self.assertEqual(self.backup.read_bytes(), self.original)

    def test_exception_does_not_leak_partial_copy(self):
        def interrupt(source, *, work_dir):
            (Path(work_dir) / "restored-world.db").write_bytes(b"partial")
            raise OSError("interrupted")

        with patch.object(cli.backup_mod, "restore_check", side_effect=interrupt), self.assertRaises(OSError):
            cli.main(["--restore-check"])
        self.assertEqual(list(self.root.glob("wxbot-restore-*")), [])
        self.assertEqual(self.backup.read_bytes(), self.original)

    def test_explicit_keep_preserves_checked_file(self):
        self.assertEqual(cli.main(["--restore-check", "--keep-restore"]), 0)
        restored, = self.root.glob("wxbot-restore-*/restored-world.db")
        self.assertIn(str(restored), self.out.getvalue())
        self.assertGreater(restored.stat().st_size, 0)
        self.assertEqual(self.backup.read_bytes(), self.original)

    def test_keep_alone_cannot_start_a_backup(self):
        with redirect_stderr(io.StringIO()), patch.object(cli.backup_mod, "create_backup") as save:
            with self.assertRaises(SystemExit) as caught:
                cli.main(["--keep-restore"])
            self.assertEqual(caught.exception.code, 2)
            save.assert_not_called()

    def test_dry_run_and_listing_do_not_restore(self):
        with patch.object(cli.backup_mod, "restore_check") as restore:
            for option in ("--dry-run", "--list"):
                self.assertEqual(cli.main(["--restore-check", "--keep-restore", option]), 0)
            restore.assert_not_called()
        self.assertEqual(list(self.root.glob("wxbot-restore-*")), [])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RestoreCheckTest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    failures = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failures} passed, {failures} failed")
    raise SystemExit(0 if result.wasSuccessful() else 1)
