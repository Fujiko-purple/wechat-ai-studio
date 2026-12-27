"""R5 timed classification branch: shared budgets, manual refs, windows, relevance, no leaks."""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.ontology import approval, classification_registry as registry
from wxbot_studio.ontology import timed_evidence
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.search import classifications as cls, engine
from wxbot_studio.search.candidate import RecallCandidate, object_identity
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.storage import db, schema_world


def _iso(msv):
    return datetime.fromtimestamp(msv / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


BASE = int(datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
FROM = BASE + 60_000
TO = BASE + 600_000
BEFORE = BASE + 700_000


class TimedClassificationSearch(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="timed-search-")
        self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn)
        self.gid = schema_world.ensure_global_scope(self.conn)
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account','acct',?)", (_iso(BASE),))
        self.acct = int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (self.acct, "acct", "wxid_bot", "示例助手", _iso(BASE), _iso(BASE)))
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group','room@chatroom',?)", (_iso(BASE),))
        self.group = int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (self.group, "room@chatroom", "测试群", _iso(BASE), _iso(BASE)))
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, _iso(BASE)))
        self.conn.commit()
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)

    def tearDown(self):
        self.conn.close()

    def _member(self, wxid="wxid_alice", display_name="同名甲", nickname="小艾", profile="SECRET-PROFILE", recent="SECRET-RECENT"):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('member',?,'active',1,?,?)", (self.gid, _iso(BASE), _iso(BASE)))
        oid = int(cur.lastrowid)
        self.conn.execute("INSERT INTO members(object_id,scope_id,scope_type,wxid,display_name,profile_summary) VALUES(?,?,?,?,?,?)", (oid, self.gid, "global", wxid, display_name, profile))
        self.conn.execute("INSERT INTO group_members(group_scope_id,member_object_id,group_nickname,group_profile_summary,recent_status,active,version,updated_at) VALUES(?,?,?,?,?,1,1,?)", (self.group, oid, nickname, "SECRET-GROUP-PROFILE", recent, _iso(BASE)))
        self.conn.commit()
        return oid

    def _entity(self, name, summary):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('entity',?,'active',1,?,?)", (self.group, _iso(BASE), _iso(BASE)))
        oid = int(cur.lastrowid)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (oid, self.group, name, "procedure", "研发", summary))
        self.conn.commit()
        return oid

    def _message(self, uid, content, sender="wxid_alice", ts=None):
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)", (uid, self.group, sender, "随便", "text", content, int(FROM + 10_000 if ts is None else ts), _iso(BASE + 1000)))
        self.conn.commit()

    def _source(self, oid, uid, role="member_evidence"):
        self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) VALUES(?,?,?,?,1,'admin',?,?)", (oid, uid, role, 0, _iso(BASE + 20_000), _iso(BASE + 5000)))
        self.conn.commit()

    def _publish(self, definition):
        pre = registry.publication_preview(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=definition, target_class_id=None, expected_head=0)
        sub = registry.submit_publish(self.conn, self.scope, account_scope_id=self.acct, group_scope_id=self.group, definition=definition, target_class_id=None, expected_head=0, preview_token=pre["preview_token"], actor_id="t", rationale="test", review={"confirmed": True, "positive_example": "谁说过原话", "negative_example": "今天吃什么"})
        r = approval.approve(self.conn, sub["proposal_id"], allowed_scope_ids=[self.gid, self.acct, self.group], actor_id="r")
        self.assertEqual(r.outcome, "success", r)
        return int(r.detail["class_id"])

    def _enable(self):
        st = registry.settings_state(self.conn, self.acct, self.group)
        registry.set_settings(self.conn, account_scope_id=self.acct, group_scope_id=self.group, enabled=True, expected_epoch=st["epoch"])
        return registry.runtime_snapshot(self.conn, self.acct, self.group)

    def _definition(self, name, kinds, include_refs=None, any_terms=None):
        return {"schema_version": 1, "name": name, "aliases": [name], "definition": name + "说明",
                "include_when": name, "exclude_when": "闲聊", "positive_examples": ["谁说过原话"], "negative_examples": ["今天吃什么"],
                "retrieval_terms": ["原话"],
                "match": {"kinds": list(kinds), "domains": [], "categories": [], "any": list(any_terms or []),
                          "all": [], "none": [], "include_refs": list(include_refs or []), "exclude_ids": []}}

    def _plan(self, question, refs, *, tf=FROM, tt=TO, subject="需求主题", sources=("member",)):
        need = {"key": "n1", "subject": subject, "question": question, "sources": list(sources),
                "time_from_ms": tf, "time_to_ms": tt, "edition": None, "exclude_collections": [],
                "class_refs": list(refs)}
        return SearchPlan.model_validate({"intent": "work_lookup", "standalone_query": question,
                                          "target_types": [], "filters": {}, "need_web": False,
                                          "reason_code": "need_time_evidence", "needs": [need]})

    def _recall(self, requests):
        def call(q):
            requests.append(q)
            if q.catalogue_ids is None:
                return engine.RecallResult(candidates=[], notes={})
            out = []
            for oid in q.catalogue_ids:
                row = self.conn.execute("SELECT object_type,version,scope_id FROM objects WHERE id=?", (int(oid),)).fetchone()
                if row is None: continue
                kind = str(row[0]);
                if kind == "entity":
                    out.append(RecallCandidate(channel="fts", identity=object_identity("entity", int(oid)), scope_id=self.group, tier="B", object_type="entity", object_id=str(oid), title="回滚条目", snippet="回滚步骤必须逐项核对", raw_score=1.0, raw_score_name="bm25", provenance={"source_version": int(row[1]), "source_type": "entity", "parent_type": "object", "parent_id": str(oid), "snippet_source": "chapters.content", "span_start": 0, "span_end": 10}))
            return engine.RecallResult(candidates=out, notes={})
        return call

    def test_timed_member_positive_relevant_original_excerpt_only(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        snap = self._enable()
        plan = self._plan("周末谁去整理展台资料？", [{"class_id": cid, "version": 1}], subject="周末展台整理")
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []
        budget = cls.AuxiliaryBudget()
        out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                           before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                           plan=plan, question=need.question, base_candidates=())
        self.assertEqual(len(out), 1, diag)
        cand = out[0]
        self.assertEqual(cand.identity, object_identity("member", member))
        self.assertEqual(cand.object_type, "member"); self.assertEqual(cand.scope_id, self.group)
        self.assertEqual(cand.title, "")
        self.assertIn("周六我去整理展台资料", cand.snippet)
        self.assertRegex(cand.snippet, r"2026-12-20")
        dumped = json.dumps({"snippet": cand.snippet, "provenance": cand.provenance}, ensure_ascii=False)
        for hidden in ("wxid_alice", "msg_uid", "SECRET-PROFILE", "SECRET-RECENT", "SECRET-GROUP", "同名甲", "小艾", "profile_summary", "recent_status", "evidence\": ["):
            self.assertNotIn(hidden, dumped, hidden)
        for forbidden in ("sender_wxid", "snapshot", "metadata", "evidence"):
            self.assertNotIn(forbidden, cand.provenance)
        self.assertEqual(requests, [], "timed-only class must not invoke static recall")
        self.assertEqual(budget.lookup_count, 1)
        self.assertIn(member, budget.seen_objects)
        self.assertEqual(diag["timed"]["added"], 1)

    def test_missing_window_unrelated_need_and_invalid_before_do_not_add(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        snap = self._enable()
        plan = self._plan("周末谁去整理展台资料？", [{"class_id": cid, "version": 1}])
        need = plan.needs[0]; local = plan.local_plans()[0][1]
        cases = [
            ("missing_window", need.model_copy(update={"time_from_ms": None}), BEFORE, "timed_window_missing"),
            ("missing_to", need.model_copy(update={"time_to_ms": None}), BEFORE, "timed_window_missing"),
            ("unrelated_need", need.model_copy(update={"question": "今晚吃什么", "subject": "晚饭"}), BEFORE, "timed_no_relevant_evidence"),
            ("bad_before", need, FROM, "timed_before_invalid"),
        ]
        for label, altered, before_ms, reason in cases:
            altered_plan = plan.model_copy(update={"needs": (altered,)})
            altered_local = altered_plan.local_plans()[0][1]
            with self.subTest(label=label):
                requests = []; budget = cls.AuxiliaryBudget()
                out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, altered, altered_local, self._recall(requests),
                                                   before_ms=before_ms, trigger_msg_uid="trigger", budget=budget,
                                                   plan=altered_plan, question=altered.question, base_candidates=())
                self.assertEqual(out, [], diag)
                self.assertEqual(requests, [])
                self.assertTrue(any(reason in r for r in diag["timed"]["reasons"]), (reason, diag))

    def test_rule_only_and_stale_version_or_non_timed_refs_do_not_add(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        base_def = self._definition("成员规则类", ["member"], [], ["整理", "展台"])
        cid_rule = self._publish(base_def)
        cid_stale = self._publish(self._definition("成员旧版类", ["member"], [{"object_id": member, "version": 2}]))
        static_entity = self._entity("普通静态", "回滚步骤")
        cid_mixed = self._publish(self._definition("静态类", ["entity"], [{"object_id": static_entity, "version": 1}], ["回滚"]))
        snap = self._enable()
        for label, cid, reason in (("rule_only", cid_rule, "timed_no_manual_refs"), ("stale", cid_stale, "version_mismatch")):
            with self.subTest(label=label):
                plan = self._plan("周末谁去整理展台资料？", [{"class_id": cid, "version": 1}])
                need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []
                budget = cls.AuxiliaryBudget()
                out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                                   before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                                   plan=plan, question=need.question, base_candidates=())
                self.assertEqual(out, [], diag)
                self.assertTrue(any(any(reason in str(r) for r in (diag["timed"].get("reasons") or [])) for _ in [0]), diag)
                self.assertEqual(diag["timed"]["added"], 0)
        # 非 member/episode 的静态手选引用不能由定时分支产出，静态分支仍可工作。
        plan = self._plan("周末谁去整理展台资料？", [{"class_id": cid_mixed, "version": 1}], sources=("entity",))
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []
        budget = cls.AuxiliaryBudget()
        out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                           before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                           plan=plan, question=need.question, base_candidates=())
        self.assertTrue(all(c.object_type != "member" and c.object_type != "episode" for c in out), out)
        self.assertEqual(diag["timed"]["added"], 0)
        self.assertTrue(any(c.object_type == "entity" for c in out), (diag, out))

    def test_static_heavy_first_does_not_starve_later_timed_class(self):
        for i in range(55):
            self._entity("回滚步骤条目" + str(i), "回滚步骤说明" + str(i))
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        cid_static = self._publish(self._definition("静态回滚类", ["entity"], [], ["回滚步骤"]))
        cid_timed = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        snap = self._enable()
        plan = self._plan("回滚步骤里谁去整理展台资料？", [{"class_id": cid_static, "version": 1}, {"class_id": cid_timed, "version": 1}], sources=("entity", "member"))
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []
        budget = cls.AuxiliaryBudget()
        out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                           before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                           plan=plan, question=need.question, base_candidates=())
        timed = [c for c in out if c.object_type == "member"]
        static = [c for c in out if c.object_type == "entity"]
        self.assertTrue(static, diag)
        self.assertEqual([c.identity for c in timed], [object_identity("member", member)], diag)
        self.assertLessEqual(budget.added_total, cls.MAX_EXTRA_PER_NEED)
        self.assertLessEqual(budget.metadata_checked, 96)
        self.assertEqual(budget.lookup_count, 2)
        self.assertEqual(diag["timed"]["added"], 1)

    def test_timed_heavy_first_does_not_starve_later_static_class(self):
        members = []
        for i in range(10):
            wxid = "wxid_timed" + str(i)
            member = self._member(wxid=wxid, display_name="成员" + str(i))
            self._message("tm-" + str(i), "周六我去整理展台资料" + str(i), sender=wxid, ts=FROM + 1000 + i)
            self._source(member, "tm-" + str(i))
            members.append(member)
        self._entity("回滚步骤条目", "回滚步骤说明")
        cid_timed = self._publish(self._definition("成员原话类", ["member"], [{"object_id": m, "version": 1} for m in members]))
        cid_static = self._publish(self._definition("静态回滚类", ["entity"], [], ["回滚步骤"]))
        snap = self._enable()
        plan = self._plan("回滚步骤里谁去整理展台资料？", [{"class_id": cid_timed, "version": 1}, {"class_id": cid_static, "version": 1}], sources=("member", "entity"))
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []
        budget = cls.AuxiliaryBudget()
        out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                           before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                           plan=plan, question=need.question, base_candidates=())
        timed = [c for c in out if c.object_type == "member"]
        static = [c for c in out if c.object_type == "entity"]
        self.assertGreaterEqual(len(timed), 1, diag)
        self.assertGreaterEqual(len(static), 1, diag)
        self.assertLessEqual(budget.added_total, cls.MAX_EXTRA_PER_NEED)
        self.assertLessEqual(budget.metadata_checked, 96)
        self.assertLessEqual(budget.lookup_count, cls.MAX_LOOKUPS)
        self.assertGreater(budget.lookup_count, 2, "single timed class multi-object calls are counted as real lookups")
        self.assertGreaterEqual(budget.lookup_count, len(timed), budget.lookup_count)
        self.assertEqual(diag["timed"]["added"], len(timed))

    def test_exclude_ids_wins_over_manual_ref_without_consuming_lookup(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        definition = self._definition("成员排除类", ["member"], [{"object_id": member, "version": 1}])
        definition["match"]["exclude_ids"] = [member]
        cid = self._publish(definition)
        snap = self._enable()
        plan = self._plan("周末谁去整理展台资料？", [{"class_id": cid, "version": 1}])
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []
        budget = cls.AuxiliaryBudget()
        out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                           before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                           plan=plan, question=need.question, base_candidates=())
        self.assertEqual(out, [], diag)
        self.assertEqual(budget.lookup_count, 0)
        self.assertEqual(len(budget.seen_objects), 0)
        self.assertIn("timed_excluded", diag["timed"]["reasons"], diag)

    def test_type_prescreen_batches_ids_and_never_queries_each_include_ref(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        missing = list(range(900000, 900300))
        refs = [{"object_id": oid, "version": 1} for oid in missing] + [{"object_id": member, "version": 1}]
        cid = self._publish(self._definition("成员批量预筛类", ["member"], refs))
        snap = self._enable()
        plan = self._plan("周末谁去整理展台资料？", [{"class_id": cid, "version": 1}])
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []
        budget = cls.AuxiliaryBudget()
        trace = []
        self.conn.set_trace_callback(trace.append)
        try:
            out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                               before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                               plan=plan, question=need.question, base_candidates=())
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual([c.identity for c in out], [object_identity("member", member)], diag)
        per_id = [sql for sql in trace if sql.lstrip().upper().startswith("SELECT OBJECT_TYPE FROM OBJECTS WHERE ID")]
        self.assertEqual(per_id, [], "must not SELECT object_type per include_ref")
        type_queries = [sql for sql in trace if sql.strip().lower().startswith("select id,object_type from objects where id in")]
        self.assertLessEqual(len(type_queries), 2, type_queries[:3])
        self.assertGreaterEqual(len(type_queries), 1)
        dumped = json.dumps(diag, ensure_ascii=False)
        self.assertNotIn("900000", dumped); self.assertNotIn("900299", dumped)

    def test_actual_lookup_cap_counts_timed_cache_misses_at_most_six(self):
        members = []
        for i in range(8):
            wxid = "wxid_t" + str(i)
            m = self._member(wxid=wxid, display_name="成员" + str(i))
            self._message("tm-" + str(i), "周六我去整理展台资料" + str(i), sender=wxid, ts=FROM + 1000 + i)
            self._source(m, "tm-" + str(i))
            members.append(m)
        cid = self._publish(self._definition("成员原话类", ["member"], [{"object_id": m, "version": 1} for m in members]))
        snap = self._enable()
        plan = self._plan("周末谁去整理展台资料？", [{"class_id": cid, "version": 1}])
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []; budget = cls.AuxiliaryBudget()
        original = timed_evidence.collect_timed_evidence
        calls = []
        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)
        with mock.patch.object(timed_evidence, "collect_timed_evidence", side_effect=counted):
            out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                               before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                               plan=plan, question=need.question, base_candidates=())
        actual = len(requests) + len(calls)
        self.assertGreater(len(out), 0, diag)
        self.assertLessEqual(actual, 6)
        self.assertEqual(budget.lookup_count, actual, (budget.lookup_count, actual, diag))
        self.assertEqual(diag["lookups"], actual)
        self.assertEqual(len(out), len(calls))

    def test_mixed_class_actual_lookup_budget_includes_static_recall_and_timed_calls(self):
        members = []
        for i in range(8):
            wxid = "wxid_mix" + str(i)
            m = self._member(wxid=wxid, display_name="成员" + str(i))
            self._message("mm-" + str(i), "周六我去整理展台资料" + str(i), sender=wxid, ts=FROM + 1000 + i)
            self._source(m, "mm-" + str(i))
            members.append(m)
        for i in range(5):
            self._entity("回滚步骤条目" + str(i), "回滚步骤说明" + str(i))
        definition = self._definition("混合回滚成员类", ["entity", "member"], [{"object_id": m, "version": 1} for m in members], ["回滚步骤"])
        cid = self._publish(definition)
        snap = self._enable()
        plan = self._plan("回滚步骤里谁去整理展台资料？", [{"class_id": cid, "version": 1}], sources=("entity", "member"))
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []; budget = cls.AuxiliaryBudget()
        original = timed_evidence.collect_timed_evidence
        calls = []
        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)
        with mock.patch.object(timed_evidence, "collect_timed_evidence", side_effect=counted):
            out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                               before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                               plan=plan, question=need.question, base_candidates=())
        actual = len(requests) + len(calls)
        self.assertLessEqual(actual, 6, (len(requests), len(calls), diag))
        self.assertEqual(budget.lookup_count, actual)
        self.assertEqual(diag["lookups"], actual)
        self.assertEqual(len(requests), 1)
        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(any(c.object_type == "member" for c in out), diag)
        self.assertTrue(any(c.object_type == "entity" for c in out), diag)

    def test_actual_lookup_budget_reserves_later_class_and_uses_real_counts(self):
        members = []
        for i in range(8):
            wxid = "wxid_res" + str(i)
            m = self._member(wxid=wxid, display_name="成员" + str(i))
            self._message("rm-" + str(i), "周六我去整理展台资料" + str(i), sender=wxid, ts=FROM + 1000 + i)
            self._source(m, "rm-" + str(i))
            members.append(m)
        self._entity("回滚步骤条目", "回滚步骤说明")
        cid_timed = self._publish(self._definition("成员原话类", ["member"], [{"object_id": m, "version": 1} for m in members]))
        cid_static = self._publish(self._definition("静态回滚类", ["entity"], [], ["回滚步骤"]))
        snap = self._enable()
        plan = self._plan("回滚步骤里谁去整理展台资料？", [{"class_id": cid_timed, "version": 1}, {"class_id": cid_static, "version": 1}], sources=("member", "entity"))
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []; budget = cls.AuxiliaryBudget()
        original = timed_evidence.collect_timed_evidence
        calls = []
        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)
        with mock.patch.object(timed_evidence, "collect_timed_evidence", side_effect=counted):
            out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                               before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                               plan=plan, question=need.question, base_candidates=())
        actual = len(requests) + len(calls)
        self.assertLessEqual(actual, 6, (len(requests), len(calls), diag))
        self.assertEqual(budget.lookup_count, actual)
        self.assertEqual(diag["lookups"], actual)
        self.assertGreaterEqual(len(calls), 1); self.assertEqual(len(requests), 1)
        self.assertTrue(any(c.object_type == "member" for c in out), diag)
        self.assertTrue(any(c.object_type == "entity" for c in out), diag)

    def test_exhausted_lookup_or_candidate_budget_skips_type_prescreen_sql(self):
        entity = self._entity("回滚步骤条目", "回滚步骤说明")
        cid = self._publish(self._definition("纯手选静态类", [], [{"object_id": entity, "version": 1}], []))
        snap = self._enable()
        plan = self._plan("周末谁去整理展台资料？", [{"class_id": cid, "version": 1}], sources=("entity",))
        need = plan.needs[0]; local = plan.local_plans()[0][1]
        for mode in ("lookup", "candidate"):
            with self.subTest(mode=mode):
                budget = cls.AuxiliaryBudget(); requests = []
                if mode == "lookup":
                    budget.lookup_count = budget.max_lookups
                else:
                    budget.added_total = budget.max_extra_total
                trace = []
                self.conn.set_trace_callback(trace.append)
                try:
                    out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                                       before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                                       plan=plan, question=need.question, base_candidates=())
                finally:
                    self.conn.set_trace_callback(None)
                self.assertEqual(out, [], diag)
                sql = [s for s in trace if "from objects" in s.lower()]
                self.assertEqual(sql, [], "exhausted budget must not run type pre-screen SQL")
                self.assertEqual(requests, [])
                expected = "lookup_budget_exhausted" if mode == "lookup" else "candidate_budget_exhausted"
                self.assertIn(expected, diag["reasons"], diag)

    def test_scarce_lookup_budget_still_lets_earlier_valid_ref_consume(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        cid = self._publish(self._definition("成员原话类", ["member"], [{"object_id": member, "version": 1}]))
        snap = self._enable()
        refs = [{"class_id": cid, "version": 1}, {"class_id": cid, "version": 99}, {"class_id": 999999, "version": 1}]
        plan = self._plan("周末谁去整理展台资料？", refs)
        need = plan.needs[0]; local = plan.local_plans()[0][1]; requests = []
        budget = cls.AuxiliaryBudget()
        budget.lookup_count = budget.max_lookups - 1
        original = timed_evidence.collect_timed_evidence
        calls = []
        def counted(*args, **kwargs):
            calls.append(1)
            return original(*args, **kwargs)
        with mock.patch.object(timed_evidence, "collect_timed_evidence", side_effect=counted):
            out, diag = cls.auxiliary_for_need(self.conn, snap, self.scope, need, local, self._recall(requests),
                                               before_ms=BEFORE, trigger_msg_uid="trigger", budget=budget,
                                               plan=plan, question=need.question, base_candidates=())
        self.assertGreaterEqual(len(calls), 1, (diag, budget.lookup_count))
        self.assertEqual([c.identity for c in out], [object_identity("member", member)], diag)
        self.assertEqual(budget.lookup_count, budget.max_lookups)
        self.assertEqual(diag["lookups"], len(calls))


if __name__ == "__main__":
    unittest.main()
