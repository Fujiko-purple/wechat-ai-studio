"""R3 普通表单：模板/分类数据驱动控件与记录模板受审升级（先红后绿）。

每个行为场景在 Node 最小 DOM + 可控延迟的 AdminUI.api 替身上直接运行
真实 admin/static/records.js。只使用合成替身；不连接服务、真实库或浏览器。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests" / "admin" / "record_forms.js"
TEMPLATE = ROOT / "src" / "wxbot_studio" / "admin" / "templates" / "records.html"
CSS = ROOT / "src" / "wxbot_studio" / "admin" / "static" / "records.css"
NODE = shutil.which("node")


def _scenario_names() -> list[str]:
    if not NODE or not HARNESS.is_file():
        return []
    proc = subprocess.run([NODE, str(HARNESS), "--list"], cwd=str(ROOT), capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=30)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


SCENARIOS = _scenario_names()


class RecordFormsStatic(unittest.TestCase):
    maxDiff = None

    def test_template_page_puts_ordinary_controls_first_and_json_in_advanced_details(self):
        html = TEMPLATE.read_text(encoding="utf-8")
        for marker in ('id="template-builder"', 'id="template-name-input"', 'id="template-description-input"',
                       'id="template-builder-fields"', 'id="template-add-field"', 'id="template-field-warning"',
                       'id="template-json-advanced"', 'id="merge-builder"', 'id="split-source-builder"',
                       'id="split-new-builders"', 'id="split-add-class"'):
            self.assertIn(marker, html, "普通表单缺少数据驱动控件：" + marker)
        adv = re.search(r'<details[^>]*id="template-json-advanced"[^>]*>(.*?)</details>', html, re.S)
        self.assertIsNotNone(adv, "模板 JSON 必须放在可折叠的高级 details 入口中")
        self.assertIn('id="template-definition"', adv.group(1), "模板 JSON textarea 应在高级入口内")
        self.assertIn("高级", adv.group(0), "高级入口标题应可识别")
        for did, ta in (("merge-json-advanced", "merge-definition"), ("split-json-advanced", "split-source-definition")):
            block = re.search(r'<details[^>]*id="' + did + r'"[^>]*>(.*?)</details>', html, re.S)
            self.assertIsNotNone(block, "分类 JSON 应保留在高级 details：" + did)
            self.assertIn('id="' + ta + '"', block.group(1), "分类 JSON textarea 应在对应高级入口内")

    def test_styles_cover_ordinary_builders_and_upgrade_forms(self):
        css = CSS.read_text(encoding="utf-8")
        for marker in (".records-builder", ".records-class-builder", ".records-upgrade", ".records-advanced", ".records-field-warning"):
            self.assertIn(marker, css, "缺少普通表单样式：" + marker)

    def test_runner_is_available_and_discovers_scenarios(self):
        self.assertTrue(NODE, "需要 Node.js 运行真实前端脚本行为回归")
        self.assertTrue(HARNESS.is_file(), "缺少 JS 行为夹具 tests/admin/record_forms.js")
        self.assertGreaterEqual(len(SCENARIOS), 10, "未发现预期数量的普通表单行为场景：" + repr(SCENARIOS))


class RecordFormsBehavior(unittest.TestCase):
    maxDiff = None

    def _run(self, name: str) -> None:
        if not NODE:
            self.skipTest("需要 Node.js 运行真实前端脚本")
        proc = subprocess.run([NODE, str(HARNESS), name], cwd=str(ROOT), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=60)
        output = "--- stdout ---\n" + (proc.stdout or "") + "\n--- stderr ---\n" + (proc.stderr or "")
        self.assertEqual(proc.returncode, 0, "场景 " + name + " 未通过\n" + output)
        self.assertIn("ok - " + name, proc.stdout or "", output)


def _bind(name: str):
    def test(self: RecordFormsBehavior) -> None:
        self._run(name)
    test.__name__ = "test_" + name
    test.__doc__ = "运行真实前端脚本场景：" + name
    return test


for _name in SCENARIOS:
    setattr(RecordFormsBehavior, "test_" + _name, _bind(_name))


if __name__ == "__main__":
    unittest.main()
