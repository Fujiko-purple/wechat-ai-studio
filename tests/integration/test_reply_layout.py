"""Replay the exact synthetic L4 payloads. No gateway key, account state or network required."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools/eval"))
import reply_layout as layout
from wxbot_studio.llm.providers import build_payload


class LayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved = json.loads(layout.SNAPSHOT.read_text(encoding="utf-8"))

    def test_recorded_payloads_are_bound_to_both_real_model_settings(self):
        with patch.object(layout.OpenAICompatClient, "complete", side_effect=AssertionError), redirect_stdout(StringIO()):
            actual = layout.gather(frozen=self.saved)
        self.assertEqual(len(actual["cases"]), 21)
        self.assertEqual(len(actual["results"]), 41)
        for mode in layout.LAYOUTS:
            self.assertEqual(sum(c[mode]["hit"] for c in actual["cases"]), {"before":14,"after":21}[mode])
            self.assertEqual(sum(c[mode]["quick"]["hit"] for c in actual["cases"]), {"before":13,"after":18}[mode])
        early = (Path(layout.QUICK).parent/"reply-layout-history.json").read_text(encoding="utf-8")
        prior = json.loads(early)["history"]
        self.assertEqual(prior[0]["missing"], ["day"])
        self.assertEqual(prior[-1]["missing"], ["week"])

    def test_same_timeline_distinct_senders_and_direct_references(self):
        d = self.saved
        by_key = {c["key"]:c for c in d["cases"]}
        def text(key, mode="after"):
            return d["results"][by_key[key][mode]["request"]]["messages"][-1]["content"]
        self.assertEqual(text("lan","before"), text("lin","before"))
        self.assertNotEqual(text("lan"), text("lin"))
        self.assertEqual(text("lan").split("【本轮消息信息】")[0], text("lin").split("【本轮消息信息】")[0])
        self.assertIn("#188 〔引用 #179〕", text("anchor"))
        self.assertTrue(text("outside").startswith("【窗口外直接引用"))
        self.assertIn("#200 ",text("outside"))
        self.assertIn("原文", text("quote","before"))
        self.assertNotIn("msg_uid=", text("quote"))
        self.assertIn("上周日", text("week"))
        self.assertIn("本周一", text("week"))
        self.assertIn("本周三", text("friday"))
        self.assertIn("上周三", text("monday"))
        self.assertEqual(text("tie").count("赞成用圆桌。"), 2)
        self.assertIn("归档顺序", text("tie"))

    def test_no_hidden_request_capabilities_or_evaluation_answers_in_payload(self):
        for case, rows in layout.cases():
            for build in (layout.previous, layout.current):
                for fast in (True,False):
                    request, _ = layout.request_for(build(case,rows), fast=fast)
                    body = build_payload(request)
                    self.assertNotIn("tools",body)
                    self.assertNotIn("tool_choice",body)
                    self.assertNotIn(case.note, str(body))
                    self.assertTrue(body["messages"][-1]["content"].endswith(case.question))
        raw = layout.SNAPSHOT.read_text(encoding="utf-8")
        for tag in ("<think>", "reasoning_content", "STUDIO_EVAL_KEY", "api_key", "wxid_", "@chatroom"):
            self.assertNotIn(tag, raw)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    errors = len(result.errors)+len(result.failures)
    print(f"{result.testsRun-errors} passed, {errors} failed")
    sys.exit(bool(errors))
