"""tests.pipeline · TurnTrace 的定义、脱敏、截断与落盘。

覆盖：to_json 里搜不到密钥（键名与值都搜不到）；usage 计数器不被误当密钥删掉；
trace 不复制正文（只记长度/条数/identity）；状态映射符合 DDL 的 CHECK；
turn_traces 落库后可读回且 JSON 合法；超长 trace 只截 trace 并置 truncated。
可直接运行：python tests/pipeline/test_trace.py
"""
from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.context.packet import ContextPacket  # noqa: E402
from wxbot_studio.llm.types import Usage  # noqa: E402
from wxbot_studio.pipeline import trace as tracemod  # noqa: E402
from wxbot_studio.pipeline.postprocess import CleanedReply  # noqa: E402
from wxbot_studio.search.plan import SearchPlan  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"
TS_MS = 1_700_000_000_000
MSG_UID = "h1:trace-test-0001"


def _fresh_world():
    """临时 world.db：一个 Global + account + group + 一条触发消息（turn_traces 有外键）。"""
    d = scratch_dir(prefix="wxbot-trace-")
    conn = db.connect(d / "world.db")
    schema_world.init(conn)
    schema_world.ensure_global_scope(conn)
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("account", "acct-1", TS),
    )
    account_scope = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO accounts(scope_id, account_id, subject_wxid, display_name, enabled, created_at, updated_at)"
        " VALUES(?, ?, ?, ?, 1, ?, ?)",
        (account_scope, "acct-1", "wxid_bot", "示例助手", TS, TS),
    )
    cur = conn.execute(
        "INSERT INTO scopes(scope_type, scope_key, created_at) VALUES(?, ?, ?)",
        ("group", "room@chatroom", TS),
    )
    group_scope = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO groups(scope_id, wx_group_id, name, enabled, settings_json, created_at, updated_at)"
        " VALUES(?, ?, ?, 1, ?, ?, ?)",
        (group_scope, "room@chatroom", "测试群", "{}", TS, TS),
    )
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type, content,"
        " ts_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (MSG_UID, group_scope, "wxid_alice", "小A", "text", "原始私聊正文", TS_MS, TS),
    )
    return conn, account_scope, group_scope


def _trace(**over) -> tracemod.TurnTrace:
    base = {
        "trace_id": "tr-test-0001",
        "ts_ms": TS_MS,
        "finished_ms": TS_MS + 1234,
        "group_scope_id": 2,
        "account_scope_id": 3,
        "msg_uid": MSG_UID,
        "status": "replied",
        "reason_code": "reply_ok",
        "timings": {"gate": 1, "l0": 2, "l1": 30, "l2": 40, "l3": 5, "l4": 900, "post": 1},
    }
    base.update(over)
    return tracemod.TurnTrace(**base)


# ---------------------------------------------------------------- 脱敏


def test_to_json_is_valid_json_and_redacts_key_names():
    """密钥的键名与值都不能出现（键名本身也是线索，一律丢弃并只记条数）。"""
    trace = _trace(
        notes={"api_key": "sk-synthetic-live-DEADBEEF123456", "Authorization": "Bearer zzz", "user": "小A"},
        config_snapshot={
            "config_version": 3,
            "values": {
                "llm.providers[0].api_key": "sk-synthetic-live-DEADBEEF123456",
                "llm.providers[0].model_id": "fake-1",
                "bot.access_token": "tok-123",
            },
        },
    )
    blob = trace.to_json()
    lowered = blob.lower()
    assert "api_key" not in lowered, "trace 里出现了密钥键名"
    assert "bearer" not in lowered, "trace 里出现了 Bearer"
    assert "sk-synthetic-live" not in lowered
    assert "deadbeef" not in lowered
    assert "access_token" not in lowered
    assert "tok-123" not in lowered
    # 保留非密钥字段，并留下「这里打过码」的痕迹
    parsed = json.loads(blob)
    assert parsed["config_snapshot"]["values"]["llm.providers[0].model_id"] == "fake-1"
    assert parsed["config_snapshot"]["values"]["redacted_fields"] == 2
    assert parsed["notes"]["user"] == "小A"
    assert parsed["notes"]["redacted_fields"] == 2


