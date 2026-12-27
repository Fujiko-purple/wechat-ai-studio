"""The published same-question study must be reproducible offline from the recorded gateway output."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools/eval"))
import answer_study as study
import answer_followup as supplement

CASES = json.loads(study.SOURCE.read_text(encoding="utf-8"))
REPORT = ROOT / "src/wxbot_studio/admin/static/answer-study.json"
AUDIT = study.SNAPSHOT.with_name("answer-audit.jsonl")


class ControlledStudy(unittest.TestCase):
    def test_one_substitution_is_the_only_change_in_the_fixed_size_arm(self):
        for case in CASES["cases"]:
            arms = study.subsets(case)
            a, b, c = (arms[m] for m in study.BASELINE)
            self.assertEqual(
                [len(a), len(b), len(c), len(arms["gap"])], [15, 18, 20, 18]
            )
            self.assertLessEqual(set(case["core"]), set(a))
            self.assertEqual(a, [k for k in b if k in a])
            self.assertEqual(b, [k for k in c if k in b])
            self.assertEqual(set(b) - set(arms["gap"]), {case["omit"]})
            self.assertEqual(len(set(arms["gap"]) - set(b)), 1)
            for group in study.EXTRAS:
                self.assertEqual(arms[group][:20], c)
                self.assertEqual(len(set(arms[group])), 23)
            self.assertEqual(arms["recent"], [])

    def test_blind_answers_are_reversed_with_new_labels_and_no_strategy_or_cost(self):
        case = CASES["cases"][0]
        rows = {
            mode: {"samples": [{"answer": f"opaque {i}", "input_tokens": 987654}]}
            for i, mode in enumerate(study.VARIANTS)
        }
        for audit in [None, CASES]:
            displayed = []
            for reverse in [False, True]:
                names, questions = study.ballot(
                    case, rows, 0, reverse, audit_data=audit
                )
                body = questions[-1]["content"]
                visible = json.loads(body)
                self.assertEqual("统一核对底稿" in visible, audit is not None)
                self.assertNotIn("987654", body)
                for mode in study.VARIANTS:
                    self.assertNotIn(mode, body)
                self.assertEqual(list(names), [r[0] for r in visible["匿名答复"]])
                displayed.append([r[1] for r in visible["匿名答复"]])
            self.assertEqual(displayed[0], displayed[1][::-1])

    def test_bad_votes_do_not_silently_become_scores(self):
        good = ["A", 2, 0, "可用"]
        other = ["B", 1, 0, "不全"]
        names = {"A": "first", "B": "second"}
        self.assertEqual(
            study.decode_ballot(json.dumps([other, good]), names, False)["first"][
                "quality"
            ],
            2,
        )
        for invalid in [
            [good],
            [good, good],
            [[1, 1, 0, "数字"], other],
            [["A", True, 0, "非整数"], other],
            [good, ["B", 0, 1, "事实题"]],
            [good, ["B", 0, 0, 0]],
        ]:
            with self.assertRaises(ValueError):
                study.decode_ballot(json.dumps(invalid), names, False)

    def test_supplementary_queries_have_no_authority_or_tool_parameters(self):
        q = {"kind": "message", "work": None, "order": None, "terms": "版本"}
        self.assertEqual(supplement.parse(json.dumps([q])), [q])
        self.assertEqual(supplement.parse("[]"), [])
        for invalid in [
            [q] * 5,
            [dict(q, work="未授权")],
            [dict(q, kind="web")],
            [dict(q, scope=20)],
            [dict(q, order=1)],
            [dict(q, terms=" ")],
            [dict(q, kind="chapter", order=True, work="工作")],
        ]:
            with self.assertRaises(ValueError):
                supplement.parse(json.dumps(invalid))

    def test_replay_rejects_changes_even_if_the_call_label_matches(self):
        with self.assertRaisesRegex(ValueError, "Input changed"):
            study.Log(study.SNAPSHOT).call(
                "Q1/reply/0/recent",
                study.request([{"role": "user", "content": "changed"}]),
            )

    def test_new_selection_recovers_the_missing_source_without_another_planner(self):
        for index, source, fragment in [
            (1, "N12", "海燕的水印正停在折痕上"),
            (2, "N14", "露出的页脚上分明是一个蓝印"),
        ]:
            case = CASES["cases"][index]
            recorded = study.Log(study.SNAPSHOT)
            with patch.object(
                study.OpenAICompatClient, "complete", side_effect=AssertionError
            ):
                packs = study.compile_conditions(
                    CASES, case, recorded, recover_chapters=True
                )
            self.assertEqual(recorded.used, {case["id"] + "/plan"})
            text, items = packs["current"]
            self.assertEqual(
                sum(
                    item["source"] == source and fragment in item["text"]
                    for item in items
                ),
                1,
            )
            self.assertIn(fragment, text[-1]["content"])
            self.assertLessEqual(len(items), 12)

    def test_exact_replay_of_every_public_answer_score_and_supplement(self):
        main, checks, additions = (
            study.Log(study.SNAPSHOT),
            study.Log(AUDIT),
            study.Log(supplement.LOG),
        )
        with (
            patch.object(
                study.OpenAICompatClient, "complete", side_effect=AssertionError
            ),
            redirect_stdout(io.StringIO()),
        ):
            responses = study.answers(CASES, main)
            study.grade(CASES, responses, main)
            study.grade(CASES, responses, checks, audit=True)
            extra = supplement.run(CASES, study.Log(study.SNAPSHOT), additions)
            result = study.export_report(CASES, responses, main, followup=extra)
        self.assertEqual(main.used, set(main.rows))
        self.assertEqual(checks.used, set(checks.rows))
        self.assertEqual(additions.used, set(additions.rows))
        self.assertEqual(sum(s["purpose"] == "reply" for s in main.rows.values()), 82)
        self.assertEqual(sum(s["purpose"] == "router" for s in main.rows.values()), 6)
        self.assertEqual(
            sum(s["purpose"] == "reply" for s in additions.rows.values()), 3
        )
        self.assertEqual(result, json.loads(REPORT.read_text(encoding="utf-8")))
        public = REPORT.read_text(encoding="utf-8").lower()
        for forbidden in (
            study.MARKER.lower(),
            "api_key",
            "@chatroom",
            "reasoning_content",
            "<think",
            "base_url",
        ):
            self.assertNotIn(forbidden, public)
        for case in result["cases"]:
            self.assertSetEqual(set(case["variants"]), set(study.VARIANTS))
            rows = case["variants"]
            q = case["id"]
            for mode in study.BASELINE:
                self.assertEqual(
                    main.rows[f"{q}/reply/0/{mode}"]["input"],
                    main.rows[f"{q}/reply/1/{mode}"]["input"],
                )
            if not rows["current"]["refs"]:
                self.assertEqual(
                    main.rows[f"{q}/reply/0/current"]["input"],
                    main.rows[f"{q}/reply/0/recent"]["input"],
                )
            self.assertEqual(
                bool(case["followup"]["extra"]), bool(case["followup"]["responses"])
            )
            self.assertFalse(
                set(rows["current"]["refs"]) & set(case["followup"]["extra"])
            )
            self.assertEqual(len(case["history"].splitlines()), case["count"])
        quotes = responses["Q2"]
        self.assertFalse(quotes["gap"]["samples"][0]["contains_quote"])
        self.assertTrue(
            any(
                s["contains_quote"] and not s["exact"]
                for s in quotes["fifteen"]["samples"]
            )
        )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failures = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failures} passed, {failures} failed")
    raise SystemExit(bool(failures))
