"""R2 分类辅助检索底层：有界定向元数据池、共享预算与异常隔离（红→绿专项）。"""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.ontology import approval, classification_registry as registry, classification_rules as rules
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.search import classifications as cls
from wxbot_studio.search.candidate import RecallCandidate
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.storage import db, schema_world

TS = "2026-12-20T00:00:00Z"; TS_MS = 1766100000000


class TargetedMetadataPool(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="r2-search-"); self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn); self.gid = schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (TS,))
        self.acct = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", TS, TS))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (TS,))
        self.group = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (self.group, "room@chatroom", "测试群", TS, TS))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, TS))
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.filler_ids = [self._entity("杂项条目" + str(i), "与发布无关的日常内容" + str(i), "杂项") for i in range(110)]
        self.target = self._entity("上线回滚交接清单", "上线前逐项核对回滚步骤并确认负责人", "研发")
        self.assertEqual(self.target, 111, "目标应排在 96 项之后")
        self.defn_a = self._definition("回滚交接", "回滚步骤")
        self.class_a = self._publish(self.defn_a)
        self._enable()

    def tearDown(self):
        self.conn.close()

    def _entity(self, name, summary, domain):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)", (self.group, TS, TS))
        oid = int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (oid, self.group, name, "procedure", domain, summary))
        return oid

    def _definition(self, name, term, kinds=None):
        return {"schema_version": 1, "name": name, "aliases": [name], "definition": name + "相关说明",
                "include_when": name, "exclude_when": "闲聊", "positive_examples": [name], "negative_examples": ["今晚吃什么"],
                "retrieval_terms": [term],
                "match": {"kinds": list(kinds if kinds is not None else ["entity"]), "domains": [], "categories": [],
                          "any": [term], "all": [], "none": [], "include_refs": [], "exclude_ids": []}}

    def _publish(self, defn):
        pre = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=defn, target_class_id=None, expected_head=0)
        sub = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=defn, target_class_id=None, expected_head=0, preview_token=pre["preview_token"], actor_id="t", rationale="测试", review={"confirmed": True, "positive_example": "回滚步骤要点", "negative_example": "今晚吃什么"})
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(r.outcome, "success", r)
        return int(r.detail["class_id"])

    def _enable(self):
        st = registry.settings_state(self.conn, self.acct, self.group)
        registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=st["epoch"])

    def _plan(self, questions):
        needs = [{"key": "n" + str(i + 1), "subject": q, "question": q, "sources": ["entity"], "edition": None, "exclude_collections": [], "class_refs": []} for i, q in enumerate(questions)]
        return SearchPlan.model_validate({"intent": "work_lookup", "standalone_query": " ".join(questions), "target_types": ["entity"], "filters": {}, "need_web": False, "reason_code": "needs_handoff", "needs": needs})

    def _need(self, refs, question="上线前需要核对哪些回滚步骤"):
        return {"key": "n1", "subject": "上线前核对事项", "question": question, "sources": ["entity"], "edition": None, "exclude_collections": [], "class_refs": refs}

    def _local(self, plan):
        return plan.local_plans()[0][1]

    def _recall(self, requests):
        def call(q):
            requests.append(q)
            out = []
            for oid in (q.catalogue_ids or ()):
                row = self.conn.execute("SELECT object_type,version FROM objects WHERE id=?", (int(oid),)).fetchone()
                if row is None: continue
                out.append(RecallCandidate(channel="fts", identity="object:" + str(row[0]) + ":" + str(oid), scope_id=self.group, tier="B", object_type=str(row[0]), object_id=str(oid), title="回滚交接", snippet="回滚步骤必须逐项核对并签字", provenance={"source_version": int(row[1]), "source_type": str(row[0]), "parent_type": "object", "parent_id": str(oid), "snippet_source": "chapters.content", "span_start": 0, "span_end": 11}))
            from wxbot_studio.search import engine
            return engine.RecallResult(candidates=out, notes={})
        return call

    def test_targeted_metadata_selects_relevant_high_id_and_explicit_refs_not_id_prefix(self):
        rows, truncated = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, object_ids=[self.target], terms=["回滚步骤"])
        ids = [int(r["id"]) for r in rows]
        self.assertIn(self.target, ids, "显式手选/普通候选对象必须进入有界池")
        self.assertIn(self.target, [int(r["id"]) for r in rows if "回滚步骤" in (rules.candidate_haystack(r) or "")], "高编号相关对象应按词面进入而非被 ID 前缀截断")
        self.assertLessEqual(len(rows), 96); self.assertIsInstance(truncated, bool)
        self.assertGreater(self.target, 96)
        self.assertTrue(set(ids).isdisjoint(set(self.filler_ids)), "无关填充项不应进入定向池")
        self.assertNotEqual(set(ids), set(range(1, 97)), "不能只取全库前 96 个 ID")
        self.assertIn("回滚步骤", rules.candidate_haystack(rows[0]))

    def test_auxiliary_target_past_96_objects_is_found_from_targeted_pool(self):
        snapshot = registry.runtime_snapshot(self.conn, self.acct, self.group)
        plan = self._plan(["上线前需要核对哪些回滚步骤"])
        need = plan.needs[0]
        from wxbot_studio.search.plan import ClassRef
        need = need.model_copy(update={"class_refs": (ClassRef(class_id=self.class_a, version=1),)})
        plan = plan.model_copy(update={"needs": (need,)})
        local = self._local(plan)
        budget = cls.AuxiliaryBudget(); requests = []
        out, diag = cls.auxiliary_for_need(self.conn, snapshot, self.scope, need, local, self._recall(requests), before_ms=TS_MS, trigger_msg_uid="trigger", budget=budget)
        self.assertEqual(len(out), 1, diag); self.assertEqual(diag["added"], 1)
        self.assertEqual(out[0].object_id, str(self.target))
        self.assertTrue(any(self.target in q.catalogue_ids for q in requests if q.catalogue_ids is not None), [(q.catalogue_ids) for q in requests])
        self.assertLessEqual(budget.metadata_checked, 96)
        self.assertLessEqual(len(budget.seen_objects), 96)
        self.assertLessEqual(budget.lookup_count, cls.MAX_LOOKUPS)

    def test_two_classes_share_pool_and_both_get_relevant_evidence(self):
        target_b = self._entity("周末值班排班表", "每周排班与值班交接安排", "行政")
        class_b = self._publish(self._definition("值班排班", "排班"))
        snap = registry.runtime_snapshot(self.conn, self.acct, self.group)
        from wxbot_studio.search.plan import ClassRef
        qa = "上线前需要核对哪些回滚步骤"; qb = "这周谁值班看排班"
        needs = [
            {"key": "n1", "subject": qa, "question": qa, "sources": ["entity"], "edition": None, "exclude_collections": [], "class_refs": [{"class_id": self.class_a, "version": 1}]},
            {"key": "n2", "subject": qb, "question": qb, "sources": ["entity"], "edition": None, "exclude_collections": [], "class_refs": [{"class_id": class_b, "version": 1}]},
        ]
        plan = SearchPlan.model_validate({"intent": "work_lookup", "standalone_query": qa + " " + qb, "target_types": ["entity"], "filters": {}, "need_web": False, "reason_code": "needs_handoff", "needs": needs})
        locals_by_key = dict(plan.local_plans())
        budget = cls.AuxiliaryBudget(); requests = []; recall = self._recall(requests)
        out_a, diag_a = cls.auxiliary_for_need(self.conn, snap, self.scope, plan.needs[0], locals_by_key["n1"], recall, before_ms=TS_MS, trigger_msg_uid="trigger", budget=budget)
        out_b, diag_b = cls.auxiliary_for_need(self.conn, snap, self.scope, plan.needs[1], locals_by_key["n2"], recall, before_ms=TS_MS, trigger_msg_uid="trigger", budget=budget)
        self.assertEqual([c.object_id for c in out_a], [str(self.target)], diag_a)
        self.assertEqual([c.object_id for c in out_b], [str(target_b)], diag_b)
        self.assertEqual(budget.added_total, 2); self.assertEqual(budget.lookup_count, 2)
        self.assertLessEqual(budget.metadata_checked, 96)
        self.assertLessEqual(len(budget.seen_objects), 96)
        self.assertGreaterEqual(diag_a["selected"][0]["matched"], 1)
        self.assertGreaterEqual(diag_b["selected"][0]["matched"], 1)

    def test_metadata_pool_is_bounded_to_96_and_never_only_id_prefix(self):
        for i in range(105):
            self._entity("回滚步骤补充条目" + str(i), "回滚步骤说明" + str(i), "研发")
        rows, truncated = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, object_ids=[], terms=["回滚步骤"])
        self.assertEqual(len(rows), 96, "池容量仍为 96，不靠放开上限")
        self.assertTrue(truncated)
        self.assertTrue(all("回滚步骤" in rules.candidate_haystack(r) for r in rows), "返回项都应与定向条件相关，不能混入无关 ID 前缀")
        self.assertTrue(any(int(r["id"]) == self.target for r in rows), "相关目标不应被无关高 ID 排挤")
        proof = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, object_ids=[self.target], terms=[])
        self.assertEqual([int(r["id"]) for r in proof[0]], [self.target], "显式手选引用优先进入池")

    def test_metadata_read_failure_is_isolated_and_recorded(self):
        snap = registry.runtime_snapshot(self.conn, self.acct, self.group)
        from wxbot_studio.search.plan import ClassRef
        plan = self._plan(["上线前需要核对哪些回滚步骤"])
        need = plan.needs[0].model_copy(update={"class_refs": (ClassRef(class_id=self.class_a, version=1),)})
        local = self._plan(["上线前需要核对哪些回滚步骤"]).local_plans()[0][1]
        budget = cls.AuxiliaryBudget(); requests = []
        with mock.patch.object(registry, "candidate_metadata", side_effect=RuntimeError("metadata down")), mock.patch.object(registry, "targeted_candidate_metadata", side_effect=RuntimeError("metadata down"), create=True):
            try:
                out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests), before_ms=TS_MS, trigger_msg_uid="trigger", budget=budget)
            except Exception as exc:
                self.fail("辅助元数据异常不得向外抛出并拖垮基础: " + type(exc).__name__ + ": " + str(exc))
        self.assertEqual(out, [])
        self.assertTrue(any(str(r).startswith("aux_metadata_failed") for r in diag["reasons"]), diag)
        self.assertEqual(requests, [], "元数据失败不得再发外部召回")

    def test_rule_failure_is_isolated_and_recorded(self):
        snap = registry.runtime_snapshot(self.conn, self.acct, self.group)
        from wxbot_studio.search.plan import ClassRef
        plan = self._plan(["上线前需要核对哪些回滚步骤"])
        need = plan.needs[0].model_copy(update={"class_refs": (ClassRef(class_id=self.class_a, version=1),)})
        local = plan.local_plans()[0][1]
        budget = cls.AuxiliaryBudget(); requests = []
        with mock.patch.object(rules, "evaluate", side_effect=RuntimeError("rules down")):
            try:
                out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests), before_ms=TS_MS, trigger_msg_uid="trigger", budget=budget)
            except Exception as exc:
                self.fail("辅助规则异常不得向外抛出并拖垮基础: " + type(exc).__name__ + ": " + str(exc))
        self.assertEqual(out, [])
        self.assertTrue(any(str(r).startswith("aux_rules_failed") for r in diag["reasons"]), diag)
        self.assertEqual(requests, [], "规则异常不得继续外部召回")

    def test_local_alias_to_global_target_visible_but_other_group_alias_excluded(self):
        cur = self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other@chatroom',?)", (TS,))
        other_group = int(cur.lastrowid)
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (other_group, "other@chatroom", "别群", TS, TS))
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)", (self.gid, TS, TS))
        shared = int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (shared, self.gid, "共享无别名标题", "procedure", "研发", "无关说明"))
        # 本群私有别名指向 Global 可见对象：scope_policy.check_alias 允许，不得因 scope_id 不同被错杀。
        self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,version,created_at,updated_at) VALUES(?,?,?,'exact',1,?,?)", ("本群暗号", shared, self.group, TS, TS))
        # 别群私有别名既不可见，也不能影响本群池。
        self.conn.execute("INSERT INTO aliases(alias,target_object_id,scope_id,match_mode,version,created_at,updated_at) VALUES(?,?,?,'exact',1,?,?)", ("别群暗号", shared, other_group, TS, TS))
        self.conn.commit()
        rows, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, terms=["本群暗号"])
        self.assertIn(shared, {int(r["id"]) for r in rows}, "本群私有别名应能找到 Global 可见目标")
        rows2, _ = registry.targeted_candidate_metadata(self.conn, self.scope, limit=96, kinds=rules.RUNTIME_KINDS, terms=["别群暗号"])
        self.assertNotIn(shared, {int(r["id"]) for r in rows2}, "别群私有别名不得进入本群池")
        self.assertEqual(rows[0]["aliases"], ["本群暗号"], "元数据只能附带本群可见别名")

    def test_same_need_two_classes_reserve_candidate_slots_when_first_has_many(self):
        for i in range(18):
            self._entity("回滚补充条目" + str(i), "回滚步骤相关说明" + str(i), "研发")
        target_b = self._entity("周末值班排班表", "每周排班与值班交接安排", "行政")
        class_b = self._publish(self._definition("值班排班", "排班"))
        from wxbot_studio.search.plan import ClassRef
        plan = self._plan(["上线前需要核对哪些回滚步骤"])
        need = plan.needs[0].model_copy(update={"class_refs": (ClassRef(class_id=self.class_a, version=1), ClassRef(class_id=class_b, version=1))})
        local = self._plan(["上线前需要核对哪些回滚步骤"]).local_plans()[0][1]
        budget = cls.AuxiliaryBudget(); requests = []
        out, diag = cls.auxiliary_for_need(self.conn, registry.runtime_snapshot(self.conn, self.acct, self.group), self.scope, need, local, self._recall(requests), before_ms=TS_MS, trigger_msg_uid="trigger", budget=budget)
        self.assertLessEqual(budget.added_total, cls.MAX_EXTRA_PER_NEED)
        refs_a = [c for c in out if any(r.get("class_id") == self.class_a for r in c.provenance.get("classification_refs", []))]
        refs_b = [c for c in out if any(r.get("class_id") == class_b for r in c.provenance.get("classification_refs", []))]
        self.assertGreaterEqual(len(refs_a), 1, (diag, len(out)))
        self.assertEqual([c.object_id for c in refs_b], [str(target_b)], (diag, len(out)))
        self.assertLessEqual(len(refs_a) + len(refs_b), cls.MAX_EXTRA_PER_NEED)

    def test_same_need_two_classes_still_share_when_first_has_over_96_metadata(self):
        # 首类 >96 强相关对象时，元数据配额按引用份额预留，第二类仍能拿到自己的证据。
        for i in range(105):
            self._entity("回滚超额补充" + str(i), "回滚步骤强相关说明" + str(i), "研发")
        target_b = self._entity("周末值班排班表", "每周排班与值班交接安排", "行政")
        class_b = self._publish(self._definition("值班排班", "排班"))
        from wxbot_studio.search.plan import ClassRef
        plan = self._plan(["上线前需要核对哪些回滚步骤"])
        need = plan.needs[0].model_copy(update={"class_refs": (ClassRef(class_id=self.class_a, version=1), ClassRef(class_id=class_b, version=1))})
        local = plan.local_plans()[0][1]
        budget = cls.AuxiliaryBudget(); requests = []
        out, diag = cls.auxiliary_for_need(self.conn, registry.runtime_snapshot(self.conn, self.acct, self.group), self.scope, need, local, self._recall(requests), before_ms=TS_MS, trigger_msg_uid="trigger", budget=budget)
        self.assertLessEqual(budget.metadata_checked, 96)
        self.assertGreaterEqual(diag["selected"][0]["matched"], 1)
        self.assertTrue(any(sel.get("class_id") == class_b and sel.get("matched", 0) >= 1 for sel in diag["selected"]), diag)
        self.assertTrue(any(any(r.get("class_id") == class_b for r in c.provenance.get("classification_refs", [])) and c.object_id == str(target_b) for c in out), diag)

    def test_source_stamp_authorizes_before_reading_and_keeps_private_digests(self):
        cur = self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','other-src@chatroom',?)", (TS,))
        other_group = int(cur.lastrowid)
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (other_group, "other-src@chatroom", "来源别群", TS, TS))
        for uid, grp, content in (("secret-same-uid", self.group, "SECRET-SAME-CONTENT"),
                                  ("secret-other-uid", other_group, "SECRET-OTHER-CONTENT")):
            self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)", (uid, grp, "wxid_u", "小A", "text", content, TS_MS - 1000, TS))
        # 群对象只可采用同群原话；别群来源即便绑定在表里也不得读取正文或进入摘要。
        target = self._entity("来源授权对象", "回滚步骤来源说明", "研发")
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,created_at) VALUES(?,?,?,?,0,?)", (target, "secret-same-uid", "evidence", 0, TS))
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,created_at) VALUES(?,?,?,?,0,?)", (target, "secret-other-uid", "evidence", 1, TS))
        # Global 对象必须有显式共享授权；未授权来源同样不得读取。
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)", (self.gid, TS, TS))
        glob = int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (glob, self.gid, "全局来源对象", "procedure", "研发", "回滚步骤共享说明"))
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,created_at) VALUES(?,?,?,?,0,?)", (glob, "secret-other-uid", "evidence", 0, TS))
        self.conn.commit()
        cand = RecallCandidate(channel="fts", identity="object:entity:" + str(target), scope_id=self.group, tier="B", object_type="entity", object_id=str(target), title="来源授权对象", snippet="回滚步骤", raw_score=1.0, raw_score_name="bm25", provenance={"source_version": 1, "source_type": "entity", "parent_type": "object", "parent_id": str(target)})
        stamped = cls._stamp_integrity(self.conn, [cand])[0]
        stamp = stamped.provenance["classification_integrity"]
        dumped = json.dumps(stamp, ensure_ascii=False)
        self.assertEqual(len(stamp["sources"]), 1, "只可纳入同群授权来源")
        self.assertNotIn("msg_uid", stamp["sources"][0])
        for hidden in ("secret-same-uid", "secret-other-uid", "SECRET-SAME-CONTENT", "SECRET-OTHER-CONTENT"):
            self.assertNotIn(hidden, dumped, "来源 UID/正文不得进入候选 provenance")
        gcan = RecallCandidate(channel="fts", identity="object:entity:" + str(glob), scope_id=self.gid, tier="B", object_type="entity", object_id=str(glob), title="全局来源对象", snippet="回滚步骤", raw_score=1.0, raw_score_name="bm25", provenance={"source_version": 1, "source_type": "entity", "parent_type": "object", "parent_id": str(glob)})
        gstamp = cls._stamp_integrity(self.conn, [gcan])[0].provenance["classification_integrity"]
        self.assertEqual(gstamp["sources"], [], "未共享授权来源不得读取或计入")
        self.conn.execute("UPDATE object_sources SET sharing_approved=1, approved_by='admin', approved_at=? WHERE object_id=? AND msg_uid='secret-other-uid'", (TS, glob)); self.conn.commit()
        gstamp2 = cls._stamp_integrity(self.conn, [gcan])[0].provenance["classification_integrity"]
        self.assertEqual(len(gstamp2["sources"]), 1, "显式共享授权后仅纳入已授权来源")
        gdumped = json.dumps(gstamp2, ensure_ascii=False)
        for hidden in ("secret-other-uid", "SECRET-OTHER-CONTENT"):
            self.assertNotIn(hidden, gdumped)


if __name__ == "__main__":
    unittest.main()