"""tests.ontology · Repository 唯一写入口测试。

覆盖母文档 §9.1：创建（objects + 子表 + outbox 同事务）、乐观锁更新、归档，
以及 ScopePolicy 拒绝与失败事务回滚（不留残行）。

可直接运行：python tests/ontology/test_repo.py
"""
from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.ontology import repo, scope_policy  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

#: 测试用固定时间戳（便于断言，不带真实时钟）。
TS = "2026-12-10T00:00:00Z"


def _fresh_world():
    """临时目录里建一个干净的 world.db，返回 (conn, global_scope_id)。"""
    d = scratch_dir(prefix="wxbot-studio-repo-")
    conn = db.connect(d / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    return conn, gid


def _make_group_scope(conn, wx_group_id):
    """建一个完整的 Group 作用域（scopes + groups 各一行），返回 scope_id。"""
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("group", wx_group_id, TS),
    )
    scope_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, enabled, settings_json, created_at, updated_at)"
        " VALUES(?, ?, ?, 1, '{}', ?, ?)",
        (scope_id, wx_group_id, "测试群 " + wx_group_id, TS, TS),
    )
    return scope_id


def _count(conn, table):
    return conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]


def _outbox(conn):
    return [
        dict(r)
        for r in conn.execute(
            "SELECT seq, aggregate_type, aggregate_id, event_type, aggregate_version"
            " FROM outbox_events ORDER BY seq"
        ).fetchall()
    ]


def _object_row(conn, object_id):
    row = conn.execute(
        "SELECT object_type, scope_id, status, version FROM objects WHERE id = ?",
        (int(object_id),),
    ).fetchone()
    return None if row is None else tuple(row)


# ---------------------------------------------------------------- 创建


def test_create_entity_writes_object_subtype_and_outbox():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(
            conn, "entity", gid,
            {"canonical_name": "苏晚", "entity_type": "person", "summary": "女主"},
        )
        assert isinstance(oid, int) and oid >= 1, "create_object 应返回 objects.id"
        assert _object_row(conn, oid) == ("entity", gid, "active", 1)
        row = conn.execute(
            "SELECT canonical_name, entity_type, summary, domain FROM entities WHERE object_id = ?",
            (oid,),
        ).fetchone()
        assert tuple(row) == ("苏晚", "person", "女主", ""), tuple(row)
        assert _count(conn, "entities") == 1
        events = _outbox(conn)
        assert len(events) == 1, events
        ev = events[0]
        assert ev["aggregate_type"] == "object"
        assert ev["aggregate_id"] == str(oid), "aggregate_id 必须是对象 ID 的十进制字符串"
        assert ev["event_type"] == "upsert"
        assert ev["aggregate_version"] == 1
    finally:
        conn.close()


def test_create_work_uses_documented_defaults():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(conn, "work", gid, {"title": "长夜行"})
        row = conn.execute(
            "SELECT title, work_type, overview, author_object_id FROM works WHERE object_id = ?",
            (oid,),
        ).fetchone()
        assert tuple(row) == ("长夜行", "novel", "", None), tuple(row)
        assert _count(conn, "objects") == 1
        assert len(_outbox(conn)) == 1
    finally:
        conn.close()


def test_create_chapter_under_same_scope_work():
    conn, gid = _fresh_world()
    try:
        wid = repo.create_object(conn, "work", gid, {"title": "长夜行"})
        cid = repo.create_object(
            conn, "chapter", gid,
            {"work_object_id": wid, "content": "第一章正文", "order_no": 1, "title": "第一章", "char_count": 5},
        )
        assert cid != wid
        assert _object_row(conn, cid) == ("chapter", gid, "active", 1)
        row = conn.execute(
            "SELECT work_object_id, scope_id, order_no, title, content, char_count FROM chapters WHERE object_id = ?",
            (cid,),
        ).fetchone()
        assert tuple(row) == (wid, gid, 1.0, "第一章", "第一章正文", 5), tuple(row)
        assert _count(conn, "objects") == 2
        assert _count(conn, "chapters") == 1
        events = _outbox(conn)
        assert len(events) == 2, events
        assert [e["aggregate_id"] for e in events] == [str(wid), str(cid)]
    finally:
        conn.close()


