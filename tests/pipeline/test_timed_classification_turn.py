"""R5 timed classification branch in real run_turn with fake model/recall (planning -> reply)."""
from __future__ import annotations

import copy
import json
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.llm.types import CompletionResult, Usage
from wxbot_studio.ontology import approval, classification_registry as registry
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.pipeline import turn as turnmod
from wxbot_studio.search import engine
from wxbot_studio.search.candidate import RecallCandidate, object_identity
from wxbot_studio.search.plan import SearchPlan
from wxbot_studio.storage import db, schema_index, schema_world


def _iso(msv):
    return datetime.fromtimestamp(msv / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


BASE = int(datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
FROM = BASE + 60_000
TO = BASE + 600_000
BEFORE = BASE + 700_000
KNOWN = BASE + 800_000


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
            return CompletionResult(text=text, usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=100, completion_tokens=30, total_tokens=130, latency_ms=2), spec=request.spec)
        self.reply_inputs.append(request.messages[-1]["content"])
        return CompletionResult(text="按已核验原话处理。", usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=200, completion_tokens=20, total_tokens=220, latency_ms=3), spec=request.spec)


def cfg():
    return {
        "app": {"config_version": 3},
        "bot": {"shadow_mode": True, "send_enabled": False, "reply_names": ["示例助手"], "require_mention": True},
        "router": {"max_input_tokens": 12000, "recent_message_count": 8, "recent_message_budget_tokens": 5000, "catalog_max_chars": 800, "speaker_card_max_chars": 150},
        "context": {"max_images_per_turn": 3, "recent_message_count": 2},
        "llm": {"providers": [{"provider": "fake", "model_id": "fake-1", "context_window": 100000, "max_output_tokens": 4096, "timeout_s": 1}], "failover_order": ["fake"]},
        "reply": {"max_chars": 400, "max_segments": 6},
    }


