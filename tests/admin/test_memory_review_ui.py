"""R6 内部功能页：记忆工作稿只读查看、逐项预览与显式送审（先红后绿）。

每个行为场景在 Node 最小 DOM + 可控延迟的 AdminUI.api 替身上直接运行真实
admin/static/internal.js；只使用合成替身，不连接服务、真实库或浏览器。
"""
from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "tests" / "admin" / "memory_review_ui.js"
JS = ROOT / "src" / "wxbot_studio" / "admin" / "static" / "internal.js"
TEMPLATE = ROOT / "src" / "wxbot_studio" / "admin" / "templates" / "internal.html"
CSS = ROOT / "src" / "wxbot_studio" / "admin" / "static" / "internal.css"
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


class MemoryReviewStatic(unittest.TestCase):
    maxDiff = None

    def test_template_has_review_controls_and_truthful_runtime_placeholders(self):
        html = TEMPLATE.read_text(encoding="utf-8")
        for marker in (
            'id="memory-worker-state"', 'id="memory-runtime-note"', 'id="memory-draft-reader"',
            'id="memory-draft-notice"', 'id="memory-draft-meta"', 'id="memory-draft-items"',
            'id="memory-review-panel"', 'id="memory-review-heading"', 'id="memory-review-ready"',
            'id="memory-review-result"', 'id="memory-review-outcome"', 'id="memory-review-actions"',
            'id="memory-review-confirm"', 'id="memory-review-confirm-text"',
            'id="memory-review-submit"', 'id="memory-review-hint"',
            'id="memory-draft-close"', 'id="memory-draft-pre"',
            '只读查看；覆盖保留原稿并记录原因', '当前环境阻塞，不执行任意临时脚本。',
        ):
            self.assertIn(marker, html, "内部页缺少记忆逐项预览控件或保留区：" + marker)
        submit = re.search(r'<button[^>]*id="memory-review-submit"[^>]*>', html)
        self.assertIsNotNone(submit, "缺少逐项送审按钮")
        self.assertIn("disabled", submit.group(0), "送审按钮初始必须禁用，核验并确认后才可启用")
        self.assertIn('type="button"', submit.group(0), "逐项送审按钮不是自动提交表单")

    def test_no_false_runtime_claims_or_direct_approval_controls(self):
        html = TEMPLATE.read_text(encoding="utf-8")
        js = JS.read_text(encoding="utf-8")
        stale = ("待后台适配", "尚未接入", "当前管理台不调用真实模型",
                 "调用适配器待后台接入", "本页不会送审", "不送审、不批准、不写正式")
        for text in stale:
            self.assertNotIn(text, html, "模板仍含未接通后台或旧只读口径的失实说明：" + text)
            self.assertNotIn(text, js, "脚本仍含失实或已过期的说明：" + text)
        for bad in ("/approve", "memory_review_approve", "memory_approve", "direct_approve"):
            self.assertNotIn(bad, js, "内部页脚本不得提供直接批准入口：" + bad)
            self.assertNotIn(bad, html, "内部页模板不得提供直接批准入口：" + bad)
        for marker in ("memory_review_preview", "memory_review_submit", "preview_token",
                       "review_ready", "measured_probe", "独立用量说明"):
            self.assertIn(marker, js, "脚本缺少逐项核验或独立用量口径：" + marker)

    def test_stylesheet_covers_review_panels_and_focus(self):
        css = CSS.read_text(encoding="utf-8")
        for marker in (".internal-review-panel", ".internal-review-result", ".internal-review-outcome",
                       ".internal-review-actions", ".internal-diff", ".internal-source",
                       ".internal-trial-case", ".internal-inbox-link", ".internal-unscored",
                       ".internal-worker-note"):
            self.assertIn(marker, css, "缺少逐项预览或送审样式：" + marker)
        self.assertIn(".internal-inbox-link:focus-visible", css, "收件箱链接需有可见键盘焦点")
        self.assertIn("@media(max-width:440px)", css)
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)

    def test_script_syntax_and_scenario_discovery(self):
        self.assertTrue(NODE, "需要 Node.js 运行真实前端脚本行为回归")
        self.assertTrue(HARNESS.is_file(), "缺少 JS 行为夹具 tests/admin/memory_review_ui.js")
        check = subprocess.run([NODE, "--check", str(JS)], cwd=str(ROOT), capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(check.returncode, 0, "internal.js 语法检查失败\n" + (check.stderr or ""))
        self.assertGreaterEqual(len(SCENARIOS), 10, "未发现预期数量的记忆审核行为场景：" + repr(SCENARIOS))


class MemoryReviewBehavior(unittest.TestCase):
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
    def test(self: MemoryReviewBehavior) -> None:
        self._run(name)
    test.__name__ = "test_" + name
    test.__doc__ = "运行真实前端脚本场景：" + name
    return test


for _name in SCENARIOS:
    setattr(MemoryReviewBehavior, "test_" + _name, _bind(_name))


if __name__ == "__main__":
    unittest.main(verbosity=2)
