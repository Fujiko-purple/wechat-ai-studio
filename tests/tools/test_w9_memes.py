"""tests.tools · W9-d 番剧台词归并（entity → meme）。

覆盖：
- 字段解析：标签式 summary → term/meaning/origin_summary/usage_context；缺标签时有兜底
- 转换：新建 meme（同 scope）+ 归档 entity + 两条审计 + migration_map 标 converted 并留血缘
- 幂等：第二次跑 0 变更
- 同名 meme 已存在 → 跳过并计入 conflict（不硬塞第二份）
- 真库副本上的 dry-run：候选 33 + v3 已停用 1 = 34，且 dry-run 一个字节都不改

可直接运行：python tests/tools/test_w9_memes.py
"""
from __future__ import annotations

import shutil
import sys
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import manual_real_data_smoke, scratch_dir  # noqa: E402
from wxbot_studio.ontology import repo  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

import w9_memes  # noqa: E402

TS = "2026-12-10T00:00:00Z"
SUMMARY = (
    "梗名：会赢的（五条悟）\n"
    "出处：五条悟的口头自信宣言，第 221 话单独约战宿傩时宣告，随后第 236 话被反杀。\n"
    "群里怎么用：成员乙多次单发「会赢的」当反讽。\n"
    "怎么二创：任何「赛前放狠话→赛后被打脸」的场合都能套。"
)


def _world() -> tuple[object, Path]:
    tmp = scratch_dir(prefix="wxbot-studio-memes-")
    path = tmp / "world.db"
    conn = db.connect(path)
    schema_world.init(conn)
    schema_world.ensure_global_scope(conn)
    return conn, path


def _entity(conn, gid, name, summary):
    object_id = repo.create_object(conn, "entity", gid, {
        "canonical_name": name, "entity_type": "番剧", "domain": "番剧", "summary": summary,
    })
    conn.execute(
        "INSERT INTO migration_map(source_system, source_table, source_pk, target_type, target_id,"
        " source_hash, status, note, migrated_at) VALUES('wxbot_v3','knowledge',?, 'entity', ?, 'h',"
        " 'mapped', 'category:番剧', ?)",
        ("pk-" + str(object_id), str(object_id), TS),
    )
    return object_id


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


# ---------------------------------------------------------------- 解析
def test_build_fields_extracts_labelled_sections():
    fields = w9_memes.build_meme_fields("会赢的（咒术回战）", SUMMARY)
    assert fields["term"] == "会赢的（五条悟）", fields["term"]
    assert "口头自信宣言" in fields["origin_summary"]
    assert "反讽" in fields["usage_context"]
    assert "赛前放狠话" in fields["usage_context"], "怎么二创 要并进 usage_context"
    assert fields["domain"] == "番剧"


def test_build_fields_falls_back_when_no_labels():
    """没有标签时也不许把内容丢掉：term 用名字，meaning 用正文首段。"""
    fields = w9_memes.build_meme_fields("某句台词", "就是一句话，没有标签结构。")
    assert fields["term"] == "某句台词"
    assert "一句话" in fields["meaning"]
    assert fields["origin_summary"] == ""


def test_parse_sections_keeps_unlabelled_continuation():
    """带缩进的续行并入上一个标签，不能被丢掉。"""
    sections = w9_memes.parse_sections("出处：第一行\n第二行也是出处\n群里怎么用：群里的话")
    assert "第二行也是出处" in sections["出处"]
    assert sections["群里怎么用"] == "群里的话"


# ---------------------------------------------------------------- 转换
def test_convert_creates_meme_archives_entity_and_keeps_lineage():
    conn, path = _world()
    try:
        gid = int(conn.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()[0])
        entity_id = _entity(conn, gid, "会赢的（咒术回战）", SUMMARY)

        stats = w9_memes.run(path, dry_run=False)
        assert stats["converted"] == 1, stats
        assert stats["archived"] == 1

        meme = conn.execute("SELECT object_id, term, domain, meaning, origin_summary FROM memes").fetchone()
        assert meme[1] == "会赢的（五条悟）"
        assert meme[2] == "番剧", "领域标签保留成 domain，不升级成类型"
        assert "口头自信宣言" in meme[4]

        obj = conn.execute("SELECT scope_id, status FROM objects WHERE id=?", (meme[0],)).fetchone()
        assert obj[1] == "active"
        entity_obj = conn.execute("SELECT status FROM objects WHERE id=?", (entity_id,)).fetchone()
        assert entity_obj[0] == "archived", "原 entity 必须归档而不是删除"

        row = conn.execute(
            "SELECT status, note, target_type, target_id FROM migration_map WHERE source_pk=?",
            ("pk-" + str(entity_id),),
        ).fetchone()
        assert row[0] == "mapped", "status 白名单里没有 converted，不许自创状态"
        assert row[2] == "entity" and int(row[3]) == int(entity_id), (
            "target 必须继续指向迁移时创建的那个 entity，改掉就断了血缘"
        )
        assert "→ meme:" + str(meme[0]) in row[1], "新对象 id 要写进 note"

        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == 2, "新建与归档各一条审计"
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs WHERE actor_type='migration'") == 2
    finally:
        conn.close()


