"""tests.curator · Curator 只读工具测试（契约 docs/contracts/governance.md §5）。

覆盖：
- 六个工具的返回形状、作用域过滤（越界读不到）、missing 逐条列出、limit/max_chars 截断
- TOOL_SPECS 与实现签名逐字对齐（参数名一致、scope 不作为参数暴露）
- call_tool 的三道校验：unknown_tool / invalid_arguments / scope_not_allowed
- find_ontology_gaps 的四类缺口、分页与计数（真实库口径：object_sources=0 / aliases=0 / 116 部 0 章 / 276 needs_review）
- inspect_ontology_catalog 与 find_ontology_gaps 在真实规模临时库上默认 limit < 50ms
- 全部工具零写入（conn.total_changes 不变）

不碰 data/world.db：全部用临时库；真实规模用「同规模临时库」复现（1,096 对象 / 91,019 消息 / 276 needs_review）。

可直接运行：python tests/curator/test_tools_read.py
"""
from __future__ import annotations

import inspect
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.curator import tools_read as tr  # noqa: E402
from wxbot_studio.ontology import repo, scope_policy as sp  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

#: 测试用固定时间（UTC ISO 字符串，不带真实时钟）。
TS = "2026-12-10T00:00:00Z"
#: 测试用毫秒时间基准（2025-10-09T08:53:20Z 左右，仅作整数锚点）。
MS = 1_760_000_000_000


# ---------------------------------------------------------------- 临时库与夹具


def _fresh_world():
    """建一个干净的临时 world.db。"""
    d = scratch_dir(prefix="wxbot-studio-curator-read-")
    conn = db.connect(d / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    return conn, gid


def _make_group_scope(conn, wx_group_id, name=""):
    """scopes + groups 各一行，返回 scope_id。"""
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("group", wx_group_id, TS),
    )
    scope_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, enabled, settings_json, created_at, updated_at)"
        " VALUES(?, ?, ?, 1, '{}', ?, ?)",
        (scope_id, wx_group_id, name, TS, TS),
    )
    return scope_id


def _make_account_scope(conn, account_id):
    """scopes + accounts 各一行，返回 scope_id。"""
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("account", account_id, TS),
    )
    scope_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO accounts(scope_id, account_id, subject_wxid, display_name, enabled, created_at, updated_at)"
        " VALUES(?, ?, ?, ?, 1, ?, ?)",
        (scope_id, account_id, "wxid_" + account_id, "测试账号", TS, TS),
    )
    return scope_id


def _message(conn, group_scope_id, msg_uid, content, ts_ms=MS, sender="阿甲", msg_type="text"):
    """插一条消息（只用于测试夹具，产品代码不经这里写库）。"""
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type,"
        " content, ts_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (msg_uid, group_scope_id, "wxid_" + sender, sender, msg_type, content, ts_ms, TS),
    )


def _alias(conn, object_id, alias, scope_id, match_mode="substring"):
    """插一条别名（别名由审批段 ③ 直写，repo 不提供）。"""
    conn.execute(
        "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, version, created_at, updated_at)"
        " VALUES(?, ?, ?, ?, 1, ?, ?)",
        (alias, int(object_id), int(scope_id), match_mode, TS, TS),
    )


def _source(conn, object_id, msg_uid, role="evidence", order_no=0):
    """插一条对象来源。"""
    conn.execute(
        "INSERT INTO object_sources(object_id, msg_uid, source_role, source_order,"
        " sharing_approved, created_at) VALUES(?, ?, ?, ?, 0, ?)",
        (int(object_id), msg_uid, role, int(order_no), TS),
    )


def _link(conn, src_object_id, dst_object_id, relation="related_to", note=""):
    """插一条关系。"""
    conn.execute(
        "INSERT INTO links(src_object_id, relation, dst_object_id, note, confidence, created_at)"
        " VALUES(?, ?, ?, ?, 1.0, ?)",
        (int(src_object_id), relation, int(dst_object_id), note, TS),
    )


def _needs_review(conn, source_pk, note="manual_review:大事记"):
    """插一条迁移台账的 needs_review 行（migration_map 没有 scope 列）。"""
    conn.execute(
        "INSERT INTO migration_map(source_system, source_table, source_pk, target_type,"
        " target_id, source_hash, status, note, migrated_at)"
        " VALUES('wxbot_v3', 'knowledge', ?, 'none', NULL, '', 'needs_review', ?, ?)",
        (str(source_pk), note, TS),
    )


