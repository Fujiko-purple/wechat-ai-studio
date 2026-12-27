"""R3/R4：重组选择器只读数据接口回归（仅临时合成库；不改正式对象）。"""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir
from fastapi.testclient import TestClient
from wxbot_studio.admin.app import create_app
from wxbot_studio.admin.security import CSRF_COOKIE, CSRF_HEADER, AdminSecurityPolicy
from wxbot_studio.core.config import Config
from wxbot_studio.ontology import repo
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"
PORT = 8889
BASE = "http://127.0.0.1:" + str(PORT)


class ReorgChoicesAdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r7-reorg-choices-")
        self.world_path = self.tmp / "world.db"
        self.world = db.connect(self.world_path)
        schema_world.init(self.world)
        self.gid = schema_world.ensure_global_scope(self.world)
        self.acct, self.group = self._binding("a", "主账号", "主群")
        self.other_acct, self.other_group = self._binding("b", "别账号", "别群")
        self.third_acct = self._add_account_to_group("c", "第三账号", self.group)
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        # 本群有效成员（作者可见）与未加入本群的受限成员。
        self.member = int(repo.create_object(
            self.world, "member", self.gid,
            {"display_name": "合成成员", "wxid": "wxid_member", "profile_summary": "成员私密简介"}))
        self.world.execute(
            "INSERT INTO group_members(group_scope_id,member_object_id,group_nickname,group_profile_summary,recent_status,active,version,updated_at) "
            "VALUES(?,?,?,?,?,1,1,?)", (self.group, self.member, "群内合成甲", "", "", TS))
        self.hidden_member = int(repo.create_object(
            self.world, "member", self.gid,
            {"display_name": "受限成员", "wxid": "wxid_hidden", "profile_summary": "受限成员私密简介"}))
        self.main = self._entity(self.group, "主条目", "旧摘要说明", detail="主条目详细正文，可核对字段。")
        self.second = self._entity(self.group, "副条目", "第一版摘要")
        self.assertEqual(repo.update_object(self.world, self.second, 1, {"summary": "第二版摘要"}, scope_set=self.scope), 2)
        self.second_id = self.second
        self.clean = self._entity(self.group, "干净条目", "干净摘要")
        self.meme = int(repo.create_object(self.world, "meme", self.group, {
            "term": "蓝鲸暗号", "domain": "群聊", "meaning": "群内梗含义", "usage_context": "合成群聊", "origin_summary": "来源合成"}))
        self.work = int(repo.create_object(self.world, "work", self.group, {
            "title": "合成作品", "work_type": "novel", "author_object_id": self.member,
            "overview": "作品概述正文", "worldview_summary": "世界观摘要"}))
        self.chapter = int(repo.create_object(self.world, "chapter", self.group, {
            "work_object_id": self.work, "title": "第一章", "content": "第一章正文内容", "order_no": 1, "chapter_summary": "章节摘要"}))
        self.long_chapter = int(repo.create_object(self.world, "chapter", self.group, {
            "work_object_id": self.work, "title": "长章节", "content": "长" * 4500, "order_no": 2, "chapter_summary": "长章节摘要"}))
        self.episode = int(repo.create_object(self.world, "episode", self.group, {
            "start_ts_ms": 1766100000000, "end_ts_ms": 1766100600000, "topic_title": "话题回顾",
            "summary": "话题摘要", "transcript": "话题记录原文"}))
        # 作者引用受限的作品。
        self.restricted_work = int(repo.create_object(self.world, "work", self.group, {
            "title": "受限作者作品", "work_type": "novel", "author_object_id": self.hidden_member,
            "overview": "作者受限不应外泄", "worldview_summary": "作品世界观"}))
        # 失效父项：作品归档后仍 active 的章节不应进入可操作列表/详情。
        self.archived_work = int(repo.create_object(self.world, "work", self.group, {
            "title": "已归档作品", "work_type": "novel", "overview": "归档作品概述"}))
        self.orphan_chapter = int(repo.create_object(self.world, "chapter", self.group, {
            "work_object_id": self.archived_work, "title": "失父章节", "content": "失父章节正文", "order_no": 1}))
        repo.archive_object(self.world, self.archived_work, 1, scope_set=self.scope)
        self.archived = self._entity(self.group, "已归档条目", "归档摘要")
        repo.archive_object(self.world, self.archived, 1, scope_set=self.scope)
        self.other_entity = self._entity(self.other_group, "别群秘密条目", "别群秘密摘要")
        self.long_source = self._entity(self.group, "长来源条目", "来源截断摘要")
        # 当前账号/群的模板与记录；模板含 object_ref 字段。
        self.template_id = self._template(self.acct, self.group, "交接记录")
        self.record = int(repo.create_object(self.world, "record", self.group, {
            "template_id": self.template_id, "template_version": 1, "title": "交接记录", "summary": "交接摘要",
            "values": {"owner": "合成甲", "status": "草案", "handover": self.second_id}}))
        # 同群、另一账号拥有的模板记录：当前账号不可见/不可选；第三账号可见。
        self.foreign_template_id = self._template(self.third_acct, self.group, "第三账号模板")
        self.foreign_record = int(repo.create_object(self.world, "record", self.group, {
            "template_id": self.foreign_template_id, "template_version": 1, "title": "第三账号记录", "summary": "别账号模板摘要",
            "values": {"owner": "合成乙", "status": "草案"}}))
        # 遗留脏数据：同模板记录里指向别群对象的 object_ref（绕过写入校验直接落库模拟）。
        cur = self.world.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('record',?,'active',1,?,?)",
            (self.group, TS, TS))
        self.restricted_record = int(cur.lastrowid)
        self.world.execute(
            "INSERT INTO records(object_id,scope_id,template_id,template_version,title,summary,values_json) VALUES(?,?,?,?,?,?,?)",
            (self.restricted_record, self.group, self.template_id, 1, "受限引用记录", "记录引用受限",
             json.dumps({"owner": "合成甲", "status": "草案", "handover": self.other_entity}, ensure_ascii=False)))
        # 引用越权回归夹具：同模板可见记录、混合列表引用、同群他账号模板 record、失效父作品 chapter。
        self.other_owned_record = int(repo.create_object(self.world, "record", self.group, {
            "template_id": self.template_id, "template_version": 1, "title": "同模板记录二", "summary": "同模板摘要",
            "values": {"owner": "合成甲", "status": "草案"}}))
        self.list_valid_record = int(repo.create_object(self.world, "record", self.group, {
            "template_id": self.template_id, "template_version": 1, "title": "列表引用完整", "summary": "列表摘要",
            "values": {"owner": "合成甲", "status": "草案",
                       "related": [self.other_owned_record, self.chapter]}}))
        self.scalar_foreign_record = self._raw_record(
            "标量受限他账号模板", "他账号模板引用",
            {"owner": "合成甲", "status": "草案", "handover": self.foreign_record})
        self.scalar_orphan_record = self._raw_record(
            "标量受限父项引用", "失效父项引用",
            {"owner": "合成甲", "status": "草案", "handover": self.orphan_chapter})
        self.list_restricted_record = self._raw_record(
            "列表混合受限", "混合列表引用",
            {"owner": "合成甲", "status": "草案",
             "related": [self.other_owned_record, self.foreign_record, self.orphan_chapter, self.second_id]})
        # 损坏/未识别结构：坏 JSON、错误标量类型、未知键、缺必填。
        self.corrupt_json_record = self._raw_record("坏JSON记录", "坏JSON摘要", "{bad-json-secret-corrupt-json")
        self.corrupt_scalar_record = self._raw_record(
            "损坏标量记录", "损坏标量摘要",
            {"owner": {"secret": "SYNTHETIC_secret-owner-raw"}, "status": ["secret-status-raw"],
             "handover": "secret-handover-raw", "related": "secret-related-raw"})
        self.corrupt_extra_record = self._raw_record(
            "未知键记录", "未知键摘要",
            {"owner": "合成甲", "status": "草案", "unexpected": "secret-extra-raw"})
        self.corrupt_missing_record = self._raw_record("缺必填记录", "缺必填摘要", {"owner": "合成甲"})
        # 本群/别群来源消息；主条目、长来源条目挂接；另给主条目故意挂一条别群受限来源。
        self._message("msg-a-ok", self.group, "合成甲", "主条目相关原话", 1766100000000)
        self._message("msg-long-ok", self.group, "合成乙", "长" * 1200, 1766100000002)
        self._message("msg-b-secret", self.other_group, "别群发言人", "别群受限原话", 1766100000001)
        self._source(self.main, "msg-a-ok", 1)
        self._source(self.main, "msg-b-secret", 2)
        self._source(self.long_source, "msg-long-ok", 1)
        self._source(self.clean, "msg-a-ok", 1)
        self._source(self.chapter, "msg-a-ok", 1)
        # 本群正常别名 + 别群私有别名（模拟遗留脏引用）。
        self.world.execute(
            "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("主条目别名", self.main, self.group, "substring", 1, TS, TS))
        self.world.execute(
            "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("别群私有别名", self.main, self.other_group, "exact", 1, TS, TS))
        # 本群正常关系 + 跨群受限关系 + 受限成员关系（模拟遗留脏引用）。
        self.world.execute(
            "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,?,?)",
            (self.main, "related_to", self.second, "本群正常关系", 0.9, TS))
        self.world.execute(
            "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,?,?)",
            (self.main, "related_to", self.other_entity, "跨群受限关系备注", 0.8, TS))
        self.world.execute(
            "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,?,?)",
            (self.main, "mentions", self.hidden_member, "受限成员关系备注", 0.7, TS))
        raw = {
            "app": {"name": "r7-choices-test", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(self.world_path), "index_db": str(self.tmp / "index.db")},
            "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]},
        }
        self.cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        self.app = create_app(self.cfg, policy=AdminSecurityPolicy.from_config(self.cfg))
        self.client = TestClient(self.app, base_url=BASE)
        page = self.client.get("/reorganize")
        self.assertEqual(page.status_code, 200)
        self.csrf = self.client.cookies.get(CSRF_COOKIE)
        self.assertTrue(self.csrf)
        self.all_ids = {self.main, self.second_id, self.clean, self.meme, self.work, self.chapter, self.long_chapter,
                        self.episode, self.record, self.restricted_work, self.restricted_record, self.long_source,
                        self.other_owned_record, self.list_valid_record, self.scalar_foreign_record,
                        self.scalar_orphan_record, self.list_restricted_record, self.corrupt_json_record,
                        self.corrupt_scalar_record, self.corrupt_extra_record, self.corrupt_missing_record}
        self.hidden_ids = {self.member, self.hidden_member, self.archived, self.archived_work,
                           self.orphan_chapter, self.other_entity, self.foreign_record}
        self.assertEqual(self.all_ids & self.hidden_ids, set())

    def tearDown(self):
        self.client.close()
        self.world.close()

    def _binding(self, key, account_name, group_name):
        acct = self._add_account(key, account_name)
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", ("room_" + key, TS))
        group = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,enabled,created_at,updated_at) VALUES(?,?,?,1,?,?)",
            (group, "room_" + key, group_name, TS, TS))
        self.world.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)",
            (acct, group, TS))
        return acct, group

    def _add_account(self, key, account_name):
        self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", ("acct_" + key, TS))
        acct = int(self.world.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.world.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)",
            (acct, key, "wxid_" + key, account_name, TS, TS))
        return acct

    def _add_account_to_group(self, key, name, group):
        acct = self._add_account(key, name)
        self.world.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)",
            (acct, group, TS))
        return acct

    def _template(self, acct, group, name):
        cur = self.world.execute(
            "INSERT INTO field_templates(account_scope_id,group_scope_id,head_version,created_at,updated_at) VALUES(?,?,?,?,?)",
            (acct, group, 1, TS, TS))
        tid = int(cur.lastrowid)
        definition = {"schema_version": 1, "name": name, "description": "合成模板", "fields": [
            {"name": "owner", "label": "负责人", "type": "text", "required": True,
             "constraints": {"min_len": 1, "max_len": 50}},
            {"name": "status", "label": "状态", "type": "enum", "required": True,
             "constraints": {"values": ["草案", "已核对"]}},
            {"name": "handover", "label": "关联词条", "type": "object_ref", "required": False,
             "constraints": {"kinds": ["entity", "record", "chapter"]}},
            {"name": "related", "label": "关联集合", "type": "list", "required": False,
             "constraints": {"item_type": "object_ref", "kinds": ["record", "chapter"], "max_items": 4}},
        ]}
        self.world.execute(
            "INSERT INTO field_template_versions(template_id,version,definition_json,status,action,created_at) VALUES(?,?,?,?,?,?)",
            (tid, 1, json.dumps(definition, ensure_ascii=False), "active", "publish", TS))
        return tid

    def _entity(self, scope_id, name, summary, *, detail=""):
        return int(repo.create_object(self.world, "entity", scope_id, {
            "canonical_name": name, "entity_type": "procedure", "domain": "研发", "summary": summary, "detail": detail}))

    def _message(self, uid, group, sender, content, ts_ms):
        self.world.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (uid, group, "wxid_" + uid, sender, "text", content, ts_ms, TS))

    def _source(self, oid, uid, order):
        self.world.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) VALUES(?,?,?,?,0,'',NULL,?)",
            (oid, uid, "evidence", order, TS))

    def _raw_record(self, title, summary, values):
        cur = self.world.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('record',?,'active',1,?,?)",
            (self.group, TS, TS))
        oid = int(cur.lastrowid)
        text = values if isinstance(values, str) else json.dumps(values, ensure_ascii=False)
        self.world.execute(
            "INSERT INTO records(object_id,scope_id,template_id,template_version,title,summary,values_json) VALUES(?,?,?,?,?,?,?)",
            (oid, self.group, self.template_id, 1, title, summary, text))
        return oid

    def _post(self, path, body):
        return self.client.post(path, headers={"Origin": BASE, CSRF_HEADER: self.csrf, "Accept": "application/json"}, json=body)

    def _api(self, action, **body):
        return self._post("/api/reorg/" + action, {"account": self.acct, "room": self.group, **body})

    def _json(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_objects_selector_is_group_scoped_bounded_paginated_and_read_only(self):
        version_before = self.world.execute("PRAGMA data_version").fetchone()[0]
        counts_before = {t: self.world.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                         for t in ("objects", "aliases", "links", "object_sources", "audit_logs", "outbox_events", "proposals")}
        options = self._json(self._api("options"))
        selector = options.get("selector") or {}
        self.assertEqual((selector.get("list_action"), selector.get("detail_action")), ("objects", "object_detail"))
        self.assertEqual(selector.get("page_size_max"), 50)
        self.assertEqual(tuple(selector.get("selectable_types") or ()),
                         ("entity", "meme", "work", "chapter", "episode", "record"))
        self.assertEqual(selector.get("type_labels", {}).get("episode"), "话题")
        default = self._json(self._api("objects"))
        self.assertEqual((default["page"], default["page_size"], default["total"], default["pages"], default["more"], default["next_page"]),
                         (1, 20, len(self.all_ids), (len(self.all_ids) + 19) // 20, True, 2), default)
        self.assertEqual(len(default["items"]), 20)
        data = self._json(self._api("objects", page_size=50))
        self.assertTrue(data["ok"], data)
        self.assertEqual((data["account_scope_id"], data["group_scope_id"]), (self.acct, self.group))
        self.assertEqual((data["page"], data["page_size"], data["total"], data["pages"], data["more"], data["next_page"]),
                         (1, 50, len(self.all_ids), 1, False, None), data)
        ids = {int(item["object_id"]) for item in data["items"]}
        self.assertEqual(ids, self.all_ids)
        self.assertEqual(ids & self.hidden_ids, set())
        by_id = {int(item["object_id"]): item for item in data["items"]}
        second = by_id[self.second_id]
        self.assertEqual((second["object_type"], second["type_label"], second["version"], second["status"]),
                         ("entity", "实体", 2, "active"))
        self.assertEqual((second["title"], second["subtitle"]), ("副条目", "第二版摘要"))
        self.assertTrue(second["selectable"])
        self.assertEqual(set(second["reorganizable"]), {"merge", "split"})
        for item in data["items"]:
            self.assertNotIn(item["object_type"], ("member",))
            self.assertGreaterEqual(item["version"], 1)
            self.assertTrue(item["title"])
            self.assertEqual(set(item["counts"]), {"sources", "aliases", "links", "children"})
            self.assertIsInstance(item["reorganizable"]["merge"], bool)
            self.assertIsInstance(item["reorganizable"]["split"], bool)
        main = by_id[self.main]
        self.assertEqual(main["counts"], {"sources": 1, "aliases": 1, "links": 1, "children": 0}, main)
        self.assertTrue(main["incomplete"], main)
        self.assertEqual(main["reorganizable"], {"merge": False, "split": False}, main)
        self.assertTrue({"restricted_sources_omitted", "restricted_relations_omitted",
                         "restricted_aliases_omitted"} <= set(main["incomplete_reasons"]), main)
        clean = by_id[self.clean]
        self.assertFalse(clean["incomplete"], clean)
        self.assertEqual(clean["reorganizable"], {"merge": True, "split": True}, clean)
        self.assertEqual(clean["counts"], {"sources": 1, "aliases": 0, "links": 0, "children": 0}, clean)
        self.assertEqual(by_id[self.second_id]["reorganizable"], {"merge": True, "split": False}, by_id[self.second_id])
        work = by_id[self.work]
        self.assertEqual((work["object_type"], work["type_label"], work["counts"]["children"]), ("work", "作品", 2))
        self.assertFalse(work["incomplete"], work)
        self.assertEqual(work["reorganizable"], {"merge": True, "split": False}, work)
        # 不完整对象不宣称可安全执行。
        for oid in (self.long_chapter, self.restricted_work, self.restricted_record, self.long_source):
            self.assertTrue(by_id[oid]["incomplete"], by_id[oid])
            self.assertEqual(by_id[oid]["reorganizable"], {"merge": False, "split": False}, by_id[oid])
            self.assertTrue(by_id[oid]["incomplete_reasons"], by_id[oid])
        chapter_item = by_id[self.chapter]
        self.assertEqual(chapter_item["reorganizable"], {"merge": True, "split": True}, chapter_item)
        self.assertEqual(chapter_item["counts"]["sources"], 1, chapter_item)
        # 查询：仅名称/短摘要/可见别名；正文、detail、transcript、模板值、别群信息不参与。
        def ids_for(query, **extra):
            return {int(x["object_id"]) for x in self._json(self._api("objects", query=query, **extra))["items"]}
        self.assertEqual(ids_for("蓝鲸"), {self.meme})
        self.assertEqual(ids_for("蓝鲸暗号"), {self.meme})
        self.assertEqual(ids_for("群内梗含义"), {self.meme})
        self.assertEqual(ids_for("交接摘要"), {self.record})
        self.assertEqual(ids_for("作品概述正文"), {self.work})
        self.assertEqual(ids_for("主条目别名"), {self.main})
        for body_only in ("主条目详细正文", "话题记录原文", "第一章正文内容", "合成甲", "世界观摘要", "别群私有别名", "别群秘密", "受限原话"):
            self.assertEqual(ids_for(body_only), set(), body_only)
        # 类型筛选、非法类型、超长查询。
        typed = self._json(self._api("objects", object_type="work"))
        self.assertEqual({int(x["object_id"]) for x in typed["items"]}, {self.work, self.restricted_work})
        self.assertEqual((typed["total"], typed["object_type"]), (2, "work"))
        for bad_type in ("member", "bogus"):
            bad = self._api("objects", object_type=bad_type)
            self.assertEqual(bad.status_code, 400, bad.text)
            self.assertEqual(bad.json()["code"], "invalid_object_type")
        too_long = self._api("objects", query="长" * 101)
        self.assertEqual(too_long.status_code, 400, too_long.text)
        self.assertEqual(too_long.json()["code"], "invalid_query")
        # 每页上限 50；按页拼起来无重复且覆盖全部可见对象。
        capped = self._json(self._api("objects", page_size=999))
        self.assertEqual((capped["page_size"], len(capped["items"]), capped["limits"]["max_page_size"]),
                         (50, len(self.all_ids), 50))
        seen = []
        pages = (len(self.all_ids) + 1) // 2
        for page_no in range(1, pages + 1):
            page = self._json(self._api("objects", page=page_no, page_size=2))
            self.assertEqual((page["total"], page["pages"], page["page"], page["page_size"]),
                             (len(self.all_ids), pages, page_no, 2))
            expected_more = page_no < pages
            self.assertEqual(page["more"], expected_more, page)
            self.assertEqual(page["next_page"], page_no + 1 if expected_more else None, page)
            self.assertLessEqual(len(page["items"]), 2)
            seen.extend(int(x["object_id"]) for x in page["items"])
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(set(seen), self.all_ids)
        final_page = self._json(self._api("objects", page=99, page_size=2))
        self.assertEqual((final_page["items"], final_page["more"], final_page["total"]), ([], False, len(self.all_ids)))
        # 只读：查询前后 data_version 与业务表计数不变；未注册别名 action 明确未知。
        self.assertEqual(self.world.execute("PRAGMA data_version").fetchone()[0], version_before)
        self.assertEqual({t: self.world.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in counts_before}, counts_before)
        for legacy in ("choices", "object"):
            unknown = self._api(legacy, object_id=self.main)
            self.assertEqual(unknown.status_code, 404, unknown.text)
            self.assertEqual(unknown.json()["code"], "unknown_action")

    def test_object_detail_reports_whitelisted_fields_and_redacts_restricted_refs(self):
        version_before = self.world.execute("PRAGMA data_version").fetchone()[0]
        detailed = self._json(self._api("object_detail", object_id=self.main))
        self.assertTrue(detailed["ok"], detailed)
        self.assertEqual((detailed["account_scope_id"], detailed["group_scope_id"]), (self.acct, self.group))
        obj = detailed["object"]
        self.assertEqual((obj["object_id"], obj["object_type"], obj["type_label"], obj["version"], obj["status"], obj["scope_id"]),
                         (self.main, "entity", "实体", 1, "active", self.group))
        self.assertEqual((obj["title"], obj["selectable"], obj["reorganizable"], obj["incomplete"]),
                         ("主条目", True, {"merge": False, "split": False}, True))
        self.assertEqual(obj["fields"], {
            "canonical_name": "主条目", "entity_type": "procedure", "domain": "研发",
            "summary": "旧摘要说明", "detail": "主条目详细正文，可核对字段。",
        })
        self.assertEqual([x["name"] for x in obj["field_items"]],
                         ["canonical_name", "entity_type", "domain", "summary", "detail"])
        for item in obj["field_items"]:
            self.assertTrue({"name", "label", "value", "kind", "immutable"} <= set(item), item)
            self.assertFalse(item["truncated"] if "truncated" in item else False)
        # 别名：仅当前可读作用域；别群私有别名不返回。
        self.assertEqual(obj["aliases"], [{
            "alias_id": obj["aliases"][0]["alias_id"], "alias": "主条目别名", "scope_id": self.group,
            "scope_type": "group", "scope_label": "本群", "match_mode": "substring", "version": 1,
        }])
        # 来源：仅本群消息与最小必要字段；审批人等内部字段不返回。
        self.assertEqual(len(obj["sources"]), 1, obj["sources"])
        src = obj["sources"][0]
        self.assertEqual(set(src), {"msg_uid", "source_role", "source_order", "ts_ms", "sender_name",
                                    "msg_type", "content", "content_length", "content_truncated"})
        self.assertEqual((src["msg_uid"], src["source_role"], src["source_order"], src["ts_ms"], src["sender_name"], src["msg_type"]),
                         ("msg-a-ok", "evidence", 1, 1766100000000, "合成甲", "text"))
        self.assertEqual((src["content"], src["content_length"], src["content_truncated"]), ("主条目相关原话", 7, False))
        # 关系：仅对端为本群 active 可操作非 member 的对象；最小必要字段。
        self.assertEqual(len(obj["links"]), 1, obj["links"])
        link = obj["links"][0]
        self.assertEqual(set(link), {"link_id", "direction", "relation", "other_object_id", "other_object_type",
                                     "other_type_label", "other_title", "other_version", "note", "confidence"})
        self.assertEqual((link["direction"], link["relation"], link["other_object_id"], link["other_object_type"],
                          link["other_type_label"], link["other_title"], link["other_version"]),
                         ("out", "related_to", self.second_id, "entity", "实体", "副条目", 2))
        self.assertEqual((link["note"], link["confidence"]), ("本群正常关系", 0.9))
        self.assertEqual((obj["children"], obj["parent"]), ([], None))
        self.assertEqual(obj["counts"], {"sources": 1, "aliases": 1, "links": 1, "children": 0}, obj["counts"])
        self.assertEqual(obj["truncated"], {"sources": False, "aliases": False, "links": False, "children": False})
        self.assertTrue({"restricted_sources_omitted", "restricted_relations_omitted",
                         "restricted_aliases_omitted"} <= set(obj["incomplete_reasons"]), obj["incomplete_reasons"])
        self.assertEqual(obj["blocked_operations"], ["merge", "split"])
        text = json.dumps(detailed, ensure_ascii=False)
        for forbidden in ("approved_by", "approved_at", "sharing_approved", "values_json",
                          "别群私有别名", "msg-b-secret", "别群受限原话", "跨群受限关系备注",
                          "别群秘密条目", "别群秘密摘要", "受限成员关系备注", "受限成员私密简介"):
            self.assertNotIn(forbidden, text)
        # 干净且来源可用的对象完整可操作：merge 有同类兼容对象、split 有本对象可见有效来源。
        clean = self._json(self._api("object_detail", object_id=self.clean))["object"]
        self.assertEqual(clean["fields"], {"canonical_name": "干净条目", "entity_type": "procedure",
                                           "domain": "研发", "summary": "干净摘要", "detail": ""})
        self.assertEqual(len(clean["sources"]), 1); self.assertEqual(clean["sources"][0]["msg_uid"], "msg-a-ok")
        self.assertEqual((clean["aliases"], clean["links"], clean["children"], clean["parent"]),
                         ([], [], [], None))
        self.assertEqual(clean["counts"], {"sources": 1, "aliases": 0, "links": 0, "children": 0})
        self.assertEqual((clean["incomplete"], clean["incomplete_reasons"], clean["blocked_operations"],
                          clean["reorganizable"]), (False, [], [], {"merge": True, "split": True}))
        # 作品：白名单业务字段；可见作者只给安全引用；子项为 active 章节。
        work = self._json(self._api("object_detail", object_id=self.work))["object"]
        self.assertEqual(work["fields"], {
            "title": "合成作品", "work_type": "novel", "author_object_id": self.member,
            "overview": "作品概述正文", "worldview_summary": "世界观摘要",
        })
        self.assertEqual(work["author"], {"object_id": self.member, "display_name": "群内合成甲", "version": 1})
        self.assertEqual([(c["object_id"], c["object_type"], c["type_label"], c["version"], c["title"], c["order_no"], c["char_count"])
                          for c in work["children"]],
                         [(self.chapter, "chapter", "章节", 1, "第一章", 1.0, 0),
                          (self.long_chapter, "chapter", "章节", 1, "长章节", 2.0, 0)])
        for child in work["children"]:
            self.assertEqual(set(child), {"object_id", "object_type", "type_label", "version", "title", "order_no",
                                          "chapter_summary", "char_count"})
        self.assertEqual(work["counts"]["children"], 2)
        self.assertEqual((work["incomplete"], work["reorganizable"], work["blocked_operations"]),
                         (False, {"merge": True, "split": False}, []))
        self.assertNotIn("wxid_member", json.dumps(work, ensure_ascii=False))
        self.assertNotIn("成员私密简介", json.dumps(work, ensure_ascii=False))
        # 受限作者：不返回受限成员编号/资料，标 incomplete 并阻断不安全操作。
        restricted_work = self._json(self._api("object_detail", object_id=self.restricted_work))["object"]
        self.assertNotIn("author_object_id", restricted_work["fields"])
        self.assertIsNone(restricted_work["author"])
        self.assertTrue(restricted_work["incomplete"], restricted_work)
        self.assertIn("author_reference_restricted", restricted_work["incomplete_reasons"])
        self.assertEqual((restricted_work["reorganizable"], restricted_work["blocked_operations"]),
                         ({"merge": False, "split": False}, ["merge", "split"]))
        restricted_text = json.dumps(restricted_work, ensure_ascii=False)
        for secret in ("受限成员", "受限成员私密简介", "wxid_hidden"):
            self.assertNotIn(secret, restricted_text)
        # 章节：字段白名单与父项安全子集。
        chapter = self._json(self._api("object_detail", object_id=self.chapter))["object"]
        self.assertEqual(chapter["fields"], {
            "work_object_id": self.work, "order_no": 1.0, "title": "第一章", "content": "第一章正文内容",
            "chapter_summary": "章节摘要", "char_count": 0,
        })
        self.assertEqual(chapter["parent"], {"object_id": self.work, "object_type": "work", "type_label": "作品",
                                             "version": 1, "title": "合成作品"})
        self.assertEqual(chapter["children"], [])
        self.assertEqual((chapter["incomplete"], chapter["reorganizable"]), (False, {"merge": True, "split": True}))
        # 超长正文字段截断但标明 incomplete，普通表单不得当完整材料覆盖。
        long_ch = self._json(self._api("object_detail", object_id=self.long_chapter))["object"]
        self.assertEqual(long_ch["fields"]["content"], "长" * 4000)
        content_item = [x for x in long_ch["field_items"] if x["name"] == "content"][0]
        self.assertEqual((content_item["truncated"], content_item["length"]), (True, 4500))
        self.assertTrue(long_ch["incomplete"]); self.assertIn("field_truncated:content", long_ch["incomplete_reasons"])
        self.assertEqual((long_ch["reorganizable"], long_ch["blocked_operations"]),
                         ({"merge": False, "split": False}, ["merge", "split"]))
        # 长来源正文截断同样标 incomplete。
        long_src = self._json(self._api("object_detail", object_id=self.long_source))["object"]
        ls = long_src["sources"][0]
        self.assertEqual((len(ls["content"]), ls["content_length"], ls["content_truncated"]), (1000, 1200, True))
        self.assertTrue(long_src["incomplete"]); self.assertIn("source_content_truncated", long_src["incomplete_reasons"])
        self.assertEqual(long_src["reorganizable"], {"merge": False, "split": False})
        # 记录：对象字段与模板自定义值分开，不让自定义同名键覆盖内部键；不返回 values_json/原样子表。
        record = self._json(self._api("object_detail", object_id=self.record))["object"]
        self.assertEqual(record["type_label"], "通用记录")
        self.assertEqual(record["template"], {"template_id": self.template_id, "template_version": 1})
        self.assertEqual(record["fields"], {
            "template_id": self.template_id, "template_version": 1, "title": "交接记录", "summary": "交接摘要",
        })
        self.assertEqual(record["values"], {"owner": "合成甲", "status": "草案", "handover": self.second_id})
        self.assertEqual([x["name"] for x in record["field_items"]],
                         ["template_id", "template_version", "title", "summary"])
        self.assertNotIn("values_json", record["fields"])
        value_items = {x["name"]: x for x in record["value_items"]}
        self.assertEqual((value_items["owner"]["label"], value_items["owner"]["value"]), ("负责人", "合成甲"))
        self.assertEqual((value_items["status"]["label"], value_items["status"]["value"]), ("状态", "草案"))
        self.assertEqual((value_items["handover"]["label"], value_items["handover"]["value"], value_items["handover"]["kind"]),
                         ("关联词条", self.second_id, "object_ref"))
        field_items = {x["name"]: x for x in record["field_items"]}
        self.assertTrue(field_items["template_id"]["immutable"]); self.assertTrue(field_items["template_version"]["immutable"])
        self.assertFalse(field_items["title"]["immutable"]); self.assertFalse(field_items["summary"]["immutable"])
        self.assertFalse(record["incomplete"], record)
        self.assertTrue(record["reorganizable"]["merge"], record)
        self.assertFalse(record["reorganizable"]["split"], record)
        restricted_rec = self._json(self._api("object_detail", object_id=self.restricted_record))["object"]
        self.assertEqual(restricted_rec["fields"]["title"], "受限引用记录")
        self.assertIsNone(restricted_rec["values"]["handover"])
        rec_item = {x["name"]: x for x in restricted_rec["value_items"]}["handover"]
        self.assertTrue(rec_item.get("restricted"), rec_item)
        self.assertTrue(restricted_rec["incomplete"]); self.assertIn("record_reference_restricted", restricted_rec["incomplete_reasons"])
        self.assertEqual((restricted_rec["reorganizable"], restricted_rec["blocked_operations"]),
                         ({"merge": False, "split": False}, ["merge", "split"]))
        rr_text = json.dumps(restricted_rec, ensure_ascii=False)
        for secret in ("别群秘密条目", "别群秘密摘要"): self.assertNotIn(secret, rr_text)
        self.assertNotIn(str(self.other_entity), json.dumps(restricted_rec["values"], ensure_ascii=False))
        # 其余类型白名单。
        meme = self._json(self._api("object_detail", object_id=self.meme))["object"]
        self.assertEqual(meme["fields"], {"term": "蓝鲸暗号", "domain": "群聊", "meaning": "群内梗含义",
                                          "usage_context": "合成群聊", "origin_summary": "来源合成"})
        episode = self._json(self._api("object_detail", object_id=self.episode))["object"]
        self.assertEqual(episode["fields"], {"start_ts_ms": 1766100000000, "end_ts_ms": 1766100600000,
                                             "topic_title": "话题回顾", "summary": "话题摘要", "transcript": "话题记录原文"})
        # 越权/归档/失效父项/同群他账号模板记录：统一 404 不泄露对象内容。
        for denied in (self.other_entity, self.hidden_member, self.archived, self.archived_work,
                       self.orphan_chapter, self.foreign_record, 99999999):
            response = self._api("object_detail", object_id=denied)
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(response.json()["code"], "not_found")
            for secret in ("别群秘密条目", "别群秘密摘要", "受限成员", "受限成员私密简介", "已归档条目",
                           "归档摘要", "已归档作品", "失父章节", "第三账号记录", "别账号模板摘要"):
                self.assertNotIn(secret, response.text)
        for bad_id in ("abc", 0, -1, True, 2**63):
            bad = self._api("object_detail", object_id=bad_id)
            self.assertEqual(bad.status_code, 400, bad.text)
            self.assertEqual(bad.json()["code"], "invalid_object_id")
        # 同群换账号：第三账号只看到自己模板的记录，看不到当前账号模板；共享的同群对象仍可见。
        third_list = self._json(self._post("/api/reorg/objects", {"account": self.third_acct, "room": self.group}))
        third_ids = {int(x["object_id"]) for x in third_list["items"]}
        self.assertIn(self.foreign_record, third_ids)
        self.assertNotIn(self.record, third_ids); self.assertNotIn(self.restricted_record, third_ids)
        self.assertTrue({self.main, self.second_id, self.work, self.chapter} <= third_ids)
        self.assertEqual(self._post("/api/reorg/object_detail", {"account": self.third_acct, "room": self.group, "object_id": self.record}).status_code, 404)
        self.assertEqual(self._post("/api/reorg/object_detail", {"account": self.third_acct, "room": self.group, "object_id": self.foreign_record}).status_code, 200)
        # 切到别群凭据只看到别群：本群对象 404。
        cross = self._post("/api/reorg/object_detail", {"account": self.other_acct, "room": self.other_group, "object_id": self.main})
        self.assertEqual(cross.status_code, 404, cross.text); self.assertNotIn("主条目", cross.text)
        other_list = self._json(self._post("/api/reorg/objects", {"account": self.other_acct, "room": self.other_group}))
        self.assertEqual({int(x["object_id"]) for x in other_list["items"]}, {self.other_entity})
        self.assertEqual(self.world.execute("PRAGMA data_version").fetchone()[0], version_before, "只读选择器不得写权威库")

    def _detail_obj(self, oid):
        response = self._api("object_detail", object_id=oid)
        return self._json(response)["object"], response.text

    def test_detail_validates_scalar_and_list_object_refs_against_operability(self):
        valid, _text = self._detail_obj(self.list_valid_record)
        self.assertEqual(valid["values"]["related"], [self.other_owned_record, self.chapter])
        self.assertFalse(valid["incomplete"], valid["incomplete_reasons"])
        valid_item = {x["name"]: x for x in valid["value_items"]}["related"]
        self.assertEqual(valid_item["kind"], "list")
        self.assertFalse(valid_item.get("restricted", False)); self.assertFalse(valid_item.get("invalid", False))
        # 标量 object_ref：同群 active 但模板归他账号的 record、父作品失效的 chapter 都必须受限。
        for oid, target, secret_title in (
                (self.scalar_foreign_record, self.foreign_record, "第三账号记录"),
                (self.scalar_orphan_record, self.orphan_chapter, "失父章节")):
            obj, text = self._detail_obj(oid)
            self.assertIsNone(obj["values"]["handover"], obj["values"])
            item = {x["name"]: x for x in obj["value_items"]}["handover"]
            self.assertTrue(item.get("restricted"), item)
            self.assertIsNone(item["value"])
            self.assertNotIn("length", item)
            self.assertTrue(obj["incomplete"], obj)
            self.assertIn("record_reference_restricted", obj["incomplete_reasons"])
            self.assertEqual((obj["reorganizable"], obj["blocked_operations"]),
                             ({"merge": False, "split": False}, ["merge", "split"]))
            payload = json.dumps({"values": obj["values"], "value_items": obj["value_items"]}, ensure_ascii=False)
            self.assertNotIn(str(target), payload)
            self.assertNotIn(secret_title, text)
        # 列表 item_type=object_ref：混入任一受限项则整项不返回值/不泄露长度，只标 incomplete。
        obj, text = self._detail_obj(self.list_restricted_record)
        self.assertIsNone(obj["values"]["related"], obj["values"])
        item = {x["name"]: x for x in obj["value_items"]}["related"]
        self.assertTrue(item.get("restricted"), item)
        self.assertIsNone(item["value"])
        self.assertNotIn("length", item); self.assertNotIn("truncated", item)
        self.assertTrue(obj["incomplete"], obj)
        self.assertIn("record_reference_restricted", obj["incomplete_reasons"])
        self.assertEqual((obj["reorganizable"], obj["blocked_operations"]),
                         ({"merge": False, "split": False}, ["merge", "split"]))
        payload = json.dumps({"values": obj["values"], "value_items": obj["value_items"]}, ensure_ascii=False)
        for target in (self.other_owned_record, self.foreign_record, self.orphan_chapter, self.second_id):
            self.assertNotIn(str(target), payload)
        for secret in ("第三账号记录", "失父章节", "失父章节正文", "第三账号模板"):
            self.assertNotIn(secret, text)

    def test_detail_marks_corrupt_or_unrecognized_record_values_incomplete_without_raw_leak(self):
        blocked = {"merge": False, "split": False}
        # 损坏 JSON：不得当作空值完整，也不能原样回显。
        obj, text = self._detail_obj(self.corrupt_json_record)
        self.assertEqual((obj["values"], obj["value_items"]), ({}, []))
        self.assertTrue(obj["incomplete"], obj)
        self.assertIn("record_values_invalid", obj["incomplete_reasons"])
        self.assertEqual((obj["reorganizable"], obj["blocked_operations"]), (blocked, ["merge", "split"]))
        self.assertNotIn("secret-corrupt-json", text); self.assertNotIn("bad-json-secret-corrupt-json", text)
        # 逐字段校验标量/列表：类型错误都不得原样输出，标 invalid 且不伪装完整。
        obj, text = self._detail_obj(self.corrupt_scalar_record)
        names = ("owner", "status", "handover", "related")
        self.assertEqual(set(obj["values"]), set(names))
        items = {x["name"]: x for x in obj["value_items"]}
        for name in names:
            self.assertIsNone(obj["values"][name], (name, obj["values"]))
            self.assertTrue(items[name].get("invalid"), (name, items[name]))
            self.assertIsNone(items[name]["value"])
            self.assertNotIn("length", items[name])
            self.assertIn("record_value_invalid:" + name, obj["incomplete_reasons"])
        self.assertTrue(obj["incomplete"], obj)
        self.assertEqual((obj["reorganizable"], obj["blocked_operations"]), (blocked, ["merge", "split"]))
        for raw in ("SYNTHETIC_secret-owner-raw", "secret-status-raw", "secret-handover-raw", "secret-related-raw"):
            self.assertNotIn(raw, text)
        # 模板未定义键不回显、不静默算完整。
        obj, text = self._detail_obj(self.corrupt_extra_record)
        self.assertEqual(obj["values"], {"owner": "合成甲", "status": "草案"})
        self.assertNotIn("unexpected", obj["values"])
        self.assertTrue(obj["incomplete"], obj)
        self.assertIn("record_values_unrecognized_fields", obj["incomplete_reasons"])
        self.assertEqual((obj["reorganizable"], obj["blocked_operations"]), (blocked, ["merge", "split"]))
        self.assertNotIn("secret-extra-raw", text)
        # 缺必填字段不补默认、不假装空值完整。
        obj, text = self._detail_obj(self.corrupt_missing_record)
        self.assertEqual(obj["values"], {"owner": "合成甲"})
        self.assertNotIn("status", obj["values"])
        self.assertTrue(obj["incomplete"], obj)
        self.assertIn("record_values_missing_required", obj["incomplete_reasons"])
        self.assertEqual((obj["reorganizable"], obj["blocked_operations"]), (blocked, ["merge", "split"]))



    def _trace_statements(self, fn):
        statements = []
        self.world.set_trace_callback(statements.append)
        try:
            result = fn()
        finally:
            self.world.set_trace_callback(None)
        return result, statements

    def test_sql_paging_large_set_bounded_query_count_and_alias_exists(self):
        from wxbot_studio.admin import data_reorg
        base_entities = {self.main, self.second_id, self.clean, self.long_source}
        new_ids = []
        with repo.transaction(self.world):
            # repo-created fixtures use the wall clock. Anchor their age so the
            # newer fixed-date paging batch stays newer on every execution date.
            marks = ",".join("?" for _ in base_entities)
            self.world.execute("UPDATE objects SET created_at=?,updated_at=? WHERE id IN (" + marks + ")",
                               (TS, TS, *sorted(base_entities)))
            for i in range(120):
                updated = "2026-12-21T00:%02d:%02dZ" % (i // 60, i % 60)
                cur = self.world.execute(
                    "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)",
                    (self.group, updated, updated))
                oid = int(cur.lastrowid)
                self.world.execute(
                    "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary,detail) VALUES(?,?,?,?,?,?,?)",
                    (oid, self.group, "规模条目%03d" % i, "procedure", "研发", "规模摘要%03d" % i,
                     "规模隐藏详情%03d" % i))
                self.world.execute(
                    "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    ("别名编号%03d" % i, oid, self.group, "substring", 1, updated, updated))
                new_ids.append(oid)
        expected_entities = base_entities | set(new_ids)
        # 查询量：唯一别名命中，一条 SQL 里 EXISTS 过滤，不按未命中对象逐个查别名；分页由 SQL LIMIT/OFFSET。
        def alias_call():
            return data_reorg.list_objects(
                self.world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                object_type="entity", query="别名编号017", page=1, page_size=20)
        result, trace = self._trace_statements(alias_call)
        self.assertEqual(result["total"], 1, result)
        self.assertEqual([int(x["object_id"]) for x in result["items"]], [new_ids[17]])
        self.assertLess(len(trace), 45, trace)
        self.assertTrue(any("EXISTS (SELECT 1 FROM aliases" in stmt for stmt in trace), trace)
        self.assertTrue(any("LIMIT" in stmt and "OFFSET" in stmt for stmt in trace), trace)
        self.assertFalse(any("规模隐藏详情" in stmt for stmt in trace), "查询不应扫描未展示 detail 正文")
        # 无命中时不在 Python 里遍历全群，也不产生每行别名查询。
        def miss_call():
            return data_reorg.list_objects(
                self.world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                object_type="entity", query="完全不存在匹配词", page=1, page_size=20)
        miss, miss_trace = self._trace_statements(miss_call)
        self.assertEqual((miss["total"], miss["items"], miss["pages"], miss["more"]), (0, [], 1, False))
        self.assertLess(len(miss_trace), 20, miss_trace)
        # 标题 / 实际展示短摘要命中；未展示 detail 不命中。
        for term in ("规模条目017", "规模摘要017"):
            hit = self._json(self._api("objects", object_type="entity", query=term))
            self.assertEqual([int(x["object_id"]) for x in hit["items"]], [new_ids[17]], term)
        hidden = self._json(self._api("objects", object_type="entity", query="规模隐藏详情017"))
        self.assertEqual((hidden["total"], hidden["items"]), (0, []))
        # 大集合页边界与非查询列表统一排序（updated_at DESC, object_id DESC）。
        total = len(expected_entities)
        pages = (total + 49) // 50
        union = set()
        first_page = second_page = last_page = None
        for page_no in range(1, pages + 1):
            page = data_reorg.list_objects(
                self.world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                object_type="entity", page=page_no, page_size=50)
            self.assertEqual((page["total"], page["pages"], page["page"], page["page_size"]),
                             (total, pages, page_no, 50), page)
            self.assertEqual(page["more"], page_no < pages)
            self.assertEqual(page["next_page"], page_no + 1 if page_no < pages else None)
            ids_on_page = [int(x["object_id"]) for x in page["items"]]
            union.update(ids_on_page)
            if page_no == 1: first_page = ids_on_page
            if page_no == 2: second_page = ids_on_page
            if page_no == pages: last_page = ids_on_page
        self.assertEqual(union, expected_entities)
        self.assertEqual((len(first_page), len(second_page), len(last_page)), (50, 50, total - 100))
        self.assertEqual(first_page, list(reversed(new_ids[70:120])), "第一页应为最新 50 条，SQL 排序而非全量 Python 排序")
        self.assertEqual(second_page, list(reversed(new_ids[20:70])))
        self.assertEqual(set(last_page), set(new_ids[:20]) | base_entities)
        self.assertEqual(data_reorg.list_objects(
            self.world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
            object_type="entity", page=pages + 5, page_size=50)["items"], [])


    def test_huge_page_returns_empty_page_without_binding_out_of_range_offset(self):
        from wxbot_studio.admin import data_reorg
        huge = 10 ** 30
        data = self._json(self._api("objects", page=huge, page_size=50))
        self.assertEqual((data["items"], data["more"], data["next_page"]), ([], False, None))
        self.assertEqual((data["page"], data["page_size"], data["total"], data["pages"]),
                         (huge, 50, len(self.all_ids), 1))
        statements = []
        self.world.set_trace_callback(statements.append)
        try:
            direct = data_reorg.list_objects(
                self.world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                page=huge, page_size=50)
        finally:
            self.world.set_trace_callback(None)
        self.assertEqual((direct["items"], direct["more"], direct["next_page"]), ([], False, None))
        self.assertFalse(any("OFFSET" in stmt for stmt in statements), statements)

    def test_chapter_merge_counts_query_is_limited_to_current_page_parents(self):
        from wxbot_studio.admin import data_reorg
        # 当前页只有 entity：不应执行全群作品章节 GROUP BY 计数查询。
        statements = []
        self.world.set_trace_callback(statements.append)
        try:
            entities = data_reorg.list_objects(
                self.world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                object_type="entity", page=1, page_size=5)
        finally:
            self.world.set_trace_callback(None)
        self.assertEqual(len(entities["items"]), 4)
        offenders = [stmt for stmt in statements if "GROUP BY c.work_object_id" in stmt]
        self.assertEqual(offenders, [], offenders)
        # 当前页有 chapter：仅按本页 chapter 实际需要的父作品集合 IN(...) 聚合，且能力仍正确。
        statements = []
        self.world.set_trace_callback(statements.append)
        try:
            chapters = data_reorg.list_objects(
                self.world, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                object_type="chapter", page=1, page_size=2)
        finally:
            self.world.set_trace_callback(None)
        items = {int(x["object_id"]): x for x in chapters["items"]}
        self.assertEqual(set(items), {self.chapter, self.long_chapter})
        self.assertTrue(items[self.chapter]["reorganizable"]["merge"], items[self.chapter])
        parent_statements = [stmt for stmt in statements if "GROUP BY c.work_object_id" in stmt]
        self.assertEqual(len(parent_statements), 1, parent_statements)
        self.assertIn("c.work_object_id IN", parent_statements[0], parent_statements[0])



    def test_query_matches_only_title_and_actual_displayed_summary(self):
        tail = int(repo.create_object(self.world, "entity", self.group, {
            "canonical_name": "尾端摘要条目", "entity_type": "procedure", "domain": "研发",
            "summary": "展示前缀" + "甲" * 140 + "尾端密语", "detail": "未展示详情尾端密语"}))
        shown = self._json(self._api("objects", object_type="entity", query="展示前缀"))
        self.assertEqual([int(x["object_id"]) for x in shown["items"]], [tail])
        item = shown["items"][0]
        self.assertTrue(item["subtitle"].startswith("展示前缀"), item["subtitle"])
        self.assertNotIn("尾端密语", item["subtitle"])
        self.assertEqual(len(item["subtitle"]), 121)
        self.assertEqual(self._json(self._api("objects", object_type="entity", query="尾端密语"))["total"], 0)
        self.assertEqual(self._json(self._api("objects", object_type="entity", query="未展示详情尾端密语"))["total"], 0)

    def test_object_detail_links_are_visibility_counted_and_db_truncated_to_200(self):
        from wxbot_studio.admin import data_reorg
        target_ids = []
        with repo.transaction(self.world):
            cur = self.world.execute(
                "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)",
                (self.group, TS, TS))
            hub = int(cur.lastrowid)
            self.world.execute(
                "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary,detail) VALUES(?,?,?,?,?,?,?)",
                (hub, self.group, "链接枢纽", "procedure", "研发", "枢纽摘要", "枢纽隐藏详情"))
            for i in range(205):
                cur = self.world.execute(
                    "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)",
                    (self.group, TS, TS))
                oid = int(cur.lastrowid)
                self.world.execute(
                    "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary,detail) VALUES(?,?,?,?,?,?,?)",
                    (oid, self.group, "链接目标%03d" % i, "procedure", "研发", "目标摘要%03d" % i, "目标隐藏正文" * 30))
                target_ids.append(oid)
            # 受限链接先插入（更小 link id）：必须在数据库计数/截断前被过滤，不能挤掉可见关系或泄露。
            self.world.execute(
                "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,?,?)",
                (hub, "related_to", self.other_entity, "受限跨群关系备注", 1.0, TS))
            self.world.execute(
                "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,?,?)",
                (hub, "mentions", self.hidden_member, "受限成员关系备注", 1.0, TS))
            self.world.execute(
                "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,?,?)",
                (hub, "related_to", self.archived, "受限归档关系备注", 1.0, TS))
            for oid in target_ids:
                self.world.execute(
                    "INSERT INTO links(src_object_id,relation,dst_object_id,note,confidence,created_at) VALUES(?,?,?,?,?,?)",
                    (hub, "related_to", oid, "可见关系", 1.0, TS))
        def detail_call():
            return data_reorg.object_detail(self.world, self.scope, hub, account_scope_id=self.acct, group_scope_id=self.group)
        result, trace = self._trace_statements(detail_call)
        obj = result["object"]
        self.assertEqual(obj["counts"]["links"], 205, obj["counts"])
        self.assertEqual(len(obj["links"]), 200)
        self.assertTrue(obj["truncated"]["links"])
        self.assertIn("links_truncated", obj["incomplete_reasons"])
        self.assertIn("restricted_relations_omitted", obj["incomplete_reasons"])
        self.assertEqual((obj["reorganizable"], obj["blocked_operations"]),
                         ({"merge": False, "split": False}, ["merge", "split"]))
        self.assertEqual([int(x["other_object_id"]) for x in obj["links"]], target_ids[:200],
                         "应先过滤可见性/计数，再按 link id 数据库截断 200，不受更早的受限链接影响")
        self.assertEqual(obj["links"][0]["other_title"], "链接目标000")
        self.assertEqual(obj["links"][0]["other_object_type"], "entity")
        payload = json.dumps(obj, ensure_ascii=False)
        for secret in ("别群秘密条目", "受限成员", "受限成员关系备注", "受限跨群关系备注", "受限归档关系备注", "已归档条目"):
            self.assertNotIn(secret, payload)
        for restricted_id in (self.other_entity, self.hidden_member, self.archived):
            self.assertNotIn(restricted_id, {int(x["other_object_id"]) for x in obj["links"]})
        # 查询量不随关系数线性增长：不逐条查对端、不逐条加载整份对端正文。
        self.assertLess(len(trace), 70, trace)
        entity_selects = [stmt for stmt in trace if "FROM entities" in stmt]
        self.assertLessEqual(len(entity_selects), 10, entity_selects)
        self.assertNotIn("目标隐藏正文", payload, "列表/关系装配不得加载对端整份正文")


    def test_scope_and_authorization_are_rechecked_and_readonly_never_creates_db(self):
        from wxbot_studio.admin import data_reorg
        from wxbot_studio.admin.routers import reorg as reorg_router
        from wxbot_studio.ontology import reorganization as rz
        self.assertEqual(self._api("objects").status_code, 200)
        self.assertEqual(self._api("object_detail", object_id=self.main).status_code, 200)
        # 授权在成功读取之后被撤销：即使持有旧 ScopeSet，数据层每次也重新解析并拒绝。
        self.world.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,))
        try:
            for action, body in (("objects", {}), ("object_detail", {"object_id": self.main})):
                denied = self._api(action, **body)
                self.assertEqual(denied.status_code, 403, denied.text)
                self.assertEqual(denied.json()["code"], "scope_denied")
                self.assertNotIn("主条目", denied.text)
            with self.assertRaises(rz.ReorgError) as ctx:
                data_reorg.list_objects(self.world, self.scope)
            self.assertEqual((ctx.exception.code, ctx.exception.status), ("scope_denied", 403))
            with self.assertRaises(rz.ReorgError) as ctx2:
                data_reorg.object_detail(self.world, self.scope, object_id=self.main)
            self.assertEqual((ctx2.exception.code, ctx2.exception.status), ("scope_denied", 403))
        finally:
            self.world.execute("UPDATE accounts SET enabled=1 WHERE scope_id=?", (self.acct,))
        # 群绑定失效同样拒绝；恢复后可用。
        self.world.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
        try:
            inactive = self._api("objects")
            self.assertEqual(inactive.status_code, 403, inactive.text)
            self.assertEqual(inactive.json()["code"], "scope_denied")
            self.assertEqual(self._api("object_detail", object_id=self.main).status_code, 403)
        finally:
            self.world.execute("UPDATE account_groups SET state='active' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group))
        recovered = self._json(self._api("objects", page_size=50))
        self.assertEqual({int(x["object_id"]) for x in recovered["items"]}, self.all_ids)
        # 缺少 account/room 或类型错误由授权层拒绝。
        for body in ({"account": self.acct}, {"room": self.group}, {"account": "x", "room": self.group}):
            bad = self._post("/api/reorg/objects", body)
            self.assertIn(bad.status_code, (400, 403), bad.text)
            self.assertNotIn("items", bad.json())
        # readonly=True 且不意外建库：缺失的 world 文件不得被连接创建。
        missing = self.tmp / "missing-world.db"
        self.assertFalse(missing.exists())
        raw = {
            "app": {"name": "r7-missing", "environment": "test", "timezone": "Asia/Shanghai"},
            "paths": {"world_db": str(missing), "index_db": str(self.tmp / "missing-index.db")},
            "admin": {"host": "127.0.0.1", "port": PORT, "access_token": "", "allowed_origins": [BASE]},
        }
        missing_cfg = Config(raw=raw, sources=(), base_dir=self.tmp)
        for action, body in (("objects", {}), ("object_detail", {"object_id": self.main})):
            with self.assertRaises(sqlite3.Error):
                reorg_router.dispatch(missing_cfg, action, {"account": self.acct, "room": self.group, **body})
            self.assertFalse(missing.exists(), "只读选择器不得意外创建 world 库")
            self.assertFalse((self.tmp / "missing-index.db").exists())


if __name__ == "__main__":
    unittest.main()
