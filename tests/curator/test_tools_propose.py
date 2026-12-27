"""tests.curator · 提案工具测试。

覆盖 docs/contracts/governance.md §2 / §5 与母文档 §13.2 / §13.3：7 个提案工具只产提案、
服务端越权校验（scope_denied）、服务端生成幂等键与 base_version、统一返回形状、
TOOL_SPECS 不暴露任何作用域参数。

可直接运行：python tests/curator/test_tools_propose.py
"""
from __future__ import annotations

import json
import re
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.curator import tools_propose  # noqa: E402
from wxbot_studio.ontology import proposals, repo, scope_policy  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"
RUN_ID = "run-1"


def _make_group_scope(conn, wx_group_id):
    """建一个完整的 Group 作用域（scopes + groups 各一行），返回 scope_id。"""
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("group", wx_group_id, TS),
    )
    scope_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, enabled, settings_json, created_at, updated_at)"
        " VALUES(?, ?, ?, 1, '{}', ?, ?)",
        (scope_id, wx_group_id, "测试群 " + wx_group_id, TS, TS),
    )
    return scope_id


def _make_account_scope(conn, account_id):
    """建一个完整的 Account 作用域（scopes + accounts 各一行），返回 scope_id。"""
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("account", account_id, TS),
    )
    scope_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO accounts(scope_id, account_id, subject_wxid, display_name, enabled,"
        " created_at, updated_at) VALUES(?, ?, ?, ?, 1, ?, ?)",
        (scope_id, account_id, "wxid_self", "本机账号", TS, TS),
    )
    return scope_id


def _make_message(conn, group_scope_id, msg_uid, content="群聊原文"):
    """插一条消息事实（证据与来源的来源）。"""
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type,"
        " content, ts_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (msg_uid, group_scope_id, "wxid_a", "阿甲", "text", content, 1000, TS),
    )


def _make_run(conn, scope_id, run_id=RUN_ID):
    """插一条 curator_runs 行（提案的 run_id 外键指向它）。"""
    conn.execute(
        "INSERT INTO curator_runs(run_id, trigger, scope_id, charter_version, status, created_at)"
        " VALUES(?, ?, ?, ?, ?, ?)",
        (run_id, "manual", scope_id, "v1", "running", TS),
    )


def _count(conn, table):
    return int(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])


