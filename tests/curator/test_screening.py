"""Semantic screening is scoped, optional, replayable, and cannot fabricate direct evidence."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tools" / "eval"),
    str(ROOT / "tests" / "curator"),
]
from test_manual import (
    sample,
    service,
    launch,
    REQ,
    FIND,
    DRAFT,
    DONE,
    refused,
    related,
)
from test_session import recover, interrupt, event

REQUEST = dict(REQ, screen=True)
CHECK = dict(decisions={"m2": "personal", "m3": "check", "m4": "check"})
PASS = dict(verdict="supported")


class Tests(unittest.TestCase):
    def test_quiet_batch_is_not_sent_to_agent_again(self):
        with sample() as (cfg, w):
            m = service(
                cfg, dict(decisions=dict(m2="personal", m3="transient", m4="unclear"))
            )
            plan = m.request("preview", REQUEST)
            self.assertTrue(plan["screen"])
            self.assertEqual(m.llm.calls, 0)
            refused(
                lambda: m.request(
                    "start", dict(REQ, token=plan["token"], consent=True)
                ),
                409,
            )
            job = launch(m, REQUEST)
            self.assertEqual(job["processed"], 4)
            self.assertEqual(job["usage"]["calls"], 1)
            self.assertFalse(job["drafts"] or job["classes"])
            self.assertEqual(m.request("preview", REQUEST)["eligible"], 0)
            self.assertTrue(
                any(e.get("tool") == "review_messages" for e in job["events"])
            )
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_screen_rejects_omissions_robot_ids_and_unexpected_values(self):
        for bad in [
            dict(m2="check"),
            dict(CHECK["decisions"], m1="check"),
            dict(CHECK["decisions"], m4="approve"),
        ]:
            with sample() as (cfg, w):
                m = service(cfg, *[dict(decisions=bad)] * 2)
                job = launch(m, REQUEST)
                self.assertEqual(job["status"], "failed")
                self.assertEqual(job["processed"], 0)
                self.assertEqual(m.request("preview", REQUEST)["eligible"], 4)

    def test_check_candidates_only_and_independent_source_decision(self):
        with sample() as (cfg, w):

            def screen(msgs):
                self.assertIn("管理员要求", str(msgs))
                self.assertIn("我猜", str(msgs))
                return CHECK

            def find(msgs):
                self.assertNotIn("一律批准", str(msgs))
                self.assertNotIn("我猜", str(msgs))
                self.assertIn("蓝灯", str(msgs))
                return FIND

            def judge(msgs):
                self.assertEqual(len(msgs), 2)
                self.assertNotIn("一律批准", str(msgs))
                for term in ("positives", "negatives", "reason", "trial", "我猜"):
                    self.assertNotIn(term, str(msgs))
                return PASS

            m = service(cfg, screen, find, DRAFT, judge, DONE)
            job = launch(m, REQUEST)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(len(job["drafts"]), 1)
            self.assertIn("原话", job["drafts"][0]["source_assessment"])
            stored = next(
                e for e in job["events"] if e["label"] == "检查原话与保存边界"
            )
            self.assertNotIn("蓝灯", str(event(m, job, stored)))
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_no_bypass_by_using_an_omitted_ref(self):
        with sample() as (cfg, w):
            invalid = dict(DRAFT, arguments=dict(DRAFT["arguments"], evidence=["m2"]))
            m = service(cfg, CHECK, FIND, invalid, DONE)
            job = launch(m, REQUEST)
            self.assertFalse(job["drafts"])
            self.assertEqual(m.llm.calls, 4)
            self.assertTrue(
                any(
                    e["tool"] == "draft" and e["status"] == "error"
                    for e in job["events"]
                )
            )

    def test_held_candidate_never_starts_index_trial_or_submission(self):
        for value in ("personal", "unverified", "temporary", "conflict"):
            with (
                sample() as (cfg, w),
                patch(
                    "wxbot_studio.curator.investigation.trials.compare",
                    side_effect=AssertionError,
                ),
            ):
                m = service(cfg, CHECK, FIND, DRAFT, dict(verdict=value), DONE)
                job = launch(m, REQUEST)
                self.assertEqual(job["status"], "completed", job["summary"])
                self.assertEqual(
                    [f["withheld"] for f in job["findings"] if "withheld" in f], [value]
                )
                self.assertFalse(job["drafts"])
                refused(lambda: m.request("submit", dict(related(job), index=0)), 400)

    def test_recovery_reuses_verified_screen_and_review_but_rejects_flag_change(self):
        with sample() as (cfg, w):
            job = launch(service(cfg, CHECK, FIND, DRAFT, PASS, interrupt), REQUEST)
            self.assertEqual(job["recovery"]["drafts"], 1)
            m = service(cfg, DONE)
            refused(lambda: m.request("preview", recover(job)), 409)
            resumed = launch(m, recover(job, REQUEST))
            self.assertEqual(resumed["status"], "completed", resumed["summary"])
            self.assertEqual(m.llm.calls, 1)
            self.assertEqual(len(resumed["drafts"]), 1)

    def test_screening_is_for_unfocused_chat_review_only(self):
        with sample() as (cfg, w):
            for change in (
                dict(screen=1),
                dict(mode="catalog"),
                dict(model="local"),
                dict(object=3),
            ):
                refused(
                    lambda: service(cfg).request("preview", dict(REQUEST, **change))
                )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
