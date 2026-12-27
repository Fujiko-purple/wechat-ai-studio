"""tests.ontology · 审计追加写与版本时间线测试。

覆盖 docs/contracts/governance.md §4 与母文档 §9.4-7 / §9.5：
- append 只 INSERT、不自开事务（调用方回滚则审计行一起消失）
- actor_type / to_version / from_version / before / after / created_at 的逐项拒收
- 凭据类键一律拒收，且错误信息不回显凭据值
- target_object_id、reverted_from、proposal_id 先自己查成 not_found（不让外键报 IntegrityError）
- timeline 按 created_at DESC, id DESC 分页，只回摘要不回快照正文
- 源码扫描：模块里不存在修改或删除既有审计行的语句

可直接运行：python tests/ontology/test_audit.py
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
from wxbot_studio.ontology import audit, repo  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

#: 测试用固定时间戳（UTC ISO，与 schema_world.utc_now_iso 同格式）。
TS = "2026-12-10T00:00:00Z"
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

#: 被测源码（源码扫描测试用）。
AUDIT_SOURCE = ROOT / "src" / "wxbot_studio" / "ontology" / "audit.py"


# ---------------------------------------------------------------- 夹具


def _fresh_world():
    """临时目录里建一个干净的 world.db，返回 (conn, global_scope_id)。"""
    d = scratch_dir(prefix="wxbot-studio-audit-")
    conn = db.connect(d / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)
    return conn, gid


def _make_entity(conn, gid, name="苏晚"):
    """建一个 entity 对象（审计的 target 必须有真对象，否则外键会炸）。"""
    return repo.create_object(
        conn, "entity", gid, {"canonical_name": name, "entity_type": "person"},
    )


def _make_proposal(conn, action_type="update_object", key="audit-test:1"):
    """直接插一条 proposals 行（审批链路不属本任务，这里只要一个合法的提案 id）。"""
    cur = conn.execute(
        "INSERT INTO proposals(action_type, idempotency_key, payload_json, created_at)"
        " VALUES(?, ?, ?, ?)",
        (action_type, key, "{}", TS),
    )
    return int(cur.lastrowid)


def _count(conn, table):
    return int(conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])


def _row(conn, audit_id):
    """取整行（含 before_json / after_json 正文），用于断言落库内容。"""
    row = conn.execute(
        "SELECT proposal_id, actor_type, actor_id, action, target_object_id,"
        " from_version, to_version, before_json, after_json, reverted_from, created_at"
        " FROM audit_logs WHERE id = ?",
        (int(audit_id),),
    ).fetchone()
    return None if row is None else dict(row)


def _expect_code(code, label, fn):
    """断言 fn() 抛 AuditError 且 code 精确相等；返回异常对象供进一步断言。"""
    try:
        fn()
    except audit.AuditError as exc:
        assert exc.code == code, label + " 应报 " + code + "，实际 " + exc.code
        return exc
    raise AssertionError(label + " 应抛 AuditError(" + code + ")")


def _expect_value_error(label, fn):
    """断言 fn() 抛 ValueError（参数类型/范围问题，不属于审计语义拒绝）。"""
    try:
        fn()
    except ValueError:
        return
    raise AssertionError(label + " 应抛 ValueError")


# ---------------------------------------------------------------- 正常追加


def test_append_writes_row_and_returns_id():
    """最小正常路径：返回 audit_logs.id，字段按入参落库，created_at 是 UTC ISO。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        audit_id = audit.append(
            conn,
            target_object_id=oid,
            action="update_object",
            to_version=2,
            from_version=1,
            actor_type="owner",
            actor_id="owner-1",
            before={"summary": "旧"},
            after={"summary": "新"},
        )
        assert isinstance(audit_id, int) and audit_id >= 1, "append 应返回 audit_logs.id"
        row = _row(conn, audit_id)
        assert row["target_object_id"] == oid
        assert row["action"] == "update_object"
        assert row["actor_type"] == "owner"
        assert row["actor_id"] == "owner-1"
        assert (row["from_version"], row["to_version"]) == (1, 2)
        assert row["proposal_id"] is None, "未给提案时应为 NULL"
        assert row["reverted_from"] is None
        assert ISO_RE.match(row["created_at"]), "created_at 必须是 UTC ISO，实际 " + row["created_at"]
        assert json.loads(row["before_json"]) == {"summary": "旧"}
        assert json.loads(row["after_json"]) == {"summary": "新"}
        assert _count(conn, "audit_logs") == 1
    finally:
        conn.close()


