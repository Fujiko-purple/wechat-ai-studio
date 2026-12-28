"""R5 治理详情程序回执 UI：真实 govern.js 行为与静态结构回归（临时合成 DOM，不连服务/真实库）。"""
from __future__ import annotations
import shutil, subprocess, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests" / "admin" / "govern_receipts.js"
TEMPLATE = ROOT / "src" / "wxbot_studio" / "admin" / "templates" / "govern.html"
CSS = ROOT / "src" / "wxbot_studio" / "admin" / "static" / "govern.css"
SOURCE = ROOT / "src" / "wxbot_studio" / "admin" / "static" / "govern.js"
NODE = shutil.which("node")

def _names():
    if not NODE or not HARNESS.is_file(): return []
    p = subprocess.run([NODE, str(HARNESS), "--list"], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    return [x.strip() for x in p.stdout.splitlines() if x.strip()] if p.returncode == 0 else []
SCENARIOS = _names()

class GovernReceiptStatic(unittest.TestCase):
    def test_receipts_container_lives_only_inside_task_detail(self):
        html = TEMPLATE.read_text(encoding="utf-8")
        self.assertIn('<section id="gov-program-receipts" class="gov-receipts" aria-label="程序回执" hidden></section>', html)
        activity = html.index('id="gov-activity"'); receipts = html.index('id="gov-program-receipts"'); outputs = html.index('id="gov-outputs"')
        self.assertLess(activity, receipts, "程序回执应位于任务详情活动区之后")
        execution = html.index('<details id="gov-execution"')
        execution_end = html.index('</details>', execution)
        self.assertLess(execution_end, html.index('id="gov-conclusion"'), "按任务顺序先看过程，再看结论")
        self.assertLess(html.index('id="gov-conclusion"'), outputs, "结论仍先于长成果列表")
        self.assertLess(execution_end, outputs, "执行过程按需展开，长成果列表不遮挡入口")
        self.assertLess(execution, activity, "活动明细应保留在可发现的执行过程折叠区")
        self.assertLess(receipts, execution_end, "程序回执应保留在执行过程折叠区内")
        self.assertEqual(html.count('id="gov-program-receipts"'), 1, "只存在一个详情回执容器")

    def test_receipt_styles_cover_safe_folds_and_statuses(self):
        css = CSS.read_text(encoding="utf-8")
        for marker in ("#gov-program-receipts", ".gov-receipts-note", ".gov-receipts-more", ".gov-receipt-purpose", ".gov-receipt-facts",
                       ".gov-receipt-output-block", ".gov-receipt-artifacts", ".gov-receipt-artifact", ".gov-receipt-sha", ".gov-receipt-raw"):
            self.assertIn(marker, css, "缺少程序回执样式：" + marker)

    def test_source_uses_scoped_detail_cursor_and_no_download_or_polling(self):
        src = SOURCE.read_text(encoding="utf-8")
        for marker in ("program_receipts", "program_before", "next_before", "loadOlderProgramReceipts", "acceptProgramReceiptsFromDetail",
                       "textContent", "receiptPublicSnapshot"):
            self.assertTrue(marker in src, "回执实现缺少关键安全/接口标记：" + marker)
        self.assertNotIn("setInterval", src, "不得新增自动轮询")
        start = src.index("function renderReceiptCard"); end = src.index("function renderResult"); segment = src[start:end]
        self.assertNotIn("innerHTML", segment, "回执渲染必须只使用安全 DOM/textContent")
        self.assertNotIn("download", segment, "回执不得生成下载操作")
        self.assertNotIn("href", segment, "回执不得绑定任意路径 href")

    def test_runner_available_and_scenarios_discovered(self):
        self.assertTrue(NODE, "需要 Node.js 运行真实 govern.js 行为回归")
        self.assertTrue(HARNESS.is_file(), "缺少 tests/admin/govern_receipts.js")
        self.assertGreaterEqual(len(SCENARIOS), 6, "未发现预期数量的程序回执场景：" + repr(SCENARIOS))

class GovernReceiptBehavior(unittest.TestCase):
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
for _n in SCENARIOS: setattr(GovernReceiptBehavior, "test_" + _n, _bind(_n))
if __name__ == "__main__": unittest.main()
