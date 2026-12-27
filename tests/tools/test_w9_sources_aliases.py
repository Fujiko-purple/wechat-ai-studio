"""tests.tools · W9-a：补证据链（object_sources）与别名（aliases）。

覆盖：
- 纯函数：出处四元组抽取（含坏日期/缺引号）、归一化（字面反斜杠+n）、别名抽取（标记式 +
  首行「名称：X」式，含「这一行没提对象就不收」的主体校验、纯数字/纯符号/长度过滤）；
- 匹配：唯一命中 / 没命中 / 多条歧义 三类；匹配与 scope 无关（Global 对象也照样能算出 可回溯）；
- 落地：群作用域对象真写（object_sources + aliases + 版本 +1 + outbox + 一条审计）；
  **Global 对象一条都不写**，记 global_needs_sharing_approval（§3.6 发布审批，当前正确行为）；
- 两层统计：可回溯（条）/ 可落地（条）/ 待搬家后重跑（差额）；
- 幂等：连跑两次第二次 0 变更、审计不涨、版本不涨；
- dry-run：total_changes = 0 且库文件字节不变；
- 匹配缓存：--match-cache 存盘 → 模拟「搬家后」（migration_map 指向新群内对象）→ --apply-only 落地到新对象；
- 真库副本上的 dry-run（存在 data/world.db 才跑）：一个字节都不改。

可直接运行：python tests/tools/test_w9_sources_aliases.py
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import traceback
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import manual_real_data_smoke, scratch_dir  # noqa: E402
from wxbot_studio.ontology import repo  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

import w9_sources_aliases as w9a  # noqa: E402

NOW = "2026-12-10T00:00:00Z"
GROUP_SCOPE = 90
GROUP_WXID = "g@chatroom"

#: 一条能抽出四元组的正文（真实数据的形状）。
CONTENT_GENG = (
    "- 含义：谐音骂人话，是野狗的谐音\n"
    "- 出处：2026-09-19 20:22 成员乙：「也够来的」\n"
    "- 出现次数：5 条（已剔除图片路径消息）"
)


# ---------------------------------------------------------------- 夹具


def _world(with_group=True):
    """一个干净的 world.db（真 schema），返回 (conn, path, global_id, group_id)。"""
    tmp = scratch_dir(prefix="wxbot-studio-w9a-")
    path = tmp / "world.db"
    conn = db.connect(path)
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    if with_group:
        conn.execute(
            "INSERT INTO scopes(id, scope_type, scope_key, created_at) VALUES(?, ?, ?, ?)",
            (GROUP_SCOPE, "group", GROUP_WXID, NOW),
        )
        conn.execute(
            "INSERT INTO groups(scope_id, scope_type, wx_group_id, name, enabled, settings_json,"
            " created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (GROUP_SCOPE, "group", GROUP_WXID, "专业杀猪屠宰场", 1, "{}", NOW, NOW),
        )
    return conn, path, gid, GROUP_SCOPE


def _v3(path, rows):
    """造一个最小的 v3 bot.db（只要 knowledge 表的这五列）。"""
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE knowledge(id INTEGER PRIMARY KEY, group_id TEXT DEFAULT '',"
        " category TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL)"
    )
    for pk, category, title, content in rows:
        conn.execute(
            "INSERT INTO knowledge(id, category, title, content) VALUES(?, ?, ?, ?)",
            (pk, category, title, content),
        )
    conn.commit()
    conn.close()
    return db.connect(path, readonly=True)


def _object(conn, object_type, scope_id, fields, source_pk, category, status="mapped", migrate=True):
    """建对象 + 写一行 migration_map（模拟 v3 迁移的产物）。migrate=False 时只建对象。"""
    object_id = repo.create_object(conn, object_type, scope_id, fields)
    if not migrate:
        return object_id
    conn.execute(
        "INSERT INTO migration_map(source_system, source_table, source_pk, target_type, target_id,"
        " source_hash, status, note, migrated_at) VALUES(?, ?, ?, ?, ?, 'h', ?, ?, ?)",
        ("wxbot_v3", "knowledge", str(source_pk), object_type, str(object_id), status,
         "category:" + category, NOW),
    )
    return object_id


def _msg(conn, uid, group_scope_id, sender, content, when):
    """插一条消息；when 是带时区的 datetime。"""
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_name, content, ts_ms, created_at)"
        " VALUES(?, ?, ?, ?, ?, ?)",
        (uid, group_scope_id, sender, content, int(when.timestamp() * 1000), NOW),
    )
    return uid


def _at(year, month, day, hour, minute, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=w9a.LOCAL_TZ)


def _count(conn, sql, params=()):
    return int(conn.execute(sql, params).fetchone()[0])


def _sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# ---------------------------------------------------------------- 纯函数


def test_parse_quote_refs_extracts_four_tuple():
    refs = w9a.parse_quote_refs(CONTENT_GENG)
    assert len(refs) == 1, refs
    ref = refs[0]
    assert ref.speaker == "成员乙", ref
    assert ref.quote == "也够来的", ref
    expected = int(_at(2026, 9, 19, 20, 22).timestamp() * 1000)
    assert ref.ts_ms == expected, (ref.ts_ms, expected)


def test_parse_quote_refs_rejects_bad_input():
    assert w9a.parse_quote_refs("") == []
    assert w9a.parse_quote_refs("没有出处的正文") == []
    # 不存在的日期（2 月 30 日）不成立 → 不猜，作废
    assert w9a.parse_quote_refs("- 出处：2026-02-30 10:00 甲：「乙」") == []
    # 没有闭合引号 → 作废
    assert w9a.parse_quote_refs("- 出处：2026-09-19 20:22 成员乙：也够来的") == []
    # 缺日期 → 作废
    assert w9a.parse_quote_refs("- 出处：20:22 成员乙：「也够来的」") == []


def test_parse_quote_refs_multiple_and_seconds():
    text = (
        "- 出处：2026-09-19 20:22 成员乙：「甲」\n"
        "- 出处：2026-09-20 08:03:30 成员甲：「乙」"
    )
    refs = w9a.parse_quote_refs(text)
    assert [ref.quote for ref in refs] == ["甲", "乙"], refs
    assert refs[1].ts_ms == int(_at(2026, 9, 20, 8, 3, 30).timestamp() * 1000)


def test_normalize_strips_punct_and_literal_backslash_n():
    # 真实数据里有把换行写成两个字面字符的情况（反斜杠 + n），不能留下一个多余的 n
    assert w9a.normalize_for_match("那难绷的情节\\n更难绷了") == "那难绷的情节更难绷了"
    assert w9a.normalize_for_match(" 那难绷的情节 \n 更难绷了") == "那难绷的情节更难绷了"
    assert w9a.normalize_for_match("也够，来的！") == "也够来的"
    assert w9a.normalize_for_match("@诺 你是?") == "诺你是"


def test_is_clean_token():
    assert w9a.is_clean_token("黑闪")
    assert w9a.is_clean_token("KCC")
    assert not w9a.is_clean_token("K")          # 太短
    assert not w9a.is_clean_token("**")         # 纯符号
    assert not w9a.is_clean_token("   ")        # 纯空白
    assert not w9a.is_clean_token("2026")       # 纯数字
    assert not w9a.is_clean_token("黑闪（咒术回战）")  # 带括号注解
    assert not w9a.is_clean_token("一" * 21)    # 超过 20 字


def test_alias_marker_needs_subject_in_same_line():
    # 这一行说的是「对抗路」，不是「五个位置」——不能把别人的别名挂上来
    content = "- 对抗路（俗称边路 / 上路）：单人线，多为战士、坦克"
    assert w9a.extract_aliases(content, "五个位置") == []
    # 同一行提到了对象名 → 收
    assert w9a.extract_aliases(content, "对抗路") == ["边路"]


def test_alias_marker_forms():
    assert w9a.extract_aliases("- 简称/别称：AG、AG超玩会、成都AG；群里叫它「大红」", "AG超玩会") == ["AG"]
    assert w9a.extract_aliases("含义：对手（也叫电脑人）；骂人「人机」＝呆板", "人机") == ["电脑人"]
    # 行首标签行（`- 也叫「X」`）：这一行就是给本对象起别名，不必同行出现对象名
    assert w9a.extract_aliases("- 也叫「**大红**」", "AG超玩会") == ["大红"]
    # 行中插入的「也叫它」：同行没提本对象 → 主体不是它，不收
    assert w9a.extract_aliases("- 群里也叫它「大红」", "AG超玩会") == []
    # 裸词带句式助词（`别名：AG粉丝的俗称`）→ 半句话，不是名字
    assert w9a.extract_aliases("- 别名：AG粉丝的俗称", "大红是谁") == []
    assert w9a.extract_aliases("- 全称：王者荣耀职业联赛（King Pro League，简称 KPL）", "KPL 是什么") == ["KPL"]
    # 纯数字候选（「又称 2026 选秀大会」）不收
    assert w9a.extract_aliases("- 又称 2026 选秀大会暨春季赛抽签仪式", "选秀大会") == []
    # 别名等于自己名字 → 无意义，不收
    assert w9a.extract_aliases("- 简称：AG", "AG") == []


def test_alias_first_line_rule():
    content = "梗名：黑闪\n出处：某话"
    assert w9a.extract_aliases(content, "黑闪（咒术回战）") == ["黑闪"]
    # 首行与对象名完全一致 → 没有次级写法
    assert w9a.extract_aliases(content, "黑闪") == []
    # 首行自带括号注解 → 那是注解不是别名，不收
    assert w9a.extract_aliases("名称：五条悟（角色定番）\n出处：x", "五条悟（咒术回战）") == []


# ---------------------------------------------------------------- 匹配


def _matched_world():
    """一个含「唯一命中 / 没命中 / 歧义」三种情形的 world + v3。"""
    conn, path, gid, group = _world()
    target = _object(conn, "meme", group, {"term": "也够"}, "100", "群里的梗")
    _msg(conn, "m-hit", group, "成员乙", "也够来的", _at(2026, 9, 19, 20, 22, 52))
    _msg(conn, "m-near", group, "成员乙", "你是?", _at(2026, 9, 19, 20, 18))
    _msg(conn, "m-far", group, "成员乙", "也够来的", _at(2026, 9, 19, 21, 30))  # 超出 ±10 分钟

    v3 = _v3(path.parent / "v3.db", [
        (100, "群里的梗", "也够", CONTENT_GENG),
        (101, "群里的梗", "空", "- 含义：没有任何出处行"),
        (102, "群里的梗", "没命中", "- 出处：2026-09-19 20:22 成员乙：「没人说过这句」"),
        (103, "群里的梗", "歧义", "- 出处：2026-09-19 20:22 成员乙：「重复」"),
    ])
    _object(conn, "meme", gid, {"term": "空"}, "101", "群里的梗")
    _object(conn, "meme", group, {"term": "没命中"}, "102", "群里的梗")
    _object(conn, "meme", group, {"term": "歧义"}, "103", "群里的梗")
    _msg(conn, "m-dup-1", group, "成员乙", "重复", _at(2026, 9, 19, 20, 21))
    _msg(conn, "m-dup-2", group, "成员乙", "重复", _at(2026, 9, 19, 20, 25))
    return conn, path, gid, group, v3, target


def test_match_candidates_unique_none_ambiguous():
    conn, path, gid, group, v3, target = _matched_world()
    try:
        bundle = w9a.match_candidates(conn, v3)
        by_pk = {row["source_pk"]: row for row in bundle["rows"]}
        assert bundle["stats"]["mapped_rows"] == 4, bundle["stats"]
        assert bundle["stats"]["parsed_quads"] == 3, bundle["stats"]

        hit = by_pk["100"]
        assert [m["msg_uid"] for m in hit["matches"]] == ["m-hit"], hit
        assert hit["matches"][0]["delta_ms"] == abs(52 - 0) * 1000, hit["matches"][0]

        empty = by_pk["101"]
        assert empty["matches"] == []
        assert [p["reason"] for p in empty["problems"]] == [w9a.R_NO_QUOTE], empty

        miss = by_pk["102"]
        assert miss["matches"] == []
        assert [p["reason"] for p in miss["problems"]] == [w9a.R_NO_MATCH], miss

        both = by_pk["103"]
        assert both["matches"] == []
        assert [p["reason"] for p in both["problems"]] == [w9a.R_AMBIGUOUS], both
        assert both["problems"][0]["detail"]["candidate_count"] == 2
    finally:
        v3.close()
        conn.close()


# ---------------------------------------------------------------- 落地


def test_apply_writes_group_scope_object():
    conn, path, gid, group, v3, target = _matched_world()
    try:
        bundle = w9a.match_candidates(conn, v3)
        report = w9a.apply_sources(conn, bundle)
        assert report["totals"]["traceable"] == 1, report["totals"]
        assert report["totals"]["landable"] == 1, report["totals"]
        assert report["totals"]["sources"] == 1, report["totals"]
        assert report["total_changes"] == 1, report["total_changes"]

        row = conn.execute(
            "SELECT msg_uid, source_role, source_order, sharing_approved, approved_by, approved_at"
            " FROM object_sources WHERE object_id = ?", (target,)).fetchone()
        assert row["msg_uid"] == "m-hit", dict(row)
        assert row["source_role"] == "evidence", dict(row)
        assert row["source_order"] == 0, dict(row)
        assert row["sharing_approved"] == 0 and row["approved_by"] == "", dict(row)
        assert row["approved_at"] is None, dict(row)

        assert _count(conn, "SELECT version FROM objects WHERE id = ?", (target,)) == 2
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs WHERE action = ?",
                      (w9a.ACTION_ADD_SOURCES,)) == 1
        audit_row = conn.execute("SELECT * FROM audit_logs WHERE action = ?",
                                 (w9a.ACTION_ADD_SOURCES,)).fetchone()
        assert audit_row["actor_type"] == "migration", dict(audit_row)
        assert audit_row["actor_id"] == w9a.ACTOR_ID, dict(audit_row)
        assert audit_row["from_version"] is None, dict(audit_row)
        assert audit_row["to_version"] == 2, dict(audit_row)
        assert audit_row["target_object_id"] == target, dict(audit_row)
        # 来源变化要能让索引看见：版本 +1 必须带一条 outbox upsert
        # （create_object 建对象时已写过 version=1 的那条，touch 再写 version=2 的）
        assert _count(conn, "SELECT COUNT(*) FROM outbox_events WHERE aggregate_type = 'object'"
                      " AND aggregate_id = ? AND event_type = 'upsert'", (str(target),)) == 2
        assert _count(conn, "SELECT COUNT(*) FROM outbox_events WHERE aggregate_type = 'object'"
                      " AND aggregate_id = ? AND aggregate_version = 2", (str(target),)) == 1
    finally:
        v3.close()
        conn.close()


def test_global_object_gets_no_source_and_is_reported():
    conn, path, gid, group = _world()
    object_id = _object(conn, "meme", gid, {"term": "也够"}, "200", "群里的梗")
    _msg(conn, "m-glob", group, "成员乙", "也够来的", _at(2026, 9, 19, 20, 22, 10))
    v3 = _v3(path.parent / "v3.db", [(200, "群里的梗", "也够", CONTENT_GENG)])
    try:
        bundle = w9a.match_candidates(conn, v3)
        report = w9a.apply_sources(conn, bundle)
        # 匹配能力与 scope 无关：可回溯算得出来
        assert report["totals"]["traceable"] == 1, report["totals"]
        # 但对象在 Global：§3.6 要求发布审批 → 一条都不落地
        assert report["totals"]["landable"] == 0, report["totals"]
        assert report["totals"]["pending_rescope"] == 1, report["totals"]
        assert report["total_changes"] == 0, report
        assert _count(conn, "SELECT COUNT(*) FROM object_sources") == 0
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == 0
        reasons = [problem["reason"] for row in report["unresolved"] for problem in row["reasons"]]
        assert w9a.R_GLOBAL in reasons, reasons
        detail = [problem["detail"] for row in report["unresolved"]
                  for problem in row["reasons"] if problem["reason"] == w9a.R_GLOBAL][0]
        assert detail["policy_code"] == "global_source_requires_approval", detail
        assert detail["object_id"] == object_id, detail
    finally:
        v3.close()
        conn.close()


def test_idempotent_second_run_changes_nothing():
    conn, path, gid, group, v3, target = _matched_world()
    try:
        bundle = w9a.match_candidates(conn, v3)
        first = w9a.apply_sources(conn, bundle)
        assert first["total_changes"] == 1, first["total_changes"]
        version_after_first = _count(conn, "SELECT version FROM objects WHERE id = ?", (target,))
        audits_after_first = _count(conn, "SELECT COUNT(*) FROM audit_logs")

        second = w9a.apply_sources(conn, bundle)
        assert second["total_changes"] == 0, second["total_changes"]
        assert second["totals"]["objects_changed"] == 0, second["totals"]
        assert second["totals"]["traceable"] == 1, second["totals"]
        assert second["totals"]["no_evidence"] == 3, second["totals"]  # 只有 100 有证据
        assert _count(conn, "SELECT version FROM objects WHERE id = ?", (target,)) == version_after_first
        assert _count(conn, "SELECT COUNT(*) FROM audit_logs") == audits_after_first
        assert _count(conn, "SELECT COUNT(*) FROM object_sources") == 1
    finally:
        v3.close()
        conn.close()


def test_dry_run_writes_nothing():
    conn, path, gid, group, v3, target = _matched_world()
    conn.close()
    v3.close()
    before = _sha(path)
    report, bundle = w9a.run(path, path.parent / "v3.db", dry_run=True)
    assert report["total_changes"] == 0, report["total_changes"]
    assert report["planned"]["sources"] == 1 and report["planned"]["aliases"] == 0, report["planned"]
    assert report["dry_run"] is True
    assert report["audit_rows"] == 0
    assert _sha(path) == before, "dry-run 改了库文件字节"

    check = db.connect(path, readonly=True)
    try:
        assert _count(check, "SELECT COUNT(*) FROM object_sources") == 0
        assert _count(check, "SELECT COUNT(*) FROM aliases") == 0
        assert _count(check, "SELECT COUNT(*) FROM audit_logs") == 0
    finally:
        check.close()


def test_aliases_written_with_object_scope_and_conflict_skipped():
    conn, path, gid, group = _world()
    first = _object(conn, "entity", group, {"canonical_name": "AG超玩会", "entity_type": "team"},
                    "300", "KPL资料")
    _object(conn, "entity", group, {"canonical_name": "大红是谁", "entity_type": "team"},
            "301", "KPL资料")
    v3 = _v3(path.parent / "v3.db", [
        (300, "KPL资料", "AG超玩会", "- 简称/别称：AG、AG超玩会、成都AG；群里叫它「大红」"),
        (301, "KPL资料", "大红是谁", "- 别名：AG粉丝的俗称；「大红是谁」这条只是索引页"),
    ])
    try:
        bundle = w9a.match_candidates(conn, v3)
        report = w9a.apply_sources(conn, bundle)
        rows = conn.execute("SELECT alias, target_object_id, scope_id, match_mode FROM aliases").fetchall()
        assert [(row["alias"], row["target_object_id"]) for row in rows] == [("AG", first)]
        assert rows[0]["scope_id"] == group, dict(rows[0])
        assert rows[0]["match_mode"] == "substring", dict(rows[0])
        assert report["totals"]["aliases"] == 1, report["totals"]
    finally:
        v3.close()
        conn.close()


def test_match_cache_survives_rescope_and_apply_only():
    """搬家场景：先存匹配缓存 → 归档旧 Global 对象、新建群内对象、改 migration_map → 只跑落地。"""
    conn, path, gid, group = _world()
    old = _object(conn, "meme", gid, {"term": "也够"}, "400", "群里的梗")
    _msg(conn, "m-move", group, "成员乙", "也够来的", _at(2026, 9, 19, 20, 22, 5))
    v3 = _v3(path.parent / "v3.db", [(400, "群里的梗", "也够", CONTENT_GENG)])
    try:
        bundle = w9a.match_candidates(conn, v3)
        assert bundle["rows"][0]["matches"][0]["msg_uid"] == "m-move"
    finally:
        v3.close()

    cache = scratch_dir(prefix="wxbot-studio-w9a-cache-") / "cache.json"
    cache.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")

    # 尚未搬家：Global 对象落地不了
    report = w9a.apply_sources(conn, bundle)
    assert report["total_changes"] == 0, report["total_changes"]

    # 模拟 w9_rescope：归档旧对象 + 新建群内对象 + 把 migration_map 指向新对象
    repo.archive_object(conn, old, 1)
    new = _object(conn, "meme", group, {"term": "也够"}, "400", "群里的梗", migrate=False)
    conn.execute(
        "UPDATE migration_map SET target_id = ? WHERE source_pk = ?",
        (str(new), "400"),
    )
    assert new != old

    reloaded = json.loads(cache.read_text(encoding="utf-8"))
    report = w9a.apply_sources(conn, reloaded)
    assert report["totals"]["landable"] == 1, report["totals"]
    assert report["total_changes"] == 1, report["total_changes"]
    row = conn.execute("SELECT object_id, msg_uid FROM object_sources").fetchall()
    assert len(row) == 1 and row[0]["object_id"] == new, [dict(item) for item in row]
    assert _count(conn, "SELECT version FROM objects WHERE id = ?", (new,)) == 2
    conn.close()


# ---------------------------------------------------------------- CLI 与真库副本


def test_cli_dry_run_on_fixture():
    conn, path, gid, group, v3, target = _matched_world()
    conn.close()
    v3.close()
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "w9_sources_aliases.py"),
         "--db", str(path), "--v3-db", str(path.parent / "v3.db"), "--dry-run"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, proc.stderr
    assert "total_changes=0" in proc.stdout, proc.stdout
    assert "可回溯 1 条 / 可落地 1 条" in proc.stdout, proc.stdout
    assert "将补 1 条证据、0 条别名" in proc.stdout, proc.stdout
    # dry-run 用的是只读连接：连表都插不进去
    check = db.connect(path, readonly=True)
    try:
        assert _count(check, "SELECT COUNT(*) FROM object_sources") == 0
    finally:
        check.close()


@manual_real_data_smoke
def test_real_db_copy_dry_run_is_read_only():
    """真库副本上的 dry-run：一个字节都不改（真库本身绝不碰）。"""
    real = ROOT / "data" / "world.db"
    if not real.is_file():
        raise unittest.SkipTest("data/world.db 不存在，跳过真库副本冒烟")
    v3_path = ROOT.parent / "wechat-ai-bot-v3" / "data" / "bot.db"
    if not v3_path.is_file():
        raise unittest.SkipTest("v3 bot.db 不存在，跳过真库副本冒烟")
    tmp = scratch_dir(prefix="wxbot-studio-w9a-real-")
    copy = tmp / "world.db"
    shutil.copy2(real, copy)
    before = _sha(copy)
    report, bundle = w9a.run(copy, v3_path, dry_run=True)
    assert report["total_changes"] == 0, report["total_changes"]
    assert _sha(copy) == before, "dry-run 改了副本字节"
    assert bundle["stats"]["mapped_rows"] > 0, bundle["stats"]
    assert set(report["unresolved"][0]) >= {"source_pk", "reasons"}, report["unresolved"][0]
    totals = report["totals"]
    # 两层口径必须自洽：可落地是 可回溯 的子集，差额正好是待搬家
    assert totals["landable"] <= totals["traceable"], totals
    assert totals["pending_rescope"] == totals["traceable"] - totals["landable"], totals
    # Global 对象的匹配一定落在 global_needs_sharing_approval 这一类，不会静默丢掉
    reasons = {}
    for row in report["unresolved"]:
        for problem in row["reasons"]:
            reasons[problem["reason"]] = reasons.get(problem["reason"], 0) + 1
    if totals["pending_rescope"]:
        assert w9a.R_GLOBAL in reasons, reasons


def main() -> int:
    tests = [(name, obj) for name, obj in sorted(globals().items())
             if name.startswith("test_") and callable(obj)]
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
