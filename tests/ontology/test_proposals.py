"""tests.ontology · 提案写入层测试。

覆盖 docs/contracts/governance.md §2：行级不变量、payload 形状、服务端 diff / excerpt、
证据上限与整条拒收、幂等、run_id 外键，以及「只写 proposals + proposal_evidence」
（ADR-003 红线：AI 不直写正式对象）。

可直接运行：python tests/ontology/test_proposals.py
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
from wxbot_studio.ontology import proposals, repo, scope_policy  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

#: 测试用固定时间戳（不依赖真实时钟）。
TS = "2026-12-10T00:00:00Z"


def _fresh_world():
    """临时目录里建一个干净的 world.db，返回 (conn, global_scope_id)。"""
    d = scratch_dir(prefix="wxbot-studio-proposals-")
    conn = db.connect(d / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    return conn, gid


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


def _make_message(conn, group_scope_id, msg_uid, content="群聊原文"):
    """插一条消息事实（提案证据的来源）。"""
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type,"
        " content, ts_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (msg_uid, group_scope_id, "wxid_a", "阿甲", "text", content, 1000, TS),
    )


def _make_run(conn, scope_id, run_id="run-1"):
    """插一条 curator_runs 行（提案的 run_id 外键指向它）。"""
    conn.execute(
        "INSERT INTO curator_runs(run_id, trigger, scope_id, charter_version, status, created_at)"
        " VALUES(?, ?, ?, ?, ?, ?)",
        (run_id, "manual", scope_id, "v1", "running", TS),
    )


def _count(conn, table):
    return int(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])


def _proposal_row(conn, proposal_id):
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (int(proposal_id),)).fetchone()
    return None if row is None else dict(row)


def _expect_error(code):
    """上下文管理器：断言抛 ProposalError 且 code 命中。"""
    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            if exc_type is None:
                raise AssertionError("应抛 ProposalError(" + code + ")，实际没有抛")
            if not issubclass(exc_type, proposals.ProposalError):
                return False
            if exc.code != code:
                raise AssertionError("错误码应为 " + code + "，实际 " + str(exc.code) + "：" + str(exc))
            return True

    return _Ctx()


# ---------------------------------------------------------------- 只写两张表


def test_create_object_proposal_writes_only_proposals_and_evidence():
    """ADR-003 红线：create 之后 objects / outbox / audit 一行都不许多。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        _make_message(conn, group, "m1", "苏晚今天说了句名句")
        _make_message(conn, group, "m2", "长夜行第三章很好看")
        objects_before = _count(conn, "objects")

        result = proposals.create(
            conn,
            action_type="create_object",
            target_object_id=None,
            base_version=None,
            payload={
                "object_type": "entity",
                "scope_id": group,
                "fields": {"canonical_name": "苏晚", "entity_type": "person", "summary": "女主"},
            },
            rationale="群里反复提到苏晚",
            evidence_msg_uids=["m1", "m2"],
            run_id=None,
            idempotency_key="run0:create_object:null:abc123",
        )
        assert result.created is True
        assert result.review_status == "pending"
        assert result.id >= 1

        assert _count(conn, "objects") == objects_before == 0, "create 不得写 objects 行"
        assert _count(conn, "entities") == 0, "create 不得写子表"
        assert _count(conn, "outbox_events") == 0, "create 不得写 outbox"
        assert _count(conn, "audit_logs") == 0, "create 不得写审计"
        assert _count(conn, "proposals") == 1
        assert _count(conn, "proposal_evidence") == 2

        row = _proposal_row(conn, result.id)
        assert row["action_type"] == "create_object"
        assert row["target_object_id"] is None
        assert row["base_version"] is None
        assert row["review_status"] == "pending"
        assert row["reviewed_by"] == ""
        assert row["idempotency_key"] == "run0:create_object:null:abc123"
        payload = json.loads(row["payload_json"])
        assert payload["object_type"] == "entity", payload
        assert payload["scope_id"] == group
        assert payload["fields"]["canonical_name"] == "苏晚"
        diff = json.loads(row["diff_json"])
        assert diff["action"] == "create_object"
        assert diff["target"] is None
        assert diff["object_type"] == "entity"
        assert diff["scope_id"] == group
        names = sorted(change["field"] for change in diff["changes"])
        assert names == ["canonical_name", "entity_type", "summary"], names
        for change in diff["changes"]:
            assert change["from"] is None, "新建对象的旧值必须是 None"

        evidence = proposals.evidence_of(conn, result.id)
        assert [item["msg_uid"] for item in evidence] == ["m1", "m2"]
        assert [item["source_order"] for item in evidence] == [0, 1]
        assert all(item["evidence_role"] == "support" for item in evidence)
        assert evidence[0]["excerpt"] == "苏晚今天说了句名句"
    finally:
        conn.close()


