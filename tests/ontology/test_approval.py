"""tests.ontology · 提案审批与落地（§9.4 的七步顺序 + §21-10 版本冲突）。

覆盖：
- 成功落地：对象版本 +1、audit_logs 有行、outbox 有行、提案 approved（同一事务）
- **版本冲突**：base_version 过期 → 提案标 conflict、业务对象一个字节都不改、没有审计
- 作用域拒绝、状态不是 pending、payload 非法（含越权字段）
- **原子性**：审计写失败 → 业务写与提案状态一起回滚
- 关系/别名/来源/章节合并与重排的落地
- 批量审批：逐条独立事务，一条 conflict 不影响其他条
- 拒绝：只改状态，不写 audit

可直接运行：python tests/ontology/test_approval.py
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.ontology import approval, repo  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

NOW = "2026-12-10T00:00:00Z"


# ── 夹具 ──────────────────────────────────────────────────────────────────
def _world():
    """临时 world.db：Global + Account + 群(group-a / group-b) + 基础数据。"""
    tmp = scratch_dir(prefix="wxbot-studio-approval-")
    conn = db.connect(tmp / "world.db")
    schema_world.init(conn)
    global_id = schema_world.ensure_global_scope(conn)
    ids = {"global": global_id}

    conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('account', 'acc-1', ?)", (NOW,)
    )
    ids["account"] = int(conn.execute("SELECT id FROM scopes WHERE scope_key='acc-1'").fetchone()[0])
    conn.execute(
        "INSERT INTO accounts(scope_id, scope_type, account_id, subject_wxid, display_name, created_at, updated_at)"
        " VALUES(?, 'account', 'acc-1', 'wxid_bot', '示例助手', ?, ?)",
        (ids["account"], NOW, NOW),
    )
    for name in ("group-a", "group-b"):
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', ?, ?)", (name, NOW)
        )
        sid = int(conn.execute("SELECT id FROM scopes WHERE scope_key=?", (name,)).fetchone()[0])
        conn.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?, ?, ?, ?, ?)",
            (sid, name, name, NOW, NOW),
        )
        ids[name] = sid
    for idx in range(3):
        conn.execute(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_name, content, ts_ms, created_at)"
            " VALUES(?, ?, '群友', ?, ?, ?)",
            ("m:%d" % idx, ids["group-a"], "第 %d 条正文" % idx, 1700000000000 + idx, NOW),
        )
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_name, content, ts_ms, created_at)"
        " VALUES('m:b-0', ?, '别的群', '不该被看见', ?, ?)",
        (ids["group-b"], 1700000000100, NOW),
    )
    return conn, ids


def _work(conn, ids, title="示例作品05"):
    return repo.create_object(conn, "work", ids["group-a"], {"title": title, "work_type": "novel"})


def _chapter(conn, ids, work_id, order_no=1, content="第一章正文"):
    return repo.create_object(
        conn, "chapter", ids["group-a"],
        {"work_object_id": work_id, "content": content, "order_no": order_no, "char_count": len(content)},
    )


def _member(conn, ids, name="云帆真人"):
    return repo.create_object(conn, "member", ids["global"], {"display_name": name})


def _proposal(conn, action_type, *, payload, target_object_id=None, base_version=None,
              key=None, status="pending"):
    """直接插一条提案（本测试不依赖 proposals.create，避免和 w7-propose 互相拖累）。"""
    cur = conn.execute(
        "INSERT INTO proposals(action_type, target_object_id, base_version, idempotency_key,"
        " payload_json, diff_json, rationale, review_status, created_at)"
        " VALUES(?, ?, ?, ?, ?, '{}', '测试提案', ?, ?)",
        (
            action_type,
            target_object_id,
            base_version,
            key or ("k:" + action_type + ":" + str(target_object_id) + ":" + str(conn.total_changes)),
            json.dumps(payload, ensure_ascii=False),
            status,
            NOW,
        ),
    )
    return int(cur.lastrowid)


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


def _version(conn, object_id):
    return int(conn.execute("SELECT version FROM objects WHERE id = ?", (object_id,)).fetchone()[0])


def _status(conn, proposal_id):
    return str(conn.execute("SELECT review_status FROM proposals WHERE id = ?", (proposal_id,)).fetchone()[0])


# ── 成功落地 ──────────────────────────────────────────────────────────────
def test_update_object_success_writes_object_audit_outbox_and_status():
    """成功路径：版本 +1、审计一行、outbox 一行、提案 approved —— 四件事要么全有要么全无。"""
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        base = _version(conn, work_id)
        outbox_before = _count(conn, "SELECT COUNT(*) FROM outbox_events")
        pid = _proposal(conn, "update_object", target_object_id=work_id, base_version=base,
                        payload={"fields": {"title": "示例作品05（改）"}})

        result = approval.approve(conn, pid, actor_id="owner-1")

        assert result.outcome == "success", result
        assert result.code == "", result
        assert result.object_id == work_id and result.to_version == base + 1
        assert _version(conn, work_id) == base + 1
        assert conn.execute("SELECT title FROM works WHERE object_id=?", (work_id,)).fetchone()[0] == "示例作品05（改）"
        assert _status(conn, pid) == "approved"
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs WHERE target_object_id=?", (work_id,)) == 1
        row = conn.execute(
            "SELECT action, proposed_by FROM (SELECT action, '' AS proposed_by FROM audit_logs"
            " WHERE target_object_id=?)", (work_id,)
        ).fetchone()
        assert row[0] == "update_object", "审计里的 action 用的就是提案的 action_type"
        assert _count(conn, "SELECT COUNT(*) FROM outbox_events") == outbox_before + 1
        assert result.audit_id is not None
    finally:
        conn.close()


def test_create_object_success_yields_new_id_and_version_one():
    """create_object 落地：新对象 version=1，审计 from_version 为空。"""
    conn, ids = _world()
    try:
        pid = _proposal(conn, "create_object", payload={
            "object_type": "entity", "scope_id": ids["group-a"],
            "fields": {"canonical_name": "云帆真人", "entity_type": "person"},
        })
        result = approval.approve(conn, pid)
        assert result.outcome == "success", result
        assert result.object_id and result.to_version == 1
        assert _count(conn, "SELECT COUNT(*) FROM entities WHERE object_id=?", (result.object_id,)) == 1
        audit_row = conn.execute(
            "SELECT from_version, to_version, before_json FROM audit_logs WHERE target_object_id=?",
            (result.object_id,),
        ).fetchone()
        assert audit_row[0] is None and audit_row[1] == 1
        assert audit_row[2] in ("{}", ""), "新建没有 before 快照"
    finally:
        conn.close()


# ── 版本冲突（§21-10）─────────────────────────────────────────────────────
def test_stale_base_version_marks_conflict_and_writes_nothing():
    """§9.4-4/5：base_version 过期 → 提案标 conflict，业务对象一个字节都不改，也不写审计。"""
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        base = _version(conn, work_id)
        pid = _proposal(conn, "update_object", target_object_id=work_id, base_version=base,
                        payload={"fields": {"title": "基于旧版本"}})
        # 别人先改了对象：版本 +1
        repo.update_object(conn, work_id, base, {"overview": "有人先改了"})
        assert _version(conn, work_id) == base + 1
        title_before = conn.execute("SELECT title FROM works WHERE object_id=?", (work_id,)).fetchone()[0]
        audit_before = _count(conn, "SELECT COUNT(*) FROM audit_logs")

        result = approval.approve(conn, pid)

        assert result.outcome == "conflict", result
        assert result.code == "version_conflict"
        assert result.detail.get("current_version") == base + 1
        assert _status(conn, pid) == "conflict"
        assert _version(conn, work_id) == base + 1, "冲突不许再改对象版本"
        assert conn.execute("SELECT title FROM works WHERE object_id=?", (work_id,)).fetchone()[0] == title_before
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == audit_before, "冲突不写审计"
    finally:
        conn.close()


def test_conflict_proposal_cannot_be_approved_again():
    """conflict 是终态：再点批准只能拿到 not_pending，不会偷偷落地。"""
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        pid = _proposal(conn, "update_object", target_object_id=work_id, base_version=999,
                        payload={"fields": {"title": "x"}})
        assert approval.approve(conn, pid).outcome == "conflict"
        second = approval.approve(conn, pid)
        assert second.outcome == "failed" and second.code == "not_pending", second
        assert _status(conn, pid) == "conflict"
    finally:
        conn.close()


def test_archive_with_stale_version_conflicts():
    """归档同样走版本比对（不是「反正要下架了就直接做」）。"""
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        pid = _proposal(conn, "archive_object", target_object_id=work_id, base_version=1, payload={})
        repo.update_object(conn, work_id, 1, {"title": "先改一次"})
        result = approval.approve(conn, pid)
        assert result.outcome == "conflict"
        assert _count(conn, "SELECT COUNT(*) FROM objects WHERE id=? AND status='archived'", (work_id,)) == 0
    finally:
        conn.close()


# ── 前置拒绝 ──────────────────────────────────────────────────────────────
def test_unknown_proposal_is_not_found():
    conn, _ids = _world()
    try:
        result = approval.approve(conn, 999999)
        assert result.outcome == "failed" and result.code == "not_found"
    finally:
        conn.close()


def test_scope_outside_allowed_set_is_denied():
    """§9.4-3：目标作用域不在操作者管理范围内 → scope_denied，且提案保持 pending。"""
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)          # 在 group-a
        pid = _proposal(conn, "update_object", target_object_id=work_id, base_version=1,
                        payload={"fields": {"title": "越权"}})
        result = approval.approve(conn, pid, allowed_scope_ids=[ids["group-b"]])
        assert result.outcome == "failed" and result.code == "scope_denied", result
        assert _status(conn, pid) == "pending"
        assert conn.execute("SELECT title FROM works WHERE object_id=?", (work_id,)).fetchone()[0] == "示例作品05"

        # 给对了范围就能过，证明不是「反正都拒」
        assert approval.approve(conn, pid, allowed_scope_ids=[ids["global"], ids["group-a"]]).outcome == "success"
    finally:
        conn.close()


def test_forbidden_field_key_is_schema_invalid_and_stays_pending():
    """payload 里出现 version/scope_id 这类身份字段 → schema_invalid，提案仍可修再批。"""
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        pid = _proposal(conn, "update_object", target_object_id=work_id, base_version=1,
                        payload={"fields": {"title": "x", "version": 9}})
        result = approval.approve(conn, pid)
        assert result.outcome == "failed" and result.code == "schema_invalid", result
        assert _status(conn, pid) == "pending"
        assert _version(conn, work_id) == 1
    finally:
        conn.close()


def test_payload_shape_mismatch_is_rejected():
    """payload 与 action_type 不匹配（update 给了 create 的形状）→ 明确报错，不猜。"""
    conn, ids = _world()
    try:
        pid = _proposal(conn, "update_object", target_object_id=None, base_version=None,
                        payload={"object_type": "work", "scope_id": ids["group-a"], "fields": {"title": "x"}})
        result = approval.approve(conn, pid)
        assert result.outcome == "failed"
        assert result.code == "payload_action_mismatch", result
    finally:
        conn.close()


# ── 原子性 ────────────────────────────────────────────────────────────────
def test_audit_failure_rolls_back_business_write_and_status():
    """审计写失败 → 对象、outbox、提案状态**一起**回滚（不能只回滚一半）。"""
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        pid = _proposal(conn, "update_object", target_object_id=work_id, base_version=1,
                        payload={"fields": {"title": "会失败"}})
        outbox_before = _count(conn, "SELECT COUNT(*) FROM outbox_events")
        original = approval.audit_mod.append

        def boom(*a, **k):
            raise RuntimeError("审计库炸了")

        approval.audit_mod.append = boom
        try:
            result = approval.approve(conn, pid)
        finally:
            approval.audit_mod.append = original

        assert result.outcome == "failed", result
        assert _version(conn, work_id) == 1, "业务写必须回滚"
        assert conn.execute("SELECT title FROM works WHERE object_id=?", (work_id,)).fetchone()[0] == "示例作品05"
        assert _status(conn, pid) == "pending", "提案状态必须一起回滚"
        assert _count(conn, "SELECT COUNT(*) FROM outbox_events") == outbox_before
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == 0

        # 修好之后还能正常批
        assert approval.approve(conn, pid).outcome == "success"
    finally:
        conn.close()


# ── 关系 / 别名 / 来源 ────────────────────────────────────────────────────
def test_add_and_remove_alias_touches_version_and_outbox():
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        add = _proposal(conn, "add_alias", target_object_id=work_id, payload={
            "alias": "云帆", "scope_id": ids["group-a"],
        })
        result = approval.approve(conn, add)
        assert result.outcome == "success", result
        assert _count(conn, "SELECT COUNT(*) FROM aliases WHERE target_object_id=?", (work_id,)) == 1
        assert _version(conn, work_id) == 2, "别名变化也算对象变化：版本 +1"

        alias_id = int(conn.execute("SELECT id FROM aliases WHERE target_object_id=?", (work_id,)).fetchone()[0])
        remove = _proposal(conn, "remove_alias", target_object_id=work_id, payload={"alias_id": alias_id})
        assert approval.approve(conn, remove).outcome == "success"
        assert _count(conn, "SELECT COUNT(*) FROM aliases") == 0
        assert _version(conn, work_id) == 3
    finally:
        conn.close()


def test_add_alias_cross_scope_is_denied_by_scope_policy():
    """Global 别名只能指向 Global 对象（ScopePolicy 说了算，审批层不自己发明规则）。"""
    conn, ids = _world()
    try:
        entity_global = repo.create_object(
            conn, "entity", ids["global"], {"canonical_name": "全球实体", "entity_type": "concept"}
        )
        work_id = _work(conn, ids)
        pid = _proposal(conn, "add_alias", target_object_id=work_id, payload={
            "alias": "别名", "scope_id": ids["global"],
        })
        result = approval.approve(conn, pid)
        assert result.outcome == "failed", result
        assert result.code == "global_alias_target_must_be_global", result
        assert entity_global  # 只是确认 global 实体存在，不影响判定
    finally:
        conn.close()


def test_add_link_rejects_cross_group_endpoints():
    """Link 两端必须同作用域或一端 Global（§3.5）。"""
    conn, ids = _world()
    try:
        mine = _work(conn, ids, "本群作品")
        other = repo.create_object(conn, "work", ids["group-b"], {"title": "别群作品"})
        pid = _proposal(conn, "add_link", target_object_id=mine,
                        payload={"dst_object_id": other, "relation": "related_to"})
        result = approval.approve(conn, pid)
        assert result.outcome == "failed"
        assert result.code == "link_scope_mismatch", result
        assert _count(conn, "SELECT COUNT(*) FROM links") == 0
    finally:
        conn.close()


def test_add_source_requires_approval_for_global_object():
    """§3.6：群聊内容挂到 Global 对象上必须经过发布审批——审批层也不给后门。"""
    conn, ids = _world()
    try:
        member_id = _member(conn, ids)
        pid = _proposal(conn, "add_source", target_object_id=member_id,
                        payload={"msg_uid": "m:0"})
        result = approval.approve(conn, pid)
        assert result.outcome == "failed"
        assert result.code == "global_source_requires_approval", result
        assert _count(conn, "SELECT COUNT(*) FROM object_sources") == 0
    finally:
        conn.close()


def test_add_source_same_group_is_allowed():
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        pid = _proposal(conn, "add_source", target_object_id=work_id,
                        payload={"msg_uid": "m:0", "source_role": "origin"})
        result = approval.approve(conn, pid)
        assert result.outcome == "success", result
        row = conn.execute("SELECT msg_uid, source_role FROM object_sources").fetchone()
        assert row[0] == "m:0" and row[1] == "origin"
    finally:
        conn.close()


# ── 章节合并与重排 ────────────────────────────────────────────────────────
def test_merge_chapters_concatenates_and_archives_sources():
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        first = _chapter(conn, ids, work_id, 1, "甲")
        second = _chapter(conn, ids, work_id, 2, "乙")
        third = _chapter(conn, ids, work_id, 3, "丙")
        pid = _proposal(conn, "merge_chapters", target_object_id=work_id,
                        payload={"chapter_ids": [second, third], "target_chapter_id": first})
        result = approval.approve(conn, pid)
        assert result.outcome == "success", result
        content = conn.execute("SELECT content, char_count FROM chapters WHERE object_id=?", (first,)).fetchone()
        assert content[0] == "甲\n\n乙\n\n丙", content[0]
        assert content[1] == len("甲\n\n乙\n\n丙")
        statuses = [
            conn.execute("SELECT status FROM objects WHERE id=?", (cid,)).fetchone()[0]
            for cid in (second, third)
        ]
        assert statuses == ["archived", "archived"], "源章节归档而不是物理删除"
    finally:
        conn.close()


def test_reorder_chapters_updates_order_and_bumps_versions():
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        first = _chapter(conn, ids, work_id, 1, "甲")
        second = _chapter(conn, ids, work_id, 2, "乙")
        pid = _proposal(conn, "reorder_chapters", target_object_id=work_id,
                        payload={"orders": [[second, 1.0], [first, 2.0]]})
        assert approval.approve(conn, pid).outcome == "success"
        rows = dict(conn.execute("SELECT object_id, order_no FROM chapters").fetchall())
        assert rows[second] == 1.0 and rows[first] == 2.0
        assert _version(conn, first) == 2 and _version(conn, second) == 2
    finally:
        conn.close()


# ── 批量与拒绝 ────────────────────────────────────────────────────────────
def test_approve_many_continues_after_conflict():
    """§9.4-8：批量逐条独立事务，一条 conflict 不影响后面的条。"""
    conn, ids = _world()
    try:
        work_a = _work(conn, ids, "A")
        work_b = _work(conn, ids, "B")
        p1 = _proposal(conn, "update_object", target_object_id=work_a, base_version=5,
                       payload={"fields": {"title": "冲突的"}})
        p2 = _proposal(conn, "update_object", target_object_id=work_b, base_version=1,
                       payload={"fields": {"title": "能过的"}})
        results = approval.approve_many(conn, [p1, p2])
        assert [r.outcome for r in results] == ["conflict", "success"], results
        assert _status(conn, p1) == "conflict" and _status(conn, p2) == "approved"
        assert conn.execute("SELECT title FROM works WHERE object_id=?", (work_b,)).fetchone()[0] == "能过的"
    finally:
        conn.close()


def test_reject_only_changes_status_and_writes_no_audit():
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        pid = _proposal(conn, "update_object", target_object_id=work_id, base_version=1,
                        payload={"fields": {"title": "x"}})
        result = approval.reject(conn, pid, actor_id="owner-1", note="这不是知识")
        assert result.outcome == "rejected"
        assert _status(conn, pid) == "rejected"
        assert _version(conn, work_id) == 1
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == 0
        note = conn.execute("SELECT review_note, reviewed_by FROM proposals WHERE id=?", (pid,)).fetchone()
        assert note[0] == "这不是知识" and note[1] == "owner-1"

        again = approval.reject(conn, pid)
        assert again.outcome == "failed" and again.code == "not_pending"
    finally:
        conn.close()


def test_double_approve_is_not_pending_second_time():
    """并发/重复点击：第二次必须是 not_pending，不能出现两条审计或版本 +2。"""
    conn, ids = _world()
    try:
        work_id = _work(conn, ids)
        pid = _proposal(conn, "update_object", target_object_id=work_id, base_version=1,
                        payload={"fields": {"title": "只该生效一次"}})
        assert approval.approve(conn, pid).outcome == "success"
        second = approval.approve(conn, pid)
        assert second.outcome == "failed" and second.code == "not_pending", second
        assert _version(conn, work_id) == 2
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == 1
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
