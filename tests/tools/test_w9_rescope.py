"""tests.tools · W9 通用搬家（原地改作用域，ADR-007）。

覆盖：
- dry-run 只读：一个字节都不改
- 原地改：对象 id 不变、对象总数不变、scope_id 变、version +1、子表 scope_id 跟着变、outbox 一条、审计一条
- 章节依赖：work 必须先搬，否则 check_chapter_scope 拒（顺序由 candidates 排序保证）
- member 永远不搬（§3.3）；已归档对象不搬
- 幂等：第二次 0 候选
- 目标作用域必须是 group
- repo.rescope_object 的守卫（已在目标作用域 / 归档对象 / 章节与作品作用域不一致）

可直接运行：python tests/tools/test_w9_rescope.py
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
from wxbot_studio.ontology import repo, scope_policy  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

import w9_rescope  # noqa: E402

TS = "2026-12-10T00:00:00Z"


def _world():
    tmp = scratch_dir(prefix="wxbot-studio-rescope-")
    path = tmp / "world.db"
    conn = db.connect(path)
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    conn.execute("INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group','g1',?)", (TS,))
    group = int(conn.execute("SELECT id FROM scopes WHERE scope_key='g1'").fetchone()[0])
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?,?,?,?,?)",
        (group, "g1", "主群", TS, TS),
    )
    return conn, path, gid, group


def _map(conn, target_id, pk):
    conn.execute(
        "INSERT INTO migration_map(source_system, source_table, source_pk, target_type, target_id,"
        " source_hash, status, note, migrated_at) VALUES('wxbot_v3','knowledge',?,'x',?,'h','mapped','category:测试',?)",
        (str(pk), str(target_id), TS),
    )


def _seed(conn, gid):
    work = repo.create_object(conn, "work", gid, {"title": "示例作品05", "work_type": "novel"})
    chapter = repo.create_object(conn, "chapter", gid, {
        "work_object_id": work, "content": "第一章正文", "order_no": 1, "char_count": 5,
    })
    entity = repo.create_object(conn, "entity", gid, {"canonical_name": "苏晚", "entity_type": "person"})
    meme = repo.create_object(conn, "meme", gid, {"term": "会赢的", "domain": "番剧"})
    member = repo.create_object(conn, "member", gid, {"display_name": "成员甲"})
    for object_id in (work, chapter, entity, meme, member):
        _map(conn, object_id, "pk-%d" % object_id)
    return {"work": work, "chapter": chapter, "entity": entity, "meme": meme, "member": member}


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


def _scope_of(conn, object_id):
    return int(conn.execute("SELECT scope_id FROM objects WHERE id=?", (object_id,)).fetchone()[0])


def test_dry_run_changes_nothing():
    conn, path, gid, group = _world()
    try:
        _seed(conn, gid)
        before = (conn.total_changes, _count(conn, "SELECT COUNT(*) FROM objects"))
        stats = w9_rescope.run(path, target_scope=group, dry_run=True)
        after = (conn.total_changes, _count(conn, "SELECT COUNT(*) FROM objects"))
        assert before == after, "dry-run 一个字节都不许改"
        assert stats["moved"] == 4, stats
    finally:
        conn.close()


def test_in_place_move_keeps_ids_and_object_count():
    """核心断言：对象 id 不变、总数不变、版本 +1、子表跟着走。"""
    conn, path, gid, group = _world()
    try:
        ids = _seed(conn, gid)
        objects_before = _count(conn, "SELECT COUNT(*) FROM objects")
        version_before = conn.execute("SELECT version FROM objects WHERE id=?", (ids["work"],)).fetchone()[0]
        outbox_before = _count(conn, "SELECT COUNT(*) FROM outbox_events")

        stats = w9_rescope.run(path, target_scope=group, dry_run=False)
        assert stats["failed"] == 0, stats["errors"]
        assert stats["moved"] == 4, "work/chapter/entity/meme 各一条；member 不搬"

        assert _count(conn, "SELECT COUNT(*) FROM objects") == objects_before, "对象总数不许变（这正是原地改的目的）"
        for name in ("work", "chapter", "entity", "meme"):
            assert _scope_of(conn, ids[name]) == group, name + " 应该已在目标作用域"
            assert conn.execute("SELECT status FROM objects WHERE id=?", (ids[name],)).fetchone()[0] == "active"
        assert conn.execute("SELECT version FROM objects WHERE id=?", (ids["work"],)).fetchone()[0] == version_before + 1

        # 子表 scope_id 必须跟着改，否则 objects 与子表就不一致了（巡检会报）
        for table, object_id in (("works", ids["work"]), ("chapters", ids["chapter"]),
                                 ("entities", ids["entity"]), ("memes", ids["meme"])):
            sub = conn.execute("SELECT scope_id FROM " + table + " WHERE object_id=?", (object_id,)).fetchone()[0]
            assert int(sub) == group, table + ".scope_id 没跟着改"

        # member 一动没动
        assert _scope_of(conn, ids["member"]) == gid

        # outbox + 审计：每个对象各一条
        assert _count(conn, "SELECT COUNT(*) FROM outbox_events") == outbox_before + 4, (
            "每个搬动的对象都要写一条 outbox upsert（索引才看得见）"
        )
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs WHERE action='w9_rescope'") == 4
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs WHERE actor_type='migration'") == 4
        after_json = conn.execute("SELECT after_json FROM audit_logs LIMIT 1").fetchone()[0]
        assert "scope_id" in after_json
    finally:
        conn.close()


def test_second_run_has_no_candidates():
    conn, path, gid, group = _world()
    try:
        _seed(conn, gid)
        assert w9_rescope.run(path, target_scope=group, dry_run=False)["moved"] == 4
        second = w9_rescope.run(path, target_scope=group, dry_run=False)
        assert second["candidates"] == 0, "搬完 Global 里不该再有候选：" + str(second["candidates"])
        assert second["moved"] == 0
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == 4
    finally:
        conn.close()


def test_archived_objects_are_not_candidates():
    conn, path, gid, group = _world()
    try:
        ids = _seed(conn, gid)
        repo.archive_object(conn, ids["entity"], 1)
        stats = w9_rescope.run(path, target_scope=group, dry_run=True)
        assert stats["by_type"].get("entity", 0) == 0, "已归档的 entity 不该进候选"
        assert stats["candidates"] == 3
    finally:
        conn.close()


def test_target_scope_must_be_group():
    conn, path, gid, group = _world()
    try:
        for bad in (None, gid):
            try:
                w9_rescope._target_scope(conn, bad)
            except SystemExit:
                pass
            else:
                raise AssertionError("非 group 目标作用域竟然通过了：" + str(bad))
        assert w9_rescope._target_scope(conn, group) == group
    finally:
        conn.close()


# ---------------------------------------------------------------- repo 守卫
def test_rescope_object_guards():
    conn, _path, gid, group = _world()
    try:
        ids = _seed(conn, gid)

        def _expect(exc_type, code=None):
            """在一次事务里调用并期望被拒（rescope_object 必须在事务内）。"""
            try:
                with repo.transaction(conn):
                    yield_holder.append(repo.rescope_object(conn, target, group))
            except exc_type as exc:
                if code is not None:
                    assert getattr(exc, "code", None) == code, str(getattr(exc, "code", None))
                return exc
            raise AssertionError("这次调用竟然通过了：" + str(target))

        yield_holder: list[int] = []
        target = ids["entity"]
        with repo.transaction(conn):                 # 第一次成功：让 entity 先到目标作用域
            repo.rescope_object(conn, ids["entity"], group)
        _expect(ValueError)                          # 已在目标作用域

        target = ids["chapter"]
        _expect(repo.ScopeDenied, "chapter_scope_mismatch")   # 作品还在 Global

        target = ids["member"]
        _expect(repo.ScopeDenied, "member_must_be_global")

        # 归档对象不接受 rescope
        repo.archive_object(conn, ids["meme"], 1)
        try:
            repo.rescope_object(conn, ids["meme"], group)
        except repo.ScopeDenied as exc:
            assert exc.code == "object_archived", exc.code
        else:
            raise AssertionError("归档对象竟然能改作用域")
    finally:
        conn.close()


def test_rescope_then_chapter_scope_check_passes():
    """work 先搬、chapter 后搬，check_chapter_scope 应当通过（顺序保证）。"""
    conn, path, gid, group = _world()
    try:
        ids = _seed(conn, gid)
        w9_rescope.run(path, target_scope=group, dry_run=False)
        work_scope = _scope_of(conn, ids["work"])
        chapter_scope = _scope_of(conn, ids["chapter"])
        assert work_scope == chapter_scope == group
        decision = scope_policy.check_chapter_scope(chapter_scope, work_scope)
        assert decision.allowed, decision.code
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
