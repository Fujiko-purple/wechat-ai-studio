"""tests.tools · W9-b「示例作品05」重构工具（tools/w9_samplebook.py）的判定与落地回归测试。

覆盖两类：
1. 纯函数：章号解析、形状判定（chapter / setting / other）、书名取证、片段拼接、完整性；
2. 落地：合成库上的建对象/归档/血缘/审计、幂等（连跑第二次 0 变更）、dry-run 零写入、
   以及「作用域不一致就不猜」的拒绝路径；
3. 真库副本：把 data/world.db 用 shutil.copy2 复制到 独立测试目录 里跑一遍
   （真库只读，v3 只读复用），验证 287 → 1 work + 39 chapters + 164 settings 的口径。

可直接运行：python tests/tools/test_w9_samplebook.py
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import manual_real_data_smoke, scratch_dir  # noqa: E402
from wxbot_studio.ontology import repo  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402
from tools import w9_samplebook as tool  # noqa: E402


# ---------------------------------------------------------------- 夹具


def _mkdtemp(prefix="wxbot-w9-"):
    return scratch_dir(prefix=prefix)


def _make_v3(tmp, rows):
    """建一个最小 v3 库（只含 knowledge 表），列与 v3 真库保持一致。"""
    path = tmp / "bot.db"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE knowledge ("
        " id INTEGER PRIMARY KEY, group_id TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '',"
        " title TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '',"
        " source TEXT NOT NULL DEFAULT 'manual', enabled INTEGER NOT NULL DEFAULT 1,"
        " created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')"
    )
    for index, item in enumerate(rows):
        conn.execute(
            "INSERT INTO knowledge(id, group_id, category, title, content, enabled, source)"
            " VALUES(?, ?, ?, ?, ?, ?, 'manual')",
            (int(item["id"]), str(item.get("group_id", "")), str(item.get("category", "示例作品05")),
             str(item["title"]), str(item["content"]), int(item.get("enabled", 1))),
        )
    conn.commit()
    conn.close()
    return path


def _make_world(tmp, rows, *, extra_group_row=None):
    """建最小 world.db，并按 migrate_from_v3 的口径写好「碎片 entity + migration_map 行」。

    为什么要照抄迁移口径：本工具靠 migration_map.note 认「这些行是示例作品05的碎片」，
    夹具如果自己发明一套列，测出来的就不是真实输入形状。
    """
    path = tmp / "world.db"
    conn = db.connect(path)
    schema_world.init(conn)
    global_id = schema_world.ensure_global_scope(conn)
    now = schema_world.utc_now_iso()
    group_scope_id = None
    if extra_group_row:
        conn.execute(
            "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES('group', ?, ?)",
            (str(extra_group_row), now),
        )
        group_scope_id = int(conn.execute("SELECT id FROM scopes WHERE scope_key = ?",
                                          (str(extra_group_row),)).fetchone()[0])
        conn.execute(
            "INSERT INTO groups(scope_id, scope_type, wx_group_id, name, enabled, settings_json,"
            " created_at, updated_at) VALUES(?, 'group', ?, '测试群', 1, '{}', ?, ?)",
            (group_scope_id, str(extra_group_row), now, now),
        )
    for item in rows:
        scope_id = int(item.get("scope_id") or (group_scope_id if item.get("in_group") else global_id))
        object_id = repo.create_object(conn, "entity", scope_id, {
            "canonical_name": str(item["title"]),
            "entity_type": tool.CATEGORY,
            "domain": tool.CATEGORY,
            "summary": str(item["content"]),
        })
        status, note = "mapped", "category:" + tool.CATEGORY
        if int(item.get("enabled", 1)) == 0:
            repo.archive_object(conn, object_id, 1)
            status, note = "archived", note + "; enabled_0_archived"
        conn.execute(
            "INSERT INTO migration_map(source_system, source_table, source_pk, target_type, target_id,"
            " source_hash, status, note, migrated_at) VALUES(?, ?, ?, 'entity', ?, '', ?, ?, ?)",
            (tool.SOURCE_SYSTEM, tool.SOURCE_TABLE, str(item["id"]), str(object_id), status, note, now),
        )
    conn.close()
    return path


FRAGMENT_1 = "【《测试书》第 01 章 · 片段 1/2】\n1测试章名行\n\n\n　　第一段正文。\n\n　　第二段正文。\n\n　　第三段正文。"
FRAGMENT_2 = "【《测试书》第 01 章 · 片段 2/2】\n　　第四段正文。\n\n　　第五段正文。\n\n　　第六段正文。"
SINGLE_CHAPTER = "　　没有分片标记的一整章。\n\n　　第二段。\n\n　　第三段。"
SETTING_LIST = "[人物事实] （10-04）某人某事。\n[群友作品] （10-05）另一行设定。"
SETTING_HEADER = "《测试书》· 总览｜作者：某某｜一部修仙长篇\n关键词：测试 书 九州"
SETTING_TITLE = "书名是《测试书》。作者某某在某处说过这句话。"
OTHER_NARRATIVE = "　　一段没有章号的叙事。\n\n　　第二行。"


def _standard_rows():
    """一组覆盖四种形状的源行（pk 101–107）。"""
    return [
        {"id": 101, "title": "《测试书》第 01 章 · 片段 1/2", "content": FRAGMENT_1},
        {"id": 102, "title": "《测试书》第 01 章 · 片段 2/2", "content": FRAGMENT_2},
        {"id": 103, "title": "《测试书》第 02 章", "content": SINGLE_CHAPTER},
        {"id": 104, "title": "某人某事", "content": SETTING_LIST},
        {"id": 105, "title": "《测试书》· 总览", "content": SETTING_HEADER},
        {"id": 106, "title": "示例作品05 · 设定 · 书名", "content": SETTING_TITLE},
        {"id": 107, "title": "某人", "content": OTHER_NARRATIVE},
    ]


def _snapshot(path):
    """库的指纹：表行数 + 版本之和 + note 长度之和（用来证明「一次都没写」）。"""
    conn = db.connect(path, readonly=True)
    try:
        def count(sql):
            return int(conn.execute(sql).fetchone()[0] or 0)
        return {
            "objects": count("SELECT COUNT(*) FROM objects"),
            "version_sum": count("SELECT SUM(version) FROM objects"),
            "works": count("SELECT COUNT(*) FROM works"),
            "chapters": count("SELECT COUNT(*) FROM chapters"),
            "entities": count("SELECT COUNT(*) FROM entities"),
            "audit": count("SELECT COUNT(*) FROM audit_logs"),
            "outbox": count("SELECT COUNT(*) FROM outbox_events"),
            "note_len": count("SELECT SUM(LENGTH(note)) FROM migration_map"),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- 纯函数


def test_parse_chapter_marker():
    marker = tool.parse_chapter_marker("《示例作品05》第 01 章 · 片段 1/5")
    assert marker == {"chapter_no": 1, "fragment_index": 1, "fragment_total": 5}, marker
    marker = tool.parse_chapter_marker("《示例作品05》第 12 章")
    assert marker == {"chapter_no": 12, "fragment_index": None, "fragment_total": None}, marker
    marker = tool.parse_chapter_marker("第 十二 章 · 片段 2/3")
    assert marker["chapter_no"] == 12 and marker["fragment_index"] == 2, marker
    assert tool.parse_chapter_marker("《示例作品05》· 总览") is None
    assert tool.parse_chapter_marker("片段 6/5") is None, "自相矛盾的分片标记必须判为读不准"
    assert tool.parse_chapter_marker("") is None


def test_chinese_numerals():
    assert tool.chinese_to_int("九十九") == 99
    assert tool.chinese_to_int("二十一") == 21
    assert tool.chinese_to_int("十") == 10
    assert tool.chinese_to_int("十二") == 12
    assert tool.chinese_to_int("零三") == 3
    assert tool.chinese_to_int("abc") is None
    assert tool.chinese_to_int("") is None


def test_classify_shapes():
    assert tool.classify("《测试书》第 01 章 · 片段 1/2", FRAGMENT_1)["kind"] == tool.KIND_CHAPTER
    list_kind = tool.classify("某人某事", SETTING_LIST)
    assert list_kind["kind"] == tool.KIND_SETTING and list_kind["reason"] == "list_marks", list_kind
    header_kind = tool.classify("《测试书》· 总览", SETTING_HEADER)
    assert header_kind["kind"] == tool.KIND_SETTING and header_kind["reason"] == "author_header", header_kind
    title_kind = tool.classify("示例作品05 · 设定 · 书名", SETTING_TITLE)
    assert title_kind["kind"] == tool.KIND_SETTING, title_kind
    other_kind = tool.classify("某人", OTHER_NARRATIVE)
    assert other_kind["kind"] == tool.KIND_OTHER, other_kind
    # 有章号但正文是列表式设定：不硬塞成章节
    mixed = tool.classify("《测试书》第 03 章", SETTING_LIST)
    assert mixed["kind"] == tool.KIND_OTHER and mixed["reason"] == "chapter_marker_but_not_narrative", mixed


def test_book_title_from_assertion():
    class Row:
        def __init__(self, pk, title, content):
            self.source_pk, self.title, self.content = str(pk), title, content
    rows = [
        Row(1, "示例作品05 · 设定 · 书名", "本书在群里叫《测试书》（设定集也称《九州》）。"),
        Row(2, "《测试书》· 总览", "书名是《测试书》。"),
    ]
    book = tool.extract_book_title(rows)
    assert book["title"] == "测试书", book
    assert book["pending_owner"] is False
    assert book["evidence_pks"] == [1, 2], book
    assert "九州" in book["alternates"], book
    assert "测试书" not in book["alternates"], "被采纳的标题不该出现在 alternates 里"


def test_book_title_without_assertion_marks_owner():
    class Row:
        def __init__(self, pk, title, content):
            self.source_pk, self.title, self.content = str(pk), title, content
    rows = [Row(1, "某人", "他在群里提到过《某本没有断言的书》。")]
    book = tool.extract_book_title(rows)
    assert book["title"] == tool.FALLBACK_TITLE, book
    assert book["pending_owner"] is True
    assert book["evidence_pks"] == []
    assert "某本没有断言的书" in book["alternates"]


def test_chapter_assembly_sorts_strips_and_counts():
    rows = [
        tool.SourceRow(source_pk="102", target_id="2", object_id=2, object_status="active",
                       object_version=1, scope_id=1, migration_status="mapped",
                       migration_note="category:示例作品05", canonical_name="第 01 章 · 片段 2/2",
                       title="《测试书》第 01 章 · 片段 2/2", content=FRAGMENT_2,
                       kind=tool.KIND_CHAPTER, chapter_no=1, fragment_index=2, fragment_total=2),
        tool.SourceRow(source_pk="101", target_id="1", object_id=1, object_status="active",
                       object_version=1, scope_id=1, migration_status="mapped",
                       migration_note="category:示例作品05", canonical_name="第 01 章 · 片段 1/2",
                       title="《测试书》第 01 章 · 片段 1/2", content=FRAGMENT_1,
                       kind=tool.KIND_CHAPTER, chapter_no=1, fragment_index=1, fragment_total=2),
    ]
    chapters, unresolved = tool.plan_chapters(rows)
    assert not unresolved, unresolved
    assert len(chapters) == 1
    chapter = chapters[0]
    assert chapter.title == "第 01 章"
    assert chapter.chapter_no == 1
    assert chapter.source_pks == ["101", "102"], chapter.source_pks
    assert "片段 1/2" not in chapter.content and "片段 2/2" not in chapter.content
    expected = tool.strip_fragment_header(FRAGMENT_1) + tool.FRAGMENT_JOINER + tool.strip_fragment_header(FRAGMENT_2)
    assert chapter.content == expected, chapter.content[:200]
    assert chapter.char_count == len(chapter.content)
    assert "原文首行：1测试章名行" in chapter.summary, chapter.summary


def test_incomplete_fragment_set_is_unresolved():
    content = "【《测试书》第 02 章 · 片段 1/3】\n　　第一段。\n\n　　第二段。\n\n　　第三段。"
    rows = [tool.SourceRow(
        source_pk="201", target_id="1", object_id=1, object_status="active", object_version=1,
        scope_id=1, migration_status="mapped", migration_note="category:示例作品05",
        canonical_name="x", title="《测试书》第 02 章 · 片段 1/3", content=content,
        kind=tool.KIND_CHAPTER, chapter_no=2, fragment_index=1, fragment_total=3,
    )]
    chapters, unresolved = tool.plan_chapters(rows)
    assert chapters == [], "缺片的章不许建（宁可少改）"
    assert len(unresolved) == 1 and unresolved[0]["reason"] == "fragments_incomplete", unresolved


# ---------------------------------------------------------------- 落地（合成库）


def _run_case(tmp, rows, *, dry_run=False):
    world_path = _make_world(tmp, rows)
    v3_path = _make_v3(tmp, rows)
    report, plan = tool.run(world_path=world_path, v3_path=v3_path, dry_run=dry_run)
    return world_path, v3_path, report, plan


def test_run_creates_work_chapters_settings_and_archives():
    tmp = _mkdtemp()
    try:
        rows = _standard_rows()
        world_path, _v3, report, plan = _run_case(tmp, rows)
        assert report["source_rows"] == 7, report["source_rows"]
        assert report["chapter_rows"] == 3 and report["setting_rows"] == 3, report
        assert report["other_rows"] == 1 and report["out_unresolved"] == 0, report
        assert report["chapters_created"] == 2, report
        assert report["settings_relabeled"] == 3, report
        assert report["work_created"] is True and report["work_object_id"], report
        # 只有章片被归档；设定是原地改标签，不新建也不归档
        assert report["fragments_archived"] == 3, report
        assert report["fragments_already_archived"] == 0, report
        assert report["migration_rows_updated"] == 6, report
        assert report["audit_rows"] == 9, report
        assert report["total_changes"] == 3 + 3 + 3 + 6, report
        assert report["problems"] == [], report["problems"]

        conn = db.connect(world_path, readonly=True)
        try:
            works = conn.execute("SELECT w.object_id, w.title, w.work_type, o.scope_id FROM works w"
                                 " JOIN objects o ON o.id = w.object_id").fetchall()
            assert len(works) == 1, [tuple(r) for r in works]
            assert works[0][1] == "测试书" and works[0][2] == tool.WORK_TYPE, tuple(works[0])
            chapters = conn.execute(
                "SELECT object_id, title, order_no, char_count FROM chapters ORDER BY order_no"
            ).fetchall()
            assert [tuple(r) for r in chapters][0][1] == "第 01 章", [tuple(r) for r in chapters]
            assert [int(r[2]) for r in chapters] == [1, 2], [tuple(r) for r in chapters]
            assert [int(r[3]) for r in chapters] == [len(plan.chapters[0].content), len(SINGLE_CHAPTER)], chapters
            settings = conn.execute(
                "SELECT COUNT(*) FROM entities e JOIN objects o ON o.id = e.object_id"
                " WHERE e.entity_type = ? AND e.domain = ? AND o.status = 'active'",
                (tool.ENTITY_TYPE_SETTING, tool.DOMAIN),
            ).fetchone()[0]
            assert int(settings) == 3, settings
            archived = conn.execute("SELECT COUNT(*) FROM objects WHERE status = 'archived'").fetchone()[0]
            assert int(archived) == 3, archived
            active_fragments = conn.execute(
                "SELECT COUNT(*) FROM entities e JOIN objects o ON o.id = e.object_id"
                " WHERE e.entity_type = ? AND o.status = 'active'", (tool.CATEGORY,)
            ).fetchone()[0]
            assert int(active_fragments) == 1, active_fragments  # 只有那条 other 还 active
            merged_notes = [r[0] for r in conn.execute(
                "SELECT note FROM migration_map WHERE note LIKE '%' || ? || '%'", (tool.MERGE_MARK,)
            ).fetchall()]
            assert len(merged_notes) == 3, merged_notes
            assert all("→ chapter:" in n for n in merged_notes), merged_notes
            relabel_notes = [r[0] for r in conn.execute(
                "SELECT note FROM migration_map WHERE note LIKE '%' || ? || '%'", (tool.RELABEL_MARK,)
            ).fetchall()]
            assert len(relabel_notes) == 3, relabel_notes
            assert all(tool.MERGE_MARK not in n for n in relabel_notes), relabel_notes
            merged_statuses = {r[0] for r in conn.execute(
                "SELECT status FROM migration_map WHERE note LIKE '%' || ? || '%'", (tool.MERGE_MARK,)
            ).fetchall()}
            assert merged_statuses == {tool.MERGE_STATUS_FALLBACK}, merged_statuses
            relabel_statuses = {r[0] for r in conn.execute(
                "SELECT status FROM migration_map WHERE note LIKE '%' || ? || '%'", (tool.RELABEL_MARK,)
            ).fetchall()}
            assert relabel_statuses == {"mapped"}, "原地改标签的对象没换，status 不许改成 archived"
            untouched = [r[0] for r in conn.execute(
                "SELECT status FROM migration_map WHERE note NOT LIKE '%' || ? || '%'"
                " AND note NOT LIKE '%' || ? || '%'", (tool.MERGE_MARK, tool.RELABEL_MARK),
            ).fetchall()]
            assert untouched == ["mapped"], "留在原样的那条不许被改状态"
            audit_rows = conn.execute(
                "SELECT action, actor_type, COUNT(*) FROM audit_logs GROUP BY 1, 2"
            ).fetchall()
            counted = {(r[0], r[1]): int(r[2]) for r in audit_rows}
            assert counted.get((tool.ACTION_CREATE, tool.ACTOR_TYPE)) == 3, counted
            assert counted.get((tool.ACTION_ARCHIVE, tool.ACTOR_TYPE)) == 3, counted
            assert counted.get((tool.ACTION_SETTING, tool.ACTOR_TYPE)) == 3, counted
            sample = conn.execute(
                "SELECT after_json, from_version, to_version FROM audit_logs WHERE action = ? LIMIT 1",
                (tool.ACTION_ARCHIVE,),
            ).fetchone()
            assert "merged_into" in str(sample[0]), sample
            assert int(sample[1]) + 1 == int(sample[2]), sample
            setting_audit = conn.execute(
                "SELECT before_json, after_json FROM audit_logs WHERE action = ? LIMIT 1",
                (tool.ACTION_SETTING,),
            ).fetchone()
            assert tool.CATEGORY in str(setting_audit[0]), setting_audit
            assert tool.ENTITY_TYPE_SETTING in str(setting_audit[1]), setting_audit
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_second_run_changes_nothing():
    tmp = _mkdtemp()
    try:
        rows = _standard_rows()
        world_path, v3_path, first, _plan = _run_case(tmp, rows)
        before = _snapshot(world_path)
        second, _plan2 = tool.run(world_path=world_path, v3_path=v3_path)
        after = _snapshot(world_path)
        assert first["total_changes"] > 0
        assert second["total_changes"] == 0, second
        assert second["chapters_created"] == 0 and second["settings_relabeled"] == 0, second
        assert second["fragments_archived"] == 0 and second["migration_rows_updated"] == 0, second
        assert second["out_chapter_prev"] == 3, second
        assert second["out_relabel_prev"] == 3, second
        assert second["chapters_reused"] == 2, second
        assert second["problems"] == [], second["problems"]
        assert before == after, (before, after)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_dry_run_writes_nothing():
    tmp = _mkdtemp()
    try:
        rows = _standard_rows()
        world_path = _make_world(tmp, rows)
        v3_path = _make_v3(tmp, rows)
        before = _snapshot(world_path)
        report, plan = tool.run(world_path=world_path, v3_path=v3_path, dry_run=True)
        after = _snapshot(world_path)
        assert report["dry_run"] is True
        assert report["total_changes"] == 0, report
        assert before == after, (before, after)
        # 但要把「将改什么」算出来
        assert report["chapters_created"] == 2, report
        assert report["settings_relabeled"] == 3, report
        assert report["fragments_archived"] == 3, report
        assert report["migration_rows_updated"] == 6, report
        assert report["work_would_create"] is True, report
        assert tool.acceptance_line(report).startswith("7 条"), tool.acceptance_line(report)
        assert "✔" in tool.sum_line(report), tool.sum_line(report)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_scope_mismatch_is_refused():
    tmp = _mkdtemp()
    try:
        rows = _standard_rows()
        rows[0]["in_group"] = True
        world_path = _make_world(tmp, rows, extra_group_row="test@chatroom")
        v3_path = _make_v3(tmp, rows)
        before = _snapshot(world_path)
        failed = False
        try:
            tool.run(world_path=world_path, v3_path=v3_path)
        except ValueError as exc:
            failed = True
            assert "多个作用域" in str(exc), str(exc)
        assert failed, "作用域不一致时必须报出来，不许猜"
        assert _snapshot(world_path) == before
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_post_rescope_shape_is_accepted():
    """搬家后的形状：active 碎片已在主群(scope 2)，v3 enabled=0 的归档设定仍留在原作用域。

    这种「scope 混着」不是错误：归档碎片本来就被跳过，不该阻挡写入。本用例锁住这一点，
    免得搬家之后工具因为一条「作用域不一致」的断言跑不动。
    """
    tmp = _mkdtemp()
    try:
        rows = [
            {"id": 401, "title": "《测试书》第 01 章 · 片段 1/1", "content": SINGLE_CHAPTER, "in_group": True},
            {"id": 402, "title": "某设定（已归档）", "content": SETTING_LIST, "enabled": 0},
            {"id": 403, "title": "另一设定", "content": SETTING_LIST, "in_group": True},
        ]
        world_path = _make_world(tmp, rows, extra_group_row="main@chatroom")
        v3_path = _make_v3(tmp, rows)
        report, plan = tool.run(world_path=world_path, v3_path=v3_path)
        assert report["problems"] == [], report["problems"]
        assert plan.scope_ids == [1, 2], plan.scope_ids        # 全部碎片确实跨了两个作用域
        assert plan.dest_scope_ids == [2], plan.dest_scope_ids  # 但写入只落在主群
        assert report["chapters_created"] == 1, report
        assert report["settings_relabeled"] == 1, report
        assert report["out_setting_archived"] == 1, report
        assert report["fragments_archived"] == 1, report
        conn = db.connect(world_path, readonly=True)
        try:
            work_scope = conn.execute(
                "SELECT o.scope_id FROM works w JOIN objects o ON o.id = w.object_id"
                " WHERE w.title = ?", (plan.work_title,),
            ).fetchone()[0]
            assert int(work_scope) == 2, work_scope
            chapter_scopes = {int(r[0]) for r in conn.execute(
                "SELECT o.scope_id FROM chapters c JOIN objects o ON o.id = c.object_id"
            ).fetchall()}
            assert chapter_scopes == {2}, chapter_scopes
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_rescope_note_is_not_mistaken_for_merged():
    """前置搬家会在 note 里写箭头/（was N）；不能被误判成「章片已经并过了」。"""
    tmp = _mkdtemp()
    try:
        rows = [{"id": 501, "title": "《测试书》第 01 章 · 片段 1/1", "content": SINGLE_CHAPTER}]
        world_path = _make_world(tmp, rows)
        conn = db.connect(world_path)
        try:
            conn.execute(
                "UPDATE migration_map SET note = note || ? WHERE source_pk = '501'",
                ("; → scope 2（was 88）",),
            )
        finally:
            conn.close()
        v3_path = _make_v3(tmp, rows)
        report, _plan = tool.run(world_path=world_path, v3_path=v3_path)
        assert report["out_chapter"] == 1, report
        assert report["out_chapter_prev"] == 0, report
        assert report["fragments_archived"] == 1, report
        assert report["problems"] == [], report["problems"]
        conn = db.connect(world_path, readonly=True)
        try:
            note = conn.execute("SELECT note FROM migration_map WHERE source_pk = '501'").fetchone()[0]
            assert "→ chapter:" in note, note
            assert "（was 88）" in note, "搬家留下的说明不许丢"
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_pre_archived_fragment_gets_lineage_only():
    tmp = _mkdtemp()
    try:
        rows = [
            {"id": 301, "title": "某设定", "content": SETTING_LIST, "enabled": 0},
            {"id": 302, "title": "《测试书》第 05 章 · 片段 1/1", "content": SINGLE_CHAPTER, "enabled": 0},
        ]
        world_path, _v3, report, _plan = _run_case(tmp, rows)
        assert report["fragments_archived"] == 0, report
        assert report["fragments_already_archived"] == 1, report   # 章片早已归档：只补血缘
        assert report["out_setting_archived"] == 1, report         # 设定早已归档：repo 不让改标签
        assert report["settings_relabeled"] == 0, report
        assert report["migration_rows_updated"] == 1, report
        # 只新建 work + 1 chapter；归档条目不产生审计（没有状态变化）
        assert report["audit_rows"] == 2, report
        assert report["chapters_created"] == 1, report
        assert report["problems"] == [], report["problems"]
        conn = db.connect(world_path, readonly=True)
        try:
            versions = [int(r[0]) for r in conn.execute(
                "SELECT version FROM objects o JOIN entities e ON e.object_id = o.id"
                " WHERE e.entity_type = ? ORDER BY o.id", (tool.CATEGORY,),
            ).fetchall()]
            assert versions == [2, 2], versions  # 归档后再没被改过
            notes = [r[0] for r in conn.execute("SELECT note FROM migration_map ORDER BY source_pk").fetchall()]
            assert all("enabled_0_archived" in note for note in notes), notes
            assert [tool.MERGE_MARK in note for note in notes] == [False, True], notes
            assert all(tool.RELABEL_MARK not in note for note in notes), notes
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 真库副本


_REAL = {}


def _real_paths():
    """真库副本（只复制一次，本进程内复用）；真库/v3 都不写。"""
    if _REAL:
        return _REAL["world"], _REAL["v3"]
    world = ROOT / "data" / "world.db"
    v3 = ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"
    if not world.is_file() or not v3.is_file():
        return None, None
    tmp = _mkdtemp("wxbot-w9-real-")
    copy = tmp / "world.db"
    shutil.copy2(world, copy)
    _REAL["world"], _REAL["v3"] = copy, v3
    return copy, v3


@manual_real_data_smoke
def test_real_db_copy_dry_run_then_apply_then_idempotent():
    world_copy, v3 = _real_paths()
    if world_copy is None:
        raise unittest.SkipTest("真库或 v3 不在本机，跳过真库副本用例")
    before = _snapshot(world_copy)
    dry, plan = tool.run(world_path=world_copy, v3_path=v3, dry_run=True)
    assert dry["total_changes"] == 0, dry
    assert _snapshot(world_copy) == before, "dry-run 不许改一个字节"
    assert dry["source_rows"] == 287, dry["source_rows"]
    assert dry["chapter_rows"] == 123 and dry["setting_rows"] == 164, dry
    assert dry["other_rows"] == 0, dry["others"][:5]
    assert len(dry["chapter_numbers"]) == 39, dry["chapter_numbers"]
    assert 29 not in dry["chapter_numbers"], "第 29 章在 v3 里就没有，工具不许编一章出来"
    assert plan.work_title == tool.CATEGORY, plan.work_title
    assert plan.book["pending_owner"] is False, plan.book
    # 设定改为原地改标签后：只有 123 条章片被归档，59 条设定改标签，105 条设定早已归档改不动
    # 真库可能已经跑过这轮迁移（fragments_archived=0 而 already=123）。两种状态都接受：
    # 断言的是「123 条章片全部归了档、164 条设定各有归宿」，而不是「一定是本次归的」。
    already = dry["chapters_reused"] == 39 and dry["fragments_archived"] == 0
    assert (dry["fragments_archived"] + dry["fragments_already_archived"]
            + dry["out_chapter_prev"]) == 123, dry
    assert (dry["settings_relabeled"] + dry["settings_already_labeled"]
            + dry["out_relabel_prev"] + dry["out_setting_archived"]) == 164, dry

    applied, plan2 = tool.run(world_path=world_copy, v3_path=v3)
    assert applied["problems"] == [], applied["problems"]
    if already:
        assert dry["total_changes"] == 0, "真库已跑过这轮迁移，dry-run 必须是 0 变更"
        assert applied["total_changes"] == 0, applied
    else:
        assert dry["fragments_archived"] == 123 and dry["fragments_already_archived"] == 0, dry
        assert dry["settings_relabeled"] == 59, dry
        assert dry["out_setting_archived"] == 105, dry
        assert dry["migration_rows_updated"] == 123 + 59, dry
        assert applied["chapters_created"] == 39, applied
        assert applied["settings_relabeled"] == 59, applied
        assert applied["fragments_archived"] == 123, applied
        assert applied["migration_rows_updated"] == 123 + 59, applied
        assert applied["audit_rows"] == 1 + 39 + 59 + 123, applied
        assert applied["total_changes"] == (1 + 39) + 123 + 59 + (123 + 59), applied

    conn = db.connect(world_copy, readonly=True)
    try:
        # 只数这部作品名下的章节（真库里还有 w9_works 给群友作品切的 91 章）
        chapters = conn.execute(
            "SELECT COUNT(*) FROM chapters WHERE work_object_id = ?", (int(dry["work_object_id"]),)
        ).fetchone()[0]
        assert int(chapters) == 39, chapters
        settings = conn.execute(
            "SELECT COUNT(*) FROM entities e JOIN objects o ON o.id = e.object_id"
            " WHERE e.entity_type = ? AND e.domain = ? AND o.status = 'active'",
            (tool.ENTITY_TYPE_SETTING, tool.DOMAIN),
        ).fetchone()[0]
        assert int(settings) == 59, settings
        # 注意：note 里现在还会带 w9_rescope 追加的「→ scope2」，所以这几个计数必须
        # 先按 category 圈定本批 287 行，再匹配标记——否则会把 882 条搬家行也算进来。
        scope_of = " AND note LIKE '%category:" + tool.CATEGORY + "%'"
        # 必须用「→ chapter:」而不是「→ 」：搬家会在 note 里追加「→ scope2」，
        # 用通用箭头会把 59 条改标签行也算成章片（实测 182）。
        merged = conn.execute(
            "SELECT COUNT(*) FROM migration_map WHERE note LIKE '%' || ? || '%'" + scope_of,
            (tool.MERGED_CHAPTER_MARK,),
        ).fetchone()[0]
        relabeled = conn.execute(
            "SELECT COUNT(*) FROM migration_map WHERE note LIKE '%' || ? || '%'" + scope_of,
            (tool.RELABEL_MARK,),
        ).fetchone()[0]
        assert int(merged) == 123, merged
        assert int(relabeled) == 59, relabeled
        # 287 = 123 章片 + 59 改标签 + 105 早先已归档（不留悬空行）
        unknown = conn.execute(
            "SELECT COUNT(*) FROM migration_map WHERE note LIKE ?"
            " AND note NOT LIKE '%' || ? || '%' AND note NOT LIKE '%' || ? || '%'",
            ("%category:" + tool.CATEGORY + "%", tool.MERGED_CHAPTER_MARK, tool.RELABEL_MARK),
        ).fetchone()[0]
        assert int(unknown) == 105, unknown
        # 原来那 164 个碎片对象一个都没被物理删掉：228 条 archived（123 章片 + 105 旧设定）+ 59 条改成 setting
        archived_fragments = conn.execute(
            "SELECT COUNT(*) FROM entities e JOIN objects o ON o.id = e.object_id"
            " WHERE e.entity_type = ? AND o.status = 'archived'", (tool.CATEGORY,),
        ).fetchone()[0]
        assert int(archived_fragments) == 123 + 105, archived_fragments
        active_fragments = conn.execute(
            "SELECT COUNT(*) FROM entities e JOIN objects o ON o.id = e.object_id"
            " WHERE e.entity_type = ? AND o.status = 'active'", (tool.CATEGORY,),
        ).fetchone()[0]
        assert int(active_fragments) == 0, active_fragments
        # 「片段」实体归零（active 计数），这是 knowledge-taxonomy §6 步 1 的可验证结果
        fragments_left = conn.execute(
            "SELECT COUNT(*) FROM entities e JOIN objects o ON o.id = e.object_id"
            " WHERE o.status = 'active' AND e.canonical_name LIKE '%片段%'"
        ).fetchone()[0]
        assert int(fragments_left) == 0, fragments_left
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        assert fk == [], fk
    finally:
        conn.close()

    again, _plan3 = tool.run(world_path=world_copy, v3_path=v3)
    assert again["total_changes"] == 0, again
    assert again["chapters_reused"] == 39, again
    assert again["out_chapter_prev"] == 123 and again["out_relabel_prev"] == 59, again
    assert again["problems"] == [], again["problems"]


def test_sample_lines_are_even_and_readable():
    """--sample 10 要给出 5 条章片 + 5 条设定，且每条都能一眼看出判定理由与正文。"""
    tmp = _mkdtemp()
    try:
        rows = _standard_rows()
        world_path = _make_world(tmp, rows)
        v3_path = _make_v3(tmp, rows)
        _report, plan = tool.run(world_path=world_path, v3_path=v3_path, dry_run=True)
        lines = tool.sample_lines(plan, 10)
        assert len(lines) == len(plan.rows) == 7, lines   # 只有 7 行，最多抽 7 条
        kinds = [line.split("｜")[1].split("（")[0] for line in lines]
        assert kinds.count(tool.KIND_CHAPTER) == 3, kinds
        assert kinds.count(tool.KIND_SETTING) == 3, kinds
        assert kinds.count(tool.KIND_OTHER) == 1, kinds
        for line in lines:
            assert line.startswith("  对象 #"), line
            assert "正文：" in line, line
            assert "→" in line, line   # 一句话理由里有箭头，能看出往哪落
        assert tool.sample_lines(plan, 0) == []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 运行器


def main():
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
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
    print("\n" + str(passed) + " passed, " + str(failed) + " failed, " + str(skipped) + " skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