def _fixture():
    """两个群 + 一个账号的完整夹具，返回 (conn, ids)。

    数据布局（scope a 可读 = global + account + a）：
    - 全局：work#1（有 1 章）、chapter#2、member#14
    - 甲群 a：work#3（0 章）、work#4（0 章，已归档）、entity#5（有别名/来源）、
      entity#9（已归档）、episode#10/#11（active）、episode#13（已归档）
    - 乙群 b：entity#6、work#7（0 章）、chapter#8、episode#12 —— a 视角下全部不可见
    """
    conn, gid = _fresh_world()
    acc = _make_account_scope(conn, "acct-1")
    scope_a = _make_group_scope(conn, "group-a@chatroom", "甲群")
    scope_b = _make_group_scope(conn, "group-b@chatroom", "乙群")

    _message(conn, scope_a, "m:a:1", "甲群的一条普通消息", MS + 5)
    _message(conn, scope_a, "m:a:long1", "长" * 1200, MS + 10)
    _message(conn, scope_a, "m:a:long2", "长" * 900, MS + 20)
    _message(conn, scope_b, "m:b:long", "乙" * 1500, MS + 15)

    w_global = repo.create_object(conn, "work", gid, {"title": "长夜行"})
    ch1 = repo.create_object(conn, "chapter", gid,
                             {"work_object_id": w_global, "content": "第一章正文", "order_no": 1, "title": "第一章"})
    w_a2 = repo.create_object(conn, "work", scope_a, {"title": "甲群挖坑作品"})
    w_a3 = repo.create_object(conn, "work", scope_a, {"title": "甲群已归档作品"})
    ent_a = repo.create_object(conn, "entity", scope_a,
                               {"canonical_name": "苏晚", "entity_type": "person", "summary": "甲群里常提的人"})
    ent_b = repo.create_object(conn, "entity", scope_b, {"canonical_name": "乙群专属", "entity_type": "person"})
    w_b = repo.create_object(conn, "work", scope_b, {"title": "乙群作品"})
    ch_b = repo.create_object(conn, "chapter", scope_b,
                              {"work_object_id": w_b, "content": "乙群章节正文", "order_no": 1})
    ent_archived = repo.create_object(conn, "entity", scope_a,
                                      {"canonical_name": "甲群老词", "entity_type": "concept"})
    ep_a1 = repo.create_object(conn, "episode", scope_a, {
        "start_ts_ms": MS + 1000, "end_ts_ms": MS + 5000, "transcript": "甲群话题一",
        "topic_title": "甲群话题一", "summary": "摘要一",
    })
    ep_a2 = repo.create_object(conn, "episode", scope_a, {
        "start_ts_ms": MS + 100000, "end_ts_ms": MS + 200000, "transcript": "甲群话题二",
        "topic_title": "甲群话题二", "summary": "摘要二",
    })
    ep_b1 = repo.create_object(conn, "episode", scope_b, {
        "start_ts_ms": MS + 1000, "end_ts_ms": MS + 5000, "transcript": "乙群话题", "topic_title": "乙群话题",
    })
    ep_a3 = repo.create_object(conn, "episode", scope_a, {
        "start_ts_ms": MS + 1500, "end_ts_ms": MS + 2500, "transcript": "甲群已归档话题",
    })
    member = repo.create_object(conn, "member", gid, {"display_name": "阿甲", "profile_summary": "群友"})

    _alias(conn, ent_a, "苏晚晚", scope_a)
    _alias(conn, w_global, "长夜", gid)
    _source(conn, ent_a, "m:a:1")
    _link(conn, w_global, ent_a, "related_to", "作品里出现过")
    for pk in ("1001", "1002", "1003"):
        _needs_review(conn, pk)

    repo.archive_object(conn, ent_archived, 1)
    repo.archive_object(conn, ep_a3, 1)
    repo.archive_object(conn, w_a3, 1)

    ids = {
        "global": gid, "account": acc, "a": scope_a, "b": scope_b,
        "set_a": sp.resolve_scope_set(gid, acc, scope_a),
        "set_b": sp.resolve_scope_set(gid, acc, scope_b),
        "w_global": w_global, "ch1": ch1, "w_a2": w_a2, "w_a3": w_a3, "ent_a": ent_a,
        "ent_b": ent_b, "w_b": w_b, "ch_b": ch_b, "ent_archived": ent_archived,
        "ep_a1": ep_a1, "ep_a2": ep_a2, "ep_b1": ep_b1, "ep_a3": ep_a3, "member": member,
    }
    return conn, ids

# ---------------------------------------------------------------- TOOL_SPECS 自洽


def test_tool_specs_match_implementations_and_hide_scope():
    """TOOL_SPECS 必须与实现逐字对齐：参数名一致、scope 不作为参数暴露、每个工具有中文用法说明。"""
    expected = {
        "list_chat_episodes", "read_messages", "inspect_ontology_catalog",
        "get_object_detail", "detect_long_posts", "find_ontology_gaps",
    }
    names = [spec["name"] for spec in tr.TOOL_SPECS]
    assert len(names) == len(set(names)) == 6, "TOOL_SPECS 必须正好 6 个且不重复：" + str(names)
    assert set(names) == expected, "工具名与契约 §5 不一致：" + str(sorted(names))
    assert tuple(names) == tr.TOOL_NAMES

    for spec in tr.TOOL_SPECS:
        assert set(spec) == {"name", "description", "parameters"}, "spec 只应有 name/description/parameters"
        assert spec["description"].strip(), spec["name"] + " 缺中文说明（要写清什么时候该用）"
        fn = getattr(tr, spec["name"])
        signature = inspect.signature(fn)
        params = signature.parameters
        assert "conn" in params, "实现必须接 conn"
        assert "scope_set" in params, "实现必须接 scope_set"
        assert params["scope_set"].kind is inspect.Parameter.KEYWORD_ONLY, \
            spec["name"] + " 的 scope_set 必须是 keyword-only（模型无法按位置塞 scope）"
        assert params["scope_set"].default is inspect.Parameter.empty, \
            spec["name"] + " 的 scope_set 必须显式绑定，不能有默认值"
        declared = {name for name in params if name not in ("conn", "scope_set")}
        assert set(spec["parameters"]) == declared, (
            spec["name"] + " 的 TOOL_SPECS 参数 " + str(sorted(spec["parameters"]))
            + " 与实现参数 " + str(sorted(declared)) + " 不一致"
        )
        for name, param in spec["parameters"].items():
            assert name not in ("scope", "scope_id", "scope_set"), spec["name"] + " 不得暴露作用域参数 " + name
            assert param["type"] in ("integer", "string", "array"), param["type"]
            assert isinstance(param["required"], bool)
            assert param["description"].strip(), spec["name"] + "." + name + " 缺参数说明"
            assert param["说明"] == param["description"]
        doc = inspect.getdoc(fn) or ""
        assert "失败时返回什么" in doc, spec["name"] + " 的 docstring 必须写清失败时返回什么"


