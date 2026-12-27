"""整套测试、单文件运行和失败路径均不应泄漏测试副本。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import run_all_tests as runner  # noqa: E402


_CHILD = """
import os, sqlite3, tempfile
from pathlib import Path
folder = Path(tempfile.gettempdir()).resolve()
assert all(Path(os.environ[k]).resolve() == folder for k in ('TEMP', 'TMP', 'TMPDIR'))
assert folder.name.startswith('wxbot-suite-')
d = Path(tempfile.mkdtemp(prefix="wxbot-suite-fixture-"))
conn = sqlite3.connect(d / "world.db")
conn.execute('CREATE TABLE marker(value)')
print(folder, flush=True)
"""


class RunnerTest(unittest.TestCase):
    def run_fixture(self, end, success):
        with tempfile.TemporaryDirectory() as d:
            outer = Path(d).resolve()
            script = outer / "case.py"
            script.write_text(_CHILD + end, encoding="utf-8")
            sentinel = outer / "world.db"
            sentinel.write_bytes(b"untouched")
            before = {k: os.environ.get(k) for k in ("TMP", "TEMP", "TMPDIR")}
            with patch.object(tempfile, "tempdir", str(outer)):
                passed, failed, _, tail = runner.run_one(script)
            self.assertEqual((passed, failed), (1, 0) if success else (0, 1), tail)
            self.assertEqual(Path(tail).parent, outer)
            self.assertFalse(Path(tail).exists())
            self.assertEqual(sentinel.read_bytes(), b"untouched")
            self.assertEqual(set(outer.iterdir()), {script, sentinel})
            self.assertEqual({k: os.environ.get(k) for k in before}, before)

    def test_standalone_success_and_failure_keep_no_copies(self):
        script = """
import sys
sys.path.insert(0, 'tests')
from _scratch import scratch_dir
a, b = scratch_dir(prefix='world-'), scratch_dir(prefix='index-')
assert a.parent == b.parent and a != b
(a / 'world.db').write_bytes(b'temp')
(b / 'index.db').write_bytes(b'temp')
print(a.parent)
sys.exit(int(sys.argv[1]))
"""
        with tempfile.TemporaryDirectory() as d:
            outer = Path(d).resolve()
            env = dict(os.environ, TMP=d, TEMP=d, TMPDIR=d, PYTHONIOENCODING="utf-8")
            for code in (0, 1):
                proc = subprocess.run(
                    [sys.executable, "-B", "-c", script, str(code)],
                    cwd=ROOT, env=env, encoding="utf-8", capture_output=True, timeout=30,
                )
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual(Path(proc.stdout.strip()).parent.resolve(strict=True), outer)
                self.assertEqual(list(outer.iterdir()), [])
                self.assertNotIn("atexit", proc.stderr)

    def test_unittest_counts_are_not_lost_or_duplicated(self):
        output="Ran 8 tests in 0.40s\n\nOK (skipped=1)\n"
        self.assertEqual(runner.counts(output,0),(7,0))
        self.assertEqual(runner.counts("7 passed, 0 failed\n"+output,0),(7,0))
        self.assertEqual(runner.counts("Ran 1 test in 0s\nOK",0),(1,0))
        self.assertEqual(runner.counts("Ran 6 tests in 0.03s\nFAILED (errors=1, failures=2)",1),(3,3))

    def test_a_silent_test_file_cannot_be_reported_as_green(self):
        self.assertEqual(runner.counts("",0),(0,1))
        self.assertEqual(runner.counts("10 passed, 0 failed",1),(10,1))

    def test_success_with_sqlite_handle(self):
        self.run_fixture('print("1 passed, 0 failed")\nprint(folder)', True)

    def test_abrupt_child_exit(self):
        self.run_fixture('os._exit(7)', False)

    def test_timeout_still_removes_workspace(self):
        seen = []

        def timeout(*args, env, **kwargs):
            scratch = Path(env["TEMP"])
            (scratch / "index.db").write_bytes(b"mock")
            seen.append(scratch)
            raise subprocess.TimeoutExpired("test", 1)

        with patch.object(runner.subprocess, "run", side_effect=timeout):
            passed, failed, _, reason = runner.run_one(Path("case.py"))
        self.assertEqual((passed, failed, reason), (0, 1, "超时"))
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].exists())

    def test_cleanup_error_is_a_failure(self):
        original = tempfile.TemporaryDirectory.cleanup

        def fail(folder):
            original(folder)
            raise PermissionError("locked")

        with patch.object(tempfile.TemporaryDirectory, "cleanup", fail), \
                patch.object(runner.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            passed, failed, _, reason = runner.run_one(Path("case.py"))
        self.assertEqual((passed, failed), (0, 1))
        self.assertIn("locked", reason)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RunnerTest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    failures = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failures} passed, {failures} failed")
    raise SystemExit(0 if result.wasSuccessful() else 1)
