"""R3/R4 普通合并拆分、中文回执、列表同步与同题试查：动态选择器、去向、版本绑定、索引重试、问题绑定与在途隔离（先红后绿）。

行为场景在 Node 最小 DOM + 可控延迟的 AdminUI.api 替身上执行真实
admin/static/reorg.js；仅合成替身，不连接服务、真实库、网络或浏览器。
"""
from __future__ import annotations
import re, shutil, subprocess, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests" / "admin" / "reorg_forms.js"
TEMPLATE = ROOT / "src" / "wxbot_studio" / "admin" / "templates" / "reorganize.html"
CSS = ROOT / "src" / "wxbot_studio" / "admin" / "static" / "reorg.css"
NODE = shutil.which("node")

def _names():
    if not NODE or not HARNESS.is_file(): return []
    p = subprocess.run([NODE, str(HARNESS), "--list"], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    return [x.strip() for x in p.stdout.splitlines() if x.strip()] if p.returncode == 0 else []
SCENARIOS = _names()

class ReorgFormsStatic(unittest.TestCase):
    def test_page_has_ordinary_merge_builder_alongside_advanced_json(self):
        html = TEMPLATE.read_text(encoding="utf-8")
        for marker in ('id="reorg-ordinary-merge"', 'id="reorg-ordinary-reset"', 'id="reorg-object-query"', 'id="reorg-object-type"',
                       'id="reorg-object-search"', 'id="reorg-object-list-status"', 'id="reorg-object-list"', 'id="reorg-object-prev"',
                       'id="reorg-object-next"', 'id="reorg-object-page"', 'id="reorg-ordinary-guard"', 'id="reorg-ordinary-error"',
                       'id="reorg-merge-retain"', 'id="reorg-merge-absorb-list"', 'id="reorg-merge-fields"', 'id="reorg-merge-sources"',
                       'id="reorg-merge-aliases"', 'id="reorg-merge-links"', 'id="reorg-merge-children"',
                       'id="reorg-ordinary-split"', 'id="reorg-split-reset"', 'id="reorg-split-query"', 'id="reorg-split-type"', 'id="reorg-split-search"',
                       'id="reorg-split-list-status"', 'id="reorg-split-list"', 'id="reorg-split-prev"', 'id="reorg-split-next"', 'id="reorg-split-page"',
                       'id="reorg-split-guard"', 'id="reorg-split-error"', 'id="reorg-split-source"', 'id="reorg-split-editor"',
                       'id="reorg-split-source-action"', 'id="reorg-split-primary-part"', 'id="reorg-split-source-fields-wrap"', 'id="reorg-split-source-fields"',
                       'id="reorg-split-add-part"', 'id="reorg-split-parts"', 'id="reorg-split-aliases"', 'id="reorg-split-links"', 'id="reorg-split-children"',
                       'id="reorg-plan"', 'id="reorg-preview"', 'id="reorg-save"', 'id="reorg-submit"',
                       'id="reorg-trial"', 'id="reorg-trial-title"', 'id="reorg-trial-method"', 'id="reorg-trial-questions"', 'id="reorg-trial-run"', 'id="reorg-trial-status"', 'id="reorg-trial-help"', 'id="reorg-trial-error"', 'id="reorg-trial-result"',
                       'id="reorg-preview-summary"', 'id="reorg-raw-details"', 'id="reorg-preview-out"', 'id="reorg-list-sync-help"'):
            self.assertIn(marker, html, "缺少普通合并/高级计划结构：" + marker)
        self.assertIn('<h3 id="reorg-ordinary-title">合并知识</h3>', html)
        self.assertIn('<h3 id="reorg-split-title">拆分知识</h3>', html)
        self.assertRegex(html, r'<label[^>]+for="reorg-object-query"[^>]*>[^<]*名称', "按名称选择应有可访问中文标签")
        self.assertRegex(html, r'<details[^>]*(?:reorg-advanced|reorg-json)[^>]*>', "高级 JSON 应保留在折叠高级入口")
        # 高级 JSON 文本域必须仍存在，不以普通表单替换旧入口。
        self.assertRegex(html, r'(?s)<details[^>]*id="reorg-advanced-json"[^>]*>.*?<textarea[^>]*id="reorg-plan".*?</details>', "原高级计划输入需保留在高级入口")
        # 普通中文摘要默认可见容器；完整原始 JSON 仍由原 reorg-preview-out 保存在默认折叠的高级详情。
        self.assertRegex(html, r'<section[^>]*id="reorg-preview-summary"[^>]*>', "应有普通中文回执摘要容器")
        self.assertRegex(html, r'(?s)<details[^>]*id="reorg-raw-details"[^>]*>(?!.*?\bopen\b).*?<pre[^>]*id="reorg-preview-out".*?</details>', "原原始输出应保留在默认折叠的高级详情")

    def test_styles_cover_builder_candidates_and_difference_rows(self):
        css = CSS.read_text(encoding="utf-8")
        for marker in (".reorg-ordinary", ".reorg-object-card", ".reorg-merge-selection", ".reorg-diff-row", ".reorg-ordinary-guard",
                       ".reorg-ordinary-split", ".reorg-split-editor", ".reorg-split-part", ".reorg-split-msg", ".reorg-split-range",
                       ".reorg-receipt", ".reorg-receipt-count", ".reorg-receipt-conflict", ".reorg-raw-receipt",
                       ".reorg-card-status", ".reorg-sync", ".reorg-sync-badge", ".reorg-sync-hint", ".reorg-sync-actions",
                       ".reorg-trial", ".reorg-trial-actions", ".reorg-trial-result", ".reorg-trial-case", ".reorg-trial-meaning", ".reorg-trial-raw"):
            self.assertIn(marker, css, "缺少普通合并/拆分样式：" + marker)

    def test_runner_available_and_scenarios_discovered(self):
        self.assertTrue(NODE, "需要 Node.js 运行真实前端脚本行为回归")
        self.assertTrue(HARNESS.is_file(), "缺少 tests/admin/reorg_forms.js")
        self.assertGreaterEqual(len(SCENARIOS), 10, "未发现预期数量的普通合并场景：" + repr(SCENARIOS))

class ReorgFormsBehavior(unittest.TestCase):
    def _run(self, name):
        if not NODE: self.skipTest("需要 Node.js")
        p = subprocess.run([NODE, str(HARNESS), name], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        out = "--- stdout ---\n" + (p.stdout or "") + "\n--- stderr ---\n" + (p.stderr or "")
        self.assertEqual(p.returncode, 0, "场景 " + name + " 未通过\n" + out)
        self.assertIn("ok - " + name, p.stdout or "", out)

def _bind(name):
    def test(self): self._run(name)
    test.__name__ = "test_" + name
    return test
for _n in SCENARIOS: setattr(ReorgFormsBehavior, "test_" + _n, _bind(_n))
if __name__ == "__main__": unittest.main()