def _world():
    """临时 world.db + Global / Account / 两个 Group 作用域 + 一次 curator_run。

    绑定给工具的 scope_set 只含 [global, account, group1]：group2 用来证明越权会被拒。
    """
    d = scratch_dir(prefix="wxbot-studio-tools-propose-")
    conn = db.connect(d / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    account = _make_account_scope(conn, "acct-1")
    group = _make_group_scope(conn, "g1")
    other_group = _make_group_scope(conn, "g2")
    _make_run(conn, group)
    return {
        "conn": conn,
        "gid": gid,
        "account": account,
        "group": group,
        "other_group": other_group,
        "scope_set": scope_policy.resolve_scope_set(gid, account, group),
    }


#: 区分「没传 scope_set」（用世界绑定的）与「显式传 None」（模拟未绑定）。
_USE_WORLD_SCOPE = object()


def _call(world, name, arguments, *, run_id=RUN_ID, scope_set=_USE_WORLD_SCOPE):
    """按绑定的 scope_set 调一个提案工具。"""
    return tools_propose.call_tool(
        world["conn"],
        name,
        arguments,
        scope_set=world["scope_set"] if scope_set is _USE_WORLD_SCOPE else scope_set,
        run_id=run_id,
    )


def _ok(result):
    """断言成功并返回 data。"""
    assert result.get("ok") is True, "应成功，实际 " + repr(result)
    assert set(result) == {"ok", "data"}, "成功形状必须只有 ok/data，实际 " + repr(sorted(result))
    return result["data"]


def _fail(result, code):
    """断言失败且 code 命中。"""
    assert result.get("ok") is False, "应失败，实际 " + repr(result)
    assert set(result) == {"ok", "code", "message"}, "失败形状必须只有 ok/code/message，实际 " + repr(sorted(result))
    assert result["code"] == code, "错误码应为 " + code + "，实际 " + result["code"] + "（" + result["message"] + "）"
    assert isinstance(result["message"], str) and result["message"], "失败必须带人可读 message"
    return result



# ---------------------------------------------------------------- 7 个工具都只产提案


def test_all_seven_tools_produce_pending_proposals_without_touching_objects():
    """七个工具各出提案一条，正式对象一行不多（ADR-003 红线）。"""
    w = _world()
    conn = w["conn"]
    try:
        group = w["group"]
        _make_message(conn, group, "m1", "苏晚今天说：云帆")
        work = repo.create_object(conn, "work", group, {"title": "长夜行"})
        repo.create_object(conn, "chapter", group,
                           {"work_object_id": work, "content": "第一章", "order_no": 1})
        c2 = repo.create_object(conn, "chapter", group,
                                {"work_object_id": work, "content": "第二章", "order_no": 2})
        entity = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        other = repo.create_object(conn, "entity", group, {"canonical_name": "云帆", "entity_type": "place"})
        objects_before = _count(conn, "objects")
        outbox_before = _count(conn, "outbox_events")

        created = []
        created.append(_ok(_call(w, "propose_create_object", {
            "object_type": "meme", "fields": {"term": "云帆"},
            "rationale": "群里反复出现", "evidence_msg_uids": ["m1"],
        })))
        created.append(_ok(_call(w, "propose_update_object", {
            "object_id": entity, "fields": {"summary": "女主"}, "rationale": "补齐简介",
        })))
        created.append(_ok(_call(w, "propose_add_or_merge_chapter", {
            "work_object_id": work, "content": "第三章正文", "title": "第三章", "order_no": 3,
            "rationale": "长文该拆章",
        })))
        created.append(_ok(_call(w, "propose_add_alias", {
            "object_id": entity, "alias": "苏苏", "rationale": "群里都这么叫",
        })))
        created.append(_ok(_call(w, "propose_add_link", {
            "src_object_id": entity, "dst_object_id": other, "relation": "appears_in",
            "rationale": "书里有她",
        })))
        created.append(_ok(_call(w, "propose_add_source", {
            "object_id": entity, "msg_uid": "m1", "source_role": "evidence",
            "rationale": "原文出处",
        })))
        created.append(_ok(_call(w, "propose_archive_object", {
            "object_id": c2, "rationale": "重复章节",
        })))

        assert len(created) == 7
        for data in created:
            assert set(data) == {"proposal_id", "review_status", "created"}, repr(data)
            assert data["review_status"] == "pending"
            assert data["created"] is True
        assert _count(conn, "proposals") == 7
        assert _count(conn, "objects") == objects_before, "提案工具不得新增正式对象"
        assert _count(conn, "outbox_events") == outbox_before, "提案工具不得写 outbox"
        assert repo.get_object(conn, entity)["summary"] == "", "提案工具不得改动对象字段"
        assert repo.get_object(conn, c2)["status"] == "active", "提案工具不得归档对象"

        actions = sorted(
            json.loads(row[0])["action"]
            for row in conn.execute("SELECT diff_json FROM proposals").fetchall()
        )
        assert actions == sorted([
            "create_object", "update_object", "create_object", "add_alias",
            "add_link", "add_source", "archive_object",
        ]), actions
    finally:
        conn.close()


# ---------------------------------------------------------------- 作用域越权


def test_scope_denied_for_objects_outside_scope_set():
    """目标对象在别的群作用域 → scope_denied，且提案计数不变（模型说什么都不算）。"""
    w = _world()
    conn = w["conn"]
    try:
        outside = repo.create_object(
            conn, "entity", w["other_group"], {"canonical_name": "外群人物", "entity_type": "person"},
        )
        inside = repo.create_object(
            conn, "entity", w["group"], {"canonical_name": "本群人物", "entity_type": "person"},
        )
        _fail(_call(w, "propose_update_object", {
            "object_id": outside, "fields": {"summary": "越权"}, "rationale": "r",
        }), "scope_denied")
        _fail(_call(w, "propose_add_alias", {
            "object_id": outside, "alias": "外号", "rationale": "r",
        }), "scope_denied")
        _fail(_call(w, "propose_archive_object", {"object_id": outside, "rationale": "r"}), "scope_denied")
        _fail(_call(w, "propose_add_link", {
            "src_object_id": inside, "dst_object_id": outside, "relation": "mentions", "rationale": "r",
        }), "scope_denied")
        _fail(_call(w, "propose_add_or_merge_chapter", {
            "work_object_id": outside, "content": "正文", "rationale": "r",
        }), "scope_denied")
        assert _count(conn, "proposals") == 0, "被拒的调用不得留下提案"

        denied = _fail(_call(w, "propose_update_object", {
            "object_id": inside, "fields": {"summary": "x"}, "rationale": "r",
        }, scope_set=None), "scope_denied")
        assert "scope_set" in denied["message"]
    finally:
        conn.close()


def test_target_object_must_exist():
    """目标对象不存在 → not_found（不是 scope_denied，也不能落库）。"""
    w = _world()
    conn = w["conn"]
    try:
        _fail(_call(w, "propose_update_object", {
            "object_id": 9999, "fields": {"summary": "x"}, "rationale": "r",
        }), "not_found")
        _fail(_call(w, "propose_archive_object", {"object_id": 9999, "rationale": "r"}), "not_found")
        assert _count(conn, "proposals") == 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 服务端 base_version / 幂等键


def test_base_version_is_read_from_current_object():
    """update/archive 的 base_version 由服务端读当前对象；模型传版本号直接拒收。"""
    w = _world()
    conn = w["conn"]
    try:
        group = w["group"]
        entity = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        repo.update_object(conn, entity, 1, {"summary": "第一版"})
        assert repo.get_object(conn, entity)["version"] == 2

        data = _ok(_call(w, "propose_update_object", {
            "object_id": entity, "fields": {"summary": "第二版"}, "rationale": "补全",
        }))
        row = proposals.get(conn, data["proposal_id"])
        assert row["base_version"] == 2, "base_version 必须是当前对象版本，实际 " + str(row["base_version"])

        archived = _ok(_call(w, "propose_archive_object", {"object_id": entity, "rationale": "重复"}))
        assert proposals.get(conn, archived["proposal_id"])["base_version"] == 2
        assert json.loads(proposals.get(conn, archived["proposal_id"])["payload_json"]) == {}

        _fail(_call(w, "propose_update_object", {
            "object_id": entity, "fields": {"summary": "x"}, "rationale": "r", "base_version": 2,
        }), "invalid_arguments")
    finally:
        conn.close()


def test_idempotency_key_is_generated_by_server():
    """同参数重放返回既有提案；键形如 run_id:action:target:sha1(payload)[:12]。"""
    w = _world()
    conn = w["conn"]
    try:
        args = {
            "object_type": "meme", "fields": {"term": "云帆"},
            "rationale": "梗", "evidence_msg_uids": [],
        }
        first = _ok(_call(w, "propose_create_object", args))
        second = _ok(_call(w, "propose_create_object", args))
        assert second["created"] is False, "同参数重放必须幂等"
        assert second["proposal_id"] == first["proposal_id"]
        assert _count(conn, "proposals") == 1

        row = proposals.get(conn, first["proposal_id"])
        key = row["idempotency_key"]
        assert re.match("^run-1:create_object:null:[0-9a-f]{12}$", key), "幂等键形状不对：" + key

        changed = dict(args)
        changed["fields"] = {"term": "云帆真人"}
        third = _ok(_call(w, "propose_create_object", changed))
        assert third["created"] is True, "负载变了就是另一条提案"
        assert third["proposal_id"] != first["proposal_id"]
        assert _count(conn, "proposals") == 2

        _fail(_call(w, "propose_create_object", dict(args, idempotency_key="我自己编的")),
              "invalid_arguments")
    finally:
        conn.close()



# ---------------------------------------------------------------- 工具规格与参数校验


def test_tool_specs_have_no_scope_parameters():
    """TOOL_SPECS：7 个工具、参数自解释、不暴露 scope / 幂等键 / 版本号。"""
    assert len(tools_propose.TOOL_SPECS) == 7
    names = [spec["name"] for spec in tools_propose.TOOL_SPECS]
    assert sorted(names) == sorted([
        "propose_create_object", "propose_update_object", "propose_add_or_merge_chapter",
        "propose_add_alias", "propose_add_link", "propose_add_source", "propose_archive_object",
    ]), names
    assert tools_propose.TOOL_NAMES == tuple(names)
    forbidden = {"scope_id", "scope", "scope_set", "idempotency_key", "base_version",
                 "diff_json", "diff", "excerpt", "version"}
    for spec in tools_propose.TOOL_SPECS:
        assert spec["description"], spec["name"] + " 必须有 description"
        assert spec["action_type"] in proposals.ACTION_TYPES
        assert spec["parameters"], spec["name"] + " 必须声明参数"
        seen = set()
        for parameter in spec["parameters"]:
            assert set(parameter) <= {"name", "type", "required", "description", "enum", "item_type"}
            assert parameter["name"] not in forbidden, spec["name"] + " 暴露了 " + parameter["name"]
            assert parameter["name"] not in seen, "参数名重复：" + parameter["name"]
            seen.add(parameter["name"])
            assert parameter["type"] in ("string", "integer", "number", "object", "array")
            assert isinstance(parameter["required"], bool)
            assert parameter["description"]
    assert tools_propose.get_spec("propose_add_alias")["name"] == "propose_add_alias"
    assert tools_propose.get_spec("propose_nothing") is None


def test_argument_validation_rejects_bad_calls():
    """未知工具 / 缺参 / 多参 / 类型不符 / 枚举不符都必须拒绝且不落库。"""
    w = _world()
    conn = w["conn"]
    try:
        _fail(_call(w, "propose_delete_object", {}), "unknown_tool")
        _fail(_call(w, "propose_create_object", {}), "invalid_arguments")
        _fail(_call(w, "propose_create_object", {
            "object_type": "meme", "fields": {"term": "云帆"}, "rationale": "r",
            "scope_id": w["group"],
        }), "invalid_arguments")
        _fail(_call(w, "propose_create_object", {
            "object_type": "meme", "fields": ["term"], "rationale": "r",
        }), "invalid_arguments")
        _fail(_call(w, "propose_create_object", {
            "object_type": "planet", "fields": {}, "rationale": "r",
        }), "invalid_arguments")
        _fail(_call(w, "propose_add_link", {
            "src_object_id": 1, "dst_object_id": 2, "relation": "friend_of", "rationale": "r",
        }), "invalid_arguments")
        _fail(_call(w, "propose_add_source", {
            "object_id": 1, "msg_uid": "m1", "source_role": "primary", "rationale": "r",
        }), "invalid_arguments")   # primary 是旧词表；现在只认 object_sources 的 DDL 五值
        _fail(_call(w, "propose_update_object", "not-an-object"), "invalid_arguments")
        _fail(_call(w, None, {}), "unknown_tool")
        assert _count(conn, "proposals") == 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 各工具的细节


def test_chapter_tool_add_and_merge_modes():
    """章节工具：新增模式产 create_object（scope 跟作品、char_count 服务端算）；合并模式产 merge_chapters。"""
    w = _world()
    conn = w["conn"]
    try:
        group = w["group"]
        work = repo.create_object(conn, "work", group, {"title": "长夜行"})
        c1 = repo.create_object(conn, "chapter", group,
                                {"work_object_id": work, "content": "第一章", "order_no": 1})
        c2 = repo.create_object(conn, "chapter", group,
                                {"work_object_id": work, "content": "第二章", "order_no": 2})

        added = _ok(_call(w, "propose_add_or_merge_chapter", {
            "work_object_id": work, "content": "三四五六", "title": "第三章", "rationale": "长文拆章",
        }))
        added_row = proposals.get(conn, added["proposal_id"])
        assert added_row["action_type"] == "create_object"
        assert added_row["payload"]["object_type"] == "chapter"
        assert added_row["payload"]["scope_id"] == group, "章节作用域必须跟作品"
        assert added_row["payload"]["fields"]["work_object_id"] == work
        assert added_row["payload"]["fields"]["char_count"] == 4, "char_count 应由服务端算"
        assert added_row["payload"]["fields"]["title"] == "第三章"

        merged = _ok(_call(w, "propose_add_or_merge_chapter", {
            "chapter_ids": [c1, c2], "target_chapter_id": c1, "rationale": "同一章被拆成两章",
        }))
        merged_row = proposals.get(conn, merged["proposal_id"])
        assert merged_row["action_type"] == "merge_chapters"
        assert merged_row["target_object_id"] == c1
        assert merged_row["payload"] == {"chapter_ids": [c1, c2], "target_chapter_id": c1}

        _fail(_call(w, "propose_add_or_merge_chapter", {"work_object_id": work, "rationale": "r"}),
              "invalid_arguments")
        _fail(_call(w, "propose_add_or_merge_chapter", {"chapter_ids": [c1, c2], "rationale": "r"}),
              "invalid_arguments")
        _fail(_call(w, "propose_add_or_merge_chapter", {
            "chapter_ids": [c1, c2], "target_chapter_id": work, "rationale": "r",
        }), "schema_invalid")
    finally:
        conn.close()


def test_alias_scope_follows_target_object():
    """别名作用域 = 目标对象作用域（模型不给，也不接受 scope 参数）。"""
    w = _world()
    conn = w["conn"]
    try:
        entity = repo.create_object(conn, "entity", w["group"],
                                    {"canonical_name": "苏晚", "entity_type": "person"})
        member = repo.create_object(conn, "member", w["gid"], {"display_name": "阿甲"})
        group_alias = _ok(_call(w, "propose_add_alias", {
            "object_id": entity, "alias": "苏苏", "rationale": "群里都这么叫",
        }))
        member_alias = _ok(_call(w, "propose_add_alias", {
            "object_id": member, "alias": "甲哥", "rationale": "昵称",
        }))
        assert proposals.get(conn, group_alias["proposal_id"])["payload"]["scope_id"] == w["group"]
        assert proposals.get(conn, member_alias["proposal_id"])["payload"]["scope_id"] == w["gid"]
    finally:
        conn.close()


def test_link_and_source_rules():
    """加关系：两端必须可见且不能自指；加来源：消息必须存在（否则 evidence_missing）。"""
    w = _world()
    conn = w["conn"]
    try:
        group = w["group"]
        _make_message(conn, group, "m1", "原文很长" * 60)
        a = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        b = repo.create_object(conn, "entity", group, {"canonical_name": "云帆", "entity_type": "place"})

        linked = _ok(_call(w, "propose_add_link", {
            "src_object_id": a, "dst_object_id": b, "relation": "related_to", "rationale": "都在长夜行里",
        }))
        assert proposals.get(conn, linked["proposal_id"])["payload"] == {
            "dst_object_id": b, "relation": "related_to",
        }
        _fail(_call(w, "propose_add_link", {
            "src_object_id": a, "dst_object_id": a, "relation": "related_to", "rationale": "r",
        }), "schema_invalid")
        _fail(_call(w, "propose_add_link", {
            "src_object_id": a, "dst_object_id": 9999, "relation": "related_to", "rationale": "r",
        }), "not_found")

        sourced = _ok(_call(w, "propose_add_source", {
            "object_id": a, "msg_uid": "m1", "source_role": "evidence", "rationale": "原文",
        }))
        evidence = proposals.evidence_of(conn, sourced["proposal_id"])
        assert [item["msg_uid"] for item in evidence] == ["m1"], (
            "propose_add_source 的每条提案都自带那条消息作为证据"
        )
        _fail(_call(w, "propose_add_source", {
            "object_id": a, "msg_uid": "m-not-exist", "source_role": "evidence", "rationale": "r",
        }), "evidence_missing")
    finally:
        conn.close()


def test_archive_refuses_already_archived_object():
    """已归档对象再归档 → conflict（状态不允许），不是权限问题。"""
    w = _world()
    conn = w["conn"]
    try:
        entity = repo.create_object(conn, "entity", w["group"],
                                    {"canonical_name": "苏晚", "entity_type": "person"})
        repo.archive_object(conn, entity, 1)
        _fail(_call(w, "propose_archive_object", {"object_id": entity, "rationale": "r"}), "conflict")
        _fail(_call(w, "propose_update_object", {
            "object_id": entity, "fields": {"summary": "x"}, "rationale": "r",
        }), "conflict")
        assert _count(conn, "proposals") == 0
    finally:
        conn.close()


def test_member_and_episode_scopes_are_derived():
    """Member 必须落 Global；Episode 落群作用域且 group_scope_id 必须等于对象作用域。"""
    w = _world()
    conn = w["conn"]
    try:
        data = _ok(_call(w, "propose_create_object", {
            "object_type": "member", "fields": {"display_name": "阿甲"}, "rationale": "新成员",
        }))
        row = proposals.get(conn, data["proposal_id"])
        assert row["payload"]["scope_id"] == w["gid"], "Member 提案必须落在 Global"

        episode = _ok(_call(w, "propose_create_object", {
            "object_type": "episode",
            "fields": {"start_ts_ms": 1, "end_ts_ms": 2, "transcript": "聊天"},
            "rationale": "一段对话",
        }))
        assert proposals.get(conn, episode["proposal_id"])["payload"]["scope_id"] == w["group"]
        _fail(_call(w, "propose_create_object", {
            "object_type": "episode",
            "fields": {"start_ts_ms": 1, "end_ts_ms": 2, "transcript": "聊天", "group_scope_id": 999},
            "rationale": "r",
        }), "schema_invalid")
    finally:
        conn.close()


def test_tool_errors_pass_through_without_writing():
    """提案层的审核结论（schema_invalid）原样变成 ok=False；章节缺作品是参数问题。"""
    w = _world()
    conn = w["conn"]
    try:
        _fail(_call(w, "propose_create_object", {
            "object_type": "work", "fields": {"title": "长夜行", "version": 9}, "rationale": "越权",
        }), "schema_invalid")
        _fail(_call(w, "propose_create_object", {
            "object_type": "chapter", "fields": {"content": "正文"}, "rationale": "缺作品",
        }), "invalid_arguments")
        assert _count(conn, "proposals") == 0
    finally:
        conn.close()


def test_evidence_from_curator_keeps_server_side_excerpt():
    """工具层的证据同样由服务端截 excerpt（模型只能给 uid）。"""
    w = _world()
    conn = w["conn"]
    try:
        content = "证" * 260
        _make_message(conn, w["group"], "m-long", content)
        data = _ok(_call(w, "propose_create_object", {
            "object_type": "meme", "fields": {"term": "长证据"}, "rationale": "r",
            "evidence_msg_uids": ["m-long"],
        }))
        evidence = proposals.evidence_of(conn, data["proposal_id"])
        assert len(evidence) == 1
        assert evidence[0]["excerpt"] == content[:200]
        assert len(evidence[0]["excerpt"]) == 200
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
