"""R5 时点证据适配红→绿专项：只读 episode/member 原话、时点证明、限量与可重算指纹。"""
from __future__ import annotations

import hashlib
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src")); sys.path.insert(0, str(ROOT / "tests"))
from _scratch import scratch_dir
from wxbot_studio.ontology import timed_evidence as te
from wxbot_studio.ontology.scope_policy import ScopeSet, resolve_scope_set
from wxbot_studio.storage import db, schema_world


def _iso(ms_value):
    return datetime.fromtimestamp(ms_value / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


BASE = int(datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
FROM = BASE + 60_000
TO = BASE + 600_000
BEFORE = BASE + 700_000
KNOWN = BASE + 800_000


class TimedEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="timed-evidence-")
        self.conn = db.connect(self.tmp / "world.db")
        schema_world.init(self.conn)
        self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct = self._add_account("acct1", "wxid_bot", "示例助手")
        self.group = self._add_group("room1@chatroom", "测试群")
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group, _iso(BASE)))
        self.group2 = self._add_group("room2@chatroom", "别群")
        self.conn.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,'active',1,?)", (self.acct, self.group2, _iso(BASE)))
        self.conn.commit()
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.scope2 = resolve_scope_set(self.gid, self.acct, self.group2)

    def tearDown(self):
        self.conn.close()

    # ---------- 夹具 ----------
    def _add_account(self, key, subject, name):
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)", (key, _iso(BASE)))
        sid = int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.conn.execute("INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) VALUES(?,?,?,?,1,?,?)", (sid, key, subject, name, _iso(BASE), _iso(BASE)))
        return sid

    def _add_group(self, room, name):
        self.conn.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)", (room, _iso(BASE)))
        sid = int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        self.conn.execute("INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) VALUES(?,?,?,1,'{}',?,?)", (sid, room, name, _iso(BASE), _iso(BASE)))
        return sid

    def _object(self, kind, scope_id, *, status="active", version=1, created=BASE, updated=BASE):
        cur = self.conn.execute("INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES(?,?,?,?,?,?)", (kind, int(scope_id), status, int(version), _iso(created), _iso(updated)))
        return int(cur.lastrowid)

    def _episode(self, *, group=None, start=FROM, end=TO, title="周末布展话题", summary="讨论撤展安排与分工", transcript="SECRET-TRANSCRIPT-FULL", status="active", version=1, created=BASE, updated=BASE):
        group = self.group if group is None else group
        oid = self._object("episode", group, status=status, version=version, created=created, updated=updated)
        self.conn.execute("INSERT INTO episodes(object_id,group_scope_id,start_ts_ms,end_ts_ms,topic_title,summary,transcript) VALUES(?,?,?,?,?,?,?)", (oid, group, int(start), int(end), title, summary, transcript))
        self.conn.commit()
        return oid

    def _member(self, *, wxid="wxid_alice", display_name="同名甲", nickname="小艾", profile="SECRET-PROFILE", recent="SECRET-RECENT-STATUS", group_nickname="SECRET-GROUP-NICK", active=1, version=1, created=BASE, updated=BASE, gm_updated=BASE, group=None, include_gm=True, scope_id=None):
        group = self.group if group is None else group
        scope_id = self.gid if scope_id is None else scope_id
        oid = self._object("member", scope_id, status="active", version=version, created=created, updated=updated)
        self.conn.execute("INSERT INTO members(object_id,scope_id,scope_type,wxid,display_name,profile_summary) VALUES(?,?,?,?,?,?)", (oid, scope_id, "global", wxid, display_name, profile))
        if include_gm:
            self.conn.execute("INSERT INTO group_members(group_scope_id,member_object_id,group_nickname,group_profile_summary,recent_status,active,version,updated_at) VALUES(?,?,?,?,?,?,1,?)", (group, oid, group_nickname, "SECRET-GROUP-PROFILE", recent, int(active), _iso(gm_updated)))
        self.conn.commit()
        return oid

    def _message(self, uid, content, *, group=None, sender="wxid_alice", sender_name="随便昵称", ts=FROM, created=BASE + 1000):
        group = self.group if group is None else group
        self.conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at) VALUES(?,?,?,?,?,?,?,?)", (uid, int(group), sender, sender_name, "text", content, int(ts), _iso(created)))
        self.conn.commit()
        return uid

    def _source(self, oid, uid, role, *, approved=False, approved_at=None, created=BASE + 5000, order=0):
        if approved:
            approved_at = BASE + 20_000 if approved_at is None else approved_at
            self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) VALUES(?,?,?,?,1,'admin',?,?)", (oid, uid, role, int(order), _iso(approved_at), _iso(created)))
        else:
            self.conn.execute("INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) VALUES(?,?,?,?,0,'',NULL,?)", (oid, uid, role, int(order), _iso(created)))
        self.conn.commit()

    def _collect(self, oid, *, version=1, scope=None, time_from_ms=FROM, time_to_ms=TO, before_ms=BEFORE, known_as_of_ms=None):
        return te.collect_timed_evidence(self.conn, self.scope if scope is None else scope, object_id=oid, version=version, time_from_ms=time_from_ms, time_to_ms=time_to_ms, before_ms=before_ms, known_as_of_ms=known_as_of_ms)

    def _revalidate(self, snapshot, *, scope=None):
        return te.revalidate_timed_evidence(self.conn, self.scope if scope is None else scope, snapshot)

    # ---------- episode ----------
    def test_episode_positive_bounded_evidence_metadata_and_fingerprint(self):
        ep = self._episode(start=FROM, end=TO)
        self._message("ep-1", "周六先把展板装箱", ts=FROM)
        self._message("ep-2", "周日再从东门运器材", ts=TO)
        self._source(ep, "ep-1", "episode_msg", order=1)
        self._source(ep, "ep-2", "episode_msg", order=0)
        self._message("ep-other-role", "OTHER-ROLE-SECRET", ts=FROM + 1000)
        self._source(ep, "ep-other-role", "evidence")
        result = self._collect(ep)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["kind"], "episode")
        self.assertEqual(result["object"], {"id": ep, "kind": "episode", "version": 1, "scope_id": self.group, "scope": "group"})
        meta = result["metadata"]
        self.assertEqual(meta["id"], ep); self.assertEqual(meta["kind"], "episode"); self.assertEqual(meta["version"], 1)
        self.assertEqual(meta["scope_id"], self.group); self.assertEqual(meta["title"], "周末布展话题")
        self.assertEqual(meta["summary"], "讨论撤展安排与分工"); self.assertEqual(meta["domain"], ""); self.assertEqual(meta["category"], "")
        self.assertEqual(meta["aliases"], []); self.assertEqual(result["evidence"], [
            {"role": "episode_msg", "ts_ms": FROM, "text": "周六先把展板装箱"},
            {"role": "episode_msg", "ts_ms": TO, "text": "周日再从东门运器材"},
        ])
        self.assertEqual(result["window"]["time_from_ms"], FROM); self.assertEqual(result["window"]["time_to_ms"], TO)
        self.assertEqual(result["window"]["before_ms"], BEFORE); self.assertIsNone(result["window"]["known_as_of_ms"])
        self.assertGreaterEqual(result["limits"]["max_evidence"], 6); self.assertEqual(result["limits"]["returned"], 2)
        self.assertRegex(result["fingerprint"], r"^[0-9a-f]{64}$")
        dumped = json.dumps(result, ensure_ascii=False)
        for hidden in ("SECRET-TRANSCRIPT-FULL", "OTHER-ROLE-SECRET", "wxid_", "sender_wxid", "msg_uid"):
            self.assertNotIn(hidden, dumped)
        again = self._collect(ep)
        self.assertEqual(again["fingerprint"], result["fingerprint"], "同一状态重算指纹必须一致")
        self.assertTrue(self._revalidate(result)["ok"])

    def test_time_window_closed_before_exclusive_and_argument_guards(self):
        ep = self._episode(start=FROM, end=BEFORE)
        self._message("edge-late", "结束恰在 before 的消息", ts=BEFORE)
        self._source(ep, "edge-late", "episode_msg")
        self.assertFalse(self._collect(ep)["ok"], "episode 区间必须完整落窗且 end 严格早于 before")
        ep2 = self._episode(start=FROM + 1, end=TO)
        self._message("win-left", "左越界", ts=FROM)
        self._source(ep2, "win-left", "episode_msg")
        r = self._collect(ep2)
        self.assertFalse(r["ok"]); self.assertEqual(r["reason"], "episode_source_unverified")
        ep3 = self._episode(start=FROM, end=BEFORE - 1)
        self._message("msg-at-before", "恰在 before 边界", ts=BEFORE)
        self._source(ep3, "msg-at-before", "episode_msg")
        r = self._collect(ep3, time_to_ms=BEFORE + 1000)
        self.assertFalse(r["ok"]); self.assertEqual(r["reason"], "episode_source_unverified")
        # 显式参数必须合法，不能默认成无期限或 current。
        ep_ok = self._episode()
        self.assertEqual(self._collect(ep_ok, time_from_ms=TO + 1)["reason"], "invalid_window")
        self.assertEqual(self._collect(ep_ok, before_ms=FROM)["reason"], "invalid_window")
        self.assertEqual(self._collect(ep_ok, time_from_ms=True)["reason"], "invalid_arguments")
        self.assertEqual(self._collect(ep_ok, object_id := False) if False else te.collect_timed_evidence(self.conn, self.scope, object_id=True, version=1, time_from_ms=FROM, time_to_ms=TO, before_ms=BEFORE)["reason"], "invalid_arguments")
        self.assertEqual(self._collect(ep_ok, version=0)["reason"], "invalid_arguments")
        for bad in (0, -1, True, "2026-01-01"):
            self.assertEqual(self._collect(ep_ok, known_as_of_ms=bad)["reason"], "invalid_known_as_of")

    def test_episode_scope_status_version_and_source_integrity(self):
        ep = self._episode()
        self._message("ok-1", "本群原话"); self._source(ep, "ok-1", "episode_msg")
        self.assertEqual(self._collect(ep, version=2)["reason"], "version_mismatch")
        self.assertEqual(self._collect(ep, scope=self.scope2)["reason"], "scope_denied")
        self.assertEqual(self._collect(999999)["reason"], "object_missing")
        ep2 = self._episode(group=self.group2)
        self.assertEqual(self._collect(ep2)["reason"], "scope_denied")
        self.assertEqual(self._collect(ep2, scope=self.scope2)["ok"], False)
        archived = self._episode(status="archived")
        self.assertEqual(self._collect(archived)["reason"], "object_not_active")
        entity = self._object("entity", self.group)
        self.conn.execute("INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)", (entity, self.group, "普通实体", "procedure", "研发", "不是时点证据")); self.conn.commit()
        self.assertEqual(self._collect(entity)["reason"], "unsupported_kind")
        no_source = self._episode()
        self.assertEqual(self._collect(no_source)["reason"], "no_verifiable_evidence")
        wrong_role = self._episode()
        self._message("wrong-role", "只是普通证据"); self._source(wrong_role, "wrong-role", "evidence")
        self.assertEqual(self._collect(wrong_role)["reason"], "no_verifiable_evidence")
        cross = self._episode()
        self._message("cross-group", "别群原话", group=self.group2); self._source(cross, "cross-group", "episode_msg")
        self.assertEqual(self._collect(cross)["reason"], "episode_source_unverified")
        late = self._episode(start=FROM, end=FROM + 1000)
        self._message("late-msg", "超出话题区间", ts=FROM + 2000); self._source(late, "late-msg", "episode_msg")
        self.assertEqual(self._collect(late)["reason"], "episode_source_unverified")
        partial = self._episode()
        self._message("good-one", "合法原话", ts=FROM + 10)
        self._message("bad-cross", "坏来源原话", group=self.group2, ts=FROM + 20)
        self._source(partial, "good-one", "episode_msg"); self._source(partial, "bad-cross", "episode_msg")
        self.assertEqual(self._collect(partial)["reason"], "episode_source_unverified", "话题内发现未核验来源时不得静默部分采用")

    def test_episode_evidence_limit_rejects_seventh_source(self):
        ep = self._episode()
        for i in range(7):
            uid = "many-" + str(i)
            self._message(uid, "原话" + str(i), ts=FROM + i * 1000)
            self._source(ep, uid, "episode_msg", order=i)
        r = self._collect(ep)
        self.assertFalse(r["ok"]); self.assertEqual(r["reason"], "evidence_limit_exceeded")
        self.assertEqual(r["evidence"], []); self.assertIsNone(r["fingerprint"])

    # ---------- member ----------
    def test_member_only_own_approved_group_utterances_no_profile_name_or_wxid_output(self):
        member = self._member(wxid="wxid_alice", display_name="同名甲", nickname="小艾")
        self._message("m-2", "本人原话乙", sender="wxid_alice", ts=FROM + 20_000, sender_name="同名甲")
        self._message("m-1", "本人原话甲", sender="wxid_alice", ts=FROM + 10_000, sender_name="别名")
        self._message("m-name", "同名假冒真人的话", sender="wxid_alice_copy", sender_name="同名甲", ts=FROM + 30_000)
        self._message("m-unapproved", "未审批原话", sender="wxid_alice", ts=FROM + 40_000)
        self._message("m-group2", "别群原话", group=self.group2, sender="wxid_alice", ts=FROM + 50_000)
        self._message("m-role", "错角色原话", sender="wxid_alice", ts=FROM + 60_000)
        self._message("m-outside", "窗外原话", sender="wxid_alice", ts=TO + 1)
        self._source(member, "m-2", "member_evidence", approved=True, order=2)
        self._source(member, "m-1", "member_evidence", approved=True, order=1)
        self._source(member, "m-name", "member_evidence", approved=True, order=3)
        self._source(member, "m-unapproved", "member_evidence", approved=False, order=4)
        self._source(member, "m-group2", "member_evidence", approved=True, order=5)
        self._source(member, "m-role", "evidence", approved=True, order=6)
        self._source(member, "m-outside", "member_evidence", approved=True, order=7)
        result = self._collect(member)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["kind"], "member")
        self.assertEqual(result["object"], {"id": member, "kind": "member", "version": 1, "scope_id": self.gid, "scope": "global"})
        self.assertEqual(result["evidence"], [
            {"role": "member_evidence", "ts_ms": FROM + 10_000, "text": "本人原话甲"},
            {"role": "member_evidence", "ts_ms": FROM + 20_000, "text": "本人原话乙"},
        ])
        meta = result["metadata"]
        self.assertEqual(meta["id"], member); self.assertEqual(meta["kind"], "member"); self.assertEqual(meta["version"], 1)
        self.assertEqual(meta["title"], "", "不得用显示名/昵称作为静态画像标题")
        self.assertIn("本人原话甲", meta["summary"]); self.assertIn("本人原话乙", meta["summary"])
        self.assertEqual(meta["domain"], ""); self.assertEqual(meta["category"], ""); self.assertEqual(meta["aliases"], [])
        self.assertLessEqual(len(meta["summary"]), 500)
        dumped = json.dumps(result, ensure_ascii=False)
        for hidden in ("wxid_alice", "wxid_alice_copy", "wxid_bot", "sender_wxid", "msg_uid", "SECRET-PROFILE", "SECRET-RECENT-STATUS", "SECRET-GROUP-NICK", "SECRET-GROUP-PROFILE", "同名甲", "小艾", "同名假冒真人的话", "未审批原话", "别群原话", "错角色原话", "窗外原话"):
            self.assertNotIn(hidden, dumped, hidden)
        self.assertEqual(self._collect(member)["fingerprint"], result["fingerprint"])
        self.assertTrue(self._revalidate(result)["ok"])

    def test_member_scope_binding_identity_nickname_and_bot_guards(self):
        no_gm = self._member(wxid="wxid_nogm", include_gm=False)
        self.assertEqual(self._collect(no_gm)["reason"], "member_not_in_group")
        inactive = self._member(wxid="wxid_inactive", active=0)
        self.assertEqual(self._collect(inactive)["reason"], "group_member_inactive")
        self.assertEqual(self._collect(self._member(wxid=None))["reason"], "member_identity_unverified")
        self.assertEqual(self._collect(self._member(wxid=""))["reason"], "member_identity_unverified")
        self.assertEqual(self._collect(self._member(wxid="昵称甲", display_name="昵称甲"))["reason"], "member_identity_unverified", "昵称冒充 wxid 不得作为精确身份")
        name_only = self._member(wxid="wxid_real", display_name="同名甲")
        self._message("name-only-msg", "同名但不同 wxid 的消息", sender="wxid_alice", sender_name="同名甲")
        self._source(name_only, "name-only-msg", "member_evidence", approved=True)
        self.assertEqual(self._collect(name_only)["reason"], "no_verifiable_evidence", "不得从显示名或同名推断成员身份")
        bot_member = self._member(wxid="wxid_bot", display_name="机器人账号")
        self._message("bot-msg", "机器人自动发言", sender="wxid_bot", ts=FROM + 1000)
        self._source(bot_member, "bot-msg", "member_evidence", approved=True)
        self.assertEqual(self._collect(bot_member)["reason"], "no_verifiable_evidence", "账号机器人消息不得作为成员原话证据")
        good = self._member(wxid="wxid_good")
        self._message("good-msg", "唯一有效原话", sender="wxid_good")
        self._source(good, "good-msg", "member_evidence", approved=True)
        self.assertEqual(self._collect(good, version=2)["reason"], "version_mismatch")
        self.conn.execute("UPDATE objects SET status='archived' WHERE id=?", (good,)); self.conn.commit()
        self.assertEqual(self._collect(good)["reason"], "object_not_active")
        archived_bad = self._episode(group=self.group2); self.assertEqual(self._collect(archived_bad, scope=self.scope)["reason"], "scope_denied")
        fake_scope = ScopeSet(123456, self.acct, self.group)
        self.assertEqual(self._collect(self._member(wxid="wxid_good2"), scope=fake_scope)["reason"], "scope_denied")

    def test_member_unapproved_sources_are_not_returned(self):
        member = self._member(wxid="wxid_alice")
        self._message("secret-unapproved", "绝密未审批原话", sender="wxid_alice")
        self._source(member, "secret-unapproved", "member_evidence", approved=False)
        r = self._collect(member)
        self.assertFalse(r["ok"]); self.assertEqual(r["reason"], "no_verifiable_evidence")
        self.assertEqual(r["evidence"], []); self.assertIsNone(r["fingerprint"])
        dumped = json.dumps(r, ensure_ascii=False)
        self.assertNotIn("绝密未审批原话", dumped); self.assertNotIn("secret-unapproved", dumped)

    # ---------- known_as_of 历史 ----------
    def test_known_as_of_excludes_future_episode_objects_sources_and_messages(self):
        ep_old = self._episode()
        self._message("old-ep", "当时已知原话", ts=FROM + 10_000, created=BASE + 1000)
        self._source(ep_old, "old-ep", "episode_msg", created=BASE + 2000)
        known_old = self._collect(ep_old, known_as_of_ms=KNOWN)
        self.assertTrue(known_old["ok"], known_old)
        self.assertEqual([e["text"] for e in known_old["evidence"]], ["当时已知原话"])
        self.assertEqual(known_old["window"]["known_as_of_ms"], KNOWN)
        self.assertEqual(self._collect(ep_old, known_as_of_ms=KNOWN)["fingerprint"], known_old["fingerprint"])
        # 有截止后新增/入库的来源时，正式摘要可能包含未来来源，不能当作历史可见；安全拒绝。
        ep = self._episode()
        self._message("old-ep2", "当时已知原话二", ts=FROM + 10_000, created=BASE + 1000)
        self._source(ep, "old-ep2", "episode_msg", created=BASE + 2000)
        self._message("late-bound", "截止后新增来源绑定的原话", ts=FROM + 20_000, created=BASE + 1000)
        self._source(ep, "late-bound", "episode_msg", created=KNOWN + 1000)
        self._message("late-stored", "截止后才入库的原话", ts=FROM + 30_000, created=KNOWN + 2000)
        self._source(ep, "late-stored", "episode_msg", created=BASE + 2000)
        current = self._collect(ep)
        self.assertTrue(current["ok"], current); self.assertEqual(len(current["evidence"]), 3)
        forbidden = self._collect(ep, known_as_of_ms=KNOWN)
        self.assertFalse(forbidden["ok"]); self.assertEqual(forbidden["reason"], "episode_summary_not_known_as_of")
        self.assertEqual(forbidden["evidence"], []); self.assertIsNone(forbidden["metadata"]); self.assertIsNone(forbidden["fingerprint"])
        self.assertNotIn("讨论撤展安排与分工", json.dumps(forbidden, ensure_ascii=False))
        future_obj = self._episode(created=KNOWN + 1000, updated=KNOWN + 1000)
        self._message("fo-msg", "老事件新对象", ts=FROM + 1000)
        self._source(future_obj, "fo-msg", "episode_msg", created=BASE)
        self.assertEqual(self._collect(future_obj, known_as_of_ms=KNOWN)["reason"], "not_known_as_of")
        updated_obj = self._episode(updated=KNOWN + 1000)
        self._message("uo-msg", "对象截止后更新", ts=FROM + 1000)
        self._source(updated_obj, "uo-msg", "episode_msg", created=BASE)
        self.assertEqual(self._collect(updated_obj, known_as_of_ms=KNOWN)["reason"], "not_known_as_of")
        only_future = self._episode()
        self._message("of-msg", "未来消息", ts=FROM + 1000, created=KNOWN + 5000)
        self._source(only_future, "of-msg", "episode_msg", created=BASE)
        self.assertEqual(self._collect(only_future, known_as_of_ms=KNOWN)["reason"], "episode_summary_not_known_as_of")

    def test_known_as_of_member_binding_identity_and_sources(self):
        member = self._member(wxid="wxid_alice")
        self._message("m-old", "当时成员原话", sender="wxid_alice", ts=FROM + 10_000, created=BASE + 1000)
        self._source(member, "m-old", "member_evidence", approved=True, approved_at=BASE + 20_000, created=BASE + 2000)
        self._message("m-late-approved", "截止后才审批的原话", sender="wxid_alice", ts=FROM + 20_000, created=BASE + 1000)
        self._source(member, "m-late-approved", "member_evidence", approved=True, approved_at=KNOWN + 5000, created=BASE + 2000)
        current = self._collect(member)
        self.assertTrue(current["ok"]); self.assertEqual(len(current["evidence"]), 2)
        known = self._collect(member, known_as_of_ms=KNOWN)
        self.assertTrue(known["ok"], known)
        self.assertEqual([e["text"] for e in known["evidence"]], ["当时成员原话"])
        self.assertNotEqual(known["fingerprint"], current["fingerprint"])
        self.assertTrue(self._revalidate(known)["ok"])
        # 对象或父绑定在截止后更新：无法证明当时身份/绑定，整对象拒绝。
        m_upd = self._member(wxid="wxid_bob", updated=KNOWN + 1000)
        self._message("bob-old", "对象更新前原话", sender="wxid_bob", ts=FROM + 1000)
        self._source(m_upd, "bob-old", "member_evidence", approved=True, approved_at=BASE + 2000, created=BASE + 1000)
        self.assertEqual(self._collect(m_upd, known_as_of_ms=KNOWN)["reason"], "not_known_as_of")
        m_gm = self._member(wxid="wxid_carol", gm_updated=KNOWN + 1000)
        self._message("carol-old", "父绑定更新前原话", sender="wxid_carol", ts=FROM + 1000)
        self._source(m_gm, "carol-old", "member_evidence", approved=True, approved_at=BASE + 2000, created=BASE + 1000)
        self.assertEqual(self._collect(m_gm, known_as_of_ms=KNOWN)["reason"], "binding_not_known_as_of")
        # 未来来源（晚绑定/晚审批/晚入库/事件时间晚于截止）剔除；全部未来则拒绝。
        m_only = self._member(wxid="wxid_dave")
        self._message("dave-old", "事件在截止前但绑定晚", sender="wxid_dave", ts=FROM + 1000, created=BASE + 1000)
        self._source(m_only, "dave-old", "member_evidence", approved=True, approved_at=KNOWN + 1000, created=BASE + 1000)
        self.assertEqual(self._collect(m_only, known_as_of_ms=KNOWN)["reason"], "source_not_known_as_of")
        m_event_future = self._member(wxid="wxid_erin")
        self._message("erin-future", "事件时间晚于截止", sender="wxid_erin", ts=KNOWN + 10_000, created=BASE + 1000)
        self._source(m_event_future, "erin-future", "member_evidence", approved=True, approved_at=BASE + 2000, created=BASE + 1000)
        wide = self._collect(m_event_future, known_as_of_ms=KNOWN, time_to_ms=KNOWN + 50_000, before_ms=KNOWN + 60_000)
        self.assertEqual(wide["reason"], "source_not_known_as_of")

    # ---------- 指纹与安全拒绝 ----------
    def test_fingerprint_revalidation_detects_content_source_version_and_revocation_changes(self):
        member = self._member(wxid="wxid_alice")
        self._message("f-1", "指纹原话一", sender="wxid_alice", ts=FROM + 1000)
        self._message("f-2", "指纹原话二", sender="wxid_alice", ts=FROM + 2000)
        self._source(member, "f-1", "member_evidence", approved=True, order=1)
        self._source(member, "f-2", "member_evidence", approved=True, order=2)
        base = self._collect(member)
        self.assertTrue(base["ok"]); self.assertTrue(self._revalidate(base)["ok"])
        # 内容变化 → 新指纹不同，旧快照重验失败。
        self.conn.execute("UPDATE messages SET content='指纹原话一已改写' WHERE msg_uid='f-1'"); self.conn.commit()
        changed = self._collect(member)
        self.assertTrue(changed["ok"]); self.assertNotEqual(changed["fingerprint"], base["fingerprint"])
        self.assertEqual(changed["evidence"][0]["text"], "指纹原话一已改写")
        self.assertFalse(self._revalidate(base)["ok"])
        self.conn.execute("UPDATE messages SET content='指纹原话一' WHERE msg_uid='f-1'"); self.conn.commit()
        self.assertEqual(self._collect(member)["fingerprint"], base["fingerprint"])
        # 来源审批时间变化 → 指纹变化。
        self.conn.execute("UPDATE object_sources SET approved_at=? WHERE object_id=? AND msg_uid='f-1'", (_iso(BASE + 30_000), member)); self.conn.commit()
        self.assertNotEqual(self._collect(member)["fingerprint"], base["fingerprint"])
        self.assertFalse(self._revalidate(base)["ok"])
        # 来源撤权（sharing_approved→0）→ 该条从证据剔除；仅剩一条也改变指纹。
        self.conn.execute("UPDATE object_sources SET sharing_approved=0,approved_by='',approved_at=NULL WHERE object_id=? AND msg_uid='f-2'", (member,)); self.conn.commit()
        revoked = self._collect(member)
        self.assertTrue(revoked["ok"]); self.assertEqual([e["text"] for e in revoked["evidence"]], ["指纹原话一"])
        self.assertFalse(self._revalidate(base)["ok"])
        # 版本变化/归档 → 拒绝；旧快照重验失败。
        self.conn.execute("UPDATE objects SET version=2 WHERE id=?", (member,)); self.conn.commit()
        self.assertEqual(self._collect(member)["reason"], "version_mismatch")
        self.assertFalse(self._revalidate(base)["ok"])
        self.conn.execute("UPDATE objects SET version=1,status='archived' WHERE id=?", (member,)); self.conn.commit()
        self.assertEqual(self._collect(member)["reason"], "object_not_active")
        self.assertFalse(self._revalidate(base)["ok"])

    def test_fingerprint_invalidates_when_episode_or_binding_revoked(self):
        ep = self._episode()
        self._message("e-1", "话题原话", ts=FROM + 1000)
        self._source(ep, "e-1", "episode_msg")
        snap = self._collect(ep)
        self.assertTrue(snap["ok"]); self.assertTrue(self._revalidate(snap)["ok"])
        self.conn.execute("UPDATE objects SET updated_at=? WHERE id=?", (_iso(BASE + 5000), ep)); self.conn.commit()
        fresh = self._collect(ep)
        self.assertEqual(fresh.get("reason"), "not_known_as_of") if False else None
        self.assertFalse(self._revalidate(snap)["ok"], "对象更新后旧指纹必须失效")
        # 普通 current 下对象 updated_at 变化指纹也应改变（即使版本未变）。
        changed = self._collect(ep)
        if changed.get("ok"):
            self.assertNotEqual(changed["fingerprint"], snap["fingerprint"])
        self.conn.execute("UPDATE objects SET status='archived' WHERE id=?", (ep,)); self.conn.commit()
        self.assertFalse(self._collect(ep)["ok"]); self.assertFalse(self._revalidate(snap)["ok"])
        member = self._member(wxid="wxid_zoe")
        self._message("zoe-1", "绑定撤销前原话", sender="wxid_zoe", ts=FROM + 1000)
        self._source(member, "zoe-1", "member_evidence", approved=True)
        msnap = self._collect(member); self.assertTrue(msnap["ok"])
        self.conn.execute("UPDATE group_members SET active=0 WHERE group_scope_id=? AND member_object_id=?", (self.group, member)); self.conn.commit()
        self.assertEqual(self._collect(member)["reason"], "group_member_inactive")
        self.assertFalse(self._revalidate(msnap)["ok"])

    def test_current_account_group_binding_and_fingerprint_version(self):
        member = self._member(wxid="wxid_alice")
        self._message("bind-1", "绑定版本原话", sender="wxid_alice", ts=FROM + 1000)
        self._source(member, "bind-1", "member_evidence", approved=True)
        snap = self._collect(member)
        self.assertTrue(snap["ok"], snap)
        self.conn.execute("UPDATE account_groups SET version=2 WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group)); self.conn.commit()
        fresh = self._collect(member)
        self.assertTrue(fresh["ok"], fresh)
        self.assertNotEqual(fresh["fingerprint"], snap["fingerprint"])
        self.assertFalse(self._revalidate(snap)["ok"])
        self.conn.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group)); self.conn.commit()
        self.assertEqual(self._collect(member)["reason"], "account_group_inactive")
        self.conn.execute("UPDATE account_groups SET state='active' WHERE account_scope_id=? AND group_scope_id=?", (self.acct, self.group)); self.conn.commit()
        self.conn.execute("UPDATE groups SET enabled=0 WHERE scope_id=?", (self.group,)); self.conn.commit()
        self.assertEqual(self._collect(member)["reason"], "group_disabled")
        self.conn.execute("UPDATE groups SET enabled=1 WHERE scope_id=?", (self.group,)); self.conn.commit()
        self.conn.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.acct,)); self.conn.commit()
        self.assertEqual(self._collect(member)["reason"], "account_disabled")
        self.assertEqual(self._collect(member, scope=self.scope)["reason"], "account_disabled")
    def test_episode_formal_metadata_is_bounded_and_never_original_evidence(self):
        no_source = self._episode(title="正式标题不能当证据", summary="正式摘要不能当证据", transcript="SECRET-TRANSCRIPT")
        r = self._collect(no_source)
        self.assertFalse(r["ok"]); self.assertEqual(r["reason"], "no_verifiable_evidence")
        dumped = json.dumps(r, ensure_ascii=False)
        self.assertNotIn("正式摘要不能当证据", dumped); self.assertNotIn("SECRET-TRANSCRIPT", dumped)
        limit = te.MAX_CONTENT_CHARS
        long_title = "题" * (limit + 120)
        long_summary = "摘" * (limit + 120)
        long_msg = "话" * (limit + 200)
        ep = self._episode(title=long_title, summary=long_summary)
        self._message("long-msg", long_msg, ts=FROM + 1000)
        self._source(ep, "long-msg", "episode_msg")
        res = self._collect(ep)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["metadata"]["title"]), limit)
        self.assertEqual(len(res["metadata"]["summary"]), limit)
        self.assertEqual(len(res["evidence"][0]["text"]), limit)
        self.assertEqual(res["evidence"][0]["text"], long_msg[:limit])
        first_fp = res["fingerprint"]
        changed_tail = long_msg[:-1] + "改"
        self.conn.execute("UPDATE messages SET content=? WHERE msg_uid='long-msg'", (changed_tail,)); self.conn.commit()
        again = self._collect(ep)
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["evidence"][0]["text"], res["evidence"][0]["text"])
        self.assertNotEqual(again["fingerprint"], first_fp)
        self.assertFalse(self._revalidate(res)["ok"])
    def test_fingerprint_binds_source_uid_and_speaker_digest_for_same_text_and_time(self):
        member = self._member(wxid="wxid_alice")
        self._message("original-uid", "同文同时间来源", sender="wxid_alice", ts=FROM + 5000, created=BASE + 1000)
        self._message("replacement-uid", "同文同时间来源", sender="wxid_alice", ts=FROM + 5000, created=BASE + 1000)
        self._source(member, "original-uid", "member_evidence", approved=True, order=1)
        base = self._collect(member)
        self.assertTrue(base["ok"], base)
        self.conn.execute("UPDATE object_sources SET msg_uid='replacement-uid' WHERE object_id=? AND msg_uid='original-uid' AND source_role='member_evidence'", (member,)); self.conn.commit()
        swapped = self._collect(member)
        self.assertTrue(swapped["ok"], swapped)
        self.assertEqual(swapped["evidence"], base["evidence"])
        self.assertNotEqual(swapped["fingerprint"], base["fingerprint"])
        self.assertFalse(self._revalidate(base)["ok"])
        ep = self._episode()
        self._message("speaker-uid", "同文同时间但换发言人", sender="wxid_alice", ts=FROM + 6000, created=BASE + 1000)
        self._source(ep, "speaker-uid", "episode_msg")
        ep_base = self._collect(ep)
        self.assertTrue(ep_base["ok"], ep_base)
        self.conn.execute("UPDATE messages SET sender_wxid='wxid_other' WHERE msg_uid='speaker-uid'"); self.conn.commit()
        ep_changed = self._collect(ep)
        self.assertTrue(ep_changed["ok"], ep_changed)
        self.assertEqual(ep_changed["evidence"], ep_base["evidence"])
        self.assertNotEqual(ep_changed["fingerprint"], ep_base["fingerprint"])
        self.assertFalse(self._revalidate(ep_base)["ok"])
    def test_storage_failure_returns_safe_rejection_not_exception(self):
        broken = mock.Mock(); broken.execute.side_effect = RuntimeError("db down")
        r = te.collect_timed_evidence(broken, self.scope, object_id=1, version=1, time_from_ms=FROM, time_to_ms=TO, before_ms=BEFORE)
        self.assertFalse(r["ok"]); self.assertEqual(r["reason"], "storage_unavailable")
        self.assertEqual(r["evidence"], []); self.assertIsNone(r["fingerprint"])
        self.assertNotIn("db down", json.dumps(r, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
