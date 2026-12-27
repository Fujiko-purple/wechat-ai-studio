"""W2：开放分类的合并/拆分——保留身份与历史、统一预览、版本检查、人工审批、血缘与不回写知识。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.ontology import approval, classification_registry as registry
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


def _class_def(name, terms, *, aliases=None, retrieval=None, kinds=None):
    return {"schema_version": 1, "name": name, "aliases": aliases or [], "definition": name + "的用途边界",
            "include_when": "包含这些主题", "exclude_when": "闲聊", "positive_examples": ["例子A"], "negative_examples": ["例子B"],
            "retrieval_terms": retrieval or [], "match": {"kinds": kinds or ["entity"], "domains": [], "categories": [],
                                                           "any": terms, "all": [], "none": [], "include_refs": [], "exclude_ids": []}}


class ClassReorganization(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="w2-classes-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct, self.group = _binding(self.conn, "acct", "wx_bot", "room@chatroom")
        self.acct2, self.group2 = _binding(self.conn, "acct2", "wx_bot2", "room2@chatroom")
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.scope2 = resolve_scope_set(self.gid, self.acct2, self.group2)
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(1,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(1,?,'研发交接记录','procedure','研发','发布前逐项核对交接清单与回滚步骤')", (self.group,))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(2,'entity',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(2,?,'发布值班安排','procedure','研发','发布当天值班与上线窗口')", (self.group,))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(3,'work',?,'active',1,?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO works(object_id,scope_id,title,overview) VALUES(3,?,'发布手册','发布交接与上线流程')", (self.group,))
        self.conn.execute("INSERT INTO objects(id,object_type,scope_id,status,version,created_at,updated_at) VALUES(4,'entity',?,'active',1,?,?)", (self.group2, TS, TS))
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,summary) VALUES(4,?,'外群交接','article','其他群不可见交接')", (self.group2,))
        self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at) VALUES('上线交接清单',1,?,'exact',?,?)", (self.group, TS, TS))
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('u1',?,'wxid_a','甲','text','上线交接要逐项核对回滚步骤，发布值班也要看',1000,?)", (self.group, TS))
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,created_at) VALUES(1,'u1','evidence',?)", (TS,))

    def tearDown(self): self.conn.close()

    def _publish(self, definition, *, target=None, head=0):
        pre = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                           definition=definition, target_class_id=target, expected_head=head)
        sub = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                      definition=definition, target_class_id=target, expected_head=head,
                                      preview_token=pre["preview_token"], actor_id="t", rationale="发布/修订",
                                      review={"confirmed": True, "positive_example": "发布前核对什么", "negative_example": "今晚吃什么"})
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual(r.outcome, "success", (r, sub))
        return r.detail["class_id"], r.detail["version"]

    def _publish_class(self, definition):
        return self._publish(definition)[0]

    def _knowledge_snapshot(self):
        return {
            "objects": [tuple(r) for r in self.conn.execute("SELECT * FROM objects ORDER BY id")],
            "entities": [tuple(r) for r in self.conn.execute("SELECT * FROM entities ORDER BY object_id")],
            "works": [tuple(r) for r in self.conn.execute("SELECT * FROM works ORDER BY object_id")],
            "aliases": [tuple(r) for r in self.conn.execute("SELECT * FROM aliases ORDER BY id")],
            "sources": [tuple(r) for r in self.conn.execute("SELECT * FROM object_sources ORDER BY object_id,msg_uid,source_role")],
            "links": [tuple(r) for r in self.conn.execute("SELECT * FROM links ORDER BY id")],
        }

    def _settings_rows(self):
        return self.conn.execute("SELECT epoch,enabled,class_id,class_version,proposal_id FROM classification_settings ORDER BY epoch").fetchall()

    def test_merge_keeps_target_changes_version_and_retires_sources_with_lineage(self):
        c1 = self._publish_class(_class_def("交接类", ["交接"], aliases=["交接事项"], retrieval=["回滚步骤"]))
        c2 = self._publish_class(_class_def("发布类", ["发布"], aliases=["上线通知"], retrieval=["发布窗口"]))
        ws = self._knowledge_snapshot()
        before_epochs = self._settings_rows()
        preview = registry.merge_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                         target_class_id=c1, source_class_ids=[c2], expected_heads={c1: 1, c2: 1})
        self.assertEqual(preview["operation"], "merge"); self.assertEqual(preview["definition_origin"], "suggested")
        self.assertEqual(preview["definition"]["name"], "交接类")
        # 只继承来源类的别称/补查词；匹配规则保留目标，不自动并入来源规则或知识。
        self.assertIn("上线通知", preview["definition"]["aliases"]); self.assertIn("回滚步骤", preview["definition"]["retrieval_terms"])
        self.assertEqual(preview["definition"]["match"], _class_def("交接类", ["交接"])["match"])
        self.assertEqual(preview["impact"]["target"]["before"]["count"], 1)
        self.assertEqual(preview["impact"]["sources"][0]["before"]["count"] >= 1, True)
        self.assertEqual(preview["impact"]["sources"][0]["after"]["count"], 0)
        self.assertEqual(preview["impact"]["knowledge_objects_changed"], 0)
        self.assertEqual(preview["lineage_plan"][0]["source_class_id"], c2)
        # 提交必须由管理员确认定义；不能用旧预览令牌提交被修改的定义。
        with self.assertRaises(registry.ClassificationError) as ctx_no_def:
            registry.submit_merge(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                  source_class_ids=[c2], expected_heads={c1: 1, c2: 1}, definition=None,
                                  preview_token=preview["preview_token"], rationale="未确认定义")
        self.assertEqual(ctx_no_def.exception.code, "definition_required")
        edited = copy.deepcopy(preview["definition"]); edited["aliases"].append("发布交接"); edited["retrieval_terms"].append("值班")
        edited = registry.rules.normalize_definition(edited)
        consistent = registry.merge_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
                                            target_class_id=c1, source_class_ids=[c2], expected_heads={c1: 1, c2: 1}, definition=edited)
        tampered = copy.deepcopy(edited); tampered["aliases"].append("被篡改")
        with self.assertRaises(registry.ClassificationError) as ctx_stale:
            registry.submit_merge(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                  source_class_ids=[c2], expected_heads={c1: 1, c2: 1}, definition=tampered,
                                  preview_token=consistent["preview_token"], rationale="篡改定义")
        self.assertEqual(ctx_stale.exception.code, "preview_stale")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals WHERE action_type='merge_classification'").fetchone()[0], 0)
        # 版本基线错误/来源不存在/同目标均在预览阶段拒绝。
        with self.assertRaises(registry.ClassificationError) as ctx_head:
            registry.merge_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                   source_class_ids=[c2], expected_heads={c1: 1, c2: 99}, definition=edited)
        self.assertEqual(ctx_head.exception.code, "version_conflict")
        with self.assertRaises(registry.ClassificationError):
            registry.merge_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                   source_class_ids=[c1], expected_heads={c1: 1})
        # 提交只产生一个 pending 提案，多类统一审批前不改变任何分类。
        res = registry.submit_merge(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                    source_class_ids=[c2], expected_heads={c1: 1, c2: 1}, definition=edited,
                                    preview_token=consistent["preview_token"], actor_id="t", rationale="两类边界接近，合并保留交接类")
        self.assertTrue(res["created"]); pid = res["proposal_id"]
        self.assertEqual((registry.get_class(self.conn, c1, self.acct, self.group)["head_version"],
                          registry.get_class(self.conn, c2, self.acct, self.group)["status"]), (1, "active"))
        # 审批 scope 越权不落地。
        denied = approval.approve(self.conn, pid, allowed_scope_ids=[self.gid, self.acct, self.group2], actor_id="t")
        self.assertEqual((denied.outcome, denied.code), ("failed", "scope_denied"))
        self.assertEqual(self._settings_rows(), before_epochs)
        done = approval.approve(self.conn, pid, allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t", note="核对历史与影响后合并")
        self.assertEqual(done.outcome, "success", done)
        d = done.detail
        self.assertEqual((d["operation"], d["class_id"], d["version"], d["status"], d["merged_class_ids"]), ("merge", c1, 2, "active", [c2]))
        target = registry.get_class(self.conn, c1, self.acct, self.group)
        source = registry.get_class(self.conn, c2, self.acct, self.group)
        self.assertEqual((target["status"], target["head_version"], target["definition"]), ("active", 2, edited))
        self.assertEqual((source["status"], source["head_version"], source["class_id"]), ("retired", 2, c2))
        self.assertEqual(source["definition"]["name"], "发布类")  # 来源新版本保留自己的旧定义，不覆盖
        h2 = registry.history(self.conn, c2, self.acct, self.group)
        self.assertEqual([(h["version"], h["status"], h["action"]) for h in h2["history"]], [(2, "retired", "merge"), (1, "active", "publish")])
        self.assertEqual(h2["history"][-1]["definition"]["name"], "发布类")
        self.assertEqual(len(h2["lineage"]), 1)
        l = h2["lineage"][0]
        self.assertEqual((l["operation"], l["role"], l["source_class_id"], l["source_version"], l["target_class_id"], l["target_version"], l["proposal_id"]),
                         ("merge", "merged_into", c2, 1, c1, 2, pid))
        self.assertEqual([(h["version"], h["status"], h["action"]) for h in registry.history(self.conn, c1, self.acct, self.group)["history"]],
                         [(2, "active", "merge"), (1, "active", "publish")])
        # 原子 epoch：在原有发布历史上只增加 1 条，记录目标新版本与提案。
        after_epochs = self._settings_rows()
        self.assertEqual(len(after_epochs), len(before_epochs) + 1)
        self.assertEqual(tuple(after_epochs[-1]), (len(after_epochs), 0, c1, 2, pid))
        # 重复批准幂等拒绝：不再追加版本或血缘。
        again = approval.approve(self.conn, pid, allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual((again.outcome, again.code), ("failed", "not_pending"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM classification_lineage WHERE proposal_id=?", (pid,)).fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_class_versions WHERE class_id=?", (c1,)).fetchone()[0], 2)
        # 不自动移动知识、别名或来源；源正文/对象版本完全未变。
        self.assertEqual(self._knowledge_snapshot(), ws)

    def test_multi_class_merge_conflict_is_atomic_and_rolls_back_versions_and_epoch(self):
        c1 = self._publish_class(_class_def("交接头", ["交接"]))
        c2 = self._publish_class(_class_def("交接过程", ["交接"], aliases=["流程"]))
        c3 = self._publish_class(_class_def("交接复核", ["交接"], aliases=["复核"]))
        pre = registry.merge_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                     source_class_ids=[c2, c3], expected_heads={c1: 1, c2: 1, c3: 1})
        edited = copy.deepcopy(pre["definition"]); edited["name"] = "研发交接总类"; edited = registry.rules.normalize_definition(edited)
        pre2 = registry.merge_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                      source_class_ids=[c2, c3], expected_heads={c1: 1, c2: 1, c3: 1}, definition=edited)
        res = registry.submit_merge(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                    source_class_ids=[c2, c3], expected_heads={c1: 1, c2: 1, c3: 1}, definition=edited,
                                    preview_token=pre2["preview_token"], rationale="三类合并为一个逻辑操作")
        pid = res["proposal_id"]
        # 提交后其中一个来源类被并发修订：批准必须在同一事务里发现版本冲突并完整回滚。
        changed = copy.deepcopy(_class_def("交接复核", ["交接"], aliases=["复核", "二次确认"]))
        self._publish(changed, target=c3, head=1)
        versions_before = self.conn.execute("SELECT COUNT(*) FROM semantic_class_versions").fetchone()[0]
        lineage_before = self.conn.execute("SELECT COUNT(*) FROM classification_lineage").fetchone()[0]
        epoch_before = self.conn.execute("SELECT COUNT(*) FROM classification_settings").fetchone()[0]
        conflict = approval.approve(self.conn, pid, allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual(conflict.outcome, "conflict"); self.assertEqual(conflict.code, "version_conflict")
        self.assertEqual(self.conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0], "conflict")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_class_versions").fetchone()[0], versions_before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM classification_lineage").fetchone()[0], lineage_before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM classification_settings").fetchone()[0], epoch_before)
        self.assertEqual(registry.get_class(self.conn, c1, self.acct, self.group)["head_version"], 1)
        self.assertEqual(registry.get_class(self.conn, c2, self.acct, self.group)["head_version"], 1)
        self.assertEqual(registry.get_class(self.conn, c3, self.acct, self.group)["head_version"], 2)
        self.assertEqual(registry.get_class(self.conn, c1, self.acct, self.group)["status"], "active")
        # 旧 head 的提交也被拒绝；重复处理同一冲突提案不再改动。
        with self.assertRaises(registry.ClassificationError) as ctx:
            registry.submit_merge(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, target_class_id=c1,
                                  source_class_ids=[c2, c3], expected_heads={c1: 1, c2: 1, c3: 1}, definition=edited,
                                  preview_token=pre2["preview_token"], rationale="过期基线")
        self.assertEqual(ctx.exception.code, "version_conflict")
        self.assertEqual(approval.approve(self.conn, pid, allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t").code, "not_pending")

    def test_split_creates_new_stable_ids_retains_source_and_optional_active_or_retired(self):
        c1 = self._publish_class(_class_def("研发交接总览", ["交接"], aliases=["总览"], retrieval=["回滚步骤", "发布"]))
        ws = self._knowledge_snapshot()
        src_new = _class_def("研发交接总览", ["交接", "回滚"], aliases=["总览"], retrieval=["回滚步骤"])
        new_defs = [_class_def("交接记录类", ["交接"], aliases=["交接单"]), _class_def("发布交接类", ["发布"], aliases=["上线发布"])]
        # 版本预期错误在预览层拒绝。
        with self.assertRaises(registry.ClassificationError) as ctx_ver:
            registry.split_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, source_class_id=c1,
                                   expected_head=9, source_status="retired", source_definition=src_new, new_definitions=new_defs)
        self.assertEqual(ctx_ver.exception.code, "version_conflict")
        pre = registry.split_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, source_class_id=c1,
                                     expected_head=1, source_status="retired", source_definition=src_new, new_definitions=new_defs)
        self.assertEqual(pre["operation"], "split"); self.assertEqual(pre["source_class_id"], c1)
        self.assertEqual(pre["status_changes"][0]["to"], "retired")
        self.assertEqual([n["name"] for n in pre["new_definitions"]], ["交接记录类", "发布交接类"])
        self.assertEqual(pre["impact"]["source"]["before"]["count"] >= 1, True)
        self.assertEqual(pre["impact"]["knowledge_objects_changed"], 0)
        self.assertEqual(len(pre["lineage_plan"]), 2)
        # 篡改新定义后旧令牌失效。
        tampered = copy.deepcopy(new_defs); tampered[1]["aliases"].append("篡改")
        with self.assertRaises(registry.ClassificationError) as ctx_stale:
            registry.split_submit_stub = None
            registry.submit_split(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, source_class_id=c1,
                                  expected_head=1, source_status="retired", source_definition=src_new, new_definitions=tampered,
                                  preview_token=pre["preview_token"], rationale="篡改")
        self.assertEqual(ctx_stale.exception.code, "preview_stale")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM proposals WHERE action_type='split_classification'").fetchone()[0], 0)
        # 重复名称在预览拒绝。
        dup = [copy.deepcopy(new_defs[0]), copy.deepcopy(new_defs[0])]
        with self.assertRaises(registry.ClassificationError) as ctx_dup:
            registry.split_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, source_class_id=c1,
                                   expected_head=1, source_status="retired", source_definition=src_new, new_definitions=dup)
        self.assertIn(ctx_dup.exception.code, ("schema_invalid", "invalid"))
        before_epochs = self._settings_rows()
        res = registry.submit_split(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, source_class_id=c1,
                                    expected_head=1, source_status="retired", source_definition=src_new, new_definitions=new_defs,
                                    preview_token=pre["preview_token"], actor_id="t", rationale="交接与发布需要独立分类")
        pid = res["proposal_id"]
        self.assertEqual(registry.get_class(self.conn, c1, self.acct, self.group)["head_version"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM semantic_classes").fetchone()[0], 1)
        done = approval.approve(self.conn, pid, allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual(done.outcome, "success", done)
        d = done.detail
        self.assertEqual((d["operation"], d["class_id"], d["version"], d["status"], len(d["new_classes"])), ("split", c1, 2, "retired", 2))
        new_ids = [x["class_id"] for x in d["new_classes"]]
        self.assertTrue(all(x > c1 for x in new_ids)); self.assertEqual(len(set(new_ids)), 2)
        src = registry.get_class(self.conn, c1, self.acct, self.group)
        src_norm = registry.rules.normalize_definition(src_new)
        self.assertEqual((src["status"], src["head_version"], src["definition"]), ("retired", 2, src_norm))
        hist = registry.history(self.conn, c1, self.acct, self.group)
        self.assertEqual([(h["version"], h["status"], h["action"]) for h in hist["history"]], [(2, "retired", "split"), (1, "active", "publish")])
        self.assertEqual(hist["history"][-1]["definition"]["name"], "研发交接总览")
        self.assertEqual([(l["target_class_id"], l["target_version"], l["source_version"], l["operation"], l["role"]) for l in hist["lineage"]],
                         [(new_ids[0], 1, 1, "split", "split_into"), (new_ids[1], 1, 1, "split", "split_into")])
        for idx, nid in enumerate(new_ids):
            n = registry.get_class(self.conn, nid, self.acct, self.group)
            self.assertEqual((n["status"], n["head_version"], n["definition"]["name"]), ("active", 1, new_defs[idx]["name"]))
            nh = registry.history(self.conn, nid, self.acct, self.group)
            self.assertEqual([(h["version"], h["status"], h["action"]) for h in nh["history"]], [(1, "active", "split")])
            self.assertEqual(nh["history"][0]["proposal_id"], pid)
        # epoch 仅增加一次，记录源分类新版本；重复批准幂等拒绝且不再新增类/版本/血缘。
        after_epochs = self._settings_rows()
        self.assertEqual(len(after_epochs), len(before_epochs) + 1)
        self.assertEqual(tuple(after_epochs[-1]), (len(after_epochs), 0, c1, 2, pid))
        counts = (self.conn.execute("SELECT COUNT(*) FROM semantic_classes").fetchone()[0],
                  self.conn.execute("SELECT COUNT(*) FROM semantic_class_versions").fetchone()[0],
                  self.conn.execute("SELECT COUNT(*) FROM classification_lineage").fetchone()[0])
        again = approval.approve(self.conn, pid, allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual((again.outcome, again.code), ("failed", "not_pending"))
        self.assertEqual(counts, (3, 4, 2))
        self.assertEqual(self._knowledge_snapshot(), ws)
        # 已停用的源不能再拆分。
        with self.assertRaises(registry.ClassificationError) as ctx_ret:
            registry.split_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, source_class_id=c1,
                                   expected_head=2, source_status="active", source_definition=src_new, new_definitions=new_defs)
        self.assertEqual(ctx_ret.exception.code, "source_retired")
        # 拆分后可选择源类保持 active：拆分一个新建类，验证 active 分支仍追加新版本并保留 lineage。
        keep_id = new_ids[0]
        active_def = copy.deepcopy(new_defs[0]); active_def["aliases"].append("交接单-保留")
        active_def = registry.rules.normalize_definition(active_def)
        one_new = [_class_def("交接归档类", ["交接", "归档"], aliases=["归档交接"])]
        p2 = registry.split_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, source_class_id=keep_id,
                                    expected_head=1, source_status="active", source_definition=active_def, new_definitions=one_new)
        s2 = registry.submit_split(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, source_class_id=keep_id,
                                   expected_head=1, source_status="active", source_definition=active_def, new_definitions=one_new,
                                   preview_token=p2["preview_token"], rationale="保留来源并拆出归档类")
        d2 = approval.approve(self.conn, s2["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="t")
        self.assertEqual(d2.outcome, "success", d2)
        kept = registry.get_class(self.conn, keep_id, self.acct, self.group)
        self.assertEqual((kept["status"], kept["head_version"], kept["definition"]["aliases"]), ("active", 2, ["交接单", "交接单-保留"]))
        kh = registry.history(self.conn, keep_id, self.acct, self.group)
        self.assertEqual([(h["version"], h["status"], h["action"]) for h in kh["history"]], [(2, "active", "split"), (1, "active", "split")])
        self.assertEqual(kh["lineage"][-1]["target_class_id"], d2.detail["new_classes"][0]["class_id"])
        # 旧分类身份与旧版本始终还在，列表含停用历史。
        ids = {c["class_id"] for c in registry.list_classes(self.conn, self.acct, self.group, include_retired=True)}
        self.assertTrue({c1, *new_ids, d2.detail["new_classes"][0]["class_id"]} <= ids)

    def test_merge_and_split_previews_ignore_other_groups_private_alias_on_shared_object(self):
        # 共享对象可在另一个群有私有称呼；合并/拆分预览的影响必须仍只按本群可见别名。
        cur = self.conn.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at)"
            " VALUES('entity',?,'active',1,?,?)", (self.gid, TS, TS))
        shared = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary)"
            " VALUES(?,?,'共享记录','procedure','研发','普通共享说明')", (shared, self.gid))
        self.conn.execute(
            "INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,created_at,updated_at)"
            " VALUES(?,?,?,'exact',?,?)", ("仅二群可见的私有暗号", shared, self.group2, TS, TS))
        term = "仅二群可见的私有暗号"
        target = self._publish_class(_class_def("交接目标边界", [term]))
        source = self._publish_class(_class_def("交接来源边界", [term]))
        merged = registry.merge_preview(
            self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
            target_class_id=target, source_class_ids=[source], expected_heads={target: 1, source: 1})
        self.assertEqual(merged["impact"]["target"]["before"]["count"], 0, merged["impact"]["target"]["before"])
        self.assertEqual(merged["impact"]["sources"][0]["before"]["count"], 0,
                         merged["impact"]["sources"][0]["before"])
        self.assertFalse(any(item["object_id"] == shared for item in merged["impact"]["target"]["before"]["sample"]))
        split = registry.split_preview(
            self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group,
            source_class_id=target, expected_head=1, source_status="active",
            source_definition=_class_def("交接目标边界", [term]),
            new_definitions=[_class_def("拆分新边界", [term])])
        self.assertEqual(split["impact"]["source"]["before"]["count"], 0, split["impact"]["source"]["before"])
        self.assertEqual(split["impact"]["new_classes"][0]["matched"]["count"], 0,
                         split["impact"]["new_classes"][0])


if __name__ == "__main__":
    unittest.main()