# ---------------------------------------------------------------- call_tool 三道校验


def test_call_tool_rejects_unknown_tool():
    """未知工具名返回 unknown_tool，并在 message 里列出可用工具。"""
    conn, ids = _fixture()
    try:
        for name in ("nope", "", None, 42):
            result = tr.call_tool(conn, name, {}, scope_set=ids["set_a"])
            assert result["ok"] is False, result
            assert result["code"] == "unknown_tool", result
            assert "list_chat_episodes" in result["message"], "message 应列出可用工具"
    finally:
        conn.close()


def test_call_tool_rejects_scope_arguments():
    """参数里出现 scope / scope_id / scope_set（含嵌套）一律 scope_not_allowed（§13.2 红线）。"""
    conn, ids = _fixture()
    try:
        cases = [
            ("read_messages", {"msg_uids": ["m:a:1"], "scope": "group"}, "scope"),
            ("read_messages", {"msg_uids": ["m:a:1"], "scope_id": ids["b"]}, "scope_id"),
            ("find_ontology_gaps", {"scope_set": [ids["a"], ids["b"]]}, "scope_set"),
            ("get_object_detail", {"object_id": ids["w_b"], "group_scope_id": ids["a"]}, "group_scope_id"),
            ("inspect_ontology_catalog", {"filters": {"scope_id": ids["b"]}}, "filters.scope_id"),
        ]
        for name, arguments, marker in cases:
            result = tr.call_tool(conn, name, arguments, scope_set=ids["set_a"])
            assert result["ok"] is False, result
            assert result["code"] == "scope_not_allowed", (name, marker, result)
            assert marker in result["message"], result
    finally:
        conn.close()


def test_call_tool_rejects_bad_arguments():
    """缺必填、类型错、多出未声明参数、空数组一律 invalid_arguments。"""
    conn, ids = _fixture()
    try:
        cases = [
            ("read_messages", {}, "缺 msg_uids"),
            ("read_messages", {"msg_uids": "m:a:1"}, "msg_uids 传字符串"),
            ("read_messages", {"msg_uids": []}, "空数组"),
            ("read_messages", {"msg_uids": ["m:a:1"], "max_chars": "500"}, "max_chars 类型错"),
            ("read_messages", {"msg_uids": ["m:a:1"], "limit": 5}, "多出未声明参数"),
            ("get_object_detail", {"object_id": True}, "bool 不是整数"),
            ("get_object_detail", {"object_id": 0}, "object_id 必须 >= 1"),
            ("list_chat_episodes", {"limit": 0}, "limit 必须 >= 1"),
            ("list_chat_episodes", {"start_ts_ms": MS + 10, "end_ts_ms": MS}, "时间窗倒挂"),
            ("find_ontology_gaps", {"category": "not_a_category"}, "未知类别"),
            ("find_ontology_gaps", {"offset": -1}, "负偏移"),
            ("detect_long_posts", {"min_chars": 0}, "min_chars 必须 >= 1"),
        ]
        for name, arguments, label in cases:
            result = tr.call_tool(conn, name, arguments, scope_set=ids["set_a"])
            assert result["ok"] is False, (label, result)
            assert result["code"] == "invalid_arguments", (label, result)
            assert result["message"], label + " 必须给出中文原因"
        assert tr.call_tool(conn, "read_messages", ["m:a:1"], scope_set=ids["set_a"])["code"] == "invalid_arguments", \
            "arguments 不是 dict 时必须 invalid_arguments"
    finally:
        conn.close()


def test_call_tool_dispatches_to_implementation():
    """通过统一入口调用的结果与直接调用一致，形状符合契约（ok/data/truncated）。"""
    conn, ids = _fixture()
    try:
        via_tool = tr.call_tool(conn, "get_object_detail", {"object_id": ids["w_global"]}, scope_set=ids["set_a"])
        direct = tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=ids["w_global"])
        assert via_tool == direct
        assert via_tool["ok"] is True and via_tool["truncated"] is False
        assert via_tool["data"]["object"]["object_type"] == "work"

        gaps = tr.call_tool(conn, "find_ontology_gaps", {"limit": 2}, scope_set=ids["set_a"])
        assert gaps["ok"] is True and gaps["truncated"] is True, "limit=2 时缺口远超 2 条，应 truncated"
        assert gaps["data"]["limit"] == 2
    finally:
        conn.close()


# ---------------------------------------------------------------- read_messages


def test_read_messages_lists_invisible_and_missing_uids():
    """可见的返回正文；别的群的 uid 与不存在的 uid 都要逐条列在 missing，不能静默丢。"""
    conn, ids = _fixture()
    try:
        result = tr.read_messages(conn, scope_set=ids["set_a"],
                                  msg_uids=["m:a:long1", "m:b:long", "nope"])
        assert result["ok"] is True and result["truncated"] is False
        data = result["data"]
        assert data["count"] == 1 and data["messages"][0]["msg_uid"] == "m:a:long1"
        assert data["missing_count"] == 2
        reasons = {item["msg_uid"]: item["reason"] for item in data["missing"]}
        assert reasons == {"m:b:long": "scope_not_visible", "nope": "not_found"}, reasons
        message = data["messages"][0]
        assert message["group_scope_id"] == ids["a"]
        assert message["sender_name"] == "阿甲"
        assert message["ts_at"].endswith("Z"), "时间必须是 UTC ISO，实际 " + str(message["ts_at"])
        assert message["char_count"] == 1200
        assert "raw_payload" not in message, "不返回原始报文"
    finally:
        conn.close()


