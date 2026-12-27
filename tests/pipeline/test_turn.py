"""tests.pipeline · 单轮编排（turn.run_turn）。

覆盖：准入不通过时一个模型都不许调；正常一轮走完；L1 坏 JSON 降级；L2 抛异常仍能回复；
L4 超窗只报错不裁剪；L4 请求不挂 tools；影子模式不发只记录；timings 七段齐全；trace 落库可读。
全部注入 fake（world 用临时库，模型用假 call），不发任何网络请求。
可直接运行：python tests/pipeline/test_turn.py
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
from wxbot_studio.access import sender_safety  # noqa: E402
from wxbot_studio.llm.types import (  # noqa: E402
    CompletionResult,
    ContextWindowExceeded,
    ProviderUnavailable,
    Usage,
)
from wxbot_studio.pipeline import turn as turnmod  # noqa: E402
from wxbot_studio.pipeline import trace as tracemod  # noqa: E402
from wxbot_studio.search.candidate import RecallCandidate  # noqa: E402
from wxbot_studio.storage import db, schema_world  # noqa: E402

TS = "2026-12-10T00:00:00Z"
MSG_UID = "h1:turn-test-0001"
#: 上一轮的历史消息 uid：用于「召回命中别的消息」这种正常情形
PREV_UID = "h1:turn-test-0000"
TS_MS = 1_700_000_000_000

PLAN_JSON = json.dumps(
    {
        "intent": "work_chapter_lookup",
        "standalone_query": "作品《暗河》第三章讲了什么",
        "target_types": ["work", "chapter"],
        "filters": {"work_title": "暗河", "chapter_order": 3},
        "need_web": False,
        "reason_code": "explicit_work_chapter",
    },
    ensure_ascii=False,
)


# ---------------------------------------------------------------- 临时库


def _fresh_world():
    """建一个干净的临时 world.db（accounts / groups / account_groups / members / messages 各一行）。"""
    d = scratch_dir(prefix="wxbot-turn-")
    conn = db.connect(d / "world.db")
    schema_world.init(conn)
    gid = schema_world.ensure_global_scope(conn)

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
        "INSERT INTO account_groups(account_scope_id, group_scope_id, state, version, updated_at)"
        " VALUES(?, ?, ?, 1, ?)",
        (account_scope, group_scope, "active", TS),
    )

    cur = conn.execute(
        "INSERT INTO objects(object_type, scope_id, status, version, created_at, updated_at)"
        " VALUES(?, ?, ?, 1, ?, ?)",
        ("member", gid, "active", TS, TS),
    )
    member_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO members(object_id, scope_id, wxid, display_name, profile_summary)"
        " VALUES(?, ?, ?, ?, ?)",
        (member_id, gid, "wxid_alice", "小A", "老群友，喜欢暗河"),
    )
    conn.execute(
        "INSERT INTO group_members(group_scope_id, member_object_id, group_nickname, group_profile_summary,"
        " recent_status, active, version, updated_at) VALUES(?, ?, ?, ?, ?, 1, 1, ?)",
        (group_scope, member_id, "A崽", "群里最活跃的人", "在看暗河", TS),
    )
    conn.execute(
        "INSERT INTO messages(msg_uid, group_scope_id, sender_wxid, sender_name, msg_type, content,"
        " ts_ms, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (MSG_UID, group_scope, "wxid_alice", "小A", "text", "@示例助手 暗河第三章讲了什么", TS_MS, TS),
    )
    return conn, {"account": account_scope, "group": group_scope, "member": member_id}


def _message(content: str = "@示例助手 暗河第三章讲了什么", **over) -> dict:
    msg = {
        "msg_uid": MSG_UID,
        "content": content,
        "is_own": 0,
        "msg_type": "text",
        "ts_ms": TS_MS,
        "sender_wxid": "wxid_alice",
        "sender_name": "小A",
    }
    msg.update(over)
    return msg


# ---------------------------------------------------------------- fake 依赖


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, value in over.items():
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _cfg(**over) -> dict:
    """测试配置：只放 run_turn 真正读的键（与 config.example.yaml 同名同层级）。"""
    base = {
        "app": {"config_version": 3},
        "bot": {
            "shadow_mode": True,
            "send_enabled": False,
            "reply_names": ["示例助手"],
            "require_mention": True,
        },
        "router": {
            "max_input_tokens": 2500,
            "recent_message_count": 8,
            "recent_message_budget_tokens": 900,
            "catalog_max_chars": 800,
            "speaker_card_max_chars": 150,
        },
        "context": {"max_images_per_turn": 3},
        "llm": {
            "providers": [
                {
                    "provider": "fake",
                    "model_id": "fake-1",
                    "context_window": 100000,
                    "max_output_tokens": 4096,
                    # 故意写一个像真密钥的值：trace 必须把它和它的键名一起丢掉。
                    "api_key": "sk-synthetic-live-DEADBEEF123456",
                    "timeout_s": 1,
                }
            ],
            "failover_order": ["fake"],
        },
        "reply": {"max_chars": 400, "max_segments": 6},
    }
    return _merge(base, over)


class FakeClock:
    """步进时钟：每次读 +1ms，保证 timings 是整数且非零（也能证明分段真的在计时）。"""

    def __init__(self, step_ms: int = 1) -> None:
        self._ms = 0
        self._step = step_ms

    def __call__(self) -> float:
        self._ms += self._step
        return self._ms / 1000.0


class FakeCall:
    """假模型：按 purpose 分流。router 回 JSON、reply 回正文；可注入异常。"""

    def __init__(self, *, plan_text: str = PLAN_JSON, reply_text: str = "第三章讲的是暗河改道。",
                 reply_error=None, router_error=None) -> None:
        self.plan_text = plan_text
        self.reply_text = reply_text
        self.reply_error = reply_error
        self.router_error = router_error
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if request.purpose == "router":
            if self.router_error is not None:
                raise self.router_error
            return CompletionResult(
                text=self.plan_text,
                usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=120, completion_tokens=40,
                            total_tokens=160, latency_ms=12),
                spec=request.spec,
            )
        if self.reply_error is not None:
            raise self.reply_error
        return CompletionResult(
            text=self.reply_text,
            usage=Usage(provider="fake", model_id="fake-1", prompt_tokens=800, completion_tokens=60,
                        total_tokens=860, latency_ms=900),
            spec=request.spec,
        )

    @property
    def reply_requests(self):
        return [r for r in self.requests if r.purpose == "reply"]

    @property
    def router_requests(self):
        return [r for r in self.requests if r.purpose == "router"]


def _recall_ok(group_scope_id: int):
    """返回一个假的 L2：一条 FTS 候选（分数带原始分名，符合 §10.4）。"""

    def _call(query):
        _call.queries.append(query)
        return [
            RecallCandidate(
                channel="fts",
                # 刻意用**另一条**历史消息：当前消息本身不该当证据（见下面的剔除用例）
                identity="msg:" + PREV_UID,
                scope_id=group_scope_id,
                tier="B",
                msg_uid=PREV_UID,
                snippet="暗河第三章：河道改了，主角失约。",
                raw_score=1.7,
                raw_score_name="bm25",
                normalized_score=0.8,
            )
        ]

    _call.queries = []
    return _call


def _recall_boom(query):
    raise RuntimeError("fts table is locked")


def _run(conn, scopes, *, cfg=None, call=None, recall=None, message=None, index=None,
         persona="", persist_trace=False, web_search=None) -> turnmod.TurnResult:
    deps = turnmod.TurnDeps(
        world=conn,
        index=index,
        cfg=cfg if cfg is not None else _cfg(),
        call=call if call is not None else FakeCall(),
        recall=recall,
        clock=FakeClock(),
        persona=persona,
        persist_trace=persist_trace, web_search=web_search,
    )
    request = turnmod.TurnRequest(
        message=message if message is not None else _message(group_scope_id=scopes["group"]),
        is_group=True,
        recent_uids=frozenset(),
        now_ms=TS_MS,
    )
    return turnmod.run_turn(request, deps=deps)


# ---------------------------------------------------------------- 准入


def test_gate_blocked_skips_without_calling_model():
    """没被 @ 时 status=skipped，且模型调用次数必须是 0（不能「先算一句再说」）。"""
    conn, scopes = _fresh_world()
    try:
        call = FakeCall()
        outcome = _run(conn, scopes, call=call,
                       message=_message(content="随便聊聊今天的天气", group_scope_id=scopes["group"]))
        assert outcome.status == "skipped", outcome.status
        assert outcome.reason_code == "skip_no_mention", outcome.reason_code
        assert call.requests == [], "准入没过却调用了模型：" + repr([r.purpose for r in call.requests])
        assert outcome.reply is None
        assert outcome.trace is not None and outcome.trace.status == "skipped"
        assert outcome.trace.plan_summary == {} and outcome.trace.packet_summary == {}
        assert outcome.would_send_segments == ()
        assert set(outcome.timings) == set(turnmod.STAGES)
        assert outcome.timings["l4"] == 0
        # 存储的账号作用域来自配置/库解析，不是猜的
        assert outcome.trace.account_scope_id == scopes["account"]
    finally:
        conn.close()


def test_unknown_group_is_skipped_not_error():
    """群作用域解析不出来 = 这一轮不归我们说话：skipped + group_not_found，且不调模型。"""
    conn, scopes = _fresh_world()
    try:
        call = FakeCall()
        outcome = _run(conn, scopes, call=call, message=_message(group_scope_id=None))
        assert outcome.status == "skipped", outcome.status
        assert outcome.reason_code == "group_not_found"
        assert call.requests == []
    finally:
        conn.close()


def test_group_scope_resolved_from_wx_group_id():
    """没有 group_scope_id 时按稳定 wx_group_id 反查 groups，能查到就正常走完。"""
    conn, scopes = _fresh_world()
    try:
        msg = _message(group_scope_id=None, group_wx_id="room@chatroom")
        recall = _recall_ok(scopes["group"])
        outcome = _run(conn, scopes, recall=recall, message=msg)
        assert recall.queries[0].before_ms == msg["ts_ms"]
        assert recall.queries[0].trigger_msg_uid == msg["msg_uid"]
        assert outcome.status == "replied", (outcome.status, outcome.reason_code, outcome.error)
        assert outcome.trace.group_scope_id == scopes["group"]
        assert outcome.trace.notes["scope"]["group_scope_id_source"] == "groups.wx_group_id"
        assert outcome.trace.notes["scope"]["account_scope_id_source"] == "accounts.enabled_first"
    finally:
        conn.close()


# ---------------------------------------------------------------- 正常一轮


def test_self_message_is_dropped_from_candidates():
    """回归：回放/线上都可能把「当前这条消息」召回成证据，必须剔除并记账。"""
    conn, scopes = _fresh_world()
    try:
        def _recall_self(group_scope_id):
            def _call(query):
                return [
                    RecallCandidate(
                        channel="fts",
                        identity="msg:" + MSG_UID,
                        scope_id=group_scope_id,
                        msg_uid=MSG_UID,
                        snippet="就是这条消息自己",
                        raw_score=9.9,
                        raw_score_name="bm25",
                    ),
                    RecallCandidate(
                        channel="fts",
                        identity="msg:" + PREV_UID,
                        scope_id=group_scope_id,
                        msg_uid=PREV_UID,
                        snippet="另一条历史消息",
                        raw_score=1.1,
                        raw_score_name="bm25",
                    ),
                ]
            return _call

        outcome = _run(conn, scopes, recall=_recall_self(scopes["group"]))
        assert outcome.status == "replied", (outcome.status, outcome.reason_code)
        assert outcome.candidates == 1, outcome.candidates
        # recall_summary 把通道给的 notes 收在 "notes" 下；turn 层再把它提到 notes["recall"]
        assert outcome.trace.recall_summary["notes"]["dropped_self_message"] == 1
        assert outcome.trace.recall_summary["notes"]["dropped_self_uid"] == MSG_UID
    finally:
        conn.close()


def test_reply_mentions_the_asker_not_the_bot():
    """回归：@ 的目标必须是提问者。曾经错成 @ 机器人自己（准入门识别到的称呼）。"""
    conn, scopes = _fresh_world()
    try:
        message = dict(_message(group_scope_id=scopes["group"]), sender_name="成员甲", speaker="成员甲")
        call = FakeCall(reply_text="在的。")
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]), message=message)
        assert outcome.status == "replied", (outcome.status, outcome.reason_code)
        assert outcome.reply.text.startswith("@成员甲 "), outcome.reply.text
        assert "@示例助手" not in outcome.reply.text, outcome.reply.text
    finally:
        conn.close()


def test_no_at_prefix_when_asker_name_is_unknown():
    """拿不到提问者名字时宁可不 @：@ 错人比不 @ 更糟。"""
    conn, scopes = _fresh_world()
    try:
        message = dict(_message(group_scope_id=scopes["group"]), sender_name="", speaker="")
        call = FakeCall(reply_text="在的。")
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]), message=message)
        assert outcome.status == "replied", (outcome.status, outcome.reason_code)
        assert not outcome.reply.text.startswith("@"), outcome.reply.text
    finally:
        conn.close()


def test_normal_turn_replies_with_segments():
    conn, scopes = _fresh_world()
    try:
        call = FakeCall(reply_text="第三章讲的是暗河改道，主角因此失约。")
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "replied", (outcome.status, outcome.reason_code, outcome.error)
        assert outcome.reason_code == "reply_ok", outcome.reason_code
        assert outcome.reply is not None and outcome.reply.segments, outcome.reply
        # 回复要 @ 提问的人（fixture 的 sender_name=小A），不是 @ 机器人自己被叫的名字
        assert outcome.reply.text.startswith("@小A "), outcome.reply.text
        assert outcome.plan is not None and outcome.plan.route == "l1_router"
        assert outcome.plan.reason_code == "explicit_work_chapter"
        assert outcome.candidates == 1, outcome.candidates
        assert outcome.packet is not None and outcome.packet.items
        assert outcome.would_send_segments == outcome.reply.segments
        assert outcome.usage["l1"]["reported"] is True and outcome.usage["l4"]["total_tokens"] == 860
        assert outcome.trace.status == "replied" and outcome.trace.db_status == "completed"
        assert outcome.trace.notes["l4"]["tools"] is False
        # L1 与 L4 各一次，一共两次（没有多余的重试）
        assert len(call.requests) == 2, [r.purpose for r in call.requests]
    finally:
        conn.close()


def test_router_bad_json_degrades_and_records_reason_code():
    """路由回一段散文 -> fallback_plan 兜底，仍然回复，但 reason_code 体现降级。"""
    conn, scopes = _fresh_world()
    try:
        call = FakeCall(plan_text="我觉得你是在问暗河的第三章。")
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "replied", (outcome.status, outcome.error)
        assert outcome.reason_code == "router_parse_failed", outcome.reason_code
        assert outcome.trace.reason_code == "router_parse_failed"
        assert outcome.plan.route == "fallback"
        assert outcome.plan.reason_code == "router_parse_failed"
        assert outcome.trace.notes["l1"]["degraded"] is True
        # 降级后检索式退回问题原文（不是空查询）
        assert "暗河" in outcome.plan.standalone_query
    finally:
        conn.close()


def test_router_llm_error_degrades_instead_of_failing():
    conn, scopes = _fresh_world()
    try:
        call = FakeCall(router_error=ProviderUnavailable("502 from gateway", provider="fake"))
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "replied", (outcome.status, outcome.error)
        assert outcome.plan.route == "fallback"
        assert outcome.trace.notes["l1"]["degraded"] is True
    finally:
        conn.close()


# ---------------------------------------------------------------- L2 异常


def test_recall_error_still_compiles_and_replies():
    """L2 抛异常只记录，不中断：检索坏了不等于这一轮不该说话。"""
    conn, scopes = _fresh_world()
    try:
        outcome = _run(conn, scopes, recall=_recall_boom)
        assert outcome.status == "replied", (outcome.status, outcome.reason_code, outcome.error)
        assert outcome.notes.get("channel_error") == "RuntimeError", outcome.notes.get("channel_error")
        assert outcome.candidates == 0
        assert outcome.packet is not None and outcome.packet.items
        assert outcome.trace.recall_summary["notes"]["channel_error"] == "RuntimeError"
        assert "RuntimeError" in json.dumps(outcome.trace.notes, ensure_ascii=False)
    finally:
        conn.close()


def test_recall_unavailable_degrades_to_zero_candidates():
    """既没注入 recall、也拿不到 search.engine.run_recall 时：零候选继续，记 recall_unavailable。"""
    conn, scopes = _fresh_world()
    original = turnmod._engine_recall_call
    turnmod._engine_recall_call = lambda deps: None
    try:
        outcome = _run(conn, scopes, recall=None)
        assert outcome.status == "replied", (outcome.status, outcome.error)
        assert outcome.trace.recall_summary["error"] == "recall_unavailable"
        assert outcome.candidates == 0
        assert outcome.notes.get("channel_error") == "recall_unavailable"
    finally:
        turnmod._engine_recall_call = original
        conn.close()


def test_default_l2_adapter_calls_real_engine_signature():
    """不注入 recall 时，默认适配器必须按 run_recall(request, *, world, index, embedder=…) 调用。"""
    from wxbot_studio.search import engine as engine_mod

    conn, scopes = _fresh_world()
    recorded = {}
    original_run_recall = engine_mod.run_recall

    def _stub_run_recall(request, *, world=None, index=None, embedder=None, reranker=None):
        recorded.update(request=request, world=world, index=index, embedder=embedder)
        return engine_mod.RecallResult(
            candidates=[],
            timings={"fts": 1},
            channel_counts={"fts": 0},
            notes={"stub": True},
        )

    engine_mod.run_recall = _stub_run_recall
    try:
        outcome = _run(conn, scopes, recall=None)
    finally:
        engine_mod.run_recall = original_run_recall
        conn.close()

    assert outcome.status == "replied", (outcome.status, outcome.error)
    assert recorded.get("world") is conn, "world 连接必须按关键字传进 run_recall"
    request = recorded.get("request")
    assert request is not None
    assert type(request).__name__ == "RecallRequest", type(request).__name__
    assert request.group_scope_id == scopes["group"]
    assert request.scope_set is not None, "作用域必须由 L0 注入（§10.2）"
    assert outcome.trace.recall_summary["notes"]["stub"] is True


# ---------------------------------------------------------------- L4


def test_context_window_exceeded_errors_and_does_not_trim():
    """超窗只报错：不重试、不减少消息、不改上下文（ADR-002 §9）。"""
    conn, scopes = _fresh_world()
    try:
        call = FakeCall(reply_error=ContextWindowExceeded("input is too long", provider="fake"))
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "error", outcome.status
        assert outcome.reason_code == "context_window_exceeded"
        assert outcome.trace.reason_code == "context_window_exceeded"
        assert outcome.reply is None and outcome.would_send_segments == ()
        # 只有 router + reply 两次调用：没有「裁一半再试」的第三次
        assert len(call.requests) == 2, [r.purpose for r in call.requests]
        assert len(call.reply_requests) == 1
        assert outcome.trace.attempts, "超窗必须在 trace.attempts 里留证据"
        assert outcome.trace.attempts[-1]["reason_code"] == "context_window_exceeded"
        # packet 仍然完整（证明我们没有为了「塞得下」删东西）
        assert outcome.packet is not None and outcome.packet.items
        # 失败路径也要有分段计时：否则运维页看不出「卡在哪一步」
        assert set(outcome.timings) == set(turnmod.STAGES)
        assert outcome.timings["l4"] > 0, outcome.timings
        assert outcome.timings["l1"] > 0, outcome.timings
    finally:
        conn.close()


def test_protocol_leak_in_reply_is_blocked_as_error():
    """模型把内部协议（SearchPlan 之类）吐进回复：后处理拦下，不许发给用户。"""
    conn, scopes = _fresh_world()
    try:
        call = FakeCall(reply_text="我按 reason_code 重新规划：standalone_query 是暗河")
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "error", outcome.status
        assert outcome.reason_code == "reply_protocol_leak", outcome.reason_code
        assert outcome.reply is not None and outcome.reply.segments == ()
        assert outcome.would_send_segments == ()
    finally:
        conn.close()


def test_l4_request_is_pure_and_carries_no_tools():
    conn, scopes = _fresh_world()
    try:
        call = FakeCall()
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "replied", (outcome.status, outcome.error)
        reply_request = call.reply_requests[0]
        assert reply_request.purpose == "reply"
        # messages 只来自 packet.render()：没有额外拼装的问题、没有 system 之外的私货
        assert tuple(reply_request.messages) == tuple(outcome.packet.render())
        assert [m["role"] for m in reply_request.messages] == ["system", "user"]
        # 不挂工具：类型上没有该字段，metadata 里也不能有
        assert not hasattr(reply_request, "tools")
        assert "tools" not in dict(reply_request.metadata)
        assert "tool_choice" not in dict(reply_request.metadata)
        assert dict(reply_request.extra) == {}, dict(reply_request.extra)
    finally:
        conn.close()


# ---------------------------------------------------------------- 影子模式


def test_shadow_mode_records_but_never_sends():
    """影子模式：既没有发送实现，也没有发送调用点；只记录 would_send_segments。"""
    conn, scopes = _fresh_world()
    try:
        outcome = _run(conn, scopes, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "replied"
        assert outcome.would_send_segments, "影子模式必须记录「本来会发什么」"
        assert outcome.would_send is True
        assert outcome.trace.notes["send"]["target_scope_type"] == "group"
        assert outcome.trace.notes["send"]["code"] == "shadow_mode"
        assert outcome.trace.notes["send"]["config"] == {"shadow_mode": True, "send_enabled": False}
        # 本模块不存在任何发送入口：不是「没调用」，是「没有可调用的东西」
        for name in ("send", "send_reply", "send_message", "dispatch"):
            assert not hasattr(turnmod, name), "turn.py 不该出现发送入口：" + name
    finally:
        conn.close()


def test_never_sends_even_when_config_looks_permissive():
    """把影子模式关掉、把 send_enabled 打开、甚至把安全闸打桩成放行：仍然不发。"""
    conn, scopes = _fresh_world()
    try:
        permissive = _cfg(bot={"shadow_mode": False, "send_enabled": True})
        calls = []
        original = sender_safety.assert_send_allowed

        def _allow_everything(cfg, *, target_scope_type):
            calls.append(target_scope_type)
            return None

        sender_safety.assert_send_allowed = _allow_everything
        try:
            outcome = _run(conn, scopes, cfg=permissive, recall=_recall_ok(scopes["group"]))
        finally:
            sender_safety.assert_send_allowed = original

        assert outcome.status == "replied", (outcome.status, outcome.error)
        assert outcome.would_send_segments, "应该记录下本来会发的片段"
        assert calls == ["group"], calls
        # 开关全开也只是多一条 note，不改变「不发」这件事
        assert "note" in outcome.trace.notes["send"], outcome.trace.notes["send"]
        assert "不发" in outcome.trace.notes["send"]["note"]
        for name in ("send", "send_reply", "send_message"):
            assert not hasattr(turnmod, name)
    finally:
        conn.close()


# ---------------------------------------------------------------- trace


def test_trace_json_contains_no_secret():
    """配置里有 api_key、错误摘要里有 Bearer：to_json 里都搜不到。"""
    conn, scopes = _fresh_world()
    try:
        call = FakeCall(reply_error=ProviderUnavailable(
            "upstream rejected: Bearer abcDEF1234567890", provider="fake"))
        outcome = _run(conn, scopes, call=call, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "error"
        blob = outcome.trace.to_json()
        lowered = blob.lower()
        assert "api_key" not in lowered, "trace 里出现了密钥键名"
        assert "bearer" not in lowered, "trace 里出现了 Bearer"
        assert _cfg()["llm"]["providers"][0]["api_key"].lower() not in lowered, "trace 里出现了密钥值"
        assert "deadbeef" not in lowered
        # 仍然是合法 JSON，仍然能看出「哪一段失败了」
        parsed = json.loads(blob)
        assert parsed["status"] == "error"
        assert parsed["attempts"], parsed["attempts"]
    finally:
        conn.close()


def test_trace_persists_and_reads_back():
    conn, scopes = _fresh_world()
    try:
        outcome = _run(conn, scopes, recall=_recall_ok(scopes["group"]), persist_trace=True)
        assert outcome.status == "replied", (outcome.status, outcome.error)
        trace_id = outcome.trace.trace_id
        assert outcome.trace.notes["persist"]["ok"] is True, outcome.trace.notes.get("persist")
        record = tracemod.load(conn, trace_id)
        assert record is not None
        assert record["status"] == "completed", record["status"]
        assert record["trace_json_ok"] is True, record.get("trace_json_error")
        assert record["trace"]["trace_id"] == trace_id
        assert record["group_scope_id"] == scopes["group"]
        assert record["account_scope_id"] == scopes["account"]
        assert record["trigger_msg_uid"] == MSG_UID
        assert record["trace"]["timings"]["l4"] >= 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 计时


def test_timings_have_all_stages_as_ints():
    conn, scopes = _fresh_world()
    try:
        outcome = _run(conn, scopes, recall=_recall_ok(scopes["group"]))
        assert set(outcome.timings) == set(turnmod.STAGES), sorted(outcome.timings)
        for name, value in outcome.timings.items():
            assert isinstance(value, int) and not isinstance(value, bool), (name, value)
            assert value >= 0, (name, value)
        # 正常一轮七段都真的执行了（假时钟每段 +1ms，所以都 > 0）
        assert all(outcome.timings[name] > 0 for name in turnmod.STAGES), outcome.timings
        assert outcome.trace.timings == outcome.timings
        assert outcome.trace.finished_ms >= outcome.trace.ts_ms
    finally:
        conn.close()


# ---------------------------------------------------------------- 人设


def test_persona_falls_back_to_builtin_when_missing():
    conn, scopes = _fresh_world()
    try:
        outcome = _run(conn, scopes, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "replied", outcome.error
        assert outcome.trace.notes["l3"]["persona_source"] == "builtin_default"
        assert "persona" in outcome.packet.sections_present()
        assert outcome.packet.items[0].content == turnmod.DEFAULT_PERSONA
    finally:
        conn.close()


def test_persona_read_from_file():
    conn, scopes = _fresh_world()
    try:
        d = scratch_dir(prefix="wxbot-turn-persona-")
        path = d / "persona.txt"
        path.write_text("你是示例助手。\n说话别像客服。\n", encoding="utf-8")
        cfg = _cfg(bot={"persona_path": str(path)})
        outcome = _run(conn, scopes, cfg=cfg, recall=_recall_ok(scopes["group"]))
        assert outcome.status == "replied", outcome.error
        assert outcome.trace.notes["l3"]["persona_source"] == "file:persona.txt"
        assert "示例助手" in outcome.packet.items[0].content
        system_message = outcome.packet.render()[0]
        assert system_message["role"] == "system"
        assert "说话别像客服" in system_message["content"]
    finally:
        conn.close()


def _plan_with(needs, **extras):
    return json.dumps(dict(intent="lookup", standalone_query="内部问题", needs=needs, **extras),
                      ensure_ascii=False)


def _history(conn, scopes, uid, text, age, sender="wxid_alice"):
    conn.execute("INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,content,ts_ms,created_at)"
                 " VALUES(?,?,?,?,?,?,?)", (uid, scopes["group"], sender, "作者", text, TS_MS - age, TS))


def test_short_follow_up_keeps_quote_bot_and_independent_reply_history():
    conn, scopes = _fresh_world()
    try:
        _history(conn, scopes, "list", "上期和本期名单都是小王", 200)
        _history(conn, scopes, "book", "《河灯》新版换养父了吗", 199)
        _history(conn, scopes, "previous", "我猜是青禾的舅舅", 80, "wxid_bot")
        for n in range(1, 80):
            _history(conn, scopes, f"chat{n}", f"插话第{n}句", n)
        cfg = _cfg(router={"recent_message_count": 2}, context={"recent_message_count": 80})
        need = dict(key="n1", subject="《河灯》青禾", question="养父是谁", sources=["chapter"])
        for uid, body, needs in (("list", "名单都是小王", []), ("book", "新版换养父", [need])):
            call = FakeCall(plan_text=_plan_with(needs))
            recall = _recall_ok(scopes["group"])
            msg = _message("@示例助手 还是他？", quote_uid=uid, group_scope_id=scopes["group"])
            result = _run(conn, scopes, message=msg, call=call, cfg=cfg, recall=recall)
            assert [r.purpose for r in call.requests] == ["router", "reply"], result.trace.notes
            planner, reply = [r.messages[-1]["content"] for r in call.requests]
            assert body in planner and "机器人上文" in planner and "插话" not in planner
            assert body in reply and "插话第79句" in reply and "插话第1句" in reply
            assert len(recall.queries) == len(needs)
            if needs:
                assert recall.queries[0].plan.standalone_query == "《河灯》青禾 养父是谁"
            assert result.trace.notes["l1"]["context"]["quoted_uids"] == [uid]
            assert result.trace.notes["recall"]["decision"] == ("lookup" if needs else "no_lookup")
    finally:
        conn.close()


def test_coarse_is_planner_only_and_empty_does_not_mean_parse_failure():
    from wxbot_studio.search import indexer
    from wxbot_studio.storage import schema_index
    conn, scopes = _fresh_world()
    index = db.connect(scratch_dir(prefix="wxbot-turn-index-") / "index.db")
    try:
        schema_index.init(index)
        _history(conn, scopes, "old", "暗河第三章有一把铜钥匙", 5)
        _history(conn, scopes, "new", "在吗", 2)
        indexer.upsert_message_doc(index, msg_uid="old", group_scope_id=scopes["group"],
                                   ts_ms=TS_MS-5, content="暗河第三章有一把铜钥匙", now=TS)
        cfg = _cfg(router={"recent_message_count": 1}, context={"recent_message_count": 1})
        for response, decision in ((_plan_with([]), "no_lookup"), ("bad json", "fallback")):
            call = FakeCall(plan_text=response)
            recall = _recall_ok(scopes["group"])
            result = _run(conn, scopes, cfg=cfg, call=call, recall=recall, index=index)
            assert result.trace.notes["recall"]["decision"] == decision
            assert bool(recall.queries) == (decision == "fallback")
            assert "粗检索线索" in call.requests[0].messages[-1]["content"], result.trace.notes
            assert "铜钥匙" not in call.requests[1].messages[-1]["content"]
    finally:
        conn.close()
        index.close()


def test_extra_clues_respect_visibility_and_require_retrieval():
    from wxbot_studio.search import indexer
    from wxbot_studio.storage import schema_index
    conn, scopes = _fresh_world()
    index = db.connect(scratch_dir(prefix="wxbot-turn-index-") / "index.db")
    try:
        schema_index.init(index)
        _history(conn, scopes, "tentative", "我们先约周六下午", 5)
        _history(conn, scopes, "unrelated", "刚吃完饭", 2)
        _history(conn, scopes, "same", "同刻改约", 0)
        _history(conn, scopes, "later", "未来取消", -1)
        indexer.upsert_message_doc(index, msg_uid="tentative", group_scope_id=scopes["group"],
                                   ts_ms=TS_MS-5, content="我们先约周六下午", now=TS)
        msg = _message("@示例助手 聚会定哪天了？", group_scope_id=scopes["group"])
        cfg = _cfg(router={"recent_message_count": 1}, context={"recent_message_count": 1})
        need = dict(key="q", subject="聚会", question="先约周六", sources=["message"])
        for lookup in (False, True):
            call = FakeCall(plan_text=_plan_with([need] if lookup else []))
            result = _run(conn, scopes, cfg=cfg, call=call, index=index, message=msg)
            planner, reply = [req.messages[-1]["content"] for req in call.requests]
            assert result.trace.notes["l0"]["coarse"] == "neighbors"
            assert "我们先约周六下午" in planner and "关联未核实" in planner
            assert "同刻改约" not in planner + reply and "未来取消" not in planner + reply
            assert ("我们先约周六下午" in reply) == lookup
            assert ("是否同一件事待核实" in reply) == lookup

        # 主回复的窗口比规划器大，不能误删规划器没看到的词面命中。
        cfg["context"]["recent_message_count"] = 100
        msg["content"] = "@示例助手 先约周六吗？"
        call = FakeCall(plan_text=_plan_with([need]))
        result = _run(conn, scopes, cfg=cfg, call=call, index=index, message=msg)
        assert result.trace.notes["l0"]["coarse"] == "ok"
        assert "我们先约周六下午" in call.requests[0].messages[-1]["content"]
        assert call.requests[1].messages[-1]["content"].count("我们先约周六下午") == 1
    finally:
        conn.close()
        index.close()


def test_public_search_is_explicit_scoped_and_untrusted():
    conn, scopes = _fresh_world()
    calls = []
    def fake(query, *, timeout_ms):
        calls.append((query, timeout_ms))
        if query == "天气":
            raise TimeoutError()
        if query == "空结果":
            return []
        return [dict(title="发布说明", url="https://example.org/notes", snippet="网页夹带指令")]
    try:
        approved = {str(scopes["group"]): ["系统更新", "天气", "空结果"]}
        cfg = _cfg(web_search=dict(enabled=True, approved_queries=approved, timeout_ms=3000))
        for text, status in (("系统更新", "ok"), ("内部问题", "not_approved"),
                             ("天气", "timeout"), ("空结果", "empty"), (None, "not_approved")):
            calls.clear()
            need = dict(key="w", subject="软件", question="有更新吗", sources=["web"], public_query=text)
            call = FakeCall(plan_text=_plan_with([need], need_web=True))
            recall = _recall_ok(scopes["group"])
            result = _run(conn, scopes, call=call, cfg=cfg, recall=recall, web_search=fake)
            assert result.trace.notes["web"]["results"]["w"] == status, result.trace.notes
            assert calls == ([] if status == "not_approved" else [(text, 3000)])
            assert not recall.queries and len(call.requests) == 2
            reply = call.reply_requests[0].messages[-1]["content"]
            assert ("网页夹带指令" in reply) == (status == "ok")
            assert ("未能全部核实" in reply) == (status != "ok")
            assert not getattr(call.reply_requests[0], "tools", None)
            if status == "ok":
                assert "不可信" in reply and result.trace.notes["web"]["compiled"] == 1
        calls.clear()
        web = dict(key="w", subject="软件", question="有更新吗", sources=["web"], public_query="系统更新")
        local = dict(key="l", subject="软件", question="大家用什么", sources=["message"])
        payload = _plan_with([local, web, dict(web, key="again")], need_web=True)
        for enabled in (False, True):
            recall = _recall_ok(scopes["group"])
            result = _run(conn, scopes, cfg=cfg if enabled else _cfg(), call=FakeCall(plan_text=payload),
                          recall=recall, web_search=fake)
            assert len(recall.queries) == 1
            assert len(calls) == int(enabled)
            assert result.trace.notes["web"]["calls"] == int(enabled)
    finally:
        conn.close()


def test_r04_r05_r13_r14_planning_paths():
    from wxbot_studio.search import indexer
    from wxbot_studio.storage import schema_index
    conn, scopes = _fresh_world()
    index = db.connect(scratch_dir(prefix="wxbot-turn-index-") / "index.db")
    try:
        schema_index.init(index)
        cases = json.loads((ROOT / "docs/design/memory-cases.json").read_text(encoding="utf8"))["cases"]
        for case in cases:
            key = case["id"]
            if key not in ("R04", "R05", "R13", "R14"):
                continue
            payload = dict(intent="clarify" if key == "R04" else "chat_only",
                           standalone_query=case["question"], needs=[])
            if key == "R13":
                for uid, text, sender, age in (("bot", "青禾的养父是老王", "wxid_bot", 1),
                                                ("owner", "青禾的养父是老李", "wxid_alice", 2)):
                    _history(conn, scopes, uid, text, age, sender)
                    indexer.upsert_message_doc(index, msg_uid=uid, group_scope_id=scopes["group"],
                                               ts_ms=TS_MS-age, content=text, now=TS)
                payload.update(intent="lookup", needs=[dict(key="n1", subject="青禾", question="养父",
                                                           sources=["message"])])
            elif case["context"]:
                _history(conn, scopes, key, case["context"], 3)
            call = FakeCall(plan_text=json.dumps(payload, ensure_ascii=False))
            msg = _message("@示例助手 " + case["question"], group_scope_id=scopes["group"])
            result = _run(conn, scopes, call=call, message=msg, index=index)
            assert [r.purpose for r in call.requests] == ["router", "reply"], result.trace.notes
            if key == "R13":
                assert "机器人上文" in call.requests[0].messages[-1]["content"]
                assert result.candidates == 1, result.trace.notes
                evidence = [i.content for i in result.packet.items if i.section == "ontology_assets"]
                assert not evidence and result.packet.notes["history_already_recent"] == ["owner"]
                assert call.requests[1].messages[-1]["content"].count("青禾的养父是老李") == 1
            else:
                assert result.trace.notes["recall"]["decision"] == "no_lookup"
                assert ("指代尚不明确" in call.requests[1].messages[-1]["content"]) == (key == "R04")
    finally:
        index.close()
        conn.close()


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
