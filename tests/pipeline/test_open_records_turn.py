"""W2：通用 record 在真实检索/分类目录补查/证据编排/run_turn 中的全链路。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.ontology import approval, classification_registry as registry, field_templates as ft, records
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.pipeline import turn as turnmod
from wxbot_studio.search import indexer
from wxbot_studio.storage import db, schema_index, schema_world

TS = "2026-12-20T00:00:00Z"; TS_MS = 1766100000000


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
            return CompletionResult(text=text, usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=80, completion_tokens=20, total_tokens=100, latency_ms=2), spec=request.spec)
        self.reply_inputs.append(request.messages[-1]["content"])
        return CompletionResult(text="请按研发交接记录回滚步骤逐项确认。", usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=160, completion_tokens=16, total_tokens=176, latency_ms=2), spec=request.spec)


def cfg():
    return {
        "app": {"config_version": 3},
        "bot": {"shadow_mode": True, "send_enabled": False, "reply_names": ["示例助手"], "require_mention": True},
        "router": {"max_input_tokens": 12000, "recent_message_count": 8, "recent_message_budget_tokens": 5000,
                   "catalog_max_chars": 800, "speaker_card_max_chars": 150},
        "context": {"max_images_per_turn": 3},
        "llm": {"providers": [{"provider": "fake", "model_id": "fake-1", "context_window": 100000, "max_output_tokens": 4096, "timeout_s": 1}], "failover_order": ["fake"]},
        "reply": {"max_chars": 400, "max_segments": 6},
    }


class RecordTurn(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w2-runtime-"); self.conn = db.connect(self.tmp / "world.db"); schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,)); self.acct = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,)); self.group = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (self.group, "room@chatroom", "研发测试群", TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('trigger',?,'wxid_u','小A','text','@示例助手 上线前需要核对哪些回滚步骤？',?,?)", (self.group, TS_MS, TS))
        self.index = db.connect(self.tmp / "index.db"); schema_index.init(self.index)
        self._publish_template_and_record()
        self._build_index()
        # 分类准备（只在需要时开启）。
        self.class_def = {"schema_version": 1, "name": "研发交接记录类", "aliases": ["研发交接"], "definition": "研发交接与回滚核对的结构化记录",
                          "include_when": "研发发布交接、回滚步骤与值班核对", "exclude_when": "日常闲聊", "positive_examples": ["研发交接要核对什么"], "negative_examples": ["晚饭吃什么"],
                          "retrieval_terms": ["回滚步骤", "研发交接"], "match": {"kinds": ["record"], "domains": [], "categories": [], "any": ["交接"], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}

    def tearDown(self): self.index.close(); self.conn.close()

    def _publish_template_and_record(self):
        tdef = {"schema_version": 1, "name": "研发交接记录", "description": "记录研发交接与回滚核对", "fields": [
            {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"max_len": 30}},
            {"name": "release_at", "label": "发布窗口", "type": "datetime", "required": True},
            {"name": "verified", "label": "已核对", "type": "boolean", "required": True},
            {"name": "status", "label": "状态", "type": "enum", "required": True, "constraints": {"values": ["草案", "已核对", "已发布"]}},
            {"name": "rollback_note", "label": "回滚说明", "type": "text", "required": False, "constraints": {"max_len": 200}},
            {"name": "checklist", "label": "检查项", "type": "list", "required": False, "constraints": {"item_type": "text", "max_items": 4, "max_len": 30}},
        ]}
        pre = ft.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=tdef, template_id=None, expected_head=0)
        sub = ft.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=tdef, template_id=None, expected_head=0,
                                preview_token=pre["preview_token"], rationale="建立研发交接记录模板")
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(r.outcome, "success", r)
        self.tid = r.detail["template_id"]
        vals = {"owner": "张三", "release_at": "2026-12-21T10:00:00+08:00", "verified": True, "status": "已核对",
                "rollback_note": "回滚步骤逐项确认", "checklist": ["备份核对", "通知值班"]}
        res = records.submit_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=self.tid, template_version=1,
                                    title="12月20日研发交接记录", summary="交接时的注意事项与核对清单", values=vals, rationale="研发交接不能只放在原六类里", actor_id="t")
        rr = approval.approve(self.conn, res["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(rr.outcome, "success", rr)
        self.rid = rr.object_id

    def _build_index(self):
        for row in indexer.list_objects(self.conn):
            header, body = indexer.compose_object_text(row["object_type"], row)
            indexer.write_object_chunks(self.index, object_id=row["object_id"], scope_id=row["scope_id"], header=header, body=body, source_version=row["source_version"])

    def _run(self, router):
        msg = {"msg_uid": "trigger", "group_scope_id": self.group, "content": "@示例助手 上线前需要核对哪些回滚步骤？", "msg_type": "text", "ts_ms": TS_MS, "sender_wxid": "wxid_u", "sender_name": "小A"}
        deps = turnmod.TurnDeps(world=self.conn, index=self.index, cfg=cfg(), call=router, recall=lambda q: __import__("wxbot_studio.search.engine", fromlist=["run_recall"]).run_recall(q, world=self.conn, index=self.index), clock=FakeClock(), account_scope_id=self.acct)
        return turnmod.run_turn(turnmod.TurnRequest(message=msg, is_group=True, recent_uids=frozenset(), now_ms=TS_MS), deps=deps)

    def _plan(self, refs=None, queries=None, *, query="上线前要带哪些物资", subject="上线前要带哪些物资", question="需要准备什么"):
        p = {"intent": "record_lookup", "standalone_query": query, "target_types": ["record"], "filters": {}, "need_web": False, "reason_code": "record_handoff",
             "needs": [{"key": "n1", "subject": subject, "question": question, "sources": ["record"], "edition": None, "exclude_collections": [], "class_refs": refs or []}]}
        if queries is not None: p["class_catalog_queries"] = queries
        return p

    def _publish_class(self, definition):
        pre = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=definition, target_class_id=None, expected_head=0)
        sub = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=definition, target_class_id=None, expected_head=0,
                                      preview_token=pre["preview_token"], actor_id="t", rationale="测试", review={"confirmed": True, "positive_example": "研发交接核对什么", "negative_example": "今晚吃什么"})
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t"); self.assertEqual(r.outcome, "success", r)
        return r.detail["class_id"]

    def _enable(self):
        st = registry.settings_state(self.conn, self.acct, self.group)
        registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=st["epoch"])

    def test_record_can_be_indexed_and_retrieved_in_real_turn(self):
        from wxbot_studio.search import engine
        # 索引层确实把 values 展开成正文；不是只把 JSON 存进 world。
        row = self.conn.execute("SELECT * FROM records WHERE object_id=?", (self.rid,)).fetchone()
        header, body = indexer.compose_object_text("record", dict(row))
        self.assertEqual(header, "12月20日研发交接记录"); self.assertIn("回滚步骤逐项确认", body); self.assertIn("备份核对", body)
        # 真实 run_turn：普通 FTS 仅凭记录值就能召回并进入主回复输入。
        plan = self._plan(query="回滚步骤逐项确认", subject="回滚步骤逐项确认", question="如何逐项确认回滚步骤")
        router = Router([plan])
        result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.trace.notes if result.trace else None))
        self.assertGreaterEqual(result.candidates, 1)
        self.assertTrue(any("回滚步骤逐项确认" in x for x in router.reply_inputs), router.reply_inputs)
        reply_req = [r for r in router.requests if r.purpose == "reply"]
        self.assertEqual(len(reply_req), 1); self.assertFalse(hasattr(reply_req[0], "tools"))
        # 直接引擎召回也有 record 元数据，不是被当作未知类型丢弃。
        from wxbot_studio.search.plan import SearchPlan
        req = engine.RecallRequest(plan=SearchPlan.model_validate(self._plan(query="回滚步骤逐项确认")), scope_set=self.scope, group_scope_id=self.group, before_ms=TS_MS, trigger_msg_uid="trigger")
        got = engine.run_recall(req, world=self.conn, index=self.index)
        self.assertTrue(any(c.object_type == "record" and c.provenance.get("source_type") == "record" and str(c.provenance.get("parent_id")) == str(self.rid) for c in got.candidates), [(c.identity, c.object_type, c.provenance) for c in got.candidates])

    def test_record_enters_classification_catalog_auxiliary_and_evidence(self):
        cid = self._publish_class(self.class_def); self._enable()
        router = Router([self._plan(refs=[{"class_id": cid, "version": 1}])])
        result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertTrue(info["aux_used"], info); self.assertGreaterEqual(info["aux_added"], 1, info)
        ev = info["evidence"]
        self.assertTrue(any(e.get("classification_only") and e.get("classification_refs") for e in ev), ev)
        self.assertTrue(any(e.get("classification_refs", [{}])[0].get("class_id") == cid for e in ev if e.get("classification_refs")))
        # 分类辅助把 record 的字段值（回滚步骤逐项确认）带进了最终回复上下文；普通计划本身没有这些词。
        self.assertTrue(any("回滚步骤逐项确认" in x for x in router.reply_inputs), router.reply_inputs)
        self.assertGreaterEqual(result.candidates, 1)

    def test_record_class_can_be_found_by_one_bounded_catalog_continuation(self):
        # 先用贴近问题的干扰类占据初始 6 个目录位，让记录类只能靠一次目录补查出现。
        for i in range(7):
            d = copy.deepcopy(self.class_def); d["name"] = "上线前需要核对" + str(i); d["definition"] = "其他用途" + str(i)
            d["retrieval_terms"] = ["需要核对" + str(i)]; d["match"] = {"kinds": [], "domains": [], "categories": [], "any": ["完全不同的词" + str(i)], "all": [], "none": [], "include_refs": [], "exclude_ids": []}
            d["positive_examples"] = ["上线前需要核对什么"]; d["negative_examples"] = ["今晚吃什么"]
            self._publish_class(d)
        target = self._publish_class(self.class_def); self._enable()
        first = self._plan(queries=["回滚步骤"]); second = self._plan(refs=[{"class_id": target, "version": 1}])
        router = Router([first, second])
        result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        info = result.trace.notes["classification"]
        self.assertEqual(info["continuations"], 1, info); self.assertEqual(info["model_calls"], 2)
        self.assertEqual(info["status"], "auxiliary_found", info)
        self.assertIn({"class_id": target, "version": 1, "need": "n1"}, info["selected"])
        self.assertNotIn("[类 " + str(target) + " ·", router.router_seen[0])
        self.assertIn("[类 " + str(target) + " ·", router.router_seen[1])
        self.assertTrue(info["aux_used"]); self.assertGreaterEqual(info["aux_added"], 1)
        self.assertTrue(any("回滚步骤逐项确认" in x for x in router.reply_inputs), router.reply_inputs)
        self.assertTrue(any(e.get("classification_only") and e.get("classification_refs") for e in info["evidence"]))


if __name__ == "__main__":
    unittest.main()