def test_read_messages_truncates_chars_and_caps_uid_count():
    """max_chars 逐条截断并给 truncated_chars；uid 超过 50 个进 dropped 并置 truncated=True。"""
    conn, ids = _fixture()
    try:
        cut = tr.read_messages(conn, scope_set=ids["set_a"], msg_uids=["m:a:long1"], max_chars=50)
        item = cut["data"]["messages"][0]
        assert len(item["content"]) == 50, "正文应截到 50 字"
        assert item["truncated_chars"] is True and cut["data"]["truncated_chars"] is True
        assert item["char_count"] == 1200, "char_count 必须是原始长度"

        many = ["missing-" + str(i) for i in range(55)]
        capped = tr.read_messages(conn, scope_set=ids["set_a"], msg_uids=many)
        assert capped["truncated"] is True
        assert len(capped["data"]["messages"]) == 0
        assert len(capped["data"]["missing"]) == 50, "最多读 50 个 uid"
        assert len(capped["data"]["dropped"]) == 5, "超出的 5 个必须显式列出，不能静默丢"
        assert capped["data"]["dropped"][0]["reason"] == "over_limit"

        dup = tr.read_messages(conn, scope_set=ids["set_a"], msg_uids=["m:a:1", "m:a:1", " m:a:1 "])
        assert dup["data"]["count"] == 1, "重复 uid 应去重"
    finally:
        conn.close()


def test_read_messages_hides_other_group_entirely():
    """乙群视角读甲群消息：一条都读不到，全部列成 scope_not_visible。"""
    conn, ids = _fixture()
    try:
        result = tr.read_messages(conn, scope_set=ids["set_b"],
                                  msg_uids=["m:a:1", "m:a:long1", "m:b:long"])
        assert result["data"]["count"] == 1
        assert result["data"]["messages"][0]["msg_uid"] == "m:b:long"
        reasons = {item["msg_uid"]: item["reason"] for item in result["data"]["missing"]}
        assert reasons == {"m:a:1": "scope_not_visible", "m:a:long1": "scope_not_visible"}, reasons
    finally:
        conn.close()


# ---------------------------------------------------------------- list_chat_episodes


def test_list_chat_episodes_empty_state_and_window():
    """没有 episode 时给 note；有 episode 时按时间窗过滤、按开始时间倒序。"""
    conn, ids = _fixture()
    try:
        empty = tr.list_chat_episodes(conn, scope_set=ids["set_a"],
                                      start_ts_ms=MS + 500000, end_ts_ms=MS + 600000)
        assert empty["ok"] is True and empty["data"]["total"] == 0
        assert "尚无 episode" in empty["data"]["note"], empty["data"]["note"]

        all_visible = tr.list_chat_episodes(conn, scope_set=ids["set_a"])
        assert all_visible["data"]["total"] == 2, "应排除乙群 episode 与已归档 episode"
        assert [item["object_id"] for item in all_visible["data"]["episodes"]] == [ids["ep_a2"], ids["ep_a1"]], \
            "应按 start_ts_ms 倒序"

        windowed = tr.list_chat_episodes(conn, scope_set=ids["set_a"],
                                         start_ts_ms=MS, end_ts_ms=MS + 10000)
        assert windowed["data"]["total"] == 1
        assert windowed["data"]["episodes"][0]["object_id"] == ids["ep_a1"]
        assert windowed["data"]["episodes"][0]["start_at"].endswith("Z")

        other_group = tr.list_chat_episodes(conn, scope_set=ids["set_b"])
        assert [item["object_id"] for item in other_group["data"]["episodes"]] == [ids["ep_b1"]]
    finally:
        conn.close()


def test_list_chat_episodes_clamps_limit():
    """limit 超过上限按 100 取并置 truncated=True（不静默截断）。"""
    conn, ids = _fixture()
    try:
        result = tr.list_chat_episodes(conn, scope_set=ids["set_a"], limit=500)
        assert result["data"]["limit"] == tr.MAX_LIMIT
        assert result["truncated"] is True
    finally:
        conn.close()


# ---------------------------------------------------------------- inspect_ontology_catalog


def test_inspect_ontology_catalog_counts_and_coverage():
    """各类型计数、归档拆分、别名/来源覆盖率、群消息量、最近提案。"""
    conn, ids = _fixture()
    try:
        result = tr.inspect_ontology_catalog(conn, scope_set=ids["set_a"])
        assert result["ok"] is True
        data = result["data"]
        assert data["objects"] == {
            "total": 10, "active": 7, "archived": 3,
            "by_type": {
                "member": {"active": 1, "archived": 0, "total": 1},
                "work": {"active": 2, "archived": 1, "total": 3},
                "chapter": {"active": 1, "archived": 0, "total": 1},
                "entity": {"active": 1, "archived": 1, "total": 2},
                "meme": {"active": 0, "archived": 0, "total": 0},
                "episode": {"active": 2, "archived": 1, "total": 3},
                "record": {"active": 0, "archived": 0, "total": 0},
            },
        }, data["objects"]
        assert data["coverage"]["active_objects"] == 7
        assert data["coverage"]["with_source"] == 1 and data["coverage"]["without_source"] == 6
        assert data["coverage"]["with_alias"] == 2 and data["coverage"]["without_alias"] == 5
        assert data["coverage"]["source_rate"] == round(1 / 7, 4)
        assert data["rows"] == {"aliases": 2, "object_sources": 1, "chapters": 1, "links": 1, "episodes": 2}, data["rows"]
        assert data["messages"]["total"] == 3, "只统计可读群作用域的消息"
        assert data["messages"]["by_group_scope_id"] == {str(ids["a"]): 3}, data["messages"]
        assert [group["group_scope_id"] for group in data["groups"]] == [ids["a"]]
        assert data["groups"][0]["message_count"] == 3
        assert data["proposals"]["recent"] == []
    finally:
        conn.close()


