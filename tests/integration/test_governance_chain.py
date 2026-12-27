"""tests.integration · 治理链路端到端（Curator 出提案 → 人审落地 → 审计可查）。

这是 W7 的**收口测试**：前面各模块的单测各自证明了自己，这里只证明一件事——
把四段接起来，一条知识从「群里的长文」走到「正式对象 + 审计」，中途一步不漏、一步不多。

覆盖：
1. 全链路：假 provider 跑 Curator → 提案 pending（正式对象一行不多）→ approve → 对象落地 + 审计 + outbox + 证据保留
2. 落地的作用域是**主群**而不是 Global（分类方案 A 的行为验证）
3. 同 run_id 重跑不产生第二条提案（幂等键服务端生成）
4. 重复审批：第二次 not_pending，不会产生第二个对象、第二条审计
5. 版本冲突链路：提案基于旧版本 → conflict，业务对象零写入
6. 拒绝链路：reject 只改状态，不留审计

可直接运行：python tests/integration/test_governance_chain.py
"""
from __future__ import annotations

import json
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.curator import agent  # noqa: E402
from wxbot_studio.ontology import approval, repo, scope_policy  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"
NOW_MS = int(datetime(2026, 12, 10, tzinfo=timezone.utc).timestamp() * 1000)
LONG_POST = "第一章·渡口来信\n" + "渡口的邮差背起行囊，准备迎接第一班船。" * 40
SECOND_POST = "第三章·灯塔初见\n" + "阿棠提着旧灯走到塔下，远处传来两声汽笛。" * 30


# ---------------------------------------------------------------- 夹具
def _world():
    """临时 world.db：Global + 账号 + 主群 + 另一群 + 两段长文。"""
    tmp = scratch_dir(prefix="wxbot-studio-chain-")
    conn = db.connect(tmp / "world.db")
    schema_world.init(conn)
    ids = {"global": schema_world.ensure_global_scope(conn)}

    conn.execute("INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('account','acc-1',?)", (TS,))
    ids["account"] = int(conn.execute("SELECT id FROM scopes WHERE scope_key='acc-1'").fetchone()[0])
    conn.execute(
        "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name, created_at, updated_at)"
        " VALUES(?,'account','acc-1','wxid_bot','示例助手',?,?)", (ids["account"], TS, TS)
    )
    for key, name in (("main@chatroom", "主群"), ("other@chatroom", "别的群")):
        conn.execute("INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', ?, ?)", (key, TS))
        sid = int(conn.execute("SELECT id FROM scopes WHERE scope_key=?", (key,)).fetchone()[0])
        conn.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?,?,?,?,?)",
            (sid, key, name, TS, TS),
        )
        ids[key] = sid
    for index, (uid, content) in enumerate((("m:1", LONG_POST), ("m:2", SECOND_POST))):
        conn.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, content, ts_ms, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (uid, ids["main@chatroom"], "成员甲", "伙伴", content, 1700000000000 + index, TS),
        )
    ids["scope_set"] = scope_policy.resolve_scope_set(
        ids["global"], ids["account"], ids["main@chatroom"]
    )
    return conn, ids


