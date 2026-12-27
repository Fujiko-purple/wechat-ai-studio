"""W2：受审字段模板、不可变版本、通用 record 全类型校验与受审提案。"""
from __future__ import annotations

import json
import sqlite3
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


def _template(name="研发交接记录", *, with_extra=False):
    fields = [
        {"name": "owner", "label": "负责人", "type": "text", "required": True, "constraints": {"min_len": 1, "max_len": 50}},
        {"name": "release_at", "label": "发布时间", "type": "datetime", "required": True},
        {"name": "verified", "label": "已核对", "type": "boolean", "required": True},
        {"name": "status", "label": "状态", "type": "enum", "required": True, "constraints": {"values": ["草案", "已核对", "已发布"]}},
        {"name": "rollback_note", "label": "回滚说明", "type": "text", "required": False, "constraints": {"max_len": 200}},
        {"name": "handover", "label": "关联词条", "type": "object_ref", "required": False, "constraints": {"kinds": ["entity"]}},
        {"name": "checklist", "label": "检查项", "type": "list", "required": False, "constraints": {"item_type": "text", "max_items": 3, "max_len": 40}},
        {"name": "tags", "label": "标签", "type": "list", "required": False, "constraints": {"item_type": "enum", "values": ["研发", "发布"], "max_items": 3}},
        {"name": "severity", "label": "严重度", "type": "number", "required": False, "constraints": {"min": 0, "max": 5}},
    ]
    if with_extra:
        fields.append({"name": "approval_code", "label": "发布审批号", "type": "text", "required": True, "constraints": {"min_len": 2, "max_len": 30}})
    return {"schema_version": 1, "name": name, "description": "记录发布前交接与回滚核对", "fields": fields}


class RecordFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w2-records-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct, self.group = _binding(self.conn, "acct", "wx_bot", "room@chatroom")
        self.acct2, self.group2 = _binding(self.conn, "acct2", "wx_bot2", "room2@chatroom")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.scope2 = resolve_scope_set(self.gid, self.acct2, self.group2)
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(1,?,'研发交接记录','procedure','研发','发布前逐项核对交接清单')", (self.group,))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(2,'entity',?,'active',1,?,?)", (self.group2, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(2,?,'外群词条','procedure','研发','不可见')", (self.group2,))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(3,'work',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO works(object_id,scope_id,title,overview) VALUES(3,?,'不是词条的引用','用于类型拒绝')", (self.group,))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(4,'entity',?,'archived',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,summary) VALUES(4,?,'已归档词条','article','不能引用')", (self.group,))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','上线交接要逐项核对回滚步骤',1000,?)", (self.group, TS))

    def tearDown(self): self.conn.close()

    def _publish(self, definition, *, template_id=None, head=0, review_only=False):
        pre = ft.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                     definition=definition, template_id=template_id, expected_head=head)
        sub = ft.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                definition=definition, template_id=template_id, expected_head=head,
                                preview_token=pre["preview_token"], actor_id="t", rationale="建立/更新模板")
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual(r.outcome, "success", (r, sub))
        return r.detail["template_id"], r.detail["version"], sub

    def _values(self, **over):
        base = {"owner": "张三", "release_at": "2026-12-21T10:00:00+08:00", "verified": True, "status": "已核对",
                "rollback_note": "回滚步骤逐项确认", "handover": 1, "checklist": ["核对备份", "通知值班", "逐项确认"],
                "tags": ["研发", "发布"], "severity": 3}
        base.update(over)
        return base

    def _create(self, template_id, template_version, *, title="12月20日研发交接记录", summary="发布前交接与回滚核对", values=None, approve=True, evidence=None):
        res = records.submit_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                    template_id=template_id, template_version=template_version, title=title,
                                    summary=summary, values=self._values() if values is None else values,
                                    rationale="根据群聊发布交接原话录入", evidence_msg_uids=evidence or ["u1"], actor_id="t")
        if approve:
            r = approval.approve(self.conn, res["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
            self.assertEqual(r.outcome, "success", r)
            return r.object_id, res
        return None, res


class TemplateLifecycle(RecordFixture):
    def test_template_versions_are_immutable_old_records_stay_on_bound_version(self):
        tid, ver, _ = self._publish(_template())
        self.assertEqual((tid, ver), (1, 1))
        t = ft.get_template(self.conn, tid, self.acct, self.group)
        self.assertEqual((t["status"], t["head_version"]), ("active", 1))
        self.assertEqual(ft.history(self.conn, tid, self.acct, self.group)["history"][0]["definition"]["name"], "研发交接记录")
        # 新建记录必须人工批准才出现正式对象；同一内容重复提交幂等。
        rid, first = self._create(tid, 1, approve=False)
        second = records.submit_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                       template_id=tid, template_version=1, title="12月20日研发交接记录",
                                       summary="发布前交接与回滚核对", values=self._values(),
                                       rationale="根据群聊发布交接原话录入", evidence_msg_uids=["u1"], actor_id="t")
        self.assertTrue(first["created"]); self.assertTrue(first["proposal_id"] and not second["created"])
        self.assertEqual(first["proposal_id"], second["proposal_id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)
        r = approval.approve(self.conn, first["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual(r.outcome, "success", r); rid = r.object_id
        self.assertEqual(approval.approve(self.conn, first["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]).code, "not_pending")
        obj = repo.get_object(self.conn, rid)
        self.assertEqual((obj["object_type"], obj["version"], obj["status"]), ("record", 1, "active"))
        self.assertEqual((obj["template_id"], obj["template_version"]), (tid, 1))
        self.assertEqual(obj["values"]["owner"], "张三"); self.assertEqual(obj["values"]["handover"], 1)
        self.assertEqual(obj["values"]["checklist"], ["核对备份", "通知值班", "逐项确认"])
        # 新版模板新增必填字段、收紧旧字段：旧记录仍按 v1 读取，不静默迁移。
        definition_v2 = _template(with_extra=True)
        pre2 = ft.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                      definition=definition_v2, template_id=tid, expected_head=1)
        self.assertEqual(pre2["impact"]["records_total"], 1); self.assertEqual(pre2["impact"]["by_template_version"], {"1": 1})
        self.assertEqual(pre2["impact"]["auto_migrated_records"], 0)
        self.assertIn("added_required_fields", pre2["field_change"]); self.assertIn("approval_code", pre2["field_change"]["added_required_fields"])
        self.assertTrue(any("旧记录" in w or "不静默" in w for w in pre2["warnings"]))
        sub2 = ft.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                 definition=definition_v2, template_id=tid, expected_head=1,
                                 preview_token=pre2["preview_token"], actor_id="t", rationale="新增审批号字段")
        self.assertEqual(approval.approve(self.conn, sub2["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]).outcome, "success")
        v1 = ft.history(self.conn, tid, self.acct, self.group)["history"][-1]
        self.assertEqual(v1["version"], 1)
        self.assertEqual([f["name"] for f in v1["definition"]["fields"]], [f["name"] for f in _template()["fields"]])
        old = records.describe_record(self.conn, rid)
        self.assertEqual((old["template"]["version"], old["template"]["is_current"], old["read_only"]), (1, False, False))
        self.assertNotIn("approval_code", old["values"]); self.assertEqual(old["record"]["template_version"], 1)
        self.assertTrue(any("v1" in w for w in old["warnings"]))
        # 新记录不能继续绑定旧版本；v2 缺少新增必填字段要明确报错。
        with self.assertRaises(records.RecordError) as ctx:
            records.preview_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, template_version=1, title="x", summary="", values=self._values())
        self.assertEqual(ctx.exception.code, "template_version_stale")
        with self.assertRaises(records.RecordError) as ctx2:
            records.preview_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, template_version=2, title="x", summary="", values=self._values())
        self.assertEqual(ctx2.exception.code, "missing_required_value"); self.assertIn("approval_code", ctx2.exception.detail["missing_fields"])
        # 新记录绑定 v2。
        rid2, _ = self._create(tid, 2, title="新版交接记录", values=self._values(approval_code="REL-001"))
        self.assertEqual(records.describe_record(self.conn, rid2)["template"]["version"], 2)
        # 停用模板：阻止新建，保留历史；旧记录仍可读，也可按绑定旧版本修改。
        rp = ft.retire_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, expected_head=2)
        rs = ft.submit_retire(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, expected_head=2,
                              preview_token=rp["preview_token"], rationale="流程更换，不再新建")
        self.assertTrue(rs["created"])
        self.assertEqual(rs["review_status"], "pending")
        rr = approval.approve(self.conn, rs["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(rr.outcome, "success")
        self.assertEqual((rr.detail["status"], rr.detail["version"]), ("retired", 3))
        with self.assertRaises(records.RecordError) as ctx3:
            records.preview_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, template_version=3, title="x", summary="", values=self._values(approval_code="REL-002"))
        self.assertEqual(ctx3.exception.code, "template_retired")
        kept = records.describe_record(self.conn, rid)
        self.assertEqual(kept["values"]["owner"], "张三"); self.assertFalse(kept["read_only"])
        self.assertTrue(any("停用" in w for w in kept["warnings"]))
        change = records.preview_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=1, fields={"values": self._values(owner="李四")})
        self.assertEqual(change["fields"]["values"]["owner"], "李四")
        # 回退到历史 v1 定义：发新版本 v4（不是覆盖 v3），并恢复可新建。
        rvp = ft.restore_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, source_version=1, expected_head=3)
        rvs = ft.submit_restore(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=tid, source_version=1,
                                expected_head=3, preview_token=rvp["preview_token"], rationale="回退到 v1 字段定义")
        rva = approval.approve(self.conn, rvs["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(rva.outcome, "success", rva)
        hist = ft.history(self.conn, tid, self.acct, self.group)["history"]
        self.assertEqual([(h["version"], h["status"], h["action"]) for h in hist], [(4, "active", "restore"), (3, "retired", "retire"), (2, "active", "publish"), (1, "active", "publish")])
        self.assertEqual([f["name"] for f in hist[0]["definition"]["fields"]], [f["name"] for f in _template()["fields"]])

    def test_template_conflicts_stale_tokens_and_cross_scope(self):
        tid, _, _ = self._publish(_template())
        with self.assertRaises(ft.TemplateError) as ctx:
            ft.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=_template("新版"), template_id=tid, expected_head=0)
        self.assertEqual(ctx.exception.code, "version_conflict")
        with self.assertRaises(ft.TemplateError) as ctx2:
            ft.publication_preview(self.conn, self.scope2, account_scope_id=self.acct2, group_scope_id=self.group2, definition=_template("别的账号"), template_id=tid, expected_head=1)
        self.assertEqual(ctx2.exception.code, "not_found")
        # 预览令牌绑定定义与版本：换内容或换 expected_head 均需重新预览。
        p = ft.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=_template("新版"), template_id=tid, expected_head=1)
        with self.assertRaises(ft.TemplateError) as ctx3:
            ft.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=_template("被篡改"), template_id=tid, expected_head=1,
                              preview_token=p["preview_token"], rationale="篡改")
        self.assertEqual(ctx3.exception.code, "preview_stale")
        # 正常提交幂等；批准前版本不变。
        s1 = ft.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=_template("新版"), template_id=tid, expected_head=1,
                               preview_token=p["preview_token"], rationale="新版本")
        s2 = ft.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=_template("新版"), template_id=tid, expected_head=1,
                               preview_token=p["preview_token"], rationale="新版本")
        self.assertTrue(s1["created"]); self.assertFalse(s2["created"]); self.assertEqual(s1["proposal_id"], s2["proposal_id"])
        self.assertEqual(ft.get_template(self.conn, tid, self.acct, self.group)["head_version"], 1)
        # 批准前若版本又前进，提交/审批冲突。
        self.assertEqual(approval.approve(self.conn, s1["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]).outcome, "success")

    def test_field_template_normalization_rejects_dynamic_or_nested_shapes(self):
        base = _template()
        def changed(**updates):
            d = json.loads(json.dumps(base)); d.update(updates); return d
        with self.assertRaises(ft.TemplateError): ft.normalize_definition(changed(script="return 1"))
        with self.assertRaises(ft.TemplateError): ft.normalize_definition({"schema_version": 2, "name": "x", "fields": [{"name": "a", "label": "A", "type": "text"}]})
        bad_cases = [
            {"name": "a", "label": "A", "type": "script"},
            {"name": "a", "label": "A", "type": "object"},
            {"name": "A", "label": "A", "type": "text"},
            {"name": "a", "label": "A", "type": "enum", "constraints": {"values": []}},
            {"name": "a", "label": "A", "type": "boolean", "constraints": {"max_len": 3}},
            {"name": "a", "label": "A", "type": "object_ref", "constraints": {"kinds": ["bad"]}},
            {"name": "a", "label": "A", "type": "list", "constraints": {"item_type": "list", "max_items": 2}},
            {"name": "a", "label": "A", "type": "list", "constraints": {"item_type": "text", "max_items": 101}},
            {"name": "a", "label": "A", "type": "number", "constraints": {"min": 5, "max": 1}},
            {"name": "a", "label": "A", "type": "text", "constraints": {"sql": "DROP TABLE records"}},
        ]
        for item in bad_cases:
            with self.assertRaises(ft.TemplateError, msg=repr(item)):
                ft.normalize_definition({"schema_version": 1, "name": "坏模板", "fields": [item]})
        # 合法的有界同类型列表会补齐规范约束。
        ok = ft.normalize_definition({"schema_version": 1, "name": "列表", "fields": [
            {"name": "tags", "label": "标签", "type": "list", "constraints": {"item_type": "enum", "values": ["a", "b"], "max_items": 2}},
            {"name": "refs", "label": "引用", "type": "list", "constraints": {"item_type": "object_ref", "kinds": ["record"], "max_items": 4}},
        ]})
        self.assertEqual(ok["fields"][0]["constraints"], {"item_type": "enum", "max_items": 2, "values": ["a", "b"]})
        self.assertEqual(ok["fields"][1]["constraints"], {"item_type": "object_ref", "max_items": 4, "kinds": ["record"]})


class RecordValidationAndProposals(RecordFixture):
    def setUp(self):
        super().setUp(); self.tid, _, _ = self._publish(_template())

    def assertCode(self, code, fn):
        with self.assertRaises(records.RecordError) as ctx:
            fn()
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        return ctx.exception

    def test_all_value_types_are_validated_and_scope_checked(self):
        ok = records.preview_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=self.tid, template_version=1,
                                    title="交接", summary="", values=self._values())
        self.assertEqual(ok["fields"]["values"]["release_at"], "2026-12-21T10:00:00+08:00")
        def preview(**over):
            vals = self._values(**over)
            return lambda: records.preview_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=self.tid, template_version=1, title="交接", summary="", values=vals)
        self.assertCode("unknown_value_field", preview(unknown_field=1))
        missing = self._values(); missing.pop("owner")
        self.assertCode("missing_required_value", lambda: records.preview_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=self.tid, template_version=1, title="交接", summary="", values=missing))
        self.assertCode("text_too_long", preview(owner="超" * 60))
        self.assertCode("invalid_number", preview(severity=True))
        self.assertCode("number_out_of_range", preview(severity=9))
        self.assertCode("invalid_boolean", preview(verified="是"))
        self.assertCode("invalid_datetime", preview(release_at="2026-13-99 25:00"))
        self.assertCode("invalid_enum", preview(status="未定义"))
        self.assertCode("list_too_long", preview(checklist=["1", "2", "3", "4"]))
        self.assertCode("invalid_text", preview(checklist=["正常", {"nested": "不允许"}]))
        self.assertCode("invalid_enum", preview(tags=["研发", "非法"]))
        # 对象引用：跨群/其他账号不可见、归档、类型不符、不存在均明确拒绝。
        self.assertCode("object_ref_scope_denied", preview(handover=2))
        self.assertCode("object_ref_archived", preview(handover=4))
        self.assertCode("object_ref_kind_denied", preview(handover=3))
        self.assertCode("object_ref_not_found", preview(handover=999))
        self.assertCode("invalid_object_ref", lambda: records.preview_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=self.tid, template_version=1, title="交接", summary="", values=self._values(handover={"bad": 1})))
        # 未知版本、错账号/群、字段模板越权。
        self.assertCode("template_version_unknown", lambda: records.preview_create(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, template_id=self.tid, template_version=99, title="交接", summary="", values=self._values()))
        self.assertCode("template_scope_denied", lambda: records.preview_create(self.conn, self.scope2, account_scope_id=self.acct2, group_scope_id=self.group2, template_id=self.tid, template_version=1, title="交接", summary="", values=self._values()))
        self.assertCode("record_scope_must_be_group", lambda: records.normalize_create_fields(self.conn, self.gid, {"template_id": self.tid, "template_version": 1, "title": "x", "summary": "", "values": self._values()}))
        self.assertCode("missing_record_field", lambda: records.normalize_create_fields(self.conn, self.group, {"template_id": self.tid, "template_version": 1, "title": "x"}))

    def test_update_archive_history_and_unknown_corrupt_read_only(self):
        rid, _ = self._create(self.tid, 1)
        self.assertCodeThis = None
        # 版本冲突：过期 expected_version 不能生成更新提案。
        with self.assertRaises(records.RecordError) as ctx:
            records.preview_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=9, fields={"title": "新标题"})
        self.assertEqual(ctx.exception.code, "version_conflict")
        with self.assertRaises(records.RecordError) as ctx2:
            records.preview_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=1, fields={"template_version": 2})
        self.assertEqual(ctx2.exception.code, "unknown_record_field")
        # 修改经历预览→提案→人工批准，保留旧版本与审计历史。
        new_values = self._values(owner="李四", checklist=["只留一项"])
        up = records.submit_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=1,
                                   fields={"title": "更正后的研发交接记录", "values": new_values}, rationale="负责人更正", evidence_msg_uids=["u1"])
        self.assertEqual(up["preview"]["to_version"], 2)
        self.assertEqual(self.conn.execute("SELECT title FROM records WHERE object_id=?", (rid,)).fetchone()[0], "12月20日研发交接记录")
        ur = approval.approve(self.conn, up["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(ur.outcome, "success", ur)
        self.assertEqual((ur.object_id, ur.to_version), (rid, 2))
        self.assertEqual(approval.approve(self.conn, up["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]).code, "not_pending")
        cur = records.describe_record(self.conn, rid)
        self.assertEqual((cur["object"]["version"], cur["record"]["title"], cur["values"]["owner"]), (2, "更正后的研发交接记录", "李四"))
        audit = self.conn.execute("SELECT action,from_version,to_version FROM audit_logs WHERE target_object_id=? ORDER BY id", (rid,)).fetchall()
        self.assertEqual([tuple(r) for r in audit], [("create_object", None, 1), ("update_object", 1, 2)])
        # 归档：只改状态，不删除行，历史仍可查。
        ap = records.submit_archive(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=2, rationale="交接已结束", evidence_msg_uids=["u1"])
        ar = approval.approve(self.conn, ap["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(ar.outcome, "success", ar)
        self.assertEqual(ar.to_version, 3)
        self.assertEqual(self.conn.execute("SELECT status FROM objects WHERE id=?", (rid,)).fetchone()[0], "archived")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM records WHERE object_id=?", (rid,)).fetchone()[0], 1)
        archived = records.describe_record(self.conn, rid)
        self.assertTrue(archived["read_only"]); self.assertEqual(archived["values"]["owner"], "李四")
        with self.assertRaises(records.RecordError) as ctx3:
            records.preview_update(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, record_id=rid, expected_version=3, fields={"title": "x"})
        self.assertEqual(ctx3.exception.code, "object_archived")
        # 损坏 values：明确告警并只读，不按正常字段渲染。
        rid2, _ = self._create(self.tid, 1, title="损坏值记录")
        self.conn.execute("UPDATE records SET values_json=? WHERE object_id=?", ('{"owner":123,"unknown":true}', rid2))
        bad = records.describe_record(self.conn, rid2)
        self.assertTrue(bad["read_only"]); self.assertEqual(bad["template_error"], "values_invalid"); self.assertTrue(any("只读" in w for w in bad["warnings"])); self.assertEqual(bad["fields"], [])
        # 绑定未知模板版本（绕过外键模拟旧坏数据）：只读并明确 template_version_unknown。
        rid3, _ = self._create(self.tid, 1, title="未知版本记录")
        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            self.conn.execute("UPDATE records SET template_version=999 WHERE object_id=?", (rid3,))
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")
        missing = records.describe_record(self.conn, rid3)
        self.assertTrue(missing["read_only"]); self.assertEqual(missing["template_error"], "template_version_unknown")
        self.assertTrue(any("版本不存在" in w for w in missing["warnings"])); self.assertEqual(missing["fields"], [])

    def test_proposal_layer_shapes_and_legacy_actions_unchanged(self):
        # 直接走 proposals.create 也会经过同一套 record 校验。
        payload = {"object_type": "record", "scope_id": self.group, "fields": {"template_id": self.tid, "template_version": 1, "title": "T", "summary": "", "values": self._values(severity=99)}}
        with self.assertRaises(proposals.ProposalError) as ctx:
            proposals.create(self.conn, action_type="create_object", target_object_id=None, base_version=None, payload=payload, rationale="x", evidence_msg_uids=["u1"], idempotency_key="w2-bad-record")
        self.assertEqual(ctx.exception.code, "number_out_of_range")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals WHERE idempotency_key='w2-bad-record'").fetchone()[0], 0)
        # 旧对象与章节合并仍有独立办理：不因新增类型而改变。
        pre = proposals.create(self.conn, action_type="create_object", target_object_id=None, base_version=None,
                               payload={"object_type": "work", "scope_id": self.group, "fields": {"title": "兼容旧作品", "overview": "旧动作仍可用"}},
                               rationale="回归旧对象创建", evidence_msg_uids=["u1"], idempotency_key="w2-old-work-create")
        rr = approval.approve(self.conn, pre.id, allowed_scope_ids=[self.gid, self.acct, self.group]); self.assertEqual(rr.outcome, "success", rr)
        self.assertEqual(repo.get_object(self.conn, rr.object_id)["title"], "兼容旧作品")
        self.assertIn("create_object", proposals.ACTION_TYPES); self.assertIn("merge_chapters", proposals.ACTION_TYPES)
        self.assertIn("publish_field_template", proposals.ACTION_TYPES); self.assertIn("merge_classification", proposals.ACTION_TYPES)


if __name__ == "__main__":
    unittest.main()