def test_inspect_ontology_catalog_filters_proposals_by_scope():
    """提案按目标对象 scope 过滤；越界提案与解析不出 scope 的提案都不展示。"""
    conn, ids = _fixture()
    try:
        run_id = "run-1"
        conn.execute(
            "INSERT INTO curator_runs(run_id, trigger, scope_id, time_range_json, charter_version,"
            " model_info_json, task_description, status, created_at) VALUES(?, ?, ?, '{}', ?, '{}', '', 'queued', ?)",
            (run_id, "manual", ids["a"], "v1", TS),
        )
        rows = [
            ("key-a", "update_object", ids["ent_a"], '{}'),
            ("key-b", "update_object", ids["ent_b"], '{}'),
            ("key-create-a", "create_object", None, '{"object_type": "entity", "scope_id": %d, "fields": {}}' % ids["a"]),
            ("key-create-b", "create_object", None, '{"object_type": "entity", "scope_id": %d, "fields": {}}' % ids["b"]),
            ("key-create-unknown", "create_object", None, '{"object_type": "entity", "fields": {}}'),
        ]
        for key, action, target, payload in rows:
            conn.execute(
                "INSERT INTO proposals(run_id, action_type, target_object_id, base_version, idempotency_key,"
                " payload_json, diff_json, rationale, review_status, created_at)"
                " VALUES(?, ?, ?, ?, ?, ?, '{}', '', 'pending', ?)",
                (run_id, action, target, 1 if target is not None else None, key, payload, TS),
            )
        data = tr.inspect_ontology_catalog(conn, scope_set=ids["set_a"])["data"]
        shown = {item["proposal_id"] for item in data["proposals"]["recent"]}
        assert len(shown) == 2, "只应看到落在 scope a 的两条提案：" + str(data["proposals"]["recent"])
        actions = sorted(item["action_type"] for item in data["proposals"]["recent"])
        assert actions == ["create_object", "update_object"]
        assert data["proposals"]["status_counts_global"] == {"pending": 5}, "计数是全库口径并注明"
        assert "全库口径" in data["proposals"]["note"]
    finally:
        conn.close()


# ---------------------------------------------------------------- get_object_detail


def test_get_object_detail_returns_children_sources_aliases_links():
    """对象详情：子表字段 + 版本 + 别名 + 来源 + 关系 + 作品章节。"""
    conn, ids = _fixture()
    try:
        result = tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=ids["w_global"])
        assert result["ok"] is True
        data = result["data"]
        assert data["object"]["object_type"] == "work"
        assert data["object"]["version"] == 1 and data["object"]["status"] == "active"
        assert data["fields"]["title"] == "长夜行"
        assert data["aliases"]["total"] == 1 and data["aliases"]["items"][0]["alias"] == "长夜"
        assert data["sources"]["total"] == 0, "全局作品没有来源"
        assert data["links"]["total"] == 1
        link = data["links"]["items"][0]
        assert link["direction"] == "out" and link["relation"] == "related_to"
        assert link["other_object_id"] == ids["ent_a"] and link["other_object_type"] == "entity"
        assert link["other_label"] == "苏晚"
        assert data["related"]["chapters"]["total"] == 1
        assert data["related"]["chapters"]["items"][0]["object_id"] == ids["ch1"]

        entity = tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=ids["ent_a"])["data"]
        assert entity["sources"]["total"] == 1 and entity["sources"]["items"][0]["msg_uid"] == "m:a:1"
        assert entity["aliases"]["total"] == 1
        assert entity["links"]["items"][0]["direction"] == "in"

        chapter = tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=ids["ch1"])["data"]
        assert chapter["related"]["work"]["object_id"] == ids["w_global"]
    finally:
        conn.close()


def test_get_object_detail_denies_cross_scope_and_archived():
    """越界对象 scope_denied、已归档 object_archived、不存在 not_found。"""
    conn, ids = _fixture()
    try:
        denied = tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=ids["w_b"])
        assert denied["ok"] is False and denied["code"] == "scope_denied", denied
        assert str(ids["w_b"]) in denied["message"]

        archived = tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=ids["ent_archived"])
        assert archived["ok"] is False and archived["code"] == "object_archived", archived

        missing = tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=999999)
        assert missing["ok"] is False and missing["code"] == "not_found", missing

        via_tool = tr.call_tool(conn, "get_object_detail", {"object_id": ids["ent_b"]}, scope_set=ids["set_a"])
        assert via_tool["code"] == "scope_denied"
    finally:
        conn.close()


# ---------------------------------------------------------------- detect_long_posts


def test_detect_long_posts_filters_by_scope_and_length():
    """只返回本群的长消息，按字符数降序；别的群再长也读不到。"""
    conn, ids = _fixture()
    try:
        result = tr.detect_long_posts(conn, scope_set=ids["set_a"])
        assert result["ok"] is True
        posts = result["data"]["posts"]
        assert [post["msg_uid"] for post in posts] == ["m:a:long1", "m:a:long2"], posts
        assert [post["char_count"] for post in posts] == [1200, 900]
        assert all(post["group_scope_id"] == ids["a"] for post in posts)
        assert len(posts[0]["preview"]) == tr.PREVIEW_CHARS, "只给预览"
        assert result["data"]["count_exact"] is None

        other = tr.detect_long_posts(conn, scope_set=ids["set_b"])
        assert [post["msg_uid"] for post in other["data"]["posts"]] == ["m:b:long"]

        raised = tr.detect_long_posts(conn, scope_set=ids["set_a"], min_chars=1000)
        assert [post["msg_uid"] for post in raised["data"]["posts"]] == ["m:a:long1"]
    finally:
        conn.close()