def test_append_accepts_all_four_actor_types():
    """actor_type 四个合法值都能写（与 DDL 的 CHECK 对齐，不多不少）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        assert audit.ACTOR_TYPES == ("owner", "admin", "curator_system", "migration")
        for index, actor_type in enumerate(audit.ACTOR_TYPES):
            audit_id = audit.append(
                conn, target_object_id=oid, action="create_object", to_version=index + 1,
                actor_type=actor_type,
            )
            assert _row(conn, audit_id)["actor_type"] == actor_type
        assert _count(conn, "audit_logs") == 4
    finally:
        conn.close()


def test_append_uses_given_created_at_for_backfill():
    """created_at 显式给出时必须照用（迁移回填历史时间，不能悄悄换成 now）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        audit_id = audit.append(
            conn, target_object_id=oid, action="migration_import", to_version=1,
            actor_type="migration", created_at="2025-01-02T03:04:05Z",
        )
        assert _row(conn, audit_id)["created_at"] == "2025-01-02T03:04:05Z"
    finally:
        conn.close()


def test_append_links_proposal_and_reverted_from():
    """proposal_id 与 reverted_from 给出时必须原样落库（§9.5 回滚指针）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        pid = _make_proposal(conn)
        first = audit.append(
            conn, target_object_id=oid, action="update_object", to_version=2,
            from_version=1, actor_type="owner", proposal_id=pid,
            before={"summary": "a"}, after={"summary": "b"},
        )
        second = audit.append(
            conn, target_object_id=oid, action="revert_object", to_version=3,
            from_version=2, actor_type="owner", reverted_from=first,
            before={"summary": "b"}, after={"summary": "a"},
        )
        assert _row(conn, first)["proposal_id"] == pid
        assert _row(conn, second)["reverted_from"] == first, "回滚必须指回被回滚的那条审计"
    finally:
        conn.close()


# ---------------------------------------------------------------- 拒收：参数


def test_append_rejects_unknown_actor():
    """actor_type 不在白名单（含空串 / None / 模型自造的 ai）→ invalid_actor，且不写行。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        for bad in ("ai", "model", "curator", "Owner", "", None):
            _expect_code(
                "invalid_actor",
                "actor_type=" + repr(bad),
                lambda bad=bad: audit.append(
                    conn, target_object_id=oid, action="update_object",
                    to_version=2, actor_type=bad,
                ),
            )
        assert _count(conn, "audit_logs") == 0, "被拒收的调用不得写行"
    finally:
        conn.close()


def test_append_rejects_bad_action():
    """action 必须是 1..200 字符的字符串（审计行删不掉，超长垃圾会永久占位）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        for bad in ("", "   ", None, 123, ["update_object"]):
            _expect_code(
                "invalid_action",
                "action=" + repr(bad),
                lambda bad=bad: audit.append(
                    conn, target_object_id=oid, action=bad, to_version=1,
                    actor_type="owner",
                ),
            )
        _expect_code(
            "invalid_action",
            "action 超长",
            lambda: audit.append(
                conn, target_object_id=oid, action="x" * (audit.MAX_ACTION_LEN + 1),
                to_version=1, actor_type="owner",
            ),
        )
        assert _count(conn, "audit_logs") == 0
    finally:
        conn.close()


def test_append_rejects_bad_versions():
    """to_version 必须 >=1 的整数；from_version 给了就必须严格小于 to_version（版本只增）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        for bad_to in (0, -1, True, None, "2"):
            _expect_code(
                "invalid_version",
                "to_version=" + repr(bad_to),
                lambda bad_to=bad_to: audit.append(
                    conn, target_object_id=oid, action="update_object",
                    to_version=bad_to, actor_type="owner",
                ),
            )
        for bad_from, to in ((2, 2), (3, 2), (0 - 1, 1)):
            _expect_code(
                "invalid_version",
                "from_version=" + str(bad_from) + " to_version=" + str(to),
                lambda bad_from=bad_from, to=to: audit.append(
                    conn, target_object_id=oid, action="update_object",
                    to_version=to, from_version=bad_from, actor_type="owner",
                ),
            )
        assert _count(conn, "audit_logs") == 0
    finally:
        conn.close()