def test_create_chapter_on_other_scope_work_denied_and_rolled_back():
    conn, gid = _fresh_world()
    try:
        g2 = _make_group_scope(conn, "g-two")
        wid = repo.create_object(conn, "work", g2, {"title": "群里的作品"})
        before = (_count(conn, "objects"), _count(conn, "chapters"), _count(conn, "outbox_events"))
        try:
            repo.create_object(conn, "chapter", gid, {"work_object_id": wid, "content": "越界"})
        except repo.ScopeDenied as exc:
            assert exc.code == "chapter_scope_mismatch", exc.code
        else:
            raise AssertionError("章节挂到其他作用域的 Work 必须被拒绝")
        after = (_count(conn, "objects"), _count(conn, "chapters"), _count(conn, "outbox_events"))
        assert after == before, "拒绝后不得留下任何行：" + str(before) + " -> " + str(after)
    finally:
        conn.close()


def test_create_chapter_with_missing_work_rejected():
    conn, gid = _fresh_world()
    try:
        try:
            repo.create_object(conn, "chapter", gid, {"work_object_id": 987654, "content": "无父"})
        except repo.ScopeDenied as exc:
            assert exc.code == "chapter_work_not_found", exc.code
        else:
            raise AssertionError("Work 不存在时必须拒绝")
        assert _count(conn, "objects") == 0
        assert _count(conn, "chapters") == 0
        assert _count(conn, "outbox_events") == 0
    finally:
        conn.close()


def test_create_member_in_group_scope_denied_by_policy():
    conn, gid = _fresh_world()
    try:
        g2 = _make_group_scope(conn, "g-member")
        try:
            repo.create_object(conn, "member", g2, {"display_name": "群成员"})
        except repo.ScopeDenied as exc:
            # 必须是 scope_policy 的结论，而不是数据库 CHECK 兜底
            expected = scope_policy.check_member_scope("group")
            assert exc.code == expected.code == "member_must_be_global", exc.code
        else:
            raise AssertionError("Member 建在 Group Scope 必须被 ScopePolicy 拒绝")
        assert _count(conn, "objects") == 0
        assert _count(conn, "members") == 0
        assert _count(conn, "outbox_events") == 0
    finally:
        conn.close()


def test_create_member_in_global_scope():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(
            conn, "member", gid,
            {"display_name": "老王", "wxid": "wxid_laowang", "profile_summary": "常说话"},
        )
        row = conn.execute(
            "SELECT scope_id, scope_type, wxid, display_name, profile_summary FROM members WHERE object_id = ?",
            (oid,),
        ).fetchone()
        assert tuple(row) == (gid, "global", "wxid_laowang", "老王", "常说话"), tuple(row)
        assert _count(conn, "outbox_events") == 1
    finally:
        conn.close()


def test_create_episode_and_group_scope_mismatch():
    conn, gid = _fresh_world()
    try:
        g2 = _make_group_scope(conn, "g-episode")
        eid = repo.create_object(
            conn, "episode", g2,
            {"start_ts_ms": 1_000, "end_ts_ms": 2_000, "transcript": "聊了小说", "topic_title": "夜聊"},
        )
        row = conn.execute(
            "SELECT group_scope_id, start_ts_ms, end_ts_ms, transcript FROM episodes WHERE object_id = ?",
            (eid,),
        ).fetchone()
        assert tuple(row) == (g2, 1_000, 2_000, "聊了小说"), tuple(row)

        before = (_count(conn, "objects"), _count(conn, "episodes"))
        try:
            repo.create_object(
                conn, "episode", g2,
                {"start_ts_ms": 1, "end_ts_ms": 2, "transcript": "x", "group_scope_id": gid},
            )
        except repo.ScopeDenied as exc:
            assert exc.code == "episode_scope_mismatch", exc.code
        else:
            raise AssertionError("Episode 的 group_scope_id 与对象 scope 不一致必须拒绝")
        assert (_count(conn, "objects"), _count(conn, "episodes")) == before
    finally:
        conn.close()


def test_create_unknown_scope_denied():
    conn, gid = _fresh_world()
    try:
        try:
            repo.create_object(conn, "entity", 999999, {"canonical_name": "X", "entity_type": "y"})
        except repo.ScopeDenied as exc:
            assert exc.code == "scope_not_found", exc.code
        else:
            raise AssertionError("引用不存在的 scope 必须拒绝")
        assert _count(conn, "objects") == 0
    finally:
        conn.close()