def test_same_idempotency_key_returns_existing_row():
    """同 key 重复调用：返回既有行、created=False、两表计数都不变。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        _make_message(conn, group, "m1")
        kwargs = dict(
            action_type="create_object",
            target_object_id=None,
            base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": "云帆"}},
            rationale="梗",
            evidence_msg_uids=["m1"],
            run_id=None,
            idempotency_key="run-9:create_object:null:deadbeef",
        )
        first = proposals.create(conn, **kwargs)
        second = proposals.create(conn, **kwargs)
        assert first.created is True
        assert second.created is False, "重复幂等键必须返回 created=False"
        assert second.id == first.id
        assert second.review_status == "pending"
        assert _count(conn, "proposals") == 1, "重复调用不得新建提案行"
        assert _count(conn, "proposal_evidence") == 1, "重复调用不得重复写证据"
    finally:
        conn.close()


def test_idempotency_key_validation():
    """空 key / 超长 key 一律 schema_invalid，且不留行。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        payload = {"object_type": "meme", "scope_id": group, "fields": {"term": "云帆"}}
        with _expect_error("schema_invalid"):
            proposals.create(conn, action_type="create_object", target_object_id=None,
                             base_version=None, payload=payload, rationale="",
                             evidence_msg_uids=[], run_id=None, idempotency_key="   ")
        with _expect_error("schema_invalid"):
            proposals.create(conn, action_type="create_object", target_object_id=None,
                             base_version=None, payload=payload, rationale="",
                             evidence_msg_uids=[], run_id=None, idempotency_key="k" * 201)
        assert _count(conn, "proposals") == 0
    finally:
        conn.close()


# ---------------------------------------------------------------- payload 形状