def test_append_rejects_bad_timestamp():
    """created_at 只收 UTC ISO（本地时间 / 空串 / 非字符串一律拒收）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        for bad in ("", "2026-12-10 00:00:00", "2026-12-10T00:00:00+08:00",
                    "2026-12-10T00:00:00", "2026-13-45T99:99:99Z", 0):
            _expect_code(
                "invalid_timestamp",
                "created_at=" + repr(bad),
                lambda bad=bad: audit.append(
                    conn, target_object_id=oid, action="update_object", to_version=1,
                    actor_type="owner", created_at=bad,
                ),
            )
        assert _count(conn, "audit_logs") == 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 快照


def test_append_normalizes_none_snapshot_to_empty_object():
    """before / after 为 None 时落库成 {}，不是 NULL 也不是 ""。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        audit_id = audit.append(
            conn, target_object_id=oid, action="archive_object", to_version=2,
            actor_type="admin",
        )
        row = _row(conn, audit_id)
        assert row["before_json"] == "{}", "None 应归一化成 {}，实际 " + row["before_json"]
        assert row["after_json"] == "{}"
    finally:
        conn.close()


def test_append_writes_canonical_snapshot_json():
    """快照按 sort_keys 序列化：同一份 dict 得到同一串字节，便于对比与去重。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        audit_id = audit.append(
            conn, target_object_id=oid, action="update_object", to_version=2,
            from_version=1, actor_type="owner",
            before={"b": 1, "a": 2}, after={"nested": {"y": 1, "x": 2}},
        )
        row = _row(conn, audit_id)
        assert row["before_json"] == '{"a": 2, "b": 1}', row["before_json"]
        assert row["after_json"] == '{"nested": {"x": 2, "y": 1}}', row["after_json"]
    finally:
        conn.close()


def test_append_rejects_unserializable_snapshot():
    """不是 dict、或 dict 里塞了 json 存不下的东西（set / NaN / 对象）→ invalid_snapshot。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        class Opaque:
            pass

        for field, bad in (
            ("before", ["a", "b"]),
            ("before", "summary"),
            ("after", {"x": {1, 2}}),
            ("after", {"x": float("nan")}),
            ("after", {"x": Opaque()}),
        ):
            kwargs = {field: bad}
            _expect_code(
                "invalid_snapshot",
                field + "=" + type(bad).__name__,
                lambda kwargs=kwargs: audit.append(
                    conn, target_object_id=oid, action="update_object", to_version=1,
                    actor_type="owner", **kwargs,
                ),
            )
        assert _count(conn, "audit_logs") == 0
    finally:
        conn.close()


def test_append_rejects_credential_keys_and_does_not_echo_value():
    """凭据类键（api_key / token / secret ...）整条拒收，且错误信息里不出现凭据值。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        secret_value = "sk-live-DO-NOT-STORE-8f2a"
        cases = (
            {"api_key": secret_value},
            {"fields": {"token": secret_value}},
            {"client_secret": secret_value},
            {"Authorization": secret_value},
            {"wx_token": secret_value},
            {"items": [{"name": "a"}, {"access_token": secret_value}]},
            {"Api-Key": secret_value},
        )
        for index, snapshot in enumerate(cases):
            exc = _expect_code(
                "credential_in_snapshot",
                "凭据键 case " + str(index),
                lambda snapshot=snapshot: audit.append(
                    conn, target_object_id=oid, action="update_object", to_version=1,
                    actor_type="owner", after=snapshot,
                ),
            )
            leaked = secret_value in str(exc) or secret_value in json.dumps(exc.detail, ensure_ascii=False)
            assert not leaked, "错误信息不得回显凭据值（case " + str(index) + "）"
            assert "key_path" in exc.detail, "应告诉调用方是哪个键路径"
        assert _count(conn, "audit_logs") == 0, "含凭据的快照不得写进审计"
    finally:
        conn.close()


def test_metric_suffixes_are_not_treated_as_credentials():
    """规则 2 的正面：计量后缀先剔除 → token_count / max_tokens / token_budget 一律放行。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        metrics = {
            "token_count": 12,
            "max_tokens": 4096,
            "token_budget": 100000,
            "token_limit": 50,
            "token_usage": 3,
            "prompt_tokens": 800,
            "secretary": "小秘",
            "cookies": 3,
        }
        audit_id = audit.append(
            conn, target_object_id=oid, action="update_object", to_version=1,
            actor_type="owner", after=metrics,
        )
        assert json.loads(_row(conn, audit_id)["after_json"]) == metrics, \
            "计量字段不是凭据，不得拒收"
    finally:
        conn.close()


