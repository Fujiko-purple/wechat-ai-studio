"""tests.ontology · 成员身份解析（ontology/members.py）。

覆盖：
- 三级解析各自命中：真实 wxid / 显示名 / 别名
- 三级都不中返回 None（陌生人第一次说话是常态，不能抛）
- 空 sender_wxid / None 直接返回 None，不查库
- 归档的成员不算命中（只认 active）
- 顺序固定：wxid 命中优先于显示名命中（否则两套编码会打到不同行）
- via 标签照实返回

可直接运行：python tests/ontology/test_members.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.ontology import members, repo  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"


def _world():
    tmp = scratch_dir(prefix="wxbot-studio-members-")
    conn = db.connect(tmp / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    conn.execute("INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group','g1',?)", (TS,))
    group = int(conn.execute("SELECT id FROM scopes WHERE scope_key='g1'").fetchone()[0])
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?,?,?,?,?)",
        (group, "g1", "主群", TS, TS),
    )
    return conn, tmp, gid, group


def _member(conn, scope, name, *, wxid=None, profile=""):
    return repo.create_object(conn, "member", scope, {
        "display_name": name, "wxid": wxid, "profile_summary": profile,
    })


def test_resolves_by_real_wxid():
    conn, tmp, gid, group = _world()
    try:
        oid = _member(conn, gid, "成员甲", wxid="wxid_abc123", profile="伙伴")
        assert members.resolve_member(conn, "wxid_abc123") == oid
        assert members.resolve_member_with_via(conn, "wxid_abc123")[1] == members.VIA_WXID
    finally:
        conn.close()


def test_resolves_by_display_name_when_wxid_slot_holds_a_nickname():
    """v3 有把昵称写进 sender_wxid 的消息；那一批要靠显示名兜住。"""
    conn, tmp, gid, group = _world()
    try:
        oid = _member(conn, gid, "成员乙", wxid="wxid_abc123", profile="程序员")
        assert members.resolve_member(conn, "成员乙") == oid
        assert members.resolve_member_with_via(conn, "成员乙")[1] == members.VIA_DISPLAY_NAME
    finally:
        conn.close()


def test_resolves_by_alias():
    conn, tmp, gid, group = _world()
    try:
        oid = _member(conn, gid, "成员庚", wxid="wxid_abc123")
        conn.execute(
            "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, version,"
            " created_at, updated_at) VALUES(?,?,?,'substring',1,?,?)",
            ("壹", oid, gid, TS, TS),
        )
        assert members.resolve_member(conn, "壹") == oid
        assert members.resolve_member_with_via(conn, "壹")[1] == members.VIA_ALIAS
    finally:
        conn.close()


def test_unknown_sender_returns_none_not_raise():
    conn, tmp, gid, group = _world()
    try:
        _member(conn, gid, "某人", wxid="wxid_abc123")
        assert members.resolve_member(conn, "查无此人") is None
        assert members.resolve_member_with_via(conn, "查无此人") == (None, "")
    finally:
        conn.close()


def test_blank_input_short_circuits():
    conn, tmp, gid, group = _world()
    try:
        _member(conn, gid, "", wxid="")
        assert members.resolve_member(conn, "") is None
        assert members.resolve_member(conn, None) is None
        assert members.resolve_member(conn, "   ") is None
    finally:
        conn.close()


def test_archived_member_is_not_a_hit():
    conn, tmp, gid, group = _world()
    try:
        oid = _member(conn, gid, "已退群", wxid="wxid_gone")
        version = int(conn.execute("SELECT version FROM objects WHERE id=?", (oid,)).fetchone()[0])
        repo.archive_object(conn, oid, version)
        assert members.resolve_member(conn, "wxid_gone") is None
    finally:
        conn.close()


def test_wxid_wins_over_display_name():
    """同一人两行（真实 wxid 一行、昵称当 wxid 一行）时，wxid 命中必须先返回。

    这个顺序要是反了，说话人卡就会取到没简介的那一行——W10-C5 要修的就是这个。
    """
    conn, tmp, gid, group = _world()
    try:
        real = _member(conn, gid, "成员甲", wxid="wxid_abc123", profile="作者")
        nick = _member(conn, gid, "成员甲", wxid="成员甲")
        assert members.resolve_member(conn, "wxid_abc123") == real
        assert members.resolve_member(conn, "成员甲") == nick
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
