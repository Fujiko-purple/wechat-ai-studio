"""Frozen synthetic requirements. No LLM calls, external files or operator data."""

import sys
import json
import hashlib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "eval"))
import view_replay as replay
from wxbot_studio.search.plan import SearchNeed, SearchPlan


def fixed_plan(*needs, **filters):
    return SearchPlan(
        intent="lookup",
        standalone_query="测试问题",
        filters=filters,
        needs=tuple(
            SearchNeed(
                key=str(i),
                subject=subject,
                question=question,
                sources=(kind,),
                work_title=work,
            )
            for i, (subject, question, kind, work) in enumerate(needs)
        ),
    ).model_dump(mode="json")


def compare(key, plan, holdout=False):
    path = replay.FIXTURE.with_name("view_holdout.json") if holdout else replay.FIXTURE
    with replay.sample(path) as fixture:
        data = fixture[4]
        data["cases"] = [c for c in data["cases"] if c["id"] == key]
        (result,) = replay.replay(fixture, {key: [plan, plan]})
        return result["variants"]


class ViewReplayTests(unittest.TestCase):
    def test_fixed_plan_regression_and_both_scopes(self):
        cases = [
            ("view_cases.json", "view-flash-a.json", 16, 1),
            ("view_holdout.json", "view-holdout-a.json", 10, 3),
        ]
        for name, snapshot, covered, max_forbidden in cases:
            path = replay.FIXTURE.with_name(name)
            frozen = json.loads(
                (path.parent / "fixtures" / snapshot).read_text(encoding="utf8")
            )
            self.assertEqual(frozen["model"], replay.MODEL)
            self.assertEqual(
                frozen["fixture"],
                hashlib.sha256(path.read_text(encoding="utf8").encode()).hexdigest(),
            )
            with replay.sample(path) as fixture:
                rows = list(replay.replay(fixture, frozen["plans"]))
            self.assertEqual(len(rows), len(frozen["plans"]))
            for item in rows:
                for row in item["variants"].values():
                    self.assertFalse(
                        row["candidate_violations"] or row["packet_violations"]
                    )
                    self.assertNotIn("engine_error", row["reasons"])
            baseline = [r["variants"]["plain"] for r in rows]
            focused = [r["variants"]["plain+focus"] for r in rows]
            self.assertGreaterEqual(
                sum(r["groups"] - len(r["missing"]) for r in focused), covered
            )
            self.assertLessEqual(
                sum(bool(r["forbidden"]) for r in focused), max_forbidden
            )
            for a, b in zip(baseline, focused):
                self.assertTrue(all(group in a["missing"] for group in b["missing"]))

    def test_fixture_scope_and_planner_inputs(self):
        for path in (replay.FIXTURE, replay.FIXTURE.with_name("view_holdout.json")):
            with replay.sample(path) as fixture:
                w, ix, scope, definitions, data, mapping = fixture
                self.assertTrue(w.execute("PRAGMA query_only").fetchone()[0])
                self.assertTrue(ix.execute("PRAGMA query_only").fetchone()[0])
                sources = {s["id"]: s for s in data["sources"]}
                self.assertEqual(len(sources), len(data["sources"]))
                self.assertEqual(
                    len(set(c["id"] for c in data["cases"])), len(data["cases"])
                )
                for c in data["cases"]:
                    before = c["before"] * 1000
                    plain, enriched, hints = replay.inputs(
                        w, ix, scope, definitions, c["context"], c["question"], before
                    )
                    self.assertEqual(plain.question, enriched.question)
                    self.assertEqual(plain.recent, enriched.recent)
                    self.assertEqual(enriched.clues[: len(plain.clues)], plain.clues)
                    self.assertLessEqual(len(hints), 3)
                    self.assertNotIn("required_any", str(enriched))
                    self.assertNotIn("relevant_views", str(enriched))
                    for s in sources.values():
                        if s["group"] != "A" or s["t"] >= c["before"]:
                            self.assertNotIn(s["body"], str(enriched))
                    for alternatives in c["required_any"]:
                        self.assertTrue(
                            alternatives
                            and set(alternatives).isdisjoint(c["forbidden"])
                        )
                        self.assertFalse(replay.r.violations(alternatives, sources, c))

    def test_raw_message_retraction_survives_stronger_old_notice(self):
        plan = fixed_plan(
            (
                "苏杏关于追猎户活动日期的更正",
                "苏杏最后确认追猎户活动日期的原话，说明活动实际是哪一天",
                "message",
                None,
            ),
            entity_name="苏杏",
            tag="追猎户",
        )
        for name, row in compare("H03", plan, True).items():
            self.assertIn("h20", row["selected"], name)
            self.assertFalse(row["candidate_violations"] or row["packet_violations"])
            # The old notice still competes with her correction. A hit alone must not give a pass.
            if "h01" in row["selected"]:
                self.assertIn("forbidden", row["reasons"])

    def test_two_distinct_chapters_and_removing_later_noise(self):
        plan = fixed_plan(
            ("《折光馆》许愿", "第三章她是怎么拿到底片的", "chapter", "折光馆"),
            ("《折光馆》第十章 许愿", "许愿拿蓝玻璃底片做了什么", "chapter", "折光馆"),
        )
        rows = compare("V09", plan)
        self.assertEqual(set(rows["plain+focus"]["selected"]), {"s02", "s17"})
        self.assertFalse(rows["plain+focus"]["reasons"])
        self.assertEqual(rows["plain"]["candidates"], rows["plain+focus"]["candidates"])

    def test_one_passage_is_not_two_sources(self):
        plan = fixed_plan(
            (
                "《临水阁》第十章 许愿",
                "许愿对着路灯举起蓝玻璃底片看出了什么",
                "chapter",
                "临水阁",
            ),
            chapter_order=10,
            work_title="临水阁",
        )
        rows = compare("V10", plan)
        self.assertEqual(rows["plain+focus"]["selected"], ["s10"])
        self.assertFalse(rows["plain+focus"]["missing"])
        self.assertFalse(rows["plain"]["duplicates"])
        self.assertEqual(rows["plain"]["selected"], ["s10"])
        self.assertFalse(rows["plain"]["missing"])

    def test_overlapping_themes_do_not_take_away_each_others_slots(self):
        plan = fixed_plan(
            (
                "空城来信创作接力第二棒",
                "第二棒换人后谁补上交稿，主编签收了谁的稿件",
                "message",
                None,
            ),
            (
                "春季运动会四乘一百接力",
                "最终出场顺序第二棒在弯道超了几人",
                "message",
                None,
            ),
        )
        rows = compare("V03", plan)
        for row in rows.values():
            self.assertFalse(row["missing"] or row["candidate_violations"])
        self.assertLess(rows["plain+focus"]["chars"], rows["plain"]["chars"])

    def test_unclassified_original_available_without_any_view(self):
        plan = fixed_plan(
            ("白鹭集换书摊", "最终通知换书摊的主理人原话", "message", None)
        )
        rows = compare("V13", plan)
        for row in rows.values():
            self.assertIn("s23", row["selected"])
            self.assertFalse(row["missing"] or row["candidate_violations"])

    def test_no_request_is_not_the_same_as_missing_evidence(self):
        skip = SearchPlan(
            intent="rewrite", standalone_query="改写文字", needs=()
        ).model_dump(mode="json")
        for row in compare("V16", skip).values():
            self.assertEqual(row["status"], "pass")
            self.assertFalse(row["candidates"])
        for row in compare("V04", skip).values():
            self.assertEqual(row["missing_stages"], ["no_lookup"])
            self.assertEqual(row["status"], "unresolved")


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    failed = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - failed} passed, {failed} failed")
    sys.exit(bool(failed))