class TimedClassificationTurn(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="timed-turn-")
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
        self.index = db.connect(self.tmp / "index.db"); schema_index.init(self.index)
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES('trigger',?,'wxid_u','小A','text','@示例助手 周末谁去整理展台资料？',?,?)", (self.group, BEFORE, _iso(BASE)))
        for i, label in enumerate(("A", "B", "C"), start=1):
            self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)", ("filler-" + str(i), self.group, "wxid_filler", "群友", "text", "无关日常填充" + label, BEFORE - 4000 + i * 1000, _iso(BASE)))
        self.conn.commit()
        self.normal_requests = []; self.catalogue_requests = []; self.base_override = None

    def tearDown(self):
        self.index.close(); self.conn.close()

    # ---------- fixtures ----------
    def _member(self, wxid="wxid_alice", display_name="同名甲", nickname="小艾", profile="SECRET-PROFILE", recent="SECRET-RECENT-STATUS", active=1):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('member',?,'active',1,?,?)", (self.gid, _iso(BASE), _iso(BASE)))
        oid = int(cur.lastrowid)
        self.conn.execute("INSERT INTO members(object_id,scope_id,scope_type,wxid,display_name,profile_summary) VALUES(?,?,?,?,?,?)", (oid, self.gid, "global", wxid, display_name, profile))
        self.conn.execute("INSERT INTO group_members(group_scope_id,member_object_id,group_nickname,group_profile_summary,recent_status,active,version,updated_at) VALUES(?,?,?,?,?,?,1,?)", (self.group, oid, nickname, "SECRET-GROUP-PROFILE", recent, int(active), _iso(BASE)))
        self.conn.commit()
        return oid

    def _episode(self, *, start=FROM, end=TO, title="正式标题", summary="正式摘要不能当原话证据", transcript="SECRET-TRANSCRIPT-FULL"):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES('episode',?,'active',1,?,?)", (self.group, _iso(BASE), _iso(BASE)))
        oid = int(cur.lastrowid)
        self.conn.execute("INSERT INTO episodes(object_id,group_scope_id,start_ts_ms,end_ts_ms,topic_title,summary,transcript) VALUES(?,?,?,?,?,?,?)", (oid, self.group, int(start), int(end), title, summary, transcript))
        self.conn.commit()
        return oid

    def _message(self, uid, content, *, sender="wxid_alice", ts=None, created=BASE + 1000):
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)", (uid, self.group, sender, "随便", "text", content, int(FROM + 10_000 if ts is None else ts), _iso(created)))
        self.conn.commit()

    def _source(self, oid, uid, role="member_evidence", *, approved=True, approved_at=None, created=BASE + 5000):
        if approved:
            a = BASE + 20_000 if approved_at is None else approved_at
            self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) VALUES(?,?,?,0,1,'admin',?,?)", (oid, uid, role, _iso(a), _iso(created)))
        else:
            self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) VALUES(?,?,?,0,0,'',NULL,?)", (oid, uid, role, _iso(created)))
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

    def _definition(self, name, kinds, include_refs=None, any_terms=None):
        return {"schema_version": 1, "name": name, "aliases": [name], "definition": name + "用途",
                "include_when": name, "exclude_when": "闲聊", "positive_examples": ["谁说过原话"], "negative_examples": ["今天吃什么"],
                "retrieval_terms": ["原话"],
                "match": {"kinds": list(kinds), "domains": [], "categories": [], "any": list(any_terms or []),
                          "all": [], "none": [], "include_refs": list(include_refs or []), "exclude_ids": []}}

    def _plan(self, question="周末谁去整理展台资料？", refs=None, *, tf=FROM, tt=TO, subject="周末展台整理", sources=("member",)):
        need = {"key": "n1", "subject": subject, "question": question, "sources": list(sources),
                "time_from_ms": tf, "time_to_ms": tt, "edition": None, "exclude_collections": [], "class_refs": list(refs or [])}
        return {"intent": "work_lookup", "standalone_query": question, "target_types": [], "filters": {},
                "need_web": False, "reason_code": "need_timed_evidence", "needs": [need]}

    def _base(self):
        return RecallCandidate(channel="fts", identity="msg:history-base", scope_id=self.group, tier="B", msg_uid="history-base", title="普通线索", snippet="普通消息：周末展台安排已发在群里。", raw_score=1.2, raw_score_name="bm25", normalized_score=0.5)

    def _recall(self, query):
        if query.catalogue_ids is None:
            self.normal_requests.append(query)
            return engine.RecallResult(candidates=[self.base_override or self._base()], notes={})
        self.catalogue_requests.append(tuple(query.catalogue_ids))
        return engine.RecallResult(candidates=[], notes={})

    def _run(self, router, *, mode=None, message=None, recall=None):
        msg = {"msg_uid": "trigger", "group_scope_id": self.group, "content": "@示例助手 周末谁去整理展台资料？", "msg_type": "text", "ts_ms": BEFORE, "sender_wxid": "wxid_u", "sender_name": "小A"}
        if message: msg.update(message)
        kwargs = {} if mode is None else {"classification_mode": mode}
        deps = turnmod.TurnDeps(world=self.conn, index=self.index, cfg=cfg(), call=router, recall=recall or self._recall, clock=FakeClock(), account_scope_id=self.acct)
        return turnmod.run_turn(turnmod.TurnRequest(message=msg, is_group=True, recent_uids=frozenset(), now_ms=BEFORE, **kwargs), deps=deps)

    def test_member_timed_evidence_reaches_reply_without_profile_or_binding(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        self._enable()
        router = Router([self._plan(refs=[{"class_id": cid, "version": 1}])])
        result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        reply = router.reply_inputs[0]
        self.assertIn("周六我去整理展台资料", reply)
        self.assertRegex(reply, r"2026-12-20")
        self.assertIn("普通消息", reply)
        for hidden in ("SECRET-PROFILE", "SECRET-RECENT-STATUS", "SECRET-GROUP-PROFILE", "wxid_alice", "wxid_bot", "同名甲", "小艾", "sender_wxid", "msg_uid", "SECRET-TRANSCRIPT"):
            self.assertNotIn(hidden, reply, hidden)
            self.assertNotIn(hidden, router.router_seen[0], "planner input must not carry profile/binding: " + hidden)
        info = result.trace.notes["classification"]
        self.assertEqual(info["timed"]["added"], 1, info)
        self.assertGreaterEqual(info["timed"]["snapshots"], 1)
        notes_dump = json.dumps(info, ensure_ascii=False)
        for hidden in ("wxid_alice", "SECRET-PROFILE", "SECRET-RECENT-STATUS", "sender_wxid"):
            self.assertNotIn(hidden, notes_dump)
        self.assertEqual(len([x for x in router.requests if x.purpose == "router"]), 1)
        self.assertEqual(len([x for x in router.requests if x.purpose == "reply"]), 1)
        self.assertEqual(self.catalogue_requests, [])

    def test_episode_timed_evidence_uses_original_utterance_not_formal_summary(self):
        ep = self._episode()
        self._message("e1", "撤展周六从东门运器材", sender="wxid_any", ts=FROM + 5000)
        self._source(ep, "e1", "episode_msg")
        cid = self._publish(self._definition("话题撤展类", ["episode"], [{"object_id": ep, "version": 1}]))
        self._enable()
        router = Router([self._plan(question="撤展器材走哪个门？", refs=[{"class_id": cid, "version": 1}], subject="撤展器材", sources=("episode",))])
        result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error, result.notes))
        reply = router.reply_inputs[0]
        self.assertIn("撤展周六从东门运器材", reply)
        self.assertRegex(reply, r"2026-12-20")
        self.assertIn("普通消息", reply)
        for hidden in ("正式摘要不能当原话证据", "正式标题", "SECRET-TRANSCRIPT-FULL", "sender_wxid"):
            self.assertNotIn(hidden, reply, hidden)
        info = result.trace.notes["classification"]
        self.assertEqual(info["timed"]["added"], 1, info)

    def test_missing_window_unrelated_need_and_rule_only_do_not_add_timed(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        self._enable()
        cid_rule = self._publish(self._definition("成员规则类", ["member"], [], ["整理", "展台"]))
        cases = [
            ("missing_window", self._plan(tf=None, refs=[{"class_id": cid, "version": 1}]), "timed_window_missing"),
            ("unrelated", self._plan(question="今晚吃什么？", subject="晚饭", refs=[{"class_id": cid, "version": 1}]), "timed_no_relevant_evidence"),
            ("rule_only", self._plan(refs=[{"class_id": cid_rule, "version": 1}]), "timed_no_manual_refs"),
        ]
        for label, plan, reason in cases:
            with self.subTest(label=label):
                router = Router([plan])
                result = self._run(router)
                self.assertEqual(result.status, "replied", (label, result.reason_code, result.error))
                reply = router.reply_inputs[0]
                self.assertNotIn("周六我去整理展台资料", reply)
                self.assertIn("普通消息", reply)
                self.assertIn(reason, result.trace.notes["classification"]["timed"]["reasons"], (label, result.trace.notes["classification"]["timed"]))
                self.assertEqual(result.trace.notes["classification"]["timed"]["added"], 0)

    def test_forged_message_time_does_not_expand_server_before_boundary(self):
        member = self._member()
        self._message("old-ok", "当时原话：整理展台资料", ts=FROM + 1000)
        self._message("late-no", "迟到原话：整理展台资料", ts=BEFORE + 100)
        self._source(member, "old-ok"); self._source(member, "late-no")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        self._enable()
        for i in range(3):
            self._message("late-filler-" + str(i), "无关后续填充" + str(i), sender="wxid_filler", ts=BEFORE + 2000 + i * 1000)
        plan = self._plan(tt=BEFORE + 1000, refs=[{"class_id": cid, "version": 1}])
        router = Router([plan])
        result = self._run(router, message={"ts_ms": BEFORE + 5000})
        self.assertEqual(result.status, "replied", (result.reason_code, result.error))
        reply = router.reply_inputs[0]
        self.assertIn("当时原话：整理展台资料", reply)
        self.assertNotIn("迟到原话", reply)
        self.assertEqual(result.trace.notes["classification"]["timed"]["added"], 1)

    def test_timed_source_correction_at_pre_l4_removes_aux_keeps_plain_base(self):
        member = self._member()
        self._message("m1", "旧原话：周六我去整理展台资料")
        self._source(member, "m1")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        self._enable()
        router = Router([self._plan(refs=[{"class_id": cid, "version": 1}])])
        calls = {"n": 0}
        original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1
            out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("UPDATE messages SET content='更正后的原话：周日再去整理' WHERE msg_uid='m1'")
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error))
        self.assertEqual(calls["n"], 2)
        self.assertNotIn("旧原话：周六我去整理展台资料", router.reply_inputs[-1])
        self.assertIn("普通消息", router.reply_inputs[-1])
        info = result.trace.notes["classification"]
        self.assertTrue(info["withdrawn"]); self.assertTrue(info["timed"]["withdrawn"])
        self.assertEqual(info["timed"]["withdraw_stage"], "pre_l4")
        self.assertTrue(info["timed"]["invalidated"], info)
        self.assertEqual(len([r for r in router.requests if r.purpose == "router"]), 1)
        self.assertEqual(len(self.normal_requests), 1)

    def test_timed_invalidation_keeps_same_identity_base_candidate(self):
        member = self._member()
        self._message("m1", "旧原话：周六我去整理展台资料")
        self._source(member, "m1")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        self._enable()
        self.base_override = RecallCandidate(channel="ontology", identity=object_identity("member", member), scope_id=self.group, tier="B", object_type="member", object_id=str(member), title="", snippet="基础同源线索：成员资料已核对", provenance={"source_type": "member"})
        router = Router([self._plan(refs=[{"class_id": cid, "version": 1}])])
        calls = {"n": 0}
        original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1
            out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("UPDATE object_sources SET sharing_approved=0,approved_by='',approved_at=NULL WHERE object_id=? AND msg_uid='m1'", (member,))
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error))
        self.assertEqual(calls["n"], 2)
        self.assertEqual(result.candidates, 1)
        final = router.reply_inputs[-1]
        self.assertIn("基础同源线索：成员资料已核对", final)
        self.assertNotIn("旧原话：周六我去整理展台资料", final)
        info = result.trace.notes["classification"]
        self.assertTrue(info["withdrawn"]); self.assertTrue(info["timed"]["withdrawn"])
        kept_item = [item for item in result.packet.items if "基础同源线索" in str(item.content)]
        self.assertTrue(kept_item, [str(i.content) for i in result.packet.items])
        prov = kept_item[0].provenance
        for forbidden in ("classification_refs", "base_origin", "timed_fingerprint", "timed_evidence"):
            self.assertNotIn(forbidden, prov)
        dumped = json.dumps(prov, ensure_ascii=False)
        self.assertNotIn("wxid_alice", dumped); self.assertNotIn("sender_wxid", dumped)

    def test_as_of_mode_passes_server_cutoff_to_timed_evidence(self):
        member = self._member()
        self._message("old-ok", "旧时原话：整理展台资料", ts=FROM + 1000)
        self._message("future-ok", "后审批原话：整理展台资料", ts=FROM + 20_000)
        self._source(member, "old-ok")
        self._source(member, "future-ok", approved_at=KNOWN + 5000)
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        self._enable()
        plan = self._plan(refs=[{"class_id": cid, "version": 1}])
        current_router = Router([plan])
        current = self._run(current_router)
        self.assertEqual(current.status, "replied", (current.reason_code, current.error))
        self.assertIn("旧时原话：整理展台资料", current_router.reply_inputs[0])
        self.assertIn("后审批原话：整理展台资料", current_router.reply_inputs[0])
        self.conn.execute("UPDATE semantic_class_versions SET created_at=? WHERE class_id=?", (_iso(BASE), cid))
        self.conn.execute("UPDATE classification_settings SET created_at=? WHERE account_scope_id=? AND group_scope_id=?", (_iso(BASE), self.acct, self.group))
        self.conn.execute("UPDATE messages SET ts_ms=? WHERE msg_uid='trigger'", (KNOWN,)); self.conn.commit()
        asof_router = Router([plan])
        asof = self._run(asof_router, mode="as_of")
        self.assertEqual(asof.status, "replied", (asof.reason_code, asof.error, asof.notes.get("classification")))
        self.assertIn("旧时原话：整理展台资料", asof_router.reply_inputs[0])
        self.assertNotIn("后审批原话：整理展台资料", asof_router.reply_inputs[0], "历史已知截止后审批的来源不得进入当时证据")
        self.assertEqual(asof.trace.notes["classification"]["timed"]["added"], 1)

    def test_same_member_two_windows_keeps_snapshot_bound_to_retained_fragment(self):
        member = self._member()
        self._message("m-early", "早间原话：整理展台资料", ts=FROM + 10_000)
        self._message("m-late", "晚间原话：整理展台资料", ts=TO - 10_000)
        self._source(member, "m-early"); self._source(member, "m-late")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        self._enable()
        ref = [{"class_id": cid, "version": 1}]
        need_early = {"key": "n1", "subject": "早间展台整理", "question": "谁去整理展台资料？", "sources": ["member"], "time_from_ms": FROM, "time_to_ms": FROM + 20_000, "edition": None, "exclude_collections": [], "class_refs": ref}
        need_late = {"key": "n2", "subject": "晚间展台整理", "question": "谁去整理展台资料？", "sources": ["member"], "time_from_ms": TO - 20_000, "time_to_ms": TO, "edition": None, "exclude_collections": [], "class_refs": ref}
        plan = {"intent": "work_lookup", "standalone_query": "谁去整理展台资料？", "target_types": [], "filters": {}, "need_web": False, "reason_code": "need_timed_evidence", "needs": [need_early, need_late]}
        router = Router([plan])
        calls = {"n": 0}
        original = turnmod.compile_context
        def compile_once(ingredients, *, cfg):
            calls["n"] += 1
            out = original(ingredients, cfg=cfg)
            if calls["n"] == 1:
                self.conn.execute("UPDATE messages SET content='晚间原话已更正' WHERE msg_uid='m-late'")
                self.conn.commit()
            return out
        with mock.patch.object(turnmod, "compile_context", side_effect=compile_once):
            result = self._run(router)
        self.assertEqual(result.status, "replied", (result.reason_code, result.error))
        final = router.reply_inputs[0]
        self.assertIn("早间原话：整理展台资料", final)
        self.assertNotIn("晚间原话", final)
        info = result.trace.notes["classification"]
        self.assertEqual(info["timed"]["snapshots"], 1, info["timed"])
        self.assertFalse(info["timed"].get("withdrawn", False), "后一窗口快照不得覆盖实际保留的早间片段快照")
        self.assertEqual(calls["n"], 1)
        self.assertEqual(len([r for r in router.requests if r.purpose == "reply"]), 1)
    def test_missing_reliable_server_message_time_skips_timed_dynamic(self):
        member = self._member()
        self._message("m1", "周六我去整理展台资料")
        self._source(member, "m1")
        cid = self._publish(self._definition("成员展台类", ["member"], [{"object_id": member, "version": 1}]))
        self._enable()
        router = Router([self._plan(refs=[{"class_id": cid, "version": 1}])])
        result = self._run(router, message={"msg_uid": "ghost-not-in-server"})
        self.assertEqual(result.status, "replied", (result.reason_code, result.error))
        reply = router.reply_inputs[0]
        self.assertNotIn("周六我去整理展台资料", reply)
        self.assertIn("普通消息", reply)
        info = result.trace.notes["classification"]
        self.assertEqual(info["timed"]["added"], 0)
        self.assertIn("timed_before_invalid", info["timed"]["reasons"], info)




if __name__ == "__main__":
    unittest.main()
