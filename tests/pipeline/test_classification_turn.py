"""W1 日常群回复联动：真实 run_turn 使用正式分类，撤回只丢辅助候选。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from test_planner_privacy import PolicyProbe, web_plan
from wxbot_studio.llm.types import CompletionResult, ProviderUnavailable, Usage
from wxbot_studio.ontology import approval, classification_registry as registry, classification_rules as rules
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.pipeline import turn as turnmod
from wxbot_studio.search import classifications as cls, engine
from wxbot_studio.search.candidate import RecallCandidate
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.search.tokenizer import TOKENIZER_VERSION, count_tokens, tokenize
from wxbot_studio.storage import db, schema_index, schema_world

TS = "2026-12-20T00:00:00Z"
TS_MS = 1766100000000


class FakeClock:
    def __init__(self): self.n = 0
    def __call__(self): self.n += 1; return self.n / 1000.0


class Router:
    def __init__(self, plans, *, fail_second=False, reply_mutator=None):
        self.plans = plans; self.fail_second = fail_second; self.requests = []
        self.reply_mutator = reply_mutator; self.router_seen = []; self.reply_inputs = []
    def __call__(self, request):
        self.requests.append(request)
        if request.purpose == "router":
            idx = min(sum(1 for r in self.requests if r.purpose == "router") - 1, len(self.plans) - 1)
            self.router_seen.append(request.messages[-1]["content"])
            if self.fail_second and idx == 1:
                raise ProviderUnavailable("second route down")
            plan = self.plans[idx]
            text = plan if isinstance(plan, str) else json.dumps(plan, ensure_ascii=False)
            return CompletionResult(text=text, usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=100, completion_tokens=30, total_tokens=130, latency_ms=2), spec=request.spec)
        self.reply_inputs.append(request.messages[-1]["content"])
        if self.reply_mutator: self.reply_mutator()
        return CompletionResult(text="按当前发布交接清单处理。", usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=200, completion_tokens=20, total_tokens=220, latency_ms=3), spec=request.spec)


def cfg(**over):
    base = {
        "app": {"config_version": 3},
        "bot": {"shadow_mode": True, "send_enabled": False, "reply_names": ["示例助手"], "require_mention": True},
        "router": {"max_input_tokens": 12000, "recent_message_count": 8, "recent_message_budget_tokens": 5000,
                   "catalog_max_chars": 800, "speaker_card_max_chars": 150},
        "context": {"max_images_per_turn": 3},
        "llm": {"providers": [{"provider": "fake", "model_id": "fake-1", "context_window": 100000, "max_output_tokens": 4096, "timeout_s": 1}], "failover_order": ["fake"]},
        "reply": {"max_chars": 400, "max_segments": 6},
    }
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict): base[k].update(v)
        else: base[k] = v
    return base

def _policy_config(group_scope_id):
    out = cfg()
    out["web_search"] = {"enabled": True, "mode": "public_policy",
                         "approved_queries": {str(group_scope_id): []}, "max_calls": 1, "timeout_ms": 3000}
    return out


class TurnClassification(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w1-runtime-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,)); self.acct = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,)); self.group = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (self.group, "room@chatroom", "测试群", TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(1,?,'发布交接记录','procedure','研发','记录发布前逐项核对的交接清单')", (self.group,))
        self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at) VALUES('上线交接清单',1,?,'exact',?,?)", (self.group, TS, TS))
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('trigger',?,'wxid_u','小A','text','@示例助手 第一次上线前需要核对哪些回滚步骤？',?,?)", (self.group, TS_MS, TS))
        self.index = db.connect(self.tmp / "index.db"); schema_index.init(self.index)
        body = "发布检查：回滚步骤必须逐项确认，负责人签字后才能上线。"
        self.index.execute("INSERT INTO chunks(chunk_id,parent_type,parent_id,scope_id,chunk_ord,header,body,tokenized_text,token_count,content_hash,chunker_version,tokenizer_version,created_at) VALUES(1,'object','1',?,0,'发布交接记录',?,?,?, 'hash-w1', 'chunker-test', ?, ?)", (self.group, body, tokenize(body), count_tokens(body), TOKENIZER_VERSION, TS))
        for t in schema_index.FTS_TABLES:
            self.index.execute("INSERT INTO " + t + "(" + t + ") VALUES('rebuild')")
        self.defn = {"schema_version": 1, "name": "发布交接", "aliases": ["上线交接"], "definition": "发布前逐项核对并交接回滚步骤", "include_when": "研发发布交接", "exclude_when": "闲聊", "positive_examples": ["上线前核对什么"], "negative_examples": ["晚饭吃什么"], "retrieval_terms": ["回滚步骤", "发布检查"], "match": {"kinds": ["entity"], "domains": ["研发"], "categories": [], "any": ["发布"], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}
        self.target = self._publish(self.defn)

    def tearDown(self):
        self.index.close(); self.conn.close()

    def _publish(self, defn):
        p = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=defn, target_class_id=None, expected_head=0)
        s = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=defn, target_class_id=None, expected_head=0, preview_token=p["preview_token"], actor_id="t", rationale="测试", review={"confirmed": True, "positive_example": "上线前核对什么", "negative_example": "晚饭吃什么"})
        r = approval.approve(self.conn, s["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(r.outcome, "success", r)
        return r.detail["class_id"]

    def _enable(self):
        st = registry.settings_state(self.conn, self.acct, self.group)
        registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=st["epoch"])

    def _hide_target(self):
        # 新发布的 7 个词面更贴近问题的干扰类，让目标类不在初始 6 项中。
        for i in range(7):
            d = copy.deepcopy(self.defn); d["name"] = "上线前需要核对" + str(i); d["definition"] = "其他用途" + str(i); d["retrieval_terms"] = ["需要核对" + str(i)]
            d["match"] = {**d["match"], "any": ["完全不同的词" + str(i)], "domains": [], "kinds": []}
            self._publish(d)

    def _base_candidate(self):
        return RecallCandidate(channel="fts", identity="msg:history-base", scope_id=self.group, tier="B", msg_uid="history-base", title="普通线索", snippet="普通消息：上线前在群里发过值班表。", raw_score=1.2, raw_score_name="bm25", normalized_score=0.5)

    def _recall(self, query, base_only=False):
        if query.catalogue_ids is None:
            return engine.RecallResult(candidates=[self._base_candidate()], notes={})
        return engine.run_recall(query, world=self.conn, index=self.index)

    def _run(self, router, recall=None, message=None, cfgv=None, web_search=None):
        msg = {"msg_uid": "trigger", "group_scope_id": self.group, "content": "@示例助手 第一次上线前需要核对哪些回滚步骤？", "msg_type": "text", "ts_ms": TS_MS, "sender_wxid": "wxid_u", "sender_name": "小A"}
        if message: msg.update(message)
        deps = turnmod.TurnDeps(world=self.conn, index=self.index, cfg=cfgv or cfg(), call=router,
            recall=recall or (lambda q: self._recall(q)), clock=FakeClock(), account_scope_id=self.acct,
            web_search=web_search)
        return turnmod.run_turn(turnmod.TurnRequest(message=msg, is_group=True, recent_uids=frozenset(), now_ms=TS_MS), deps=deps)

    def _plan(self, refs=None, queries=None):
        return {"intent": "work_lookup", "standalone_query": "第一次上线前需要核对哪些回滚步骤", "target_types": ["entity"],
                "filters": {}, "need_web": False, "reason_code": "needs_handoff", "needs": [{"key": "n1", "subject": "上线前核对事项", "question": "需要核对哪些回滚步骤", "sources": ["entity"], "edition": None, "exclude_collections": [], "class_refs": refs or []}],
                **({"class_catalog_queries": queries or []} if queries is not None else {})}

    def test_no_class_or_disabled_keeps_old_one_router_zero_aux(self):
        # 尚未开启辅助：即使已发布类，也不进入模型输入，不增加辅助调用。
        router = Router([self._plan()])
        result = self._run(router)
        self.assertEqual(result.status, "replied", result.notes)
        self.assertEqual(len([r for r in router.requests if r.purpose == "router"]), 1)
        self.assertNotIn("可用分类目录", router.router_seen[0])
        info = result.trace.notes["classification"]
        self.assertEqual(info["status"], "disabled"); self.assertEqual(info["aux_added"], 0); self.assertEqual(info["selected"], [])
        # 开启后未选类仍然零辅助。
        self._enable()
        router2 = Router([self._plan()])
        result2 = self._run(router2)
        self.assertEqual(len([r for r in router2.requests if r.purpose == "router"]), 1)
        self.assertEqual(result2.trace.notes["classification"]["aux_added"], 0)
        self.assertEqual(result2.trace.notes["classification"]["status"], "catalog_offered")

    def test_continuation_selects_hidden_class_and_aux_evidence_reaches_reply(self):
        self._hide_target()
        self._enable()
        first = self._plan(queries=["回滚步骤"])
        second = self._plan(refs=[{"class_id": self.target, "version": 1}])
        router = Router([first, second])
        result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.notes.get("classification"), result.error))
        info = result.trace.notes["classification"]
        self.assertEqual(info["continuations"], 1); self.assertEqual(info["model_calls"], 2)
        self.assertEqual(len(info["offered"]), 7, "初始 6 + 补 1；目录有界")
        self.assertNotIn("[类 " + str(self.target) + " ·", router.router_seen[0], "目标类应留给补目录")
        self.assertIn("[类 " + str(self.target) + " ·", router.router_seen[1], "续规划收到补到的目标类")
        self.assertIn("回滚步骤", router.router_seen[1])
        self.assertIn({"class_id": self.target, "version": 1, "need": "n1"}, info["selected"])
        self.assertTrue(info["aux_used"]); self.assertGreaterEqual(info["aux_added"], 1)
        self.assertEqual(result.candidates, 2, "一条普通 + 一条分类辅助")
        # L4 只收到公开上下文；辅助正文进入它且没有 tools。
        reply_reqs = [r for r in router.requests if r.purpose == "reply"]
        self.assertEqual(len(reply_reqs), 1); self.assertIn("回滚步骤必须逐项确认", router.reply_inputs[0]); self.assertFalse(hasattr(reply_reqs[0], "tools"))
        # 只记录有依据的类版本和候选身份；不回传私有推理。
        ev = info["evidence"]
        self.assertTrue(any(e["classification_only"] for e in ev))
        self.assertTrue(any(e["classification_refs"] for e in ev))
        self.assertGreaterEqual(info["base_candidates"], 1, "普通候选数量始终单独保留")

    def test_invalid_and_version_mismatched_refs_are_dropped_but_base_runs(self):
        self._enable()
        bad = self._plan(refs=[{"class_id": 999999, "version": 1}, {"class_id": self.target, "version": 99}])
        router = Router([bad])
        result = self._run(router)
        info = result.trace.notes["classification"]
        self.assertEqual(len(info["invalid_refs"]), 2)
        self.assertEqual({x["reason"] for x in info["invalid_refs"]}, {"invalid_class_ref", "version_mismatch"})
        self.assertEqual(result.plan.needs[0].class_refs, ())
        self.assertEqual(result.status, "replied"); self.assertEqual(info["aux_added"], 0)
        self.assertTrue(any(c.msg_uid == "history-base" for c in result.packet.notes.get("selected_candidates", [])) or result.candidates >= 1)

    def test_continuation_failure_keeps_first_valid_plan_and_normal_recall(self):
        self._hide_target(); self._enable(); first = self._plan(queries=["回滚步骤"]); second = self._plan(refs=[{"class_id": self.target, "version": 1}])
        router = Router([first, second], fail_second=True)
        result = self._run(router)
        info = result.trace.notes["classification"]
        self.assertEqual(info["model_calls"], 2); self.assertIn("continuation_failed", info["reasons"])
        self.assertEqual(info["selected"], []); self.assertEqual(result.status, "replied")
        self.assertNotEqual(result.reason_code, "provider_unavailable")
        self.assertIn("回滚步骤", result.plan.standalone_query)

    def test_pre_l4_epoch_change_withdraws_only_aux_and_rebuild_keeps_base(self):
        self._hide_target(); self._enable(); first = self._plan(queries=["回滚步骤"]); second = self._plan(refs=[{"class_id": self.target, "version": 1}])
        router = Router([first, second])
        calls = {"n": 0}
        original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1
            out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                st = registry.settings_state(self.conn, self.acct, self.group)
                registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=False, expected_epoch=st["epoch"], actor_id="admin", reason="中途暂停")
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        info = result.trace.notes["classification"]
        self.assertEqual(calls["n"], 2, "撤回后必须按基础材料重新编译")
        self.assertTrue(info["withdrawn"]); self.assertEqual(info["withdraw_stage"], "pre_l4"); self.assertGreaterEqual(info["removed_candidates"], 1)
        self.assertNotIn("回滚步骤必须逐项确认", router.reply_inputs[0], "L4 前撤回，旧类证据不得进入最终输入")
        self.assertIn("普通消息", router.reply_inputs[0], "基础证据保留")
        self.assertEqual(result.candidates, 1)
        ev = info.get("evidence", [])
        self.assertTrue(all(not e.get("classification_only") for e in ev))

    def test_merge_keeps_base_when_same_identity_and_withdraw_preserves_it(self):
        base = self._base_candidate()
        aux = base.model_copy(update={"provenance": {"classification_only": True, "classification_refs": [{"class_id": self.target, "version": 1}]}})
        merged = cls.merge_with_base([base], [aux])
        self.assertEqual(len(merged), 1)
        self.assertTrue(merged[0].provenance["base_origin"]); self.assertFalse(merged[0].provenance.get("classification_only"))
        kept = cls.remove_classification_only(merged)
        self.assertEqual([c.identity for c in kept], [base.identity])

    def test_auxiliary_budget_and_catalog_bound(self):
        self._enable()
        entries = cls.initial_entries(registry.runtime_snapshot(self.conn, self.acct, self.group), ["测试"])
        self.assertLessEqual(len(entries), cls.INITIAL_CATALOG)
        extra = cls.expand_entries(registry.runtime_snapshot(self.conn, self.acct, self.group), entries, ["发布交接"])
        self.assertLessEqual(len(entries) + len(extra), cls.MAX_CATALOG)
        b = cls.AuxiliaryBudget(); b.max_lookups = 0
        need = SearchPlan.model_validate(self._plan(refs=[{"class_id": self.target, "version": 1}])).needs[0]
        local = SearchPlan.model_validate(self._plan()).local_plans()[0][1]
        out, diag = cls.auxiliary_for_need(self.conn, registry.runtime_snapshot(self.conn, self.acct, self.group), self.scope, need, local, lambda q: self._recall(q), before_ms=TS_MS, trigger_msg_uid="trigger", budget=b)
        self.assertEqual(out, []); self.assertIn("lookup_budget_exhausted", diag["reasons"])

    def test_daily_auxiliary_ignores_other_groups_private_alias_on_shared_entity(self):
        # 全局共享对象可在另一个群有私有别名；本群补查的候选元数据仍须只带本群可见别名。
        cur = self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other-room@chatroom',?)", (TS,))
        other_group = int(cur.lastrowid)
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",
                         (other_group, 'other-room@chatroom', '别群', TS, TS))
        cur = self.conn.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)",
            (self.gid, TS, TS))
        shared = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)",
            (shared, self.gid, '共享对象', 'procedure', '研发', '普通共享说明'))
        self.conn.execute(
            "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at) VALUES(?,?,?,'exact',?,?)",
            ('别群暗号', shared, other_group, TS, TS))
        definition = copy.deepcopy(self.defn)
        definition['name'] = '发布与别群边界'
        definition['match']['any'] = ['发布', '别群暗号']
        cid = self._publish(definition)
        self._enable()
        router = Router([self._plan(refs=[{"class_id": cid, "version": 1}])])
        catalogue_requests = []
        def recall(query):
            ids = getattr(query, 'catalogue_ids', None)
            if ids is not None:
                catalogue_requests.append(tuple(int(x) for x in ids))
            return self._recall(query)
        result = self._run(router, recall=recall)
        self.assertEqual(result.status, 'replied', (result.reason_code, result.trace.notes))
        info = result.trace.notes['classification']
        self.assertTrue(catalogue_requests, info)
        self.assertIn(1, catalogue_requests[0], '本群真实匹配仍应进入补查')
        self.assertNotIn(shared, catalogue_requests[0], (info, catalogue_requests))

    def _private_class_def(self, name, alias, retrieval):
        definition = copy.deepcopy(self.defn)
        definition['name'] = name
        definition['aliases'] = [alias]
        definition['definition'] = '只用于核对私有目录边界的补充分类'
        definition['retrieval_terms'] = retrieval
        return definition

    def _assert_private_block(self, result, router, probe, marker, marker_index):
        self.assertEqual(result.status, 'replied', (result.reason_code, result.trace.notes))
        self.assertIn(marker, router.router_seen[marker_index])
        self.assertTrue(probe.authorized)
        _, material, decision = probe.authorized[-1]
        self.assertEqual(decision.status, 'contains_private_fragment', (decision, material.texts))
        self.assertTrue(material.complete)
        self.assertEqual(probe.calls, [], '命中私有目录后不得外发查询')
        self.assertEqual(result.trace.notes['web']['calls'], 0)
        self.assertEqual(result.trace.notes['web']['results']['w'], 'contains_private_fragment')

    def test_private_marker_only_in_initial_class_catalog_blocks_public_search(self):
        marker = 'C4X8'
        self._publish(self._private_class_def(marker + ' 发布交接', '目录别名', ['回滚步骤', '发布检查', '目录标记']))
        self._enable()
        router = Router([web_plan(marker + ' 公开资料')])
        probe = PolicyProbe()
        result = self._run(router, cfgv=_policy_config(self.group), web_search=probe)
        info = result.trace.notes['classification']
        self.assertEqual(info['status'], 'catalog_offered', info)
        self.assertIn('可用分类目录', router.router_seen[0])
        self.assertNotIn(marker, router.router_seen[0].split('【当前问题】')[-1], '问题本身不带该标记')
        self._assert_private_block(result, router, probe, marker, 0)

    def test_private_marker_only_in_successful_continuation_catalog_blocks_public_search(self):
        marker = 'K2N9'
        self._hide_target()
        self._publish(self._private_class_def(marker + ' 专属记录', '特别暗号', ['特别暗号']))
        self._enable()
        first = self._plan(queries=['特别暗号'])
        first['need_web'] = False
        router = Router([first, web_plan(marker + ' 公开资料')])
        probe = PolicyProbe()
        result = self._run(router, cfgv=_policy_config(self.group), web_search=probe)
        info = result.trace.notes['classification']
        self.assertEqual((info['continuations'], info['model_calls']), (1, 2), info)
        self.assertNotIn(marker, router.router_seen[0])
        self._assert_private_block(result, router, probe, marker, 1)

    def test_private_marker_only_in_failed_continuation_still_blocks_fallback_public_search(self):
        marker = 'R8V5'
        self._hide_target()
        self._publish(self._private_class_def(marker + ' 专属记录', '特别暗号', ['特别暗号']))
        self._enable()
        first = web_plan(marker + ' 公开资料')
        first['class_catalog_queries'] = ['特别暗号']
        router = Router([first, web_plan('不会被采用')], fail_second=True)
        probe = PolicyProbe()
        result = self._run(router, cfgv=_policy_config(self.group), web_search=probe)
        info = result.trace.notes['classification']
        self.assertEqual((info['continuations'], info['model_calls']), (0, 2), info)
        self.assertIn('continuation_failed', info['reasons'])
        self.assertIn(marker, result.plan.standalone_query + result.plan.needs[0].public_query)
        self.assertNotIn(marker, router.router_seen[0])
        self._assert_private_block(result, router, probe, marker, 1)


if __name__ == "__main__":
    unittest.main()
