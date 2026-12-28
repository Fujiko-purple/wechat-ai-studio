"""Opt-in governance paths, private account choices and attempt-level receipts. No real network."""

from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import json
import os

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_manual import sample, service, launch, SCOPE, REQ, DONE
from test_screening import CHECK
from test_daily_schedule import fixture, when
from test_discovery import GUIDED, seed, FIRST, SECOND, assignments
from wxbot_studio.curator import manual, model_routes, runner
from wxbot_studio.curator.manifest import ACCOUNT, Problem
from wxbot_studio.runtime import daily
from wxbot_studio.pipeline import preferences
from wxbot_studio.llm.types import (
    ProviderUnavailable,
    resolve_streaming,
    resolve_timeouts,
)
from wxbot_studio.storage import worklog


def row(model, timeout=30, **more):
    return dict(
        dict(
            provider="账号服务",
            model=model,
            window=62000,
            output=4096,
            effort="default",
            timeout=timeout,
        ),
        **more,
    )


def configure(w, s, provider_options=None, **routes):
    cfg = s.cfg
    cfg.raw["llm"] = {
        "providers": [
            dict(
                provider="账号服务",
                model_id="default",
                context_window=62000,
                max_output_tokens=4096,
                base_url="https://example.invalid/v1",
                api_key="PRIVATE_TESTING_ONLY",
                **(provider_options or {}),
            )
        ]
    }
    owner = worklog.identity(w, 2)
    with worklog.open_work(s.world_path) as log:
        active = worklog.revision(log, owner)
    return worklog.save(
        s.world_path,
        owner,
        (active or {}).get("revision", 0),
        "activate",
        {**preferences.DEFAULTS, **routes},
        "base",
    )