def test_payload_shape_is_validated_per_action_type():
    """§2.2 表格：每个 action_type 的 payload 形状不对都拒收 schema_invalid。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        work = repo.create_object(conn, "work", group, {"title": "长夜行"})
        entity = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        cases = [
            ("create_object 缺 fields", "create_object", None, None,
             {"object_type": "entity", "scope_id": group}),
            ("create_object 多键", "create_object", None, None,
             {"object_type": "entity", "scope_id": group, "fields": {"canonical_name": "a", "entity_type": "b"}, "extra": 1}),
            ("create_object 不认识的 object_type", "create_object", None, None,
             {"object_type": "planet", "scope_id": group, "fields": {}}),
            ("create_object 缺必填字段", "create_object", None, None,
             {"object_type": "entity", "scope_id": group, "fields": {"canonical_name": "a"}}),
            ("create_object 带 excerpt", "create_object", None, None,
             {"object_type": "entity", "scope_id": group,
              "fields": {"canonical_name": "a", "entity_type": "b"}, "excerpt": "编造引文"}),
            ("update_object 缺 fields", "update_object", entity, 1, {}),
            ("update_object 空 fields", "update_object", entity, 1, {"fields": {}}),
            ("update_object fields 非 dict", "update_object", entity, 1, {"fields": ["summary"]}),
            ("archive_object 带键", "archive_object", entity, 1, {"reason": "x"}),
            ("add_alias 缺 scope_id", "add_alias", entity, None, {"alias": "苏苏"}),
            ("add_alias 空 alias", "add_alias", entity, None, {"alias": "  ", "scope_id": group}),
            ("remove_alias 缺 alias_id", "remove_alias", entity, None, {}),
            ("add_link 缺 dst", "add_link", entity, None, {"relation": "mentions"}),
            ("add_link 关系不在词表", "add_link", entity, None,
             {"dst_object_id": work, "relation": "friend_of"}),
            ("add_source 角色不在词表", "add_source", entity, None,
             {"msg_uid": "m1", "source_role": "primary"}),   # primary 是旧词表，现已被 DDL 五值取代
            ("merge_chapters 只给一个章节", "merge_chapters", work, None,
             {"chapter_ids": [work], "target_chapter_id": work}),
            ("reorder_chapters orders 非数组", "reorder_chapters", work, None, {"orders": "1,2"}),
        ]
        for label, action_type, target, base_version, payload in cases:
            with _expect_error("schema_invalid"):
                proposals.create(
                    conn, action_type=action_type, target_object_id=target,
                    base_version=base_version, payload=payload, rationale="r",
                    evidence_msg_uids=[], run_id=None,
                    idempotency_key="shape:" + label,
                )
        assert _count(conn, "proposals") == 0, "形状不合法的提案一条都不许落库"
    finally:
        conn.close()


def test_forbidden_and_unknown_fields_are_rejected():
    """fields 里的越权列（version/id/status/created_at/scope_type）与白名单外的列都拒收。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        entity = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        for forbidden in ("version", "id", "status", "created_at", "scope_type"):
            with _expect_error("schema_invalid"):
                proposals.create(
                    conn, action_type="update_object", target_object_id=entity, base_version=1,
                    payload={"fields": {forbidden: "x"}}, rationale="越权",
                    evidence_msg_uids=[], run_id=None,
                    idempotency_key="forbidden:" + forbidden,
                )
        with _expect_error("schema_invalid"):
            proposals.create(
                conn, action_type="update_object", target_object_id=entity, base_version=1,
                payload={"fields": {"not_a_column": 1}}, rationale="白名单外",
                evidence_msg_uids=[], run_id=None, idempotency_key="unknown-field",
            )
        with _expect_error("schema_invalid"):
            proposals.create(
                conn, action_type="create_object", target_object_id=None, base_version=None,
                payload={"object_type": "entity", "scope_id": group,
                         "fields": {"canonical_name": "a", "entity_type": "b", "version": 3}},
                rationale="越权", evidence_msg_uids=[], run_id=None,
                idempotency_key="create-forbidden",
            )
        assert _count(conn, "proposals") == 0
    finally:
        conn.close()


def test_target_and_scope_must_exist():
    """target_object_id 不存在 → not_found；create 的 scope_id 不存在 → not_found；create 带 target → schema_invalid。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        with _expect_error("not_found"):
            proposals.create(
                conn, action_type="update_object", target_object_id=9999, base_version=1,
                payload={"fields": {"summary": "x"}}, rationale="r",
                evidence_msg_uids=[], run_id=None, idempotency_key="missing-target",
            )
        with _expect_error("not_found"):
            proposals.create(
                conn, action_type="archive_object", target_object_id=9999, base_version=1,
                payload={}, rationale="r", evidence_msg_uids=[], run_id=None,
                idempotency_key="missing-archive",
            )
        with _expect_error("not_found"):
            proposals.create(
                conn, action_type="create_object", target_object_id=None, base_version=None,
                payload={"object_type": "entity", "scope_id": 9999,
                         "fields": {"canonical_name": "a", "entity_type": "b"}},
                rationale="r", evidence_msg_uids=[], run_id=None,
                idempotency_key="missing-scope",
            )
        with _expect_error("schema_invalid"):
            proposals.create(
                conn, action_type="create_object", target_object_id=1, base_version=None,
                payload={"object_type": "entity", "scope_id": group,
                         "fields": {"canonical_name": "a", "entity_type": "b"}},
                rationale="r", evidence_msg_uids=[], run_id=None,
                idempotency_key="create-with-target",
            )
        assert _count(conn, "proposals") == 0
    finally:
        conn.close()


def test_base_version_rules():
    """update/archive 必须给 base_version；create 必须为 NULL；类型错误 → schema_invalid。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        entity = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        with _expect_error("schema_invalid"):
            proposals.create(conn, action_type="update_object", target_object_id=entity,
                             base_version=None, payload={"fields": {"summary": "x"}},
                             rationale="r", evidence_msg_uids=[], run_id=None,
                             idempotency_key="no-base")
        with _expect_error("schema_invalid"):
            proposals.create(conn, action_type="archive_object", target_object_id=entity,
                             base_version=None, payload={}, rationale="r",
                             evidence_msg_uids=[], run_id=None, idempotency_key="no-base-archive")
        with _expect_error("schema_invalid"):
            proposals.create(conn, action_type="update_object", target_object_id=entity,
                             base_version="abc", payload={"fields": {"summary": "x"}},
                             rationale="r", evidence_msg_uids=[], run_id=None,
                             idempotency_key="bad-base")
        with _expect_error("schema_invalid"):
            proposals.create(conn, action_type="update_object", target_object_id=entity,
                             base_version=0, payload={"fields": {"summary": "x"}},
                             rationale="r", evidence_msg_uids=[], run_id=None,
                             idempotency_key="zero-base")
        created = proposals.create(
            conn, action_type="update_object", target_object_id=entity, base_version="1",
            payload={"fields": {"summary": "x"}}, rationale="r", evidence_msg_uids=[],
            run_id=None, idempotency_key="ok-base",
        )
        assert created.created is True, "数字字符串形式的 base_version 应被接受"
        assert _proposal_row(conn, created.id)["base_version"] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------- diff