def test_credential_whole_key_and_composite_are_rejected():
    """规则 1 + 规则 2：整键凭据与「凭据词 + 非计量后缀」的复合键都拒（access_token 仍拒）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        for key in ("token", "secret", "password", "passwd", "authorization", "cookie",
                    "api_key", "apikey", "access_token", "refresh_token", "bot_token",
                    "wx_token", "webhook", "webhook_url", "client_secret", "api_keys",
                    "x_api_key"):
            _expect_code(
                "credential_in_snapshot",
                "键 " + key,
                lambda key=key: audit.append(
                    conn, target_object_id=oid, action="update_object", to_version=1,
                    actor_type="owner", after={key: "v"},
                ),
            )
        assert _count(conn, "audit_logs") == 0
    finally:
        conn.close()


def test_secret_value_heuristic_catches_generic_keys():
    """规则 3 的值兜底：键名只是 key/token/secret 且值是高熵长串 → 仍拒；普通值放行。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        for key, value in (
            ("key", ("TestUt5Cu" + "gou8aR9cdtYs2ZE")),
            ("api.key", ("TestFJBTe" + "npDR5ewCbRxMpXk")),
            ("signing_secret", ("TestBnFEE" + "dplmHT0qhkCUapY")),
        ):
            _expect_code(
                "credential_in_snapshot",
                "高熵值 " + key,
                lambda key=key, value=value: audit.append(
                    conn, target_object_id=oid, action="update_object", to_version=1,
                    actor_type="owner", after={key: value},
                ),
            )
        # 低熵 / 非字符串的值不触发规则 3（普通字段名里带 key 是常态，不能一棍子打死）
        allowed = {"key": "summary", "key_count": 3, "cache_key_len": 32}
        audit_id = audit.append(
            conn, target_object_id=oid, action="update_object", to_version=1,
            actor_type="owner", after=allowed,
        )
        assert json.loads(_row(conn, audit_id)["after_json"]) == allowed
    finally:
        conn.close()


# ---------------------------------------------------------------- 引用完整性


def test_append_rejects_unknown_object_with_not_found():
    """target_object_id 不存在 → not_found（先自己查，不让外键报成 IntegrityError）。"""
    conn, gid = _fresh_world()
    try:
        exc = _expect_code(
            "not_found",
            "对象不存在",
            lambda: audit.append(
                conn, target_object_id=999999, action="update_object", to_version=1,
                actor_type="owner",
            ),
        )
        assert exc.detail.get("target_object_id") == 999999
        assert _count(conn, "audit_logs") == 0
        _expect_value_error(
            "target_object_id 非整数",
            lambda: audit.append(
                conn, target_object_id="abc", action="update_object", to_version=1,
                actor_type="owner",
            ),
        )
    finally:
        conn.close()


def test_append_rejects_unknown_reverted_from():
    """reverted_from 必须指向已存在的审计行 → 否则 not_found（§9.5 只回滚真发生过的事）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        _expect_code(
            "not_found",
            "reverted_from 不存在",
            lambda: audit.append(
                conn, target_object_id=oid, action="revert_object", to_version=2,
                actor_type="owner", reverted_from=424242,
            ),
        )
        assert _count(conn, "audit_logs") == 0
    finally:
        conn.close()


def test_append_rejects_unknown_proposal():
    """proposal_id 给出时必须存在 → 否则 not_found（同样不靠外键兜底）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        _expect_code(
            "not_found",
            "proposal_id 不存在",
            lambda: audit.append(
                conn, target_object_id=oid, action="update_object", to_version=2,
                actor_type="owner", proposal_id=777777,
            ),
        )
        assert _count(conn, "audit_logs") == 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 事务边界