class RoutingTest(unittest.TestCase):
    def test_user_confirms_scope_then_screen_and_curator_have_separate_chains(self):
        with sample() as (cfg, w):

            def offline(messages):
                raise ProviderUnavailable("PRIVATE_TESTING_ONLY")

            m = service(cfg, offline, CHECK, DONE)
            configure(
                w, m, screen=[row("筛查A", 9), row("筛查B", 14)], curator=[row("整理C")]
            )
            self.assertIn(
                "screen", m.request("options", {})["groups"][0]["model_stages"]
            )
            request = dict(REQ, screen=True, model=ACCOUNT)
            preview = m.request("preview", request)
            self.assertEqual(list(preview["model_routes"]), ["screen", "curator"])
            self.assertIn("14 秒", preview["model_label"])
            self.assertNotIn("example.invalid", str(preview))
            task = launch(m, request)
            self.assertEqual(task["status"], "completed", task.get("error"))
            self.assertEqual(task["usage"]["calls"], 3)
            self.assertEqual(task["usage"]["unknown_calls"], 1)
            calls = [e for e in task["events"] if e["kind"] == "model"]
            self.assertEqual([c["model"] for c in calls], ["筛查A", "筛查B", "整理C"])
            self.assertEqual([c["attempt"] for c in calls], [1, 2, 1])
            self.assertEqual(calls[0]["status"], "error")
            self.assertNotIn("PRIVATE_TESTING_ONLY", str(task))
            self.assertFalse(w.execute("SELECT 1 FROM proposals").fetchone())

    def test_preview_does_not_allow_redirection_or_unapproved_stage(self):
        with sample() as (cfg, w):
            m = service(cfg, DONE)
            req = dict(REQ, model=ACCOUNT)
            configure(w, m, archive=[row("archive")])
            with self.assertRaises(Problem):
                m.request("preview", req)
            configure(w, m, curator=[row("one")])
            pre = m.request("preview", req)
            configure(w, m, curator=[row("two")])
            with self.assertRaises(Problem):
                m.request("start", dict(req, token=pre["token"], consent=True))
            self.assertEqual(m.llm.calls, 0)
            # Explicit trial selection stays on the isolated channel.
            result = launch(m, REQ)
            self.assertEqual(
                [e["model"] for e in result["events"] if e["kind"] == "model"],
                [REQ["model"]],
            )

    def test_dependent_job_binds_effective_main_route(self):
        with sample() as (cfg,w):
            m=service(cfg,DONE)
            configure(w,m,reply=[row("新版主回复"),row("备用")],links={"curator":"follow"})
            req=dict(REQ,model=ACCOUNT)
            preview=m.request("preview",req)
            self.assertEqual([r["model"] for r in preview["model_routes"]["curator"]],["新版主回复","备用"])
            configure(w,m,reply=[row("改过的主回复")],links={"curator":"follow"})
            with self.assertRaises(Problem):
                m.request("start",dict(req,token=preview["token"],consent=True))
            self.assertFalse(m.llm.calls)

    def test_service_change_in_flight_cannot_redirect_the_fallback(self):
        with sample() as (cfg, w):

            def changed(messages):
                configure(w, m, curator=[row("one"), row("new")])
                raise ProviderUnavailable("offline")

            m = service(cfg, changed, DONE)
            configure(w, m, curator=[row("one"), row("old")])
            task = launch(m, dict(REQ, model=ACCOUNT))
            self.assertEqual(task["status"], "failed")
            self.assertEqual(m.llm.calls, 1)
            self.assertEqual(task["processed"], 0)

    def test_classification_and_audit_read_the_classification_stage(self):
        with sample() as (cfg, w):
            seed(w)
            m = service(cfg)
            configure(w, m, classify=[row("主题")], curator=[row("正常管家")])
            req = dict(GUIDED, model=ACCOUNT)
            pre = m.request("preview", req)
            rows = pre["discovery"]["rows"]
            job = launch(
                service(
                    cfg,
                    FIRST,
                    SECOND,
                    assignments(rows),
                    assignments(rows, chosen=True),
                    assignments(rows, True, True),
                ),
                req,
            )
            self.assertEqual(job["status"], "completed", job.get("error"))
            self.assertEqual(
                {e.get("model") for e in job["events"] if e["kind"] == "model"},
                {"主题"},
            )

    def test_worker_pins_approved_service_even_without_startup_trial(self):
        with (
            sample() as (cfg, w),
            patch.dict("os.environ", STUDIO_EVAL_KEY=""),
            patch.object(runner, "OpenAICompatClient") as factory,
        ):
            m = manual.Manual(cfg, spawn=lambda f: f())
            configure(
                w,
                m,
                curator=[
                    row("small", window=256, output=10),
                    row("final", 26, effort="high"),
                ],
            )
            factory.return_value.complete.return_value = SimpleNamespace(
                text=json.dumps(DONE), usage=SimpleNamespace(total_tokens=8)
            )
            task = launch(m, dict(REQ, model=ACCOUNT))
            self.assertEqual(task["status"], "completed", task.get("error"))
            self.assertEqual(task["usage"]["calls"], 1)
            req = factory.return_value.complete.call_args.args[0]
            self.assertEqual(req.spec.model_id, "final")
            self.assertEqual(req.effective_max_output(), 4096)
            self.assertEqual(req.extra["reasoning_effort"], "high")
            self.assertEqual(req.effective_timeout(), 26)
            self.assertEqual(req.extra["response_format"], {"type": "json_object"})
            self.assertFalse(
                any(
                    e["kind"] == "model" and e["model"] == "small"
                    for e in task["events"]
                )
            )

    def test_each_approved_position_sizes_the_same_input_against_its_own_window(self):
        with (
            sample() as (cfg, w),
            patch.dict(os.environ, STUDIO_EVAL_KEY=""),
            patch.object(runner, "OpenAICompatClient") as factory,
        ):
            m = manual.Manual(cfg, spawn=lambda fn: fn())
            configure(w, m, curator=[
                row("放不下", window=256, output=128),
                row("首选", window=62_000, output=61_999),
                row("备用", window=1_000_000, output=128_000),
            ])
            client = factory.return_value
            client.complete.side_effect = [
                ProviderUnavailable("stub offline"),
                SimpleNamespace(text=json.dumps(DONE), usage=SimpleNamespace(total_tokens=8)),
            ]
            task = launch(m, dict(REQ, model=ACCOUNT))
            self.assertEqual(task["status"], "completed", task["summary"])
            self.assertEqual(task["usage"]["calls"], 2)
            first, second = [call.args[0] for call in client.complete.call_args_list]
            self.assertEqual((first.spec.model_id, second.spec.model_id), ("首选", "备用"))
            self.assertEqual(first.messages, second.messages)
            self.assertEqual(first.spec.max_output_tokens, 61_999)
            self.assertEqual(first.effective_max_output(), model_routes.request_output(62_000, 61_999, first.messages))
            self.assertTrue(4_000 < first.effective_max_output() < 61_999)
            self.assertEqual(second.effective_max_output(), 128_000)

    def test_daily_uses_declared_provider_and_reserves_backups(self):
        with fixture(dict(items=[])) as (w, s, req, api, enroll, now):
            configure(w, s, member=[row("每日"), row("每日二号")])
            plan = enroll()
            self.assertIn("每日二号", plan["config"]["model_label"])
            now[0] = when(s, "2026-12-09T04:00")
            daily.tick(s, plan, clock=lambda: now[0])
            hist = api("status")["history"][0]
            self.assertEqual(hist["reserved"], 4)
            self.assertEqual(hist["calls"], 1)
            job = s.request("detail", dict(SCOPE, id=hist["job"]))
            self.assertEqual(
                [e["model"] for e in job["events"] if e["kind"] == "model"], ["每日"]
            )
            configure(w, s, member=[row("变更")])
            self.assertTrue(api("status")["issue"])

    def test_preview_binds_effective_streaming_and_dimension_timeouts_per_position(self):
        with sample() as (cfg, w):
            m = service(cfg, DONE)
            configure(
                w,
                m,
                provider_options=dict(
                    use_streaming=True,
                    connect_timeout_s=1.5,
                    first_response_timeout_s=2.5,
                    stall_timeout_s=3.5,
                ),
                curator=[
                    row("同模型", 9),
                    row(
                        "同模型",
                        9,
                        use_streaming=False,
                        connect_timeout_s=0.4,
                        first_response_timeout_s=0.8,
                        stall_timeout_s=1.1,
                    ),
                    row("同模型", 9),
                ],
            )
            preview = m.request("preview", dict(REQ, model=ACCOUNT))
            routes = preview["model_routes"]["curator"]
            self.assertEqual(len(routes), 3)
            self.assertEqual([r["model"] for r in routes], ["同模型"] * 3)
            self.assertEqual([r["timeout"] for r in routes], [9, 9, 9])
            self.assertEqual([r["use_streaming"] for r in routes], [True, False, True])
            self.assertEqual(
                [r["connect_timeout_s"] for r in routes], [1.5, 0.4, 1.5]
            )
            self.assertEqual(
                [r["first_response_timeout_s"] for r in routes], [2.5, 0.8, 2.5]
            )
            self.assertEqual([r["stall_timeout_s"] for r in routes], [3.5, 1.1, 3.5])
            self.assertEqual(m.llm.calls, 0)

    def test_changed_streaming_timeout_requires_fresh_preview_before_start(self):
        with sample() as (cfg, w):
            m = service(cfg, DONE)
            original = [
                row(
                    "同模型",
                    9,
                    use_streaming=True,
                    connect_timeout_s=2,
                    first_response_timeout_s=3,
                    stall_timeout_s=4,
                )
            ]
            configure(w, m, curator=original)
            request = dict(REQ, model=ACCOUNT)
            preview = m.request("preview", request)
            configure(w, m, curator=[dict(original[0], stall_timeout_s=1.1)])
            with self.assertRaises(Problem):
                m.request("start", dict(request, token=preview["token"], consent=True))
            self.assertEqual(m.llm.calls, 0)

    def test_approved_worker_applies_each_positions_parameters_and_fallback(self):
        with (
            sample() as (cfg, w),
            patch.dict(os.environ, STUDIO_EVAL_KEY=""),
            patch.object(runner, "OpenAICompatClient") as factory,
        ):
            m = manual.Manual(cfg, spawn=lambda fn: fn())
            configure(
                w,
                m,
                curator=[
                    row(
                        "同模型",
                        2,
                        use_streaming=True,
                        connect_timeout_s=1.2,
                        first_response_timeout_s=2.3,
                        stall_timeout_s=3.4,
                    ),
                    row(
                        "同模型",
                        11,
                        use_streaming=False,
                        connect_timeout_s=0.4,
                        first_response_timeout_s=0.8,
                        stall_timeout_s=1.1,
                    ),
                ],
            )
            client = factory.return_value
            client.complete.side_effect = [
                ProviderUnavailable("stub stream interruption"),
                SimpleNamespace(
                    text=json.dumps(DONE), usage=SimpleNamespace(total_tokens=8)
                ),
            ]
            task = launch(m, dict(REQ, model=ACCOUNT))
            self.assertEqual(task["status"], "completed", task.get("error"))
            self.assertEqual(client.complete.call_count, 2)
            first, second = [call.args[0] for call in client.complete.call_args_list]
            expected = [
                # Explicit dimensions remain bound, but timeout=2 remains this call's total ceiling.
                ("同模型", 2, True, 1.2, 2.3, 3.4, 1.2, 2.0, 2.0),
                ("同模型", 11, False, 0.4, 0.8, 1.1, 0.4, 0.8, 1.1),
            ]
            for req, (
                model,
                total,
                streaming,
                connect,
                first_response,
                stall,
                effective_connect,
                effective_first,
                effective_stall,
            ) in zip((first, second), expected):
                self.assertEqual(req.spec.model_id, model)
                self.assertIs(req.spec.use_streaming, streaming)
                self.assertIs(resolve_streaming(req), streaming)
                self.assertEqual(req.spec.timeout_s, total)
                self.assertEqual(req.spec.connect_timeout_s, connect)
                self.assertEqual(req.spec.first_response_timeout_s, first_response)
                self.assertEqual(req.spec.stall_timeout_s, stall)
                self.assertEqual(req.effective_timeout(), float(total))
                self.assertEqual(
                    resolve_timeouts(req).to_trace(),
                    {
                        "connect_s": effective_connect,
                        "first_response_s": effective_first,
                        "stall_s": effective_stall,
                        "total_s": float(total),
                    },
                )
            self.assertEqual(task["usage"]["calls"], 2)

    def test_inflight_timeout_change_stops_route_before_a_backup_call(self):
        with (
            sample() as (cfg, w),
            patch.dict(os.environ, STUDIO_EVAL_KEY=""),
            patch.object(runner, "OpenAICompatClient") as factory,
        ):
            m = manual.Manual(cfg, spawn=lambda fn: fn())
            original = [
                row(
                    "主",
                    9,
                    use_streaming=True,
                    connect_timeout_s=1.2,
                    first_response_timeout_s=2.3,
                    stall_timeout_s=3.4,
                ),
                row(
                    "备",
                    11,
                    use_streaming=False,
                    connect_timeout_s=0.4,
                    first_response_timeout_s=0.8,
                    stall_timeout_s=1.1,
                ),
            ]
            configure(w, m, curator=original)
            seen = []

            def complete(req):
                seen.append(req)
                # Only a dimension parameter changes while the first provider is in flight.
                configure(
                    w,
                    m,
                    curator=[dict(original[0], stall_timeout_s=5.5), original[1]],
                )
                raise ProviderUnavailable("stub offline")

            factory.return_value.complete.side_effect = complete
            task = launch(m, dict(REQ, model=ACCOUNT))
            self.assertEqual(task["status"], "failed")
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0].spec.model_id, "主")
            self.assertIs(seen[0].spec.use_streaming, True)
            self.assertEqual(seen[0].spec.stall_timeout_s, 3.4)


if __name__ == "__main__":
    unittest.main()
