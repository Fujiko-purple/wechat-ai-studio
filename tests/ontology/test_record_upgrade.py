"""R3：同一 record 受审升级到同一模板的新有效版本。先写失败回归，再实现。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.ontology import approval, field_templates as ft, proposals, records, repo
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"


def _binding(c, key, wxid, room):
    c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, TS)); a = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (a, key, wxid, key, TS, TS))
    c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, TS)); g = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (g, room, room, TS, TS))
    c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (a, g, TS))
    return int(a), int(g)


def _v1():
    return {"schema_version": 1, "name": "研发交接记录", "description": "记录发布前的交接与回滚核对", "fields": [
        {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"min_len": 1, "max_len": 50}},
        {"name": "status", "label": "状态", "type": "enum", "required": True, "constraints": {"values": ["草案", "已核对"]}},
        {"name": "verified", "label": "已核对", "type": "boolean", "required": True},
        {"name": "rollback_note", "label": "回滚说明", "type": "text", "required": False, "constraints": {"max_len": 200}},
        {"name": "legacy", "label": "旧流程", "type": "text", "required": False, "constraints": {"max_len": 50}},
        {"name": "severity", "label": "严重度", "type": "number", "required": False, "constraints": {"min": 0, "max": 5}},
        {"name": "handover", "label": "关联词条", "type": "object_ref", "required": False, "constraints": {"kinds": ["entity"]}},
    ]}


def _v2():
    d = _v1()
    d["fields"] = [
        {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"min_len": 1, "max_len": 30}},
        {"name": "status", "label": "状态", "type": "enum", "required": True, "constraints": {"values": ["草案", "已核对", "已发布"]}},
        {"name": "verified", "label": "已核对", "type": "boolean", "required": True},
        {"name": "rollback_note", "label": "回滚说明", "type": "text", "required": False, "constraints": {"max_len": 200}},
        {"name": "approval_code", "label": "发布审批号", "type": "text", "required": True, "constraints": {"min_len": 2, "max_len": 30}},
        {"name": "severity", "label": "严重度", "type": "number", "required": False, "constraints": {"min": 0, "max": 5}},
        {"name": "handover", "label": "关联词条", "type": "object_ref", "required": False, "constraints": {"kinds": ["entity"]}},
    ]
    return d


def _v3():
    d = _v2()
    d["fields"] = copy.deepcopy(d["fields"])
    d["fields"].append({"name": "reviewer", "label": "复核人", "type": "text", "required": False, "constraints": {"max_len": 30}})
    return d


def _v4():
    d = _v3()
    d["fields"] = copy.deepcopy(d["fields"])
    d["fields"].append({"name": "ticket", "label": "工单号", "type": "text", "required": False, "constraints": {"max_len": 30}})
    return d


class RecordUpgradeFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r3-record-upgrade-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct, self.group = _binding(self.conn, "acct", "wx_bot", "room@chatroom")
        self.acct2, self.group2 = _binding(self.conn, "acct2", "wx_bot2", "room2@chatroom")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.scope2 = resolve_scope_set(self.gid, self.acct2, self.group2)
        self.allowed = [self.gid, self.acct, self.group]
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(1,?,'研发交接记录','procedure','研发','发布前逐项核对交接清单')", (self.group,))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(2,'entity',?,'active',1,?,?)", (self.group2, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(2,?,'外群词条','procedure','研发','不可见')", (self.group2,))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','上线交接要逐项核对回滚步骤',1000,?)", (self.group, TS))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u2',?,'wxid_b','乙','text','外群私有原话',1000,?)", (self.group2, TS))

    def tearDown(self):
        self.conn.close()

    def _publish(self, definition, *, template_id=None, head=0):
        pre = ft.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                     definition=definition, template_id=template_id, expected_head=head)
        sub = ft.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                definition=definition, template_id=template_id, expected_head=head,
                                preview_token=pre["preview_token"], actor_id="t", rationale="模板新版本")
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual(r.outcome, "success", (r, sub))
        return r.detail["template_id"], r.detail["version"]

    def _values1(self, **over):
        base = {"owner": "张三", "status": "已核对", "verified": True, "rollback_note": "回滚步骤逐项确认",
                "legacy": "旧流程内容", "severity": 3, "handover": 1}
        base.update(over); return base

    def _values2(self, **over):
        base = {"owner": "李四", "status": "已发布", "verified": True, "rollback_note": "回滚步骤逐项确认",
                "approval_code": "REL-001", "severity": 4, "handover": 1}
        base.update(over); return base

    def _create(self, tid, ver, values, *, title="旧交接记录", summary="旧摘要", evidence=None):
        res = records.submit_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                    template_id=tid, template_version=ver, title=title, summary=summary, values=values,
                                    rationale="录入交接记录", evidence_msg_uids=["u1"] if evidence is None else evidence, actor_id="t")
        r = approval.approve(self.conn, res["proposal_id"], allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual(r.outcome, "success", r)
        return int(r.object_id)

    def _preview(self, rid, expected, target, values, *, title="新交接记录", summary="新摘要", evidence=None, **kw):
        return records.preview_upgrade(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                       record_id=rid, expected_version=expected, target_template_version=target,
                                       title=title, summary=summary, values=values,
                                       evidence_msg_uids=["u1"] if evidence is None else evidence, **kw)

    def _submit(self, rid, expected, target, values, *, title="新交接记录", summary="新摘要", evidence=None, checksum=None, **kw):
        args = dict(account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=expected,
                    target_template_version=target, title=title, summary=summary, values=values,
                    evidence_msg_uids=["u1"] if evidence is None else evidence,
                    rationale="模板升级补审批号", actor_id="t")
        args.update(kw)
        if checksum is not None: args["preview_checksum"] = checksum
        return records.submit_upgrade(self.conn, self.scope, **args)

    def assertCode(self, code, fn, status=None):
        with self.assertRaises(records.RecordError) as ctx:
            fn()
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        if status is not None: self.assertEqual(ctx.exception.status, status)
        return ctx.exception


class RecordTemplateUpgrade(RecordUpgradeFixture):
    def test_preview_binds_versions_and_shows_diff_validation_sources_checksum(self):
        tid, ver = self._publish(_v1()); self.assertEqual((tid, ver), (1, 1))
        rid = self._create(tid, 1, self._values1())
        # 原记录已有来源：升级预览必须显式列出，且批准后不删除。
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) VALUES(?,?,?,?,?)", (rid, "u1", "evidence", 0, TS))
        # 越过作用域的历史/坏来源：预览只能计数并屏蔽正文，不能把别群原文带进当前群描述。
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) VALUES(?,?,?,?,?)", (rid, "u2", "evidence", 1, TS))
        tid2, ver2 = self._publish(_v2(), template_id=tid, head=1); self.assertEqual((tid2, ver2), (tid, 2))
        # 未升级前旧记录仍按 v1 解释，不被模板改版静默迁移。
        before = records.describe_record(self.conn, rid)
        self.assertEqual((before["record"]["template_version"], before["template"]["version"], before["values"]["legacy"]), (1, 1, "旧流程内容"))
        # 普通 preview/submit 仍不能带模板列或升级绑定。
        self.assertCode("unknown_record_field", lambda: records.preview_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=1, fields={"template_version": 2}))
        self.assertCode("unknown_record_field", lambda: records.preview_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=1, fields={"title": "x", "record_upgrade": {"template_id": tid, "to_template_version": 2}}))
        self.assertCode("unknown_record_field", lambda: records.submit_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=1, fields={"template_id": tid, "template_version": 2}, rationale="绕过"))
        with self.assertRaises(proposals.ProposalError) as pctx:
            proposals.create(self.conn, action_type="update_object", target_object_id=rid, base_version=1,
                             payload={"fields": {"template_version": 2, "title": "绕过"}}, rationale="绕过", evidence_msg_uids=["u1"], idempotency_key="bypass-template")
        self.assertEqual(pctx.exception.code, "unknown_record_field")
        # 完整且当前有效的 record_upgrade 绑定也不能经普通 proposals.create 绕过受控预览送审。
        full_binding = {"record_id": rid, "account_scope_id": self.acct, "group_scope_id": self.group,
                        "template_id": tid, "from_template_version": 1, "to_template_version": 2}
        bypass_fields = {"title": "未预览绕过", "summary": "绕过预览", "values": self._values2(),
                         "record_upgrade": full_binding}
        self.assertCode("unknown_record_field", lambda: records.normalize_update_fields(self.conn, rid, bypass_fields))
        with self.assertRaises(proposals.ProposalError) as pctx_full:
            proposals.create(self.conn, action_type="update_object", target_object_id=rid, base_version=1,
                             payload={"fields": bypass_fields}, rationale="绕过预览的完整绑定",
                             evidence_msg_uids=["u1"], idempotency_key="bypass-full-upgrade")
        self.assertEqual(pctx_full.exception.code, "unknown_record_field")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals WHERE idempotency_key='bypass-full-upgrade'").fetchone()[0], 0)
        with self.assertRaises(ValueError):
            repo.update_object(self.conn, rid, 1, {"template_version": 2})
        with self.assertRaises(ValueError):
            repo.update_object(self.conn, rid, 1, {"record_upgrade": {"template_id": tid, "from_template_version": 1, "to_template_version": 2}, "title": "x", "summary": "", "values": self._values2()})
        # 不合法目标：过期记录版本、当前版本、非 head、缺必填、旧字段残留、越权/不存在来源。
        self.assertCode("version_conflict", lambda: self._preview(rid, 9, 2, self._values2()), 409)
        self.assertCode("template_version_current", lambda: self._preview(rid, 1, 1, self._values1()), 409)
        self.assertCode("template_version_stale", lambda: self._preview(rid, 1, 3, self._values2()), 409)
        bad = self._values2(); bad.pop("approval_code")
        self.assertCode("missing_required_value", lambda: self._preview(rid, 1, 2, bad), 422)
        self.assertCode("unknown_value_field", lambda: self._preview(rid, 1, 2, dict(self._values2(), legacy="旧字段")), 422)
        self.assertCode("evidence_missing", lambda: self._preview(rid, 1, 2, self._values2(), evidence=["missing-uid"]), 422)
        self.assertCode("evidence_scope_denied", lambda: self._preview(rid, 1, 2, self._values2(), evidence=["u2"]), 403)
        # 预览通过：完整绑定、显式差异、校验结果、来源、校验和。
        pre = self._preview(rid, 1, 2, self._values2())
        self.assertTrue(pre["ok"]); self.assertEqual(pre["action"], "record_upgrade"); self.assertEqual(pre["record_action"], "upgrade")
        self.assertEqual((pre["record_id"], pre["account_scope_id"], pre["group_scope_id"]), (rid, self.acct, self.group))
        self.assertEqual((pre["expected_version"], pre["to_version"]), (1, 2))
        self.assertEqual(pre["binding"], {"record_id": rid, "account_scope_id": self.acct, "group_scope_id": self.group,
                                          "template_id": tid, "from_template_version": 1, "to_template_version": 2})
        self.assertEqual((pre["template"]["template_id"], pre["template"]["from_version"], pre["template"]["to_version"], pre["template"]["status"], pre["template"]["target_is_head"]), (tid, 1, 2, "active", True))
        self.assertEqual(pre["fields"], {"title": "新交接记录", "summary": "新摘要", "values": self._values2()})
        changes = {c["field"]: c for c in pre["changes"]}
        self.assertEqual((changes["template_version"]["from"], changes["template_version"]["to"], changes["template_version"]["status"]), (1, 2, "changed"))
        self.assertEqual((changes["values.approval_code"]["from"], changes["values.approval_code"]["to"], changes["values.approval_code"]["status"]), (None, "REL-001", "added"))
        self.assertEqual((changes["values.legacy"]["from"], changes["values.legacy"]["to"], changes["values.legacy"]["status"]), ("旧流程内容", None, "removed"))
        self.assertEqual((changes["values.owner"]["from"], changes["values.owner"]["to"], changes["values.owner"]["status"]), ("张三", "李四", "changed"))
        self.assertNotIn("values.verified", changes); self.assertNotIn("values.rollback_note", changes)
        self.assertIn("values.severity", changes); self.assertIn("title", changes); self.assertIn("summary", changes)
        value_status = {c["field"]: c["status"] for c in pre["value_changes"]}
        self.assertEqual(value_status["approval_code"], "added"); self.assertEqual(value_status["legacy"], "removed"); self.assertEqual(value_status["verified"], "unchanged")
        tc = pre["template_changes"]
        self.assertIn("approval_code", tc["added_fields"]); self.assertEqual(tc["removed_fields"], ["legacy"])
        self.assertEqual(set(tc["changed_fields"]), {"owner", "status"})
        self.assertTrue(pre["validation"]["ok"]); self.assertEqual(pre["validation"]["target_fields"], [f["name"] for f in _v2()["fields"]])
        self.assertTrue(pre["preview_checksum"] and len(pre["preview_checksum"]) == 64)
        self.assertEqual(pre["preview_token"], pre["preview_checksum"])
        self.assertTrue(any(s["msg_uid"] == "u1" and s["source_role"] == "evidence" for s in pre["sources"]["existing"]))
        self.assertFalse(any(s["msg_uid"] == "u2" for s in pre["sources"]["existing"]))
        self.assertEqual(pre["sources"]["restricted_existing"], 1)
        self.assertNotIn("外群私有原话", json.dumps(pre, ensure_ascii=False))
        self.assertTrue(any("其他范围" in w for w in pre["warnings"]))
        self.assertEqual([s["msg_uid"] for s in pre["sources"]["provided"]], ["u1"])
        self.assertIn("上线交接要逐项核对回滚步骤", pre["sources"]["provided"][0]["excerpt"])
        self.assertTrue(any("旧字段" in w or "移出" in w or "legacy" in w for w in pre["warnings"]))
        # 校验和绑定当前输入与状态：缺/错/内容变更均拒绝且不写提案。
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals WHERE action_type='update_object'").fetchone()[0], 0)
        self.assertCode("preview_required", lambda: self._submit(rid, 1, 2, self._values2()), 409)
        self.assertCode("preview_stale", lambda: self._submit(rid, 1, 2, self._values2(), checksum="0" * 64), 409)
        self.assertCode("preview_stale", lambda: self._submit(rid, 1, 2, self._values2(owner="王五"), checksum=pre["preview_checksum"]), 409)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals WHERE action_type='update_object'").fetchone()[0], 0)
        # 送审：pending update_object，批准前不动记录；同输入幂等。
        # 客户端提交的 actor 不可信：送审时伪造的提交人不进入提案/审计，审计只认服务端 approve 的审核人。
        sub = self._submit(rid, 1, 2, self._values2(), checksum=pre["preview_checksum"], actor_id="伪造提交人")
        self.assertTrue(sub["ok"]); self.assertTrue(sub["created"]); self.assertEqual(sub["review_status"], "pending")
        self.assertEqual((sub["kind"], sub["record_action"]), ("record", "upgrade"))
        self.assertEqual(sub["preview"]["preview_checksum"], pre["preview_checksum"])
        pid = int(sub["proposal_id"])
        again = self._submit(rid, 1, 2, self._values2(), checksum=pre["preview_checksum"])
        self.assertFalse(again["created"]); self.assertEqual(again["proposal_id"], pid)
        prop = proposals.get(self.conn, pid)
        self.assertEqual((prop["action_type"], prop["target_object_id"], prop["base_version"], prop["review_status"]), ("update_object", rid, 1, "pending"))
        self.assertEqual(prop["payload"]["fields"]["record_upgrade"], pre["binding"])
        self.assertEqual([e["msg_uid"] for e in proposals.evidence_of(self.conn, pid)], ["u1"])
        mid = records.describe_record(self.conn, rid)
        self.assertEqual((mid["object"]["version"], mid["record"]["template_version"], mid["values"]["legacy"]), (1, 1, "旧流程内容"))
        # 审批落地：版本+1、绑定切到 v2、写审计/outbox、旧模板版本与来源保留。
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual(r.outcome, "success", r); self.assertEqual((r.object_id, r.to_version), (rid, 2))
        self.assertEqual(r.detail["record_upgrade"]["to_template_version"], 2)
        self.assertEqual(approval.approve(self.conn, pid, allowed_scope_ids=self.allowed).code, "not_pending")
        after = records.describe_record(self.conn, rid)
        self.assertEqual((after["object"]["version"], after["record"]["template_version"], after["template"]["version"], after["template"]["is_current"], after["read_only"]), (2, 2, 2, True, False))
        self.assertEqual(after["values"], self._values2()); self.assertEqual(after["record"]["title"], "新交接记录"); self.assertEqual(after["record"]["summary"], "新摘要")
        row = self.conn.execute("SELECT template_id,template_version,title,summary,values_json FROM records WHERE object_id=?", (rid,)).fetchone()
        self.assertEqual((row["template_id"], row["template_version"], row["title"], row["summary"], json.loads(row["values_json"])), (tid, 2, "新交接记录", "新摘要", self._values2()))
        # 旧模板版本保持不可变可查；旧记录解释未被篡改；已有来源保留。
        hist = ft.history(self.conn, tid, self.acct, self.group)["history"]
        self.assertEqual([h["version"] for h in hist], [2, 1]); self.assertEqual([f["name"] for f in hist[1]["definition"]["fields"]], [f["name"] for f in _v1()["fields"]])
        self.assertEqual(self.conn.execute("SELECT COUNT(*),MIN(source_role) FROM object_sources WHERE object_id=? AND msg_uid='u1'", (rid,)).fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM object_sources WHERE object_id=? AND msg_uid='u2'", (rid,)).fetchone()[0], 1)
        audit_rows = self.conn.execute("SELECT action,from_version,to_version,proposal_id,actor_id,before_json,after_json FROM audit_logs WHERE target_object_id=? ORDER BY id", (rid,)).fetchall()
        self.assertEqual([(a["action"], a["from_version"], a["to_version"]) for a in audit_rows], [("create_object", None, 1), ("update_object", 1, 2)])
        last = audit_rows[-1]; self.assertEqual((last["proposal_id"], last["actor_id"]), (pid, "t"))
        self.assertEqual(self.conn.execute("SELECT reviewed_by FROM proposals WHERE id=?", (pid,)).fetchone()[0], "t")
        bsnap = json.loads(last["before_json"]); asnap = json.loads(last["after_json"])
        self.assertEqual((bsnap["fields"]["template_version"], bsnap["fields"]["values"]["owner"], bsnap["fields"]["values"]["legacy"]), (1, "张三", "旧流程内容"))
        self.assertEqual((asnap["fields"]["template_version"], asnap["fields"]["values"]["owner"], asnap["fields"]["values"]["approval_code"]), (2, "李四", "REL-001"))
        self.assertEqual(asnap["changes"]["record_upgrade"], pre["binding"])
        outbox = self.conn.execute("SELECT event_type,aggregate_version FROM outbox_events WHERE aggregate_type='object' AND aggregate_id=? ORDER BY rowid", (str(rid),)).fetchall()
        self.assertEqual([(o["event_type"], o["aggregate_version"]) for o in outbox], [("upsert", 1), ("upsert", 2)])

    def test_unpermitted_or_inactive_approver_cannot_mark_stale_conflict(self):
        """权限/活动授权必须在任何 conflict 标记之前核验；失败不改提案状态/审核人/对象。"""
        tid, _ = self._publish(_v1())
        rid = self._create(tid, 1, self._values1())
        self._publish(_v2(), template_id=tid, head=1)
        p2 = self._preview(rid, 1, 2, self._values2())
        pending = self._submit(rid, 1, 2, self._values2(), checksum=p2["preview_checksum"])["proposal_id"]
        self._publish(_v3(), template_id=tid, head=2)  # 目标 v2 已过期：head v3
        audit_before = self.conn.execute("SELECT COUNT(*) FROM audit_logs WHERE target_object_id=?", (rid,)).fetchone()[0]
        def still_pending():
            row = self.conn.execute("SELECT review_status,reviewed_by,reviewed_at,review_note FROM proposals WHERE id=?", (pending,)).fetchone()
            self.assertEqual((row["review_status"], row["reviewed_by"], row["reviewed_at"], row["review_note"]), ("pending", "", None, ""))
            cur = records.describe_record(self.conn, rid)
            self.assertEqual((cur["object"]["version"], cur["record"]["template_version"]), (1, 1))
            self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs WHERE target_object_id=?", (rid,)).fetchone()[0], audit_before)
        # 只有群、只有别的账号群、或 allowed_scope_ids=None? None 是本机管理员全量，不属于无权；
        # 这里用缺账号/缺群的显式列表证明权限先于 conflict。
        for scopes in ([self.group], [self.gid, self.group], [self.gid, self.acct2, self.group2], []):
            r = approval.approve(self.conn, pending, allowed_scope_ids=scopes, actor_type="admin", actor_id="attacker", note="越权尝试")
            self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), (scopes, r))
            still_pending()
        # 账号停用 / 群停用 / 账号群关系非 active：即使传入完整 scope 列表也先失败且不改状态。
        self.conn.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,))
        r = approval.approve(self.conn, pending, allowed_scope_ids=self.allowed, actor_type="owner", actor_id="attacker")
        self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), r); still_pending()
        self.conn.execute("UPDATE accounts SET enabled=1 WHERE scope_id=?", (self.acct,))
        self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
        r = approval.approve(self.conn, pending, allowed_scope_ids=self.allowed, actor_type="owner", actor_id="attacker")
        self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), r); still_pending()
        self.conn.execute("UPDATE account_groups SET state='active' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
        self.conn.execute("UPDATE groups SET enabled=0 WHERE scope_id=?", (self.group,))
        r = approval.approve(self.conn, pending, allowed_scope_ids=self.allowed, actor_type="owner", actor_id="attacker")
        self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), r); still_pending()
        self.conn.execute("UPDATE groups SET enabled=1 WHERE scope_id=?", (self.group,))
        # 有真实权限的审核人批准过期目标：此时才标 conflict，并保留真实审核人。
        r = approval.approve(self.conn, pending, allowed_scope_ids=self.allowed, actor_type="owner", actor_id="reviewer-real", note="复核发现模板已更新")
        self.assertEqual((r.outcome, r.code), ("conflict", "template_version_conflict"), r)
        row = self.conn.execute("SELECT review_status,reviewed_by,reviewed_at,review_note FROM proposals WHERE id=?", (pending,)).fetchone()
        self.assertEqual(row["review_status"], "conflict"); self.assertEqual(row["reviewed_by"], "reviewer-real")
        self.assertTrue(row["reviewed_at"]); self.assertIn("模板", row["review_note"])
        cur = records.describe_record(self.conn, rid)
        self.assertEqual((cur["object"]["version"], cur["record"]["template_version"], cur["values"]["legacy"]), (1, 1, "旧流程内容"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs WHERE target_object_id=?", (rid,)).fetchone()[0], audit_before)

    def test_conflicts_on_template_change_retire_restore_and_history_compat(self):
        tid, _ = self._publish(_v1())
        rid, rid_old = self._create(tid, 1, self._values1()), self._create(tid, 1, self._values1(), title="待升级旧记录")
        self._publish(_v2(), template_id=tid, head=1)
        p2 = self._preview(rid, 1, 2, self._values2()); s2 = self._submit(rid, 1, 2, self._values2(), checksum=p2["preview_checksum"]); pid = s2["proposal_id"]
        # 批准前模板又发 v3：审批必须重验目标版本，标 conflict 且不写任何记录/审计。
        self._publish(_v3(), template_id=tid, head=2)
        audit_before = self.conn.execute("SELECT COUNT(*) FROM audit_logs WHERE target_object_id=?", (rid,)).fetchone()[0]
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual((r.outcome, r.code), ("conflict", "template_version_conflict"), r)
        self.assertEqual((r.detail.get("expected_template_version"), r.detail.get("current_template_head")), (2, 3))
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0], "conflict")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM audit_logs WHERE target_object_id=?", (rid,)).fetchone()[0], audit_before)
        cur = records.describe_record(self.conn, rid)
        self.assertEqual((cur["object"]["version"], cur["record"]["template_version"], cur["values"]["legacy"]), (1, 1, "旧流程内容"))
        self.assertEqual(self.conn.execute("SELECT aggregate_version FROM outbox_events WHERE aggregate_id=? ORDER BY rowid DESC LIMIT 1", (str(rid),)).fetchone()[0], 1)
        # 重新按 head v3 预览/送审/批准可成功，v2 仍为不可变历史。
        v3vals = dict(self._values2(), reviewer="复核甲")
        p3 = self._preview(rid, 1, 3, v3vals); s3 = self._submit(rid, 1, 3, v3vals, checksum=p3["preview_checksum"])
        r3 = approval.approve(self.conn, s3["proposal_id"], allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual(r3.outcome, "success", r3); self.assertEqual(r3.to_version, 2)
        self.assertEqual(records.describe_record(self.conn, rid)["record"]["template_version"], 3)
        # 停用：target=head 的停用版本不能升级；旧 head 也不是合法目标。
        rp = ft.retire_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, expected_head=3)
        rs = ft.submit_retire(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, expected_head=3, preview_token=rp["preview_token"], rationale="停用")
        self.assertEqual(approval.approve(self.conn, rs["proposal_id"], allowed_scope_ids=self.allowed).outcome, "success")
        self.assertCode("template_retired", lambda: self._preview(rid_old, 1, 4, self._values2()), 409)
        self.assertCode("template_version_stale", lambda: self._preview(rid_old, 1, 2, self._values2()), 409)
        # 回退到旧定义会发新的 active 版本 v5；旧记录可受审升级到该新有效版本，旧 v2 定义仍原样保留。
        rvp = ft.restore_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, source_version=1, expected_head=4)
        rvs = ft.submit_restore(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, source_version=1, expected_head=4, preview_token=rvp["preview_token"], rationale="回退定义")
        rva = approval.approve(self.conn, rvs["proposal_id"], allowed_scope_ids=self.allowed); self.assertEqual(rva.outcome, "success", rva)
        self.assertEqual(rva.detail["version"], 5)
        v1vals = self._values1(owner="王五")
        p5 = self._preview(rid_old, 1, 5, v1vals); self.assertEqual((p5["template"]["from_version"], p5["template"]["to_version"]), (1, 5))
        s5 = self._submit(rid_old, 1, 5, v1vals, checksum=p5["preview_checksum"])
        r5 = approval.approve(self.conn, s5["proposal_id"], allowed_scope_ids=self.allowed, actor_id="t"); self.assertEqual(r5.outcome, "success", r5)
        final = records.describe_record(self.conn, rid_old)
        self.assertEqual((final["object"]["version"], final["record"]["template_version"], final["template"]["version"], final["values"]["legacy"]), (2, 5, 5, "旧流程内容"))
        hist = ft.history(self.conn, tid, self.acct, self.group)["history"]
        self.assertEqual([h["version"] for h in hist], [5, 4, 3, 2, 1])
        self.assertEqual([f["name"] for f in hist[3]["definition"]["fields"]], [f["name"] for f in _v2()["fields"]])
        # 归档记录不能升级；原只读保护保持。
        ap = records.submit_archive(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=2, rationale="归档")
        self.assertEqual(approval.approve(self.conn, ap["proposal_id"], allowed_scope_ids=self.allowed).outcome, "success")
        self.assertCode("object_archived", lambda: self._preview(rid, 3, 5, v1vals), 409)

    def test_approval_rechecks_permissions_and_record_version_and_tampering(self):
        tid, _ = self._publish(_v1())
        rid = self._create(tid, 1, self._values1())
        self._publish(_v2(), template_id=tid, head=1)
        # ── 篡改提案 payload：审批必须重验绑定身份、值；失败不写对象，恢复后仍可批准。
        p2 = self._preview(rid, 1, 2, self._values2()); s2 = self._submit(rid, 1, 2, self._values2(), checksum=p2["preview_checksum"]); pid = s2["proposal_id"]
        original = self.conn.execute("SELECT payload_json FROM proposals WHERE id=?", (pid,)).fetchone()[0]
        def tamper(fn):
            payload = json.loads(original); fn(payload)
            self.conn.execute("UPDATE proposals SET payload_json=? WHERE id=?", (json.dumps(payload, ensure_ascii=False), pid))
        def wrong_account(pl): pl["fields"]["record_upgrade"]["account_scope_id"] = self.acct2
        tamper(wrong_account)
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual((r.outcome, r.code), ("failed", "payload_action_mismatch"), r)
        self.assertEqual(records.describe_record(self.conn, rid)["record"]["template_version"], 1)
        def wrong_record(pl): pl["fields"]["record_upgrade"]["record_id"] = rid + 100
        self.conn.execute("UPDATE proposals SET payload_json=? WHERE id=?", (original, pid)); tamper(wrong_record)
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual((r.outcome, r.code), ("failed", "payload_action_mismatch"), r)
        def drop_required(pl): pl["fields"]["values"].pop("approval_code")
        self.conn.execute("UPDATE proposals SET payload_json=? WHERE id=?", (original, pid)); tamper(drop_required)
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual((r.outcome, r.code), ("failed", "missing_required_value"), r)
        self.assertEqual(records.describe_record(self.conn, rid)["object"]["version"], 1)
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0], "pending")
        self.conn.execute("UPDATE proposals SET payload_json=? WHERE id=?", (original, pid))
        # ── 权限：allowed_scope_ids 必须同时包含群与账号；账号停用或授权关系非 active 都要拒绝。
        r = approval.approve(self.conn, pid, allowed_scope_ids=[self.group], actor_id="t")
        self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), r)
        self.conn.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,))
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), r)
        self.conn.execute("UPDATE accounts SET enabled=1 WHERE scope_id=?", (self.acct,))
        self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), r)
        self.assertEqual(records.describe_record(self.conn, rid)["record"]["template_version"], 1)
        self.assertTrue(self.conn.execute("SELECT 1 FROM accounts WHERE scope_id=? AND enabled=1", (self.acct,)).fetchone())
        self.conn.execute("UPDATE groups SET enabled=0 WHERE scope_id=?", (self.group,))
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual((r.outcome, r.code), ("failed", "scope_denied"), r)
        self.conn.execute("UPDATE groups SET enabled=1 WHERE scope_id=?", (self.group,))
        self.conn.execute("UPDATE account_groups SET state='active' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
        self.assertEqual(records.describe_record(self.conn, rid)["object"]["version"], 1)
        # 恢复权限后批准成功。
        r = approval.approve(self.conn, pid, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual(r.outcome, "success", r); self.assertEqual(r.to_version, 2)
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,created_at) VALUES(?,?,?,?,?)", (rid, "u1", "evidence", 0, TS))
        # ── 发布 v3 后，先按 v3 送审升级，再用普通受审更新推进对象版本；升级审批必须 conflict。
        self._publish(_v3(), template_id=tid, head=2)
        v3vals = dict(self._values2(owner="李四", severity=4), reviewer="复核甲")
        p3 = self._preview(rid, 2, 3, v3vals); s3 = self._submit(rid, 2, 3, v3vals, checksum=p3["preview_checksum"]); pid3 = s3["proposal_id"]
        up = records.submit_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=2, fields={"title": "普通更新已落地"}, rationale="普通更新", evidence_msg_uids=["u1"])
        ur = approval.approve(self.conn, up["proposal_id"], allowed_scope_ids=self.allowed, actor_id="t"); self.assertEqual(ur.outcome, "success", ur)
        rc = approval.approve(self.conn, pid3, allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual((rc.outcome, rc.code), ("conflict", "version_conflict"), rc)
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid3,)).fetchone()[0], "conflict")
        mid = records.describe_record(self.conn, rid)
        self.assertEqual((mid["object"]["version"], mid["record"]["template_version"], mid["record"]["title"], mid["values"]["approval_code"]), (3, 2, "普通更新已落地", "REL-001"))
        # 以当前 v3 重新预览（expected_version=3）后升级成功；旧字段值仍可从审计 before 快照追溯。
        p3b = self._preview(rid, 3, 3, v3vals); s3b = self._submit(rid, 3, 3, v3vals, checksum=p3b["preview_checksum"])
        r3 = approval.approve(self.conn, s3b["proposal_id"], allowed_scope_ids=self.allowed, actor_id="t"); self.assertEqual(r3.outcome, "success", r3); self.assertEqual(r3.to_version, 4)
        done = records.describe_record(self.conn, rid)
        self.assertEqual((done["object"]["version"], done["record"]["template_version"], done["values"]["reviewer"], done["values"]["approval_code"]), (4, 3, "复核甲", "REL-001"))
        audits = self.conn.execute("SELECT action,from_version,to_version FROM audit_logs WHERE target_object_id=? ORDER BY id", (rid,)).fetchall()
        self.assertEqual([tuple(a) for a in audits], [("create_object", None, 1), ("update_object", 1, 2), ("update_object", 2, 3), ("update_object", 3, 4)])
        last_before = json.loads(self.conn.execute("SELECT before_json FROM audit_logs WHERE target_object_id=? ORDER BY id DESC LIMIT 1", (rid,)).fetchone()[0])
        self.assertEqual((last_before["fields"]["template_version"], last_before["fields"]["title"]), (2, "普通更新已落地"))


    def test_preview_checksum_binds_base_version_and_impact_diff(self):
        """旧预览不能借 new expected_version 或旧影响差异复用；checksum 绑定基线版本与当前旧状态。"""
        tid, _ = self._publish(_v1())
        rid_v = self._create(tid, 1, self._values1(), title="版本记录")
        rid_d = self._create(tid, 1, self._values1(), title="差异记录")
        self._publish(_v2(), template_id=tid, head=1)
        pv = self._preview(rid_v, 1, 2, self._values2())
        # 场景一：普通受审编辑（即使新标题与旧标题相同）推进对象版本 v1→v2，模板不变。
        upd = records.submit_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                    record_id=rid_v, expected_version=1, fields={"title": "版本记录"},
                                    rationale="普通编辑推进版本", evidence_msg_uids=["u1"])
        ur = approval.approve(self.conn, upd["proposal_id"], allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual(ur.outcome, "success", ur)
        mid = records.describe_record(self.conn, rid_v)
        self.assertEqual((mid["object"]["version"], mid["record"]["template_version"], mid["record"]["title"]), (2, 1, "版本记录"))
        total_before = self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
        # 旧 checksum + expected_version=2 + 原目标完整字段：必须拒绝为旧预览，且不写提案。
        self.assertCode("preview_stale", lambda: self._submit(rid_v, 2, 2, self._values2(), checksum=pv["preview_checksum"]), 409)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], total_before)
        fresh = self._preview(rid_v, 2, 2, self._values2())
        self.assertNotEqual(fresh["preview_checksum"], pv["preview_checksum"])
        sub = self._submit(rid_v, 2, 2, self._values2(), checksum=fresh["preview_checksum"])
        self.assertTrue(sub["created"]); self.assertEqual(sub["preview"]["expected_version"], 2)
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=self.allowed, actor_id="t")
        self.assertEqual(r.outcome, "success", r)
        done = records.describe_record(self.conn, rid_v)
        self.assertEqual((done["object"]["version"], done["record"]["template_version"]), (3, 2))
        # 场景二：对象版本没变但旧记录正文（影响差异的 before 状态）被改，旧 checksum 同样失效。
        pd = self._preview(rid_d, 1, 2, self._values2())
        self.conn.execute("UPDATE records SET title=? WHERE object_id=?", ("被外部改过的旧标题", rid_d))
        self.assertEqual(records.describe_record(self.conn, rid_d)["object"]["version"], 1)
        total_before = self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
        self.assertCode("preview_stale", lambda: self._submit(rid_d, 1, 2, self._values2(), checksum=pd["preview_checksum"]), 409)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], total_before)
        fresh_d = self._preview(rid_d, 1, 2, self._values2())
        self.assertNotEqual(fresh_d["preview_checksum"], pd["preview_checksum"])
        self.assertTrue(self._submit(rid_d, 1, 2, self._values2(), checksum=fresh_d["preview_checksum"])["created"])

    def test_changed_evidence_gets_distinct_proposal_not_old_one(self):
        """换证据并重新预览后送相同目标，必须新提案/显式冲突，不能返回旧证据提案冒充已收新证据。"""
        tid, _ = self._publish(_v1())
        rid = self._create(tid, 1, self._values1())
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u3',?,'wxid_c','丙','text','补充交接证据乙',1000,?)", (self.group, TS))
        self._publish(_v2(), template_id=tid, head=1)
        p1 = self._preview(rid, 1, 2, self._values2(), evidence=["u1"])
        s1 = self._submit(rid, 1, 2, self._values2(), evidence=["u1"], checksum=p1["preview_checksum"])
        pid1 = s1["proposal_id"]; self.assertTrue(s1["created"])
        self.assertEqual([e["msg_uid"] for e in proposals.evidence_of(self.conn, pid1)], ["u1"])
        p2 = self._preview(rid, 1, 2, self._values2(), evidence=["u1", "u3"])
        self.assertNotEqual(p2["preview_checksum"], p1["preview_checksum"])
        # 新证据配旧 checksum 依旧拒收；重预览后的新 checksum + 新证据不能命中旧提案。
        self.assertCode("preview_stale", lambda: self._submit(rid, 1, 2, self._values2(), evidence=["u1", "u3"], checksum=p1["preview_checksum"]), 409)
        s2 = self._submit(rid, 1, 2, self._values2(), evidence=["u1", "u3"], checksum=p2["preview_checksum"])
        self.assertTrue(s2["created"]); pid2 = s2["proposal_id"]; self.assertNotEqual(pid2, pid1)
        self.assertEqual([e["msg_uid"] for e in proposals.evidence_of(self.conn, pid2)], ["u1", "u3"])
        self.assertEqual([e["msg_uid"] for e in proposals.evidence_of(self.conn, pid1)], ["u1"])
        # 同证据、同目标、同输入仍保持幂等。
        again = self._submit(rid, 1, 2, self._values2(), evidence=["u1"], checksum=p1["preview_checksum"])
        self.assertFalse(again["created"]); self.assertEqual(again["proposal_id"], pid1)

    def test_non_ascii_or_invalid_checksum_is_preview_stale_not_type_error(self):
        """非 ASCII / 非字符串校验值不得让 hmac.compare_digest 抛 TypeError(HTTP 500)，统一 409 preview_stale。"""
        tid, _ = self._publish(_v1())
        rid = self._create(tid, 1, self._values1())
        self._publish(_v2(), template_id=tid, head=1)
        for bad in ("校验和不是ASCII", "é" * 64, "中文☃" * 10, 12345, ["x"]):
            self.assertCode("preview_stale", lambda bad=bad: self._submit(rid, 1, 2, self._values2(), checksum=bad), 409)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals WHERE action_type='update_object'").fetchone()[0], 0)
        valid = self._preview(rid, 1, 2, self._values2())
        self.assertTrue(self._submit(rid, 1, 2, self._values2(), checksum=valid["preview_checksum"])["created"])


if __name__ == "__main__":
    unittest.main()
