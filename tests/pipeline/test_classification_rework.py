"""R2 run_turn 红→绿专项：F02 跨 96 项/多类共享池、F03 辅助隔离、F08 L4 前对象/父项/来源复核、历史 as_of 边界。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.ontology import approval, classification_registry as registry, classification_rules as rules
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.pipeline import turn as turnmod
from wxbot_studio.search import classifications as cls, engine
from wxbot_studio.search.candidate import RecallCandidate, object_identity
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.search.tokenizer import TOKENIZER_VERSION, count_tokens, tokenize
from wxbot_studio.storage import db, schema_index, schema_world

TS = "2026-12-20T00:00:00Z"; TS_MS = 1766100000000


def _iso_ms(text):
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)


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
            text = plan if isinstance(plan, str) else json.dumps(plan, ensure_ascii=False)
            return CompletionResult(text=text, usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=100, completion_tokens=30, total_tokens=130, latency_ms=2), spec=request.spec)
        self.reply_inputs.append(request.messages[-1]["content"])
        return CompletionResult(text="按当前核对结果处理。", usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=200, completion_tokens=20, total_tokens=220, latency_ms=3), spec=request.spec)


def cfg():
    return {
        "app": {"config_version": 3},
        "bot": {"shadow_mode": True, "send_enabled": False, "reply_names": ["示例助手"], "require_mention": True},
        "router": {"max_input_tokens": 12000, "recent_message_count": 8, "recent_message_budget_tokens": 5000, "catalog_max_chars": 800, "speaker_card_max_chars": 150},
        "context": {"max_images_per_turn": 3},
        "llm": {"providers": [{"provider": "fake", "model_id": "fake-1", "context_window": 100000, "max_output_tokens": 4096, "timeout_s": 1}], "failover_order": ["fake"]},
        "reply": {"max_chars": 400, "max_segments": 6},
    }


class ClassificationPipelineRework(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r2-pipeline-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,))
        self.acct = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,))
        self.group = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (self.group, "room@chatroom", "测试群", TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('trigger',?,'wxid_u','小A','text','@示例助手 第一次上线前需要核对哪些回滚步骤？',?,?)", (self.group, TS_MS, TS))
        self.index = db.connect(self.tmp / "index.db"); schema_index.init(self.index)
        self.chunk_seq = 0; self.catalogue_requests = []; self.normal_requests = []
        self.current_plan = None

    def tearDown(self):
        self.index.close(); self.conn.close()

    # ---------- 夹具 ----------
    def _entity(self, name, summary, domain="研发", created_at=TS, updated_at=TS, version=1):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',?,?,?)", (self.group, int(version), created_at, updated_at))
        oid = int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (oid, self.group, name, "procedure", domain, summary))
        return oid

    def _work_and_chapter(self, work_title, chapter_body, summary="章节摘要", created_at=TS, updated_at=TS):
        wcur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('work',?,'active',1,?,?)", (self.group, created_at, updated_at))
        wid = int(wcur.lastrowid)
        self.conn.execute("INSERT INTO works(object_id,scope_id,title,work_type,overview) VALUES(?,?,?,?,?)", (wid, self.group, work_title, "手册", summary))
        ccur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('chapter',?,'active',1,?,?)", (self.group, created_at, updated_at))
        cid = int(ccur.lastrowid)
        self.conn.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,order_no,title,content,chapter_summary,char_count) VALUES(?,?,?,?,?,?,?,?)", (cid, self.group, wid, 1.0, "回滚步骤章节", chapter_body, summary, len(chapter_body)))
        return wid, cid

    def _chunk(self, oid, body, header=""):
        self.chunk_seq += 1
        self.index.execute("INSERT INTO chunks(chunk_id,parent_type,parent_id,scope_id,chunk_ord,header,body,tokenized_text,token_count,content_hash,chunker_version,tokenizer_version,created_at) VALUES(?,?,?,?,0,?,?,?,?,?,?,?,?)",
                           (self.chunk_seq, "object", str(oid), self.group, header, body, tokenize(body), count_tokens(body), "hash-" + str(self.chunk_seq), "chunker-test", TOKENIZER_VERSION, TS))
        for table in schema_index.FTS_TABLES:
            self.index.execute("INSERT INTO " + table + "(" + table + ") VALUES('rebuild')")

    def _definition(self, name, term, kinds=("entity",), aliases=None):
        return {"schema_version": 1, "name": name, "aliases": list(aliases or [name]), "definition": name + "用途说明",
                "include_when": name + "相关交接", "exclude_when": "日常闲聊", "positive_examples": [term + "是什么"], "negative_examples": ["今晚吃什么"],
                "retrieval_terms": [term],
                "match": {"kinds": list(kinds), "domains": [], "categories": [], "any": [term], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}

    def _publish(self, defn):
        pre = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=defn, target_class_id=None, expected_head=0)
        sub = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=defn, target_class_id=None, expected_head=0, preview_token=pre["preview_token"], actor_id="t", rationale="测试", review={"confirmed": True, "positive_example": "回滚步骤要点", "negative_example": "今晚吃什么"})
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(r.outcome, "success", r)
        return int(r.detail["class_id"])

    def _enable(self):
        st = registry.settings_state(self.conn, self.acct, self.group)
        registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=st["epoch"])

    def _base(self, uid="history-base", title="普通线索", snippet="普通消息：上线前在群里发过值班表。"):
        return RecallCandidate(channel="fts", identity="msg:" + uid, scope_id=self.group, tier="B", msg_uid=uid, title=title, snippet=snippet, raw_score=1.2, raw_score_name="bm25", normalized_score=0.5)

    def _recall(self, query):
        if query.catalogue_ids is None:
            self.normal_requests.append(query)
            return engine.RecallResult(candidates=[self._base()], notes={})
        self.catalogue_requests.append(tuple(query.catalogue_ids))
        return engine.run_recall(query, world=self.conn, index=self.index)

    def _plan(self, needs, *, need_web=False, standalone="上线前需要核对哪些回滚步骤"):
        return {"intent": "work_lookup", "standalone_query": standalone, "target_types": ["entity"],
                "filters": {}, "need_web": need_web, "reason_code": "needs_handoff", "needs": needs}

    def _need(self, refs=None, *, key="n1", question="需要核对哪些回滚步骤", subject="上线前核对事项"):
        return {"key": key, "subject": subject, "question": question, "sources": ["entity"], "edition": None, "exclude_collections": [], "class_refs": list(refs or [])}

    def _run(self, router, *, mode=None, message=None, web_search=None, disable_published=False, recall=None):
        msg = {"msg_uid": "trigger", "group_scope_id": self.group, "content": "@示例助手 第一次上线前需要核对哪些回滚步骤？", "msg_type": "text", "ts_ms": TS_MS, "sender_wxid": "wxid_u", "sender_name": "小A"}
        if message: msg.update(message)
        kwargs = {} if mode is None else {"classification_mode": mode}
        deps_kwargs = {"disable_published_classifications": True} if disable_published else {}
        deps = turnmod.TurnDeps(world=self.conn, index=self.index, cfg=cfg(), call=router, recall=recall or self._recall, clock=FakeClock(), account_scope_id=self.acct, web_search=web_search, **deps_kwargs)
        return turnmod.run_turn(turnmod.TurnRequest(message=msg, is_group=True, recent_uids=frozenset(), now_ms=TS_MS, **kwargs), deps=deps)

    # ---------- F02 ----------
    def test_more_than_96_objects_and_two_classes_both_reach_reply(self):
        for i in range(110):
            self._entity("杂项条目" + str(i), "与发布无关的日常内容" + str(i), domain="杂项")
        target_a = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        self.assertGreater(target_a, 96)
        target_b = self._entity("周末值班排班表", "每周排班与值班交接安排", domain="行政")
        class_a = self._publish(self._definition("回滚交接", "回滚步骤"))
        class_b = self._publish(self._definition("值班排班", "排班"))
        self._enable()
        self._chunk(target_a, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        self._chunk(target_b, "本周值班排班表已经发布", header="周末值班排班表")
        plan = self._plan([
            self._need([{"class_id": class_a, "version": 1}], key="n1", question="需要核对哪些回滚步骤", subject="上线前核对事项"),
            self._need([{"class_id": class_b, "version": 1}], key="n2", question="这周谁值班看排班", subject="周末值班"),
        ], standalone="上线前核对回滚步骤 周末值班排班")
        router = Router([plan])
        result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertTrue(info["aux_used"], info)
        self.assertGreaterEqual(info["aux_added"], 2, info)
        self.assertLessEqual(info["metadata_checked"], 96)
        self.assertNotIn("metadata_budget_exhausted", [r for d in info["needs"].values() for r in d.get("reasons", [])], info)
        self.assertTrue(any(target_a in req for req in self.catalogue_requests), self.catalogue_requests)
        self.assertTrue(any(target_b in req for req in self.catalogue_requests), self.catalogue_requests)
        reply = router.reply_inputs[0]
        self.assertIn("回滚步骤必须逐项确认并签字", reply)
        self.assertIn("本周值班排班表已经发布", reply)

    # ---------- F03 ----------
    def _single_ref_setup(self):
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        self.assertGreater(target, 0)
        cid = self._publish(self._definition("回滚交接", "回滚步骤")); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        return target, cid

    def test_rules_exception_keeps_base_candidates_and_no_rerun(self):
        target, cid = self._single_ref_setup()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])])
        router = Router([plan])
        with mock.patch.object(rules, "evaluate", side_effect=RuntimeError("rules down")):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertTrue(any(str(r).startswith("aux_rules_failed") for d in info["needs"].values() for r in d.get("reasons", [])), info)
        self.assertGreaterEqual(result.candidates, 1, "规则失败不得清空已取得的基础候选")
        self.assertIn("普通消息", router.reply_inputs[0])
        self.assertEqual(len([r for r in router.requests if r.purpose == "router"]), 1)
        self.assertEqual(len(self.normal_requests), 1)
        self.assertEqual(self.catalogue_requests, [], "规则失败后不应再发起辅助召回")
        self.assertIsNone(result.trace.notes.get("channel_error"))

    def test_metadata_exception_keeps_base_candidates(self):
        target, cid = self._single_ref_setup()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])])
        router = Router([plan])
        with mock.patch.object(registry, "candidate_metadata", side_effect=RuntimeError("metadata down")), mock.patch.object(registry, "targeted_candidate_metadata", side_effect=RuntimeError("metadata down"), create=True):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertTrue(any(str(r).startswith("aux_metadata_failed") for d in info["needs"].values() for r in d.get("reasons", [])), info)
        self.assertGreaterEqual(result.candidates, 1); self.assertIn("普通消息", router.reply_inputs[0])
        self.assertEqual(len(self.normal_requests), 1); self.assertEqual(self.catalogue_requests, [])
        self.assertIsNone(result.trace.notes.get("channel_error"))

    def test_auxiliary_stub_exception_keeps_base_candidates(self):
        target, cid = self._single_ref_setup()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])])
        router = Router([plan])
        with mock.patch.object(cls, "auxiliary_for_need", side_effect=RuntimeError("aux down")):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info.get("status"), "auxiliary_failed", info)
        self.assertTrue(any(str(r).startswith("aux_stage_failed") for r in info.get("reasons", [])), info)
        self.assertGreaterEqual(result.candidates, 1); self.assertIn("普通消息", router.reply_inputs[0])
        self.assertEqual(len(self.normal_requests), 1)
        self.assertIsNone(result.trace.notes.get("channel_error"))

    def test_aux_failure_does_not_rerun_model_or_public_search(self):
        target, cid = self._single_ref_setup()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])], need_web=True)
        router = Router([plan])
        public_calls = []
        def fake_public(*args, **kwargs):
            public_calls.append(1); return [], {"status": "ok", "calls": 0}
        with mock.patch.object(turnmod, "search_public", side_effect=fake_public), mock.patch.object(rules, "evaluate", side_effect=RuntimeError("rules down")):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        self.assertEqual(len([r for r in router.requests if r.purpose == "router"]), 1)
        self.assertEqual(len([r for r in router.requests if r.purpose == "reply"]), 1)
        self.assertEqual(len(public_calls), 1)
        self.assertEqual(len(self.normal_requests), 1)
        self.assertGreaterEqual(result.candidates, 1); self.assertIn("普通消息", router.reply_inputs[0])

    # ---------- F08 L4 前复核 ----------
    def _withdraw_case(self, mutate, *, kinds=("entity",)):
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        cid = self._publish(self._definition("回滚交接", "回滚步骤", kinds=kinds)); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])])
        router = Router([plan])
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1
            out = original(ingredients, cfg=cfg)
            if calls["n"] == 1: mutate()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        return target, cid, plan, router, result, calls

    def _assert_l4_pruned(self, result, router, calls, stage, reason_prefix):
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        self.assertEqual(calls["n"], 2, "失效辅助撤下后必须在 L4 前按基础材料重编译")
        info = result.trace.notes["classification"]
        self.assertTrue(info["withdrawn"], info)
        self.assertEqual(info.get("withdraw_stage"), stage)
        self.assertTrue(str(info.get("withdraw_reason", "")).startswith(reason_prefix), info)
        self.assertGreaterEqual(info.get("pruned_aux", 0), 1, info)
        self.assertNotIn("回滚步骤必须逐项确认并签字", router.reply_inputs[-1], "失效类辅助证据不得进入 L4")
        self.assertIn("普通消息", router.reply_inputs[-1], "基础候选必须保留")
        self.assertGreaterEqual(result.candidates, 1)
        self.assertEqual(len([r for r in router.requests if r.purpose == "router"]), 1, "不得重新规划")
        self.assertEqual(len(self.normal_requests), 1, "不得重跑基础召回")
        self.assertEqual(len(self.catalogue_requests), 1, "已完成的辅助召回不重跑")

    def test_object_version_change_at_pre_l4_withdraws_aux_only(self):
        target_holder = {}
        def mutate():
            self.conn.execute("UPDATE objects SET version=version+1, updated_at='2026-12-21T00:00:00Z' WHERE id=?", (target_holder["id"],))
            self.conn.commit()
        # 先建对象以获得 id，再复用 _withdraw_case 的类与索引夹具太绕；这里直接构造。
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人"); target_holder["id"] = target
        cid = self._publish(self._definition("回滚交接", "回滚步骤")); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original(ingredients, cfg=cfg)
            if calls["n"] == 1: mutate()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self._assert_l4_pruned(result, router, calls, "pre_l4", "aux_evidence_invalidated")
        info = result.trace.notes["classification"]
        self.assertTrue(any("version" in str(x.get("reason", "")) for x in info.get("invalidated_aux", [])), info)

    def test_object_archived_at_pre_l4_withdraws_aux_only(self):
        def mutate():
            self.conn.execute("UPDATE objects SET status='archived', updated_at='2026-12-21T00:00:00Z' WHERE id=1")
            self.conn.commit()
        target, cid, plan, router, result, calls = self._withdraw_case(mutate)
        self.assertEqual(target, 1)
        self._assert_l4_pruned(result, router, calls, "pre_l4", "aux_evidence_invalidated")
        info = result.trace.notes["classification"]
        self.assertTrue(any("archiv" in str(x.get("reason", "")) or "status" in str(x.get("reason", "")) for x in info.get("invalidated_aux", [])), info)

    def test_parent_archived_at_pre_l4_withdraws_chapter_aux_only(self):
        wid, cid_obj = self._work_and_chapter("发布手册", "回滚步骤章节正文必须逐项核对")
        cid = self._publish(self._definition("回滚章节", "回滚步骤", kinds=("chapter",), aliases=["回滚步骤"])); self._enable()
        self._chunk(cid_obj, "回滚步骤必须逐项确认并签字", header="回滚步骤章节")
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("UPDATE objects SET status='archived', updated_at='2026-12-21T00:00:00Z' WHERE id=?", (wid,))
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self._assert_l4_pruned(result, router, calls, "pre_l4", "aux_evidence_invalidated")
        info = result.trace.notes["classification"]
        self.assertTrue(any("parent" in str(x.get("reason", "")) for x in info.get("invalidated_aux", [])), info)

    def test_base_and_aux_same_identity_keeps_base_when_class_disabled_at_l4(self):
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        cid = self._publish(self._definition("回滚交接", "回滚步骤")); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        # 基础召回与分类辅助指向同一对象身份，撤回后基础证据仍必须保留。
        base_obj = RecallCandidate(channel="fts", identity=object_identity("entity", target), scope_id=self.group, tier="B", object_type="entity", object_id=str(target), title="上线回滚交接清单", snippet="回滚步骤必须逐项确认并签字", raw_score=1.2, raw_score_name="bm25", provenance={"source_version": 1, "source_type": "entity", "parent_type": "object", "parent_id": str(target)})
        def recall(query):
            if query.catalogue_ids is None:
                self.normal_requests.append(query); return engine.RecallResult(candidates=[base_obj], notes={})
            self.catalogue_requests.append(tuple(query.catalogue_ids)); return engine.run_recall(query, world=self.conn, index=self.index)
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                st = registry.settings_state(self.conn, self.acct, self.group)
                registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=False, expected_epoch=st["epoch"], actor_id="admin", reason="中途暂停")
            return out
        msg = {"msg_uid": "trigger", "group_scope_id": self.group, "content": "@示例助手 第一次上线前需要核对哪些回滚步骤？", "msg_type": "text", "ts_ms": TS_MS, "sender_wxid": "wxid_u", "sender_name": "小A"}
        deps = turnmod.TurnDeps(world=self.conn, index=self.index, cfg=cfg(), call=router, recall=recall, clock=FakeClock(), account_scope_id=self.acct)
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = turnmod.run_turn(turnmod.TurnRequest(message=msg, is_group=True, recent_uids=frozenset(), now_ms=TS_MS), deps=deps)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        self.assertEqual(calls["n"], 2)
        info = result.trace.notes["classification"]
        self.assertTrue(info["withdrawn"]); self.assertEqual(info["withdraw_stage"], "pre_l4")
        self.assertIn("回滚步骤必须逐项确认并签字", router.reply_inputs[-1], "同身份基础候选不得被当辅助删除")
        self.assertEqual(result.candidates, 1)
        self.assertTrue(all(not e.get("classification_only") for e in info.get("evidence", [])), info)
        self.assertTrue(all("classification_refs" not in e for e in info.get("evidence", [])), info)

    # ---------- 历史 as_of / current ----------
    def _history_fixture(self):
        past = self._entity("历史回滚交接", "当时登记的回滚步骤与负责人", created_at="2026-09-01T00:00:00Z", updated_at="2026-09-01T00:00:00Z")
        class_a = self._publish(self._definition("历史回滚类", "回滚步骤"))
        self._enable()
        self.conn.execute("UPDATE semantic_class_versions SET created_at='2026-09-01T00:00:00Z' WHERE class_id=?", (class_a,))
        rows = self.conn.execute("SELECT epoch FROM classification_settings WHERE account_scope_id=? AND group_scope_id=? ORDER BY epoch DESC", (self.acct, self.group)).fetchall()
        self.conn.execute("UPDATE classification_settings SET created_at='2026-09-02T00:00:00Z' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
        self.conn.commit()
        self._chunk(past, "历史回滚步骤当时必须逐项核对", header="历史回滚交接")
        future = self._entity("未来回滚交接", "截止后才登记的回滚步骤", created_at="2027-01-01T00:00:00Z", updated_at="2027-01-01T00:00:00Z")
        class_b = self._publish(self._definition("未来回滚类", "回滚步骤"))
        self.conn.execute("UPDATE semantic_class_versions SET created_at='2027-01-01T00:00:00Z' WHERE class_id=?", (class_b,))
        self.conn.execute("UPDATE semantic_classes SET created_at='2027-01-01T00:00:00Z', updated_at='2027-01-01T00:00:00Z' WHERE class_id=?", (class_b,))
        # 未来对象/类版本都在截止之后才出现。
        self._chunk(future, "未来回滚步骤截止后才出现", header="未来回滚交接")
        cutoff_ms = _iso_ms("2026-12-15T00:00:00Z")
        self.conn.execute("UPDATE messages SET ts_ms=? WHERE msg_uid='trigger'", (cutoff_ms,)); self.conn.commit()
        return past, class_a, future, class_b, cutoff_ms

    def test_as_of_excludes_future_class_and_uses_server_message_ts(self):
        past, class_a, future, class_b, cutoff_ms = self._history_fixture()
        plan = self._plan([self._need([{"class_id": class_a, "version": 1}, {"class_id": class_b, "version": 1}])])
        router = Router([plan])
        tampered = {"ts_ms": _iso_ms("2027-06-01T00:00:00Z")}
        result = self._run(router, mode="as_of", message=tampered)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info.get("mode"), "as_of", info)
        self.assertEqual(info.get("knowledge_mode"), "as_of", info)
        self.assertEqual(info.get("as_of_ms"), cutoff_ms, "as_of 截止必须取服务端原消息 ts_ms")
        self.assertTrue(info.get("history_mode_supported"), info)
        self.assertEqual([o["class_id"] for o in info.get("offered", [])], [class_a], info)
        self.assertNotIn("未来回滚类", router.router_seen[0])
        self.assertTrue(any(x.get("reason") == "invalid_class_ref" and x.get("class_id") == class_b for x in info.get("invalid_refs", [])), info)
        self.assertEqual([s["class_id"] for s in info.get("selected", [])], [class_a], info)
        self.assertIn("历史回滚步骤当时必须逐项核对", router.reply_inputs[0])
        self.assertNotIn("未来回滚步骤截止后才出现", router.reply_inputs[0])
        self.assertEqual(info.get("object_knowledge"), "as_of_filtered_current_state", info)
        self.assertFalse(info.get("history_complete", True))

    def test_current_mode_answers_old_question_with_current_classes_explicitly(self):
        past, class_a, future, class_b, cutoff_ms = self._history_fixture()
        plan = self._plan([self._need([{"class_id": class_a, "version": 1}, {"class_id": class_b, "version": 1}])])
        router = Router([plan])
        result = self._run(router, mode="current", message={"ts_ms": cutoff_ms})
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info.get("mode"), "current")
        self.assertEqual(info.get("knowledge_mode"), "current")
        self.assertEqual(info.get("object_knowledge"), "current")
        offered = {o["class_id"] for o in info.get("offered", [])}
        self.assertIn(class_a, offered); self.assertIn(class_b, offered)

    def test_as_of_skips_objects_modified_or_rolled_back_after_cutoff(self):
        past, class_a, future, class_b, cutoff_ms = self._history_fixture()
        # 当前世界里的旧对象在截止后被修改并回退版本：无历史对象快照可证明当时内容，必须跳过。
        self.conn.execute("UPDATE objects SET version=1, updated_at='2027-02-01T00:00:00Z' WHERE id=?", (past,))
        self.conn.commit()
        plan = self._plan([self._need([{"class_id": class_a, "version": 1}])])
        router = Router([plan])
        result = self._run(router, mode="as_of")
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info.get("mode"), "as_of")
        self.assertEqual(info.get("aux_added", 0), 0, info)
        self.assertEqual(self.catalogue_requests, [])
        self.assertNotIn("历史回滚步骤当时必须逐项核对", router.reply_inputs[0])
        self.assertIn("普通消息", router.reply_inputs[0], "基础路径仍保留")
        self.assertEqual(info.get("object_knowledge"), "as_of_filtered_current_state")
        self.assertFalse(info.get("history_complete", True))

    def test_as_of_missing_server_message_marks_unsupported_and_never_falls_back_current(self):
        past, class_a, future, class_b, cutoff_ms = self._history_fixture()
        plan = self._plan([self._need([{"class_id": class_a, "version": 1}])])
        router = Router([plan])
        result = self._run(router, mode="as_of", message={"msg_uid": "not-in-server-history"})
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info.get("status"), "unsupported_history", info)
        self.assertFalse(info.get("history_mode_supported", True))
        self.assertIn("as_of_message_not_found", info.get("reasons", []), info)
        self.assertEqual(info.get("offered", []), [])
        self.assertNotIn("历史回滚类", router.router_seen[0], "无法证明时点不得回落到当前正式类")
        self.assertNotIn("历史回滚步骤当时必须逐项核对", router.reply_inputs[0])
        self.assertIn("普通消息", router.reply_inputs[0])

    def test_source_removed_at_pre_l4_withdraws_aux_only(self):
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('src-1',?,'wxid_u','小A','text','上线前先核对回滚步骤原始来源',?,?)", (self.group, TS_MS - 1000, TS))
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,created_at) VALUES(?,?,?,?,0,?)", (target, "src-1", "evidence", 0, TS))
        self.conn.commit()
        cid = self._publish(self._definition("回滚交接", "回滚步骤")); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("DELETE FROM object_sources WHERE object_id=? AND msg_uid='src-1'", (target,))
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self._assert_l4_pruned(result, router, calls, "pre_l4", "aux_evidence_invalidated")
        info = result.trace.notes["classification"]
        self.assertTrue(any("source" in str(x.get("reason", "")) for x in info.get("invalidated_aux", [])), info)

    def test_permission_revoked_at_pre_l4_blocks_l4_without_rerun(self):
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        cid = self._publish(self._definition("回滚交接", "回滚步骤")); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self.assertEqual(result.status, "skipped", (result.status, result.reason_code))
        self.assertEqual(result.reason_code, "account_group_inactive")
        self.assertEqual([r for r in router.requests if r.purpose == "reply"], [], "授权撤回后不得发起 L4")
        self.assertEqual(router.reply_inputs, [])
        self.assertEqual(calls["n"], 1, "授权撤回后不得重新编译")
        self.assertEqual(len([r for r in router.requests if r.purpose == "router"]), 1)
        self.assertEqual(len(self.normal_requests), 1)
        self.assertEqual(len(self.catalogue_requests), 1)

    def test_authorization_unverifiable_at_pre_l4_blocks_l4(self):
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        cid = self._publish(self._definition("回滚交接", "回滚步骤")); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        calls = {"n": 0}; original_compile = turnmod.compile_context; original_resolve = turnmod.resolve_scopes
        state = {"broken": False}
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original_compile(ingredients, cfg=cfg)
            if calls["n"] == 1:
                state["broken"] = True
            return out
        def resolve_once(world, **kwargs):
            if state["broken"]:
                raise RuntimeError("auth storage unavailable")
            return original_resolve(world, **kwargs)
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once), mock.patch.object(turnmod, "resolve_scopes", side_effect=resolve_once, create=True):
            result = self._run(router)
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.reason_code, "scope_unverifiable")
        self.assertEqual([r for r in router.requests if r.purpose == "reply"], [])
        self.assertEqual(calls["n"], 1)
        self.assertEqual(len([r for r in router.requests if r.purpose == "router"]), 1)
        self.assertEqual(len(self.normal_requests), 1)

    def test_identity_rebound_during_turn_blocks_l4(self):
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        cid = self._publish(self._definition("回滚交接", "回滚步骤")); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("UPDATE account_groups SET version=version+1 WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.reason_code, "scope_rebound")
        self.assertEqual([r for r in router.requests if r.purpose == "reply"], [])
        self.assertEqual(calls["n"], 1)

    def test_scope_revoked_after_l3_withdrawal_or_with_no_class_selected_still_blocks_l4(self):
        target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人")
        cid = self._publish(self._definition("回滚交接", "回滚步骤")); self._enable()
        self._chunk(target, "回滚步骤必须逐项确认并签字", header="上线回滚交接清单")
        for selected in (True, False):
            with self.subTest(selected=selected):
                router = Router([self._plan([self._need([{"class_id": cid, "version": 1}])] if selected else [self._need([])])])
                calls = {"n": 0}; original = turnmod.compile_context
                def compile_once(ingredients, *, cfg):
                    calls["n"] += 1; out = original(ingredients, cfg=cfg)
                    if calls["n"] == 1:
                        self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
                        self.conn.commit()
                    return out
                with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
                    result = self._run(router)
                self.assertEqual(result.status, "skipped", (selected, result.status, result.reason_code))
                self.assertEqual([r for r in router.requests if r.purpose == "reply"], [])
                self.assertEqual(calls["n"], 1)
                self.conn.execute("UPDATE account_groups SET state='active' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group)); self.conn.commit()

    def test_disable_published_classifications_blocks_catalog_and_aux(self):
        target, cid = self._single_ref_setup()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])])
        router = Router([plan])
        result = self._run(router, disable_published=True)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info.get("status"), "disabled", info)
        self.assertIn("experiment_disabled", info.get("reasons", []), info)
        self.assertEqual(info.get("offered", []), [])
        self.assertEqual(info.get("aux_added", 0), 0)
        self.assertNotIn("可用分类目录", router.router_seen[0])
        self.assertNotIn("[类 " + str(cid) + " ·", router.router_seen[0])
        self.assertEqual(self.catalogue_requests, [])
        self.assertEqual(len(self.normal_requests), 1)
        self.assertIn("普通消息", router.reply_inputs[0])
        self.assertEqual(result.plan.needs[0].class_refs, ())

    def test_global_shared_source_revocation_at_pre_l4_withdraws_aux_only(self):
        other_scope = self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','shared-room@chatroom',?)", (TS,))
        other_group = int(other_scope.lastrowid)
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (other_group, "shared-room@chatroom", "共享来源群", TS, TS))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('shared-src',?,'wxid_z','群友','text','共享来源原话：回滚步骤来自别群分享',?,?)", (other_group, TS_MS - 5000, TS))
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)", (self.gid, TS, TS))
        global_obj = int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (global_obj, self.gid, "全局回滚交接清单", "procedure", "研发", "共享的回滚步骤说明"))
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) VALUES(?,?,?,?,1,'admin',?,?)", (global_obj, "shared-src", "evidence", 0, TS, TS))
        self.conn.commit()
        cid = self._publish(self._definition("全局回滚交接", "回滚步骤")); self._enable()
        self._chunk(global_obj, "回滚步骤必须逐项确认并签字", header="全局回滚交接清单")
        self.index.execute("UPDATE chunks SET scope_id=? WHERE parent_id=?", (self.gid, str(global_obj)))
        for table in schema_index.FTS_TABLES:
            self.index.execute("INSERT INTO " + table + "(" + table + ") VALUES('rebuild')")
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("UPDATE object_sources SET sharing_approved=0, approved_by='', approved_at=NULL WHERE object_id=? AND msg_uid='shared-src'", (global_obj,))
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        self.assertEqual(calls["n"], 2)
        info = result.trace.notes["classification"]
        self.assertTrue(info["withdrawn"]); self.assertEqual(info.get("withdraw_stage"), "pre_l4")
        self.assertGreaterEqual(info.get("pruned_aux", 0), 1, info)
        self.assertTrue(any("source" in str(x.get("reason", "")) for x in info.get("invalidated_aux", [])), info)
        self.assertNotIn("回滚步骤必须逐项确认并签字", router.reply_inputs[-1])
        self.assertIn("普通消息", router.reply_inputs[-1])
        dumped = json.dumps(info, ensure_ascii=False)
        self.assertNotIn("shared-src", dumped); self.assertNotIn("共享来源原话", dumped)

    def test_scope_revoked_at_pre_l4_after_l3_withdrawal_still_blocks_l4(self):
        target, cid = self._single_ref_setup()
        plan = self._plan([self._need([{"class_id": cid, "version": 1}])]); router = Router([plan])
        original_recall = self._recall
        def recall(query):
            out = original_recall(query)
            if query.catalogue_ids is not None:
                st = registry.settings_state(self.conn, self.acct, self.group)
                registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=False, expected_epoch=st["epoch"], actor_id="admin", reason="L3 前撤回")
            return out
        calls = {"n": 0}; original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1; out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router, recall=recall)
        self.assertEqual(result.status, "skipped", (result.status, result.reason_code))
        self.assertEqual(result.reason_code, "account_group_inactive")
        info = result.trace.notes["classification"]
        self.assertTrue(info["withdrawn"]); self.assertEqual(info.get("withdraw_stage"), "pre_l3")
        self.assertEqual([r for r in router.requests if r.purpose == "reply"], [])
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main()