"""R3 分类引用选择器：catalog.reference_options 的版本与权限过滤（临时合成 world）。

只读 data_records.catalog，不启动服务、不调用真实库或模型。先红后绿：
对象 version、同账号模板记录、失效父项章节与可读范围必须同时成立。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.admin import data_records
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"
TEMPLATE_DEF = {"schema_version": 1, "name": "引用测试模板", "description": "", "fields": [
    {"name": "owner", "label": "负责人", "type": "text", "required": False, "constraints": {"min_len": 0, "max_len": 30}}
]}


class ReferenceOptionsChoices(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r3-refpick-")
        self.dbpath = self.tmp / "world.db"
        c = db.connect(self.dbpath); schema_world.init(c); self.gid = schema_world.ensure_global_scope(c)
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct1',?)", (TS,)); self.acct = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct1", "wxid_bot1", "甲账号", TS, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct2',?)", (TS,)); self.other_acct = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.other_acct, "acct2", "wxid_bot2", "乙账号", TS, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,)); self.group = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (self.group, "room@chatroom", "研发测试群", TS, TS))
        c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        c.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other@chatroom',?)", (TS,)); self.other_group = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)", (self.other_group, "other@chatroom", "别群", TS, TS))
        c.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.other_acct, self.other_group, TS))
        # 可读对象（global / 当前账号 / 当前群）与非可读对象（另一账号 / 别群）。
        self._object(c, 1001, "entity", self.gid, 7, "全局交接规范")
        c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain) VALUES(?,?,?,?,?)", (1001, self.gid, "全局交接规范", "procedure", "研发"))
        self._object(c, 1002, "entity", self.acct, 2, "账号级回滚手册")
        c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain) VALUES(?,?,?,?,?)", (1002, self.acct, "账号级回滚手册", "procedure", "研发"))
        self._object(c, 1003, "entity", self.group, 3, "本群发布清单")
        c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain) VALUES(?,?,?,?,?)", (1003, self.group, "本群发布清单", "procedure", "研发"))
        self._object(c, 1004, "entity", self.other_group, 5, "别群不应出现实体")
        c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain) VALUES(?,?,?,?,?)", (1004, self.other_group, "别群不应出现实体", "procedure", "研发"))
        self._object(c, 1005, "entity", self.other_acct, 6, "乙账号机密实体")
        c.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain) VALUES(?,?,?,?,?)", (1005, self.other_acct, "乙账号机密实体", "procedure", "研发"))
        self._object(c, 2001, "member", self.gid, 4)
        c.execute("INSERT INTO members(object_id,scope_id,scope_type,wxid,display_name) VALUES(?,?,?,?,?)", (2001, self.gid, "global", "wxid_zhang", "张三"))
        self._object(c, 3001, "work", self.group, 2)
        c.execute("INSERT INTO works(object_id,scope_id,title) VALUES(?,?,?)", (3001, self.group, "正常作品"))
        self._object(c, 3002, "chapter", self.group, 5)
        c.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,title,content) VALUES(?,?,?,?,?)", (3002, self.group, 3001, "正常发布章节", "正文"))
        # 归档父项下的章节、缺失子表行的空壳章节、自身归档章节。
        self._object(c, 3101, "work", self.group, 1, status="archived")
        c.execute("INSERT INTO works(object_id,scope_id,title) VALUES(?,?,?)", (3101, self.group, "已归档作品"))
        self._object(c, 3102, "chapter", self.group, 3)
        c.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,title,content) VALUES(?,?,?,?,?)", (3102, self.group, 3101, "父项失效的章节", "正文"))
        self._object(c, 3103, "chapter", self.group, 1)
        self._object(c, 3104, "chapter", self.group, 2, status="archived")
        c.execute("INSERT INTO chapters(object_id,scope_id,work_object_id,title,content) VALUES(?,?,?,?,?)", (3104, self.group, 3001, "自身归档章节", "正文"))
        # 字段模板：account1 与 account2 都有同群模板。
        c.execute("INSERT INTO field_templates(template_id,account_scope_id,group_scope_id,head_version,created_at,updated_at) VALUES(?,?,?,?,?,?)", (1, self.acct, self.group, 1, TS, TS))
        c.execute("INSERT INTO field_template_versions(template_id,version,definition_json,status,action,actor,created_at) VALUES(?,?,?,?,?,?,?)", (1, 1, json.dumps(TEMPLATE_DEF, ensure_ascii=False), "active", "publish", "test", TS))
        c.execute("INSERT INTO field_templates(template_id,account_scope_id,group_scope_id,head_version,created_at,updated_at) VALUES(?,?,?,?,?,?)", (2, self.other_acct, self.group, 1, TS, TS))
        c.execute("INSERT INTO field_template_versions(template_id,version,definition_json,status,action,actor,created_at) VALUES(?,?,?,?,?,?,?)", (2, 1, json.dumps(TEMPLATE_DEF, ensure_ascii=False), "active", "publish", "test", TS))
        self._record(c, 4001, self.group, 1, 3, "本账号模板记录")
        self._record(c, 4002, self.group, 2, 6, "乙账号模板的记录不应泄露")
        self._record(c, 4003, self.group, 1, 9, "已归档本账号记录", status="archived")
        self._object(c, 4004, "record", self.group, 4, "缺失记录子表的空壳不应出现")
        self.c = c

    def tearDown(self):
        self.c.close()

    def _object(self, c, oid, kind, scope, version, _label="", status="active"):
        c.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?)", (oid, kind, scope, status, version, TS, TS))

    def _record(self, c, oid, scope, template_id, version, title, status="active"):
        self._object(c, oid, "record", scope, version, status=status)
        c.execute("INSERT INTO records(object_id,object_type,scope_id,template_id,template_version,title,summary,values_json) VALUES(?,?,?,?,?,?,?,?)", (oid, "record", scope, template_id, 1, title, "摘要", json.dumps({"owner": "甲"}, ensure_ascii=False)))

    def _catalog(self):
        scope = resolve_scope_set(self.gid, self.acct, self.group)
        return data_records.catalog(self.c, scope)

    def test_reference_options_carry_object_version_and_filter_by_account_and_valid_parent(self):
        cat = self._catalog()
        opts = {int(x["id"]): x for x in cat["reference_options"]}
        self.assertEqual(set(opts), {1001, 1002, 1003, 2001, 3001, 3002, 4001}, "只列可读范围内 active 且有效的对象：过滤别群/乙账号、归档对象、乙账号模板记录、空壳记录、父项失效或空壳章节。实际=" + repr(sorted(opts)))
        expected_versions = {1001: 7, 1002: 2, 1003: 3, 2001: 4, 3001: 2, 3002: 5, 4001: 3}
        for oid, version in expected_versions.items():
            self.assertTrue(opts[oid].get("version") is version, "reference_options[%d].version 应为整数 %d；实际=%r" % (oid, version, opts[oid].get("version")))
        self.assertEqual(opts[4001]["kind"], "record")
        self.assertEqual(opts[4001]["kind_label"], "通用记录", "通用记录使用中文类型标签")
        self.assertEqual(opts[4001]["label"], "本账号模板记录", "只显示账号自己的记录名称")
        self.assertEqual((opts[2001]["kind_label"], opts[2001]["label"], opts[2001]["version"]), ("成员", "张三", 4), "成员类型与版本")
        self.assertEqual((opts[3002]["kind_label"], opts[3002]["label"], opts[3002]["version"]), ("章节", "正常发布章节", 5), "有效父项的章节仍可选并带 version")
        dumped = json.dumps(cat["reference_options"], ensure_ascii=False)
        for secret in ("别群不应出现实体", "乙账号机密实体", "乙账号模板的记录不应泄露", "已归档作品", "父项失效的章节", "自身归档章节", "缺失记录子表的空壳", "已归档本账号记录"):
            self.assertNotIn(secret, dumped, "reference_options 不得泄露/扩大范围：" + secret)

    def test_other_scope_or_other_account_catalog_does_not_see_acct1_resources(self):
        other = resolve_scope_set(self.gid, self.other_acct, self.other_group)
        opts = {int(x["id"]): x for x in data_records.catalog(self.c, other)["reference_options"]}
        self.assertIn(1004, opts, "别群账号自己可读其本群实体"); self.assertIn(1005, opts, "乙账号可读自己账号级实体")
        self.assertTrue({1001, 2001}.issubset(set(opts)), "全局对象仍按既有规则可读")
        for forbidden in (1002, 1003, 3001, 3002, 4001, 4002):
            self.assertNotIn(forbidden, opts, "固定范围：乙账号/别群不得读甲账号群对象 %d" % forbidden)
        self.assertEqual(opts[1004]["version"], 5); self.assertEqual(opts[1005]["version"], 6, "固定范围对象带准确版本，未扩大可读范围")


if __name__ == "__main__":
    unittest.main()