def test_detect_long_posts_time_window_and_limit():
    """时间窗内的长消息、limit 截断（truncated=True 且不多吐）。"""
    conn, ids = _fixture()
    try:
        windowed = tr.detect_long_posts(conn, scope_set=ids["set_a"],
                                        start_ts_ms=MS, end_ts_ms=MS + 15)
        assert [post["msg_uid"] for post in windowed["data"]["posts"]] == ["m:a:long1"]

        limited = tr.detect_long_posts(conn, scope_set=ids["set_a"], limit=1)
        assert len(limited["data"]["posts"]) == 1 and limited["truncated"] is True
    finally:
        conn.close()


# ---------------------------------------------------------------- find_ontology_gaps


def test_find_ontology_gaps_counts_all_four_categories():
    """四类缺口都给出计数与条目；归档对象单独计数（116 部 0 章 = 112 active + 4 archived 的口径）。"""
    conn, ids = _fixture()
    try:
        result = tr.find_ontology_gaps(conn, scope_set=ids["set_a"])
        assert result["ok"] is True
        data = result["data"]
        assert data["counts"] == {
            "no_sources": 6, "no_aliases": 5, "work_without_chapters": 1, "needs_review": 3,
        }, data["counts"]
        assert data["total"] == 6 + 5 + 1 + 3
        assert set(data["categories"]) == set(tr.GAP_CATEGORIES)

        works = data["categories"]["work_without_chapters"]
        assert works["count"] == 1 and works["archived_excluded"] == 1
        assert works["total_all_status"] == 2
        assert works["items"][0]["object_id"] == ids["w_a2"]

        names = {item["object_id"] for item in data["categories"]["no_sources"]["items"]}
        assert ids["w_global"] in names and ids["ch1"] in names
        assert ids["ent_a"] not in names, "有来源的对象不该出现在 no_sources"
        assert ids["ent_b"] not in names, "别的群的对象不得出现"

        review = data["categories"]["needs_review"]
        assert review["count"] == 3 and review["scope"] == "global_ledger"
        assert {item["source_pk"] for item in review["items"]} == {"1001", "1002", "1003"}
    finally:
        conn.close()


def test_find_ontology_gaps_paginates_and_reports_next_offset():
    """分页：limit 截断置 truncated=True 并给 next_offset；offset 能接着往下取。"""
    conn, ids = _fixture()
    try:
        first = tr.find_ontology_gaps(conn, scope_set=ids["set_a"], limit=2, offset=0)
        section = first["data"]["categories"]["no_sources"]
        assert section["count"] == 6 and len(section["items"]) == 2
        assert section["truncated"] is True and section["next_offset"] == 2
        assert first["truncated"] is True

        second = tr.find_ontology_gaps(conn, scope_set=ids["set_a"], limit=2, offset=2)
        other = second["data"]["categories"]["no_sources"]
        assert len(other["items"]) == 2 and other["next_offset"] == 4
        ids_first = {item["object_id"] for item in section["items"]}
        ids_second = {item["object_id"] for item in other["items"]}
        assert not (ids_first & ids_second), "两页不得重叠"

        tail = tr.find_ontology_gaps(conn, scope_set=ids["set_a"], limit=20, offset=4)
        tail_section = tail["data"]["categories"]["no_sources"]
        assert len(tail_section["items"]) == 2 and tail_section["truncated"] is False
        assert tail_section["next_offset"] is None
    finally:
        conn.close()


def test_find_ontology_gaps_supports_category_filter():
    """category 只查一类；未知类别报 invalid_arguments（经 call_tool）。"""
    conn, ids = _fixture()
    try:
        only = tr.find_ontology_gaps(conn, scope_set=ids["set_a"], category="no_aliases")
        assert list(only["data"]["categories"]) == ["no_aliases"]
        assert only["data"]["counts"] == {"no_aliases": 5}

        bad = tr.call_tool(conn, "find_ontology_gaps", {"category": "everything"}, scope_set=ids["set_a"])
        assert bad["code"] == "invalid_arguments"
    finally:
        conn.close()


def test_find_ontology_gaps_hides_other_group_objects():
    """乙群视角只看得到 Global + 乙群的对象；甲群对象一条都不出现在缺口清单里。"""
    conn, ids = _fixture()
    try:
        data = tr.find_ontology_gaps(conn, scope_set=ids["set_b"])["data"]
        hidden = {
            ids["w_a2"], ids["w_a3"], ids["ent_a"], ids["ent_archived"],
            ids["ep_a1"], ids["ep_a2"], ids["ep_a3"],
        }
        seen = set()
        for section in data["categories"].values():
            for item in section["items"]:
                if "object_id" in item:
                    seen.add(item["object_id"])
        assert seen, "乙群视角应当仍有缺口（Global 对象也可见）"
        assert not (seen & hidden), "甲群对象不得出现在乙群视图里：" + str(sorted(seen & hidden))
        assert data["counts"]["no_sources"] == 7, "乙群视角 active 可见对象 = Global 3 + 乙群 4"

        other = tr.find_ontology_gaps(conn, scope_set=ids["set_a"])["data"]
        seen_a = set()
        for section in other["categories"].values():
            for item in section["items"]:
                if "object_id" in item:
                    seen_a.add(item["object_id"])
        assert not (seen_a & {ids["ent_b"], ids["w_b"], ids["ch_b"]}), "乙群对象不得出现在甲群视图里"
    finally:
        conn.close()


# ---------------------------------------------------------------- 零写入


# ---------------------------------------------------------------- 与 ScopePolicy 等价


