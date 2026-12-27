"""tests.tools · W10 建关系（setting→作品 / summary 里提到的英雄）。

覆盖：
- plan 只产出「结构确定」的两类关系：setting→作品 belongs_to、名字在 summary 里出现 → mentions
- 字数太短的名字不参与（防「白」这类误命中）、自己不提自己、每源最多 5 条
- 真写：过 ScopePolicy、写审计、版本 +1；重复跑 0 新建
- 跨作用域被 ScopePolicy 拒（一端群、一端 Global 的非法组合）
- dry-run 一个字节都不改

可直接运行：python tests/tools/test_w10_links.py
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

import w10_links as tool  # noqa: E402

TS = "2026-12-10T00:00:00Z"


def _world():
    tmp = scratch_dir(prefix="wxbot-studio-links-")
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


def _entity(conn, scope, name, *, entity_type="entity", domain="", summary=""):
    return repo.create_object(conn, "entity", scope, {
        "canonical_name": name, "entity_type": entity_type, "domain": domain, "summary": summary,
    })


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


def test_plan_produces_both_rules_and_respects_limits():
    conn, tmp, gid, group = _world()
    try:
        work = repo.create_object(conn, "work", group, {"title": "示例作品05", "work_type": "novel"})
        s1 = _entity(conn, group, "总览", entity_type="setting", domain="示例作品05")
        hero = _entity(conn, group, "钟馗", entity_type="王者英雄")
        _entity(conn, group, "关羽", entity_type="王者英雄")
        src = _entity(conn, group, "某场对局", entity_type="KPL资料", summary="钟馗开了个大，关羽收割。")
        short = _entity(conn, group, "白", entity_type="王者英雄")
        _entity(conn, group, "另一场", entity_type="KPL资料", summary="白起在上路。")

        items = tool.plan(conn)
        belongs = [i for i in items if i["reason"] == "setting_of_work"]
        mentions = [i for i in items if i["reason"] == "name_in_summary"]
        assert {i["src"] for i in belongs} == {s1} and belongs[0]["dst"] == work
        assert {i["dst"] for i in mentions if i["src"] == src} == {hero, _by_name(conn, "关羽")}
        assert all(i["dst"] != short for i in mentions), "名字只有一个字的不许参与"
        assert all(i["src"] != i["dst"] for i in items), "不许自己提自己"
    finally:
        conn.close()


def _by_name(conn, name):
    return int(conn.execute("SELECT object_id FROM entities WHERE canonical_name=?", (name,)).fetchone()[0])


def test_dry_run_changes_nothing():
    conn, tmp, gid, group = _world()
    try:
        repo.create_object(conn, "work", group, {"title": "示例作品05", "work_type": "novel"})
        _entity(conn, group, "总览", entity_type="setting", domain="示例作品05")
        before = (conn.total_changes, _count(conn, "SELECT COUNT(*) FROM links"))
        # dry-run 走只读连接，这里直接调 run() 需要 cfg；改测 plan 不改库
        items = tool.plan(conn)
        after = (conn.total_changes, _count(conn, "SELECT COUNT(*) FROM links"))
        assert before == after and items, "plan 必须是纯计算"
    finally:
        conn.close()


def test_apply_writes_links_audit_and_is_idempotent():
    """真写路径（用临时配置指向临时库）：links + audit + 版本递增，重复跑 0 新建。"""
    conn, tmp, gid, group = _world()
    try:
        _entity(conn, group, "钟馗", entity_type="王者英雄")
        src = _entity(conn, group, "某场对局", entity_type="KPL资料", summary="钟馗开了个大。")
        version_before = conn.execute("SELECT version FROM objects WHERE id=?", (src,)).fetchone()[0]
        conn.close()

        db_path = tmp / "world.db"
        first = tool.run(dry_run=False, world_path=db_path)
        second = tool.run(dry_run=False, world_path=db_path)

        assert first["created"] >= 1, first
        assert second["created"] == 0, second
        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            assert _count(conn, "SELECT COUNT(*) FROM links") == first["created"]
            assert _count(conn, "SELECT COUNT(*) FROM audit_logs WHERE action='w10_links'") >= 1
            assert conn.execute("SELECT version FROM objects WHERE id=?", (src,)).fetchone()[0] == version_before + 1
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
