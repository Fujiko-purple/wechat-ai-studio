"""End-to-end comparisons use a disposable group, a scoped draft and a provider fixture."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "src"),
    str(ROOT / "tests" / "curator"),
    str(ROOT / "tools" / "eval"),
]
from governance import sample
from test_manual import SCOPE
from test_topic_probe import setup
from wxbot_studio.admin import data_discussions as api, data_topic_turn
from wxbot_studio.admin.data_studio import StudioError
from wxbot_studio.context.router import router_prompt
from wxbot_studio.curator import manifest, topic_turn, shadow
from wxbot_studio.curator.inventory import Inventory
from wxbot_studio.llm.types import Usage, CompletionResult
from wxbot_studio.ontology import repo
from wxbot_studio.storage import worklog

VALID = [dict(need="a", topic=1, query="跳跃延迟")]


class Provider:
    def __init__(self, *, picks=VALID, sources=("entity",), after=None):
        self.picks, self.sources, self.after = picks, sources, after
        self.calls = []

    def __call__(self, req):
        self.calls.append(req)
        if self.after:
            self.after(len(self.calls))
        if req.purpose == "router":
            body = dict(
                intent="local",
                standalone_query="有哪些未关单的迭代？",
                need_web=False,
                needs=[
                    dict(
                        key="a",
                        subject="迭代",
                        question="哪些没有完成",
                        sources=self.sources,
                    )
                ],
            )
            if "topic_choices" in req.messages[0]["content"] and self.picks is not None:
                body["topic_choices"] = self.picks
            text = json.dumps(body, ensure_ascii=False)
        else:
            text = (
                "根据此前记录，跳跃输入延迟。"
                if "跳跃延迟" in str(req.messages)
                else "目前资料不够。"
            )
        return CompletionResult(
            text,
            Usage(prompt_tokens=90, completion_tokens=6, total_tokens=96),
            req.spec,
        )


@contextmanager
def fixture():
    with (
        sample() as (cfg, w),
        patch.dict(os.environ, {"STUDIO_EVAL_KEY": "LOCAL-DUMMY-KEY"}),
    ):
        ids, spec = setup(cfg, w)
        w.execute(
            "UPDATE messages SET ts_ms=ts_ms+1,content='有哪些未关单的迭代？' WHERE msg_uid='m2'"
        )
        w.execute(
            "UPDATE messages SET ts_ms=ts_ms+2,content='未来不进入测试' WHERE msg_uid='m3'"
        )
        w.execute(
            "UPDATE messages SET ts_ms=ts_ms+1,content='同刻不进入测试' WHERE msg_uid='m4'"
        )
        w.execute(
            "UPDATE messages SET content='测试群发言 LOCAL-DUMMY-KEY' WHERE msg_uid='m1'"
        )
        scope = manifest.authorize(w, **SCOPE)

        def call(action, **kw):
            return api.dispatch(cfg, action, {**SCOPE, **kw})

        row = w.execute("SELECT * FROM messages WHERE msg_uid='m2'").fetchone()
        ref = api.reference(scope, row)
        first = call("open", ref=ref, recent=100)
        basis = dict(
            ref=ref, window=first["window"], recent=100, run=spec["probe_topics"]["run"]
        )
        yield cfg, w, ids, scope, basis, call


def confirmed(call, basis):
    preview = call("topic-preview", **basis)
    return dict(basis, confirm=True, ticket=preview["ticket"])


def fake(provider):
    return patch.object(
        data_topic_turn.OpenAICompatClient, "complete", side_effect=provider
    )


class TopicTurnTests(unittest.TestCase):
    def test_triplet_freezes_plan_and_only_records_usage(self):
        with fixture() as (cfg, w, ids, scope, basis, call):
            provider = Provider()
            before = w.execute("PRAGMA data_version").fetchone()[0]
            with fake(provider):
                batches = call("topic-runs")
                self.assertEqual(batches["items"][0]["run"], basis["run"])
                preview = call("topic-preview", **basis)
                self.assertEqual(preview["topics"], ["开发中项目"])
                self.assertFalse(provider.calls)
                chosen = dict(basis, confirm=True, ticket=preview["ticket"])
                outcome = call("topic-compare", **chosen)
                with self.assertRaises(StudioError):
                    call("topic-compare", **chosen)
            self.assertEqual(
                [q.purpose for q in provider.calls],
                ["router", "reply", "router", "reply"],
            )
            self.assertNotIn("topic_choices", router_prompt())
            self.assertNotIn("topic_choices", str(provider.calls[0].messages))
            self.assertIn("topic_choices", str(provider.calls[2].messages))
            for req in provider.calls:
                self.assertEqual(req.spec.model_id, manifest.MODEL)
                self.assertEqual(req.spec.base_url, shadow.ENDPOINT)
                for hidden in (
                    "未来不进入测试",
                    "同刻不进入测试",
                    "绝不能发给模型",
                    "LOCAL-DUMMY-KEY",
                    basis["run"],
                    "wxid_",
                    "@chatroom",
                ):
                    self.assertNotIn(hidden, str(req.messages))
                self.assertNotIn("tools", req.extra)
                if req.purpose == "reply":
                    self.assertNotIn("topic_choices", str(req.messages))
                    self.assertNotIn("开发中项目", str(req.messages))
            self.assertEqual(w.execute("PRAGMA data_version").fetchone()[0], before)
            a, b, c = outcome["arms"].values()
            self.assertEqual(a["answer"], b["answer"])
            self.assertEqual(b["reused"], "base")
            self.assertNotEqual(c["answer"], a["answer"])
            self.assertEqual(c["used"], 1)
            self.assertEqual(c["evidence"][0]["object"], ids[1])
            self.assertTrue(c["evidence"][0]["via_topic"])
            self.assertEqual(c["added"], [c["evidence"][0]["no"]])
            self.assertTrue(
                a["timeline"] == b["timeline"] == c["timeline"] == preview["timeline"]
            )
            self.assertNotIn("LOCAL-DUMMY-KEY", str(outcome))
            with worklog.open_work(cfg.path("paths.world_db")) as log:
                meta = [
                    json.loads(r[0])
                    for r in log.execute("SELECT meta FROM studio_trials")
                ]
                self.assertEqual(len(meta), 4)
                self.assertEqual(sum(x["usage"]["total_tokens"] for x in meta), 384)
                for text in (
                    "迭代",
                    "跳跃",
                    "资料不够",
                    "LOCAL-DUMMY",
                    basis["ref"],
                    "messages",
                ):
                    self.assertNotIn(text, str(meta))

    def test_ticket_pins_scope_history_version_and_exact_confirmation(self):
        with fixture() as (cfg, w, ids, scope, basis, call):
            provider = Provider()
            args = confirmed(call, basis)
            with fake(provider):
                for invalid in (
                    dict(confirm=1),
                    dict(confirm=False),
                    dict(room=4),
                    dict(ticket=None),
                    dict(extra=1),
                    dict(run="gov_missing"),
                    dict(recent=150),
                    dict(window="different"),
                    dict(model="other"),
                    dict(ref=basis["ref"] + "b"),
                ):
                    with self.assertRaises(StudioError):
                        call("topic-compare", **{**args, **invalid})
                w.execute(
                    "UPDATE messages SET content='修订测试群发言' WHERE msg_uid='m1'"
                )
                with self.assertRaises(StudioError):
                    call("topic-compare", **args)
                basis["window"] = call("open", ref=basis["ref"], recent=100)["window"]
                args = confirmed(call, basis)
                w.execute("UPDATE objects SET version=version+1 WHERE id=?", (ids[1],))
                with self.assertRaises(StudioError):
                    call("topic-compare", **args)
            self.assertFalse(provider.calls)

    def test_late_withdrawal_stops_remaining_model_calls(self):
        with fixture() as (cfg, w, ids, scope, basis, call):

            def change(n):
                if n == 1:
                    w.execute("UPDATE account_groups SET state='inactive'")

            provider = Provider(after=change)
            args = confirmed(call, basis)
            with fake(provider), self.assertRaises(StudioError):
                call("topic-compare", **args)
            self.assertEqual(len(provider.calls), 1)

    def test_invalid_topic_action_is_not_scored_as_no_improvement(self):
        for picks, sources in (
            (None, ["entity"]),
            ([dict(VALID[0], topic=True)], ["entity"]),
            ([dict(VALID[0], topic=2)], ["entity"]),
            (VALID, ["message"]),
            ([dict(VALID[0], scope=4)], ["entity"]),
            ([*VALID, *VALID], ["entity"]),
        ):
            with (
                self.subTest(picks=picks, sources=sources),
                fixture() as (cfg, w, ids, scope, basis, call),
            ):
                provider = Provider(picks=picks, sources=sources)
                with fake(provider):
                    result = call("topic-compare", **confirmed(call, basis))
                self.assertTrue(result["unavailable"])
                self.assertEqual(list(result["arms"]), ["base", "catalog"])
                self.assertEqual(result["directions"], [])

    def test_no_class_request_is_a_valid_control(self):
        with fixture() as (cfg, w, ids, scope, basis, call):
            provider = Provider(picks=[])
            with fake(provider):
                report = call("topic-compare", **confirmed(call, basis))
            self.assertFalse(report["unavailable"])
            self.assertEqual(report["arms"]["supplement"]["used"], 0)
            self.assertEqual(report["arms"]["supplement"]["reused"], "base")
            self.assertEqual(len(provider.calls), 3)

    def test_focus_requires_original_subject_selection_and_unique_name(self):
        with fixture() as (cfg, w, ids, scope, basis, call):
            inv = Inventory(w, scope)
            need = topic_turn.parse_search_plan(
                json.dumps(
                    dict(
                        intent="local",
                        standalone_query="跳跃延迟",
                        needs=[
                            dict(
                                key="x",
                                subject="跳跃延迟",
                                question="何时调整",
                                sources=["entity"],
                            )
                        ],
                    )
                )
            ).plan.needs[0]
            check = topic_turn.verified_queries
            query = "关于跳跃延迟的反馈"
            allowed = tuple(ids[:2])
            self.assertTrue(check(inv, query, need, allowed, query)[0][2])
            for q, n, d in (
                ("当时怎么说", need, query),
                (query, need, "测试反馈"),
                (query, need.model_copy(update={"subject": "其他"}), query),
            ):
                self.assertFalse(check(inv, q, n, allowed, d)[0][2])
            self.assertFalse(check(inv, query, need, (ids[0],), query)[0][2])
            repo.create_object(
                w, "entity", 3, dict(canonical_name="跳跃延迟", entity_type="同名案例")
            )
            self.assertFalse(
                check(Inventory(w, scope), query, need, allowed, query)[0][2]
            )


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    sys.exit(bool(bad))
