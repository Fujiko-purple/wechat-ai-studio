"""Private diagnostics and account-level preferences, with no live model or WeChat."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from test_turn import _run, _history, _fresh_world, _cfg, FakeCall
from wxbot_studio.core.config import Config
from wxbot_studio.llm.failover import FailoverChain
from wxbot_studio.llm.types import ProviderUnavailable
from wxbot_studio.pipeline import preferences
from wxbot_studio.storage import worklog


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.w, self.scope = _fresh_world()
        self.addCleanup(self.w.close)
        self.path = Path(self.w.execute("PRAGMA database_list").fetchone()[2])
        raw = _cfg(
            paths=dict(world_db=str(self.path)),
            bot=dict(persona="默认人设不可落入摘要。"),
        )
        raw["llm"]["providers"].append(
            dict(
                provider="backup",
                model_id="second",
                context_window=150000,
                max_output_tokens=1024,
            )
        )
        self.cfg = Config(raw=raw, base_dir=self.path.parent)
        self.owner, self.room = worklog.identity(
            self.w, self.scope["account"], self.scope["group"]
        )
        self.value = dict(
            persona="蓝灯管家只说短句。",
            guidance="只查找本群读书会。",
            router=["backup", "fake"],
            reply=["fake"],
            capture=1,
        )
        self.fake = FakeCall(
            reply_text="下面见。<think>private-fragment</think> sk-read-DEADBEEF123"
        )

    def save(self, action="activate", rev=0, **kw):
        return worklog.save(
            self.path, self.owner, rev, action, dict(self.value, **kw), "base"
        )

    def turn(self, call=None, persist=True):
        return _run(
            self.w,
            self.scope,
            cfg=self.cfg,
            call=call or self.fake,
            persist_trace=persist,
        ).trace

    def test_default_and_draft(self):
        t = self.turn()
        self.assertFalse(worklog.location(self.path).exists())
        self.assertNotIn("默认人设", t.to_json())
        self.assertEqual(2, len(t.notes["calls"]))
        self.save("draft")
        t = self.turn()
        self.assertNotIn("profile", t.notes)
        self.assertNotIn("蓝灯管家", str(self.fake.requests))
        self.assertIsNone(
            worklog.read_context(self.path, t.trace_id, self.owner, self.room)
        )
        with self.assertRaises(worklog.Conflict):
            self.save()

    def test_profile_window_is_versioned_without_changing_planner_or_capture(self):
        for n in range(210):
            _history(self.w, self.scope, f"row-{n}", f"测试插话第{n}条", 300-n, "wxid_guest")
        self.cfg.raw["context"]["recent_message_count"] = 125
        def check(count):
            call = FakeCall()
            result = _run(self.w, self.scope, cfg=self.cfg, call=call)
            self.assertEqual(result.packet.notes["recent_configured"], count)
            self.assertEqual(result.packet.notes["recent_kept"], count)
            self.assertEqual(result.packet.by_section()["recent_timeline"][0].provenance["msg_uid"],
                             f"row-{210-count}")
            self.assertEqual(call.reply_requests[0].messages[-1]["content"].count("测试插话第"), count)
            self.assertEqual(self.cfg.get("context.recent_message_count"), 125)
            self.assertLessEqual(result.trace.notes["l1"]["context"]["recent_kept"], 8)
            return result
        check(125)
        self.save("activate", capture=0)  # Old saved version without a window field.
        self.assertEqual(check(125).trace.notes["profile"]["status"], "active")
        self.save("draft", 1, reply_recent=200, capture=0)
        check(125)
        self.save("activate", 2, reply_recent=200, capture=0)
        self.assertEqual(check(200).trace.notes["profile"]["capture_days"], 0)
        self.save("activate", 3, reply_recent=150, capture=0)
        check(150)
        self.save("activate", 4, reply_recent=100, capture=0)
        check(100)
        self.save("reset", 5, reply_recent=0, capture=0)
        check(125)

    def test_active_prompt_sections_only_reach_their_own_consumer(self):
        self.value = {
            **preferences.DEFAULTS,
            **self.value,
            "expression": "只用颜文字",
            "reminder": "最多回答两句",
            "search_guidance": "遇到具体发行日期才考虑搜索",
            "memory_guidance": "群主的试验请勿收录",
        }
        self.save(capture=0)
        trace = self.turn()
        plan, reply = self.fake.requests
        self.assertIsNotNone(trace.notes.get("profile"))
        self.assertEqual(trace.notes["profile"]["revision"], 1)
        for key in ("guidance", "search_guidance"):
            self.assertIn(self.value[key], str(plan.messages))
            self.assertNotIn(self.value[key], str(reply.messages))
        for key in ("persona", "expression", "reminder"):
            self.assertIn(self.value[key], reply.messages[0]["content"])
            self.assertNotIn(self.value[key], str(plan.messages))
            self.assertNotIn(self.value[key], reply.messages[-1]["content"])
        self.assertFalse(hasattr(reply, "tools"))
        self.assertNotIn(self.value["memory_guidance"], str(self.fake.requests))
        for key in preferences.PROMPTS:
            if self.value[key]:
                self.assertNotIn(self.value[key], trace.to_json())

    def test_active_text_is_scoped_and_opt_in(self):
        self.save()
        t = self.turn()
        self.assertTrue(t.notes["persist"]["ok"])
        self.assertEqual(t.notes["profile"]["revision"], 1)
        self.assertEqual(self.fake.requests[0].spec.name, "backup")
        self.assertIn("只查找本群", str(self.fake.router_requests[0].messages))
        self.assertIn("蓝灯管家", str(self.fake.reply_requests[0].messages))
        self.assertFalse(hasattr(self.fake.reply_requests[0], "tools"))
        self.assertNotIn("蓝灯管家", t.to_json())
        self.assertNotIn("private-fragment", t.to_json())
        contents = worklog.read_context(self.path, t.trace_id, self.owner, self.room)
        calls = contents["content"]["calls"]
        self.assertEqual([c["purpose"] for c in calls], ["router", "reply"])
        self.assertIn("蓝灯管家", str(calls))
        self.assertIn("下面见", str(calls))
        self.assertNotIn("private-fragment", str(calls))
        self.assertNotIn("DEADBEEF", str(calls))
        self.assertIsNone(
            worklog.read_context(self.path, t.trace_id, "another", self.room)
        )
        self.assertIsNone(
            worklog.read_context(self.path, t.trace_id, self.owner, "another")
        )
        transient = self.turn(persist=False)
        self.assertIsNone(
            worklog.read_context(self.path, transient.trace_id, self.owner, self.room)
        )
        with patch(
            "wxbot_studio.storage.worklog.time.time", return_value=contents["expires"]
        ):
            self.assertIsNone(
                worklog.read_context(self.path, t.trace_id, self.owner, self.room)
            )

    def test_shorten_rollback_and_late_writes(self):
        self.save(capture=7)
        t = self.turn()
        self.save(rev=1, capture=1)
        item = worklog.read_context(self.path, t.trace_id, self.owner, self.room)
        self.assertEqual(item["expires"] - item["saved"], 86400)
        self.save(rev=2, capture=7)
        self.assertEqual(
            item, worklog.read_context(self.path, t.trace_id, self.owner, self.room)
        )
        self.save("reset", 3)
        self.assertFalse(
            worklog.record(self.path, "late", self.owner, self.room, 3, {})
        )
        with worklog.open_work(self.path) as log:
            self.assertEqual(
                log.execute("SELECT count(*) FROM studio_contexts").fetchone()[0], 0
            )
        self.assertNotIn("profile", self.turn().notes)

    def test_each_stage_can_follow_primary_full_chain_or_return_after_custom_choices(self):
        def slot(label,time,service="fake"):
            return dict(provider=service,model=label,timeout=time,window=50000,output=3000,effort="default")
        first=slot("主",31)
        last=slot("备用",47,"backup")
        rows=[first,last]
        fake=self.fake
        received=[]
        class Client:
            @staticmethod
            def complete(req):
                received.append((req.purpose,req.spec.model_id,req.effective_timeout()))
                if req.purpose=="router" and req.spec.model_id!="备用":
                    raise ProviderUnavailable("next")
                return fake(req)
        chain=FailoverChain(preferences.providers(self.cfg),["fake"],client_factory=lambda _:Client())
        for rev,(mode,count) in enumerate((("follow",2),("primary",1),("append",3))):
            received.clear()
            custom=[slot("独立",11)] if mode=="append" else []
            choice=dict(preferences.DEFAULTS,reply=rows,router=custom,links={"router":mode})
            worklog.save(self.path,self.owner,rev,"activate",choice,"demo")
            result=self.turn(chain)
            self.assertEqual(result.status,"replied")
            targets=[("router","主",31),("router","备用",47)]
            if custom:
                targets.insert(0,("router","独立",11))
            self.assertEqual(received,targets[:count]+[("reply","主",31)])

    def test_single_failed_answer_retains_reported_tokens_in_diagnostics(self):
        from wxbot_studio.llm.providers import parse_completion
        from wxbot_studio.llm.types import CompletionRequest, ProviderBadResponse
        from wxbot_studio.pipeline.recording import Observation
        spec = preferences.providers(self.cfg)["fake"]
        request = CompletionRequest(messages=({"role": "user", "content": "test"},), spec=spec)
        def invoke(req):
            return parse_completion({
                "choices": [{"message": {"content": ""}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 22, "total_tokens": 33}
            }, spec=req.spec)
        observer = Observation(invoke, invoke, self.cfg, None, False)
        with self.assertRaises(ProviderBadResponse):
            observer(request)
        attempt = observer.calls[0]["attempts"][0]
        self.assertFalse(attempt["ok"])
        self.assertTrue(attempt["sent"])
        self.assertEqual(attempt["usage"]["total_tokens"], 33)
        self.assertEqual(observer.texts, [])

    def test_each_position_uses_own_model_window_timeout_and_effort(self):
        from wxbot_studio.llm.providers import build_payload
        def choice(model, timeout, effort="default"):
            return dict(provider="fake",model=model,window=62000,output=1220,timeout=timeout,effort=effort)
        self.save(router=[choice("计划",7,"medium"),choice("计划-重试",11)],
                  reply=[choice("写字",39,"off"),choice("再写",27,"high")])
        received=[]
        fake=self.fake
        class Client:
            @staticmethod
            def complete(req):
                received.append((req.purpose,req.effective_timeout(),build_payload(req)))
                if req.spec.name=="fake":
                    raise ProviderUnavailable("retry")
                return fake(req)
        chain=FailoverChain(preferences.providers(self.cfg),["backup"],client_factory=lambda _:Client())
        result=self.turn(chain)
        self.assertEqual(result.status,"replied")
        self.assertEqual([(p,t,b["model"]) for p,t,b in received],
                         [("router",7,"计划"),("router",11,"计划-重试"),("reply",39,"写字"),("reply",27,"再写")])
        self.assertEqual(received[0][2]["reasoning_effort"],"medium")
        self.assertNotIn("thinking",received[0][2])
        self.assertEqual(received[1][2]["thinking"]["type"],"disabled")
        self.assertNotIn("reasoning_effort",received[1][2])
        self.assertEqual(received[2][2]["thinking"]["type"],"disabled")
        self.assertEqual(received[3][2]["reasoning_effort"],"high")
        self.assertNotIn("thinking",received[3][2])
        self.assertFalse(any("tools" in data for _,_,data in received))
        self.assertEqual([r["model_id"] for r in result.attempts], ["计划","计划-重试","写字","再写"])
        self.assertEqual(chain.order,("backup",))
        self.assertEqual(self.cfg.get("llm.providers")[1]["model_id"],"second")

    def test_same_endpoint_serves_independent_single_roles(self):
        row=dict(provider="backup",model="选材",window=25000,output=2000,timeout=31,effort="low")
        self.save(router=[row],reply=[dict(row,model="撰写",timeout=84)])
        self.assertEqual(self.turn().status,"replied")
        self.assertEqual([(req.spec.model_id,req.effective_timeout()) for req in self.fake.requests],
                         [("选材",31),("撰写",84)])

    def test_shadow_and_failover(self):
        self.save()
        fake = self.fake

        class Client:
            @staticmethod
            def complete(request):
                if request.spec.name == "backup":
                    raise ProviderUnavailable("no response")
                return fake(request)

        chain = FailoverChain(
            preferences.providers(self.cfg), ["fake"], client_factory=lambda _: Client()
        )
        trace = self.turn(chain)
        self.assertEqual(trace.status, "replied")
        self.assertEqual(
            [a["provider"] for a in trace.attempts], ["backup", "fake", "fake"]
        )
        self.assertEqual(
            [a["stage"] for a in trace.attempts], ["router", "router", "reply"]
        )
        self.assertFalse(trace.attempts[0]["ok"])
        self.assertEqual(chain.order, ("fake",))
        calls = json.loads(trace.to_json())["notes"]["calls"]
        self.assertEqual(calls[0]["attempts"][1]["usage"]["total_tokens"], 160)
        self.assertEqual(calls[1]["attempts"][0]["usage"]["total_tokens"], 860)

    def test_preflight_skips_without_bill_and_rebuilds_for_larger_model(self):
        self.cfg.raw["llm"]["providers"][1].update(
            context_window=1400, max_output_tokens=1000
        )
        self.cfg.raw["llm"]["providers"].append(
            dict(
                provider="tiny",
                model_id="third",
                context_window=1200,
                max_output_tokens=600,
            )
        )
        self.save(router=["backup", "tiny", "fake"])
        fake = self.fake

        class Client:
            @staticmethod
            def complete(req):
                return fake(req)

        chain = FailoverChain(
            preferences.providers(self.cfg), ["fake"], client_factory=lambda _: Client()
        )
        t = self.turn(chain)
        self.assertEqual([r.spec.name for r in fake.requests], ["fake", "fake"])
        self.assertEqual([r["sent"] for r in t.attempts], [False, False, True, True])
        self.assertEqual(t.attempts[0]["reason_code"], "context_window_exceeded")
        self.assertEqual(t.attempts[2]["window"], 100000)
        self.assertEqual(t.attempts[2]["max_output_tokens"], 4096)
        self.assertFalse(t.notes["l1"]["degraded"])

    def test_last_attempt_uses_rebuilt_input_and_preserves_previous_distinct_preview(
        self,
    ):
        self.cfg.raw["llm"]["providers"][1].update(
            context_window=4800, max_output_tokens=500
        )
        self.cfg.raw["router"].update(
            max_input_tokens=80000, recent_message_budget_tokens=80000
        )
        for i in range(7):
            self.w.execute(
                "INSERT INTO messages(msg_uid,group_scope_id,sender_name,content,ts_ms,created_at) "
                "VALUES(?,?,?,?,?,'2026-12-10T00:00:00Z')",
                (
                    f"msg-{i}",
                    self.scope["group"],
                    "成员",
                    "近况" * 400,
                    1699999999980 + i,
                ),
            )
        self.save(router=["fake", "backup"])
        seen = []
        fake = self.fake

        class Client:
            @staticmethod
            def complete(request):
                if request.purpose == "router":
                    seen.append(request)
                    if request.spec.name == "fake":
                        raise ProviderUnavailable("down")
                return fake(request)

        chain = FailoverChain(
            preferences.providers(self.cfg), ["fake"], client_factory=lambda _: Client()
        )
        t = self.turn(chain)
        self.assertEqual(len(seen), 2)
        original = seen[0].messages[1]["content"]
        retry = seen[1].messages[1]["content"]
        self.assertLess(len(retry), len(original))
        self.assertIn("暗河第三章", retry)
        self.assertEqual(
            t.notes["l1"]["context"]["recent_kept"], retry.count("近况" * 400)
        )
        context = worklog.read_context(self.path, t.trace_id, self.owner, self.room)
        recorded = context["content"]["calls"][0]
        self.assertEqual(recorded["messages"][1]["text"], retry)
        self.assertEqual(recorded["prior"][0]["messages"][1]["text"], original)
        self.assertEqual(recorded["prior"][0]["provider"], "fake")

    def test_reply_recompilation_does_not_run_tools_or_recall_twice(self):
        self.save(router=["fake"], reply=["fake", "backup"])
        seen = []
        fake = self.fake

        class Client:
            @staticmethod
            def complete(req):
                if req.purpose == "reply":
                    seen.append(req)
                    if req.spec.name == "fake":
                        raise ProviderUnavailable("unavailable")
                return fake(req)

        from wxbot_studio.pipeline import turn
        from test_turn import _recall_ok

        recall = _recall_ok(self.scope["group"])
        chain = FailoverChain(
            preferences.providers(self.cfg), ["fake"], client_factory=lambda _: Client()
        )
        with patch.object(
            turn, "compile_context", wraps=turn.compile_context
        ) as compiler:
            outcome = _run(
                self.w,
                self.scope,
                cfg=self.cfg,
                call=chain,
                persist_trace=True,
                recall=recall,
            )
        self.assertEqual(outcome.status, "replied")
        self.assertEqual(len(recall.queries), 1)
        self.assertEqual(compiler.call_count, 2)
        self.assertEqual(seen[0].messages, seen[1].messages)
        self.assertFalse(hasattr(seen[1], "tools"))
        self.assertEqual(outcome.trace.notes["calls"][1]["max_output_tokens"], 1024)
        self.assertEqual(
            [a["max_output_tokens"] for a in outcome.trace.attempts[-2:]], [4096, 1024]
        )

    def test_registration_alone_does_not_consent_to_backup(self):
        self.cfg.raw["llm"]["failover_order"] = []
        entries = preferences.providers(self.cfg)
        self.assertEqual(preferences.defaults(self.cfg, entries, "reply"), ["fake"])
        self.cfg.raw["llm"]["failover_order"] = ["backup", "fake"]
        self.assertEqual(
            preferences.defaults(self.cfg, entries, "reply"), ["backup", "fake"]
        )

    def test_invalid_selection_and_stale_client(self):
        for kw in (
            dict(capture=True),
            dict(reply=["bad"]),
            dict(router=["fake"] * 2),
            dict(persona="sk-unwanted-DEADBEEF"),
            dict(tools=True),
            dict(guidance="<think>"),
        ):
            with self.assertRaises(ValueError):
                preferences.normalize(dict(self.value, **kw), self.cfg)
        self.save()
        client = FailoverChain(
            {"fake": preferences.providers(self.cfg)["fake"]},
            ["fake"],
            client_factory=lambda _: type("Stub", (), {"complete": self.fake})(),
        )
        t = self.turn(client)
        self.assertFalse(t.attempts[0]["sent"])
        self.assertEqual(t.attempts[0]["reason_code"], "chain_unavailable")
        self.assertEqual(t.status, "replied")
        self.w.execute("UPDATE accounts SET subject_wxid='another-bot'")
        self.assertNotIn("profile", self.turn().notes)

    def test_per_account_bound(self):
        self.save()
        for i in range(102):
            worklog.record(self.path, str(i), self.owner, self.room, 1, {"i": i})
        with worklog.open_work(self.path) as log:
            self.assertEqual(
                log.execute("SELECT count(*) FROM studio_contexts").fetchone()[0], 100
            )
        self.assertIsNone(worklog.read_context(self.path, "1", self.owner, self.room))
        self.assertEqual(
            worklog.read_context(self.path, "101", self.owner, self.room)["content"][
                "i"
            ],
            101,
        )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.errors) + len(result.failures)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