def test_sql_scope_filter_matches_check_readable():
    """工具里的 SQL 作用域过滤必须与 scope_policy.check_readable 等价（规则只有一份）。"""
    conn, ids = _fixture()
    try:
        for label in ("set_a", "set_b"):
            scope_set = ids[label]
            readable = scope_set.readable_ids()
            rows = conn.execute("SELECT id, scope_id, status FROM objects").fetchall()
            visible_any_status = {int(row["id"]) for row in rows if int(row["scope_id"]) in readable}
            visible_active = {
                int(row["id"]) for row in rows
                if sp.check_readable(scope_set, int(row["scope_id"]), str(row["status"]))
            }
            catalog = tr.inspect_ontology_catalog(conn, scope_set=scope_set)["data"]["objects"]
            assert catalog["total"] == len(visible_any_status), label + "：目录 total 必须等于「scope 可读」的对象数"
            assert catalog["active"] == len(visible_active), label + "：目录 active 必须等于 check_readable 放行的对象数"

            episodes = tr.list_chat_episodes(conn, scope_set=scope_set)["data"]["episodes"]
            episode_rows = conn.execute(
                "SELECT e.object_id, o.scope_id, o.status FROM episodes e JOIN objects o ON o.id = e.object_id"
            ).fetchall()
            expected = {
                int(row["object_id"]) for row in episode_rows
                if sp.check_readable(scope_set, int(row["scope_id"]), str(row["status"]))
            }
            assert {item["object_id"] for item in episodes} == expected, label + "：episode 列表必须与 check_readable 一致"
    finally:
        conn.close()


def test_find_ontology_gaps_hides_ledger_without_global_scope():
    """scope_set 不含 Global Scope 时，migration_map 台账不返回（表里没有 scope 列，只能按 Global 处理）。"""
    conn, ids = _fixture()
    try:
        odd_set = sp.resolve_scope_set(999, ids["account"], ids["a"])
        section = tr.find_ontology_gaps(conn, scope_set=odd_set, category="needs_review")["data"]["categories"]["needs_review"]
        assert section["count"] == 0 and section["items"] == []
        assert "Global" in section["note"], section["note"]

        normal = tr.find_ontology_gaps(conn, scope_set=ids["set_a"], category="needs_review")["data"]["categories"]["needs_review"]
        assert normal["count"] == 3, "正常 scope_set 含 Global，应返回台账"
    finally:
        conn.close()


# ---------------------------------------------------------------- 零写入


def test_all_tools_are_read_only():
    """六个工具跑完（含失败分支）后，所有表的行数与 conn.total_changes 都没变。"""
    conn, ids = _fixture()
    try:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )]
        before = {name: int(conn.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]) for name in tables}
        changes_before = conn.total_changes

        results = [
            tr.list_chat_episodes(conn, scope_set=ids["set_a"], limit=5),
            tr.read_messages(conn, scope_set=ids["set_a"], msg_uids=["m:a:1", "nope"]),
            tr.inspect_ontology_catalog(conn, scope_set=ids["set_a"]),
            tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=ids["w_global"]),
            tr.get_object_detail(conn, scope_set=ids["set_a"], object_id=ids["w_b"]),
            tr.detect_long_posts(conn, scope_set=ids["set_a"]),
            tr.find_ontology_gaps(conn, scope_set=ids["set_a"]),
            tr.call_tool(conn, "find_ontology_gaps", {"limit": 1}, scope_set=ids["set_a"]),
            tr.call_tool(conn, "nope", {}, scope_set=ids["set_a"]),
            tr.call_tool(conn, "read_messages", {"msg_uids": ["m:a:1"], "scope_id": 1}, scope_set=ids["set_a"]),
        ]
        assert results[0]["ok"] and results[3]["ok"]
        assert results[4]["ok"] is False

        after = {name: int(conn.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]) for name in tables}
        assert after == before, "只读工具不得增删任何行：" + str({k: (before[k], after[k]) for k in before if before[k] != after[k]})
        assert conn.total_changes == changes_before, "只读工具不得产生任何写操作"
        assert conn.in_transaction is False, "只读工具不得留下悬挂事务"
    finally:
        conn.close()

# ---------------------------------------------------------------- 真实规模性能


