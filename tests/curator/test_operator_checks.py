"""A curator cannot earn a pass by dropping or reinterpreting operator examples."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tools/eval"),
    str(ROOT / "tests/curator"),
]
from governance import VIEW_REQUEST, sample, seed_projects
from test_session import interrupt, event, tool
from test_manual import DONE, SCOPE, service, launch, refused
from test_view_flow import DESIGN, FIND_PROJECTS, view
from wxbot_studio.curator import rule_trial
from wxbot_studio.ontology import repo


def design(match):
    candidate = deepcopy(DESIGN)
    candidate["arguments"]["view"]["match"] = match
    return candidate


def selection(ids):
    return dict(
        VIEW_REQUEST,
        view_checks={"positive": [ids[1]], "negative": [ids[0], ids[3], ids[4]]},
    )


GOOD = {"any": ["延迟", "测试反馈"]}
LABELS = {"matches": [True, False]}


class TestOperatorChecks(unittest.TestCase):
    def test_cannot_relabel_or_drop_negative_even_with_perfect_self_test(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            req = selection(ids)
            match = DESIGN["arguments"]["view"]["match"]
            wrong = tool(
                "test_view",
                match=match,
                should_include=ids[:4],
                should_exclude=[ids[4]],
            )
            m = service(cfg, FIND_PROJECTS, wrong, DESIGN, DONE)
            job = launch(m, req)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertFalse(job["classes"])
            self.assertIn("没有生成", job["summary"])
            trial = next(e for e in job["events"] if e["tool"] == "test_view")
            output = event(m, job, trial)["output"]
            self.assertEqual(output["stats"]["conflicts"], 2)
            self.assertEqual(output["stats"]["operator"], 4)
            self.assertEqual(output["stats"]["operator_passed"], 2)
            self.assertEqual(output["stats"]["false_hits"], 2)
            self.assertTrue(
                any(
                    e["status"] == "error" and e["tool"] == "classify"
                    for e in job["events"]
                )
            )
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())
            self.assertNotIn("view_checks_digest", job)

    def test_implicit_final_recheck_binds_operator_examples_through_save(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)

            def research(messages):
                body = str(messages)
                self.assertIn("operator_samples", body)
                self.assertIn("风廊原型", body)
                self.assertNotIn("外群专有", body)
                self.assertNotIn("以后每周四读书会", body)
                return FIND_PROJECTS

            m = service(cfg, research, design(GOOD), LABELS, DONE)
            job = launch(m, selection(ids))
            self.assertEqual(job["status"], "completed", job["summary"])
            check = job["classes"][0]["rule_test"]
            self.assertTrue(check["retested"])
            self.assertEqual(check["stats"]["operator_passed"], 4)
            self.assertTrue(
                all(x.get("operator") and x["passed"] for x in check["tests"])
            )
            preview = view(cfg, "preview", run=job["id"], **{"class": 0})
            self.assertEqual(preview["verification"]["passed"], 4)
            saved = view(
                cfg,
                "save",
                key="",
                version=0,
                token=preview["token"],
                definition=preview["definition"],
                checks=preview["verification"]["checks"],
            )
            self.assertEqual(
                view(cfg, "read", key=saved["key"])["verification"]["passed"], 4
            )
            self.assertEqual(view(cfg, "map", key=saved["key"])["counts"]["current"], 1)
            # An unseen entry should pass via its content, without editing the original example list.
            repo.create_object(
                w,
                "entity",
                3,
                dict(
                    canonical_name="键位回报",
                    entity_type="测试反馈",
                    summary="测试反馈，控制迟钝。",
                ),
            )
            self.assertEqual(view(cfg, "read", key=saved["key"])["total"], 2)

    def test_a_passing_test_cannot_be_reused_on_a_wider_final_rule(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            m = service(
                cfg, tool("test_view", match=GOOD), DESIGN, design(GOOD), LABELS, DONE
            )
            job = launch(m, selection(ids))
            self.assertEqual(len(job["classes"]), 1)
            self.assertEqual(job["classes"][0]["matches"], 1)
            checks = [
                event(m, job, e)["output"]["stats"]["operator_passed"]
                for e in job["events"]
                if e["tool"] == "test_view"
            ]
            self.assertEqual(checks, [4, 2])
            self.assertEqual(
                [e["status"] for e in job["events"] if e["tool"] == "classify"],
                ["error", "ok"],
            )

    def test_manual_exception_does_not_count_as_an_automatic_pass(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            rule = dict(GOOD, include=[ids[1]])
            m = service(cfg, FIND_PROJECTS, design(rule), DONE)
            job = launch(m, selection(ids))
            self.assertFalse(job["classes"])
            test = next(e for e in job["events"] if e["tool"] == "test_view")
            out = event(m, job, test)["output"]
            self.assertEqual(out["stats"]["operator_passed"], 3)
            self.assertEqual(out["stats"]["manual"], 1)
            self.assertIn("手动例外", str(job["findings"]))

    def test_samples_require_authorised_distinct_ids_and_catalogue_mode(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            m = service(cfg)
            for bad in (
                None,
                True,
                [],
                {"positive": [False]},
                {"negative": [ids[0], ids[0]]},
                {"negative": [ids[0]], "positive": [ids[0]]},
                {"x": []},
                {"positive": list(range(1, 10))},
            ):
                refused(
                    lambda: m.request("preview", dict(VIEW_REQUEST, view_checks=bad))
                )
            refused(
                lambda: m.request(
                    "preview", dict(VIEW_REQUEST, view_checks={"negative": [ids[-1]]})
                ),
                409,
            )
            for fields in (
                dict(model="local"),
                dict(mode="range", start="2026-12-08", end="2026-12-08"),
                dict(compare_ids=ids[:2]),
                dict(object=ids[0], test_target=True),
            ):
                refused(lambda: m.request("preview", dict(selection(ids), **fields)))
            self.assertFalse(m.log.path.exists())

    def test_signature_prevents_replacement_at_start_or_repeat_and_version_drift(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            m = service(cfg, FIND_PROJECTS, design(GOOD), LABELS, DONE)
            req = selection(ids)
            preview = m.request("preview", req)
            self.assertEqual(
                [r["id"] for r in preview["operator_samples"]],
                [ids[1], ids[0], ids[3], ids[4]],
            )
            start = dict(req, token=preview["token"], consent=True)
            modified = dict(start, view_checks={})
            refused(lambda: m.request("start", modified), 409)
            job = m.request("start", start)
            refused(lambda: m.request("start", modified), 409)
            self.assertEqual(m.request("start", start), job)
            other = m.request("preview", req)
            repo.touch_object(w, ids[0])
            refused(lambda: m.request("start", dict(start, token=other["token"])), 409)
            detail = m.request("detail", dict(SCOPE, **job))
            self.assertTrue(detail["samples_stale"])
            self.assertNotIn("operator_samples", detail)
            for action in ("preview", "map"):
                refused(lambda: view(cfg, action, run=job["id"], **{"class": 0}), 409)

    def test_interrupt_resume_preserves_required_cases_and_review(self):
        with sample() as (cfg, w):
            ids = seed_projects(w)
            req = selection(ids)
            m = service(cfg, FIND_PROJECTS, design(GOOD), LABELS, interrupt)
            old = launch(m, req)
            self.assertEqual(old["recovery"]["classes"], 1)
            resume = dict(req, recover=True, parent=old["id"])
            new = service(cfg, DONE)
            refused(lambda: new.request("preview", dict(resume, view_checks={})), 409)
            job = launch(new, resume)
            self.assertEqual(
                job["classes"][0]["rule_test"]["stats"]["operator_passed"], 4
            )
            self.assertEqual(job["usage"]["calls"], 1)

    def test_only_model_chosen_samples_can_be_truncated(self):
        fixed = [dict(id=i, expected=i <= 8) for i in range(1, 17)]
        out, conflicts, skipped = rule_trial._combine(
            fixed, {1: False, 9: True, 25: True, 26: False}
        )
        self.assertEqual((conflicts, skipped), (2, 2))
        self.assertEqual(out, {i: i <= 8 for i in range(1, 17)})


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
