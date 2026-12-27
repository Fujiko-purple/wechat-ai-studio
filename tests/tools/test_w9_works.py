"""tests.tools · W9-c 群友作品分流 + 切章（tools/w9_works.py）。

两层验证：
- 纯函数层：判定表、标题线索、切章算法（不碰数据库，跑得快、失败原因明确）；
- 真库层：**把 data/world.db 复制到 独立测试目录 再跑**（硬约束：绝不动真库），
  验 --dry-run 零写入、连跑两次第二次 0 变更、护栏（entity/meme/member/示例作品05 未动）。

可直接运行：python tests/tools/test_w9_works.py
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import manual_real_data_smoke, scratch_dir  # noqa: E402
from wxbot_studio.ontology import repo  # noqa: E402
from wxbot_studio.storage import schema_world  # noqa: E402
from tools import w9_works  # noqa: E402

REAL_WORLD = ROOT / "data" / "world.db"
REAL_V3 = ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"


# ---------------------------------------------------------------- 纯函数层


def test_split_header_body_uses_marker():
    header, body = w9_works.split_header_body("作者：群友｜2026-10-09 贴\n———— 原文 ————\n“咦！！！”")
    assert "作者" in header, header
    assert body.strip() == "“咦！！！”", body


def test_split_header_body_without_marker_keeps_all():
    header, body = w9_works.split_header_body("只有正文")
    assert header == ""
    assert body == "只有正文"


def test_classify_novel_by_dialogue():
    body = "\n".join(["“你是谁？”他问。“我是路人。”她答。" * 5] * 6)
    assert w9_works.visible_chars(body) >= w9_works.NOVEL_MIN_VISIBLE_CHARS
    features = w9_works.text_features("", body, "随便")
    assert features.dialogue_marks >= w9_works.NOVEL_MIN_DIALOGUE_MARKS, features
    decision = w9_works.classify(features)
    assert decision.work_type == "novel", decision
    assert decision.rule == "R_NOVEL_DIALOGUE", decision


def test_classify_dialogue_needs_min_chars():
    # 对白够多但篇幅不足 400 字：不算小说（防止把「一句话问答」当作品）
    features = w9_works.text_features("", "“甲”\n“乙”\n“丙”", "短")
    decision = w9_works.classify(features)
    assert decision.work_type == "other", decision
    assert decision.rule == "R_OTHER_SHORT", decision


def test_classify_poem_by_verse_form():
    body = "\n".join(["青山依水缓缓卧，明镜恰遇星点落。" for _ in range(10)])
    features = w9_works.text_features("", body, "《某诗》")
    decision = w9_works.classify(features)
    assert decision.work_type == "poem", decision
    assert decision.rule == "R_POEM_VERSE", decision
    assert features.avg_line <= w9_works.POEM_MAX_AVG_LINE


def test_classify_dialogue_beats_poem_mark():
    # 关键回归：v3 当初标了「诗词」，但正文其实是带对白的小说 → 按结构判 novel
    body = "\n".join([
        "“老周，怎么娘们唧唧的？这不是还有一堆活人死人都得安置，你快去帮忙啊。”",
        "“你儿媳来了。”",
        "“她在西头住得好好的，来这做什么，还怀着孕，多不方便啊……”",
    ] * 8)
    features = w9_works.text_features("【类型】诗词", body, "《众人一心之下》（诗词）")
    assert features.poem_marked is True
    decision = w9_works.classify(features)
    assert decision.work_type == "novel", decision


def test_classify_marked_verse_allows_fu():
    # 带诗词标记 + 无对白 + 多行 + 平均行长 <= 30 → poem（辞赋体，>400 字也认）
    body = "\n".join(["上下四方曰为宇，古往今来曰为宙，此间之地大致分为九州之属。" for _ in range(10)])
    features = w9_works.text_features("【类型】诗词", body, "《九州赋》")
    decision = w9_works.classify(features)
    assert decision.work_type == "poem", decision
    assert decision.rule in ("R_POEM_VERSE", "R_POEM_MARKED_VERSE"), decision


def test_classify_unmarked_prose_is_other():
    # 既没有对白、也不是诗行（平均行长很长）→ 体裁不明，保留 other，别硬分
    body = "\n".join(["这是一段很长的说明文字，用来模拟设定集合与剧情梗概那种既不押韵也不成对话的散文。" for _ in range(30)])
    features = w9_works.text_features("", body, "设定")
    decision = w9_works.classify(features)
    assert decision.work_type == "other", decision
    assert decision.rule == "R_OTHER_UNDECIDED", decision


def test_clean_title_keeps_bracketed():
    title, rule = w9_works.clean_title("《示例作品04》（诗词）", "", "示例作品04")
    assert title == "《示例作品04》（诗词）", title
    assert rule == "keep:already_bracketed", rule


def test_clean_title_from_book_mark():
    title, rule = w9_works.clean_title("咦！！！", "", "《远岛信标》\n天亮后，灯塔将会亮起。")
    assert title == "《远岛信标》", title
    assert rule == "clue:book_mark", rule


def test_clean_title_from_title_label():
    title, rule = w9_works.clean_title("第一章是这样的", "", "@示例助手 第一章是这样的：\n标题叫石桥挂钟。\n镇上的钟楼前……")
    assert title == "石桥挂钟", title
    assert rule == "clue:title_label", rule


def test_clean_title_rejects_long_labeled_title():
    # 知乎体长标题：整句超过 30 字时不做截断（截断就是编造），保留原样
    long_line = "**标题：" + "家人们谁懂啊" * 8 + "**"
    title, rule = w9_works.clean_title("**【某乎体】**", "", long_line + "\n正文正文")
    assert title == "**【某乎体】**", title
    assert rule == "keep:no_clue", rule


def test_clean_title_never_uses_second_line():
    # 第一行就是现标题（正文首行=标题），不能顺手拿第二句正文当标题
    title, rule = w9_works.clean_title("远岛信标", "", "远岛信标\n天亮后，\n灯塔将会亮起……")
    assert title == "远岛信标", title
    assert rule == "keep:no_clue", rule


def test_clean_title_keeps_when_first_line_is_dialogue():
    title, rule = w9_works.clean_title("“咦！！！”", "", "“咦！！！”\n远处的铃声停了。")
    assert title == "“咦！！！”", title
    assert rule == "keep:no_clue", rule


def test_split_auto_groups_near_target():
    body = "\n\n".join(["这是一段用来测试自动分段的正文。" * 20 for _ in range(13)])  # 每段约 300 字
    chapters = w9_works.split_auto(body)
    assert len(chapters) >= 2, [len(c.content) for c in chapters]
    for chapter in chapters[:-1]:
        assert w9_works.visible_chars(chapter.content) >= 400, len(chapter.content)
    assert chapters[0].title == "第 1 章（自动分段）", chapters[0].title
    assert [c.order_no for c in chapters] == list(range(1, len(chapters) + 1))


def test_split_auto_preserves_text_exactly():
    body = "第一行\n\n第二段第一行\n第二段第二行\n\n第三段" + "字" * 3000
    chapters = w9_works.split_auto(body)
    joined = "".join(chapter.content for chapter in chapters)
    assert w9_works.visible_chars(joined) == w9_works.visible_chars(body)


def test_split_auto_splits_body_without_blank_lines():
    # 通篇没有空行（一行一句的排版）：必须在行边界切开，不能产出 1 个巨章
    body = "\n".join(["这一行大约三十个字用来模拟一行一句的小说排版效果。"] * 300)
    chapters = w9_works.split_auto(body)
    assert len(chapters) >= 2, [len(c.content) for c in chapters]
    assert w9_works.visible_chars("".join(c.content for c in chapters)) == w9_works.visible_chars(body)


def test_split_auto_merges_tiny_tail():
    body = "正" * 2500 + "\n\n尾"
    chapters = w9_works.split_auto(body)
    assert len(chapters) == 1, [len(c.content) for c in chapters]
    assert chapters[0].content.rstrip().endswith("尾")


def test_split_numbered_chapters():
    body = "序言一行。\n第一章 起\n正文一。\n第二章 承\n正文二。\n第三章 转\n正文三。"
    chapters = w9_works.split_by_numbered_chapters(body)
    assert chapters is not None
    assert [c.title for c in chapters] == ["第一章 起", "第二章 承", "第三章 转"], [c.title for c in chapters]
    assert "序言一行" in chapters[0].content, chapters[0].content
    assert "正文二" not in chapters[0].content


def test_split_numbered_needs_two_headings():
    body = "第一章 起\n正文一。\n后面再也没有章号了。"
    assert w9_works.split_by_numbered_chapters(body) is None


def test_plan_chapters_gates():
    body = "对白" * 10
    other = w9_works.Decision("other", "R_OTHER_SHORT", "")
    assert w9_works.plan_chapters(other, body) == ([], "none:not_novel")
    novel = w9_works.Decision("novel", "R_NOVEL_DIALOGUE", "")
    assert w9_works.plan_chapters(novel, "短" * 100) == ([], "none:short")
    assert w9_works.plan_chapters(novel, "字" * 5000, skip=True)[1] == "none:skipped"
    chapters, mode = w9_works.plan_chapters(novel, "\n".join(["一句正文。" * 10] * 60))
    assert mode == "auto" and len(chapters) >= 2, (mode, len(chapters))


# ---------------------------------------------------------------- 造小库（合成）


def _make_world(tmp):
    world = sqlite3.connect(str(tmp / "world.db"), isolation_level=None)
    world.execute("PRAGMA foreign_keys = ON")
    world.row_factory = sqlite3.Row
    schema_world.init(world)
    global_scope = schema_world.ensure_global_scope(world)
    return world, int(global_scope)


def _make_v3(tmp, rows):
    v3 = sqlite3.connect(str(tmp / "v3.db"), isolation_level=None)
    v3.execute(
        "CREATE TABLE knowledge (id INTEGER PRIMARY KEY, group_id TEXT, category TEXT,"
        " title TEXT, content TEXT, tags TEXT, source TEXT, enabled INTEGER,"
        " created_at TEXT, updated_at TEXT)"
    )
    for pk, title, content in rows:
        v3.execute(
            "INSERT INTO knowledge(id, group_id, category, title, content, tags, source,"
            " enabled, created_at, updated_at) VALUES(?, '', '群友作品', ?, ?, '', '', 1, '', '')",
            (pk, title, content),
        )
    v3.commit()
    return v3


def _add_work(world, scope_id, source_pk, title):
    object_id = repo.create_object(
        world, "work", scope_id, {"title": title, "work_type": "other", "overview": "概览"}
    )
    world.execute(
        "INSERT INTO migration_map(source_system, source_table, source_pk, target_type,"
        " target_id, source_hash, status, note, migrated_at)"
        " VALUES('wxbot_v3', 'knowledge', ?, 'work', ?, 'hash', 'mapped', 'category:群友作品', '')",
        (str(source_pk), str(object_id)),
    )
    return object_id


NOVEL_BODY = "———— 原文 ————\n" + "\n".join(
    ["“你来了。”他说。", "“嗯，来了。”她答。", "两人相对无言，窗外下起了雨。" * 20] * 22
)
POEM_BODY = "———— 原文 ————\n" + "\n".join(["青山依水缓缓卧，明镜恰遇星点落。" for _ in range(12)])
OTHER_BODY = "———— 原文 ————\n一行设定：这个世界的灵气按九州分布。"


def test_end_to_end_synthetic():
    tmp = scratch_dir(prefix="w9works-")
    world, scope_id = _make_world(tmp)
    v3 = _make_v3(tmp, [
        (1, "小说甲", NOVEL_BODY),
        (2, "《某诗》", POEM_BODY),
        (3, "设定乙", OTHER_BODY),
        (4, "没正文", ""),
    ])
    novel_id = _add_work(world, scope_id, 1, "小说甲")
    poem_id = _add_work(world, scope_id, 2, "《某诗》")
    other_id = _add_work(world, scope_id, 3, "设定乙")
    missing_id = _add_work(world, scope_id, 4, "没正文")

    report = w9_works.run(world, v3, dry_run=False)
    assert report["works"]["selected"] == 4, report["works"]
    # 读不到原文的那一部不参与分流，所以 by_type 之和 = selected - missing_source
    assert sum(report["works"]["by_type"].values()) == 3, report["works"]["by_type"]
    assert report["works"]["selected"] - report["missing_source"]["count"] == 3, report["missing_source"]
    assert report["works"]["by_type"]["novel"] == 1, report["works"]["by_type"]
    assert report["works"]["by_type"]["poem"] == 1, report["works"]["by_type"]
    assert report["works"]["by_type"]["other"] == 1, report["works"]["by_type"]
    assert report["missing_source"]["count"] == 1, report["missing_source"]

    types = {row["object_id"]: row["work_type"] for row in world.execute("SELECT object_id, work_type FROM works")}
    assert types[novel_id] == "novel", types
    assert types[poem_id] == "poem", types
    assert types[other_id] == "other", types
    assert types[missing_id] == "other", types

    # 每次写入都有一条 audit_logs（actor_type=migration，action 是本工具的稳定串）
    audit_rows = world.execute(
        "SELECT action, actor_type, target_object_id, from_version, to_version FROM audit_logs"
        " ORDER BY id"
    ).fetchall()
    assert all(row["actor_type"] == "migration" for row in audit_rows), [dict(r) for r in audit_rows]
    type_audits = [row for row in audit_rows if row["action"] == w9_works.AUDIT_ACTION_WORK_TYPE]
    assert len(type_audits) == 2, [dict(r) for r in type_audits]  # 只有 novel / poem 两部需要改
    for row in type_audits:
        assert row["to_version"] == row["from_version"] + 1, dict(row)
    chapter_audits = [row for row in audit_rows if row["action"] == w9_works.AUDIT_ACTION_CHAPTER]
    assert len(chapter_audits) == report["chapters"]["created"], (len(chapter_audits), report["chapters"])

    # 章节：order_no 从 1 连续递增，char_count 是真实长度，正文逐字（切片不重排）
    chapters = world.execute(
        "SELECT object_id, order_no, title, content, char_count, scope_id FROM chapters"
        " WHERE work_object_id = ? ORDER BY order_no", (novel_id,)
    ).fetchall()
    assert len(chapters) >= 2, len(chapters)
    assert [row["order_no"] for row in chapters] == list(range(1, len(chapters) + 1))
    for row in chapters:
        assert row["char_count"] == len(row["content"]), dict(row)
        assert row["scope_id"] == scope_id, dict(row)
    joined = "".join(row["content"] for row in chapters)
    body = NOVEL_BODY.split(w9_works.CONTENT_MARKER, 1)[1]
    assert w9_works.visible_chars(joined) == w9_works.visible_chars(body)

    # 幂等：第二次跑 0 变更
    second = w9_works.run(world, v3, dry_run=False)
    assert second["total_changes"] == 0, second["total_changes"]
    assert second["works"]["changed"] == 0, second["works"]
    assert second["chapters"]["created"] == 0, second["chapters"]
    assert world.execute("SELECT COUNT(*) FROM chapters").fetchone()[0] == len(chapters)

    world.close()
    v3.close()


def test_changed_chapter_blocks_entire_work_without_losing_old_content():
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        world, scope_id = _make_world(tmp)
        v3 = _make_v3(tmp, [(1, "小说甲", NOVEL_BODY)])
        try:
            _add_work(world, scope_id, 1, "小说甲")
            initial = w9_works.run(world, v3)
            assert initial["chapters"]["created"] > 1
            before = world.total_changes
            # 相同字数的改稿和改变自动分段的续写都不能默默覆盖或追加。
            revised = NOVEL_BODY.replace("你来了", "你走了", 1)
            for body in (revised, revised + "\n" + NOVEL_BODY):
                v3.execute("UPDATE knowledge SET content=? WHERE id=1", (body,))
                for preview in (True, False, False):
                    report = w9_works.run(world, v3, dry_run=preview)
                    assert not report["failed"]
                    assert report["unresolved"]["items"][0]["reason"] == "chapter_conflict"
                    assert report["chapters"]["would_create"] == report["chapters"]["created"] == 0
                    assert world.total_changes == before
        finally:
            world.close()
            v3.close()


def test_dry_run_writes_nothing_synthetic():
    tmp = scratch_dir(prefix="w9works-")
    world, scope_id = _make_world(tmp)
    v3 = _make_v3(tmp, [(1, "小说甲", NOVEL_BODY), (2, "《某诗》", POEM_BODY)])
    novel_id = _add_work(world, scope_id, 1, "小说甲")
    _add_work(world, scope_id, 2, "《某诗》")

    before = {
        "objects": world.execute("SELECT COUNT(*) FROM objects").fetchone()[0],
        "chapters": world.execute("SELECT COUNT(*) FROM chapters").fetchone()[0],
        "audit": world.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0],
        "outbox": world.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0],
        "types": [tuple(r) for r in world.execute("SELECT object_id, work_type FROM works ORDER BY object_id")],
    }
    report = w9_works.run(world, v3, dry_run=True)
    after = {
        "objects": world.execute("SELECT COUNT(*) FROM objects").fetchone()[0],
        "chapters": world.execute("SELECT COUNT(*) FROM chapters").fetchone()[0],
        "audit": world.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0],
        "outbox": world.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0],
        "types": [tuple(r) for r in world.execute("SELECT object_id, work_type FROM works ORDER BY object_id")],
    }
    assert report["total_changes"] == 0, report["total_changes"]
    assert before == after, (before, after)
    # dry-run 仍要把「将改什么」算清楚
    assert report["works"]["would_change"] == 2, report["works"]
    assert report["chapters"]["would_create"] >= 2, report["chapters"]
    assert world.execute("SELECT work_type FROM works WHERE object_id = ?", (novel_id,)).fetchone()[0] == "other"

    world.close()
    v3.close()


def test_guards_snapshot_detects_samplebook_range():
    tmp = scratch_dir(prefix="w9works-")
    world, scope_id = _make_world(tmp)
    entity_id = repo.create_object(
        world, "entity", scope_id, {"canonical_name": "示例作品05", "entity_type": "设定"}
    )
    world.execute(
        "INSERT INTO migration_map(source_system, source_table, source_pk, target_type,"
        " target_id, source_hash, status, note, migrated_at)"
        " VALUES('wxbot_v3', 'knowledge', '99', 'entity', ?, 'h', 'mapped', 'category:示例作品05', '')",
        (str(entity_id),),
    )
    snapshot = w9_works.guards_snapshot(world)
    assert snapshot["samplebook"] == [[entity_id, 1, "active"]], snapshot
    assert snapshot["entity"] == 1, snapshot
    world.close()


# ---------------------------------------------------------------- 真库层（一律在副本上跑）


def _copy_real_world(tmp):
    target = tmp / "world.db"
    shutil.copy2(REAL_WORLD, target)
    return target


def _open_copy(path):
    world = w9_works.open_world(path)
    v3 = w9_works.open_v3(REAL_V3)
    return world, v3


def _counts(world):
    return {
        "works": world.execute("SELECT COUNT(*) FROM works").fetchone()[0],
        "chapters": world.execute("SELECT COUNT(*) FROM chapters").fetchone()[0],
        "audit": world.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0],
        "outbox": world.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0],
        "types": [tuple(row) for row in world.execute("SELECT object_id, work_type FROM works ORDER BY object_id")],
        "titles": [tuple(row) for row in world.execute("SELECT object_id, title FROM works ORDER BY object_id")],
    }


def _assert_work_counts(report):
    # 与合成样例和 run 的统计口径一致，缺原文的作品必须单独报告。
    works = report["works"]
    missing = report["missing_source"]["count"]
    classified = sum(works["by_type"].values())
    assert classified > 0 and classified + missing == works["selected"], (works, missing)
    assert report["unresolved"]["count"] >= missing
    print(f"selected={works['selected']} classified={classified} missing_source={missing}")


@manual_real_data_smoke
def test_real_copy_dry_run_is_read_only():
    if not (REAL_WORLD.exists() and REAL_V3.exists()):
        raise unittest.SkipTest("缺真库，跳过只读冒烟")
    tmp = scratch_dir(prefix="w9real-")
    local = _copy_real_world(tmp)
    world, v3 = _open_copy(local)
    before = _counts(world)
    report = w9_works.run(world, v3, dry_run=True)
    after = _counts(world)
    world.close()
    v3.close()
    assert report["total_changes"] == 0, report["total_changes"]
    assert before == after, "dry-run 改了库"
    assert report["works"]["selected"] >= 100, report["works"]
    _assert_work_counts(report)
    assert report["guards"]["ok"] is True, report["guards"]


@manual_real_data_smoke
def test_real_copy_idempotent_and_guarded():
    if not (REAL_WORLD.exists() and REAL_V3.exists()):
        raise unittest.SkipTest("缺真库，跳过真库副本幂等冒烟")
    tmp = scratch_dir(prefix="w9real-")
    local = _copy_real_world(tmp)
    world, v3 = _open_copy(local)

    first = w9_works.run(world, v3, dry_run=False)
    assert first["failed"] == [], first["failed"]
    assert first["guards"]["ok"] is True, first["guards"]
    _assert_work_counts(first)

    # 分流结果落库
    for item in world.execute(
        "SELECT o.object_type, k.work_type, COUNT(*) AS n FROM works k JOIN objects o ON o.id = k.object_id"
        " GROUP BY 1, 2"
    ).fetchall():
        assert item["work_type"] in ("novel", "poem", "other"), dict(item)

    # 章节：char_count 真实、order_no 连续、挂在同一个作品上
    rows = world.execute(
        "SELECT work_object_id, order_no, char_count, length(content) AS actual, scope_id"
        " FROM chapters ORDER BY work_object_id, order_no"
    ).fetchall()
    assert rows, "没有建出任何章节"
    seen = {}
    for row in rows:
        assert row["char_count"] == row["actual"], dict(row)
        # 作用域不变式：章节必须与它所属作品同作用域（W9 搬家前后都成立）
        work_scope = world.execute(
            "SELECT scope_id FROM objects WHERE id = ?", (int(row["work_object_id"]),)
        ).fetchone()[0]
        assert row["scope_id"] == work_scope, dict(row)
        previous = seen.get(row["work_object_id"])
        # 递增即可，不强求连续：「示例作品05」那部作品 v3 里就缺第 29 章，序号天然有洞
        assert previous is None or row["order_no"] > previous, dict(row)
        seen[row["work_object_id"]] = row["order_no"]

    # 幂等：第二次 0 变更
    second = w9_works.run(world, v3, dry_run=False)
    world.close()
    v3.close()
    assert second["total_changes"] == 0, second["total_changes"]
    assert second["chapters"]["created"] == 0, second["chapters"]
    assert second["works"]["changed"] == 0, second["works"]
    assert second["titles"]["changed"] == 0, second["titles"]


def main():
    tests = [(name, fn) for name, fn in sorted(globals().items()) if name.startswith("test_") and callable(fn)]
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
    print("\n%d passed, %d failed, %d skipped" % (passed, failed, skipped))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