def test_append_does_not_open_its_own_transaction():
    """append 不 BEGIN：调用方回滚 → 审计行一起消失（业务与审计必须同生共死）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        baseline = _count(conn, "audit_logs")

        class Boom(Exception):
            pass

        try:
            with repo.transaction(conn):
                audit.append(
                    conn, target_object_id=oid, action="update_object", to_version=2,
                    from_version=1, actor_type="owner", after={"summary": "会被回滚"},
                )
                assert _count(conn, "audit_logs") == baseline + 1, "事务内应能看到刚写的审计行"
                raise Boom()
        except Boom:
            pass
        assert conn.in_transaction is False, "回滚后不应留下悬挂事务"
        assert _count(conn, "audit_logs") == baseline, "调用方回滚后审计行必须一起消失"

        with repo.transaction(conn):
            audit_id = audit.append(
                conn, target_object_id=oid, action="update_object", to_version=2,
                from_version=1, actor_type="owner", after={"summary": "会留下"},
            )
        assert _count(conn, "audit_logs") == baseline + 1, "调用方提交后审计行必须在"
        assert _row(conn, audit_id)["action"] == "update_object"

        audit.append(
            conn, target_object_id=oid, action="archive_object", to_version=3,
            actor_type="admin",
        )
        assert conn.in_transaction is False, "事务外调用 append 不得留下悬挂事务"
        assert _count(conn, "audit_logs") == baseline + 2
    finally:
        conn.close()


def test_append_is_invisible_to_other_connection_before_commit():
    """另一条连接在提交前看不到这条审计（证明确实是调用方在控事务，不是 append 自己提交）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        other = db.connect(conn.execute("PRAGMA database_list").fetchone()[2])
        try:
            with repo.transaction(conn):
                audit.append(
                    conn, target_object_id=oid, action="update_object", to_version=2,
                    actor_type="owner",
                )
                assert _count(conn, "audit_logs") == 1
                assert _count(other, "audit_logs") == 0, "未提交的审计行不得被别的连接看见"
            assert _count(other, "audit_logs") == 1, "提交后应跨连接可见"
        finally:
            other.close()
    finally:
        conn.close()


# ---------------------------------------------------------------- 时间线


def test_timeline_newest_first_with_id_tiebreak():
    """按 created_at DESC, id DESC 排序：同一秒内先写的排后面（分页要稳定）。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        ids = []
        for version in (1, 2, 3):
            ids.append(audit.append(
                conn, target_object_id=oid, action="update_object", to_version=version,
                actor_type="owner", created_at="2026-12-10T00:00:00Z",
            ))
        newest = audit.append(
            conn, target_object_id=oid, action="archive_object", to_version=4,
            actor_type="admin", created_at="2026-12-11T00:00:00Z",
        )
        rows = audit.timeline(conn, oid)
        assert [r["audit_id"] for r in rows] == [newest, ids[2], ids[1], ids[0]], \
            [r["audit_id"] for r in rows]
        assert [r["to_version"] for r in rows] == [4, 3, 2, 1]
    finally:
        conn.close()


def test_timeline_shape_and_has_snapshot():
    """返回固定 10 个键；has_snapshot 只回答「有没有快照」，不吐 before/after 正文。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        no_snapshot = audit.append(
            conn, target_object_id=oid, action="archive_object", to_version=2,
            actor_type="admin",
        )
        with_snapshot = audit.append(
            conn, target_object_id=oid, action="update_object", to_version=3,
            from_version=2, actor_type="owner", before={"summary": "a"}, after={"summary": "b"},
        )
        rows = audit.timeline(conn, oid)
        assert len(rows) == 2
        for row in rows:
            assert tuple(row.keys()) == audit.TIMELINE_FIELDS, tuple(row.keys())
            assert set(row.keys()) == {
                "audit_id", "action", "actor_type", "actor_id", "from_version",
                "to_version", "proposal_id", "created_at", "reverted_from", "has_snapshot",
            }, "时间线只回摘要，不得带 before/after 正文"
        by_id = {row["audit_id"]: row for row in rows}
        assert by_id[no_snapshot]["has_snapshot"] is False
        assert by_id[with_snapshot]["has_snapshot"] is True
        assert by_id[no_snapshot]["proposal_id"] is None
        assert by_id[with_snapshot]["from_version"] == 2
        assert ISO_RE.match(by_id[no_snapshot]["created_at"])
    finally:
        conn.close()


def test_timeline_is_per_object():
    """时间线只回本对象的行（不同对象的审计不得串台）。"""
    conn, gid = _fresh_world()
    try:
        first = _make_entity(conn, gid, "苏晚")
        second = _make_entity(conn, gid, "云帆")
        audit.append(conn, target_object_id=first, action="update_object", to_version=2,
                     actor_type="owner")
        audit.append(conn, target_object_id=second, action="update_object", to_version=2,
                     actor_type="owner")
        rows = audit.timeline(conn, first)
        assert len(rows) == 1
        assert rows[0]["audit_id"] != audit.timeline(conn, second)[0]["audit_id"]
    finally:
        conn.close()


