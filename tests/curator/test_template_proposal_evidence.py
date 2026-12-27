"""D2：模板提案证据留存、幂等、授权/原证据重验与写入回滚。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.curator import record_tools as tools
from wxbot_studio.ontology import approval, field_templates as ft
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world

TS = "2026-12-21T00:00:00Z"
U1 = "上线交接要逐项核对回滚步骤"
U2 = "发布前核对备份清单与负责人"
LONG = "长" * 205 + "尾部"
OTHER = "别群消息不能作为本群模板证据"

TEMPLATE_DEF = {
    "schema_version": 1,
    "name": "研发交接记录",
    "description": "记录发布交接",
    "fields": [
        {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"max_len": 30}},
        {"name": "verified", "label": "已核对", "type": "boolean", "required": True},
        {"name": "status", "label": "状态", "type": "enum", "required": True,
         "constraints": {"values": ["草案", "已核对"]}},
    ],
}
REVISION_DEF = copy.deepcopy(TEMPLATE_DEF)
REVISION_DEF["description"] = "记录发布交接及回滚核对"


def _binding(c, key, wxid, room):
    c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, TS))
    a = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)",
              (a, key, wxid, key, TS, TS))
    c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, TS))
    g = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",
              (g, room, room, TS, TS))
    c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)",
              (a, g, TS))
    return int(a), int(g)


class TemplateProposalEvidence(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="d2-template-evidence-")
        self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn)
        self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct, self.group = _binding(self.conn, "acct", "wx_bot", "room@chatroom")
        self.acct2, self.group2 = _binding(self.conn, "acct2", "wx_bot2", "room2@chatroom")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.scope2 = resolve_scope_set(self.gid, self.acct2, self.group2)
        self.allowed = [self.gid, self.acct, self.group, self.acct2, self.group2]
        self._add_message("u1", self.group, U1, 1000)
        self._add_message("u2", self.group, U2, 1100)
        self._add_message("long1", self.group, LONG, 1200)
        self._add_message("u_other", self.group2, OTHER, 1300)

    def tearDown(self):
        self.conn.close()

    def _add_message(self, uid, group, content, ts_ms):
        self.conn.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) "
            "VALUES(?,?,'wxid_a','甲','text',?,?,?)",
            (uid, group, content, int(ts_ms), TS),
        )

    def propose(self, definition=None, *, evidence=None, template_id=None, observed_version=None, scope=None):
        args = {"definition": copy.deepcopy(definition or TEMPLATE_DEF), "rationale": "用模板记录研发交接"}
        if evidence is not None:
            args["evidence_msg_uids"] = evidence
        if template_id is not None:
            args["template_id"] = template_id
            args["observed_version"] = observed_version
        return tools.call_tool(self.conn, "propose_field_template", args, scope_set=scope or self.scope)

    def approve(self, pid):
        return approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_type="owner",
                                actor_id="admin", note="人工核对证据后审批")

    def evidence_rows(self, pid):
        return [dict(r) for r in self.conn.execute(
            "SELECT msg_uid,evidence_role,excerpt,source_order FROM proposal_evidence "
            "WHERE proposal_id=? ORDER BY source_order,msg_uid", (int(pid),)).fetchall()]

    def count(self, table):
        return int(self.conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])

    def test_01_new_template_writes_deduped_support_evidence_in_order(self):
        out = self.propose(evidence=["u2", "long1", "u1", "u2"])
        self.assertTrue(out["ok"], out)
        pid = out["data"]["proposal_id"]
        self.assertTrue(out["data"]["created"])
        self.assertEqual(self.count("field_templates"), 0)
        expected = [
            {"msg_uid": "u2", "evidence_role": "support", "excerpt": U2[:200], "source_order": 0},
            {"msg_uid": "long1", "evidence_role": "support", "excerpt": LONG[:200], "source_order": 1},
            {"msg_uid": "u1", "evidence_role": "support", "excerpt": U1[:200], "source_order": 2},
        ]
        self.assertEqual(self.evidence_rows(pid), expected)
        payload_json, = self.conn.execute("SELECT payload_json FROM proposals WHERE id=?", (pid,)).fetchone()
        payload = json.loads(payload_json)
        binding = payload["evidence_binding"]
        self.assertEqual(set(binding), {"uids", "digest"})
        self.assertEqual(binding["uids"], ["u2", "long1", "u1"])
        self.assertEqual(len(binding["digest"]), 64)
        self.assertNotIn("长", json.dumps(binding, ensure_ascii=False))
        self.assertNotIn(LONG, payload_json)
        r = self.approve(pid)
        self.assertEqual(r.outcome, "success", r)
        self.assertEqual((r.detail["template_id"], r.detail["version"]), (1, 1))
        self.assertEqual(self.evidence_rows(pid), expected)

    def test_02_revision_template_writes_evidence_and_publishes_after_approval(self):
        first = self.propose(evidence=["u1"])
        self.assertTrue(first["ok"], first)
        pid1 = first["data"]["proposal_id"]
        r1 = self.approve(pid1)
        self.assertEqual(r1.outcome, "success", r1)
        tid = r1.detail["template_id"]
        rev = self.propose(REVISION_DEF, evidence=["u2", "u1"], template_id=tid, observed_version=1)
        self.assertTrue(rev["ok"], rev)
        pid2 = rev["data"]["proposal_id"]
        self.assertNotEqual(pid2, pid1)
        self.assertTrue(rev["data"]["created"])
        head = self.conn.execute("SELECT head_version FROM field_templates WHERE template_id=?", (tid,)).fetchone()[0]
        self.assertEqual(int(head), 1)
        self.assertEqual(self.count("field_template_versions"), 1)
        self.assertEqual(self.evidence_rows(pid2), [
            {"msg_uid": "u2", "evidence_role": "support", "excerpt": U2[:200], "source_order": 0},
            {"msg_uid": "u1", "evidence_role": "support", "excerpt": U1[:200], "source_order": 1},
        ])
        r2 = self.approve(pid2)
        self.assertEqual(r2.outcome, "success", r2)
        self.assertEqual((r2.detail["template_id"], r2.detail["version"]), (tid, 2))
        self.assertEqual(self.evidence_rows(pid2), [
            {"msg_uid": "u2", "evidence_role": "support", "excerpt": U2[:200], "source_order": 0},
            {"msg_uid": "u1", "evidence_role": "support", "excerpt": U1[:200], "source_order": 1},
        ])

    def test_03_evidence_participates_in_idempotency_for_new_and_revision(self):
        p1 = self.propose(evidence=["u1", "u2"])
        self.assertTrue(p1["ok"], p1)
        pid1 = p1["data"]["proposal_id"]
        again = self.propose(evidence=["u1", "u1", "u2"])
        self.assertTrue(again["ok"], again)
        self.assertFalse(again["data"]["created"])
        self.assertEqual(again["data"]["proposal_id"], pid1)
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(pid1)], ["u1", "u2"])
        diff = self.propose(evidence=["u1"])
        self.assertTrue(diff["ok"], diff)
        self.assertTrue(diff["data"]["created"])
        pid_diff = diff["data"]["proposal_id"]
        self.assertNotEqual(pid_diff, pid1)
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(pid_diff)], ["u1"])
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(pid1)], ["u1", "u2"])
        reordered = self.propose(evidence=["u2", "u1"])
        self.assertTrue(reordered["ok"], reordered)
        self.assertTrue(reordered["data"]["created"])
        pid_reordered = reordered["data"]["proposal_id"]
        self.assertNotIn(pid_reordered, (pid1, pid_diff))
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(pid_reordered)], ["u2", "u1"])
        retry = self.propose(evidence=["u1", "u2"])
        self.assertFalse(retry["data"]["created"])
        self.assertEqual(retry["data"]["proposal_id"], pid1)
        r = self.approve(pid1)
        self.assertEqual(r.outcome, "success", r)
        self.assertEqual(self.count("field_templates"), 1)
        tid = r.detail["template_id"]
        rev1 = self.propose(REVISION_DEF, evidence=["u1"], template_id=tid, observed_version=1)
        self.assertTrue(rev1["ok"], rev1)
        rpid1 = rev1["data"]["proposal_id"]
        rev_retry = self.propose(REVISION_DEF, evidence=["u1", "u1"], template_id=tid, observed_version=1)
        self.assertTrue(rev_retry["ok"], rev_retry)
        self.assertFalse(rev_retry["data"]["created"])
        self.assertEqual(rev_retry["data"]["proposal_id"], rpid1)
        rev2 = self.propose(REVISION_DEF, evidence=["u1", "u2"], template_id=tid, observed_version=1)
        self.assertTrue(rev2["ok"], rev2)
        self.assertTrue(rev2["data"]["created"])
        rpid2 = rev2["data"]["proposal_id"]
        self.assertNotEqual(rpid2, rpid1)
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(rpid1)], ["u1"])
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(rpid2)], ["u1", "u2"])
        r2 = self.approve(rpid2)
        self.assertEqual(r2.outcome, "success", r2)
        self.assertEqual(self.count("field_templates"), 1)

    def test_04_propose_rejects_evidence_scope_and_authorization_changes(self):
        for raw in (["u_other"], ["missing-uid"]):
            with self.subTest(evidence=raw):
                out = self.propose(evidence=raw)
                self.assertFalse(out["ok"], out)
                self.assertEqual(out["code"], "evidence_missing", out)
                self.assertEqual(self.count("proposals"), 0)
                self.assertEqual(self.count("proposal_evidence"), 0)
        auth_cases = [
            ("account_disabled",
             "UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,),
             "UPDATE accounts SET enabled=1 WHERE scope_id=?", (self.acct,)),
            ("relation_inactive",
             "UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",
             (self.acct, self.group),
             "UPDATE account_groups SET state='active' WHERE account_scope_id=? AND group_scope_id=?",
             (self.acct, self.group)),
            ("group_disabled",
             "UPDATE groups SET enabled=0 WHERE scope_id=?", (self.group,),
             "UPDATE groups SET enabled=1 WHERE scope_id=?", (self.group,)),
        ]
        for name, sql, params, restore_sql, restore_params in auth_cases:
            with self.subTest(auth=name):
                self.conn.execute(sql, params)
                try:
                    out = self.propose(evidence=["u1"])
                    self.assertFalse(out["ok"], out)
                    self.assertEqual(out["code"], "scope_denied", out)
                    self.assertEqual(self.count("proposals"), 0)
                    self.assertEqual(self.count("proposal_evidence"), 0)
                finally:
                    self.conn.execute(restore_sql, restore_params)
        ok = self.propose(evidence=["u1"])
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(self.count("proposal_evidence"), 1)

    def test_05_approval_rechecks_authorization_binding_before_publishing(self):
        out = self.propose(evidence=["u1"])
        self.assertTrue(out["ok"], out)
        pid = out["data"]["proposal_id"]
        auth_cases = [
            ("account_disabled",
             "UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,),
             "UPDATE accounts SET enabled=1 WHERE scope_id=?", (self.acct,)),
            ("relation_inactive",
             "UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",
             (self.acct, self.group),
             "UPDATE account_groups SET state='active' WHERE account_scope_id=? AND group_scope_id=?",
             (self.acct, self.group)),
            ("group_disabled",
             "UPDATE groups SET enabled=0 WHERE scope_id=?", (self.group,),
             "UPDATE groups SET enabled=1 WHERE scope_id=?", (self.group,)),
        ]
        for name, sql, params, restore_sql, restore_params in auth_cases:
            with self.subTest(auth=name):
                self.conn.execute(sql, params)
                try:
                    r = self.approve(pid)
                    self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), r)
                finally:
                    self.conn.execute(restore_sql, restore_params)
                self.assertEqual(self.count("field_templates"), 0)
                self.assertEqual(self.count("field_template_versions"), 0)
                status = self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0]
                self.assertEqual(status, "pending")
                self.assertEqual(len(self.evidence_rows(pid)), 1)
        r = self.approve(pid)
        self.assertEqual(r.outcome, "success", r)
        self.assertEqual(self.count("field_templates"), 1)
        self.assertEqual((r.detail["template_id"], r.detail["version"]), (1, 1))

    def test_06_approval_rechecks_original_evidence_before_publishing(self):
        def fresh(name, evidence=("u1", "u2")):
            definition = copy.deepcopy(TEMPLATE_DEF)
            definition["name"] = "研发交接记录-" + name
            out = self.propose(definition, evidence=list(evidence))
            self.assertTrue(out["ok"], out)
            return out["data"]["proposal_id"]

        def blocked(pid, code):
            r = self.approve(pid)
            self.assertEqual((r.outcome, r.code), ("conflict", code), r)
            self.assertEqual(self.count("field_templates"), 0)
            self.assertEqual(self.count("field_template_versions"), 0)
            status = self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0]
            self.assertEqual(status, "conflict")

        pid = fresh("missing-message")
        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            self.conn.execute("DELETE FROM messages WHERE msg_uid='u1'")
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")
        try:
            blocked(pid, "evidence_unavailable")
        finally:
            self._add_message("u1", self.group, U1, 1000)

        pid = fresh("moved-message")
        self.conn.execute("UPDATE messages SET group_scope_id=? WHERE msg_uid='u2'", (self.group2,))
        try:
            blocked(pid, "evidence_unavailable")
        finally:
            self.conn.execute("UPDATE messages SET group_scope_id=? WHERE msg_uid='u2'", (self.group,))

        pid = fresh("changed-content")
        self.conn.execute("UPDATE messages SET content='提案后被改写的原话' WHERE msg_uid='u2'")
        try:
            blocked(pid, "evidence_changed")
        finally:
            self.conn.execute("UPDATE messages SET content=? WHERE msg_uid='u2'", (U2,))

        pid = fresh("changed-tail", evidence=("long1", "u1"))
        changed_tail = LONG[:205] + "篡改尾部"
        self.assertEqual(changed_tail[:200], LONG[:200])
        self.conn.execute("UPDATE messages SET content=? WHERE msg_uid='long1'", (changed_tail,))
        try:
            blocked(pid, "evidence_changed")
        finally:
            self.conn.execute("UPDATE messages SET content=? WHERE msg_uid='long1'", (LONG,))

        pid = fresh("changed-sender", evidence=("u1", "u2"))
        self.conn.execute("UPDATE messages SET sender_wxid='wxid_changed' WHERE msg_uid='u1'")
        try:
            blocked(pid, "evidence_changed")
        finally:
            self.conn.execute("UPDATE messages SET sender_wxid='wxid_a' WHERE msg_uid='u1'")

        pid = fresh("changed-sender-name", evidence=("u1", "u2"))
        self.conn.execute("UPDATE messages SET sender_name='乙' WHERE msg_uid='u2'")
        try:
            blocked(pid, "evidence_changed")
        finally:
            self.conn.execute("UPDATE messages SET sender_name='甲' WHERE msg_uid='u2'")

        pid = fresh("changed-time", evidence=("u1", "u2"))
        self.conn.execute("UPDATE messages SET ts_ms=999999 WHERE msg_uid='u1'")
        try:
            blocked(pid, "evidence_changed")
        finally:
            self.conn.execute("UPDATE messages SET ts_ms=1000 WHERE msg_uid='u1'")

        pid = fresh("tampered-role")
        self.conn.execute("UPDATE proposal_evidence SET evidence_role='background' WHERE proposal_id=? AND msg_uid='u1'", (pid,))
        blocked(pid, "evidence_changed")

        pid = fresh("tampered-excerpt")
        self.conn.execute("UPDATE proposal_evidence SET excerpt='伪造的审核依据' WHERE proposal_id=? AND msg_uid='u2'", (pid,))
        blocked(pid, "evidence_changed")

        pid = fresh("tampered-order")
        self.conn.execute("UPDATE proposal_evidence SET source_order=9 WHERE proposal_id=? AND msg_uid='u1'", (pid,))
        blocked(pid, "evidence_changed")

        pid = fresh("rows-removed")
        self.conn.execute("DELETE FROM proposal_evidence WHERE proposal_id=?", (pid,))
        blocked(pid, "evidence_changed")

        pid = fresh("empty-evidence-injected", evidence=())
        self.assertEqual(self.evidence_rows(pid), [])
        self.conn.execute(
            "INSERT INTO proposal_evidence(proposal_id,msg_uid,evidence_role,excerpt,source_order) VALUES(?,?,?,?,?)",
            (pid, "u1", "support", U1[:200], 0),
        )
        blocked(pid, "evidence_changed")

    def _legacy_payload(self, name):
        definition = copy.deepcopy(TEMPLATE_DEF)
        definition["name"] = name
        return {
            "action": "publish_field_template",
            "account_scope_id": self.acct,
            "group_scope_id": self.group,
            "template_id": None,
            "expected_head": 0,
            "definition": definition,
            "definition_digest": ft.definition_digest(ft.normalize_definition(definition)),
            "restore_from_version": None,
            "source": {"actor": "curator"},
            "impact": {"records_total": 0},
            "review_checks": None,
        }

    def _insert_legacy(self, key, payload):
        cur = self.conn.execute(
            "INSERT INTO proposals(action_type,target_object_id,base_version,idempotency_key,payload_json,"
            "diff_json,rationale,review_status,created_at) "
            "VALUES('publish_field_template',NULL,0,?,?,'{}','旧提案','pending',?)",
            (key, json.dumps(payload, ensure_ascii=False), TS),
        )
        return int(cur.lastrowid)

    def test_07_legacy_proposals_without_evidence_binding_stay_compatible(self):
        pid = self._insert_legacy("legacy-no-evidence", self._legacy_payload("研发交接记录-历史无证据"))
        r = self.approve(pid)
        self.assertEqual(r.outcome, "success", r)
        self.assertEqual(r.detail["version"], 1)
        self.assertEqual(self.count("proposal_evidence"), 0)

        pid2 = self._insert_legacy("legacy-with-evidence", self._legacy_payload("研发交接记录-历史带证据"))
        self.conn.execute(
            "INSERT INTO proposal_evidence(proposal_id,msg_uid,evidence_role,excerpt,source_order) VALUES(?,?,?,?,?)",
            (pid2, "u1", "support", U1[:200], 0),
        )
        r2 = self.approve(pid2)
        self.assertEqual(r2.outcome, "success", r2)
        self.assertEqual(r2.detail["version"], 1)
        self.assertEqual(self.count("field_templates"), 2)

        pid3 = self._insert_legacy("legacy-bad-excerpt", self._legacy_payload("研发交接记录-历史坏证据"))
        self.conn.execute(
            "INSERT INTO proposal_evidence(proposal_id,msg_uid,evidence_role,excerpt,source_order) VALUES(?,?,?,?,?)",
            (pid3, "u1", "support", "旧的错误摘录", 0),
        )
        r3 = self.approve(pid3)
        self.assertEqual((r3.outcome, r3.code), ("conflict", "evidence_changed"), r3)
        self.assertEqual(self.count("field_templates"), 2)

    def test_08_evidence_insert_failure_rolls_back_proposal_and_can_retry(self):
        self.conn.execute(
            "CREATE TRIGGER fail_evidence_insert BEFORE INSERT ON proposal_evidence "
            "WHEN NEW.msg_uid='u2' BEGIN SELECT RAISE(ABORT, 'injected evidence failure'); END"
        )
        try:
            out = self.propose(evidence=["u1", "u2"])
            self.assertFalse(out["ok"], out)
            self.assertEqual(out["code"], "proposal_write_failed", out)
            self.assertNotIn("injected evidence failure", json.dumps(out, ensure_ascii=False))
            self.assertNotIn("ABORT", out.get("message", ""))
            self.assertEqual(self.count("proposals"), 0)
            self.assertEqual(self.count("proposal_evidence"), 0)
            self.assertEqual(self.count("field_templates"), 0)
        finally:
            self.conn.execute("DROP TRIGGER fail_evidence_insert")
        retry = self.propose(evidence=["u1", "u2"])
        self.assertTrue(retry["ok"], retry)
        self.assertTrue(retry["data"]["created"])
        pid = retry["data"]["proposal_id"]
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(pid)], ["u1", "u2"])
        self.assertEqual(self.count("proposals"), 1)
        self.assertEqual(self.count("proposal_evidence"), 2)


    def test_09_ninth_distinct_template_evidence_uid_is_rejected(self):
        for uid in ("e3", "e4", "e5", "e6", "e7", "e8"):
            self._add_message(uid, self.group, "补充消息-" + uid, 1500 + int(uid[1:]))
        uids = ["u1", "u2", "long1", "e3", "e4", "e5", "e6", "e7", "e8"]
        out = self.propose(evidence=uids)
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["code"], "invalid_arguments", out)
        self.assertEqual(self.count("proposals"), 0)
        self.assertEqual(self.count("proposal_evidence"), 0)
        eight = self.propose(evidence=uids[:8])
        self.assertTrue(eight["ok"], eight)
        self.assertTrue(eight["data"]["created"])
        pid = eight["data"]["proposal_id"]
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(pid)], uids[:8])
        retry_nine = self.propose(evidence=uids[:8] + ["e8"])
        self.assertFalse(retry_nine["ok"], retry_nine)
        self.assertEqual(retry_nine["code"], "invalid_arguments", retry_nine)
        self.assertEqual(self.count("proposals"), 1)
        r = self.approve(pid)
        self.assertEqual(r.outcome, "success", r)
        tid = r.detail["template_id"]
        values = {"owner": "张三", "verified": True, "status": "已核对"}
        rec = tools.call_tool(self.conn, "propose_record", {
            "mode": "create", "template_id": tid, "template_version": 1,
            "title": "保留旧证据上限的交接记录", "summary": "记录仍按既有行为截断",
            "values": values, "rationale": "验证其他记录既有有效行为", "evidence_msg_uids": uids,
        }, scope_set=self.scope)
        self.assertTrue(rec["ok"], rec)
        record_pid = rec["data"]["proposal_id"]
        self.assertEqual([r["msg_uid"] for r in self.evidence_rows(record_pid)], uids[:8])


if __name__ == "__main__":
    unittest.main()
