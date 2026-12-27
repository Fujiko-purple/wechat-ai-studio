"""Account stage preferences stay separate across previews, workers and independent reviews."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import json, os

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tests" / "curator"),
    str(ROOT / "tools" / "eval"),
]
from governance import sample, MODEL
from test_manual import service, launch, SCOPE, DONE, refused
import test_discovery as d
import test_screening as screen
import test_member_day as day
import test_archive_review as withdrawal
from wxbot_studio.pipeline import preferences
from wxbot_studio.admin import data_assistant as admin
from wxbot_studio.admin.data_studio import StudioError
from wxbot_studio.storage import worklog
from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.curator import manual

NOTES = {k: "测试段落-" + k + "-仅限该步。" for k in preferences.PROMPTS}
VALUES = {**preferences.DEFAULTS, **NOTES}


def apply(cfg, w, rev=0, action="activate", value=VALUES):
    owner, _ = worklog.identity(w, 2, 3)
    return worklog.save(cfg.path("paths.world_db"), owner, rev, action, value, "basis")


def sent(key, result):
    def verify(messages):
        text = str(messages)
        for name, marker in NOTES.items():
            if (marker in text) != (key == name):
                raise AssertionError("wrong segment: " + name)
        return result

    return verify


class PromptTests(unittest.TestCase):
    def test_sections_and_preview_cannot_leak_other_roles(self):
        with sample() as (cfg, w):

            def api(cmd, **body):
                return admin.dispatch(cfg, cmd, {"account": 2, **body})

            info = api("open")
            self.assertEqual(set(NOTES), {r["key"] for r in info["setup"]["sections"]})
            form = dict(basis=info["basis"], revision=0, value=VALUES)
            for key in preferences.GOVERNANCE:
                output = api("rule", **form, section=key)
                sent(key, None)(output)
            for key in ("persona", "request", None):
                with self.assertRaises(StudioError):
                    api("rule", **form, section=key)
            preview = api("preview", **form, question="问句甲")
            for k, v in NOTES.items():
                self.assertEqual(
                    v in str(preview["router"]), k in ("guidance", "search_guidance"), k
                )
                self.assertEqual(
                    v in str(preview["reply"]),
                    k in ("persona", "expression", "reminder"),
                    k,
                )
            messages = preview["reply"]
            self.assertTrue(messages[-1]["content"].endswith("问句甲"))
            self.assertLess(
                messages[0]["content"].index(NOTES["reminder"]),
                messages[0]["content"].index("不能调用工具"),
            )
            result = api("review", **form, mode="activate")
            self.assertEqual({c["key"] for c in result["changes"]}, set(NOTES))
            self.assertFalse(worklog.location(cfg.path("paths.world_db")).exists())
            with self.assertRaises(ValueError):
                api(
                    "draft",
                    **dict(form, value=dict(VALUES, memory_guidance="wxid_demo")),
                )
            for keys in (preferences.LEGACY, preferences.LEGACY | {"reply_recent"}):
                old = {k: VALUES[k] for k in keys}
                restored = preferences.normalize(old, cfg, saved=True)
                self.assertEqual(restored["persona"], NOTES["persona"])
                self.assertTrue(all(not restored[k] for k in preferences.GOVERNANCE))
                with self.assertRaises(ValueError):
                    preferences.normalize(old, cfg)
            with self.assertRaises(ValueError):
                preferences.normalize(dict(old, unknown=True), cfg, saved=True)

    def test_planning_trial_uses_only_reviewed_prompt_and_does_not_search(self):
        with (
            sample() as (cfg, w),
            patch.dict(os.environ, STUDIO_EVAL_KEY="key-test"),
            patch.object(admin, "OpenAICompatClient") as client,
        ):

            def api(cmd, **body):
                return admin.dispatch(cfg, cmd, {"account": 2, **body})

            preview = dict(
                revision=0,
                basis=api("open")["basis"],
                value=VALUES,
                question="今天天气",
                stage="router",
            )
            approved = api("preview", **preview)
            trial = dict(preview, ticket=approved["ticket"], confirm=True)
            with self.assertRaises(worklog.Conflict):
                api("trial", **dict(trial, stage="reply"))
            with self.assertRaises(StudioError):
                api("preview", **dict(preview, stage="curator"))

            def once(req):
                self.assertEqual(req.purpose, "router")
                self.assertEqual(req.spec.model_id, MODEL)
                self.assertEqual(list(req.messages), approved["router"])
                self.assertFalse("tools" in req.extra)
                return CompletionResult(
                    text=json.dumps(
                        dict(
                            intent="query",
                            needs=[],
                            standalone_query="天气",
                            need_web=True,
                        )
                    ),
                    spec=req.spec,
                    usage=Usage(total_tokens=3),
                )

            client.return_value.complete.side_effect = once
            out = api("trial", **trial)
            self.assertTrue(out["valid"] and out["web"])
            self.assertFalse(out["local"])
            with self.assertRaises(worklog.Conflict):
                api("trial", **trial)
            self.assertEqual(client.return_value.complete.call_count, 1)

    def test_loaded_settings_expire_preview_and_running_rule_is_frozen(self):
        with sample() as (cfg, w):
            request = screen.REQUEST
            apply(cfg, w, action="draft")
            m = service(cfg)
            draft = m.request("preview", request)
            self.assertNotIn("account_rule", draft)
            apply(cfg, w, 1)
            refused(
                lambda: m.request(
                    "start", dict(request, token=draft["token"], consent=True)
                ),
                409,
            )
            queued = []
            llm = screen.service(
                cfg,
                sent("memory_guidance", screen.CHECK),
                sent("memory_guidance", DONE),
            ).llm
            m = manual.Manual(cfg, spawn=queued.append, llm=llm)
            pre = m.request("preview", request)
            self.assertEqual(pre["account_rule"]["revision"], 2)
            job = m.request("start", dict(request, token=pre["token"], consent=True))
            apply(cfg, w, 2, value=dict(VALUES, memory_guidance="新版收录偏好"))
            queued[0]()
            detail = m.request("detail", {**SCOPE, **job})
            self.assertEqual(detail["status"], "completed", detail["summary"])
            self.assertEqual(llm.calls, 2)
            stored = m.log.get(next(iter(_buckets(m))), job["id"])
            self.assertEqual(stored["account_rule"]["revision"], 2)
            self.assertNotIn("_account_text", stored)
            self.assertNotIn(NOTES["memory_guidance"], str(stored["task"]))
            self.assertNotIn(
                "account_rule",
                m.request("preview", dict(request, screen=False, model="local")),
            )

    def test_guidance_never_biases_first_discovery_or_reverse_check(self):
        with sample() as (cfg, w):
            d.seed(w)
            apply(cfg, w)
            req = d.REQ
            preview = service(cfg).request("preview", req)
            rows = preview["discovery"]["rows"]
            self.assertEqual(preview["discovery"]["calls"], 5)
            self.assertEqual(preview["account_rule"]["key"], "classification_guidance")
            m = service(
                cfg,
                sent(None, d.FIRST),
                sent("classification_guidance", d.SECOND),
                sent(None, d.assignments(rows)),
                sent(None, d.assignments(rows, True)),
                sent(None, d.assignments(rows, True, True)),
            )
            job = launch(m, req)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(job["discover"]["guidance"], "")
            self.assertEqual(m.llm.calls, 5)
            repeated = service(cfg).request(
                "preview", dict(req, discover=dict(match=d.MATCH, basis=job["id"]))
            )
            self.assertNotIn("account_rule", repeated)
            self.assertEqual(repeated["discovery"]["calls"], 0)

    def test_member_extraction_only_and_archive_assessment_only(self):
        with sample() as (cfg, w):
            req = day.seed(w)
            apply(cfg, w)
            m = service(
                cfg, sent("member_guidance", day.CANDIDATES), sent(None, day.VERIFIED)
            )
            self.assertEqual(
                m.request("preview", req)["account_rule"]["key"], "member_guidance"
            )
            chosen = launch(m, req)
            self.assertEqual(chosen["status"], "completed", chosen["summary"])
        with sample() as (cfg, w):
            ids = withdrawal.seed(w)
            apply(cfg, w)
            m = service(
                cfg,
                sent(
                    "archive_guidance",
                    dict(decisions=[dict(ref=1, choice="keep", reason="另有用途")]),
                ),
            )
            self.assertNotIn(
                "account_rule", m.request("preview", withdrawal.request(ids[0]))
            )
            job = launch(m, withdrawal.request(ids[0], model=MODEL))
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertFalse(job["drafts"])
            self.assertEqual(withdrawal.snapshot(w, ids[0]), (1, "active"))


def _buckets(m):
    with m.log.open() as c:
        return [r[0] for r in c.execute("SELECT DISTINCT bucket FROM jobs")]


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