def test_update_diff_compares_old_and_new_values():
    """update_object 的 diff 必须带旧值（服务端读一次对象）。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        work = repo.create_object(conn, "work", group, {"title": "长夜行", "overview": "旧简介"})
        result = proposals.create(
            conn, action_type="update_object", target_object_id=work, base_version=1,
            payload={"fields": {"overview": "新简介"}}, rationale="资料更完整了",
            evidence_msg_uids=[], run_id=None, idempotency_key="update-diff",
        )
        row = _proposal_row(conn, result.id)
        diff = json.loads(row["diff_json"])
        assert diff["action"] == "update_object"
        assert diff["target"] == work
        assert diff["base_version"] == 1
        assert diff["changes"] == [{"field": "overview", "from": "旧简介", "to": "新简介"}], diff["changes"]
        assert _count(conn, "objects") == 1, "提案不得改动对象行数"
        assert repo.get_object(conn, work)["overview"] == "旧简介", "提案不得改动对象内容"
    finally:
        conn.close()


def test_archive_diff_marks_status_transition():
    """archive_object 的 diff 记 status: active → archived，且 base_version 进 diff。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        entity = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        result = proposals.create(
            conn, action_type="archive_object", target_object_id=entity, base_version=1,
            payload={}, rationale="重复条目", evidence_msg_uids=[], run_id=None,
            idempotency_key="archive-diff",
        )
        diff = json.loads(_proposal_row(conn, result.id)["diff_json"])
        assert diff["changes"] == [{"field": "status", "from": "active", "to": "archived"}], diff
        assert json.loads(_proposal_row(conn, result.id)["payload_json"]) == {}
        assert repo.get_object(conn, entity)["status"] == "active", "提案不得改动对象状态"
    finally:
        conn.close()


