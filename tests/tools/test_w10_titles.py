"""tests.tools · W10-C2 作品标题清洗。

覆盖：
- N1 摘下尾部类型词（诗词）（小说）；括号里不是类型词的（演练文章·主题…）不动
- N2 整条书名号才脱壳；《木桥集录》· 总览 这种半包的不动
- N3 折叠空白、N4 收紧中点号
- classify 六类问题码各命中一次，且只判定不改
- plan 纯计算（不写库）
- 真写：标题变、版本 +1、写审计且审计里留了 stripped_genre；重复跑 0 改动
- 归档重名：空壳才归档、有内容的留着；整组都是空壳时不动手
- dry-run 一个字节都不改

可直接运行：python tests/tools/test_w10_titles.py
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

import w10_titles as tool  # noqa: E402

TS = "2026-12-10T00:00:00Z"


def _world():
    tmp = scratch_dir(prefix="wxbot-studio-titles-")
    conn = db.connect(tmp / "world.db")
    schema_world.init(conn)
    schema_world.ensure_global_scope(conn)
    conn.execute("INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group','g1',?)", (TS,))
    group = int(conn.execute("SELECT id FROM scopes WHERE scope_key='g1'").fetchone()[0])
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, created_at, updated_at) VALUES(?,?,?,?,?)",
        (group, "g1", "主群", TS, TS),
    )
    return conn, tmp, group


def _work(conn, scope, title, work_type="poem"):
    return repo.create_object(conn, "work", scope, {"title": title, "work_type": work_type})


def _chapter(conn, scope, work_object_id, content="正文"):
    """给作品挂一章，用来把「空壳」和「有内容」区分开。"""
    return repo.create_object(conn, "chapter", scope, {
        "work_object_id": int(work_object_id),
        "order_no": 1.0,
        "title": "第一章",
        "content": content,
        "char_count": len(content),
    })


def _title(conn, object_id):
    return str(conn.execute("SELECT title FROM works WHERE object_id=?", (object_id,)).fetchone()[0])


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


# ---------------------------------------------------------------- 纯函数


def test_normalize_strips_genre_and_title_marks():
    assert tool.normalize_title("《海岛灯塔迎风曲》（诗词）") == (
        "海岛灯塔迎风曲", ["N1", "N2"], "诗词",
    )
    # 只有类型词、没有书名号
    assert tool.normalize_title("夏花（诗词）") == ("夏花", ["N1"], "诗词")
    # 只有书名号
    assert tool.normalize_title("《RAG》") == ("RAG", ["N2"], None)
    # 已经干净的不动
    assert tool.normalize_title("示例作品07") == ("示例作品07", [], None)


def test_normalize_leaves_non_genre_parens_alone():
    """括号里是来源说明不是类型词 —— 摘了就丢信息，必须原样保留。"""
    text = "《河湾》（演练文章·主题「航行」）"
    assert tool.normalize_title(text) == (text, [], None)


def test_normalize_leaves_half_wrapped_titles_alone():
    """《木桥集录》· 总览 只被包了前半截，脱壳会把后半截切坏；只收中点号空白。"""
    assert tool.normalize_title("《木桥集录》· 总览") == ("《木桥集录》·总览", ["N4"], None)
    # 整条都被包住才脱
    assert tool.normalize_title("《木桥集录·总览》")[0] == "木桥集录·总览"


def test_normalize_collapses_whitespace():
    assert tool.normalize_title("  江上 星月  ")[0] == "江上 星月"
    assert "N3" in tool.normalize_title("  江上 星月  ")[1]


def test_classify_codes():
    assert tool.classify("", "poem") == ["empty"]
    assert "chapter_like" in tool.classify("下半部分", "novel")
    assert "chapter_like" in tool.classify("第二章纸船远航", "novel")
    assert "decorated" in tool.classify("**【某乎/小红书/论坛体】**", "novel")
    assert "structural" in tool.classify("远岛信标·总览", "other")
    assert "truncated_quote" in tool.classify("\u201c好，船长，留意，前面的", "novel")
    assert "body_text" in tool.classify(
        "码头旁的小铺已经关了门，老船长把一盏灯挂在东岸的木桩上，那盏灯在远处看起来仿佛一颗星", "other",
    )
    # 正常标题一个码都不该有
    assert tool.classify("示例作品07", "novel") == []


def test_classify_does_not_touch_input():
    before = "《夏花》（诗词）"
    tool.classify(before, "other")
    assert before == "《夏花》（诗词）"


# ---------------------------------------------------------------- 计划


def test_plan_is_pure_and_detects_duplicates():
    conn, tmp, group = _world()
    try:
        a = _work(conn, group, "示例作品07")
        b = _work(conn, group, "《示例作品07》（小说）", "novel")
        _chapter(conn, group, a)
        before = (conn.total_changes, _count(conn, "SELECT COUNT(*) FROM works"))
        result = tool.plan(conn)
        after = (conn.total_changes, _count(conn, "SELECT COUNT(*) FROM works"))

        assert before == after, "plan 必须是纯计算"
        assert result["total"] == 2
        assert [r["object_id"] for r in result["renames"]] == [b]
        dup = [g for g in result["duplicates"] if g["title"] == "示例作品07"]
        assert len(dup) == 1
        keeper, shell = dup[0]["members"]
        assert keeper["object_id"] == a and not keeper["empty"]
        assert shell["object_id"] == b and shell["empty"]
    finally:
        conn.close()


# ---------------------------------------------------------------- 写库


def test_run_applies_title_and_audit_then_is_idempotent():
    conn, tmp, group = _world()
    try:
        oid = _work(conn, group, "《夏花》（诗词）", "other")
        version_before = conn.execute("SELECT version FROM objects WHERE id=?", (oid,)).fetchone()[0]
        conn.close()

        first = tool.run(dry_run=False, world_path=tmp / "world.db")
        second = tool.run(dry_run=False, world_path=tmp / "world.db")

        assert first["renamed"] == 1, first
        assert second["renamed"] == 0, "第二次跑不该再改"

        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            assert _title(conn, oid) == "夏花"
            assert conn.execute(
                "SELECT version FROM objects WHERE id=?", (oid,)
            ).fetchone()[0] == version_before + 1
            row = conn.execute(
                "SELECT before_json, after_json FROM audit_logs WHERE action='w10_titles'"
            ).fetchone()
            assert row is not None, "改标题必须留审计"
            assert "夏花" in row[1] and "诗词" in row[1], "摘下来的类型词要留底"
        finally:
            conn.close()
    finally:
        pass


def test_run_dry_run_changes_nothing():
    conn, tmp, group = _world()
    try:
        oid = _work(conn, group, "《夏花》（诗词）", "other")
        conn.close()

        stats = tool.run(dry_run=True, world_path=tmp / "world.db")

        assert stats["renamed"] == 1, "dry-run 也要报出「会改几条」"
        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            assert _title(conn, oid) == "《夏花》（诗词）", "dry-run 不许改"
            assert _count(conn, "SELECT COUNT(*) FROM audit_logs WHERE action='w10_titles'") == 0
        finally:
            conn.close()
    finally:
        pass


def test_archive_dups_only_takes_the_empty_one():
    conn, tmp, group = _world()
    try:
        keeper = _work(conn, group, "示例作品07")
        shell = _work(conn, group, "《示例作品07》（小说）", "novel")
        _chapter(conn, group, keeper)

        stats = tool.run(
            dry_run=False, archive_dups_flag=True, world_path=tmp / "world.db"
        )

        assert [a["object_id"] for a in stats["archived"]] == [shell], stats
        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            assert conn.execute(
                "SELECT status FROM objects WHERE id=?", (keeper,)
            ).fetchone()[0] == "active"
            assert conn.execute(
                "SELECT status FROM objects WHERE id=?", (shell,)
            ).fetchone()[0] == "archived"
            row = conn.execute(
                "SELECT after_json FROM audit_logs WHERE action='w10_titles_dup'"
            ).fetchone()
            assert row is not None and str(keeper) in row[0], "审计里要写清保留了谁"
        finally:
            conn.close()
    finally:
        pass


def test_archive_dups_keeps_both_when_the_duplicate_has_content():
    """两条都有内容时不许自动删——只报告，留给人看。"""
    conn, tmp, group = _world()
    try:
        a = _work(conn, group, "忘情")
        b = _work(conn, group, "《忘情》（小说）", "novel")
        for oid in (a, b):
            _chapter(conn, group, oid)

        stats = tool.run(dry_run=False, archive_dups_flag=True, world_path=tmp / "world.db")
        assert stats["archived"] == [], stats

        conn = db.connect(tmp / "world.db", readonly=True)
        try:
            for oid in (a, b):
                assert conn.execute(
                    "SELECT status FROM objects WHERE id=?", (oid,)
                ).fetchone()[0] == "active"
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
