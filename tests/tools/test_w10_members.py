"""tests.tools · W10-C5 成员去重。

覆盖：
- 昵称 -> 真实 wxid 的推导（同一条 messages 里 sender_name + wxid_* 双条件）
- identity_of：真 wxid 行 / 昵称当 wxid 行 / wxid 空的行，都能归到同一个人
- plan：三行同一个人的分组、保留者选举（真 wxid > 有简介 > id 小）
- 真写：简介搬到保留者、被归档行归档、group_members 两种搬家分支、异名补 alias
- 重复跑 0 归档（幂等）
- dry-run 一个字节都不改

可直接运行：python tests/tools/test_w10_members.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.ontology import repo  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

import w10_members as tool  # noqa: E402

TS = "2026-12-10T00:00:00Z"
REAL_WXID = "wxid_example_member01"


def _world():
    tmp = scratch_dir(prefix="wxbot-studio-memmerge-")
    conn = db.connect(tmp / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    groups = []
    for key in ("g1", "g2"):
        conn.execute("INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group',?,?)", (key, TS))
        scope = int(conn.execute("SELECT id FROM scopes WHERE scope_key=?", (key,)).fetchone()[0])
        conn.execute(
            "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?,?,?,?,?)",
            (scope, key, key, TS, TS),
        )
        groups.append(scope)
    return conn, tmp, gid, groups


def _member(conn, scope, name, *, wxid=None, profile=""):
    return repo.create_object(conn, "member", scope, {
        "display_name": name, "wxid": wxid, "profile_summary": profile,
    })


def _msg(conn, group_scope_id, sender_wxid, sender_name, uid):
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, content,"
        " ts_ms, created_at) VALUES(?,?,?,?,?,?,?)",
        (uid, int(group_scope_id), sender_wxid, sender_name, "x", 1, TS),
    )


def _join(conn, group_scope_id, member_object_id, nickname):
    conn.execute(
        "INSERT INTO group_members(group_scope_id, member_object_id, group_nickname, updated_at)"
        " VALUES(?,?,?,?)",
        (int(group_scope_id), int(member_object_id), nickname, TS),
    )


def test_nickname_to_wxid_uses_message_pairs():
    conn, tmp, gid, groups = _world()
    try:
        _msg(conn, groups[0], REAL_WXID, "成员甲", "m1")
        _msg(conn, groups[0], REAL_WXID, "成员甲", "m2")
        _msg(conn, groups[0], "别的wxid_should_not_match", "成员甲", "m3")
        assert tool.nickname_to_wxid(conn, "成员甲") == REAL_WXID
        assert tool.nickname_to_wxid(conn, "查无此人") == ""
        assert tool.nickname_to_wxid(conn, "") == ""
    finally:
        conn.close()


def test_identity_groups_three_rows_into_one_person():
    conn, tmp, gid, groups = _world()
    try:
        _msg(conn, groups[0], REAL_WXID, "成员甲", "m1")
        real = _member(conn, gid, "成员甲", wxid=REAL_WXID)
        nick = _member(conn, gid, "成员甲", wxid="成员甲")
        profile = _member(conn, gid, "成员甲", wxid=None, profile="起点签约作者")
        ids = [real, nick, profile]
        identities = {
            tool.identity_of(conn, {"object_id": oid, "wxid": w, "display_name": "成员甲"})
            for oid, w in zip(ids, [REAL_WXID, "成员甲", None])
        }
        assert identities == {REAL_WXID}, identities
    finally:
        conn.close()


def test_plan_elects_the_row_with_the_real_wxid():
    conn, tmp, gid, groups = _world()
    try:
        _msg(conn, groups[0], REAL_WXID, "成员甲", "m1")
        real = _member(conn, gid, "成员甲", wxid=REAL_WXID)
        _member(conn, gid, "成员甲", wxid="成员甲")
        prof = _member(conn, gid, "成员甲", profile="起点签约作者")

        result = tool.plan(conn)
        assert result["active_members"] == 3
        assert result["unique_people"] == 1
        entry = result["duplicates"][0]
        assert entry["keeper"]["object_id"] == real, entry["keeper"]
        assert {l["object_id"] for l in entry["losers"]} == {prof, 2}
    finally:
        conn.close()


def test_apply_moves_profile_groups_and_archives():
    conn, tmp, gid, groups = _world()
    try:
        _msg(conn, groups[0], REAL_WXID, "成员甲", "m1")
        real = _member(conn, gid, "成员甲", wxid=REAL_WXID)
        nick = _member(conn, gid, "成员甲", wxid="成员甲")
        prof = _member(conn, gid, "成员甲", profile="起点签约作者")

        # 保留者在群 1 已有行；被归档的两行分别落在「同群冲突」和「新群」两种分支
        _join(conn, groups[0], real, "成员甲")
        _join(conn, groups[0], nick, "成员甲")
        _join(conn, groups[1], prof, "伙伴")
        conn.commit()

        stats = tool.run(dry_run=False, world_path=tmp / "world.db")
        assert len(stats["archived"]) == 2, stats
        assert stats["profiles_copied"] == 1, stats

        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            # 保留者拿到了简介，且两行被归档
            row = conn.execute(
                "SELECT m.profile_summary FROM members m WHERE m.object_id=?", (real,)
            ).fetchone()
            assert str(row[0] or "") == "起点签约作者", row
            for oid in (nick, prof):
                assert conn.execute(
                    "SELECT status FROM objects WHERE id=?", (oid,)
                ).fetchone()[0] == "archived"

            # 同群那行软删、群昵称并到保留者；异群那行改指向
            assert conn.execute(
                "SELECT active FROM group_members WHERE group_scope_id=? AND member_object_id=?",
                (groups[0], nick),
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT count(*) FROM group_members WHERE group_scope_id=? AND member_object_id=?",
                (groups[1], real),
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT count(*) FROM group_members WHERE group_scope_id=? AND member_object_id=?",
                (groups[1], prof),
            ).fetchone()[0] == 0

            # 审计留痕
            assert conn.execute(
                "SELECT count(*) FROM audit_logs WHERE action='w10_members'"
            ).fetchone()[0] == 2
        finally:
            conn.close()

        # 幂等
        again = tool.run(dry_run=False, world_path=tmp / "world.db")
        assert again["archived"] == [], again
    finally:
        pass


def test_apply_adds_alias_for_former_name():
    conn, tmp, gid, groups = _world()
    try:
        _msg(conn, groups[0], "wxid_rbz5", "成员庚", "m1")
        _msg(conn, groups[0], "wxid_rbz5", "壹", "m2")
        keeper = _member(conn, gid, "成员庚", wxid="wxid_rbz5")
        old_name = _member(conn, gid, "壹", wxid="壹")
        conn.commit()

        stats = tool.run(dry_run=False, world_path=tmp / "world.db")
        # 成员庚 和 壹 都推成 wxid_rbz5，属于同一人：壹 被归档并留别名
        assert [a["object_id"] for a in stats["archived"]] == [old_name], stats
        assert {"alias": "壹", "target_object_id": keeper} in stats["aliases_added"], stats

        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            hit = conn.execute(
                "SELECT target_object_id FROM aliases WHERE alias='壹'"
            ).fetchone()
            assert int(hit[0]) == keeper
        finally:
            conn.close()
    finally:
        pass


def test_dry_run_changes_nothing():
    conn, tmp, gid, groups = _world()
    try:
        _msg(conn, groups[0], REAL_WXID, "成员甲", "m1")
        real = _member(conn, gid, "成员甲", wxid=REAL_WXID)
        nick = _member(conn, gid, "成员甲", wxid="成员甲")
        _join(conn, groups[0], nick, "成员甲")
        conn.commit()

        stats = tool.run(dry_run=True, world_path=tmp / "world.db")
        assert [a["object_id"] for a in stats["archived"]] == [nick]

        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            for oid in (real, nick):
                assert conn.execute(
                    "SELECT status FROM objects WHERE id=?", (oid,)
                ).fetchone()[0] == "active"
            assert conn.execute(
                "SELECT count(*) FROM audit_logs WHERE action LIKE 'w10_members%'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT active FROM group_members WHERE member_object_id=?", (nick,)
            ).fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        pass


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
