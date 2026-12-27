"""W1 治理 Agent 的分类只读/草案工具：工作稿可查，正式发布仍只能人工审批。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.curator import agent, classification_tools as tools
from wxbot_studio.ontology import approval, classification_registry as registry
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world
TS = "2026-12-20T00:00:00Z"


class ClassificationTools(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w1-curator-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct, self.group = self._binding("a", "wxid_a", "群", "g@chatroom")
        self.acct2, self.group2 = self._binding("b", "wxid_b", "别群", "g2@chatroom")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group); self.scope2 = resolve_scope_set(self.gid, self.acct2, self.group2)
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(1,?,'交接记录','procedure','研发','发布前交接清单')", (self.group,))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','上线交接要核对回滚步骤',1000,?)", (self.group, TS))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u2',?,'wxid_b','乙','text','别的群交接',1000,?)", (self.group2, TS))
        self.defn = {"schema_version": 1, "name": "发布交接", "aliases": [], "definition": "发布前核对交接清单", "include_when": "研发", "exclude_when": "闲聊", "positive_examples": ["上线核对什么"], "negative_examples": ["吃什么"], "retrieval_terms": ["交接", "回滚"], "match": {"kinds": ["entity"], "domains": ["研发"], "categories": [], "any": ["交接"], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}

    def tearDown(self): self.conn.close()

    def _binding(self, key, wxid, name, room):
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, TS)); a = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (a, key, wxid, name, TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, TS)); g = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (g, room, name, TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (a, g, TS))
        return int(a), int(g)

    def _publish(self):
        p = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=self.defn, target_class_id=None, expected_head=0)
        s = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=self.defn, target_class_id=None, expected_head=0, preview_token=p["preview_token"], actor_id="t", rationale="t", review={"confirmed": True, "positive_example": "上线核对什么", "negative_example": "吃什么"})
        r = approval.approve(self.conn, s["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual(r.outcome, "success"); return r.detail["class_id"]

    def test_tool_names_have_no_publish_approve_or_settings_tools(self):
        self.assertEqual(set(tools.TOOL_NAMES), {"read_classifications", "propose_classification", "suggest_classification_change"})
        self.assertFalse(any(k in n for n in tools.TOOL_NAMES for k in ("publish", "approve", "settings")))

    def test_read_only_scope_and_propose_saves_worklog_not_world(self):
        self.assertEqual(tools.call_tool(self.conn, "read_classifications", {}, scope_set=self.scope)["data"]["classes"], [])
        cid = self._publish()
        out = tools.call_tool(self.conn, "read_classifications", {"class_id": cid}, scope_set=self.scope)
        self.assertTrue(out["ok"]); self.assertEqual(out["data"]["classes"][0]["definition"]["name"], "发布交接")
        # 别的账号/群看不到这个类（同 world，范围隔离）。
        other = tools.call_tool(self.conn, "read_classifications", {"class_id": cid}, scope_set=self.scope2)
        self.assertFalse(other["ok"]); self.assertEqual(other["code"], "not_found")
        # 新类草案：只写工作库，world 的 class/proposal 数量不变。
        before = {t: self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in ("semantic_classes", "semantic_class_versions", "proposals")}
        res = tools.call_tool(self.conn, "propose_classification", {"definition": self.defn, "rationale": "建议用于发布交接核对", "evidence_msg_uids": ["u1"]}, scope_set=self.scope, run_id=None)
        self.assertTrue(res["ok"], res); draft_id = res["data"]["draft_id"]
        after = {t: self.conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in before}; self.assertEqual(before, after)
        drafts = tools.list_drafts(str(self.tmp / "world.db"), self.scope); self.assertEqual([d["draft_id"] for d in drafts], [draft_id])
        self.assertEqual(tools.list_drafts(str(self.tmp / "world.db"), self.scope2), [])
        # 修订必须带所观察版本；过时拒绝；新类不能带版本。
        bad = tools.call_tool(self.conn, "propose_classification", {"definition": self.defn, "target_class_id": cid, "rationale": "x"}, scope_set=self.scope)
        self.assertEqual(bad["code"], "invalid_arguments")
        old = tools.call_tool(self.conn, "propose_classification", {"definition": self.defn, "target_class_id": cid, "observed_version": 5, "rationale": "x"}, scope_set=self.scope)
        self.assertEqual(old["code"], "version_conflict")
        cross = tools.call_tool(self.conn, "propose_classification", {"definition": self.defn, "rationale": "x", "evidence_msg_uids": ["u2"]}, scope_set=self.scope)
        self.assertEqual(cross["code"], "evidence_missing")
        # 模型不能通过工具直接停用/恢复或发布；停用建议只保存草案。
        retire = tools.call_tool(self.conn, "suggest_classification_change", {"mode": "retire", "class_id": cid, "observed_version": 1, "rationale": "边界不清"}, scope_set=self.scope)
        self.assertTrue(retire["ok"], retire)
        self.assertEqual(registry.get_class(self.conn, cid, self.acct, self.group)["status"], "active")

    def test_agent_loop_multiturn_read_and_propose_and_trace_public_io(self):
        self._publish()
        actions = [
            {"tool": "read_classifications", "arguments": {}},
            {"tool": "propose_classification", "arguments": {"definition": {**self.defn, "name": "发布交接草案"}, "rationale": "新分类草案", "evidence_msg_uids": ["u1"]}},
            {"done": True, "summary": "已读取分类并提出草案，待管理员审核。"},
        ]
        class FakeLLM:
            def __init__(self): self.calls = 0
            def __call__(self, messages):
                a = actions[self.calls]; self.calls += 1
                return {"content": json.dumps(a, ensure_ascii=False), "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        llm = FakeLLM()
        result = agent.run(self.conn, scope_set=self.scope, group_scope_id=self.group, llm=llm, task_description="请读已发布分类并提议发布交接分类草案")
        self.assertEqual(result.status, "completed", result)
        self.assertEqual(len(result.steps), 3)
        self.assertEqual(result.steps[0]["tool_name"], "read_classifications")
        self.assertEqual(result.steps[1]["tool_name"], "propose_classification")
        self.assertTrue(result.steps[1]["ok"])
        self.assertEqual(len(tools.list_drafts(str(self.tmp / "world.db"), self.scope)), 1)
        # 草案不进入正式表；没有新建知识对象。
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_classes").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM objects").fetchone()[0], 1)
        self.assertEqual(result.proposal_ids, [])


if __name__ == "__main__":
    unittest.main()