def test_relation_and_chapter_proposals_carry_real_diff():
    """remove_alias / remove_link / merge_chapters / reorder_chapters 的 diff 用真实行算。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        work = repo.create_object(conn, "work", group, {"title": "长夜行"})
        c1 = repo.create_object(conn, "chapter", group,
                                {"work_object_id": work, "content": "第一章", "order_no": 1})
        c2 = repo.create_object(conn, "chapter", group,
                                {"work_object_id": work, "content": "第二章", "order_no": 2})
        entity = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        other = repo.create_object(conn, "entity", group, {"canonical_name": "云帆", "entity_type": "place"})

        cur = conn.execute(
            "INSERT INTO aliases(alias, target_object_id, scope_id, match_mode, version,"
            " created_at, updated_at) VALUES(?, ?, ?, ?, 1, ?, ?)",
            ("苏苏", entity, group, "substring", TS, TS),
        )
        alias_id = int(cur.lastrowid)
        cur = conn.execute(
            "INSERT INTO links(src_object_id, relation, dst_object_id, note, confidence, created_at)"
            " VALUES(?, ?, ?, ?, 1.0, ?)",
            (entity, "mentions", other, "", TS),
        )
        link_id = int(cur.lastrowid)

        removed_alias = proposals.create(
            conn, action_type="remove_alias", target_object_id=entity, base_version=None,
            payload={"alias_id": alias_id}, rationale="错别名", evidence_msg_uids=[],
            run_id=None, idempotency_key="rm-alias",
        )
        alias_diff = json.loads(_proposal_row(conn, removed_alias.id)["diff_json"])
        assert alias_diff["changes"][0] == {"field": "alias", "from": "苏苏", "to": None}, alias_diff

        removed_link = proposals.create(
            conn, action_type="remove_link", target_object_id=entity, base_version=None,
            payload={"link_id": link_id}, rationale="关系错了", evidence_msg_uids=[],
            run_id=None, idempotency_key="rm-link",
        )
        link_diff = json.loads(_proposal_row(conn, removed_link.id)["diff_json"])
        assert link_diff["changes"][0]["from"]["relation"] == "mentions"
        assert link_diff["changes"][0]["to"] is None

        merge = proposals.create(
            conn, action_type="merge_chapters", target_object_id=c1, base_version=None,
            payload={"chapter_ids": [c1, c2], "target_chapter_id": c1}, rationale="同一章被拆了",
            evidence_msg_uids=[], run_id=None, idempotency_key="merge",
        )
        merge_payload = json.loads(_proposal_row(conn, merge.id)["payload_json"])
        assert merge_payload == {"chapter_ids": [c1, c2], "target_chapter_id": c1}, merge_payload
        merge_diff = json.loads(_proposal_row(conn, merge.id)["diff_json"])
        assert merge_diff["target"] == c1
        assert len(merge_diff["changes"]) == 2, merge_diff["changes"]
        assert merge_diff["changes"][0]["field"] == "chapter:" + str(c2)
        assert merge_diff["changes"][0]["to"] == {"status": "archived", "merged_into": c1}

        reorder = proposals.create(
            conn, action_type="reorder_chapters", target_object_id=work, base_version=None,
            payload={"orders": [[c1, 2.0], [c2, 1.0]]}, rationale="顺序反了",
            evidence_msg_uids=[], run_id=None, idempotency_key="reorder",
        )
        order_diff = json.loads(_proposal_row(conn, reorder.id)["diff_json"])
        assert [change["to"] for change in order_diff["changes"]] == [2.0, 1.0]
        assert [change["from"] for change in order_diff["changes"]] == [1.0, 2.0]

        with _expect_error("not_found"):
            proposals.create(
                conn, action_type="remove_alias", target_object_id=entity, base_version=None,
                payload={"alias_id": 9999}, rationale="不存在", evidence_msg_uids=[],
                run_id=None, idempotency_key="rm-alias-missing",
            )
        with _expect_error("not_found"):
            proposals.create(
                conn, action_type="merge_chapters", target_object_id=c1, base_version=None,
                payload={"chapter_ids": [c1, 9999], "target_chapter_id": c1}, rationale="不存在",
                evidence_msg_uids=[], run_id=None, idempotency_key="merge-missing",
            )
        assert _count(conn, "aliases") == 1 and _count(conn, "links") == 1, "提案不得删关系/别名"
    finally:
        conn.close()


# ---------------------------------------------------------------- 证据


def test_missing_evidence_rejects_whole_proposal():
    """任一 uid 不存在 → evidence_missing，整条拒收，不留半条证据链。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        _make_message(conn, group, "m1")
        with _expect_error("evidence_missing"):
            proposals.create(
                conn, action_type="create_object", target_object_id=None, base_version=None,
                payload={"object_type": "meme", "scope_id": group, "fields": {"term": "云帆"}},
                rationale="r", evidence_msg_uids=["m1", "m-not-exist"], run_id=None,
                idempotency_key="bad-evidence",
            )
        assert _count(conn, "proposals") == 0, "证据不合格不得留下提案行"
        assert _count(conn, "proposal_evidence") == 0, "证据不合格不得留下证据行"
    finally:
        conn.close()


