"""End-to-end replay of recorded, public model output. No key and no network."""
import io
import json
from pathlib import Path
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools/eval"))
import turn_probe as p


class RecordedTurns(unittest.TestCase):
    def test_cases_rebuild_identical_inputs_with_the_same_visible_evidence(self):
        with redirect_stdout(io.StringIO()), patch.object(p.OpenAICompatClient, "complete", side_effect=AssertionError):
            for suite in ("pilot", "check"):
                path = p.STORE / f"turn-{suite}.json"
                expected = json.loads(path.read_text(encoding="utf8"))
                self.assertEqual(p.evaluate(suite, previous=path), expected)

    def test_historical_system_prompt_cannot_mask_changed_problem_or_other_replays(self):
        cases, sources, _ = p.load("pilot")
        path = p.STORE / "turn-pilot.json"
        first = json.loads(path.read_text(encoding="utf8"))["rows"][0]
        changed = dict(cases[0], context="这句原话跟当时不同，必须重新测。")
        with self.assertRaisesRegex(ValueError, "Changed router input"):
            p.run(changed, sources, cached=first, archive=path)
        # Unversioned replay uses the current system. Only the named offline fixture opts into the old one.
        with self.assertRaisesRegex(ValueError, "Changed router input"):
            p.run(cases[0], sources, cached=first)

    def test_the_same_name_is_not_proof_of_a_passage(self):
        case = {"required": {"a": "撤回通知"}, "exclude": ["b"], "answer": ["取消|作废"], "reject": []}
        value = p.score(case, [("a", "撤回通知", False), ("b", "撤回通知", True)], "已取消")
        self.assertEqual(value["missing"], ["a"])
        self.assertEqual(value["unwanted"], ["b"])
        self.assertTrue(value["phrase_hit"])
        self.assertFalse(value["evidence"])

    def test_holdout_keeps_answer_quality_separate_from_purity(self):
        snap = json.loads((p.STORE / "turn-check.json").read_text(encoding="utf8"))
        cases, inputs, signature = p.load("check")
        self.assertEqual(snap["fixture"], signature)
        self.assertEqual(set(inputs).intersection(p.load("pilot")[1]), set())
        self.assertEqual([c["id"] for c in cases], [s["id"] for s in snap["rows"]])
        self.assertTrue(any(r["phrase_hit"] and not r["evidence"] for r in snap["rows"]))
        self.assertTrue(all(not r["degraded"] for r in snap["rows"]))


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failures = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - failures} passed, {failures} failed")
    raise SystemExit(bool(failures))
