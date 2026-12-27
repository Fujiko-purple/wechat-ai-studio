"""R7 · 账号阶段参数经真实 run_turn / FailoverChain 的整轮断流备用回归。

仅使用临时合成库、计数替身与 tests/llm/test_streaming.py 的临时回环 HTTP 服务；
不调用真实模型、外网、默认服务、发送或迁移。生产实现不被本测试修改。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "src", ROOT / "tests", ROOT / "tests" / "pipeline", ROOT / "tests" / "llm"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import httpx  # noqa: E402

from test_streaming import (  # noqa: E402
    _DONE,
    _chunk,
    _end_chunks,
    _send_json,
    _start_sse,
    _write_chunk,
    stub_server,
)
from test_turn import _cfg as _turn_cfg, _fresh_world, _run  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.llm.failover import FailoverChain  # noqa: E402
from wxbot_studio.llm.providers import OpenAICompatClient  # noqa: E402
from wxbot_studio.pipeline import preferences  # noqa: E402
from wxbot_studio.search.candidate import RecallCandidate  # noqa: E402
from wxbot_studio.storage import worklog  # noqa: E402

ROUTER_MODEL = "planner-route-v1"
PRIMARY_MODEL = "reply-primary-v1"
BACKUP_MODEL = "reply-backup-v1"
PRIMARY_PART_A = "甲候选半截"
PRIMARY_PART_B = "答案不应出现"
PRIMARY_FRAGMENT = PRIMARY_PART_A + PRIMARY_PART_B
BACKUP_PART_A = "备用候选完整"
BACKUP_PART_B = "答复。"
BACKUP_TEXT = BACKUP_PART_A + BACKUP_PART_B
EXPECTED_REPLY = "@小A " + BACKUP_TEXT
PUBLIC_QUERY = "暗河 第三章 更新"

PRIMARY_TIMEOUTS = {
    "connect_s": 1.5,
    "first_response_s": 4.5,
    "stall_s": 2.5,
    "total_s": 13.0,
}
BACKUP_TIMEOUTS = {
    "connect_s": 5.5,
    "first_response_s": 9.5,
    "stall_s": 6.5,
    "total_s": 37.0,
}
TOOL_WIRE_KEYS = frozenset(("tools", "tool_choice", "functions", "function_call"))

PLAN_JSON = json.dumps(
    {
        "intent": "lookup",
        "standalone_query": "暗河第三章群内约定与更新",
        "need_web": True,
        "reason_code": "needs_local_and_public",
        "needs": [
            {
                "key": "local",
                "subject": "暗河第三章",
                "question": "群里怎么约定",
                "sources": ["message"],
            },
            {
                "key": "web",
                "subject": "暗河第三章",
                "question": "有没有更新",
                "sources": ["web"],
                "public_query": PUBLIC_QUERY,
            },
        ],
    },
    ensure_ascii=False,
)


def _responder(handler, payload):
    """Loopback OpenAI-compatible stand-in: one plan JSON, broken primary SSE, complete backup SSE."""
    model = payload.get("model") if isinstance(payload, dict) else ""
    if model == ROUTER_MODEL:
        if payload.get("stream"):
            _send_json(handler, 400, {"error": {"message": "planner expected non-streaming"}})
            return
        _send_json(
            handler,
            200,
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": PLAN_JSON},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 31,
                    "completion_tokens": 13,
                    "total_tokens": 44,
                },
            },
        )
        return
    if model == PRIMARY_MODEL:
        if not payload.get("stream"):
            _send_json(handler, 400, {"error": {"message": "primary expected streaming"}})
            return
        _start_sse(handler)
        _write_chunk(handler, _chunk(role="assistant"))
        _write_chunk(handler, _chunk(PRIMARY_PART_A))
        # Usage is only partially reported; no finish_reason and no [DONE] before EOF.
        _write_chunk(handler, _chunk(PRIMARY_PART_B, usage={"prompt_tokens": 17}))
        _end_chunks(handler)
        return
    if model == BACKUP_MODEL:
        if not payload.get("stream"):
            _send_json(handler, 400, {"error": {"message": "backup expected streaming"}})
            return
        _start_sse(handler)
        _write_chunk(handler, _chunk(role="assistant"))
        _write_chunk(handler, _chunk(BACKUP_PART_A))
        _write_chunk(handler, _chunk(BACKUP_PART_B))
        _write_chunk(handler, _chunk(finish="stop"))
        _write_chunk(
            handler,
            _chunk(
                choices_empty=True,
                usage={
                    "prompt_tokens": 800,
                    "completion_tokens": 37,
                    "total_tokens": 837,
                },
            ),
        )
        _write_chunk(handler, _DONE)
        _end_chunks(handler)
        return
    _send_json(handler, 404, {"error": {"message": "unexpected synthetic model"}})


def _stage_row(*, provider, model, timeout, window, output, effort, dimensions):
    return {
        "provider": provider,
        "model": model,
        "timeout": timeout,
        "window": window,
        "output": output,
        "effort": effort,
        "use_streaming": True if provider != "planner" else False,
        "connect_timeout_s": dimensions[0],
        "first_response_timeout_s": dimensions[1],
        "stall_timeout_s": dimensions[2],
    }


def _snapshot(outcome, seen, recall_queries, web_queries):
    payloads = [copy.deepcopy(entry["payload"]) for entry in seen]
    by_model = {payload.get("model"): payload for payload in payloads}
    attempts = copy.deepcopy(list(outcome.trace.attempts))
    reply_attempts = [attempt for attempt in attempts if attempt.get("stage") == "reply"]
    return {
        "status": outcome.status,
        "reason_code": outcome.reason_code,
        "error": outcome.error,
        "http_models": [payload.get("model") for payload in payloads],
        "plan_calls": sum(1 for payload in payloads if payload.get("model") == ROUTER_MODEL),
        "normal_recall_calls": len(recall_queries),
        "public_search_calls": len(web_queries),
        "web_trace_calls": outcome.trace.notes.get("web", {}).get("calls"),
        "planner_degraded": outcome.trace.notes.get("l1", {}).get("degraded"),
        "trace_usage": copy.deepcopy(outcome.trace.usage),
        "candidates": outcome.candidates,
        "reply_text": outcome.reply.text if outcome.reply is not None else None,
        "reply_segments": tuple(outcome.reply.segments) if outcome.reply is not None else (),
        "would_send_segments": tuple(outcome.would_send_segments),
        "l4_usage": copy.deepcopy(outcome.trace.usage.get("l4", {})),
        "l4_tools": outcome.trace.notes.get("l4", {}).get("tools"),
        "trace_json": outcome.trace.to_json(),
        "attempts": attempts,
        "reply_attempts": reply_attempts,
        "router_payload": by_model.get(ROUTER_MODEL, {}),
        "primary_payload": by_model.get(PRIMARY_MODEL, {}),
        "backup_payload": by_model.get(BACKUP_MODEL, {}),
    }


def _assert_contract(f):
    """All requested whole-turn invariants live here so negative controls exercise the same checks."""
    assert f["status"] == "replied", (f["status"], f["error"])
    assert f["error"] is None
    assert f["reason_code"] == "reply_ok", f["reason_code"]

    # Planning, normal recall and public search each execute exactly once; only the failed reply retries.
    assert f["http_models"] == [ROUTER_MODEL, PRIMARY_MODEL, BACKUP_MODEL], f["http_models"]
    assert f["plan_calls"] == 1, f["plan_calls"]
    assert f["normal_recall_calls"] == 1, f["normal_recall_calls"]
    assert f["public_search_calls"] == 1, f["public_search_calls"]
    assert f["web_trace_calls"] == 1, f["web_trace_calls"]
    assert f["planner_degraded"] is False
    assert f["trace_usage"]["l1"]["total_tokens"] == 44, f["trace_usage"]
    assert f["candidates"] == 2, "one local recall candidate plus one public result"
    assert f["router_payload"].get("stream") is not True

    # Only the complete backup body is returned; the streamed fragment from candidate one is nowhere.
    assert f["reply_text"] == EXPECTED_REPLY, f["reply_text"]
    assert f["reply_segments"] == (EXPECTED_REPLY,), f["reply_segments"]
    assert f["would_send_segments"] == (EXPECTED_REPLY,), f["would_send_segments"]
    assert BACKUP_TEXT in f["reply_text"]
    for leaked in (PRIMARY_FRAGMENT, PRIMARY_PART_A, "甲候选半截答案不应出现"):
        assert leaked not in f["reply_text"], leaked
        assert leaked not in f["trace_json"], "partial candidate body must not enter diagnostics"
        assert leaked not in " ".join(f["would_send_segments"]), leaked

    # The two reply attempts and their partial/unknown usage remain individually diagnosable.
    reply = f["reply_attempts"]
    assert len(reply) == 2, [a.get("provider") for a in reply]
    first, backup = reply
    assert [first.get("provider"), backup.get("provider")] == ["first", "backup"]
    assert [first.get("model_id"), backup.get("model_id")] == [PRIMARY_MODEL, BACKUP_MODEL]
    assert first["ok"] is False and backup["ok"] is True
    assert first["sent"] is True and first["executed"] is True
    assert first["reason_code"] == "stream_interrupted", first
    assert first["failure_kind"] == "stream_interrupted", first
    assert first["temporary"] is True, first
    assert first["partial_usage"] is True, first
    assert first["discarded_chars"] == len(PRIMARY_FRAGMENT), first
    assert first["usage"] == {"prompt_tokens": 17}, first["usage"]
    assert "completion_tokens" not in first["usage"] and "total_tokens" not in first["usage"]
    assert first["timeouts"] == PRIMARY_TIMEOUTS, first["timeouts"]
    assert first["timings"]["chunks"] >= 2, first["timings"]
    assert first["timings"]["completed"] is False, first["timings"]
    assert isinstance(first["latency_ms"], int) and first["latency_ms"] >= 0
    assert first["window"] == 50000 and first["max_output_tokens"] == 1200, first

    assert backup["sent"] is True and backup["executed"] is True
    assert backup["temporary"] is False and backup["partial_usage"] is False
    assert backup["reason_code"] in (None, "") and backup["failure_kind"] == "", backup
    assert backup["timeouts"] == BACKUP_TIMEOUTS, backup["timeouts"]
    assert backup["timings"]["completed"] is True, backup["timings"]
    assert backup["timings"]["chunks"] >= 2, backup["timings"]
    assert backup["usage"]["prompt_tokens"] == 800, backup["usage"]
    assert backup["usage"]["completion_tokens"] == 37, backup["usage"]
    assert backup["usage"]["total_tokens"] == 837, backup["usage"]
    assert backup["window"] == 70000 and backup["max_output_tokens"] == 1700, backup
    assert isinstance(backup["latency_ms"], int) and backup["latency_ms"] >= 0
    assert [a["stage"] for a in f["attempts"]] == ["router", "reply", "reply"]

    # Aggregated L4 usage is the successful backup only; unknown fields from the broken first body stay absent.
    assert f["l4_usage"]["reported"] is True
    assert f["l4_usage"]["total_tokens"] == 837, f["l4_usage"]
    assert f["l4_usage"]["prompt_tokens"] == 800 and f["l4_usage"]["completion_tokens"] == 37
    assert not any(key in first["usage"] for key in ("completion_tokens", "total_tokens"))

    # Each wire request uses its own position's parameters; no tool channel is attached to replies.
    primary, second, plan = f["primary_payload"], f["backup_payload"], f["router_payload"]
    assert primary.get("model") == PRIMARY_MODEL and second.get("model") == BACKUP_MODEL
    assert primary.get("stream") is True and primary.get("stream_options") == {"include_usage": True}
    assert second.get("stream") is True and second.get("stream_options") == {"include_usage": True}
    assert primary.get("max_tokens") == 1200, primary.get("max_tokens")
    assert second.get("max_tokens") == 1700, second.get("max_tokens")
    assert primary.get("thinking") == {"type": "disabled"} and "reasoning_effort" not in primary
    assert second.get("reasoning_effort") == "high" and "thinking" not in second
    for payload in (primary, second):
        assert not (TOOL_WIRE_KEYS & set(payload)), sorted(TOOL_WIRE_KEYS & set(payload))
    assert f["l4_tools"] is False
    assert plan.get("model") == ROUTER_MODEL


def _assert_negative_controls(snapshot):
    """Mutation controls on test-owned snapshots: each broken behavior must be caught, production untouched."""
    def rejected(name, mutate):
        broken = copy.deepcopy(snapshot)
        mutate(broken)
        try:
            _assert_contract(broken)
        except AssertionError:
            return
        raise AssertionError("negative control was not caught: " + name)

    rejected("both bodies concatenated", lambda b: (
        b.__setitem__("reply_text", b["reply_text"] + PRIMARY_FRAGMENT),
        b.__setitem__("reply_segments", (b["reply_text"],)),
        b.__setitem__("would_send_segments", (b["reply_text"],)),
    ))
    rejected("plan executed twice", lambda b: b["http_models"].append(ROUTER_MODEL))
    rejected("normal recall twice", lambda b: b.__setitem__("normal_recall_calls", 2))
    rejected("public search twice", lambda b: b.__setitem__("public_search_calls", 2))
    rejected("temporary partial marked complete", lambda b: b["reply_attempts"][0].__setitem__("temporary", False))
    rejected("partial_usage flag lost", lambda b: b["reply_attempts"][0].__setitem__("partial_usage", False))
    rejected("unknown completion reported as zero", lambda b: b["reply_attempts"][0]["usage"].__setitem__("completion_tokens", 0))
    rejected("backup uses primary timeouts", lambda b: b["reply_attempts"][1].__setitem__("timeouts", copy.deepcopy(PRIMARY_TIMEOUTS)))
    rejected("backup loses high effort", lambda b: b["backup_payload"].pop("reasoning_effort"))
    rejected("reply request attached tools", lambda b: b["primary_payload"].__setitem__("tools", []))
    rejected("trace carries partial body", lambda b: b.__setitem__("trace_json", b["trace_json"] + PRIMARY_FRAGMENT))
    rejected("L4 tools flag true", lambda b: b.__setitem__("l4_tools", True))
    rejected("wrong successful payload max tokens", lambda b: b["backup_payload"].__setitem__("max_tokens", 1200))


class StageStreamReplayTest(unittest.TestCase):
    def test_first_reply_stream_breaks_after_fragment_then_backup_completes_one_whole_turn(self):
        world, scope = _fresh_world()
        self.addCleanup(world.close)
        path = Path(world.execute("PRAGMA database_list").fetchone()[2])
        recall_queries = []
        web_queries = []

        def recall(query):
            recall_queries.append(query)
            return [
                RecallCandidate(
                    channel="fts",
                    identity="msg:stream-history-1",
                    scope_id=scope["group"],
                    tier="B",
                    msg_uid="stream-history-1",
                    snippet="群聊旧记录：暗河第三章的约定是河道改道，旧纪要仍在。",
                    raw_score=1.8,
                    raw_score_name="bm25",
                    normalized_score=0.9,
                )
            ]

        def public_search(query, *, timeout_ms):
            web_queries.append((query, timeout_ms))
            return [
                {
                    "title": "暗河更新公告",
                    "url": "https://example.org/notice",
                    "snippet": "公开更新说明：第三章补充了一段河道旧闻。",
                }
            ]

        router_row = _stage_row(
            provider="planner", model=ROUTER_MODEL,
            timeout=11, window=40000, output=1200, effort="low",
            dimensions=(2.0, 3.0, 4.0),
        )
        primary_row = _stage_row(
            provider="first", model=PRIMARY_MODEL,
            timeout=13, window=50000, output=1200, effort="off",
            dimensions=(1.5, 4.5, 2.5),
        )
        backup_row = _stage_row(
            provider="backup", model=BACKUP_MODEL,
            timeout=37, window=70000, output=1700, effort="high",
            dimensions=(5.5, 9.5, 6.5),
        )

        with stub_server(_responder) as (url, seen):
            raw = _turn_cfg(
                paths={"world_db": str(path)},
                bot={"persona": "合成测试角色，只根据已给材料回答。"},
                web_search={
                    "enabled": True,
                    "approved_queries": {str(scope["group"]): [PUBLIC_QUERY]},
                    "timeout_ms": 3000,
                },
            )
            raw["llm"] = {
                "providers": [
                    {
                        "provider": name,
                        "model_id": f"base-{name}",
                        "context_window": 100000,
                        "max_output_tokens": 4096,
                        "base_url": url,
                        "api_key": f"sk-synthetic-{name}",
                        "timeout_s": 21,
                    }
                    for name in ("planner", "first", "backup")
                ],
                "failover_order": ["first", "backup"],
            }
            cfg = Config(raw=raw, base_dir=path.parent)
            owner, _room = worklog.identity(world, scope["account"], scope["group"])
            active = dict(
                preferences.DEFAULTS,
                router=[router_row],
                reply=[primary_row, backup_row],
                capture=0,
            )
            worklog.save(path, owner, 0, "activate", active, "stream-replay")
            entries = preferences.providers(cfg)
            clients = []

            def client_factory(spec):
                del spec
                http = httpx.Client(trust_env=False, follow_redirects=False)
                client = OpenAICompatClient(client=http)
                clients.append(client)
                return client

            chain = FailoverChain(entries, list(entries), client_factory=client_factory)
            try:
                outcome = _run(
                    world,
                    scope,
                    cfg=cfg,
                    call=chain,
                    recall=recall,
                    web_search=public_search,
                    persist_trace=False,
                )
                snapshot = _snapshot(outcome, seen, recall_queries, web_queries)
                # Prove the invariant checker rejects broken test-owned evidence before asserting the real run.
                _assert_negative_controls(snapshot)
                _assert_contract(snapshot)
                self.assertEqual(chain.order, ("planner", "first", "backup"), "saved settings must not mutate base chain")
            finally:
                for client in clients:
                    client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
