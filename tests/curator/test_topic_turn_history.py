"""R2/C21 历史分类试算入口：正式发布快照的 current / as_of、旧草案隔离与绑定重验。

全部使用临时合成库、本机模型替身与真实 admin/curator 入口；不联网、不发消息。
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import re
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

from test_topic_turn import Provider as DraftProvider, fake, fixture as draft_fixture
from wxbot_studio.admin.data_studio import StudioError
from wxbot_studio.curator import topic_turn
from wxbot_studio.llm.types import CompletionResult, ProviderUnavailable, Usage
from wxbot_studio.ontology import approval, classification_registry as registry, repo
from wxbot_studio.search import indexer, public_providers
from wxbot_studio.storage import db

PAST = "星港历史交接类"
PAST_ALIAS = "旧时星港暗语"
PAST_TERM = "回滚步骤"
MODERN = "星港现代修订类"
MODERN_ALIAS = "现代星港暗语"
FUTURE = "星港未来排班类"
FUTURE_ALIAS = "未来星港暗语"
FUTURE_TERM = "排班"
PAST_PHRASE = "上线前核对交接清单并签字"
FUTURE_PHRASE = "未来补充条目只存在于当前库"
PAST_SAMPLE = "发布前要核对哪份回滚步骤清单？"
FUTURE_SAMPLE = "截止后才出现的新版回滚步骤样例：上线前先查哪份清单？"
CLASS_HEADER = "【可用分类目录（可选辅助，不是证据，也不能更改权限）】"


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _definition(name, alias, term, *, meaning, positive, retrieval=None):
    return {
        "schema_version": 1,
        "name": name,
        "aliases": [alias],
        "definition": meaning,
        "include_when": term + "相关上线核对",
        "exclude_when": "日常闲聊与无关话题",
        "positive_examples": [positive],
        "negative_examples": ["今晚吃什么？"],
        "retrieval_terms": list(retrieval or [term]),
        "match": {
            "kinds": ["entity"], "domains": [], "categories": [],
            "any": [term], "all": [], "none": [], "include_refs": [], "exclude_ids": [],
        },
    }


def _publish(w, scope, definition, *, target=None, head=0):
    acct, room = scope.account_scope_id, scope.group_scope_id
    pre = registry.publication_preview(
        w, scope, account_scope_id=acct, group_scope_id=room,
        definition=definition, target_class_id=target, expected_head=head,
    )
    sub = registry.submit_publish(
        w, scope, account_scope_id=acct, group_scope_id=room,
        definition=definition, target_class_id=target, expected_head=head,
        preview_token=pre["preview_token"], actor_id="tester", rationale="合成历史试算",
        review={
            "confirmed": True,
            "positive_example": definition["positive_examples"][0],
            "negative_example": definition["negative_examples"][0],
        },
    )
    allowed = [int(w.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()[0]), acct, room]
    result = approval.approve(w, sub["proposal_id"], allowed_scope_ids=allowed, actor_id="reviewer")
    assert result.outcome == "success", result
    return int(result.detail["class_id"]), int(result.detail["version"])


def build_published(w, cfg, scope, ids):
    """Publish A v1 before cutoff, modern A v2 and future class B after cutoff; backdate the audit rows."""
    acct, room = scope.account_scope_id, scope.group_scope_id
    anchor = w.execute("SELECT ts_ms FROM messages WHERE msg_uid='m2'").fetchone()[0]
    past_iso, future_iso = _iso(anchor - 30 * 86400000), _iso(anchor + 30 * 86400000)
    past_obj = repo.create_object(
        w, "entity", room,
        dict(canonical_name="星港上线核对表", entity_type="交接清单", domain="星港",
             summary="发布前逐项核对回滚步骤并签字，" + PAST_PHRASE + "。"),
    )
    future_obj = repo.create_object(
        w, "entity", room,
        dict(canonical_name="星港未来排班表", entity_type="值班安排", domain="星港",
             summary="截止后才登记的排班与回滚步骤，" + FUTURE_PHRASE + "。"),
    )
    w.execute("UPDATE objects SET created_at=?,updated_at=? WHERE id=?", (past_iso, past_iso, past_obj))
    w.execute("UPDATE objects SET created_at=?,updated_at=? WHERE id=?", (future_iso, future_iso, future_obj))
    with closing(db.connect(cfg.path("paths.index_db"))) as index:
        for obj in indexer.list_objects(w):
            if obj["object_id"] in (past_obj, future_obj):
                header, body = indexer.compose_object_text(obj["object_type"], obj)
                indexer.write_object_chunks(
                    index, object_id=obj["object_id"], scope_id=obj["scope_id"],
                    source_version=obj["source_version"], header=header, body=body,
                )
    a1, _ = _publish(w, scope, _definition(
        PAST, PAST_ALIAS, PAST_TERM,
        meaning="当时已发布的上线交接分类，只应出现在历史分类快照。",
        positive=PAST_SAMPLE,
    ))
    a2, _ = _publish(w, scope, _definition(
        MODERN, MODERN_ALIAS, PAST_TERM,
        meaning="截止后修订的新分类，使用今天的新样例，不应冒充历史版本。",
        positive=FUTURE_SAMPLE, retrieval=[PAST_TERM, "新版交接"],
    ), target=a1, head=1)
    b1, _ = _publish(w, scope, _definition(
        FUTURE, FUTURE_ALIAS, FUTURE_TERM,
        meaning="截止后才发布的未来值班排班分类，不应进入历史分类目录。",
        positive="未来排班样例：这周值班怎么排？", retrieval=[FUTURE_TERM, "未来交接"],
    ))
    state = registry.settings_state(w, acct, room)
    enabled = registry.set_settings(
        w, account_scope_id=acct, group_scope_id=room, enabled=True,
        expected_epoch=state["epoch"], actor_id="admin", reason="合成启用",
    )
    w.execute("UPDATE semantic_class_versions SET created_at=? WHERE class_id=? AND version=1", (past_iso, a1))
    w.execute("UPDATE semantic_class_versions SET created_at=? WHERE class_id=? AND version=2", (future_iso, a2))
    w.execute("UPDATE semantic_class_versions SET created_at=? WHERE class_id=? AND version=1", (future_iso, b1))
    w.execute("UPDATE semantic_classes SET created_at=?,updated_at=? WHERE class_id=?", (past_iso, past_iso, a1))
    w.execute("UPDATE semantic_classes SET created_at=?,updated_at=? WHERE class_id=?", (future_iso, future_iso, b1))
    w.execute(
        "UPDATE classification_settings SET created_at=? WHERE account_scope_id=? AND group_scope_id=?",
        (past_iso, acct, room),
    )
    return {
        "cutoff": int(anchor), "past_iso": past_iso, "future_iso": future_iso,
        "past_obj": past_obj, "future_obj": future_obj,
        "a": a1, "a2": a2, "b": b1, "enabled": int(enabled["epoch"]),
        "account": acct, "room": room,
    }


@contextmanager
def published_fixture():
    with draft_fixture() as (cfg, w, ids, scope, basis, call):
        world = build_published(w, cfg, scope, ids)
        formal = {k: basis[k] for k in ("ref", "window", "recent")}
        yield cfg, w, ids, scope, basis, formal, call, world


def publish_continuation_decoys(w, scope, count=6):
    """Publish classes scored above the target so only a catalog continuation can expose it."""
    ids = []
    for index in range(count):
        cid, _ = _publish(w, scope, _definition(
            "有哪些未关单的迭代星港上线核对回滚步骤排班交接参考类" + str(index),
            "未关单迭代暗语" + str(index),
            "有哪些未关单的迭代星港上线核对回滚步骤排班交接",
            meaning="有哪些未关单的迭代，星港上线核对、回滚步骤、排班交接的参考类。",
            positive="有哪些未关单的迭代？",
            retrieval=["未关单", "迭代", "星港", "上线", "回滚步骤", "排班", "交接"],
        ))
        ids.append(cid)
    return ids


class FormalProvider:
    """Local model stub returning a real SearchPlan; records actual planner and reply inputs."""

    def __init__(self, *, pick_names=None, extra_refs=(), plan_override=None, need_web=False,
                 catalog_queries_first=False, fail_router_at=None, router_failure="exception"):
        self.pick_names = None if pick_names is None else set(pick_names)
        self.extra_refs = list(extra_refs)
        self.plan_override = plan_override
        self.need_web = need_web
        self.catalog_queries_first = catalog_queries_first
        self.fail_router_at = fail_router_at
        self.router_failure = router_failure
        self.router_attempts = 0
        self.on_router = None
        self.calls = []
        self.planner_inputs = []
        self.reply_inputs = []
        self.offered = []

    def __call__(self, req):
        if req.purpose == "router":
            self.router_attempts += 1
            if self.fail_router_at == self.router_attempts:
                self.calls.append(req)
                usage = Usage(prompt_tokens=80, completion_tokens=12, total_tokens=92)
                if self.router_failure == "exception":
                    raise ProviderUnavailable("合成上游暂不可用")
                if self.router_failure == "runtime":
                    raise RuntimeError("合成规划崩溃")
                if self.router_failure == "none":
                    return None
                if self.router_failure == "empty":
                    return CompletionResult("", usage, req.spec)
                if self.router_failure == "truncated":
                    return CompletionResult('{"intent":"local","needs":[]}', usage, req.spec, finish_reason="length")
                raise AssertionError("unknown router failure " + str(self.router_failure))
        self.calls.append(req)
        text = "\n".join(str(m.get("content") or "") for m in req.messages)
        if req.purpose == "router":
            self.planner_inputs.append(text)
            offered = [
                {"class_id": int(cid), "version": int(ver), "name": name.strip()}
                for cid, ver, name in re.findall(r"\[类 (\d+) · v(\d+)\] ([^；\n]+)；", text)
            ]
            self.offered.append(offered)
            refs = [
                {"class_id": item["class_id"], "version": item["version"]}
                for item in offered
                if self.pick_names is None or item["name"] in self.pick_names
            ]
            refs.extend(self.extra_refs)
            plan = {
                "intent": "local",
                "standalone_query": "星港上线核对 回滚步骤 排班交接",
                "need_web": self.need_web,
                "reason_code": "class_lookup",
                "needs": [{
                    "key": "n1", "subject": "星港上线核对",
                    "question": "上线前要核对哪些回滚步骤和排班交接？",
                    "sources": ["entity"], "class_refs": refs,
                }],
            }
            if self.catalog_queries_first and self.router_attempts == 1:
                plan["class_catalog_queries"] = [MODERN]
            text = self.plan_override if self.plan_override is not None else json.dumps(
                plan, ensure_ascii=False,
            )
        else:
            self.reply_inputs.append(text)
            text = "根据本轮核对材料回答。"
        result = CompletionResult(
            text, Usage(prompt_tokens=80, completion_tokens=12, total_tokens=92), req.spec
        )
        if req.purpose == "router" and self.on_router is not None:
            self.on_router(req)
        return result


def confirm(call, basis, mode, **extra):
    preview = call("topic-preview", **{**basis, "mode": mode, **extra})
    return preview, dict(basis, mode=mode, ticket=preview["ticket"], confirm=True, **extra)


class TopicTurnHistoryTests(unittest.TestCase):
    maxDiff = None

    def test_as_of_uses_only_then_published_class_in_actual_planner_input(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            self.assertEqual(preview["mode"], "as_of")
            self.assertTrue(preview["supported"])
            self.assertTrue(preview["ready"])
            self.assertEqual(preview["max_calls"], 3)
            self.assertIsInstance(preview["ticket"], str)
            self.assertEqual(preview["topics"], [PAST], "截止时点只应看到当时已发布的 A v1")
            self.assertEqual([(c["class_id"], c["version"]) for c in preview["classes"]], [(world["a"], 1)])
            self.assertEqual(preview["available_classes"], 1)
            self.assertFalse(preview["classes_truncated"])
            self.assertEqual(preview["catalog_limits"], {"initial": 6, "max": 12})
            knowledge = preview["knowledge"]
            self.assertEqual(knowledge["mode"], "as_of")
            self.assertIn("当时已发布的分类", knowledge["label"])
            self.assertIn("当前普通知识", knowledge["label"])
            self.assertIn("仅正式分类", knowledge["statement"])
            self.assertIn("普通知识", knowledge["statement"])
            self.assertIn("不是完整历史知识快照", knowledge["statement"])
            self.assertEqual(knowledge["as_of_ms"], world["cutoff"])
            self.assertFalse(knowledge["history_complete"])
            self.assertEqual(knowledge["object_knowledge"], "as_of_filtered_current_state")
            self.assertEqual(knowledge["snapshot_fingerprint"], preview["snapshot_fingerprint"])
            self.assertEqual(knowledge["epoch"], world["enabled"])
            self.assertTrue(knowledge["enabled"])
            # Publishing a new class after the preview is a future change for as_of: it must not
            # alter the historical snapshot, the ticket, or the actual planner input.
            late, _ = _publish(w, scope, _definition(
                "星港预览后新类", "预览后暗语", "新暗语",
                meaning="预览之后才发布的未来分类。", positive="新暗语样例：以后怎么查？",
            ))
            provider = FormalProvider(
                extra_refs=[{"class_id": world["a"], "version": 2}, {"class_id": world["b"], "version": 1}],
            )
            with fake(provider):
                out = call("topic-compare", **formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            self.assertEqual([req.purpose for req in provider.calls], ["router", "reply"])
            planner = provider.planner_inputs[0]
            self.assertIn(CLASS_HEADER, planner)
            self.assertIn(PAST, planner)
            self.assertIn(PAST_ALIAS, planner)
            self.assertIn("当时已发布的上线交接分类", planner)
            for hidden in (MODERN, MODERN_ALIAS, "现代星港", FUTURE, FUTURE_ALIAS, "未来星港",
                           "星港预览后新类", "预览后暗语", FUTURE_SAMPLE, "开发中项目"):
                self.assertNotIn(hidden, planner, "历史规划输入混入未来分类/样例/草案: " + hidden)
            self.assertEqual(provider.offered[0], [{"class_id": world["a"], "version": 1, "name": PAST}])
            reply = provider.reply_inputs[0]
            self.assertIn(PAST_PHRASE, reply)
            self.assertEqual(out["mode"], "as_of")
            self.assertEqual(out["answer"], "@b 根据本轮核对材料回答。")
            info = out["classification"]
            self.assertEqual(info["mode"], "as_of")
            self.assertEqual(info["knowledge_mode"], "as_of")
            self.assertEqual(info["as_of_ms"], world["cutoff"])
            self.assertTrue(info["history_mode_supported"])
            self.assertFalse(info["history_complete"])
            self.assertEqual(info["object_knowledge"], "as_of_filtered_current_state")
            self.assertEqual(info["epoch"], world["enabled"])
            self.assertTrue(info["enabled"])
            self.assertTrue(info["aux_used"])
            self.assertGreaterEqual(info["aux_added"], 1)
            self.assertEqual(info["offered"], [{"class_id": world["a"], "version": 1, "name": PAST}])
            self.assertEqual(info["selected"], [{"class_id": world["a"], "version": 1, "need": "n1"}])
            reasons = {(x["class_id"], x["version"]): x["reason"] for x in info["invalid_refs"]}
            self.assertEqual(reasons.get((world["a"], 2)), "version_mismatch")
            self.assertEqual(reasons.get((world["b"], 1)), "invalid_class_ref")
            via = [e for e in out["evidence"] if e["via_classification"]]
            self.assertTrue(any(PAST_PHRASE in e["text"] and e["classification_refs"] == [{"class_id": world["a"], "version": 1}] for e in via))
            self.assertTrue(any(e["object"] == world["past_obj"] for e in via))
            # Ordinary knowledge remains current in as_of mode: the post-cutoff object may
            # still appear through the base path, but never as a classification-only hit.
            for item in out["evidence"]:
                if item["object"] == world["future_obj"] or FUTURE_PHRASE in item["text"]:
                    self.assertFalse(item["via_classification"], item)
                    self.assertFalse(item["classification_only"], item)
                    self.assertEqual(item["classification_refs"], [])
            self.assertGreaterEqual(out["local"], 1)
            self.assertFalse(out["web"])
            self.assertEqual(out["web_calls"], 0)
            self.assertNotEqual(out["route"], "fallback")
            self.assertEqual(out["calls"], 2)
            self.assertEqual(out["max_calls"], 3)
            self.assertEqual([r["stage"] for r in out["requests"]], ["plan", "reply"])
            self.assertEqual(out["knowledge"], knowledge)
            self.assertEqual(len(out["queries"]), 1)
            self.assertIn("回滚步骤", out["queries"][0])
            raw = json.dumps(out, ensure_ascii=False)
            for hidden in (MODERN, MODERN_ALIAS, FUTURE, FUTURE_ALIAS, "星港预览后新类", "开发中项目"):
                self.assertNotIn(hidden, raw)
            self.assertFalse(info.get("history_complete", True))
            # The stored draft batch is untouched and never used by formal modes.
            runs = call("topic-runs")
            self.assertTrue(any(item["run"] == basis["run"] for item in runs["items"]))

    def test_current_mode_explicitly_uses_today_classes_and_knowledge_for_old_question(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="current")
            self.assertEqual(preview["mode"], "current")
            self.assertTrue(preview["supported"])
            self.assertTrue(preview["ready"])
            self.assertEqual(set(preview["topics"]), {MODERN, FUTURE})
            self.assertEqual(preview["available_classes"], 2)
            self.assertFalse(preview["classes_truncated"])
            self.assertNotIn(PAST, preview["topics"])
            knowledge = preview["knowledge"]
            self.assertEqual(knowledge["label"], "用当前知识回答旧问")
            self.assertIn("用今天的正式分类与当前知识回答旧问题", knowledge["statement"])
            self.assertIn("可能包含提问后才出现", knowledge["statement"])
            self.assertIn("不代表当时可知", knowledge["statement"])
            self.assertIsNone(knowledge["as_of_ms"])
            self.assertEqual(knowledge["object_knowledge"], "current")
            self.assertIsNone(knowledge["history_complete"])
            self.assertEqual(knowledge["classification_time"], "current")
            provider = FormalProvider(pick_names=[MODERN, FUTURE])
            with fake(provider):
                out = call("topic-compare", **formal, mode="current", ticket=preview["ticket"], confirm=True)
            self.assertEqual([req.purpose for req in provider.calls], ["router", "reply"])
            planner = provider.planner_inputs[0]
            self.assertIn(MODERN, planner)
            self.assertIn(MODERN_ALIAS, planner)
            self.assertIn(FUTURE, planner)
            self.assertIn(FUTURE_ALIAS, planner)
            self.assertIn("截止后修订的新分类", planner)
            self.assertNotIn(PAST, planner, "当前模式不得用旧版本的名称冒充当前类")
            self.assertNotIn(PAST_ALIAS, planner)
            self.assertEqual({x["name"] for x in provider.offered[0]}, {MODERN, FUTURE})
            reply = provider.reply_inputs[0]
            self.assertIn(FUTURE_PHRASE, reply, "显式当前模式可以带入当前库新知识，但必须标注当前")
            self.assertEqual(out["mode"], "current")
            self.assertEqual(out["answer"], "@b 根据本轮核对材料回答。")
            info = out["classification"]
            self.assertEqual(info["mode"], "current")
            self.assertEqual(info["knowledge_mode"], "current")
            self.assertEqual(info["object_knowledge"], "current")
            self.assertIsNone(info.get("as_of_ms"))
            self.assertIsNone(info.get("history_complete"))
            self.assertIsNone(info["history_mode_supported"])
            self.assertTrue(info["aux_used"])
            self.assertEqual({x["name"] for x in info["offered"]}, {MODERN, FUTURE})
            self.assertEqual({(x["class_id"], x["version"]) for x in info["selected"]}, {(world["a2"], 2), (world["b"], 1)})
            self.assertTrue(any(e["object"] == world["future_obj"] and FUTURE_PHRASE in e["text"] and e["via_classification"] for e in out["evidence"]))
            self.assertEqual(out["knowledge"], knowledge)
            self.assertFalse(out["web"])
            self.assertEqual(out["web_calls"], 0)
            self.assertEqual(out["calls"], 2)
            self.assertEqual(out["max_calls"], 3)
            raw = json.dumps(out, ensure_ascii=False)
            self.assertNotIn(PAST_ALIAS, raw)
            self.assertNotIn("当时已发布的上线交接分类", raw)

    def test_draft_experiment_keeps_three_arms_and_never_mixes_published_formal_classes(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            provider = DraftProvider()
            with fake(provider):
                preview = call("topic-preview", **basis)
                self.assertEqual(preview["mode"], "draft")
                self.assertTrue(preview["supported"])
                self.assertEqual(preview["max_calls"], 5)
                self.assertEqual(preview["knowledge"]["label"], "当前草案实验（当前知识）")
                self.assertIn("草稿尚未发布为正式分类", preview["knowledge"]["statement"])
                self.assertIn("当前知识", preview["knowledge"]["statement"])
                self.assertIn("开发中项目", preview["topics"])
                chosen = dict(basis, ticket=preview["ticket"], confirm=True)
                out = call("topic-compare", **chosen)
            self.assertEqual(list(out["arms"]), ["base", "catalog", "supplement"])
            self.assertEqual(out["mode"], "draft")
            self.assertEqual(out["max_calls"], 5)
            self.assertIn("草稿尚未发布为正式分类", out["knowledge"]["statement"])
            self.assertEqual(out["knowledge"]["object_knowledge"], "current")
            self.assertEqual(out["knowledge"]["classification_time"], "current")
            self.assertIsNone(out["knowledge"]["as_of_ms"])
            self.assertEqual([req.purpose for req in provider.calls], ["router", "reply", "router", "reply"])
            self.assertEqual(out["calls"], 4)
            self.assertLessEqual(len(provider.calls), preview["max_calls"])
            every = "\n".join(str(m.get("content") or "") for req in provider.calls for m in req.messages)
            for hidden in (CLASS_HEADER, PAST, PAST_ALIAS, MODERN, MODERN_ALIAS, FUTURE, FUTURE_ALIAS,
                           "当时已发布的上线交接分类", "截止后修订的新分类", "未来补充条目只存在于当前库"):
                self.assertNotIn(hidden, every, "草案对照被正式类/未来样例污染: " + hidden)
            raw = json.dumps(out, ensure_ascii=False)
            for hidden in (PAST, MODERN, FUTURE, "星港上线核对表", "未来补充条目只存在于当前库"):
                self.assertNotIn(hidden, raw)
            self.assertEqual(out["arms"]["base"]["answer"], out["arms"]["catalog"]["answer"])
            self.assertNotEqual(out["arms"]["supplement"]["answer"], out["arms"]["base"]["answer"])
            self.assertEqual(out["arms"]["supplement"]["used"], 1)

    def test_unknown_modes_and_client_supplied_time_are_rejected_without_calls(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            provider = FormalProvider()
            with fake(provider):
                for bad in ("future", "published", "", None, 1, True, "AS_OF", "current "):
                    with self.subTest(mode=bad), self.assertRaises(StudioError) as ctx:
                        call("topic-preview", **formal, mode=bad)
                    self.assertEqual(ctx.exception.status, 409)
                    self.assertIn("不支持的试算模式", str(ctx.exception))
                with self.assertRaises(StudioError) as ctx:
                    call("topic-preview", **{**basis, "mode": "as_of"})
                self.assertEqual(ctx.exception.status, 409)
                self.assertIn("不接受分类草稿批次", str(ctx.exception))
                for extra in ({"as_of_ms": world["cutoff"]}, {"cutoff": world["cutoff"]},
                              {"ts_ms": world["cutoff"]}, {"time": "2026-12-08"}):
                    with self.subTest(extra=extra), self.assertRaises(StudioError) as ctx:
                        call("topic-preview", **formal, mode="as_of", **extra)
                    self.assertEqual(ctx.exception.status, 400)
                    self.assertIn("不支持的群聊回放参数", str(ctx.exception))
                with self.assertRaises(StudioError) as ctx:
                    call("topic-preview", **formal, mode="current", room=4)
                self.assertEqual(ctx.exception.status, 403)
                with self.assertRaises(StudioError) as ctx:
                    call("topic-compare", **formal, mode="future", ticket="x", confirm=True)
                self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(provider.calls, [])

    def test_preview_ticket_binds_mode_window_recent_scope_original_and_message_time(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            good = dict(formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            provider = FormalProvider()
            with fake(provider):
                for bad in (
                    {"mode": "current"},
                    {"mode": "draft", "run": basis["run"]},
                    {"recent": 150},
                    {"window": "different-window"},
                    {"ticket": "bogus"},
                    {"confirm": False},
                    {"confirm": 1},
                    {"extra": 1},
                    {"room": 4},
                    {"ref": "history-1-" + "0" * 64},
                ):
                    with self.subTest(bad=bad), self.assertRaises(StudioError):
                        call("topic-compare", **{**good, **bad})
                self.assertEqual(provider.calls, [])
                w.execute("UPDATE messages SET content='有哪些未关单的迭代？已改动' WHERE msg_uid='m2'")
                with self.assertRaises(StudioError) as ctx:
                    call("topic-compare", **good)
                self.assertIn(ctx.exception.status, (404, 409))
                self.assertEqual(provider.calls, [])
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            good = dict(formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            provider = FormalProvider()
            with fake(provider):
                # Server-side timestamp change moves the only original message out of its ref: reject.
                w.execute("UPDATE messages SET ts_ms=ts_ms+5000 WHERE msg_uid='m2'")
                with self.assertRaises(StudioError) as ctx:
                    call("topic-compare", **good)
                self.assertIn(ctx.exception.status, (404, 409))
                self.assertEqual(provider.calls, [])

    def test_change_after_preview_rejects_before_any_model_call(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="current")
            good = dict(formal, mode="current", ticket=preview["ticket"], confirm=True)
            _publish(w, scope, _definition(
                "星港预览后新类", "预览后暗语", "新暗语",
                meaning="预览之后才发布的分类，使当前快照变化。", positive="新暗语样例：以后怎么查？",
            ))
            provider = FormalProvider()
            with fake(provider), self.assertRaises(StudioError) as ctx:
                call("topic-compare", **good)
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(provider.calls, [])
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            good = dict(formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            # Backdating an audit row changes the as_of projection itself: old preview is stale.
            w.execute("UPDATE semantic_class_versions SET created_at=? WHERE class_id=? AND version=1",
                      (world["future_iso"], world["a"]))
            provider = FormalProvider()
            with fake(provider), self.assertRaises(StudioError) as ctx:
                call("topic-compare", **good)
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(provider.calls, [])

    def test_change_during_run_is_refused_and_stops_remaining_model_calls(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            provider = FormalProvider()
            def mutate(_req):
                w.execute("UPDATE semantic_class_versions SET created_at=? WHERE class_id=? AND version=1",
                          (world["future_iso"], world["a"]))
            provider.on_router = mutate
            with fake(provider), self.assertRaises(StudioError) as ctx:
                call("topic-compare", **formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual([req.purpose for req in provider.calls], ["router"])
            self.assertEqual(provider.reply_inputs, [])

    def test_unsupported_formal_schema_is_disabled_and_never_falls_back_to_current_or_draft(self):
        with draft_fixture() as (cfg, w, ids, scope, basis, call):
            w.execute("ALTER TABLE semantic_classes RENAME TO semantic_classes_not_installed")
            formal = {k: basis[k] for k in ("ref", "window", "recent")}
            provider = FormalProvider()
            with fake(provider):
                for mode in ("as_of", "current"):
                    preview = call("topic-preview", **formal, mode=mode)
                    self.assertEqual(preview["mode"], mode)
                    self.assertFalse(preview["supported"], preview)
                    self.assertFalse(preview["ready"])
                    self.assertIsNone(preview["ticket"], "不支持时不得给出可执行确认凭据")
                    self.assertEqual(preview["topics"], [])
                    self.assertEqual(preview["classes"], [])
                    self.assertIsNone(preview["snapshot_fingerprint"])
                    self.assertEqual(preview["available_classes"], 0)
                    self.assertFalse(preview["classes_truncated"])
                    self.assertFalse(preview["knowledge"]["supported"])
                    self.assertEqual(preview["knowledge"]["reason"], "classification_schema_missing")
                    self.assertIn("不可用", preview["knowledge"]["reason_text"])
                    self.assertIn("不会用当前草案", preview["knowledge"]["reason_text"])
                for payload in (
                    dict(formal, mode="as_of", confirm=True),
                    dict(formal, mode="as_of", ticket="forged", confirm=True),
                    dict(formal, mode="current", confirm=True),
                    dict(formal, mode="current", ticket="forged", confirm=True),
                ):
                    with self.subTest(payload=payload), self.assertRaises(StudioError) as ctx:
                        call("topic-compare", **payload)
                    self.assertEqual(ctx.exception.status, 409)
                    self.assertIn("不可用", str(ctx.exception))
                self.assertEqual(provider.calls, [])
                # Legacy draft comparison is independent of the formal schema and still works.
                draft = DraftProvider()
            with fake(draft):
                legacy_preview = call("topic-preview", **basis)
                self.assertEqual(legacy_preview["mode"], "draft")
                self.assertTrue(legacy_preview["ready"])
                legacy = call("topic-compare", **dict(basis, ticket=legacy_preview["ticket"], confirm=True))
            self.assertEqual(legacy["mode"], "draft")
            self.assertEqual(list(legacy["arms"]), ["base", "catalog", "supplement"])
            self.assertEqual(len(draft.calls), 4)

    def test_call_caps_are_explicit_and_enforced_for_draft_and_formal_modes(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            provider = FormalProvider()
            with patch.object(topic_turn, "FORMAL_MAX_CALLS", 1):
                with fake(provider), self.assertRaises(StudioError) as ctx:
                    call("topic-compare", **formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("上限", str(ctx.exception))
            self.assertEqual([req.purpose for req in provider.calls], ["router"])
            self.assertEqual(provider.reply_inputs, [])
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            draft_preview = call("topic-preview", **basis)
            self.assertEqual(draft_preview["max_calls"], 5)
            draft = DraftProvider()
            with patch.object(topic_turn, "DRAFT_MAX_CALLS", 1):
                with fake(draft), self.assertRaises(StudioError) as ctx:
                    call("topic-compare", **dict(basis, ticket=draft_preview["ticket"], confirm=True))
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("上限", str(ctx.exception))
            self.assertEqual([req.purpose for req in draft.calls], ["router"])

    def test_preview_lists_bounded_sample_but_reports_all_available_classes(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            extra = []
            for index in range(6):
                cid, _ = _publish(w, scope, _definition(
                    "星港扩展类" + str(index), "扩展暗语" + str(index), "扩展词" + str(index),
                    meaning="当前快照中的额外可用分类。", positive="扩展样例问法？",
                ))
                extra.append(cid)
            preview = call("topic-preview", **formal, mode="current")
            self.assertEqual(preview["available_classes"], 8)
            self.assertEqual(len(preview["classes"]), 6)
            self.assertEqual(len(preview["topics"]), 6)
            self.assertTrue(preview["classes_truncated"])
            self.assertEqual(preview["catalog_limits"], {"initial": 6, "max": 12})
            provider = FormalProvider()
            with fake(provider):
                out = call("topic-compare", **formal, mode="current", ticket=preview["ticket"], confirm=True)
            self.assertLessEqual(len(provider.offered[0]), 6)
            self.assertGreaterEqual(len(provider.offered[0]), 1)
            self.assertEqual(out["classification"]["offered"], provider.offered[0])
            self.assertLessEqual(len(out["classification"]["offered"]), 6)

    def test_failed_model_attempt_counts_toward_cap_and_is_never_a_successful_formal_run(self):
        class Flaky(FormalProvider):
            def __init__(self):
                super().__init__()
                self.fail_first = True

            def __call__(self, req):
                if self.fail_first and req.purpose == "router":
                    self.fail_first = False
                    self.calls.append(req)
                    raise ProviderUnavailable("合成上游暂不可用")
                return super().__call__(req)

        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            first = Flaky()
            with fake(first), self.assertRaises(StudioError) as ctx:
                call("topic-compare", **formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("规划未成功", str(ctx.exception))
            self.assertEqual([req.purpose for req in first.calls], ["router"],
                             "首轮规划抛错后不得再调用主回复提供方")
            self.assertEqual(first.reply_inputs, [])
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            limited = Flaky()
            with patch.object(topic_turn, "FORMAL_MAX_CALLS", 1):
                with fake(limited), self.assertRaises(StudioError) as ctx:
                    call("topic-compare", **formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("上限", str(ctx.exception))
            self.assertEqual([req.purpose for req in limited.calls], ["router"],
                             "失败的首轮尝试已占满上限，不得再发主回复调用")


    def test_continuation_success_stays_within_three_call_cap(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            publish_continuation_decoys(w, scope)
            preview = call("topic-preview", **formal, mode="current")
            provider = FormalProvider(pick_names=[MODERN], catalog_queries_first=True)
            with fake(provider):
                out = call("topic-compare", **formal, mode="current", ticket=preview["ticket"], confirm=True)
            self.assertEqual([req.purpose for req in provider.calls], ["router", "router", "reply"])
            self.assertEqual(len(provider.offered), 2)
            first_names = [x["name"] for x in provider.offered[0]]
            self.assertEqual(len(first_names), 6)
            self.assertNotIn(MODERN, first_names, "首轮目录应被更高分参考类占满，目标类需续规划")
            self.assertIn(MODERN, [x["name"] for x in provider.offered[1]], "一次补目录后应展示目标类")
            info = out["classification"]
            self.assertEqual(info["continuations"], 1)
            self.assertEqual(info["model_calls"], 2)
            self.assertIn(MODERN, [x["name"] for x in info["offered"]])
            self.assertEqual(info["selected"], [{"class_id": world["a"], "version": 2, "need": "n1"}])
            self.assertEqual(out["calls"], 3)
            self.assertEqual(out["max_calls"], 3)
            self.assertEqual(len(provider.reply_inputs), 1)

    def test_first_plan_failure_modes_never_call_reply_provider(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            for failure in ("exception", "runtime", "empty", "none", "truncated"):
                with self.subTest(failure=failure):
                    preview = call("topic-preview", **formal, mode="as_of")
                    provider = FormalProvider(fail_router_at=1, router_failure=failure)
                    with fake(provider), self.assertRaises(StudioError) as ctx:
                        call("topic-compare", **formal, mode="as_of", ticket=preview["ticket"], confirm=True)
                    self.assertEqual(ctx.exception.status, 409)
                    self.assertIn("规划未成功", str(ctx.exception))
                    self.assertEqual([req.purpose for req in provider.calls], ["router"],
                                     "首轮规划抛错/异常/空响应/截断后不得调用回复提供方")
                    self.assertEqual(provider.reply_inputs, [])

    def test_continuation_failure_modes_never_call_reply_provider(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            publish_continuation_decoys(w, scope)
            for failure in ("exception", "runtime", "empty", "none", "truncated"):
                with self.subTest(failure=failure):
                    preview = call("topic-preview", **formal, mode="current")
                    provider = FormalProvider(
                        pick_names=[MODERN], catalog_queries_first=True,
                        fail_router_at=2, router_failure=failure,
                    )
                    with fake(provider), self.assertRaises(StudioError) as ctx:
                        call("topic-compare", **formal, mode="current", ticket=preview["ticket"], confirm=True)
                    self.assertEqual(ctx.exception.status, 409)
                    self.assertIn("规划未成功", str(ctx.exception))
                    self.assertEqual([req.purpose for req in provider.calls], ["router", "router"],
                                     "续规划抛错/异常/空响应/截断后不得调用回复提供方")
                    self.assertEqual(provider.reply_inputs, [])
                    self.assertEqual(len(provider.offered), 1, "只应有首轮实际规划输入")

    def test_failed_continuation_attempt_counts_toward_cap(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            publish_continuation_decoys(w, scope)
            preview = call("topic-preview", **formal, mode="current")
            provider = FormalProvider(
                pick_names=[MODERN], catalog_queries_first=True,
                fail_router_at=2, router_failure="exception",
            )
            with patch.object(topic_turn, "FORMAL_MAX_CALLS", 2):
                with fake(provider), self.assertRaises(StudioError) as ctx:
                    call("topic-compare", **formal, mode="current", ticket=preview["ticket"], confirm=True)
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("上限", str(ctx.exception))
            self.assertEqual([req.purpose for req in provider.calls], ["router", "router"])
            self.assertEqual(provider.reply_inputs, [])

    def test_trial_never_uses_external_search_when_planner_requests_web(self):
        with published_fixture() as (cfg, w, ids, scope, basis, formal, call, world):
            preview = call("topic-preview", **formal, mode="as_of")
            provider = FormalProvider(need_web=True)
            with patch.object(public_providers, "for_group", side_effect=AssertionError("不得读取公开搜索配置")), \
                 patch.object(public_providers, "for_policy_group", side_effect=AssertionError("不得读取公开搜索策略")), \
                 fake(provider):
                out = call("topic-compare", **formal, mode="as_of", ticket=preview["ticket"], confirm=True)
            self.assertTrue(out["web"], "规划可以建议搜索，页面会提示未联网")
            self.assertEqual(out["web_calls"], 0, "试算不得发起任何外部搜索")
            self.assertEqual(out["calls"], 2)
            self.assertEqual(out["mode"], "as_of")


if __name__ == "__main__":
    unittest.main()
