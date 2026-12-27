"""R5 治理调查 test_timed_evidence 接线红测：Manual.request 假模型 + 同群事件/待核对反例/越界/恢复。"""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for extra in ("src", "tools/eval", "tests/curator"):
    if str(ROOT / extra) not in sys.path:
        sys.path.insert(0, str(ROOT / extra))

from test_manual import DONE, FIND, REQ, SCOPE, launch, related, sample, service  # noqa: E402
from test_view_flow import VIEW_REQUEST, seed_projects  # noqa: E402
from wxbot_studio.curator import investigation, manifest  # noqa: E402
from wxbot_studio.curator.manifest import Piece  # noqa: E402
from wxbot_studio.curator.workspace import binding  # noqa: E402
from wxbot_studio.ontology.draft_policy import digest  # noqa: E402

DAY_START = 1796659200000
DAY_END = 1796745600000
BASE_TS = 1796691600000
EVENT_TS = BASE_TS + 10_000
FOLLOW_TS = EVENT_TS + 60_000
NOW_ISO = "2026-12-10T00:00:00Z"
TOOL = "test_timed_evidence"
FORBIDDEN_KEYS = frozenset({
    "id", "object", "subject", "record_id", "record_ids", "records", "supporting_ids",
    "rejected_evidence", "counterexample_results", "identity_digest", "source_refs",
    "fingerprint", "uid", "msg_uid", "wxid", "sender_wxid", "object_versions",
    "quote_uid", "member_id", "group_id", "scope_id", "label", "labels",
})


def _member(world, *, wxid="wxid_alice", display_name="同名甲", nickname="小艾", group=3):
    gid = int(world.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()[0])
    cur = world.execute(
        "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
        "VALUES('member',?,'active',1,?,?)", (gid, NOW_ISO, NOW_ISO),
    )
    oid = int(cur.lastrowid)
    world.execute(
        "INSERT INTO members(object_id,scope_id,scope_type,wxid,display_name,profile_summary) "
        "VALUES(?,?,'global',?,?,?)", (oid, gid, wxid, display_name, "SECRET-PROFILE"),
    )
    world.execute(
        "INSERT INTO group_members(group_scope_id,member_object_id,group_nickname,group_profile_summary,"
        "recent_status,active,version,updated_at) VALUES(?,?,?,?,?,1,1,?)",
        (group, oid, nickname, "SECRET-GROUP-PROFILE", "SECRET-RECENT-STATUS", NOW_ISO),
    )
    return oid


def _episode(world, *, start, end, group=3, title="周末布展话题"):
    cur = world.execute(
        "INSERT INTO objects(object_type,scope_id,status,version,created_at,updated_at) "
        "VALUES('episode',?,'active',1,?,?)", (group, NOW_ISO, NOW_ISO),
    )
    oid = int(cur.lastrowid)
    world.execute(
        "INSERT INTO episodes(object_id,group_scope_id,start_ts_ms,end_ts_ms,topic_title,summary,transcript) "
        "VALUES(?,?,?,?,?,?,?)",
        (oid, group, int(start), int(end), title, "SECRET-TOPIC-SUMMARY", "SECRET-TRANSCRIPT"),
    )
    return oid


def _message(world, uid, content, *, sender="wxid_alice", sender_name="随手昵称", ts, group=3,
             quote_uid="", created=NOW_ISO):
    world.execute(
        "INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,quote_uid,ts_ms,created_at) "
        "VALUES(?,?,?,?,'text',?,?,?,?)",
        (uid, group, sender, sender_name, content, quote_uid, int(ts), created),
    )


def _source(world, oid, uid, role, *, approved=True, order=0, approved_at=NOW_ISO):
    if approved:
        world.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) "
            "VALUES(?,?,?,?,1,'admin',?,?)", (oid, uid, role, order, approved_at, NOW_ISO),
        )
    else:
        world.execute(
            "INSERT INTO object_sources(object_id,msg_uid,source_role,source_order,sharing_approved,approved_by,approved_at,created_at) "
            "VALUES(?,?,?,?,0,'',NULL,?)", (oid, uid, role, order, NOW_ISO),
        )