def test_create_missing_required_field_raises_value_error():
    conn, gid = _fresh_world()
    try:
        try:
            repo.create_object(conn, "entity", gid, {"canonical_name": "只有名字"})
        except ValueError as exc:
            assert "entity_type" in str(exc), str(exc)
        else:
            raise AssertionError("缺必填字段必须抛 ValueError")
        try:
            repo.create_object(conn, "not_a_type", gid, {})
        except ValueError:
            pass
        else:
            raise AssertionError("未知 object_type 必须抛 ValueError")
        assert _count(conn, "objects") == 0
        assert _count(conn, "outbox_events") == 0
    finally:
        conn.close()


def test_failed_create_leaves_no_rows_and_no_outbox():
    """子表写入失败（wxid UNIQUE）时，objects 行与 outbox 都不得残留。"""
    conn, gid = _fresh_world()
    try:
        repo.create_object(conn, "member", gid, {"display_name": "老王", "wxid": "wxid_dup"})
        before = (_count(conn, "objects"), _count(conn, "members"), _count(conn, "outbox_events"))
        try:
            repo.create_object(conn, "member", gid, {"display_name": "另一个老王", "wxid": "wxid_dup"})
        except repo.OntologyViolation as exc:
            assert exc.code == "db_integrity_violation", exc.code
        else:
            raise AssertionError("重复 wxid 必须被唯一约束拒绝")
        after = (_count(conn, "objects"), _count(conn, "members"), _count(conn, "outbox_events"))
        assert after == before, "create 失败必须整体回滚：" + str(before) + " -> " + str(after)
        assert _count(conn, "outbox_events") == 1
    finally:
        conn.close()


# ---------------------------------------------------------------- 更新


def test_update_version_conflict_keeps_row():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(
            conn, "entity", gid, {"canonical_name": "苏晚", "entity_type": "person", "summary": "旧摘要"},
        )
        before_outbox = _count(conn, "outbox_events")
        try:
            repo.update_object(conn, oid, 7, {"summary": "不该生效"})
        except repo.VersionConflict as exc:
            assert exc.detail.get("current_version") == 1, exc.detail
        else:
            raise AssertionError("版本不匹配必须抛 VersionConflict")
        assert _object_row(conn, oid) == ("entity", gid, "active", 1), "冲突后原行不得被改写"
        summary = conn.execute("SELECT summary FROM entities WHERE object_id = ?", (oid,)).fetchone()[0]
        assert summary == "旧摘要", summary
        assert _count(conn, "outbox_events") == before_outbox, "冲突不得写 outbox"
    finally:
        conn.close()


def test_update_success_bumps_version_and_outbox():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(
            conn, "entity", gid, {"canonical_name": "苏晚", "entity_type": "person"},
        )
        new_version = repo.update_object(conn, oid, 1, {"summary": "新摘要", "domain": "小说"})
        assert new_version == 2, new_version
        assert _object_row(conn, oid) == ("entity", gid, "active", 2)
        row = conn.execute(
            "SELECT summary, domain FROM entities WHERE object_id = ?", (oid,)
        ).fetchone()
        assert tuple(row) == ("新摘要", "小说"), tuple(row)
        events = _outbox(conn)
        assert len(events) == 2, events
        assert events[1]["event_type"] == "upsert"
        assert events[1]["aggregate_version"] == 2
        assert events[1]["aggregate_id"] == str(oid)
    finally:
        conn.close()


def test_update_rejects_foreign_and_scope_columns():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(
            conn, "entity", gid, {"canonical_name": "苏晚", "entity_type": "person"},
        )
        for bad in ("title", "scope_id", "object_id", "object_type"):
            try:
                repo.update_object(conn, oid, 1, {bad: "x"})
            except ValueError:
                pass
            else:
                raise AssertionError("更新非法列必须抛 ValueError：" + bad)
        try:
            repo.update_object(conn, oid, 1, {})
        except ValueError:
            pass
        else:
            raise AssertionError("空更新必须抛 ValueError")
        assert _object_row(conn, oid) == ("entity", gid, "active", 1)
    finally:
        conn.close()