def test_evidence_is_capped_at_eight_with_notice():
    """证据超过 8 条：只留前 8 条，并在 diff_json.notice 记一句。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        uids = []
        for index in range(10):
            uid = "m" + str(index)
            _make_message(conn, group, uid, "证据 " + str(index))
            uids.append(uid)
        result = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": "云帆"}},
            rationale="证据很多", evidence_msg_uids=uids, run_id=None,
            idempotency_key="many-evidence",
        )
        assert _count(conn, "proposal_evidence") == 8
        evidence = proposals.evidence_of(conn, result.id)
        assert [item["msg_uid"] for item in evidence] == uids[:8]
        diff = json.loads(_proposal_row(conn, result.id)["diff_json"])
        notice = diff.get("notice", "")
        assert "8" in notice and "2" in notice, "截断必须在 notice 里说清楚，实际 " + repr(notice)
    finally:
        conn.close()


def test_excerpt_is_truncated_by_server_from_message_content():
    """excerpt 必须来自 messages.content 的前 200 字；重复 uid 去重。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        long_content = "长" * 300
        _make_message(conn, group, "m-long", long_content)
        result = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": "长文"}},
            rationale="长证据", evidence_msg_uids=["m-long", "m-long"], run_id=None,
            idempotency_key="excerpt",
        )
        evidence = proposals.evidence_of(conn, result.id)
        assert len(evidence) == 1, "重复 uid 必须去重（主键是 proposal_id+msg_uid+role）"
        assert evidence[0]["excerpt"] == long_content[:200]
        assert len(evidence[0]["excerpt"]) == 200
    finally:
        conn.close()


def test_rationale_is_truncated_to_2000_chars():
    """rationale 截断到 2000 字符。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        result = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": "云帆"}},
            rationale="理" * 3000, evidence_msg_uids=[], run_id=None,
            idempotency_key="long-rationale",
        )
        assert len(_proposal_row(conn, result.id)["rationale"]) == 2000
    finally:
        conn.close()


# ---------------------------------------------------------------- run_id / action_type


def test_run_id_must_exist_in_curator_runs():
    """run_id 给出但不存在 → not_found；存在则落库。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        with _expect_error("not_found"):
            proposals.create(
                conn, action_type="create_object", target_object_id=None, base_version=None,
                payload={"object_type": "meme", "scope_id": group, "fields": {"term": "云帆"}},
                rationale="r", evidence_msg_uids=[], run_id="run-not-exist",
                idempotency_key="bad-run",
            )
        _make_run(conn, group, "run-1")
        result = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": "云帆"}},
            rationale="r", evidence_msg_uids=[], run_id="run-1",
            idempotency_key="good-run",
        )
        assert _proposal_row(conn, result.id)["run_id"] == "run-1"
    finally:
        conn.close()