def _window(valid_at, *, time_from=DAY_START, time_to=DAY_END - 1, before=DAY_END, known=None):
    value = {"time_from_ms": time_from, "time_to_ms": time_to, "before_ms": before,
             "valid_at_ms": valid_at}
    if known is not None:
        value["known_as_of_ms"] = known
    return value


def _timed(obj, valid_at, *, evidence=("m5",), counterexamples=None, claim_kind="event", window=None):
    args = {"object": obj, "window": _window(valid_at) if window is None else window,
            "evidence": list(evidence), "claim_kind": claim_kind}
    if counterexamples is not None:
        args["counterexamples"] = list(counterexamples)
    return {"tool": TOOL, "arguments": args}


def _inspect(oid):
    return {"tool": "inspect", "arguments": {"id": oid}}


def _event(m, job, step):
    return m.request("event", dict(related(job), seq=step["seq"]))


def _bucket(world):
    return binding(world, manifest.authorize(world, SCOPE["account"], SCOPE["room"]))


def _recover(job, req=REQ, **extra):
    return dict(req, parent=job["id"], recover=True, **extra)


def _walk_keys(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from _walk_keys(inner)
    elif isinstance(value, (list, tuple)):
        for inner in value:
            yield from _walk_keys(inner)


class GovernTimedTrialTest(unittest.TestCase):
    def _safe(self, out, secrets):
        dumped = json.dumps(out, ensure_ascii=False, sort_keys=True)
        self.assertFalse(set(_walk_keys(out)) & FORBIDDEN_KEYS, dumped)
        for secret in secrets:
            self.assertNotIn(secret, dumped)
        return dumped

    # ------------------------------------------------------------ 1. 正例 + 其它工具仍可用
    def test_manual_governance_timed_positive_keeps_other_tools_available(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, "tm-ev", "周六我去展台帮忙布展", sender="wxid_alice", ts=EVENT_TS)
            _source(w, member, "tm-ev", "member_evidence", approved=True, order=1)
            action = _timed(member, EVENT_TS, evidence=["m5"])
            observed = {}

            def after_timed(messages):
                observed["blob"] = json.dumps(messages, ensure_ascii=False)
                return FIND

            m = service(cfg, _inspect(member), action, after_timed, DONE)
            tables = ("objects", "object_sources", "messages", "proposals", "audit_logs", "outbox_events")
            before = {table: w.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in tables}
            job = launch(m, REQ)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(m.llm.calls, 4)
            rows = [e for e in job["events"] if e.get("tool") in ("inspect", TOOL, "find")]
            self.assertEqual([e["tool"] for e in rows], ["inspect", TOOL, "find"])
            self.assertEqual([e["status"] for e in rows], ["ok", "ok", "ok"])
            body = _event(m, job, rows[1])
            self.assertEqual(body["input"], action["arguments"])
            out = body["output"]
            self.assertIs(out.get("ok"), True, out)
            self.assertIs(out.get("allowed"), True, out)
            self.assertEqual(out.get("code"), "ok", out)
            self.assertEqual(out.get("object_kind"), "member")
            self.assertEqual(out.get("claim_kind"), "event")
            self.assertEqual(out.get("validity"), {
                "mode": "occurrence", "valid_from_ms": EVENT_TS, "valid_until_ms": EVENT_TS + 1,
            })
            self.assertIs(out.get("persistent_allowed"), False)
            self.assertIs(out.get("time_bound"), True)
            self.assertIs(out.get("identity_checked"), True)
            self.assertIs(out.get("time_checked"), True)
            summary = out.get("evidence_summary", {})
            self.assertEqual((summary.get("submitted"), summary.get("supported")), (1, 1))
            self.assertEqual(summary.get("rejected"), [])
            self.assertEqual(summary.get("counterexamples"), [])
            self._safe(out, secrets=("wxid_alice", "同名甲", "小艾", "SECRET-PROFILE",
                                     "SECRET-RECENT-STATUS", "周六我去展台帮忙布展", "tm-ev"))
            find_body = _event(m, job, rows[2])
            self.assertEqual(find_body["input"], FIND["arguments"])
            self.assertEqual(find_body["output"]["found"], [])
            for token in ("tm-ev", "wxid_alice", "SECRET-PROFILE"):
                self.assertNotIn(token, observed.get("blob", ""), token)
            after = {table: w.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in tables}
            self.assertEqual(after, before, "只读试查与其它只读工具不得写正式库或提案")

    # ------------------------------------------------------------ 2. 关联反例待核对 + 仅补充
    def test_manual_governance_associated_counterexample_is_pending_review_not_retracted(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, "tm-ev", "周六我去展台帮忙布展", sender="wxid_alice", ts=EVENT_TS)
            _message(w, "tm-fup", "更正：周六我没去展台，是别人去的", sender="wxid_alice",
                     ts=FOLLOW_TS, quote_uid="tm-ev")
            _source(w, member, "tm-ev", "member_evidence", approved=True, order=1)
            pending = _timed(member, EVENT_TS, evidence=["m5"], counterexamples=["m6"])
            supplement = _timed(member, EVENT_TS, evidence=["m5"])
            m = service(cfg, _inspect(member), pending, supplement, DONE)
            job = launch(m, REQ)
            self.assertEqual(job["status"], "completed", job["summary"])
            self.assertEqual(m.llm.calls, 4)
            rows = [e for e in job["events"] if e.get("tool") == TOOL]
            self.assertEqual([e["status"] for e in rows], ["ok", "ok"])
            first = _event(m, job, rows[0])["output"]
            self.assertIs(first.get("ok"), True, first)
            self.assertIs(first.get("allowed"), False, first)
            self.assertEqual(first.get("code"), "counterexample_pending_review", first)
            self.assertIsNone(first.get("validity"))
            summary = first.get("evidence_summary", {})
            self.assertEqual(summary.get("supported"), 1)
            self.assertEqual(summary.get("rejected"), [])
            associated = summary.get("associated_counterexamples")
            self.assertEqual(len(associated), 1, summary)
            self.assertEqual(associated[0], {"status": "pending_review", "reason": "same_person_followup_reference"})
            dumped = self._safe(first, secrets=("wxid_alice", "同名甲", "SECRET-PROFILE",
                                                 "周六我去展台帮忙布展", "更正：周六我没去展台", "tm-ev", "tm-fup"))
            for absent in ("retracted", "superseded", "已撤回"):
                self.assertNotIn(absent, dumped)
            second = _event(m, job, rows[1])["output"]
            self.assertIs(second.get("ok"), True, second)
            self.assertIs(second.get("allowed"), True, second)
            self.assertEqual(second.get("code"), "ok", second)
            self.assertEqual(second.get("validity"), {
                "mode": "occurrence", "valid_from_ms": EVENT_TS, "valid_until_ms": EVENT_TS + 1,
            })
            self._safe(second, secrets=("wxid_alice", "周六我去展台帮忙布展", "更正：周六我没去展台", "tm-ev", "tm-fup"))

    # ------------------------------------------------------------ 3. 未读、伪造身份参数与来源 UID 拒绝
    def test_manual_timed_unread_forged_identity_and_uid_are_refused_without_echo(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)
            forged = {'tool': TOOL, 'arguments': {
                'object': member, 'window': _window(EVENT_TS), 'evidence': ['m5'], 'claim_kind': 'event',
                'identity_digest': 'FORGED-ID-9X', 'wxid': 'wxid_forged_9Z', 'source_uid': 'tm-ev',
                'object_versions': {member: 1}, 'server_range': _window(EVENT_TS),
            }}
            seen = {}
            def after_forged(messages):
                seen['forged'] = json.dumps(messages, ensure_ascii=False)
                return {'tool': 'find', 'arguments': {'query': '蓝灯'}}

            def after_uid(messages):
                seen['uid'] = json.dumps(messages, ensure_ascii=False)
                return {'tool': 'find', 'arguments': {'query': '读书会'}}

            m = service(
                cfg,
                _timed(member, EVENT_TS, evidence=['m5']),
                _inspect(member),
                forged,
                after_forged,
                _timed(member, EVENT_TS, evidence=['tm-ev']),
                after_uid,
                _timed(999999, EVENT_TS, evidence=['m5']),
                DONE,
            )
            job = launch(m, REQ)
            self.assertEqual(job['status'], 'completed', job['summary'])
            self.assertEqual(m.llm.calls, 8)
            timed_rows = [e for e in job['events'] if e.get('tool') == TOOL]
            self.assertEqual(len(timed_rows), 4)
            self.assertTrue(all(e['status'] == 'error' for e in timed_rows), timed_rows)
            bodies = [_event(m, job, row) for row in timed_rows]
            for body in bodies:
                self.assertEqual(set(body['output']), {'refused'})
                self.assertTrue(body['output']['refused'])
            forged_body, uid_body = bodies[1], bodies[2]
            self.assertEqual(forged_body['input'], {'invalid_request': True})
            self.assertEqual(uid_body['input'], {'invalid_request': True})
            forbidden = ('FORGED-ID-9X', 'wxid_forged_9Z', 'tm-ev', 'identity_digest', 'object_versions', 'source_uid')
            for body in (forged_body, uid_body):
                detail = body['output']['refused']
                dumped = json.dumps(body, ensure_ascii=False)
                for bad in forbidden:
                    self.assertNotIn(bad, detail, bad)
                    self.assertNotIn(bad, dumped, bad)
            for key in ('forged', 'uid'):
                blob = seen.get(key, '')
                for bad in ('FORGED-ID-9X', 'wxid_forged_9Z', 'tm-ev', 'wxid_alice'):
                    self.assertNotIn(bad, blob, (key, bad))
            self.assertEqual([e['status'] for e in job['events'] if e.get('tool') == 'find'], ['ok', 'ok'])
            for body in (bodies[0], bodies[3]):
                self.assertNotIn('999999', body['output']['refused'])
                self.assertNotIn('tm-ev', json.dumps(body, ensure_ascii=False))
            self.assertTrue(w.execute('SELECT count(*) FROM objects').fetchone()[0] >= 1)
    # ------------------------------------------------------------ 4. 查阅后改版本/撤来源拒绝
    def test_manual_timed_changed_object_or_source_after_inspect_is_refused(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)

            def bump_version(_messages):
                w.execute('UPDATE objects SET version=2 WHERE id=?', (member,))
                return _timed(member, EVENT_TS, evidence=['m5'])

            m = service(cfg, _inspect(member), bump_version, DONE)
            job = launch(m, REQ)
            self.assertEqual(job['status'], 'failed')
            self.assertIn('知识目录发生变化', job['summary'])
            self.assertEqual(m.llm.calls, 2)
            self.assertFalse(any(e.get('tool') == TOOL and e.get('status') == 'ok' for e in job['events']))

        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)

            def revoke_source(_messages):
                w.execute("UPDATE object_sources SET sharing_approved=0,approved_by='',approved_at=NULL "
                          "WHERE object_id=? AND msg_uid='tm-ev'", (member,))
                return _timed(member, EVENT_TS, evidence=['m5'])

            m = service(cfg, _inspect(member), revoke_source, FIND, DONE)
            job = launch(m, REQ)
            self.assertEqual(job['status'], 'completed', job['summary'])
            self.assertEqual(m.llm.calls, 4)
            timed_rows = [e for e in job['events'] if e.get('tool') == TOOL]
            self.assertEqual([e['status'] for e in timed_rows], ['error'])
            detail = _event(m, job, timed_rows[0])['output']['refused']
            self.assertIn('no_verifiable_evidence', detail)
            for bad in ('tm-ev', 'wxid_alice', '周六我去展台帮忙布展'):
                self.assertNotIn(bad, detail)
            self.assertEqual([e['status'] for e in job['events'] if e.get('tool') == 'find'], ['ok'])

    # ------------------------------------------------------------ 5a. 客户端放大时窗/已知截止拒绝
    def test_manual_timed_windows_outside_server_spec_are_refused(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)
            too_wide = _window(EVENT_TS, time_to=DAY_END + 1)
            future_known = int(time.time() * 1000) + 60_000
            future_known_window = _window(EVENT_TS, known=future_known)
            missing_valid = {'time_from_ms': DAY_START, 'time_to_ms': DAY_END - 1, 'before_ms': DAY_END}
            m = service(
                cfg,
                _inspect(member),
                _timed(member, EVENT_TS, evidence=['m5'], window=too_wide),
                {'tool': 'find', 'arguments': {'query': '蓝灯'}},
                _timed(member, EVENT_TS, evidence=['m5'], window=future_known_window),
                {'tool': 'find', 'arguments': {'query': '读书会'}},
                _timed(member, EVENT_TS, evidence=['m5'], window=missing_valid),
                DONE,
            )
            job = launch(m, REQ)
            self.assertEqual(job['status'], 'completed', job['summary'])
            self.assertEqual(m.llm.calls, 7)
            timed_rows = [e for e in job['events'] if e.get('tool') == TOOL]
            self.assertEqual([e['status'] for e in timed_rows], ['error', 'error', 'error'])
            details = [_event(m, job, row)['output']['refused'] for row in timed_rows]
            self.assertIn('window_exceeds_server_range', details[0])
            self.assertIn('known_as_of_exceeds_server_range', details[1])
            self.assertIn('参数无效', details[2])
            for detail in details:
                for bad in ('tm-ev', 'wxid_alice', '周六我去展台帮忙布展', 'SECRET-PROFILE'):
                    self.assertNotIn(bad, detail)
            self.assertEqual([e['status'] for e in job['events'] if e.get('tool') == 'find'], ['ok', 'ok'])
            self.assertEqual(sum(1 for e in job['events'] if e.get('tool') == TOOL) , 3)

    # ------------------------------------------------------------ 5b. 受限任务禁用与服务端时窗导出
    def test_timed_tool_gates_restricted_tasks_and_derives_server_range(self):
        now = DAY_END + 1000
        base = {'mode': 'range', 'model': 'deepseek', 'object': None, 'semantic': False,
                'begin': DAY_START, 'end': DAY_END}
        piece = Piece('uid', 'stamp', 0, 1, '原文', '甲', DAY_START, '', False)
        host = {'store': object(), 'bucket': 'a' * 64, 'job': 'job-1', 'recheck': lambda ctx: True}
        self.assertEqual(investigation._timed_server_range(base, now), {
            'time_from_ms': DAY_START, 'time_to_ms': DAY_END - 1,
            'before_ms': DAY_END, 'known_as_of_ms': now,
        })
        self.assertTrue(investigation._timed_tool_enabled(base, [piece], host, now_ms=now))
        self.assertNotIn(TOOL, investigation._available(base))
        for bad in ({**base, 'begin': None}, {**base, 'end': None}, {**base, 'begin': '0'},
                    {**base, 'end': True}, {**base, 'begin': 0, 'end': 0}, {**base, 'begin': 20, 'end': 10}):
            self.assertIsNone(investigation._timed_server_range(bad, now), bad)
            self.assertFalse(investigation._timed_tool_enabled(bad, [piece], host, now_ms=now), bad)
        self.assertFalse(investigation._timed_tool_enabled(base, [], host, now_ms=now))
        self.assertFalse(investigation._timed_tool_enabled(base, [piece], None, now_ms=now))
        self.assertFalse(investigation._timed_tool_enabled(base, [piece], host, now_ms=True))
        for flag, value in (('mode', 'catalog'), ('model', 'local'), ('day_review', True),
                            ('source_focus', 'm1'), ('source_refs', ['u1']), ('compare_ids', [1]),
                            ('archive_ids', [1]), ('sequence', {'id': 's'}), ('probe_topics', {'x': 1}),
                            ('discover', {'x': 1}), ('audit_view', {'x': 1})):
            spec = dict(base, **{flag: value})
            self.assertFalse(investigation._timed_tool_enabled(spec, [piece], host, now_ms=now), flag)

        with sample() as (cfg, w):
            seed_projects(w)
            before = (w.execute('SELECT count(*) FROM objects').fetchone()[0],
                      w.execute('SELECT count(*) FROM proposals').fetchone()[0])
            m = service(cfg, _timed(1, EVENT_TS, evidence=['m1']), DONE)
            job = launch(m, dict(VIEW_REQUEST))
            self.assertEqual(job['status'], 'completed', job['summary'])
            self.assertEqual(m.llm.calls, 2)
            rows = [e for e in job['events'] if e.get('tool') == TOOL]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['status'], 'error')
            body = _event(m, job, rows[0])
            self.assertEqual(set(body['output']), {'refused'})
            self.assertIn('未开放', body['output']['refused'])
            after = (w.execute('SELECT count(*) FROM objects').fetchone()[0],
                     w.execute('SELECT count(*) FROM proposals').fetchone()[0])
            self.assertEqual(after, before)

    # ------------------------------------------------------------ 6a. 断点重算同结果并恢复
    def test_manual_timed_breakpoint_recomputes_same_result_and_resumes(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)
            action = _timed(member, EVENT_TS, evidence=['m5'])

            def interrupt(_messages):
                raise ConnectionError('not-for-persistence')

            first = launch(service(cfg, _inspect(member), action, interrupt), REQ)
            self.assertEqual(first['status'], 'failed')
            self.assertEqual(first['recovery']['tools'], 2)
            bucket = _bucket(w)
            probe = service(cfg)
            raw = probe.log.get(bucket, first['id'])
            point = raw['_resume']
            self.assertIsNotNone(point)
            ops = point['operations']
            self.assertEqual([op['tool'] for op in ops], ['inspect', TOOL])
            op = ops[1]
            self.assertEqual(op['arguments'], action['arguments'])
            tool_rows = [e for e in first['events'] if e.get('tool') == TOOL]
            self.assertEqual(len(tool_rows), 1)
            original = _event(probe, first, tool_rows[0])['output']
            self.assertEqual(op['digest'], digest(original))
            raw_point = json.dumps(point, ensure_ascii=False)
            for bad in ('tm-ev', 'wxid_alice', '周六我去展台帮忙布展', 'SECRET-PROFILE'):
                self.assertNotIn(bad, raw_point)
            observed = []

            def continue_model(messages):
                observed.append(json.dumps(messages, ensure_ascii=False))
                return FIND if len(observed) == 1 else DONE

            resumed = service(cfg, continue_model)
            recovered = launch(resumed, _recover(first))
            self.assertEqual(recovered['status'], 'completed', recovered['summary'])
            self.assertEqual(resumed.llm.calls, 2)
            restored = [e for e in recovered['events']
                        if e.get('kind') == 'checkpoint' and e.get('label', '').startswith('重验 · ')]
            self.assertEqual(len(restored), 2)
            bodies = [_event(resumed, recovered, e) for e in restored]
            timed_restored = next(b for b in bodies
                                  if isinstance(b.get('input'), dict) and b['input'].get('tool') == TOOL)
            self.assertEqual(timed_restored['output'], original)
            self.assertFalse(any(e.get('kind') == 'tool' and e.get('tool') == TOOL for e in recovered['events']))
            for blob in observed:
                for bad in ('tm-ev', 'SECRET-PROFILE'):
                    self.assertNotIn(bad, blob)
            self.assertEqual([e['status'] for e in recovered['events'] if e.get('tool') == 'find'], ['ok'])
    # ------------------------------------------------------------ 6b. 断点重算不同结果拒绝
    def test_manual_timed_breakpoint_rejects_changed_recomputation(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)
            action = _timed(member, EVENT_TS, evidence=['m5'])

            def interrupt(_messages):
                raise ConnectionError('not-for-persistence')

            first = launch(service(cfg, _inspect(member), action, interrupt), REQ)
            self.assertEqual(first['status'], 'failed')
            original_call = investigation.timed_trial.call_tool

            def altered(world, arguments, **kwargs):
                out = original_call(world, arguments, **kwargs)
                out = json.loads(json.dumps(out))
                if out.get('ok') is True and isinstance(out.get('validity'), dict):
                    out['validity']['valid_until_ms'] += 1
                return out

            resumed = service(cfg, FIND, DONE)
            with patch.object(investigation.timed_trial, 'call_tool', side_effect=altered):
                recovered = launch(resumed, _recover(first))
            self.assertEqual(recovered['status'], 'failed')
            self.assertIn('工具结果已变化', recovered['summary'])
            self.assertEqual(resumed.llm.calls, 0)

    # ------------------------------------------------------------ 6c. 调用前重验
    def test_manual_timed_recheck_before_call_blocks_revoked_scope(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)
            action = _timed(member, EVENT_TS, evidence=['m5'])

            def revoke_then_timed(_messages):
                w.execute("UPDATE account_groups SET state='inactive'")
                return action

            bucket = _bucket(w)
            m = service(cfg, _inspect(member), revoke_then_timed, DONE)
            preview = m.request('preview', REQ)
            started = m.request('start', dict(REQ, token=preview['token'], consent=True))
            raw = m.log.get(bucket, started['id'])
            self.assertEqual(raw.get('status'), 'failed')
            self.assertTrue(any(msg in raw.get('summary', '') for msg in ('授权已失效', '时效证据试查不再继续')))
            self.assertEqual(m.llm.calls, 2)
            point = raw.get('_resume')
            self.assertIsNotNone(point)
            self.assertEqual([op['tool'] for op in point['operations']], ['inspect'])
            self.assertFalse(any(e.get('tool') == TOOL and e.get('status') == 'ok' for e in raw.get('events', [])))

    # ------------------------------------------------------------ 6d. 调用后重验
    def test_manual_timed_recheck_after_call_discards_result_on_revocation(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)
            action = _timed(member, EVENT_TS, evidence=['m5'])
            original_call = investigation.timed_trial.call_tool
            flag = {'revoked': False}

            def call_then_revoke(world, arguments, **kwargs):
                out = original_call(world, arguments, **kwargs)
                if not flag['revoked']:
                    w.execute("UPDATE account_groups SET state='inactive'")
                    flag['revoked'] = True
                return out

            bucket = _bucket(w)
            m = service(cfg, _inspect(member), action, DONE)
            preview = m.request('preview', REQ)
            with patch.object(investigation.timed_trial, 'call_tool', side_effect=call_then_revoke):
                started = m.request('start', dict(REQ, token=preview['token'], consent=True))
            raw = m.log.get(bucket, started['id'])
            self.assertEqual(raw.get('status'), 'failed')
            self.assertIn('时效证据试查不再继续', raw.get('summary', ''))
            self.assertEqual(m.llm.calls, 2)
            point = raw.get('_resume')
            self.assertIsNotNone(point)
            self.assertEqual([op['tool'] for op in point['operations']], ['inspect'])
            self.assertFalse(any(e.get('tool') == TOOL and e.get('status') == 'ok' for e in raw.get('events', [])))

    # ------------------------------------------------------------ 6e. 调用前重验（最后窗口撤权）
    def test_manual_timed_before_act_recheck_blocks_revocation(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)
            action = _timed(member, EVENT_TS, evidence=['m5'])
            original_trace = investigation._timed_trace_arguments

            def trace_then_revoke(args):
                w.execute("UPDATE account_groups SET state='inactive'")
                return original_trace(args)

            bucket = _bucket(w)
            m = service(cfg, _inspect(member), action, DONE)
            preview = m.request('preview', REQ)
            with patch.object(investigation, '_timed_trace_arguments', side_effect=trace_then_revoke), \
                 patch.object(investigation.timed_trial, 'call_tool', side_effect=AssertionError('must not call')):
                started = m.request('start', dict(REQ, token=preview['token'], consent=True))
            raw = m.log.get(bucket, started['id'])
            self.assertEqual(raw.get('status'), 'failed')
            self.assertIn('时效证据试查不再继续', raw.get('summary', ''))
            self.assertEqual(m.llm.calls, 2)
            point = raw.get('_resume')
            self.assertIsNotNone(point)
            self.assertEqual([op['tool'] for op in point['operations']], ['inspect'])
    # ------------------------------------------------------------ 6f. 调用前完整来源重验
    def test_manual_timed_source_change_before_act_fails_program_recheck(self):
        with sample() as (cfg, w):
            member = _member(w)
            _message(w, 'tm-ev', '周六我去展台帮忙布展', sender='wxid_alice', ts=EVENT_TS)
            _source(w, member, 'tm-ev', 'member_evidence', approved=True, order=1)
            action = _timed(member, EVENT_TS, evidence=['m5'])
            original_trace = investigation._timed_trace_arguments

            def trace_then_change(args):
                w.execute("UPDATE messages SET content='被改写的原话' WHERE msg_uid='tm-ev'")
                return original_trace(args)

            bucket = _bucket(w)
            m = service(cfg, _inspect(member), action, DONE)
            preview = m.request('preview', REQ)
            with patch.object(investigation, '_timed_trace_arguments', side_effect=trace_then_change), \
                 patch.object(investigation.timed_trial, 'call_tool', side_effect=AssertionError('must not call')):
                started = m.request('start', dict(REQ, token=preview['token'], consent=True))
            raw = m.log.get(bucket, started['id'])
            self.assertEqual(raw.get('status'), 'failed')
            self.assertIn('时效证据试查不再继续', raw.get('summary', ''))
            self.assertEqual(m.llm.calls, 2)
            point = raw.get('_resume')
            self.assertIsNotNone(point)
            self.assertEqual([op['tool'] for op in point['operations']], ['inspect'])
            self.assertFalse(any(e.get('tool') == TOOL and e.get('status') == 'ok' for e in raw.get('events', [])))
    # ------------------------------------------------------------ 1b. inspect_many 确认的话题
    def test_manual_timed_allows_episode_confirmed_by_inspect_many(self):
        with sample() as (cfg, w):
            ep = _episode(w, start=DAY_START + 30_000, end=DAY_END - 60_000, group=3)
            _message(w, 'tm-ep', '周六先把展板装箱', sender='wxid_x', sender_name='甲', ts=EVENT_TS)
            _source(w, ep, 'tm-ep', 'episode_msg', approved=True, order=1)
            action = _timed(ep, EVENT_TS, evidence=['m5'])
            m = service(cfg, {'tool': 'inspect_many', 'arguments': {'ids': [ep]}}, action, DONE)
            job = launch(m, REQ)
            self.assertEqual(job['status'], 'completed', job['summary'])
            self.assertEqual(m.llm.calls, 3)
            rows = [e for e in job['events'] if e.get('tool') == TOOL]
            self.assertEqual([e['status'] for e in rows], ['ok'])
            out = _event(m, job, rows[0])['output']
            self.assertIs(out.get('ok'), True, out)
            self.assertIs(out.get('allowed'), True, out)
            self.assertEqual(out.get('object_kind'), 'episode')
            self.assertEqual(out.get('validity'), {
                'mode': 'occurrence', 'valid_from_ms': EVENT_TS, 'valid_until_ms': EVENT_TS + 1,
            })
            self._safe(out, secrets=('wxid_x', '周六先把展板装箱', 'tm-ep', 'SECRET-TOPIC-SUMMARY', 'SECRET-TRANSCRIPT'))

if __name__ == "__main__":
    unittest.main()