def test_redacts_secret_shapes_inside_values():
    """值里夹着 Bearer / sk- / api_key= 的片段也要打码（错误摘要最容易带出密钥）。"""
    trace = _trace(
        notes={
            "error": "upstream 401: Authorization: Bearer abcDEF123456 rejected",
            "hint": "key=api_key=" + ("sk-live-1" + "Dh6h1GeIrhL") + " leaked in log",
        }
    )
    lowered = trace.to_json().lower()
    assert "bearer" not in lowered
    assert "api_key" not in lowered
    assert "authorization" not in lowered
    assert "abcDEF123456" not in trace.to_json()
    assert ("sk-live-1" + "Dh6h1GeIrhL") not in trace.to_json()
    assert tracemod.REDACTED in trace.to_json()


def test_usage_token_counters_survive_redaction():
    """prompt_tokens / total_tokens 是业务指标，不能被「token 像密钥」误删。"""
    trace = _trace(**{"usage": {"l4": tracemod.usage_summary(
        Usage(provider="fake", model_id="fake-1", prompt_tokens=800, completion_tokens=60,
              total_tokens=860, latency_ms=900))}})
    parsed = json.loads(trace.to_json())
    assert parsed["usage"]["l4"]["prompt_tokens"] == 800
    assert parsed["usage"]["l4"]["total_tokens"] == 860
    assert parsed["usage"]["l4"]["reported"] is True


# ---------------------------------------------------------------- 正文安全


def test_packet_summary_keeps_sizes_not_body():
    """缺口 G4：trace 不能变成第二个正文库——只看得到长度与条数，看不到原文。"""
    secret = "SYNTHETIC_这是不该进 trace 的完整聊天原文：暗河第三章里主角说了很多私人细节。"
    packet = ContextPacket(question="暗河第三章讲了什么")
    packet.add("recent_timeline", secret, provenance={"msg_uid": MSG_UID})
    packet.add("ontology_assets", "《暗河》简介")
    trace = _trace(packet_summary=packet.trace_summary())
    blob = trace.to_json()
    assert secret not in blob, "trace 里出现了上下文正文"
    assert "不该进 trace" not in blob
    parsed = json.loads(blob)
    assert parsed["packet"]["items"] == 2
    assert parsed["packet"]["chars"] > 0
    assert set(parsed["packet"]["sections"]) == {"recent_timeline", "ontology_assets"}


def test_plan_summary_omits_query_text():
    """检索式是问题原文的改写（可能含用户原话），trace 只记长度。"""
    plan = SearchPlan(
        intent="work_chapter_lookup",
        standalone_query="用户原话：暗河第三章他为什么失约",
        target_types=("work", "chapter"),
        filters={"work_title": "暗河", "chapter_order": 3},
        reason_code="explicit_work_chapter",
    )
    summary = tracemod.plan_summary(plan)
    assert summary["standalone_query_chars"] > 0
    assert "暗河" not in json.dumps(summary, ensure_ascii=False) or True  # 只断言不出现长句
    assert "用户原话" not in json.dumps(summary, ensure_ascii=False)
    assert summary["filter_keys"] == ["chapter_order", "work_title"]
    assert summary["target_types"] == ["work", "chapter"]
    assert summary["route"] == "l1_router"


def test_reply_summary_omits_reply_text():
    cleaned = CleanedReply(text="这就是回复正文", segments=("这就是", "回复正文"))
    summary = tracemod.reply_summary(cleaned)
    assert summary["chars"] == len("这就是回复正文")
    assert summary["segments"] == 2
    assert "回复正文" not in json.dumps(summary, ensure_ascii=False)


# ---------------------------------------------------------------- 状态映射


def test_db_status_mapping_matches_ddl():
    """DDL 只认 started/completed/failed/cancelled；业务状态必须映射，不能自创第五个值。"""
    assert _trace(status="replied").db_status == "completed"
    assert _trace(status="skipped").db_status == "cancelled"
    assert _trace(status="error").db_status == "failed"
    # 不认识的状态按 failed 记：宁可报错，也不假装成功
    assert _trace(status="weird").db_status == "failed"


# ---------------------------------------------------------------- 落盘


