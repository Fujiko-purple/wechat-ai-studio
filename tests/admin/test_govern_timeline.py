"""Behavioral coverage for the actual compact governance activity renderer."""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests/admin/govern_timeline.js"
NODE = shutil.which("node")


def scenarios():
    if not NODE:
        return []
    result = subprocess.run([NODE, str(HARNESS), "--list"], cwd=ROOT,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.splitlines()


class GovernanceTimeline(unittest.TestCase):
    def test_node_and_cases_available(self):
        self.assertTrue(NODE, "Node is required by the existing frontend test workflow")
        self.assertGreaterEqual(len(CASES), 12)


def case(name):
    def run(self):
        result = subprocess.run([NODE, str(HARNESS), name], cwd=ROOT,
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok - " + name, result.stdout)
    return run


CASES = scenarios()
for name in CASES:
    setattr(GovernanceTimeline, "test_" + name, case(name))

if __name__ == "__main__":
    unittest.main()
