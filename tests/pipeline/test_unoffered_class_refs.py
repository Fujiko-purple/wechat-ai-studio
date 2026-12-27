"""R8 返修：未展示/不可用分类快照下，模型规划中的旧分类引用必须失效并留痕。

只使用临时合成库与确定性替身，不联网、不启动服务、不读取真实配置。
"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.ontology import approval, classification_registry as registry
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.pipeline import turn as turnmod
from wxbot_studio.search import classifications as cls, engine
from wxbot_studio.search.candidate import RecallCandidate
from wxbot_studio.storage import db, schema_index, schema_world

TS = "2026-12-20T00:00:00Z"
TS_MS = 1766100000000
QUESTION = "@示例助手 第一次上线前需要核对哪些回滚步骤？"
WEB_QUERY = "回滚步骤公开核查"
BASE_SNIPPET = "普通消息：上线前在群里发过值班表。"


class FakeClock:
    def __init__(self): self.n = 0
    def __call__(self): self.n += 1; return self.n / 1000.0


class Router:
    def __init__(self, plans):
        self.plans = plans; self.requests = []; self.router_seen = []; self.reply_inputs = []
    def __call__(self, request):
        self.requests.append(request)
        if request.purpose == "router":
            idx = min(sum(1 for r in self.requests if r.purpose == "router") - 1, len(self.plans) - 1)
            self.router_seen.append(request.messages[-1]["content"])
            plan = self.plans[idx]
            return CompletionResult(text=json.dumps(plan, ensure_ascii=False),
                                    usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=100,
                                                completion_tokens=30, total_tokens=130, latency_ms=2),
                                    spec=request.spec)
        self.reply_inputs.append(request.messages[-1]["content"])
        return CompletionResult(text="按当前核对结果处理。",
                                usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=200,
                                            completion_tokens=20, total_tokens=220, latency_ms=3),
                                spec=request.spec)


def _cfg():
    return {
        "app": {"config_version": 3},
        "bot": {"shadow_mode": True, "send_enabled": False, "reply_names": ["示例助手"], "require_mention": True},
        "router": {"max_input_tokens": 12000, "recent_message_count": 8,
                   "recent_message_budget_tokens": 5000, "catalog_max_chars": 800,
                   "speaker_card_max_chars": 150},
        "context": {"max_images_per_turn": 3},
        "llm": {"providers": [{"provider": "fake", "model_id": "fake-1", "context_window": 100000,
                              "max_output_tokens": 4096, "timeout_s": 1}], "failover_order": ["fake"]},
        "reply": {"max_chars": 400, "max_segments": 6},
    }


class UnofferedClassRefsTurn(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r8-unoffered-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,))
        self.acct = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,))
        self.group = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (self.group, "room@chatroom", "测试群", TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('trigger',?,'wxid_u','小A','text',?,?,?)", (self.group, QUESTION, TS_MS, TS))
        self.index = db.connect(self.tmp / "index.db"); schema_index.init(self.index)
        self.catalogue_requests = []; self.normal_requests = []; self.compile_calls = {"n": 0}
        self.defn = {"schema_version": 1, "name": "发布交接", "aliases": ["上线交接"],
                     "definition": "发布前逐项核对并交接回滚步骤", "include_when": "研发发布交接",
                     "exclude_when": "闲聊", "positive_examples": ["上线前核对什么"],
                     "negative_examples": ["晚饭吃什么"], "retrieval_terms": ["回滚步骤", "发布检查"],
                     "match": {"kinds": ["entity"], "domains": ["研发"], "categories": [], "any": ["发布"],
                               "all": [], "none": [], "include_refs": [], "exclude_ids": []}}

    def tearDown(self):
        self.index.close(); self.conn.close()

    # ---------- 夹具 ----------
    def _definition(self, name, term):
        return {"schema_version": 1, "name": name, "aliases": [name], "definition": name + "用途说明",
                "include_when": name + "相关交接", "exclude_when": "日常闲聊",
                "positive_examples": [term + "是什么"], "negative_examples": ["今晚吃什么"],
                "retrieval_terms": [term],
                "match": {"kinds": ["entity"], "domains": [], "categories": [], "any": [term],
                          "all": [], "none": [], "include_refs": [], "exclude_ids": []}}

    def _publish(self, defn):
        p = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct,
                                         group_scope_id=self.group, definition=defn, target_class_id=None, expected_head=0)
        s = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                    definition=defn, target_class_id=None, expected_head=0,
                                    preview_token=p["preview_token"], actor_id="t", rationale="测试",
                                    review={"confirmed": True, "positive_example": "上线前核对什么",
                                            "negative_example": "晚饭吃什么"})
        r = approval.approve(self.conn, s["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(r.outcome, "success", r)
        return int(r.detail["class_id"])

    def _enable(self):
        st = registry.settings_state(self.conn, self.acct, self.group)
        registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True,
                              expected_epoch=st["epoch"])

    def _retire(self, class_id, expected_head=1):
        pre = registry.retire_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                      class_id=class_id, expected_head=expected_head, reason="停用旧规则")
        sub = registry.submit_retire(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                     class_id=class_id, expected_head=expected_head,
                                     preview_token=pre["preview_token"], actor_id="t", rationale="停用旧规则")
        res = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(res.outcome, "success", res)
        return res.detail

    def _hide_target(self):
        # 新发布的 7 个词面更贴近问题的干扰类，让目标类不在初始 6 项目录中。
        ids = []
        for i in range(7):
            d = copy.deepcopy(self.defn); d["name"] = "上线前需要核对" + str(i); d["definition"] = "其他用途" + str(i)
            d["retrieval_terms"] = ["需要核对" + str(i)]
            d["match"] = {**d["match"], "any": ["完全不同的词" + str(i)], "domains": [], "kinds": []}
            ids.append(self._publish(d))
        return ids

    def _base(self):
        return RecallCandidate(channel="fts", identity="msg:history-base", scope_id=self.group, tier="B",
                               msg_uid="history-base", title="普通线索", snippet=BASE_SNIPPET, raw_score=1.2,
                               raw_score_name="bm25", normalized_score=0.5)

    def _recall(self, query):
        if getattr(query, "catalogue_ids", None) is None:
            self.normal_requests.append(query)
            return engine.RecallResult(candidates=[self._base()], notes={})
        self.catalogue_requests.append(tuple(query.catalogue_ids))
        return engine.RecallResult(candidates=[], notes={})

    def _plan(self, needs, *, need_web=False):
        return {"intent": "work_lookup", "standalone_query": "第一次上线前需要核对哪些回滚步骤",
                "target_types": ["entity"], "filters": {}, "need_web": need_web,
                "reason_code": "needs_handoff", "needs": needs}

    def _need(self, refs=None, *, key="n1", question="需要核对哪些回滚步骤", subject="上线前核对事项",
              sources=("entity",), public_query=None):
        row = {"key": key, "subject": subject, "question": question, "sources": list(sources),
               "edition": None, "exclude_collections": [], "class_refs": list(refs or [])}
        if public_query is not None:
            row["public_query"] = public_query
        return row

    def _run(self, router, *, mode=None, message=None, disable_published=False, web=False, web_client=None):
        msg = {"msg_uid": "trigger", "group_scope_id": self.group, "content": QUESTION, "msg_type": "text",
               "ts_ms": TS_MS, "sender_wxid": "wxid_u", "sender_name": "小A"}
        if message: msg.update(message)
        cfgv = _cfg()
        if web:
            cfgv["web_search"] = {"enabled": True, "approved_queries": {str(self.group): [WEB_QUERY]},
                                  "max_calls": 1, "timeout_ms": 1000}
        kwargs = {} if mode is None else {"classification_mode": mode}
        deps_kwargs = {"disable_published_classifications": True} if disable_published else {}
        deps = turnmod.TurnDeps(world=self.conn, index=self.index, cfg=cfgv, call=router, recall=self._recall,
                                clock=FakeClock(), account_scope_id=self.acct, web_search=web_client, **deps_kwargs)
        original_compile = turnmod.compile_context
        def counting_compile(*args, **kwargs):
            self.compile_calls["n"] += 1
            return original_compile(*args, **kwargs)
        with mock.patch.object(turnmod, "compile_context", side_effect=counting_compile):
            return turnmod.run_turn(turnmod.TurnRequest(message=msg, is_group=True, recent_uids=frozenset(),
                                                        now_ms=TS_MS, **kwargs), deps=deps)

    def _assert_single_l4(self, result, router, info):
        self.assertEqual(len([r for r in router.requests if r.purpose == "router"]), 1)
        self.assertEqual(len([r for r in router.requests if r.purpose == "reply"]), 1)
        self.assertEqual(self.compile_calls["n"], 1, "引用剔除后不得在 L4 重复编译")
        self.assertFalse(info.get("withdrawn"), info)
        self.assertEqual(info.get("pruned_aux", 0), 0, info)
        self.assertEqual(info.get("invalidated_aux", []), [], info)
        self.assertNotIn("classification_withdrawn", result.packet.notes)

    # ---------- 红测场景 ----------
    def test_assistive_disabled_drops_refs_keeps_ordinary_needs_mode_and_public_search(self):
        cid = self._publish(self.defn)  # 只发布、未开启辅助：epoch=1, enabled=False
        web_seen = []
        def web_client(query, *, timeout_ms=None):
            web_seen.append((query, timeout_ms))
            return [{"url": "https://example.test/rollback", "title": "公开回滚说明",
                     "snippet": "公开核查回滚要点"}]
        plan = self._plan([
            self._need([{"class_id": cid, "version": 1}], key="n1", subject="上线前核对事项",
                       question="需要核对哪些回滚步骤", sources=("entity", "web"), public_query=WEB_QUERY),
            self._need([], key="n2", subject="值班交接", question="普通需求核对值班表"),
        ], need_web=True)
        router = Router([plan])
        result = self._run(router, web=True, web_client=web_client)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        self.assertEqual((info["status"], info["enabled"], info["epoch"]), ("disabled", False, 1), info)
        self.assertEqual(info["offered"], [], info)
        self.assertIn("assistive_disabled", info["reasons"], info)
        self.assertEqual((info["mode"], info["knowledge_mode"], info["object_knowledge"]),
                         ("current", "current", "current"), info)
        self.assertIsNone(info["as_of_ms"]); self.assertIsNone(info["history_mode_supported"]); self.assertIsNone(info["history_complete"])
        self.assertNotIn("可用分类目录", router.router_seen[0]); self.assertNotIn("[类 ", router.router_seen[0])
        # 未开启辅助时旧引用不再当成已选或有效辅助。
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(info["selected"], [], info)
        self.assertEqual(info["invalid_refs"], [{"need": "n1", "class_id": cid, "version": 1, "reason": "invalid_class_ref"}], info)
        self.assertEqual(result.trace.notes.get("l1_repairs_class"), info["invalid_refs"])
        self.assertIn("dropped_invalid_class_ref", result.trace.notes["l1"]["repairs"])
        # 普通需求与公开搜索保持。
        self.assertEqual([n.key for n in result.plan.needs], ["n1", "n2"])
        self.assertEqual((result.plan.needs[0].subject, result.plan.needs[0].question), ("上线前核对事项", "需要核对哪些回滚步骤"))
        self.assertEqual(result.plan.needs[0].sources, ("entity", "web"))
        self.assertEqual(result.plan.needs[0].public_query, WEB_QUERY)
        self.assertEqual(result.plan.needs[1].question, "普通需求核对值班表")
        self.assertTrue(result.plan.need_web)
        self.assertEqual(web_seen, [(WEB_QUERY, 1000)])
        web_report = result.trace.notes["web"]
        self.assertEqual((web_report["requested"], web_report["calls"], web_report["hits"]), (True, 1, 1), web_report)
        self.assertTrue(self.normal_requests); self.assertEqual(self.catalogue_requests, [])
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)

    def test_all_classes_retired_while_assistive_enabled_drops_refs(self):
        cid = self._publish(self.defn); self._enable()
        detail = self._retire(cid, 1)
        self.assertEqual((detail["status"], detail["version"], detail["epoch"], detail["enabled"]), ("retired", 2, 3, True))
        plan = self._plan([self._need([{"class_id": cid, "version": 1}]),
                           self._need([], key="n2", subject="值班交接", question="普通需求核对值班表")])
        router = Router([plan]); result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        self.assertEqual((info["status"], info["enabled"], info["epoch"], info["offered"]),
                         ("no_published_classes", True, 3, []), info)
        self.assertIn("no_published_classes", info["reasons"], info)
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(info["selected"], [], info)
        self.assertEqual(info["invalid_refs"], [{"need": "n1", "class_id": cid, "version": 1, "reason": "invalid_class_ref"}], info)
        self.assertEqual([n.key for n in result.plan.needs], ["n1", "n2"])
        self.assertEqual(result.plan.needs[1].question, "普通需求核对值班表")
        self.assertIn("普通消息", router.reply_inputs[0]); self.assertEqual(self.catalogue_requests, [])
        self._assert_single_l4(result, router, info)

    def test_class_withheld_from_catalog_is_dropped_as_not_offered_while_valid_ref_survives(self):
        target = self._publish(self.defn)
        distractors = self._hide_target()
        self._enable()
        valid = distractors[0]
        plan = self._plan([
            self._need([{"class_id": target, "version": 1}], key="n1"),
            self._need([{"class_id": valid, "version": 1}], key="n2", subject="值班交接", question="需要核对哪些值班交接"),
            self._need([], key="n3", subject="普通事项", question="普通需求核对值班表"),
        ])
        router = Router([plan]); result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        offered = [o["class_id"] for o in info["offered"]]
        self.assertEqual(len(offered), 6, info); self.assertNotIn(target, offered); self.assertIn(valid, offered)
        self.assertEqual(info["invalid_refs"], [{"need": "n1", "class_id": target, "version": 1, "reason": "class_not_offered"}], info)
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual([(r.class_id, r.version) for r in result.plan.needs[1].class_refs], [(valid, 1)])
        self.assertEqual(info["selected"], [{"class_id": valid, "version": 1, "need": "n2"}], info)
        self.assertEqual([n.key for n in result.plan.needs], ["n1", "n2", "n3"])
        self.assertEqual(result.plan.needs[0].question, "需要核对哪些回滚步骤")
        self.assertEqual(result.plan.needs[2].question, "普通需求核对值班表")
        self.assertEqual(result.trace.notes.get("l1_repairs_class"), info["invalid_refs"])
        self.assertIn("dropped_invalid_class_ref", result.trace.notes["l1"]["repairs"])
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)

    def test_empty_entries_snapshot_drops_active_ref_as_not_offered(self):
        cid = self._publish(self.defn); self._enable()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}]),
                           self._need([], key="n2", subject="值班交接", question="普通需求核对值班表")])
        router = Router([plan])
        with mock.patch.object(cls, "initial_entries", return_value=[]):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        self.assertEqual((info["status"], info["enabled"], info["epoch"], info["offered"]),
                         ("catalog_empty", True, 2, []), info)
        self.assertIn("no_class_entries", info["reasons"], info)
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(info["selected"], [], info)
        self.assertEqual(info["invalid_refs"], [{"need": "n1", "class_id": cid, "version": 1, "reason": "class_not_offered"}], info)
        self.assertTrue(info["enabled"]); self.assertEqual(self.catalogue_requests, [])
        self.assertEqual(result.plan.needs[1].question, "普通需求核对值班表")
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)

    def test_as_of_cutoff_unavailable_drops_refs_without_falling_back_to_current_classes(self):
        cid = self._publish(self.defn); self._enable()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}]),
                           self._need([], key="n2", subject="值班交接", question="普通需求核对值班表")])
        router = Router([plan])
        result = self._run(router, mode="as_of", message={"msg_uid": "not-in-server-history"})
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        self.assertEqual((info["status"], info["enabled"], info["epoch"], info["offered"]),
                         ("unsupported_history", False, 0, []), info)
        self.assertIn("as_of_message_not_found", info["reasons"], info)
        self.assertEqual((info["mode"], info["knowledge_mode"], info["as_of_ms"]), ("as_of", "as_of", None), info)
        self.assertFalse(info["history_mode_supported"]); self.assertFalse(info["history_complete"])
        self.assertEqual(info["object_knowledge"], "current_base_path_not_historical", info)
        self.assertNotIn("可用分类目录", router.router_seen[0]); self.assertNotIn("[类 ", router.router_seen[0])
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(info["selected"], [], info)
        self.assertEqual(info["invalid_refs"], [{"need": "n1", "class_id": cid, "version": 1, "reason": "invalid_class_ref"}], info)
        self.assertEqual(result.plan.needs[1].question, "普通需求核对值班表")
        self.assertEqual(self.catalogue_requests, [])
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)

    def test_as_of_snapshot_unavailable_drops_refs_and_keeps_history_limitations(self):
        cid = self._publish(self.defn); self._enable()
        unavailable = {"available": False, "schema_ready": True, "reason": "classification_storage_error",
                       "enabled": False, "epoch": 0, "classes": [], "fingerprint": "unavailable",
                       "mode": "as_of", "as_of_ms": TS_MS, "object_knowledge": "as_of_filtered_current_state",
                       "history_complete": False}
        plan = self._plan([self._need([{"class_id": cid, "version": 1}]),
                           self._need([], key="n2", subject="值班交接", question="普通需求核对值班表")])
        router = Router([plan])
        with mock.patch.object(registry, "runtime_snapshot_as_of", return_value=unavailable) as probe:
            result = self._run(router, mode="as_of")
        probe.assert_called_once()
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        self.assertEqual((info["status"], info["enabled"], info["epoch"], info["offered"]),
                         ("unavailable", False, 0, []), info)
        self.assertEqual(info["reasons"], ["classification_storage_error"], info)
        self.assertEqual((info["mode"], info["knowledge_mode"], info["as_of_ms"]), ("as_of", "as_of", TS_MS), info)
        self.assertFalse(info["history_mode_supported"]); self.assertFalse(info["history_complete"])
        self.assertEqual(info["object_knowledge"], "current_base_path_not_historical", info)
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(info["selected"], [], info)
        self.assertEqual(info["invalid_refs"], [{"need": "n1", "class_id": cid, "version": 1, "reason": "invalid_class_ref"}], info)
        self.assertEqual(result.plan.needs[1].question, "普通需求核对值班表")
        self.assertEqual(self.catalogue_requests, [])
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)

    def test_as_of_snapshot_exception_degrades_without_breaking_ordinary_turn(self):
        cid = self._publish(self.defn); self._enable()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}]),
                           self._need([], key="n2", subject="值班交接", question="普通需求核对值班表")])
        router = Router([plan])
        with mock.patch.object(registry, "snapshot_for_turn", side_effect=RuntimeError("history probe down")) as probe:
            result = self._run(router, mode="as_of")
        probe.assert_called_once()
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        self.assertEqual((info["status"], info["enabled"], info["epoch"], info["offered"]),
                         ("unavailable", False, 0, []), info)
        self.assertEqual(info["reasons"], ["classification_snapshot_failed:RuntimeError"], info)
        self.assertEqual((info["mode"], info["knowledge_mode"], info["as_of_ms"]), ("as_of", "as_of", TS_MS), info)
        self.assertFalse(info["history_mode_supported"]); self.assertFalse(info["history_complete"])
        self.assertEqual(info["object_knowledge"], "current_base_path_not_historical", info)
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(info["selected"], [], info)
        self.assertEqual(info["invalid_refs"], [{"need": "n1", "class_id": cid, "version": 1, "reason": "invalid_class_ref"}], info)
        self.assertNotIn("history probe down", json.dumps(info, ensure_ascii=False))
        self.assertEqual(result.plan.needs[1].question, "普通需求核对值班表")
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)

    def test_current_mode_schema_unavailable_drops_refs_as_invalid(self):
        cid = self._publish(self.defn); self._enable()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}]),
                           self._need([], key="n2", subject="值班交接", question="普通需求核对值班表")])
        router = Router([plan])
        with mock.patch.object(registry, "tables_ready", return_value=False):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        self.assertEqual((info["status"], info["enabled"], info["epoch"], info["offered"]),
                         ("unavailable", False, 0, []), info)
        self.assertIn("classification_schema_missing", info["reasons"], info)
        self.assertEqual((info["mode"], info["knowledge_mode"], info["object_knowledge"]), ("current", "current", "current"), info)
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(info["selected"], [], info)
        self.assertEqual(info["invalid_refs"], [{"need": "n1", "class_id": cid, "version": 1, "reason": "invalid_class_ref"}], info)
        self.assertEqual(result.plan.needs[1].question, "普通需求核对值班表")
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)

    def test_legacy_plan_without_needs_is_untouched_by_ref_filter(self):
        self._publish(self.defn); self._enable()
        legacy = {"intent": "work_lookup", "standalone_query": "第一次上线前需要核对哪些回滚步骤",
                  "target_types": ["entity"], "filters": {}, "need_web": False, "reason_code": "needs_handoff"}
        router = Router([legacy]); result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        self.assertIsNone(result.plan.needs); self.assertEqual(result.plan.route, "l1_router")
        self.assertEqual(result.plan.standalone_query, legacy["standalone_query"])
        info = result.trace.notes["classification"]
        self.assertEqual(info["status"], "catalog_offered", info)
        self.assertTrue(info["offered"], info)
        self.assertEqual(info["invalid_refs"], [], info); self.assertEqual(info["selected"], [], info)
        self.assertEqual(len(self.normal_requests), 1); self.assertEqual(self.catalogue_requests, [])
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)

    def test_explicit_experiment_disable_stays_isolated_without_snapshot_read(self):
        cid = self._publish(self.defn); self._enable()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}]),
                           self._need([], key="n2", subject="值班交接", question="普通需求核对值班表")])
        router = Router([plan])
        with mock.patch.object(registry, "snapshot_for_turn", side_effect=AssertionError("explicit disable must not read snapshot")):
            result = self._run(router, disable_published=True)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes))
        info = result.trace.notes["classification"]
        self.assertEqual((info["status"], info["enabled"], info["epoch"], info["offered"]),
                         ("disabled", False, 0, []), info)
        self.assertEqual(info["reasons"], ["experiment_disabled"], info)
        self.assertFalse(info["history_mode_supported"])
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(info["selected"], [], info); self.assertEqual(info["invalid_refs"], [], info)
        self.assertNotIn("dropped_invalid_class_ref", result.trace.notes["l1"]["repairs"])
        self.assertIsNone(result.trace.notes.get("l1_repairs_class"))
        self.assertNotIn("可用分类目录", router.router_seen[0]); self.assertNotIn("[类 ", router.router_seen[0])
        self.assertEqual(self.catalogue_requests, [])
        self.assertEqual(result.plan.needs[1].question, "普通需求核对值班表")
        self.assertIn("普通消息", router.reply_inputs[0])
        self._assert_single_l4(result, router, info)


if __name__ == "__main__":
    unittest.main()
