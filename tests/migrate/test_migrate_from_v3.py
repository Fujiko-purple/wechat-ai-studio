"""tests.migrate · tools/migrate_from_v3.py 的迁移语义测试。

覆盖母文档 §17.2 的七条迁移原则与 §2.8 的 migration_map 口径：
- category 映射表逐类正确（五类 meme / 作品 / 成员 / 四类 entity / 四类 needs_review）
- enabled=0 → 建对象后软归档，migration_map.status=archived
- 可重复执行：第二次不建对象、消息 inserted=0、member 全复用、account/account_groups 不重复插入
- dry-run 一行都不写
- 未知 category 落 needs_review 而不是崩
- source_hash 稳定且能区分字段边界
另含影子跑的前置条件：账号作用域 + account_groups 打通 context.grounding.resolve_scopes。

v3 侧不读真库：每个用例在临时目录里造一个 v3 结构的假库，并通过与生产相同的
V3MessageSource（mode=ro）打开；真库只留一条缺省隔离、仅手工显式授权的只读冒烟。

可直接运行：python tests/migrate/test_migrate_from_v3.py
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import sys
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import manual_real_data_smoke, scratch_dir  # noqa: E402
import migrate_from_v3 as mig  # noqa: E402
from wxbot_studio.context import grounding  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

#: 固定时钟：报告与 migrated_at 必须是可复现的字面量，不能带真实时间。
FIXED_ISO = "2026-12-10T00:00:00Z"
FIXED_MS = 1_800_000_000_000

#: 假 v3 库的 DDL：与真库逐列同构（列顺序即 v3 的物理顺序，map_v3_row 依赖它）。
V3_DDL = """
CREATE TABLE messages (
    group_id   TEXT    NOT NULL,
    uid        TEXT    NOT NULL,
    ts         INTEGER NOT NULL DEFAULT 0,
    sender     TEXT    NOT NULL DEFAULT '',
    speaker    TEXT    NOT NULL DEFAULT '',
    content    TEXT    NOT NULL DEFAULT '',
    is_own     INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0,
    request_id TEXT    NOT NULL DEFAULT '',
    UNIQUE (group_id, uid)
);
CREATE TABLE knowledge (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   TEXT NOT NULL DEFAULT '',
    category   TEXT NOT NULL,
    title      TEXT NOT NULL,
    content    TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT 'manual',
    enabled    INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(group_id, category, title)
);
"""

G1 = "111@chatroom"
G2 = "222@chatroom"


def fixed_now_iso():
    """注入固定时钟：报告里的时间戳可复现。"""
    return FIXED_ISO


def fixed_now_ms():
    return FIXED_MS


# ---------------------------------------------------------------- 造库工具


def make_v3(messages=(), knowledge=()):
    """在临时目录造一个 v3 结构的假库，返回路径（写完即关闭写连接）。"""
    folder = scratch_dir(prefix="wxbot-v3-fake-")
    path = folder / "bot.db"
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(V3_DDL)
        for item in messages:
            conn.execute(
                "INSERT INTO messages(group_id, uid, ts, sender, speaker, content, is_own,"
                " created_at, request_id) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item["group_id"], item["uid"], item["ts"], item.get("sender", ""),
                    item.get("speaker", ""), item.get("content", ""), item.get("is_own", 0),
                    item.get("created_at", item["ts"]), item.get("request_id", ""),
                ),
            )
        for item in knowledge:
            conn.execute(
                "INSERT INTO knowledge(group_id, category, title, content, tags, source,"
                " enabled, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item.get("group_id", ""), item["category"], item.get("title", ""),
                    item.get("content", ""), item.get("tags", ""), item.get("source", "manual"),
                    item.get("enabled", 1), item.get("created_at", 1790000000),
                    item.get("updated_at", 1790000000),
                ),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def default_messages():
    """4 条消息：2 个群、3 个 sender（含机器人自己）。"""
    return [
        {"group_id": G1, "uid": "m:" + G1 + ":1790000001:wxid_a:aaaa1111", "ts": 1790000001,
         "sender": "wxid_a", "speaker": "甲", "content": "今天打什么", "is_own": 0},
        {"group_id": G1, "uid": "m:" + G1 + ":1790000002:wxid_a:bbbb2222", "ts": 1790000002,
         "sender": "wxid_a", "speaker": "甲", "content": "还是排位", "is_own": 0},
        {"group_id": G1, "uid": "bot:" + G1 + ":1790000003123", "ts": 1790000003,
         "sender": "wxid_bot", "speaker": "示例助手", "content": "排位吧", "is_own": 1},
        {"group_id": G2, "uid": "m:" + G2 + ":1790000005:wxid_b:cccc3333", "ts": 1790000005,
         "sender": "wxid_b", "speaker": "乙", "content": "看比赛", "is_own": 0},
    ]


def default_knowledge():
    """覆盖 15 个真实 category + 未知类 + 空标题 + 全空 + 停用 + 带群标记。"""
    rows = [
        {"category": "群里的梗", "title": "野生", "content": "谐音野生的意思"},
        {"category": "抽象文化", "title": "抽象话", "content": "反讽式表达"},
        {"category": "游戏黑话", "title": "开团", "content": "组队开一局"},
        {"category": "玩法", "title": "车轮战", "content": "轮流上场"},
        {"category": "其他游戏", "title": "斗地主", "content": "三个人玩"},
        {"category": "群友作品", "title": "《云帆录》", "content": "群友写的长文"},
        {"category": "群成员", "title": "成员乙", "content": "群里的活跃成员"},
        {"category": "王者英雄", "title": "苏晚", "content": "射手位"},
        {"category": "番剧", "title": "《云帆纪》", "content": "群里一起追的番"},
        {"category": "KPL资料", "title": "KPL 春季赛", "content": "赛程与战队"},
        {"category": "示例作品05", "title": "云帆旧事", "content": "当年群里的往事"},
        {"category": "群成员动态", "title": "甲换工作了", "content": "去了新公司"},
        {"category": "大事记", "title": "群成立三年", "content": "2023 年建群"},
        {"category": "话题", "title": "为什么叫骡子", "content": "起外号的由来"},
        {"category": "群友补充", "title": "补一条", "content": "零星补充"},
        {"category": "未来才有的类", "title": "未知类条目", "content": "映射表里没有它"},
        {"category": "群里的梗", "title": "", "content": "只有正文没有标题"},
        {"category": "话题", "title": "", "content": ""},
        {"category": "群友作品", "title": "停用的作品", "content": "作者要求下架", "enabled": 0},
        {"category": "群里的梗", "title": "群内梗", "content": "只在这个群用", "group_id": G2},
    ]
    return rows


def fresh_world():
    """临时目录里建一个干净的 world.db（含 Global Scope），返回 (conn, global_scope_id)。"""
    folder = scratch_dir(prefix="wxbot-world-test-")
    conn = db.connect(folder / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    return conn, gid


def run_migrate(v3_path, world, **kwargs):
    """用真实 V3MessageSource 打开假 v3 库，跑一次迁移，返回报告。"""
    source = mig.V3MessageSource(v3_path)
    try:
        kwargs.setdefault("progress", None)
        kwargs.setdefault("now_iso", fixed_now_iso)
        kwargs.setdefault("now_ms", fixed_now_ms)
        kwargs.setdefault("report_dir", None)
        return mig.migrate(source, world, **kwargs)
    finally:
        source.close()


def count(conn, table):
    return int(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])


def all_rows(conn):
    """所有表行数快照（dry-run 用：一行都不能变）。"""
    return {name: count(conn, name) for name in schema_world.TABLES}


def objects_by_type(conn):
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT object_type, status, COUNT(*) FROM objects GROUP BY object_type, status"
            " ORDER BY object_type, status"
        ).fetchall()
    ]


def mapping(conn, pk):
    row = conn.execute(
        "SELECT target_type, target_id, source_hash, status, note, migrated_at"
        " FROM migration_map WHERE source_system = ? AND source_table = ? AND source_pk = ?",
        (mig.SOURCE_SYSTEM, mig.SOURCE_TABLE_KNOWLEDGE, str(pk)),
    ).fetchone()
    return None if row is None else dict(row)


# ---------------------------------------------------------------- 纯函数：映射表


def test_mapping_table_covers_every_v3_category():
    """15 个真实 category 全在写死的映射表里，且分流到预期的目标类型。"""
    expected = {
        "群里的梗": "meme", "抽象文化": "meme", "游戏黑话": "meme",
        "玩法": "meme", "其他游戏": "meme",
        "群友作品": "work",
        "群成员": "member",
        "王者英雄": "entity", "番剧": "entity", "KPL资料": "entity", "示例作品05": "entity",
    }
    review = {"群成员动态", "大事记", "话题", "群友补充"}
    assert set(mig.CATEGORY_TARGET) == set(expected), set(mig.CATEGORY_TARGET) ^ set(expected)
    assert set(mig.NEEDS_REVIEW_CATEGORIES) == review
    assert not (set(mig.CATEGORY_TARGET) & set(mig.NEEDS_REVIEW_CATEGORIES)), "两类不能重叠"
    for category, target in expected.items():
        plan = mig.plan_knowledge_row(
            {"id": 1, "category": category, "title": "T", "content": "C", "enabled": 1})
        assert plan.target_type == target, (category, plan.target_type)
        assert plan.status == mig.STATUS_MAPPED, (category, plan.status)
    for category in review:
        plan = mig.plan_knowledge_row(
            {"id": 2, "category": category, "title": "T", "content": "C", "enabled": 1})
        assert plan.target_type == mig.TARGET_NONE, category
        assert plan.status == mig.STATUS_NEEDS_REVIEW, category


def test_plan_field_mapping_per_target_type():
    """字段口径：meme/term+meaning+domain、work/work_type=other、member、entity。"""
    meme = mig.plan_knowledge_row({"id": 1, "category": "群里的梗", "title": "野生", "content": "谐音"})
    assert meme.fields == {"term": "野生", "meaning": "谐音", "domain": "群里的梗"}, meme.fields
    work = mig.plan_knowledge_row({"id": 2, "category": "群友作品", "title": "长文", "content": "正文"})
    assert work.fields == {"title": "长文", "work_type": "other", "overview": "正文"}, work.fields
    member = mig.plan_knowledge_row({"id": 3, "category": "群成员", "title": "成员乙", "content": "活跃"})
    assert member.fields == {"display_name": "成员乙", "profile_summary": "活跃"}, member.fields
    entity = mig.plan_knowledge_row({"id": 4, "category": "王者英雄", "title": "苏晚", "content": "射手"})
    assert entity.fields == {
        "canonical_name": "苏晚", "entity_type": "王者英雄", "summary": "射手", "domain": "王者英雄",
    }, entity.fields


def test_unknown_category_is_needs_review_not_crash():
    """未知 category 不崩、不猜类型，落 needs_review 且 note 带稳定前缀。"""
    plan = mig.plan_knowledge_row(
        {"id": 9, "category": "未来才有的类", "title": "X", "content": "Y", "enabled": 1})
    assert plan.status == mig.STATUS_NEEDS_REVIEW
    assert plan.target_type == mig.TARGET_NONE
    assert plan.note.startswith("unknown_category:"), plan.note
    # 空 category 是「无法判定去向」，不是「未知类别」
    blank = mig.plan_knowledge_row({"id": 10, "category": "  ", "title": "X", "content": "Y"})
    assert blank.status == mig.STATUS_SKIPPED and blank.note.startswith("unmappable:")


def test_plan_source_missing_and_empty_title():
    """全空行 → source_missing；有正文没标题 → unmappable；两者都不建对象。"""
    empty = mig.plan_knowledge_row({"id": 11, "category": "话题", "title": "", "content": " "})
    assert empty.status == mig.STATUS_SKIPPED and empty.note.startswith("source_missing:")
    no_title = mig.plan_knowledge_row(
        {"id": 12, "category": "群里的梗", "title": "", "content": "有正文"})
    assert no_title.status == mig.STATUS_SKIPPED and no_title.note.startswith("unmappable:")
    assert no_title.target_type == mig.TARGET_NONE


def test_plan_member_forced_to_global_and_group_row_to_group():
    """member 必须 Global（复合外键固定）；带群标记的非 member 落该群 scope。"""
    member = mig.plan_knowledge_row({
        "id": 1, "category": "群成员", "title": "甲", "content": "简介", "group_id": G1})
    assert member.scope_kind == "global", "member 的 scope 只能是 global"
    assert "member_scope_forced_global" in member.note, member.note
    meme = mig.plan_knowledge_row({
        "id": 2, "category": "群里的梗", "title": "梗", "content": "义", "group_id": G1})
    assert meme.scope_kind == "group" and meme.group_wx_id == G1
    plain = mig.plan_knowledge_row({
        "id": 3, "category": "群里的梗", "title": "梗", "content": "义"})
    assert plain.scope_kind == "global", "没有群标记的知识落 Global"


def test_plan_enabled_zero_marks_archive():
    """enabled=0 → status=archived 且 archive=True（建完立刻软归档）。"""
    plan = mig.plan_knowledge_row({
        "id": 5, "category": "群友作品", "title": "停用", "content": "下架", "enabled": 0})
    assert plan.status == mig.STATUS_ARCHIVED, plan.status
    assert plan.archive is True
    assert "enabled_0_archived" in plan.note, plan.note
    plan_on = mig.plan_knowledge_row({
        "id": 6, "category": "群友作品", "title": "在用", "content": "可用", "enabled": 1})
    assert plan_on.status == mig.STATUS_MAPPED and plan_on.archive is False


def test_source_hash_is_stable_and_field_boundary_aware():
    """source_hash 稳定、可区分字段边界，且只由 title+content 决定。"""
    a = mig.source_hash("野生", "谐音野生的意思")
    b = mig.source_hash("野生", "谐音野生的意思")
    assert a == b and len(a) == 64, (a, len(a))
    assert int(a, 16) >= 0, "必须是合法的 sha256 十六进制串"
    assert a != mig.source_hash("野生", "别的正文")
    assert a != mig.source_hash("别的标题", "谐音野生的意思")
    # 字段边界：直接拼接会撞成同一个哈希，数组序列化不会
    assert mig.source_hash("a", "bc") != mig.source_hash("ab", "c")
    # 与手工复算一致（防止悄悄改序列化参数）
    manual = hashlib.sha256(
        json.dumps(["a", "bc"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert mig.source_hash("a", "bc") == manual


# ---------------------------------------------------------------- 集成：作用域与身份


def test_group_and_account_scopes_created_and_resolvable():
    """群/账号作用域 + account_groups 打通 context.grounding.resolve_scopes（影子跑前置条件）。"""
    v3 = make_v3(messages=default_messages(), knowledge=default_knowledge())
    world, global_scope_id = fresh_world()
    try:
        report = run_migrate(v3, world)
        assert report["ok"], report["problems"]
        scopes = {
            str(r[0]): (str(r[1]), int(r[2]))
            for r in world.execute("SELECT scope_key, scope_type, id FROM scopes").fetchall()
        }
        assert scopes[G1][0] == "group" and scopes[G2][0] == "group"
        assert scopes["wxid_example_member03"][0] == "account"
        # scope_key 必须等于业务主键（§9.3-4 巡检口径）
        groups = {
            str(r[0]): int(r[1])
            for r in world.execute("SELECT wx_group_id, scope_id FROM groups").fetchall()
        }
        assert set(groups) == {G1, G2}, groups
        account = world.execute(
            "SELECT scope_id, subject_wxid, display_name, enabled FROM accounts").fetchone()
        assert tuple(account)[1:] == ("wxid_example_member03", "示例助手", 1), tuple(account)
        assert report["identity"]["account"]["created"] is True
        assert report["identity"]["account_groups"]["created"] == 2
        # 真正的验收：L0 的作用域解析必须放行
        for gid, scope_id in groups.items():
            resolved = grounding.resolve_scopes(
                world, account_scope_id=int(account[0]), group_scope_id=scope_id)
            assert resolved.allowed, (gid, resolved.code, resolved.message)
            assert resolved.code == "ok"
            assert resolved.scope_set.readable_ids() == frozenset({
                global_scope_id, int(account[0]), scope_id})
    finally:
        world.close()


def test_members_use_most_frequent_speaker_and_group_nickname():
    """Member 建在 Global，display_name 取最常见 speaker；group_members 带群昵称。"""
    v3 = make_v3(messages=default_messages(), knowledge=())
    world, global_scope_id = fresh_world()
    try:
        report = run_migrate(v3, world, skip_knowledge=True)
        assert report["identity"]["members_created"] == 3, report["identity"]
        assert report["identity"]["senders"] == 3
        rows = [
            tuple(r) for r in world.execute(
                "SELECT m.wxid, m.display_name, m.scope_id FROM members m ORDER BY m.wxid").fetchall()
        ]
        assert rows == [
            ("wxid_a", "甲", global_scope_id),
            ("wxid_b", "乙", global_scope_id),
            ("wxid_bot", "示例助手", global_scope_id),
        ], rows
        members = [tuple(r) for r in world.execute(
            "SELECT group_scope_id, member_object_id, group_nickname, active FROM group_members"
            " ORDER BY group_scope_id, member_object_id").fetchall()]
        # 甲 与 示例助手 只在 G1 出现，乙只在 G2 -> 3 行视图
        assert len(members) == 3, members
        assert all(int(r[3]) == 1 for r in members)
        nicknames = {str(r[2]) for r in members}
        assert nicknames == {"甲", "乙", "示例助手"}, nicknames
        assert report["identity"]["group_members"]["created"] == 3
    finally:
        world.close()


# ---------------------------------------------------------------- 集成：知识 → 对象


def test_every_mapped_category_creates_expected_object_and_mapping():
    """11 个映射类逐类落成正确的对象与子表字段，且 migration_map 记 mapped。"""
    v3 = make_v3(messages=default_messages(), knowledge=default_knowledge())
    world, _ = fresh_world()
    try:
        report = run_migrate(v3, world)
        knowledge = report["knowledge"]
        assert knowledge["failed"] == 0, knowledge["details"]["failed"]
        assert knowledge["consistency"]["ok"], knowledge["consistency"]
        types = dict(
            (str(r[0]), int(r[1])) for r in world.execute(
                "SELECT object_type, COUNT(*) FROM objects GROUP BY object_type").fetchall()
        )
        # meme: 群里的梗 2（"野生" + 带群标记那条；空标题那条按 unmappable 跳过）
        #       + 抽象文化 1 + 游戏黑话 1 + 玩法 1 + 其他游戏 1
        assert types.get("meme") == 6, types
        # work: 群友作品 2（一条停用）
        assert types.get("work") == 2, types
        # member: 群成员知识 1 + 3 个来自 v3 sender 的 Member（身份块总会建，与知识无关）
        assert types.get("member") == 4, types
        # entity: 王者英雄/番剧/KPL资料/示例作品05 各 1
        assert types.get("entity") == 4, types
        meme = world.execute(
            "SELECT term, meaning, domain FROM memes WHERE term = ?", ("野生",),).fetchone()
        assert tuple(meme) == ("野生", "谐音野生的意思", "群里的梗"), tuple(meme)
        work = world.execute(
            "SELECT title, work_type, overview FROM works WHERE title = ?", ("《云帆录》",),).fetchone()
        assert tuple(work) == ("《云帆录》", "other", "群友写的长文"), tuple(work)
        entity = world.execute(
            "SELECT canonical_name, entity_type, summary, domain FROM entities"
            " WHERE canonical_name = ?", ("苏晚",),).fetchone()
        assert tuple(entity) == ("苏晚", "王者英雄", "射手位", "王者英雄"), tuple(entity)
        member = world.execute(
            "SELECT display_name, profile_summary, scope_id FROM members WHERE display_name = ?",
            ("成员乙",),).fetchone()
        assert tuple(member)[0:2] == ("成员乙", "群里的活跃成员"), tuple(member)
        # none = 4 类 needs_review + 1 条未知类 + 2 条 skipped（全空 / 无标题）
        assert report["knowledge"]["by_target_type"]["none"] == 7, report["knowledge"]["by_target_type"]
    finally:
        world.close()


def test_needs_review_categories_create_no_object():
    """四类模糊条目只登记去向，不建任何对象（§17.2-3）。"""
    v3 = make_v3(
        messages=default_messages(),
        knowledge=[
            {"category": "群成员动态", "title": "甲换工作", "content": "去了新公司"},
            {"category": "大事记", "title": "建群三年", "content": "2023 年建群"},
            {"category": "话题", "title": "骡子的由来", "content": "起外号"},
            {"category": "群友补充", "title": "补一条", "content": "零星"},
        ],
    )
    world, _ = fresh_world()
    try:
        report = run_migrate(v3, world, skip_messages=True)
        # 身份块与知识无关：--skip-messages 不跳过 sender→Member（影子跑 L0 需要它），
        # 所以这里只断言「知识那一侧一个对象都没建」。
        known_types = world.execute(
            "SELECT COUNT(*) FROM objects WHERE object_type IN ('meme', 'work', 'entity',"
            " 'chapter', 'episode')"
        ).fetchone()[0]
        assert int(known_types) == 0, "四类不得建对象"
        assert report["knowledge"]["needs_review"] == 4
        assert report["knowledge"]["mapped"] == 0
        rows = [tuple(r) for r in world.execute(
            "SELECT status, target_type, note FROM migration_map ORDER BY source_pk").fetchall()]
        assert len(rows) == 4
        for status, target_type, note in rows:
            assert (status, target_type) == ("needs_review", "none"), (status, target_type)
            assert note.startswith("manual_review:"), note
    finally:
        world.close()


def test_unknown_category_row_is_registered_not_mapped():
    """未知 category 在集成路径上也只登记 needs_review，绝不建对象。"""
    v3 = make_v3(messages=(), knowledge=[
        {"category": "未来才有的类", "title": "X", "content": "Y"},
    ])
    world, _ = fresh_world()
    try:
        report = run_migrate(v3, world, skip_messages=True)
        assert report["ok"], report["problems"]
        assert count(world, "objects") == 0
        assert report["knowledge"]["unknown_category"] == 1
        assert report["knowledge"]["needs_review"] == 1
        row = world.execute("SELECT status, note FROM migration_map").fetchone()
        assert str(row[0]) == "needs_review"
        assert str(row[1]).startswith("unknown_category:未来才有的类"), str(row[1])
    finally:
        world.close()


def test_enabled_zero_creates_then_archives():
    """enabled=0：对象照建但立即软归档，migration_map 记 archived，且不物理删除。"""
    v3 = make_v3(messages=(), knowledge=[
        {"category": "群友作品", "title": "停用作品", "content": "作者下架", "enabled": 0},
    ])
    world, _ = fresh_world()
    try:
        report = run_migrate(v3, world, skip_messages=True)
        assert report["knowledge"]["archived"] == 1, report["knowledge"]
        object_row = world.execute("SELECT id, status, version FROM objects").fetchone()
        assert str(object_row[1]) == "archived", tuple(object_row)
        assert int(object_row[2]) == 2, "archive_object 必须 version+1"
        assert count(world, "works") == 1, "软归档不删子表行"
        row = mapping(world, 1)
        assert row["status"] == "archived", row
        assert row["target_id"] == str(object_row[0])
        events = [tuple(r) for r in world.execute(
            "SELECT event_type, aggregate_version FROM outbox_events ORDER BY seq").fetchall()]
        assert events == [("upsert", 1), ("archive", 2)], events
    finally:
        world.close()


def test_source_missing_and_unmappable_rows_are_skipped_with_mapping():
    """全空/无标题的行落 skipped，但仍写一行 migration_map 说明「看过且不落」。"""
    v3 = make_v3(messages=(), knowledge=[
        {"category": "话题", "title": "", "content": ""},
        {"category": "群里的梗", "title": "", "content": "有正文没标题"},
    ])
    world, _ = fresh_world()
    try:
        report = run_migrate(v3, world, skip_messages=True)
        assert report["knowledge"]["source_missing"] == 1, report["knowledge"]
        assert report["knowledge"]["unmappable"] == 1, report["knowledge"]
        assert report["knowledge"]["skipped"] == 2
        assert count(world, "objects") == 0
        notes = [str(r[0]) for r in world.execute(
            "SELECT note FROM migration_map ORDER BY source_pk").fetchall()]
        assert notes[0].startswith("source_missing:"), notes
        assert notes[1].startswith("unmappable:empty_title"), notes
    finally:
        world.close()


# ---------------------------------------------------------------- 幂等


def test_second_run_creates_no_new_object():
    """第二次跑：不重复建对象、不重复插入 scope/账号/成员，知识全是 duplicate。"""
    v3 = make_v3(messages=default_messages(), knowledge=default_knowledge())
    world, _ = fresh_world()
    try:
        first = run_migrate(v3, world)
        assert first["ok"], first["problems"]
        objects_before = count(world, "objects")
        mapping_before = count(world, "migration_map")
        scopes_before = count(world, "scopes")
        members_before = count(world, "members")
        group_members_before = count(world, "group_members")
        second = run_migrate(v3, world)
        assert second["ok"], second["problems"]
        assert count(world, "objects") == objects_before, "第二次不得新建对象"
        assert count(world, "migration_map") == mapping_before
        assert count(world, "scopes") == scopes_before
        assert count(world, "members") == members_before
        assert count(world, "group_members") == group_members_before
        knowledge = second["knowledge"]
        assert knowledge["mapped"] == 0 and knowledge["archived"] == 0, knowledge
        assert knowledge["duplicate"] == len(default_knowledge()), knowledge
        assert knowledge["consistency"]["ok"], knowledge["consistency"]
        identity = second["identity"]
        assert identity["members_created"] == 0, identity
        assert identity["members_reused"] == identity["senders"], identity
        assert identity["group_members"]["created"] == 0, identity
        assert identity["group_members"]["existing"] == group_members_before, identity
        assert identity["account"]["created"] is False, identity
        assert identity["account_groups"]["created"] == 0, identity
        assert second["scopes"]["groups_created"] == 0, second["scopes"]
        assert second["scopes"]["groups_existing"] == 2
    finally:
        world.close()


def test_second_run_messages_inserted_zero():
    """消息批迁移第二次 inserted=0、duplicate=全部（幂等靠 msg_uid）。"""
    v3 = make_v3(messages=default_messages(), knowledge=())
    world, _ = fresh_world()
    try:
        first = run_migrate(v3, world, skip_knowledge=True)
        assert first["messages"]["inserted"] == 4, first["messages"]
        assert count(world, "messages") == 4
        outbox_before = count(world, "outbox_events")
        second = run_migrate(v3, world, skip_knowledge=True)
        assert second["messages"]["inserted"] == 0, second["messages"]
        assert second["messages"]["duplicate"] == 4, second["messages"]
        assert second["messages"]["conflict"] == 0
        assert count(world, "messages") == 4, "不得写出重复消息"
        assert count(world, "outbox_events") == outbox_before, "重复运行不得再发 outbox 事件"
    finally:
        world.close()


def test_failed_mapping_row_is_retried_not_frozen():
    """上一次 status=failed 的行允许重试（否则一行坏数据会被永久冻结）。"""
    v3 = make_v3(messages=(), knowledge=[
        {"category": "群里的梗", "title": "野生", "content": "谐音"},
    ])
    world, _ = fresh_world()
    try:
        world.execute(
            "INSERT INTO migration_map(source_system, source_table, source_pk, target_type,"
            " target_id, source_hash, status, note, migrated_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mig.SOURCE_SYSTEM, mig.SOURCE_TABLE_KNOWLEDGE, "1", "meme", None, "",
             "failed", "failed: 上次炸了", FIXED_ISO),
        )
        report = run_migrate(v3, world, skip_messages=True)
        assert report["knowledge"]["retried"] == 1, report["knowledge"]
        assert report["knowledge"]["mapped"] == 1, report["knowledge"]
        row = mapping(world, 1)
        assert row["status"] == "mapped", row
        assert row["target_id"] is not None
        assert count(world, "objects") == 1
        # 重试后状态变为 mapped，第三次跑就是 duplicate，不再重试
        third = run_migrate(v3, world, skip_messages=True)
        assert third["knowledge"]["duplicate"] == 1
        assert third["knowledge"]["retried"] == 0
    finally:
        world.close()


# ---------------------------------------------------------------- dry-run


def test_dry_run_writes_no_row():
    """dry-run：所有表行数不变，且报告里给出 would_* 预估。"""
    v3 = make_v3(messages=default_messages(), knowledge=default_knowledge())
    world, _ = fresh_world()
    try:
        before = all_rows(world)
        report = run_migrate(v3, world, dry_run=True)
        after = all_rows(world)
        assert before == after, {k: (before[k], after[k]) for k in before if before[k] != after[k]}
        assert report["dry_run"] is True
        assert report["messages"]["would_insert"] == 4, report["messages"]
        assert report["messages"]["inserted"] == 0
        assert report["knowledge"]["would_write"] == len(default_knowledge())
        assert report["knowledge"]["processed"] == len(default_knowledge())
        assert report["identity"]["members_would_create"] == 3, report["identity"]
        assert report["identity"]["members_created"] == 0
        assert report["scopes"]["groups_created"] == 2
        assert report["identity"]["account"]["created"] is True
    finally:
        world.close()


def test_dry_run_then_real_run_is_consistent():
    """先 dry-run 再真跑：dry-run 的预估与真跑结果对齐（不会因 dry-run 改变后续）。"""
    v3 = make_v3(messages=default_messages(), knowledge=default_knowledge())
    world, _ = fresh_world()
    try:
        dry = run_migrate(v3, world, dry_run=True)
        real = run_migrate(v3, world)
        assert dry["messages"]["would_insert"] == real["messages"]["inserted"]
        assert dry["knowledge"]["mapped"] == real["knowledge"]["mapped"]
        assert dry["knowledge"]["needs_review"] == real["knowledge"]["needs_review"]
        assert dry["knowledge"]["archived"] == real["knowledge"]["archived"]
        assert dry["identity"]["members_would_create"] == real["identity"]["members_created"]
    finally:
        world.close()


# ---------------------------------------------------------------- 报告与 CLI


def test_report_has_required_fields_and_is_json_serialisable():
    """报告字段齐全（§17.2-4 的九项 + 本轮新增身份块），且能被 json.dumps。"""
    v3 = make_v3(messages=default_messages(), knowledge=default_knowledge())
    world, _ = fresh_world()
    folder = scratch_dir(prefix="wxbot-report-")
    try:
        report = run_migrate(v3, world, report_dir=folder)
        text = json.dumps(report, ensure_ascii=False)
        assert json.loads(text)["report_version"] == 1
        for key in ("report_version", "tool", "dry_run", "started_at", "finished_at",
                    "source", "options", "scopes", "identity", "messages",
                    "knowledge", "integrity", "ok", "problems", "report_path"):
            assert key in report, "报告缺字段：" + key
        knowledge = report["knowledge"]
        for key in ("total", "mapped", "needs_review", "duplicate", "archived",
                    "source_missing", "unmappable", "failed", "skipped",
                    "by_category", "by_status", "by_target_type", "by_scope",
                    "details", "consistency"):
            assert key in knowledge, "知识报告缺字段：" + key
        for key in ("members_created", "members_reused", "account", "account_groups",
                    "group_members", "senders"):
            assert key in report["identity"], "身份报告缺字段：" + key
        assert report["integrity"]["ok"] is True
        assert set(report["integrity"]) == {"ontology", "scope", "ok"}
        # 按 category 分组的明细必须覆盖所有出现过的类别
        categories = {item["category"] for item in default_knowledge()}
        assert categories <= set(knowledge["by_category"]), categories - set(knowledge["by_category"])
        bucket = knowledge["by_category"]["群里的梗"]
        for key in ("total", "mapped", "needs_review", "archived", "skipped", "duplicate", "failed"):
            assert key in bucket, key
        # 报告落盘
        path = Path(report["report_path"])
        assert path.is_file(), report["report_path"]
        assert path.name.startswith("migration-report-") and path.suffix == ".json"
        assert json.loads(path.read_text(encoding="utf-8"))["ok"] is True
    finally:
        world.close()


def test_limit_messages_caps_source_rows():
    """--limit-messages 生效：本轮最多搬 N 条，其余组进 skipped_groups。"""
    v3 = make_v3(messages=default_messages(), knowledge=())
    world, _ = fresh_world()
    try:
        report = run_migrate(v3, world, skip_knowledge=True, limit_messages=2)
        assert report["messages"]["source_rows"] == 2, report["messages"]
        assert report["messages"]["inserted"] == 2
        assert count(world, "messages") == 2
        assert report["options"]["limit_messages"] == 2
    finally:
        world.close()


def test_cli_dry_run_prints_json_and_exits_zero():
    """CLI 参数齐备：--dry-run/--report-dir/--world-db 走通，stdout 是合法 JSON。"""
    v3 = make_v3(messages=default_messages(), knowledge=default_knowledge())
    folder = scratch_dir(prefix="wxbot-cli-")
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = mig.main([
            "--v3-db", str(v3),
            "--world-db", str(folder / "world.db"),
            "--report-dir", str(folder / "reports"),
            "--dry-run",
            "--quiet",
        ])
    assert code == 0, code
    report = json.loads(out.getvalue())
    assert report["dry_run"] is True and report["ok"] is True
    assert (folder / "world.db").is_file()
    assert Path(report["report_path"]).is_file()


def test_cli_rejects_missing_v3_db():
    """v3 库不存在时退出码 2，且不创建 world.db（不假装迁移过）。"""
    folder = scratch_dir(prefix="wxbot-cli-missing-")
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        code = mig.main([
            "--v3-db", str(folder / "nope.db"),
            "--world-db", str(folder / "world.db"),
            "--quiet",
        ])
    assert code == 2, code
    assert not (folder / "world.db").exists(), "v3 不可用时不得建库"


def test_v3_is_opened_read_only_and_untouched():
    """v3 全程只读：mode=ro + query_only=1，且文件字节在迁移前后不变。"""
    v3 = make_v3(messages=default_messages(), knowledge=default_knowledge())
    digest_before = hashlib.sha256(v3.read_bytes()).hexdigest()
    world, _ = fresh_world()
    source = mig.V3MessageSource(v3)
    try:
        assert source.readonly_report["uri_mode"] == "ro"
        assert source.readonly_report["query_only"] == 1
        # 只读探测：必然被拒绝（抛错类型名非空）
        assert source.assert_cannot_write()
        mig.migrate(source, world, progress=None, now_iso=fixed_now_iso,
                    now_ms=fixed_now_ms, report_dir=None)
    finally:
        source.close()
        world.close()
    assert hashlib.sha256(v3.read_bytes()).hexdigest() == digest_before, "v3 被写过"


# ---------------------------------------------------------------- 真库只读冒烟


@manual_real_data_smoke
def test_real_v3_dry_run_smoke():
    """真库只读冒烟：dry-run 跑通、报告自洽、world 一行不写、v3 字节不变。"""
    v3_real = ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"
    if not v3_real.is_file():
        raise unittest.SkipTest("真 v3 库不存在，跳过只读冒烟")
    digest_before = hashlib.sha256(v3_real.read_bytes()).hexdigest()
    world, _ = fresh_world()
    source = mig.V3MessageSource(v3_real)
    try:
        before = all_rows(world)
        report = mig.migrate(source, world, dry_run=True, progress=None,
                             now_iso=fixed_now_iso, now_ms=fixed_now_ms, report_dir=None)
        after = all_rows(world)
        assert before == after, "dry-run 不得写 world.db"
        assert report["knowledge"]["total"] > 0, report["knowledge"]
        assert report["knowledge"]["consistency"]["ok"], report["knowledge"]["consistency"]
        assert report["knowledge"]["unknown_category"] == 0, report["knowledge"]["unknown_category"]
        assert report["knowledge"]["failed"] == 0
        assert report["scopes"]["groups_created"] >= 1
        assert report["identity"]["senders"] >= 1
    finally:
        source.close()
        world.close()
    assert hashlib.sha256(v3_real.read_bytes()).hexdigest() == digest_before


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failed = 0
    skipped = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS " + name)
        except unittest.SkipTest as exc:
            skipped += 1
            print("SKIP " + name + " (" + str(exc) + ")")
        except Exception:
            failed += 1
            print("FAIL " + name)
            traceback.print_exc()
    print("")
    print(str(len(tests) - failed - skipped) + " passed, " + str(failed) + " failed, "
          + str(skipped) + " skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