def test_timeline_limit_rules():
    """limit 默认 50、上限 200（超过截断）；非整数或 <1 抛 ValueError。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        for version in range(1, 6):
            audit.append(conn, target_object_id=oid, action="update_object",
                         to_version=version, actor_type="owner")
        assert audit.DEFAULT_LIMIT == 50
        assert audit.MAX_LIMIT == 200
        assert len(audit.timeline(conn, oid)) == 5
        assert len(audit.timeline(conn, oid, limit=2)) == 2
        assert len(audit.timeline(conn, oid, limit=500)) == 5, "超上限应按 200 截断，不是报错"
        assert [r["to_version"] for r in audit.timeline(conn, oid, limit=2)] == [5, 4]
        for bad in (0, -1, True, "5", None, 2.5):
            _expect_value_error("limit=" + repr(bad), lambda bad=bad: audit.timeline(conn, oid, limit=bad))
    finally:
        conn.close()


def test_timeline_unknown_object_is_not_found():
    """对象不存在 → not_found（不拿空列表假装「没有历史」）；存在但没审计 → []。"""
    conn, gid = _fresh_world()
    try:
        _expect_code("not_found", "timeline 未知对象", lambda: audit.timeline(conn, 999999))
        oid = _make_entity(conn, gid)
        assert audit.timeline(conn, oid) == [], "新对象还没被审过，应返回空列表"
    finally:
        conn.close()


def test_latest_for_object():
    """latest_for_object 取最新一条（与 timeline 首项同形）；无审计行返回 None。"""
    conn, gid = _fresh_world()
    try:
        oid = _make_entity(conn, gid)
        assert audit.latest_for_object(conn, oid) is None, "没有审计行时应返回 None"
        audit.append(conn, target_object_id=oid, action="create_object", to_version=1,
                     actor_type="owner", after={"canonical_name": "苏晚"})
        last = audit.append(conn, target_object_id=oid, action="update_object", to_version=2,
                            from_version=1, actor_type="owner")
        latest = audit.latest_for_object(conn, oid)
        assert latest is not None and latest["audit_id"] == last
        assert latest["to_version"] == 2 and latest["action"] == "update_object"
        assert latest["has_snapshot"] is False
        assert latest == audit.timeline(conn, oid, limit=1)[0], "应与 timeline 首项完全一致"
        _expect_code("not_found", "latest_for_object 未知对象",
                     lambda: audit.latest_for_object(conn, 999999))
    finally:
        conn.close()


# ---------------------------------------------------------------- 只追加（源码扫描）


def test_source_has_no_mutation_entrypoint():
    """防未来某天有人加一个「修一下审计」的入口：源码里不许出现改/删审计表的语句。"""
    text = AUDIT_SOURCE.read_text(encoding="utf-8")
    for banned in ("UPDATE audit_logs", "DELETE FROM audit_logs"):
        assert banned not in text, "audit.py 不得包含 " + banned
        assert banned.lower() not in text.lower(), "大小写变体也不许出现：" + banned
    for statement in ("UPDATE ", "DELETE FROM "):
        assert statement not in text, "审计模块不得出现任何 " + statement + " 语句"

    public = [name for name in dir(audit) if not name.startswith("_")]
    forbidden = [name for name in public
                 if name.lower().startswith(("update", "delete", "remove", "purge", "truncate"))]
    assert not forbidden, "不得暴露修改/删除入口：" + str(forbidden)
    for required in ("append", "timeline", "latest_for_object"):
        assert required in public, "公开 API 缺 " + required


def test_reverted_from_must_point_to_the_same_object():
    """§9.5：回滚指针只能指向**同一对象**的历史审计行；跨对象指过去是错指针，必须拒收。"""
    conn, gid = _fresh_world()
    try:
        first = _make_entity(conn, gid, "甲")
        second = _make_entity(conn, gid, "乙")
        origin = audit.append(
            conn, target_object_id=first, action="create_object", to_version=1,
            actor_type="owner", actor_id="owner-1",
        )
        # 同一对象：放行
        same = audit.append(
            conn, target_object_id=first, action="update_object", to_version=2,
            actor_type="owner", actor_id="owner-1", from_version=1,
            before={"version": 1}, after={"version": 2}, reverted_from=origin,
        )
        assert same > origin

        # 另一个对象引用 first 的审计行：拒收
        try:
            audit.append(
                conn, target_object_id=second, action="update_object", to_version=1,
                actor_type="owner", actor_id="owner-1", reverted_from=origin,
            )
        except audit.AuditError as exc:
            assert exc.code == "reverted_from_scope_mismatch", exc.code
            assert exc.detail.get("reverted_from") == origin
            assert exc.detail.get("target_object_id") == second
        else:
            raise AssertionError("跨对象回滚指针竟然被接受了")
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