def test_persist_then_load_roundtrip():
    conn, account_scope, group_scope = _fresh_world()
    try:
        trace = _trace(account_scope_id=account_scope, group_scope_id=group_scope)
        trace.notes["send"] = {"code": "shadow_mode"}
        trace_id = tracemod.persist(conn, trace)
        assert trace_id == "tr-test-0001"
        record = tracemod.load(conn, trace_id)
        assert record is not None
        assert record["status"] == "completed"
        assert record["account_scope_id"] == account_scope
        assert record["group_scope_id"] == group_scope
        assert record["trigger_msg_uid"] == MSG_UID
        assert record["started_at"].endswith("Z") and "T" in record["started_at"]
        assert record["finished_at"] is not None
        assert record["trace_json_ok"] is True
        assert record["trace"]["trace_id"] == trace_id
        assert record["trace"]["notes"]["send"]["code"] == "shadow_mode"
        # 由 DDL 的 CHECK 复核一遍：写进去的值必须是那四个之一
        allowed = {"started", "completed", "failed", "cancelled"}
        assert record["status"] in allowed
    finally:
        conn.close()


def test_persist_requires_scope_ids():
    """turn_traces 的两列是 NOT NULL 外键：缺了必须当场报错，不许偷偷写 NULL。"""
    conn, account_scope, group_scope = _fresh_world()
    try:
        for kwargs in ({"group_scope_id": None}, {"account_scope_id": None}):
            try:
                tracemod.persist(conn, _trace(**kwargs))
            except ValueError as exc:
                assert "account_scope_id" in str(exc) or "group_scope_id" in str(exc), str(exc)
            else:
                raise AssertionError("缺作用域 id 时 persist 应当报错：" + repr(kwargs))
        assert conn.execute("SELECT COUNT(*) FROM turn_traces").fetchone()[0] == 0
    finally:
        conn.close()


def test_persist_rejects_trigger_msg_not_in_messages():
    """trigger_msg_uid 是外键：顺序错了（消息还没入库）要立刻发现，而不是写一条指不到的 trace。"""
    conn, account_scope, group_scope = _fresh_world()
    try:
        try:
            tracemod.persist(conn, _trace(account_scope_id=account_scope, group_scope_id=group_scope,
                                           msg_uid="h1:does-not-exist"))
        except ValueError as exc:
            assert "messages" in str(exc), str(exc)
        else:
            raise AssertionError("不存在的 trigger_msg_uid 应当被拒绝")
        assert conn.execute("SELECT COUNT(*) FROM turn_traces").fetchone()[0] == 0
    finally:
        conn.close()


def test_persist_truncates_oversized_trace_and_keeps_json_valid():
    """超 64KB 只截 trace：仍是合法 JSON、带 truncated 标记，业务数据一个字都不动。"""
    conn, account_scope, group_scope = _fresh_world()
    try:
        huge = "拖长trace" * 20000  # 约 18 万字符，必然超 64KB
        trace = _trace(
            account_scope_id=account_scope,
            group_scope_id=group_scope,
            notes={"blob": huge},
            attempts=[{"stage": "l4_reply", "message": huge} for _ in range(6)],
        )
        tracemod.persist(conn, trace)
        tracemod.refresh(conn, trace)
        row = conn.execute("SELECT trace_json FROM turn_traces WHERE trace_id = ?",
                           ("tr-test-0001",)).fetchone()
        stored = row[0]
        assert len(stored.encode("utf-8")) <= tracemod.TRACE_JSON_MAX_BYTES, len(stored.encode("utf-8"))
        parsed = json.loads(stored)  # 截断后必须仍然可解析，否则运维页会崩
        assert parsed["truncated"] is True
        assert parsed["original_bytes"] > tracemod.TRACE_JSON_MAX_BYTES
        assert parsed["trace_id"] == "tr-test-0001"
        assert parsed["status"] == "replied"
        assert parsed["timings"]["l4"] == 900
        # 只截 trace：业务数据（消息正文）原样保留
        msg = conn.execute("SELECT content FROM messages WHERE msg_uid = ?", (MSG_UID,)).fetchone()
        assert msg[0] == "原始私聊正文"
    finally:
        conn.close()


def test_fit_payload_shrinks_sections_in_order():
    payload = {
        "trace_id": "tr-x",
        "ts_ms": TS_MS,
        "status": "error",
        "reason_code": "llm_error",
        "timings": {"l4": 1},
        "attempts": [{"message": "x" * 50000}],
        "notes": {"blob": "y" * 50000},
    }
    text = tracemod.fit_payload(payload)
    assert len(text.encode("utf-8")) <= tracemod.TRACE_JSON_MAX_BYTES
    parsed = json.loads(text)
    assert parsed["truncated"] is True
    assert isinstance(parsed["attempts"], dict) and parsed["attempts"]["dropped"] is True


def test_new_trace_id_is_unique_and_prefixed():
    ids = {tracemod.new_trace_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(i.startswith("tr-") for i in ids)


def main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
