"""R5 治理时效只读试查适配器：正例、待核对反例、来源更正/指纹失效、反例与越界。"""
from __future__ import annotations

import importlib
import json
import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir
from wxbot_studio.core import message_text
from wxbot_studio.curator import manifest
from wxbot_studio.ontology import timed_evidence
from wxbot_studio.ontology.scope_policy import resolve_scope_set
from wxbot_studio.storage import db, schema_world

BASE = int(datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
FROM = BASE + 60_000
TO = BASE + 600_000
BEFORE = BASE + 700_000
KNOWN = BASE + 800_000
SERVER_RANGE = {
    "time_from_ms": FROM,
    "time_to_ms": TO,
    "before_ms": BEFORE,
    "known_as_of_ms": KNOWN,
}
FORBIDDEN_KEYS = frozenset({
    "id", "object", "subject", "record_id", "record_ids", "records", "supporting_ids",
    "rejected_evidence", "counterexample_results", "identity_digest", "source_refs",
    "fingerprint", "uid", "msg_uid", "wxid", "sender_wxid", "object_versions",
    "quote_uid", "member_id", "group_id", "scope_id", "label", "labels",
})


def _iso(ms_value):
    return datetime.fromtimestamp(ms_value / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TimedTrialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = scratch_dir(prefix="timed-trial-")
        self.path = self.tmp / "world.db"
        self.conn = db.connect(self.path)
        schema_world.init(self.conn)
        self.gid = schema_world.ensure_global_scope(self.conn)
        self.acct = self._add_account("acct1", "wxid_bot", "示例助手")
        self.group = self._add_group("room1@chatroom", "测试群")
        self._relation(self.acct, self.group)
        self.group2 = self._add_group("room2@chatroom", "别群")
        self._relation(self.acct, self.group2)
        self.conn.commit()
        self.scope = resolve_scope_set(self.gid, self.acct, self.group)
        self.ro = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
        self.ro.row_factory = sqlite3.Row

    def tearDown(self):
        self.ro.close()
        self.conn.close()

    # ------------------------------------------------------------ 夹具
    def _add_account(self, key, subject, name):
        cur = self.conn.execute(
            "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('account',?,?)",
            (key, _iso(BASE)),
        )
        sid = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at) "
            "VALUES(?,?,?,?,1,?,?)",
            (sid, key, subject, name, _iso(BASE), _iso(BASE)),
        )
        return sid

    def _add_group(self, room, name):
        cur = self.conn.execute(
            "INSERT INTO scopes(scope_type,scope_key,created_at) VALUES('group',?,?)",
            (room, _iso(BASE)),
        )
        sid = int(cur.lastrowid)
        self.conn.execute(
            "INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at) "
            "VALUES(?,?,?,1,'{}',?,?)",
            (sid, room, name, _iso(BASE), _iso(BASE)),
        )
        return sid

    def _relation(self, acct, group, state="active", version=1, updated=BASE):
        self.conn.execute(
            "INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at) VALUES(?,?,?,?,?)",
            (acct, group, state, version, _iso(updated)),
        )

    def _object(self, kind, scope_id, *, status="active", version=1, created=BASE, updated=BASE):
        cur = self.conn.execute(
            "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (kind, int(scope_id), status, int(version), _iso(created), _iso(updated)),
        )
        return int(cur.lastrowid)

    def _member(self, *, wxid="wxid_alice", display_name="同名甲", nickname="小艾",
                profile="SECRET-PROFILE", recent="SECRET-RECENT-STATUS",
                group_nickname="SECRET-GROUP-NICK", group=None, active=1,
                version=1, created=BASE, updated=BASE, gm_updated=BASE, status="active"):
        group = self.group if group is None else group
        oid = self._object("member", self.gid, status=status, version=version, created=created, updated=updated)
        self.conn.execute(
            "INSERT INTO members(object_id,scope_id,scope_type,wxid,display_name,profile_summary) VALUES(?,?,?,?,?,?)",
            (oid, self.gid, "global", wxid, display_name, profile),
        )
        self.conn.execute(
            "INSERT INTO group_members(group_scope_id,member_object_id,group_nickname,group_profile_summary,"
            "recent_status,active,version,updated_at) VALUES(?,?,?,?,?,?,1,?)",
            (group, oid, group_nickname, "SECRET-GROUP-PROFILE", recent, int(active), _iso(gm_updated)),
        )
        return oid

    def _episode(self, *, start=FROM, end=TO, title="周末布展话题", summary="讨论撤展安排与分工",
                 transcript="SECRET-TRANSCRIPT-FULL", group=None, status="active", version=1,
                 created=BASE, updated=BASE):
        group = self.group if group is None else group
        oid = self._object("episode", group, status=status, version=version, created=created, updated=updated)
        self.conn.execute(
            "INSERT INTO episodes(object_id,group_scope_id,start_ts_ms,end_ts_ms,topic_title,summary,transcript) "
            "VALUES(?,?,?,?,?,?,?)",
            (oid, group, int(start), int(end), title, summary, transcript),
        )
        return oid

    def _message(self, uid, content, *, sender="wxid_alice", sender_name="随手昵称",
                 ts=FROM + 120_000, created=BASE + 1000, quote_uid="", group=None):
        group = self.group if group is None else group
        self.conn.execute(
            "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,quote_uid,ts_ms,created_at) "
            "VALUES(?,?,?,?,'text',?,?,?,?)",
            (uid, int(group), sender, sender_name, content, quote_uid, int(ts), _iso(created)),
        )

    def _source(self, oid, uid, role, *, approved=False, approved_at=None, created=BASE + 5000, order=0):
        if approved:
            at = BASE + 20_000 if approved_at is None else approved_at
            self.conn.execute(
                "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) "
                "VALUES(?,?,?,?,1,'admin',?,?)",
                (oid, uid, role, int(order), _iso(at), _iso(created)),
            )
        else:
            self.conn.execute(
                "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) "
                "VALUES(?,?,?,?,0,'',NULL,?)",
                (oid, uid, role, int(order), _iso(created)),
            )

    def _piece(self, label, uid):
        row = manifest.source(self.conn, self.group, uid)
        self.assertIsNotNone(row, uid)
        raw = message_text.visible(row["content"]).text
        return label, manifest.Piece(
            uid=uid,
            stamp=manifest.source_stamp(row),
            part=0,
            parts=manifest.part_count(len(raw)),
            text=raw[: manifest.BATCH_CHARS],
            sender=(row["sender_name"] or "群成员")[:80],
            ts=int(row["ts_ms"]),
            quote=str(row["quote_uid"] or ""),
            robot=bool(row["robot"]),
        )

    def _batch(self, *uids):
        return dict(self._piece(f"m{i}", uid) for i, uid in enumerate(uids, 1))

    # ------------------------------------------------------------ 断言辅助
    def _tools(self):
        try:
            return importlib.import_module("wxbot_studio.curator.timed_trial")
        except ModuleNotFoundError as exc:
            if exc.name == "wxbot_studio.curator.timed_trial":
                self.fail("尚未实现 curator.timed_trial.call_tool")
            raise

    def _call(self, arguments, *, batch, versions, server_range=None, world=None):
        return self._tools().call_tool(
            self.ro if world is None else world,
            arguments,
            scope_set=self.scope,
            object_versions=versions,
            batch=batch,
            server_range=SERVER_RANGE if server_range is None else server_range,
        )

    def _args(self, obj, valid_at, *, evidence=("m1",), counterexamples=None,
              claim_kind="event", window=None):
        value = {
            "object": obj,
            "window": {
                "time_from_ms": FROM,
                "time_to_ms": TO,
                "before_ms": BEFORE,
                "valid_at_ms": valid_at,
            } if window is None else window,
            "evidence": list(evidence),
            "claim_kind": claim_kind,
        }
        if counterexamples is not None:
            value["counterexamples"] = list(counterexamples)
        return value

    def _table_digest(self):
        tables = [row["name"] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        return {
            name: [tuple(row) for row in self.conn.execute('SELECT * FROM "' + name + '"')]
            for name in tables
        }

    def _assert_safe(self, out, *, secrets=()):
        dumped = json.dumps(out, ensure_ascii=False, sort_keys=True)

        def walk(value):
            if isinstance(value, dict):
                for key, inner in value.items():
                    self.assertNotIn(key, FORBIDDEN_KEYS, f"输出不得含标识键 {key}: {dumped}")
                    walk(inner)
            elif isinstance(value, (list, tuple)):
                for inner in value:
                    walk(inner)

        walk(out)
        for secret in secrets:
            self.assertNotIn(str(secret), dumped, f"输出泄露 {secret!r}: {dumped}")
        return dumped

    def _assert_rejected(self, out, code, *, secrets=()):
        self.assertIsInstance(out, dict, out)
        self.assertIs(out.get("ok"), False, out)
        self.assertIs(out.get("allowed"), False, out)
        self.assertEqual(out.get("code"), code, out)
        self._assert_safe(out, secrets=secrets)

    # ------------------------------------------------------------ 1. 正例
    def test_member_positive_event_is_verified_time_bound_and_read_only(self):
        member = self._member()
        msg = "周六我去展台帮忙布展"
        self._message("e1", msg, sender="wxid_alice", sender_name="随手昵称", ts=FROM + 120_000)
        self._source(member, "e1", "member_evidence", approved=True, order=1)
        self.conn.commit()
        versions = {member: 1}
        batch = self._batch("e1")
        args = self._args(member, FROM + 120_000, evidence=["m1"])
        before = self._table_digest()

        out = self._call(args, batch=batch, versions=versions)

        self.assertIs(out.get("ok"), True, out)
        self.assertIs(out.get("allowed"), True, out)
        self.assertEqual(out.get("code"), "ok", out)
        self.assertEqual(out.get("object_kind"), "member")
        self.assertEqual(out.get("claim_kind"), "event")
        self.assertEqual(out.get("validity"), {
            "mode": "occurrence", "valid_from_ms": FROM + 120_000, "valid_until_ms": FROM + 120_001,
        })
        self.assertIs(out.get("persistent_allowed"), False)
        self.assertIs(out.get("time_bound"), True)
        self.assertIs(out.get("identity_checked"), True)
        self.assertIs(out.get("time_checked"), True)
        summary = out.get("evidence_summary")
        self.assertEqual(summary.get("submitted"), 1)
        self.assertEqual(summary.get("supported"), 1)
        self.assertEqual(summary.get("rejected"), [])
        self.assertEqual(summary.get("counterexamples"), [])
        self._assert_safe(out, secrets=(
            "wxid_alice", "同名甲", "小艾", "SECRET-PROFILE", "SECRET-RECENT-STATUS",
            "SECRET-GROUP-NICK", "SECRET-GROUP-PROFILE", msg, "e1",
        ))
        self.assertEqual(self._table_digest(), before)

    # ------------------------------------------------------------ 2. 已知时间 vs 有效时刻 / 不推断动态
    def test_known_time_valid_time_and_no_dynamic_inference_from_recent_text(self):
        member = self._member(recent="接下来一小时内在线，随时可联系")
        ts = FROM + 120_000
        self._message("e1", "今晚我加班，可能晚回消息", sender="wxid_alice", ts=ts)
        self._source(member, "e1", "member_evidence", approved=True)
        self.conn.commit()
        versions = {member: 1}
        batch = self._batch("e1")

        early_window = {"time_from_ms": FROM, "time_to_ms": TO, "before_ms": BEFORE,
                        "valid_at_ms": ts, "known_as_of_ms": ts - 1}
        early = self._call(self._args(member, ts, window=early_window), batch=batch, versions=versions)
        self._assert_rejected(early, "source_not_known_as_of", secrets=("wxid_alice", "今晚我加班"))

        late = self._call(self._args(member, ts + 1), batch=batch, versions=versions)
        self.assertIs(late.get("ok"), True, late)
        self.assertIs(late.get("allowed"), False, late)
        self.assertEqual(late.get("code"), "evidence_guard_rejected", late)
        self.assertEqual(late.get("validity"), None)
        self.assertEqual(late.get("evidence_summary", {}).get("rejected"), [{"reason": "outside_validity"}])
        self._assert_safe(late, secrets=("wxid_alice", "今晚我加班", "接下来一小时内在线"))

        dyn = self._call(self._args(member, ts, claim_kind="time_bound_dynamic"), batch=batch, versions=versions)
        self.assertIs(dyn.get("ok"), True, dyn)
        self.assertIs(dyn.get("allowed"), False, dyn)
        self.assertEqual(dyn.get("code"), "evidence_guard_rejected", dyn)
        self.assertEqual(dyn.get("validity"), None)
        self.assertEqual(dyn.get("evidence_summary", {}).get("rejected"), [{"reason": "kind_mismatch"}])
        self._assert_safe(dyn, secrets=("wxid_alice", "接下来一小时内在线", "今晚我加班"))

        over_window = {"time_from_ms": FROM, "time_to_ms": TO, "before_ms": BEFORE,
                       "valid_at_ms": ts, "known_as_of_ms": KNOWN + 1}
        over = self._call(self._args(member, ts, window=over_window), batch=batch, versions=versions)
        self._assert_rejected(over, "known_as_of_exceeds_server_range", secrets=("wxid_alice",))

    # ------------------------------------------------------------ 3. 同人引用只是补充
    def test_same_person_quote_is_only_supplementary_or_pending_review_never_retracted(self):
        member = self._member()
        t1 = FROM + 100_000
        t2 = t1 + 60_000
        self._message("e1", "周六我去展台帮忙布展", sender="wxid_alice", ts=t1)
        self._message("f1", "更正：周六我没去展台，是别人去的", sender="wxid_alice", ts=t2,
                      created=BASE + 3000, quote_uid="e1")
        self._source(member, "e1", "member_evidence", approved=True)
        self.conn.commit()
        versions = {member: 1}
        batch = self._batch("e1", "f1")
        secrets = ("wxid_alice", "周六我去展台帮忙布展", "更正：周六我没去展台", "e1", "f1")

        plain = self._call(self._args(member, t1, evidence=["m1"]), batch=batch, versions=versions)
        self.assertIs(plain.get("ok"), True, plain)
        self.assertIs(plain.get("allowed"), True, plain)
        self.assertEqual(plain.get("code"), "ok", plain)
        self.assertEqual(plain.get("validity", {}).get("mode"), "occurrence")
        self._assert_safe(plain, secrets=secrets)
        self.assertNotIn("retracted", json.dumps(plain, ensure_ascii=False))

        pending = self._call(
            self._args(member, t1, evidence=["m1"], counterexamples=["m2"]),
            batch=batch, versions=versions,
        )
        self.assertIs(pending.get("ok"), True, pending)
        self.assertIs(pending.get("allowed"), False, pending)
        self.assertEqual(pending.get("code"), "counterexample_pending_review", pending)
        self.assertEqual(pending.get("validity"), None)
        summary = pending.get("evidence_summary", {})
        self.assertEqual(summary.get("supported"), 1)
        self.assertEqual(summary.get("rejected"), [])
        associated = summary.get("associated_counterexamples")
        self.assertEqual(len(associated), 1, summary)
        self.assertEqual(associated[0].get("status"), "pending_review")
        self._assert_safe(pending, secrets=secrets)
        dumped = json.dumps(pending, ensure_ascii=False)
        self.assertNotIn("retracted", dumped)
        self.assertNotIn("superseded", dumped)
        self.assertNotIn("已撤回", dumped)

        early = {"time_from_ms": FROM, "time_to_ms": TO, "before_ms": BEFORE,
                 "valid_at_ms": t1, "known_as_of_ms": t2 - 1}
        unknown = self._call(
            self._args(member, t1, evidence=["m1"], counterexamples=["m2"], window=early),
            batch=batch, versions=versions,
        )
        self.assertIs(unknown.get("ok"), True, unknown)
        self.assertIs(unknown.get("allowed"), True, unknown)
        self.assertEqual(unknown.get("code"), "ok", unknown)
        statuses = [row.get("status") for row in unknown.get("evidence_summary", {}).get("associated_counterexamples", [])]
        self.assertIn("not_known_as_of", statuses)
        self._assert_safe(unknown, secrets=secrets)
        self._message("f2", "更正：周六alice没去", sender="wxid_bob", ts=t2 + 1000, quote_uid="e1")
        self.conn.commit()
        other_batch = dict(batch)
        other_batch["m3"] = self._piece("m3", "f2")[1]
        foreign = self._call(
            self._args(member, t1, evidence=["m1"], counterexamples=["m3"]),
            batch=other_batch, versions=versions,
        )
        self._assert_rejected(foreign, "counterexample_unverified", secrets=("wxid_bob", "更正：周六alice没去"))

        self._message("f3", "补充：届时带水", sender="wxid_alice", ts=t1 - 1, quote_uid="e1")
        self._message("f4", "顺便说一下别的", sender="wxid_alice", ts=t2 + 2000, quote_uid="")
        self.conn.commit()
        odd_batch = dict(batch)
        odd_batch["m4"] = self._piece("m4", "f3")[1]
        odd_batch["m5"] = self._piece("m5", "f4")[1]
        earlier = self._call(
            self._args(member, t1, evidence=["m1"], counterexamples=["m4"]),
            batch=odd_batch, versions=versions,
        )
        self._assert_rejected(earlier, "counterexample_unverified", secrets=("补充：届时带水",))
        no_quote = self._call(
            self._args(member, t1, evidence=["m1"], counterexamples=["m5"]),
            batch=odd_batch, versions=versions,
        )
        self._assert_rejected(no_quote, "counterexample_unverified", secrets=("顺便说一下别的",))

        for extra in ({"corrections": [{"corrects": "m1", "mode": "retract"}]}, {"confirmed": True}):
            out = self._call({**self._args(member, t1), **extra}, batch=batch, versions=versions)
            self._assert_rejected(out, "invalid_arguments", secrets=secrets)

    # ------------------------------------------------------------ 4. 正式来源修改/撤销：指纹失效
    def test_formal_source_modification_or_revocation_invalidates_fingerprint_and_support(self):
        member = self._member()
        t1 = FROM + 120_000
        self._message("e1", "原始已审批原话", sender="wxid_alice", ts=t1)
        self._source(member, "e1", "member_evidence", approved=True)
        self.conn.commit()
        versions = {member: 1}
        batch = self._batch("e1")

        baseline = timed_evidence.collect_timed_evidence(
            self.conn, self.scope, object_id=member, version=1,
            time_from_ms=FROM, time_to_ms=TO, before_ms=BEFORE, known_as_of_ms=KNOWN,
        )
        self.assertTrue(baseline["ok"], baseline)
        self.assertTrue(timed_evidence.revalidate_timed_evidence(self.conn, self.scope, baseline)["ok"])
        before = self._table_digest()
        first = self._call(self._args(member, t1), batch=batch, versions=versions)
        self.assertIs(first.get("allowed"), True, first)
        self.assertEqual(self._table_digest(), before)

        self.conn.execute("UPDATE messages SET content=? WHERE msg_uid=?", ("正式修订后的原话", "e1"))
        self.conn.commit()
        stale = timed_evidence.revalidate_timed_evidence(self.conn, self.scope, baseline)
        self.assertIs(stale["ok"], False, stale)
        changed = self._call(self._args(member, t1), batch=batch, versions=versions)
        self._assert_rejected(changed, "batch_unverified", secrets=("原始已审批原话", "正式修订后的原话", "wxid_alice"))
        fresh_snapshot = timed_evidence.collect_timed_evidence(
            self.conn, self.scope, object_id=member, version=1,
            time_from_ms=FROM, time_to_ms=TO, before_ms=BEFORE, known_as_of_ms=KNOWN,
        )
        self.assertTrue(fresh_snapshot["ok"], fresh_snapshot)
        self.assertNotEqual(fresh_snapshot["fingerprint"], baseline["fingerprint"])
        self.conn.execute("UPDATE objects SET version=2 WHERE id=?", (member,))
        self.conn.commit()
        new_batch = self._batch("e1")
        version_stale = self._call(self._args(member, t1), batch=new_batch, versions=versions)
        self._assert_rejected(version_stale, "version_mismatch", secrets=("wxid_alice", "正式修订后的原话"))

        self.conn.execute("UPDATE objects SET version=1 WHERE id=?", (member,))
        self.conn.execute(
            "UPDATE object_sources SET sharing_approved=0,approved_by='',approved_at=NULL "
            "WHERE object_id=? AND msg_uid='e1' AND source_role='member_evidence'",
            (member,),
        )
        self.conn.commit()
        revoked = timed_evidence.revalidate_timed_evidence(self.conn, self.scope, fresh_snapshot)
        self.assertIs(revoked["ok"], False, revoked)
        fresh_batch = self._batch("e1")
        gone = self._call(self._args(member, t1), batch=fresh_batch, versions=versions)
        self._assert_rejected(gone, "no_verifiable_evidence", secrets=("wxid_alice", "正式修订后的原话"))
        dumped = json.dumps([first, changed, version_stale, gone], ensure_ascii=False)
        self.assertNotIn("retracted", dumped)
        self.assertNotIn("superseded", dumped)

    # ------------------------------------------------------------ 5. 反例否决与排除
    def test_member_counterexample_veto_and_exclusion(self):
        member = self._member()
        t1 = FROM + 120_000
        t2 = t1 + 50_000
        self._message("e1", "周六我去布展", sender="wxid_alice", ts=t1)
        self._message("e2", "我周六确实去布展了", sender="wxid_alice", ts=t1)
        self._message("e3", "我周日去搬器材", sender="wxid_alice", ts=t2)
        for i, uid in enumerate(("e1", "e2", "e3"), 1):
            self._source(member, uid, "member_evidence", approved=True, order=i)
        self.conn.commit()
        versions = {member: 1}
        batch = self._batch("e1", "e2", "e3")
        secrets = ("wxid_alice", "周六我去布展", "我周六确实去布展了", "我周日去搬器材")

        veto = self._call(self._args(member, t1, evidence=["m1"], counterexamples=["m2"]),
                          batch=batch, versions=versions)
        self.assertIs(veto.get("ok"), True, veto)
        self.assertIs(veto.get("allowed"), False, veto)
        self.assertEqual(veto.get("code"), "counterexample_matched", veto)
        self.assertIsNone(veto.get("validity"))
        self.assertEqual(veto.get("evidence_summary", {}).get("counterexamples"),
                         [{"excluded": False, "reason": None}])
        self._assert_safe(veto, secrets=secrets)

        excluded = self._call(self._args(member, t1, evidence=["m1"], counterexamples=["m3"]),
                              batch=batch, versions=versions)
        self.assertIs(excluded.get("ok"), True, excluded)
        self.assertIs(excluded.get("allowed"), True, excluded)
        self.assertEqual(excluded.get("code"), "ok", excluded)
        self.assertEqual(excluded.get("validity"), {
            "mode": "occurrence", "valid_from_ms": t1, "valid_until_ms": t1 + 1,
        })
        self.assertEqual(excluded.get("evidence_summary", {}).get("counterexamples"),
                         [{"excluded": True, "reason": "outside_validity"}])
        self._assert_safe(excluded, secrets=secrets)

    # ------------------------------------------------------------ 6. 话题显式区间与真实来源
    def test_episode_requires_explicit_interval_real_sources_and_bounds_topic_dynamic(self):
        start, end = FROM + 30_000, FROM + 300_000
        ep = self._episode(start=start, end=end)
        t1, t2 = FROM + 100_000, FROM + 200_000
        self._message("p1", "周六先把展板装箱", sender="wxid_a", sender_name="甲", ts=t1)
        self._message("p2", "周日再从东门运器材", sender="wxid_b", sender_name="乙", ts=t2)
        self._source(ep, "p1", "episode_msg", approved=True, order=1)
        self._source(ep, "p2", "episode_msg", approved=True, order=2)
        self.conn.commit()
        versions = {ep: 1}
        batch = self._batch("p1", "p2")
        secrets = ("wxid_a", "wxid_b", "周六先把展板装箱", "周日再从东门运器材", "SECRET-TRANSCRIPT-FULL", "周末布展话题")

        event = self._call(self._args(ep, t1, evidence=["m1"]), batch=batch, versions=versions)
        self.assertIs(event.get("ok"), True, event)
        self.assertIs(event.get("allowed"), True, event)
        self.assertEqual(event.get("object_kind"), "episode")
        self.assertEqual(event.get("validity"), {
            "mode": "occurrence", "valid_from_ms": t1, "valid_until_ms": t1 + 1,
        })
        self._assert_safe(event, secrets=secrets)

        dynamic = self._call(self._args(ep, t1, evidence=["m1"], claim_kind="time_bound_dynamic"),
                             batch=batch, versions=versions)
        self.assertIs(dynamic.get("ok"), True, dynamic)
        self.assertIs(dynamic.get("allowed"), True, dynamic)
        self.assertEqual(dynamic.get("validity"), {
            "mode": "time_bound", "valid_from_ms": start, "valid_until_ms": end,
        })
        self.assertEqual(dynamic.get("evidence_summary", {}).get("supported"), 1)
        self._assert_safe(dynamic, secrets=secrets)

        outside = self._call(self._args(ep, end, evidence=["m1"], claim_kind="time_bound_dynamic"),
                             batch=batch, versions=versions)
        self.assertIs(outside.get("ok"), True, outside)
        self.assertIs(outside.get("allowed"), False, outside)
        self.assertEqual(outside.get("code"), "evidence_guard_rejected", outside)
        self.assertEqual(outside.get("evidence_summary", {}).get("rejected"), [{"reason": "outside_validity"}])

        bare = self._episode(start=start, end=end, title="只有标题 SECRET-TITLE", summary="只有摘要 SECRET-SUMMARY")
        self.conn.commit()
        none = self._call(self._args(bare, t1), batch=batch, versions={bare: 1})
        self._assert_rejected(none, "no_verifiable_evidence", secrets=("SECRET-TITLE", "SECRET-SUMMARY", "wxid_a"))
        early_ep = self._episode(start=FROM - 10_000, end=FROM + 100_000)
        self._message("p3", "边界外的话题原话", sender="wxid_a", ts=FROM + 20_000)
        self._source(early_ep, "p3", "episode_msg", approved=True)
        self.conn.commit()
        early = self._call(self._args(early_ep, FROM + 20_000), batch=self._batch("p3"),
                           versions={early_ep: 1})
        self._assert_rejected(early, "episode_outside_window", secrets=("wxid_a", "边界外的话题原话"))

        bad = self._episode(start=start, end=end)
        self._message("p4", "本群有效来源", sender="wxid_a", ts=t1)
        self._message("p5", "别群坏来源", sender="wxid_a", ts=t2, group=self.group2)
        self._source(bad, "p4", "episode_msg", approved=True)
        self._source(bad, "p5", "episode_msg", approved=True)
        self.conn.commit()
        bad_out = self._call(self._args(bad, t1), batch=self._batch("p4"), versions={bad: 1})
        self._assert_rejected(bad_out, "episode_source_unverified",
                              secrets=("wxid_a", "别群坏来源", "本群有效来源"))
        zero = self._episode(start=t1, end=t1)
        self._message("p6", "零长度区间原话", sender="wxid_a", ts=t1)
        self._source(zero, "p6", "episode_msg", approved=True)
        self.conn.commit()
        zero_dyn = self._call(self._args(zero, t1, claim_kind="time_bound_dynamic"),
                              batch=self._batch("p6"), versions={zero: 1})
        self._assert_rejected(zero_dyn, "invalid_topic_interval", secrets=("wxid_a", "零长度区间原话"))

    # ------------------------------------------------------------ 7. mN 绑定真实来源身份和版本
    def test_label_binding_checks_real_source_identity_version_not_only_text_and_time(self):
        member = self._member()
        t1 = FROM + 120_000
        self._message("e1", "同一句原话", sender="wxid_alice", ts=t1)
        self._source(member, "e1", "member_evidence", approved=True)
        self._message("e_decoy_other", "同一句原话", sender="wxid_alice_copy", sender_name="同名甲", ts=t1)
        self._source(member, "e_decoy_other", "member_evidence", approved=True)
        self._message("e_decoy_unapproved", "同一句原话", sender="wxid_alice", ts=t1)
        self._source(member, "e_decoy_unapproved", "member_evidence", approved=False)
        self.conn.commit()
        versions = {member: 1}
        batch = self._batch("e1", "e_decoy_other", "e_decoy_unapproved")
        secrets = ("wxid_alice", "wxid_alice_copy", "同名甲", "同一句原话", "e_decoy")

        good = self._call(self._args(member, t1, evidence=["m1"]), batch=batch, versions=versions)
        self.assertIs(good.get("allowed"), True, good)
        self._assert_safe(good, secrets=secrets)

        for label in ("m2", "m3"):
            out = self._call(self._args(member, t1, evidence=[label]), batch=batch, versions=versions)
            self._assert_rejected(out, "evidence_unverified", secrets=secrets)

        tampered = dict(batch)
        piece = tampered["m1"]
        tampered["m1"] = manifest.Piece(
            uid=piece.uid, stamp=piece.stamp, part=piece.part, parts=piece.parts,
            text=piece.text + "（被篡改）", sender=piece.sender, ts=piece.ts, quote=piece.quote, robot=piece.robot,
        )
        bad_piece = self._call(self._args(member, t1, evidence=["m1"]), batch=tampered, versions=versions)
        self._assert_rejected(bad_piece, "batch_unverified", secrets=secrets + ("被篡改",))

        stale = self._call(self._args(member, t1, evidence=["m1"]), batch=batch, versions={member: 2})
        self._assert_rejected(stale, "version_mismatch", secrets=secrets)
        self.conn.execute("UPDATE objects SET version=2 WHERE id=?", (member,))
        self.conn.commit()
        bumped = self._call(self._args(member, t1, evidence=["m1"]), batch=self._batch("e1"), versions=versions)
        self._assert_rejected(bumped, "version_mismatch", secrets=secrets)

    # ------------------------------------------------------------ 8. 越界参数、时窗、类型与永久化
    def test_out_of_bounds_arguments_windows_types_and_permanent_facts(self):
        member = self._member()
        t1 = FROM + 120_000
        self._message("e1", "本人已审批原话", sender="wxid_alice", ts=t1)
        self._source(member, "e1", "member_evidence", approved=True)
        self.conn.commit()
        versions = {member: 1}
        batch = self._batch("e1")
        base = self._args(member, t1, evidence=["m1"])
        secrets = ("wxid_alice", "同名甲", "本人已审批原话", "e1", "SECRET-PROFILE", "id:forged")
        before = self._table_digest()

        for extra in (
            {"identity_digest": "id:forged"}, {"member_id": member}, {"wxid": "wxid_alice"},
            {"occurred_at_ms": t1}, {"recorded_at_ms": t1}, {"valid_from_ms": t1},
            {"summary": "此人长期活跃"}, {"claim_label": "永久画像"}, {"text": "本人已审批原话"},
            {"label": "长期活跃"}, {"permanent": True}, {"mode": "confirm"},
        ):
            out = self._call({**base, **extra}, batch=batch, versions=versions)
            self._assert_rejected(out, "invalid_arguments", secrets=secrets)
        self._assert_rejected(self._call("not-an-object", batch=batch, versions=versions),
                              "invalid_arguments", secrets=secrets)
        self.assertEqual(self._table_digest(), before, "被拒绝的参数不得写库")
        for kind in ("permanent", "trait", "profile", "durable", "stable"):
            out = self._call({**base, "claim_kind": kind}, batch=batch, versions=versions)
            self._assert_rejected(out, "permanent_fact_forbidden", secrets=secrets)
            self.assertIs(out.get("persistent_allowed"), False)
            self.assertIs(out.get("time_bound"), True)
        for kind in ("unbounded", "", None, 1, "retract", "amend"):
            self._assert_rejected(self._call({**base, "claim_kind": kind}, batch=batch, versions=versions),
                                  "invalid_claim_kind", secrets=secrets)
        bad_windows = [
            {'time_from_ms': FROM, 'time_to_ms': TO, 'before_ms': BEFORE},
            {'time_from_ms': FROM, 'time_to_ms': TO, 'before_ms': BEFORE, 'valid_at_ms': t1, 'occurred_at_ms': t1},
            {'time_from_ms': TO, 'time_to_ms': FROM, 'before_ms': BEFORE, 'valid_at_ms': t1},
            {'time_from_ms': FROM, 'time_to_ms': TO, 'before_ms': FROM, 'valid_at_ms': t1},
            {'time_from_ms': FROM, 'time_to_ms': TO, 'before_ms': BEFORE, 'valid_at_ms': FROM - 1},
            {'time_from_ms': FROM, 'time_to_ms': TO, 'before_ms': BEFORE, 'valid_at_ms': BEFORE},
            {'time_from_ms': True, 'time_to_ms': TO, 'before_ms': BEFORE, 'valid_at_ms': t1},
            {'time_from_ms': FROM, 'time_to_ms': TO, 'before_ms': BEFORE, 'valid_at_ms': t1, 'known_as_of_ms': True},
        ]
        for window in bad_windows:
            out = self._call({**base, 'window': window}, batch=batch, versions=versions)
            self._assert_rejected(out, 'invalid_window', secrets=secrets)
        over_windows = [
            {'time_from_ms': FROM - 1, 'time_to_ms': TO, 'before_ms': BEFORE, 'valid_at_ms': t1},
            {'time_from_ms': FROM, 'time_to_ms': TO + 1, 'before_ms': BEFORE, 'valid_at_ms': t1},
            {'time_from_ms': FROM, 'time_to_ms': TO, 'before_ms': BEFORE + 1, 'valid_at_ms': t1},
        ]
        for window in over_windows:
            out = self._call({**base, 'window': window}, batch=batch, versions=versions)
            self._assert_rejected(out, 'window_exceeds_server_range', secrets=secrets)
        over = self._call({**base, 'window': {**base['window'], 'known_as_of_ms': KNOWN + 1}},
                          batch=batch, versions=versions)
        self._assert_rejected(over, 'known_as_of_exceeds_server_range', secrets=secrets)

        bad_ranges = [
            {'time_from_ms': FROM, 'time_to_ms': TO, 'before_ms': BEFORE},
            {**SERVER_RANGE, 'before_ms': FROM},
            {**SERVER_RANGE, 'time_to_ms': FROM - 1},
            {**SERVER_RANGE, 'known_as_of_ms': -1},
            {**SERVER_RANGE, 'time_from_ms': True},
            {**SERVER_RANGE, 'extra': 1},
        ]
        for bad_range in bad_ranges:
            out = self._call(base, batch=batch, versions=versions, server_range=bad_range)
            self._assert_rejected(out, 'invalid_server_range', secrets=secrets)
        for labels in ([], 'm1', ['m1', 'm1'], ['x1'], [f'm{i}' for i in range(1, 22)]):
            out = self._call({**base, 'evidence': labels}, batch=batch, versions=versions)
            self._assert_rejected(out, 'invalid_evidence', secrets=secrets)
        self._assert_rejected(self._call({**base, 'evidence': ['m9']}, batch=batch, versions=versions),
                              'evidence_not_in_batch', secrets=secrets)
        for cex in (['m1'], ['m2', 'm2'], 'm2', [f'm{i}' for i in range(2, 44)]):
            out = self._call({**base, 'counterexamples': cex}, batch=batch, versions=versions)
            self._assert_rejected(out, 'invalid_counterexamples', secrets=secrets)
        self._assert_rejected(self._call({**base, 'counterexamples': ['m9']}, batch=batch, versions=versions),
                              'counterexample_not_in_batch', secrets=secrets)
        self._assert_rejected(self._call({**base, 'object': 999_999}, batch=batch, versions=versions),
                              'object_not_seen', secrets=secrets)
        for bad_versions in ({member: 0}, {member: True}, {member: '1'}):
            out = self._call(base, batch=batch, versions=bad_versions)
            self._assert_rejected(out, 'invalid_object_version', secrets=secrets)
        self._assert_rejected(self._call({**base, 'object': '1'}, batch=batch, versions=versions),
                              'invalid_object', secrets=secrets)
        entity = self._object('entity', self.group)
        self.conn.execute(
            'INSERT INTO entities(object_id,scope_id,canonical_name,entity_type,domain,summary) VALUES(?,?,?,?,?,?)',
            (entity, self.group, '普通实体', 'procedure', '研发', '不是时点证据'),
        )
        self.conn.commit()
        self._assert_rejected(self._call({**base, 'object': entity}, batch=batch, versions={entity: 1}),
                              'unsupported_kind', secrets=secrets)
        archived = self._member(wxid='wxid_arch', display_name='归档成员')
        self._message('arch1', '归档成员原话', sender='wxid_arch', ts=t1)
        self._source(archived, 'arch1', 'member_evidence', approved=True)
        self.conn.execute("UPDATE objects SET status='archived' WHERE id=?", (archived,))
        self.conn.commit()
        arch_batch = self._batch('arch1')
        self._assert_rejected(self._call(self._args(archived, t1), batch=arch_batch, versions={archived: 1}),
                              'object_not_active', secrets=('wxid_arch', '归档成员', '归档成员原话'))

        other = self._member(wxid='wxid_other', display_name='同名甲')
        self._message('o1', '他人原话', sender='wxid_other', ts=t1 + 10_000)
        self.conn.commit()
        tail_before = self._table_digest()
        other_mix = dict(batch)
        other_mix['m2'] = self._piece('m2', 'o1')[1]
        self._assert_rejected(self._call({**base, 'evidence': ['m2']}, batch=other_mix, versions=versions),
                              'evidence_unverified', secrets=('wxid_other', '他人原话', '同名甲'))
        self._assert_rejected(self._call({**base, 'counterexamples': ['m2']}, batch=other_mix, versions=versions),
                              'counterexample_unverified', secrets=('wxid_other', '他人原话', '同名甲'))
        del other

        self.assertEqual(self._table_digest(), tail_before, "只读适配器不得改库")



if __name__ == "__main__":
    unittest.main()