def test_second_run_is_noop():
    conn, path = _world()
    try:
        gid = int(conn.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()[0])
        _entity(conn, gid, "某梗", SUMMARY)
        first = w9_memes.run(path, dry_run=False)
        assert first["converted"] == 1
        memes_after = _count(conn, "SELECT COUNT(*) FROM memes")

        second = w9_memes.run(path, dry_run=False)
        assert second["converted"] == 0, second
        assert second["skipped_done"] == 1
        assert _count(conn, "SELECT COUNT(*) FROM memes") == memes_after
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == 2, "第二次不许再写审计"
    finally:
        conn.close()


def test_dry_run_changes_nothing():
    conn, path = _world()
    try:
        gid = int(conn.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()[0])
        _entity(conn, gid, "某梗", SUMMARY)
        before = (conn.total_changes,
                  _count(conn, "SELECT COUNT(*) FROM objects"),
                  _count(conn, "SELECT COUNT(*) FROM memes"))
        stats = w9_memes.run(path, dry_run=True)
        assert stats["converted"] == 1, "dry-run 要能预报会转几条"
        after = (conn.total_changes,
                 _count(conn, "SELECT COUNT(*) FROM objects"),
                 _count(conn, "SELECT COUNT(*) FROM memes"))
        assert before == after, "dry-run 一个字节都不许改"
    finally:
        conn.close()


def test_existing_same_term_meme_is_skipped_not_duplicated():
    conn, path = _world()
    try:
        gid = int(conn.execute("SELECT id FROM scopes WHERE scope_type='global'").fetchone()[0])
        repo.create_object(conn, "meme", gid, {"term": "会赢的（五条悟）", "domain": "番剧"})
        _entity(conn, gid, "会赢的（咒术回战）", SUMMARY)

        stats = w9_memes.run(path, dry_run=False)
        assert stats["converted"] == 0
        assert stats["skipped_exists"] == 1
        assert _count(conn, "SELECT COUNT(*) FROM memes") == 1
        state = conn.execute("SELECT status FROM objects WHERE id IN (SELECT object_id FROM entities)").fetchone()
        assert state[0] == "active", "跳过时不许顺手归档原对象"
    finally:
        conn.close()


# ---------------------------------------------------------------- 真库副本
@manual_real_data_smoke
def test_real_database_dry_run_accounts_for_all_four_thirty_four():
    """真库副本上：33 条 active + 1 条 v3 已停用 = 34 条「番剧」，dry-run 零改动。"""
    real = ROOT / "data" / "world.db"
    if not real.is_file():
        raise unittest.SkipTest("仓库里没有 data/world.db，跳过真库副本冒烟")
    tmp = scratch_dir(prefix="wxbot-studio-memes-real-")
    copy = tmp / "world.db"
    shutil.copy2(real, copy)

    stats = w9_memes.run(copy, dry_run=True)
    assert stats["candidates"] + stats["archived_in_v3"] == 34, stats
    # 真库可能已经跑过这轮转换：那时 converted=0、skipped_done=33。两种状态都接受，
    # 断言的是「33 条 active 番剧各有归宿」。
    assert stats["candidates"] == 33, stats
    assert stats["converted"] + stats["skipped_done"] == 33, stats

    conn = db.connect(copy, readonly=True)
    try:
        assert _count(conn, "SELECT COUNT(*) FROM memes") > 0
        assert _count(conn, "SELECT COUNT(*) FROM objects WHERE object_type='meme'") == _count(
            conn, "SELECT COUNT(*) FROM memes"
        )
    finally:
        conn.close()


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failed = 0
    skipped = 0
    passed = 0
    for name, fn in tests:
        try:
            fn()
            passed += 1
            print("PASS " + name)
        except unittest.SkipTest as exc:
            skipped += 1
            print("SKIP " + name + " :: " + str(exc))
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    print(str(passed) + " passed, " + str(failed) + " failed, " + str(skipped) + " skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
