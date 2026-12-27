"""R3/F05-F06 编辑器一致性行为回归（先红后绿）。

每个用例都通过 Node 在最小模拟 DOM + 可控制延迟的 AdminUI.api 替身上
执行真实的 admin/static/records.js / reorg.js；不是语法检查、字符串断言或
TestClient 模拟浏览器。不连接网络、真实库、8892 或浏览器。
"""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests" / "admin" / "editor_races.js"
NODE = shutil.which("node")


def _scenario_names() -> list[str]:
    if not NODE or not HARNESS.is_file():
        return []
    proc = subprocess.run(
        [NODE, str(HARNESS), "--list"], cwd=str(ROOT), capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


SCENARIOS = _scenario_names()


class EditorRaceBehavior(unittest.TestCase):
    maxDiff = None

    def test_runner_is_available_and_discovers_scenarios(self):
        self.assertTrue(NODE, "需要 Node.js 才能运行真实前端脚本行为回归")
        self.assertTrue(HARNESS.is_file(), "缺少 JS 行为夹具 tests/admin/editor_races.js")
        self.assertGreaterEqual(len(SCENARIOS), 24, "未发现预期数量的编辑器竞态场景：" + repr(SCENARIOS))

    def _run(self, name: str) -> None:
        if not NODE:
            self.skipTest("需要 Node.js 运行真实前端脚本")
        proc = subprocess.run(
            [NODE, str(HARNESS), name], cwd=str(ROOT), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        output = "--- stdout ---\n" + (proc.stdout or "") + "\n--- stderr ---\n" + (proc.stderr or "")
        self.assertEqual(proc.returncode, 0, "场景 " + name + " 未通过\n" + output)
        self.assertIn("ok - " + name, proc.stdout or "", output)


def _bind(name: str):
    def test(self: EditorRaceBehavior) -> None:
        self._run(name)
    test.__name__ = "test_" + name
    test.__doc__ = "运行真实前端脚本场景：" + name
    return test


for _name in SCENARIOS:
    setattr(EditorRaceBehavior, "test_" + _name, _bind(_name))


if __name__ == "__main__":
    unittest.main()