def test_unknown_action_type_and_allowed_actions():
    """未知 action_type → schema_invalid；allowed_actions 之外 → action_not_allowed。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        entity = repo.create_object(conn, "entity", group, {"canonical_name": "苏晚", "entity_type": "person"})
        with _expect_error("schema_invalid"):
            proposals.create(
                conn, action_type="delete_object", target_object_id=entity, base_version=1,
                payload={}, rationale="r", evidence_msg_uids=[], run_id=None,
                idempotency_key="unknown-action",
            )
        with _expect_error("action_not_allowed"):
            proposals.create(
                conn, action_type="remove_alias", target_object_id=entity, base_version=None,
                payload={"alias_id": 1}, rationale="r", evidence_msg_uids=[], run_id=None,
                idempotency_key="not-allowed", allowed_actions=proposals.CURATOR_ACTION_TYPES,
            )
        assert _count(conn, "proposals") == 0
        assert "remove_alias" not in proposals.CURATOR_ACTION_TYPES
        assert len(proposals.ACTION_TYPES) == 18
        assert "apply_reorganization" in proposals.ACTION_TYPES
        assert "revert_reorganization" in proposals.ACTION_TYPES
        assert "publish_classification" in proposals.ACTION_TYPES
        assert "retire_classification" in proposals.ACTION_TYPES
        assert {"merge_classification", "split_classification", "publish_field_template", "retire_field_template"} <= set(proposals.ACTION_TYPES)
    finally:
        conn.close()


# ---------------------------------------------------------------- 读接口


def test_list_pending_filters_scope_and_orders_newest_first():
    """list_pending：只回 pending、按 created_at/id 倒序、按 scope_set 过滤、limit 生效。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        other_group = _make_group_scope(conn, "g2")
        first = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": "一"}},
            rationale="r", evidence_msg_uids=[], run_id=None, idempotency_key="p1",
        )
        second = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": "二"}},
            rationale="r", evidence_msg_uids=[], run_id=None, idempotency_key="p2",
        )
        hidden = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": other_group, "fields": {"term": "三"}},
            rationale="r", evidence_msg_uids=[], run_id=None, idempotency_key="p3",
        )
        scope_set = scope_policy.resolve_scope_set(gid, group, group)
        visible = proposals.list_pending(conn, scope_set=scope_set)
        assert [item["id"] for item in visible] == [second.id, first.id], "新的在前，越界的不返回"
        assert hidden.id not in [item["id"] for item in visible]
        assert proposals.pending_count(conn) == 3
        assert len(proposals.list_pending(conn, limit=1)) == 1
        assert len(proposals.list_pending(conn, scope_set=scope_set, limit=1)) == 1

        conn.execute("UPDATE proposals SET review_status = 'approved' WHERE id = ?", (first.id,))
        still_visible = proposals.list_pending(conn, scope_set=scope_set)
        assert [item["id"] for item in still_visible] == [second.id], "非 pending 不再出现在收件箱"
        try:
            proposals.list_pending(conn, limit=0)
        except ValueError:
            pass
        else:
            raise AssertionError("limit=0 应抛 ValueError")
    finally:
        conn.close()


def test_get_and_evidence_of_return_none_or_empty_when_missing():
    """get 不存在/非法 id → None；evidence_of 同理 → []。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        result = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": "云帆"}},
            rationale="r", evidence_msg_uids=[], run_id=None, idempotency_key="get-1",
        )
        item = proposals.get(conn, result.id)
        assert item is not None and item["id"] == result.id
        assert item["payload"]["object_type"] == "meme"
        assert item["diff"]["action"] == "create_object"
        assert item["payload_json"].startswith("{"), "原始 JSON 文本必须保留"
        assert proposals.get(conn, 9999) is None
        assert proposals.get(conn, "abc") is None
        assert proposals.get(conn, None) is None
        assert proposals.evidence_of(conn, 9999) == []
        assert proposals.evidence_of(conn, None) == []
    finally:
        conn.close()


def test_payload_is_parameterised_not_interpolated():
    """带引号/分号的字段值必须原样落库，表结构与其它行不受影响（SQL 参数化）。"""
    conn, gid = _fresh_world()
    try:
        group = _make_group_scope(conn, "g1")
        nasty = "'; DROP TABLE objects; --"
        result = proposals.create(
            conn, action_type="create_object", target_object_id=None, base_version=None,
            payload={"object_type": "meme", "scope_id": group, "fields": {"term": nasty}},
            rationale="注入尝试", evidence_msg_uids=[], run_id=None,
            idempotency_key="injection",
        )
        stored = json.loads(_proposal_row(conn, result.id)["payload_json"])
        assert stored["fields"]["term"] == nasty
        assert _count(conn, "objects") == 0
        assert schema_world.applied_version(conn) == schema_world.WORLD_SCHEMA_VERSION
        assert "objects" in db.table_names(conn), "objects 表必须还在"
    finally:
        conn.close()


def test_source_scan_shows_no_formal_object_writes():
    """源码级红线：提案层只允许 INSERT INTO proposals / proposal_evidence（ADR-003）。"""
    source = (ROOT / "src" / "wxbot_studio" / "ontology" / "proposals.py").read_text(encoding="utf-8")
    targets = set(re.findall(r"INSERT INTO ([A-Za-z_]+)", source))
    assert targets == {"proposals", "proposal_evidence"}, "提案层只能写这两张表，实际 " + repr(sorted(targets))
    for needle in ("UPDATE objects", "DELETE FROM objects", "repo.create_object",
                   "repo.update_object", "repo.archive_object", "INSERT INTO outbox_events",
                   "INSERT INTO audit_logs"):
        assert needle not in source, "提案层不得出现：" + needle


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