def _real_scale_world():
    """按 data/world.db 的真实规模造一个临时库（不读也不写真库）。

    规模对齐（2026-12-10 实测）：1,096 对象 = entity 749（581 active + 168 archived）、
    meme 212（189 active + 17 archived 在 Global，5 active + 1 archived 在乙群）、
    work 116（112 active + 4 archived）、member 19；消息 91,019（甲群 90,663 / 乙群 356）；
    object_sources / aliases / chapters 全空；migration_map 276 条 needs_review。
    """
    conn, gid = _fresh_world()
    acc = _make_account_scope(conn, "acct-1")
    scope_a = _make_group_scope(conn, "group-a@chatroom", "甲群")
    scope_b = _make_group_scope(conn, "group-b@chatroom", "乙群")

    objects, entities, memes, works, members = [], [], [], [], []
    counter = {"next": 0}

    def add(object_type, scope_id, status):
        counter["next"] += 1
        object_id = counter["next"]
        objects.append((object_id, object_type, scope_id, status, 1, TS, TS))
        return object_id

    for index in range(581):
        oid = add("entity", gid, "active")
        entities.append((oid, "entity", gid, "实体" + str(index), "person", "", "", ""))
    for index in range(168):
        oid = add("entity", gid, "archived")
        entities.append((oid, "entity", gid, "旧实体" + str(index), "person", "", "", ""))
    for index in range(189):
        oid = add("meme", gid, "active")
        memes.append((oid, "meme", gid, "梗" + str(index), "", "", "", ""))
    for index in range(17):
        oid = add("meme", gid, "archived")
        memes.append((oid, "meme", gid, "旧梗" + str(index), "", "", "", ""))
    for index in range(5):
        oid = add("meme", scope_b, "active")
        memes.append((oid, "meme", scope_b, "乙群梗" + str(index), "", "", "", ""))
    oid = add("meme", scope_b, "archived")
    memes.append((oid, "meme", scope_b, "乙群旧梗", "", "", "", ""))
    for index in range(112):
        oid = add("work", gid, "active")
        works.append((oid, "work", gid, "作品" + str(index), "novel", None, "", ""))
    for index in range(4):
        oid = add("work", gid, "archived")
        works.append((oid, "work", gid, "旧作品" + str(index), "novel", None, "", ""))
    for index in range(19):
        oid = add("member", gid, "active")
        members.append((oid, "member", gid, "global", None, "群友" + str(index), ""))

    assert len(objects) == 1096, len(objects)

    content = "群友在甲群说了一段话，" * 8
    message_rows = [
        ("m:a:" + str(index), scope_a, "wxid_a", "甲群群友", "text", content, MS + index, TS)
        for index in range(90663)
    ]
    message_rows += [
        ("m:b:" + str(index), scope_b, "wxid_b", "乙群群友", "text", content, MS + index, TS)
        for index in range(356)
    ]

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "INSERT INTO objects(id, object_type, scope_id, status, version, created_at, updated_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?)", objects,
        )
        conn.executemany(
            "INSERT INTO entities(object_id, object_type, scope_id, canonical_name, entity_type,"
            " domain, summary, detail) VALUES(?, ?, ?, ?, ?, ?, ?, ?)", entities,
        )
        conn.executemany(
            "INSERT INTO memes(object_id, object_type, scope_id, term, domain, meaning,"
            " usage_context, origin_summary) VALUES(?, ?, ?, ?, ?, ?, ?, ?)", memes,
        )
        conn.executemany(
            "INSERT INTO works(object_id, object_type, scope_id, title, work_type,"
            " author_object_id, overview, worldview_summary) VALUES(?, ?, ?, ?, ?, ?, ?, ?)", works,
        )
        conn.executemany(
            "INSERT INTO members(object_id, object_type, scope_id, scope_type, wxid,"
            " display_name, profile_summary) VALUES(?, ?, ?, ?, ?, ?, ?)", members,
        )
        conn.executemany(
            "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type,"
            " content, ts_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)", message_rows,
        )
        conn.executemany(
            "INSERT INTO migration_map(source_system, source_table, source_pk, target_type,"
            " target_id, source_hash, status, note, migrated_at)"
            " VALUES('wxbot_v3', 'knowledge', ?, 'none', NULL, '', 'needs_review', 'manual_review:大事记', ?)",
            [(str(2000 + index), TS) for index in range(276)],
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise

    ids = {
        "global": gid, "account": acc, "a": scope_a, "b": scope_b,
        "set_a": sp.resolve_scope_set(gid, acc, scope_a),
        "set_b": sp.resolve_scope_set(gid, acc, scope_b),
    }
    return conn, ids


def test_default_limit_stays_under_50ms_at_real_scale():
    """真实规模下 inspect_ontology_catalog / find_ontology_gaps 默认 limit 单次 < 50ms。

    用「同规模临时库」而不是 data/world.db：既不碰真库，行数/分布/索引又和真库一致，
    因此耗时对默认 limit 有代表性。取 5 次的中位数，避免偶发抖动误判。
    """
    conn, ids = _real_scale_world()
    try:
        def median_ms(call, repeat=5):
            samples = []
            result = None
            for _ in range(repeat):
                started = time.perf_counter()
                result = call()
                samples.append((time.perf_counter() - started) * 1000.0)
            samples.sort()
            return samples[len(samples) // 2], samples, result

        catalog_median, catalog_samples, catalog = median_ms(
            lambda: tr.inspect_ontology_catalog(conn, scope_set=ids["set_a"])
        )
        gaps_median, gaps_samples, gaps = median_ms(
            lambda: tr.find_ontology_gaps(conn, scope_set=ids["set_a"])
        )

        assert catalog["ok"] is True and gaps["ok"] is True
        assert catalog_median < 50.0, (
            "inspect_ontology_catalog 在真实规模上必须 < 50ms，实测中位数 %.1fms，样本 %s"
            % (catalog_median, ["%.1f" % value for value in catalog_samples])
        )
        assert gaps_median < 50.0, (
            "find_ontology_gaps 在真实规模上必须 < 50ms，实测中位数 %.1fms，样本 %s"
            % (gaps_median, ["%.1f" % value for value in gaps_samples])
        )

        # 真实库口径的对账数字（与 data/world.db 2026-12-10 实测一致）
        assert catalog["data"]["objects"]["total"] == 1090, "甲群视角应看不到乙群的 6 个 meme"
        assert catalog["data"]["objects"]["by_type"]["work"] == {"active": 112, "archived": 4, "total": 116}
        assert catalog["data"]["coverage"]["without_source"] == 901
        assert catalog["data"]["coverage"]["without_alias"] == 901
        assert catalog["data"]["messages"]["total"] == 90663
        assert gaps["data"]["counts"] == {
            "no_sources": 901, "no_aliases": 901, "work_without_chapters": 112, "needs_review": 276,
        }, gaps["data"]["counts"]
        works = gaps["data"]["categories"]["work_without_chapters"]
        assert works["archived_excluded"] == 4 and works["total_all_status"] == 116
        assert len(works["items"]) == tr.DEFAULT_LIMIT, "默认只吐 20 条，不一次全吐"
        assert works["truncated"] is True and works["next_offset"] == tr.DEFAULT_LIMIT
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