def test_update_chapter_keeps_work_immutable():
    conn, gid = _fresh_world()
    try:
        wid = repo.create_object(conn, "work", gid, {"title": "长夜行"})
        cid = repo.create_object(conn, "chapter", gid, {"work_object_id": wid, "content": "正文"})
        assert repo.update_object(conn, cid, 1, {"content": "改过的正文", "order_no": 3}) == 2
        row = conn.execute(
            "SELECT work_object_id, content, order_no FROM chapters WHERE object_id = ?", (cid,)
        ).fetchone()
        assert tuple(row) == (wid, "改过的正文", 3.0), tuple(row)
        try:
            repo.update_object(conn, cid, 2, {"work_object_id": wid})
        except ValueError:
            pass
        else:
            raise AssertionError("改 work_object_id 等于换归属，必须抛 ValueError")
    finally:
        conn.close()


# ---------------------------------------------------------------- 归档


def test_archive_sets_status_and_bumps_version():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(
            conn, "entity", gid, {"canonical_name": "苏晚", "entity_type": "person"},
        )
        assert repo.archive_object(conn, oid, 1) == 2
        assert _object_row(conn, oid) == ("entity", gid, "archived", 2)
        assert _count(conn, "entities") == 1, "归档是软删除，子表行必须保留"
        events = _outbox(conn)
        assert len(events) == 2, events
        assert events[1]["event_type"] == "archive"
        assert events[1]["aggregate_version"] == 2
    finally:
        conn.close()


def test_archive_version_conflict_keeps_active_row():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(
            conn, "entity", gid, {"canonical_name": "苏晚", "entity_type": "person"},
        )
        try:
            repo.archive_object(conn, oid, 5)
        except repo.VersionConflict:
            pass
        else:
            raise AssertionError("归档版本不匹配必须抛 VersionConflict")
        assert _object_row(conn, oid) == ("entity", gid, "active", 1)
        assert _count(conn, "outbox_events") == 1
    finally:
        conn.close()


# ---------------------------------------------------------------- 读取


def test_get_object_merges_subtable():
    conn, gid = _fresh_world()
    try:
        oid = repo.create_object(
            conn, "work", gid,
            {"title": "长夜行", "overview": "简介", "worldview_summary": "世界观"},
        )
        obj = repo.get_object(conn, oid)
        assert isinstance(obj, dict), type(obj)
        assert obj["id"] == oid
        assert obj["object_type"] == "work"
        assert obj["scope_id"] == gid
        assert obj["status"] == "active"
        assert obj["version"] == 1
        assert obj["title"] == "长夜行"
        assert obj["overview"] == "简介"
        assert obj["worldview_summary"] == "世界观"
    finally:
        conn.close()


def test_get_object_missing_returns_none():
    conn, gid = _fresh_world()
    try:
        assert repo.get_object(conn, 424242) is None
    finally:
        conn.close()


def test_get_object_rejects_archived_and_out_of_scope():
    conn, gid = _fresh_world()
    try:
        g2 = _make_group_scope(conn, "g-read")
        oid = repo.create_object(conn, "entity", g2, {"canonical_name": "群实体", "entity_type": "thing"})
        repo.archive_object(conn, oid, 1)
        try:
            repo.get_object(conn, oid)
        except repo.ScopeDenied as exc:
            assert exc.code == "object_archived", exc.code
        else:
            raise AssertionError("已归档对象普通读取必须拒绝")
        archived = repo.get_object(conn, oid, allow_archived=True)
        assert archived["status"] == "archived", archived["status"]

        other = scope_policy.resolve_scope_set(gid, gid, gid)
        oid2 = repo.create_object(conn, "entity", g2, {"canonical_name": "群实体2", "entity_type": "thing"})
        try:
            repo.get_object(conn, oid2, scope_set=other)
        except repo.ScopeDenied as exc:
            assert exc.code == "scope_not_visible", exc.code
        else:
            raise AssertionError("作用域不可见的对象必须拒绝")
    finally:
        conn.close()


def test_nested_transaction_uses_savepoint():
    """调用方已开事务时，Repository 不得替它提交。"""
    conn, gid = _fresh_world()
    try:
        conn.execute("BEGIN IMMEDIATE")
        oid = repo.create_object(conn, "entity", gid, {"canonical_name": "事务内", "entity_type": "thing"})
        assert conn.in_transaction is True, "内层写不得结束外层事务"
        conn.execute("ROLLBACK")
        assert repo.get_object(conn, oid) is None, "外层回滚后对象必须消失"
        assert _count(conn, "outbox_events") == 0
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