class FakeLLM:
    """按脚本回话的假 provider：不联网、可断言「模型看到了什么」。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    def __call__(self, messages):
        self.seen.append(list(messages))
        content = self.replies.pop(0) if self.replies else json.dumps({"done": True, "summary": "结束"})
        return {"content": content, "usage": {"total_tokens": 40}}


def _create_work_script() -> list[str]:
    """两步出提案：先看长文，再提案建作品，最后 done。"""
    return [
        json.dumps({"tool": "detect_long_posts", "arguments": {"min_chars": 100, "limit": 5}},
                   ensure_ascii=False),
        json.dumps({
            "tool": "propose_create_object",
            "arguments": {
                "object_type": "work",
                "fields": {"title": "《示例作品07》", "work_type": "novel", "overview": "群内连载小说"},
                "rationale": "群内连续多段长文是同一部小说的分章正文，本体里还没有承载它的作品",
                "evidence_msg_uids": ["m:1", "m:2"],
            },
        }, ensure_ascii=False),
        json.dumps({"done": True, "summary": "提了 1 条建作品的提案"}, ensure_ascii=False),
    ]


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


def _run(conn, ids, replies, run_id=None):
    return agent.run(
        conn,
        scope_set=ids["scope_set"],
        trigger="manual",
        group_scope_id=ids["main@chatroom"],
        time_range=(0, NOW_MS),
        llm=FakeLLM(replies),
        run_id=run_id,
        now_ms=NOW_MS,
    )


# ---------------------------------------------------------------- 1. 全链路
def test_full_chain_from_group_post_to_audited_object():
    """群里的长文 → 提案（pending，不动对象）→ 人审 → 正式对象 + 审计 + outbox + 证据。"""
    conn, ids = _world()
    try:
        objects_before = _count(conn, "SELECT COUNT(*) FROM objects")
        outbox_before = _count(conn, "SELECT COUNT(*) FROM outbox_events")

        result = _run(conn, ids, _create_work_script())

        # ① Curator 段：只写轨迹与提案
        assert result.status == "completed", (result.status, result.reason)
        assert len(result.proposal_ids) == 1, result.proposal_ids
        proposal_id = result.proposal_ids[0]
        assert _count(conn, "SELECT COUNT(*) FROM objects") == objects_before, "提案阶段不许写正式对象"
        assert _count(conn, "SELECT COUNT(*) FROM outbox_events") == outbox_before
        assert _count(conn, "SELECT COUNT(*) FROM auditor_logs" if False else "SELECT COUNT(*) FROM audit_logs") == 0
        row = conn.execute("SELECT action_type, review_status, target_object_id, base_version FROM proposals"
                           " WHERE id=?", (proposal_id,)).fetchone()
        assert row[0] == "create_object" and row[1] == "pending"
        assert row[2] is None and row[3] is None, "create_object 不该有 target 与 base_version"
        assert _count(conn, "SELECT COUNT(*) FROM proposal_evidence WHERE proposal_id=?", (proposal_id,)) == 2
        assert _count(conn, "SELECT COUNT(*) FROM curator_runs WHERE run_id=?", (result.run_id,)) == 1

        # ② 审批段：人点批准，同一个事务里落地
        outcome = approval.approve(conn, proposal_id, allowed_scope_ids=[ids["main@chatroom"]],
                                   actor_type="owner", actor_id="owner-1")
        assert outcome.outcome == "success", outcome
        work_id = outcome.object_id
        assert work_id and outcome.to_version == 1

        work = conn.execute("SELECT title, work_type, scope_id FROM works WHERE object_id=?", (work_id,)).fetchone()
        assert work[0] == "《示例作品07》" and work[1] == "novel"
        assert int(work[2]) == ids["main@chatroom"], "派生知识应落在主群作用域，不是 Global"
        assert _count(conn, "SELECT COUNT(*) FROM objects") == objects_before + 1

        # ③ 审计与 outbox
        audit_row = conn.execute(
            "SELECT action, actor_type, actor_id, from_version, to_version, proposal_id"
            " FROM audit_logs WHERE target_object_id=?", (work_id,)
        ).fetchone()
        assert audit_row[0] == "create_object" and audit_row[1] == "owner"
        assert audit_row[2] == "owner-1" and audit_row[3] is None and audit_row[4] == 1
        assert int(audit_row[5]) == proposal_id
        assert _count(conn, "SELECT COUNT(*) FROM outbox_events") == outbox_before + 1
        assert conn.execute("SELECT event_type FROM outbox_events ORDER BY seq DESC LIMIT 1").fetchone()[0] == "upsert"

        # ④ 提案状态与证据都留着（可回溯）
        assert conn.execute("SELECT review_status FROM proposals WHERE id=?", (proposal_id,)).fetchone()[0] == "approved"
        assert _count(conn, "SELECT COUNT(*) FROM proposal_evidence WHERE proposal_id=?", (proposal_id,)) == 2
    finally:
        conn.close()


# ---------------------------------------------------------------- 2. 幂等重跑
def test_duplicate_proposal_inside_one_run_is_idempotent():
    """同一轮里模型把同一件事提两遍：幂等键命中，只留一条提案（第二次拿到同一个 id）。

    为什么不是「同 run_id 重跑」：curator_runs.run_id 是主键，一轮运行只允许一行轨迹，
    重放整轮会在写轨迹时就失败（那是刻意的——运行轨迹不该被覆盖）。所以幂等真正要挡的
    是「模型在一轮里重复提同一件事」，这条测试挡的就是它。
    """
    conn, ids = _world()
    try:
        twice = [
            _create_work_script()[0],
            _create_work_script()[1],
            _create_work_script()[1],              # 同样的提案再来一次
            json.dumps({"done": True, "summary": "提了 1 条（重复的那次被幂等挡了）"}, ensure_ascii=False),
        ]
        result = _run(conn, ids, twice, run_id="cur_fixed_000001")
        assert result.status == "completed", (result.status, result.reason)
        assert result.proposal_ids == [result.proposal_ids[0]], result.proposal_ids
        assert _count(conn, "SELECT COUNT(*) FROM proposals") == 1, "同一轮里的重复提案必须被幂等挡住"
        assert _count(conn, "SELECT COUNT(*) FROM proposal_evidence") == 2
        assert _count(conn, "SELECT COUNT(*) FROM curator_runs") == 1
    finally:
        conn.close()


def test_run_id_cannot_be_replayed():
    """curator_runs.run_id 是主键：同一 run_id 重放整轮会被拒（轨迹不予覆盖）。"""
    conn, ids = _world()
    try:
        _run(conn, ids, _create_work_script(), run_id="cur_fixed_000001")
        try:
            _run(conn, ids, _create_work_script(), run_id="cur_fixed_000001")
        except ValueError as exc:
            assert "cur_fixed_000001" in str(exc)
        else:
            raise AssertionError("同一 run_id 重放竟然被接受了")
        assert _count(conn, "SELECT COUNT(*) FROM curator_runs") == 1
    finally:
        conn.close()


def test_different_run_creates_second_proposal():
    """换 run_id（另一天再巡检一次）：应当产生新提案，不是被上一条吞掉。"""
    conn, ids = _world()
    try:
        a = _run(conn, ids, _create_work_script(), run_id="cur_fixed_000001")
        b = _run(conn, ids, _create_work_script(), run_id="cur_fixed_000002")
        assert a.proposal_ids != b.proposal_ids
        assert _count(conn, "SELECT COUNT(*) FROM proposals") == 2
    finally:
        conn.close()


# ---------------------------------------------------------------- 3. 重复审批
def test_second_approval_is_not_pending_and_creates_no_second_object():
    conn, ids = _world()
    try:
        result = _run(conn, ids, _create_work_script())
        pid = result.proposal_ids[0]
        assert approval.approve(conn, pid).outcome == "success"
        objects_after = _count(conn, "SELECT COUNT(*) FROM objects")
        audit_after = _count(conn, "SELECT COUNT(*) FROM audit_logs")

        again = approval.approve(conn, pid)
        assert again.outcome == "failed" and again.code == "not_pending", again
        assert _count(conn, "SELECT COUNT(*) FROM objects") == objects_after
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == audit_after
    finally:
        conn.close()


# ---------------------------------------------------------------- 4. 冲突链路
def test_conflict_chain_keeps_object_untouched():
    """基于旧版本的 update 提案：人审时对象已被改过 → conflict，对象与审计都不动。"""
    conn, ids = _world()
    try:
        work_id = repo.create_object(conn, "work", ids["main@chatroom"],
                                     {"title": "原题", "work_type": "novel"})
        replies = [
            json.dumps({"tool": "propose_update_object",
                        "arguments": {"object_id": work_id, "fields": {"title": "新题"},
                                      "rationale": "改标题"}}, ensure_ascii=False),
            json.dumps({"done": True, "summary": "提了 1 条改标题提案"}, ensure_ascii=False),
        ]
        result = _run(conn, ids, replies)
        pid = result.proposal_ids[0]
        assert conn.execute("SELECT base_version FROM proposals WHERE id=?", (pid,)).fetchone()[0] == 1

        # 有人先改了对象
        repo.update_object(conn, work_id, 1, {"title": "别人先改的"})
        audit_before = _count(conn, "SELECT COUNT(*) FROM audit_logs")

        outcome = approval.approve(conn, pid)
        assert outcome.outcome == "conflict", outcome
        assert outcome.code == "version_conflict"
        assert conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0] == "conflict"
        assert conn.execute("SELECT title FROM works WHERE object_id=?", (work_id,)).fetchone()[0] == "别人先改的"
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == audit_before
    finally:
        conn.close()


# ---------------------------------------------------------------- 5. 拒绝链路
def test_reject_chain_leaves_no_audit_and_no_object():
    conn, ids = _world()
    try:
        result = _run(conn, ids, _create_work_script())
        pid = result.proposal_ids[0]
        objects_before = _count(conn, "SELECT COUNT(*) FROM objects")
        outcome = approval.reject(conn, pid, actor_id="owner-1", note="标题是猜的，先不建")
        assert outcome.outcome == "rejected"
        assert conn.execute("SELECT review_status FROM proposals WHERE id=?", (pid,)).fetchone()[0] == "rejected"
        assert _count(conn, "SELECT COUNT(*) FROM objects") == objects_before
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == 0
    finally:
        conn.close()


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    print(str(len(tests) - failed) + " passed, " + str(failed) + " failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
