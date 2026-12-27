"""tests.tools · W10-C1 按判定表补 entity_type + domain。

覆盖：
- 判定表结构校验：非 JSON / 空表 / 取值不在闭集 / id 重复 / 缺 id 都要当场拒
- plan：只碰 from_type 那一桶，别的类型一条不动
- plan：判定表覆盖不全默认拒绝（部分重分类会让旧桶剩一半）
- plan：allow_partial 放行
- plan：表里出现「不是该类实体」的 id → 报问题、一条不写
- 真写：entity_type 与 domain 一起改、version +1、写审计；重复跑 0 改动
- dry-run 一个字节都不改

可直接运行：python tests/tools/test_w10_entity_types.py
"""
from __future__ import annotations

import json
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

import w10_entity_types as tool  # noqa: E402

TS = "2026-12-10T00:00:00Z"


def _world():
    tmp = scratch_dir(prefix="wxbot-studio-etypes-")
    conn = db.connect(tmp / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    return conn, tmp, gid


def _entity(conn, scope, name, *, entity_type="KPL资料", domain="KPL资料"):
    return repo.create_object(conn, "entity", scope, {
        "canonical_name": name, "entity_type": entity_type,
        "domain": domain, "summary": name + " 的资料",
    })


def _table(tmp, rows, name="table.json"):
    path = tmp / name
    path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return path


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


# ---------------------------------------------------------------- 表校验


def test_load_table_rejects_bad_input():
    tmp = scratch_dir(prefix="wxbot-table-")
    bad_cases = {
        "not_json.json": "这不是 JSON",
        "empty.json": "[]",
        "bad_type.json": json.dumps([{"id": 1, "entity_type": "选手", "reason": "x"}]),
        "no_id.json": json.dumps([{"entity_type": "人物"}]),
        "dup_id.json": json.dumps([
            {"id": 1, "entity_type": "人物"}, {"id": 1, "entity_type": "战队"},
        ]),
    }
    for name, text in bad_cases.items():
        path = tmp / name
        path.write_text(text, encoding="utf-8")
        try:
            tool.load_table(path)
        except tool.TableError:
            continue
        raise AssertionError(name + " 应该被拒但没有")


def test_load_table_accepts_well_formed_rows():
    tmp = scratch_dir(prefix="wxbot-table-")
    path = _table(tmp, [
        {"id": 3, "entity_type": "人物", "reason": "选手"},
        {"id": 1, "entity_type": "规则", "reason": "赛制"},
    ])
    rows = tool.load_table(path)
    assert [r["id"] for r in rows] == [3, 1]
    assert rows[0]["entity_type"] == "人物"


# ---------------------------------------------------------------- 计划


def test_plan_only_touches_the_from_type_bucket():
    conn, tmp, gid = _world()
    try:
        kpl = _entity(conn, gid, "卡位赛", entity_type="KPL资料", domain="KPL资料")
        hero = _entity(conn, gid, "钟馗", entity_type="王者英雄", domain="王者英雄")
        path = _table(tmp, [{"id": kpl, "entity_type": "规则", "reason": "赛制"}])

        result = tool.plan(conn, tool.load_table(path))
        assert result["targets"] == 1, result
        assert [c["object_id"] for c in result["changes"]] == [kpl]
        assert result["problems"] == [], result["problems"]
        assert hero not in [c["object_id"] for c in result["changes"]]
    finally:
        conn.close()


def test_plan_refuses_partial_coverage_by_default():
    conn, tmp, gid = _world()
    try:
        a = _entity(conn, gid, "卡位赛")
        _entity(conn, gid, "全局BP")
        path = _table(tmp, [{"id": a, "entity_type": "规则", "reason": "赛制"}])

        result = tool.plan(conn, tool.load_table(path))
        assert result["problems"], "覆盖不全必须报问题"
        assert result["missing"]
        assert "allow-partial" in result["problems"][0] or "--allow-partial" in result["problems"][0]

        ok = tool.plan(conn, tool.load_table(path), allow_partial=True)
        assert ok["problems"] == [], ok["problems"]
    finally:
        conn.close()


def test_plan_reports_unknown_or_wrong_bucket_id():
    conn, tmp, gid = _world()
    try:
        a = _entity(conn, gid, "卡位赛")
        hero = _entity(conn, gid, "钟馗", entity_type="王者英雄", domain="王者英雄")
        path = _table(tmp, [
            {"id": a, "entity_type": "规则", "reason": "赛制"},
            {"id": hero, "entity_type": "人物", "reason": "错桶"},
            {"id": 999999, "entity_type": "概念", "reason": "不存在"},
        ])
        result = tool.plan(conn, tool.load_table(path), allow_partial=True)
        assert len(result["problems"]) == 2, result["problems"]
        # 199.. 不存在的 id 与「在别的桶里的 id」都要报，且理由说清是哪种
        assert any("999999" in p and "不是 active" in p for p in result["problems"]), result["problems"]
        assert any("王者英雄" in p and "既不是" in p for p in result["problems"]), result["problems"]
        assert [c["object_id"] for c in result["changes"]] == [a]
    finally:
        conn.close()


# ---------------------------------------------------------------- 写库


def test_run_applies_both_columns_and_audits_then_is_idempotent():
    conn, tmp, gid = _world()
    try:
        a = _entity(conn, gid, "卡位赛")
        b = _entity(conn, gid, "AG 超玩会")
        version_before = conn.execute("SELECT version FROM objects WHERE id=?", (a,)).fetchone()[0]
        conn.close()

        path = _table(tmp, [
            {"id": a, "entity_type": "规则", "reason": "赛制条款"},
            {"id": b, "entity_type": "战队", "reason": "俱乐部"},
        ])
        first = tool.run(table_path=path, dry_run=False, world_path=tmp / "world.db")
        assert first["changed"] == 2 and first["problems"] == [], first

        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            row = conn.execute(
                "SELECT entity_type, domain FROM entities WHERE object_id=?", (a,)
            ).fetchone()
            assert row[0] == "规则" and row[1] == "KPL", row
            assert conn.execute(
                "SELECT version FROM objects WHERE id=?", (a,)
            ).fetchone()[0] == version_before + 1
            audit_row = conn.execute(
                "SELECT after_json FROM audit_logs WHERE action='w10_entity_types'"
                " ORDER BY id LIMIT 1"
            ).fetchone()
            assert audit_row is not None and "规则" in audit_row[0]
            # 别的字段不许被顺手改掉
            name = conn.execute(
                "SELECT canonical_name FROM entities WHERE object_id=?", (a,)
            ).fetchone()[0]
            assert name == "卡位赛"
        finally:
            conn.close()

        again = tool.run(table_path=path, dry_run=False, world_path=tmp / "world.db")
        assert again["changed"] == 0, again
        assert again["unchanged"] == 2, again
    finally:
        pass


def test_run_refuses_to_write_when_plan_has_problems():
    conn, tmp, gid = _world()
    try:
        a = _entity(conn, gid, "卡位赛")
        _entity(conn, gid, "全局BP")
        conn.close()
        path = _table(tmp, [{"id": a, "entity_type": "规则", "reason": "赛制"}])

        stats = tool.run(table_path=path, dry_run=False, world_path=tmp / "world.db")
        assert stats["problems"] and stats["changed"] == 0, stats

        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            assert conn.execute(
                "SELECT entity_type FROM entities WHERE object_id=?", (a,)
            ).fetchone()[0] == "KPL资料"
            assert _count(conn, "SELECT count(*) FROM audit_logs") == 0
        finally:
            conn.close()
    finally:
        pass


def test_dry_run_changes_nothing():
    conn, tmp, gid = _world()
    try:
        a = _entity(conn, gid, "卡位赛")
        conn.close()
        path = _table(tmp, [{"id": a, "entity_type": "规则", "reason": "赛制"}])

        stats = tool.run(table_path=path, dry_run=True, world_path=tmp / "world.db")
        assert stats["changed"] == 1, "演练也要报出「会改几条」"

        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            assert conn.execute(
                "SELECT entity_type FROM entities WHERE object_id=?", (a,)
            ).fetchone()[0] == "KPL资料"
            assert _count(conn, "SELECT count(*) FROM audit_logs") == 0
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
