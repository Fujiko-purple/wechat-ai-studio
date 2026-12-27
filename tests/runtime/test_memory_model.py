"""R6 记忆模型适配器回归：合成设置、注入客户端与回环 MockTransport，不联网、不发消息。"""

from __future__ import annotations

from contextlib import closing
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

sys.path[:0] = [str(Path(__file__).resolve().parents[2] / "src")]

from wxbot_studio.core.config import Config
from wxbot_studio.llm import catalog, routing
from wxbot_studio.llm.types import (
    CompletionResult,
    LLMError,
    ProviderBadResponse,
    ProviderUnavailable,
    Usage,
    resolve_streaming,
    resolve_timeouts,
)
from wxbot_studio.pipeline import preferences
from wxbot_studio.runtime import memory_drafts, memory_model
from wxbot_studio.runtime.memory_model import MemoryModelAdapter, MemoryModelError
from wxbot_studio.storage import db, schema_world, worklog

NOW = 1_700_000_000_000 + 86_400_000
TS = "2026-12-10T00:00:00Z"
BASE_A = "http://127.0.0.1:18063/v1"
BASE_B = "http://127.0.0.1:18064/v1"
ADMIN_PORT = 18899
CONTENT = "@示例助手 记住：小林每周三负责整理群精华，资料放群公告。"
QUOTE = "小林每周三负责整理群精华"
DEFAULT_USAGE = object()


def provider(name="svc-a", model="base-a", *, base_url=BASE_A, timeout_s=60, **more):
    raw = {
        "provider": name, "model_id": model, "context_window": 8192,
        "max_output_tokens": 2048, "base_url": base_url, "timeout_s": timeout_s,
    }
    raw.update(more)
    return raw


def routing_row(model, *, provider="svc-a", timeout=30, window=8192, output=2048, effort="default", **more):
    row = {
        "provider": provider, "model": model, "timeout": timeout,
        "window": window, "output": output, "effort": effort,
    }
    row.update(more)
    return row


def chain(*rows):
    result = []
    for row in rows:
        if isinstance(row, dict):
            result.append(row)
        else:
            provider_name, model, timeout_ms = row
            result.append({"provider": provider_name, "model": model, "timeout_ms": timeout_ms})
    return result


def judge_json(uid, quote=QUOTE, claim="群内约定小林每周三负责整理群精华", useful=True, skip=""):
    return json.dumps({"useful": useful, "skip_reason": skip,
                       "candidates": [{"claim": claim, "evidence": [uid], "quote": quote}] if useful else []},
                      ensure_ascii=False)


def draft_json(uid, term="群精华整理", meaning="每周三整理群精华"):
    return json.dumps({"items": [{
        "action": "create_object", "kind": "meme", "target": None,
        "fields": {"term": term, "meaning": meaning}, "evidence": [uid],
        "reason": "群内有明确约定", "positives": ["谁负责整理群精华？", "群精华什么时候整理？"],
        "negatives": ["今天星期几？"],
    }]}, ensure_ascii=False)


def ok_result(request, text, *, prompt_tokens=11, completion_tokens=7, latency_ms=5,
              finish_reason="stop", usage=DEFAULT_USAGE, temporary=False):
    if usage is DEFAULT_USAGE:
        usage = Usage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                      total_tokens=prompt_tokens + completion_tokens, latency_ms=latency_ms)
    return CompletionResult(text=text, usage=usage, spec=request.spec,
                            finish_reason=finish_reason, temporary=temporary)


class DummyClient:
    def __init__(self, handler=None):
        self.requests = []
        self.handler = handler

    @property
    def calls(self):
        return len(self.requests)

    def complete(self, request):
        self.requests.append(request)
        if self.handler is None:
            raise AssertionError("unexpected model call")
        return self.handler(request)


def standard_handler(request):
    payload = json.loads(request.messages[-1]["content"])
    if request.purpose == "screen":
        uid = payload["messages"][-1]["ref"]
        return ok_result(request, judge_json(uid), prompt_tokens=11, completion_tokens=7, latency_ms=5)
    if request.purpose == "curator":
        uid = payload["verified_claims"][0]["evidence"][0]
        return ok_result(request, draft_json(uid), prompt_tokens=13, completion_tokens=9, latency_ms=6)
    raise AssertionError("unexpected purpose " + str(request.purpose))


class SyntheticWorld:
    def __init__(self, case):
        self._tmp = tempfile.TemporaryDirectory(prefix="wxbot-memory-model-")
        case.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.path = self.tmp / "world.db"
        self.world = db.connect(self.path)
        case.addCleanup(self.world.close)
        schema_world.init(self.world)
        schema_world.ensure_global_scope(self.world)
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("account", "acct-1", TS))
        self.account = int(cur.lastrowid)
        self.world.execute("""INSERT INTO accounts(scope_id,account_id,subject_wxid,display_name,enabled,created_at,updated_at)
            VALUES(?,?,?,?,1,?,?)""", (self.account, "acct-1", "wxid_bot", "示例助手", TS, TS))
        cur = self.world.execute("INSERT INTO scopes(scope_type,scope_key,created_at) VALUES(?,?,?)",
                                 ("group", "room@chatroom", TS))
        self.room = int(cur.lastrowid)
        self.world.execute("""INSERT INTO groups(scope_id,wx_group_id,name,enabled,settings_json,created_at,updated_at)
            VALUES(?,?,?,1,?,?,?)""", (self.room, "room@chatroom", "测试群", "{}", TS, TS))
        self.world.execute("""INSERT INTO account_groups(account_scope_id,group_scope_id,state,version,updated_at)
            VALUES(?,?,'active',1,?)""", (self.account, self.room, TS))
        self.world.execute("""INSERT INTO runtime_channels(group_scope_id,account_scope_id,binding,stream_id,
            baseline_seq,baseline_key,updated_ms) VALUES(?,?,?,?,0,'baseline',?)""",
            (self.room, self.account, "binding-room", "stream-room", NOW))
        self.clock = NOW
        self.seq = 0


class Base(unittest.TestCase):
    def setUp(self):
        self.f = SyntheticWorld(self)
        self.world = self.f.world
        self.account = self.f.account
        self.room = self.f.room
        self.clock = self.f.clock
        self.t0 = self.clock + 100
        self.cfg = Config(
            raw={
                "admin": {"port": ADMIN_PORT},
                "llm": {"providers": [provider()]},
            },
            sources=(),
            base_dir=self.f.tmp,
        )
        self.owner = worklog.identity(self.world, self.account)

    def configure_memory(self, chains, *, params=None, rules=None, enabled=True, now=None):
        return memory_drafts.configure(
            self.world, self.account, self.room, enabled=enabled, params=params, rules=rules,
            chains=chains, now=self.clock - 10 if now is None else now,
        )

    def enqueue(self, content=CONTENT):
        self.f.seq += 1
        seq = self.f.seq
        stamp = self.clock + seq
        uid = "model-msg-%04d" % seq
        self.world.execute("""INSERT INTO messages(msg_uid,group_scope_id,sender_wxid,sender_name,msg_type,content,ts_ms,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (uid, self.room, "wxid_alice", "小A", "text", content, stamp - 1000, TS))
        cur = self.world.execute("""INSERT INTO runtime_turns(account_scope_id,group_scope_id,msg_uid,source_seq,status,
            reason,trace_id,part_count,created_ms,updated_ms) VALUES(?,?,?,?,'confirmed','',?,1,?,?)""",
            (self.account, self.room, uid, seq, "trace-" + uid, stamp, stamp))
        turn_id = int(cur.lastrowid)
        digest = worklog.digest(["text", "回复：" + uid])
        self.world.execute("""INSERT INTO runtime_receipts(turn_id,part_no,kind,content_digest,delivery_key,status,updated_ms)
            VALUES(?,1,'text',?,?,'confirmed',?)""", (turn_id, digest, "dk-" + uid, stamp))
        result = memory_drafts.on_delivery_confirmed(self.world, turn_id, now=stamp)
        self.assertEqual(result["status"], "queued", result)
        return {"event_id": result["event"]["event_id"], "turn_id": turn_id, "uid": uid, "stamp": stamp}

    def claim(self, event, *, token="lease-1", lease_ms=60000, now=None):
        base = self.t0 if now is None else now
        with worklog.open_work(self.f.path, write=True) as log:
            changed = log.execute("""UPDATE memory_jobs SET status='running',lease_token=?,lease_until_ms=?,
                attempts=attempts+1,updated_ms=? WHERE event_id=? AND status='queued'""",
                (token, base + lease_ms, self.t0, event["event_id"])).rowcount
        self.assertEqual(changed, 1)
        event = dict(event, lease_token=token, lease_until_ms=base + lease_ms)
        return event

    def make_request(self, event, stage="judge", index=0, **over):
        state = memory_drafts.status(self.world, self.account, self.room)
        entry = state["chains"][stage][index]
        body = {
            "purpose": "memory-review", "stage": stage, "candidate_index": index,
            "provider": entry["provider"], "model": entry["model"], "timeout_ms": entry["timeout_ms"],
            "messages": [
                {"role": "system", "content": "只输出 JSON 对象。"},
                {"role": "user", "content": json.dumps({"task": "memory-review", "event": event["event_id"]}, ensure_ascii=False)},
            ],
            "temperature": state["params"]["temperature"],
            "max_output_tokens": state["params"]["max_output_tokens"],
            "response_format": {"type": "json_object"},
            "event_id": event["event_id"], "turn_id": event["turn_id"],
            "config_revision": state["revision"],
            "account_scope_id": self.account, "group_scope_id": self.room,
            "remaining_ms": 50000,
        }
        body.update(over)
        return body

    def apply_profile(self, *, screen=(), curator=(), links=None, action="activate"):
        with worklog.open_work(self.f.path) as log:
            active = worklog.revision(log, self.owner)
        previous = (active or {}).get("revision", 0)
        value = {**preferences.DEFAULTS, "links": dict(links or {}),
                 "screen": list(screen), "curator": list(curator)}
        return worklog.save(self.f.path, self.owner, previous, action, value, "test-basis")

    def add_managed(self, name, *, version=1, enabled=True, settings=None, protected=b"", address=BASE_A, model="managed-default"):
        info = settings or {"address": address, "model": model, "timeout": 55, "window": 8192, "output": 1024}
        with worklog.open_work(self.f.path, write=True) as log:
            log.execute("INSERT INTO studio_services(owner,name,version,kind,enabled,settings,protected) VALUES(?,?,?,?,?,?,?)",
                        (self.owner, name, version, "model", int(enabled), json.dumps(info, ensure_ascii=False), protected))

    def adapter(self, client, **kw):
        kw.setdefault("now", lambda: self.t0)
        kw.setdefault("monotonic", lambda: 100.0)
        return MemoryModelAdapter(self.cfg, self.f.path, client=client, **kw)


class BindingAndRequestTests(Base):
    def test_judge_and_draft_use_server_chain_and_return_json_text_with_usage(self):
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 20000)),
                               "draft": chain(("svc-a", "draft-m", 25000))})
        event = self.claim(self.enqueue())
        fake = DummyClient(lambda request: (
            ok_result(request, judge_json(event["uid"]), prompt_tokens=3, completion_tokens=5, latency_ms=6)
            if request.purpose == "screen" else
            ok_result(request, draft_json(event["uid"]), prompt_tokens=8, completion_tokens=9, latency_ms=10)))
        with self.adapter(fake) as adapter:
            judging = self.make_request(event, "judge", address="https://evil.invalid/v1",
                                        base_url="https://evil.invalid/v1")
            judged = adapter(judging)
            drafted = adapter(self.make_request(event, "draft"))
        self.assertEqual(judged, {"text": judge_json(event["uid"]),
                                  "usage": {"prompt_tokens": 3, "completion_tokens": 5,
                                            "total_tokens": 8, "latency_ms": 6}})
        self.assertEqual(drafted, {"text": draft_json(event["uid"]),
                                   "usage": {"prompt_tokens": 8, "completion_tokens": 9,
                                             "total_tokens": 17, "latency_ms": 10}})
        self.assertEqual(fake.calls, 2)
        first, second = fake.requests
        self.assertEqual((first.purpose, first.spec.name, first.spec.model_id), ("screen", "svc-a", "judge-m"))
        self.assertEqual((second.purpose, second.spec.name, second.spec.model_id), ("curator", "svc-a", "draft-m"))
        self.assertEqual(first.spec.base_url, BASE_A)
        self.assertNotIn("evil.invalid", str(first.spec.public()))
        self.assertEqual(first.messages, tuple(dict(m) for m in judging["messages"]))
        self.assertEqual((first.temperature, first.max_output_tokens), (0.0, 1200))
        self.assertEqual(dict(first.extra), {"response_format": {"type": "json_object"}})

    def test_request_mismatch_and_tamper_are_refused_without_outbound(self):
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 20000)),
                               "draft": chain(("svc-a", "draft-m", 20000))})
        event = self.claim(self.enqueue())
        base = self.make_request(event, "judge")
        fake = DummyClient()
        cases = [
            ({"provider": "svc-other"}, "candidate_mismatch"),
            ({"model": "other-model"}, "candidate_mismatch"),
            ({"candidate_index": 4}, "candidate_mismatch"),
            ({"candidate_index": -1}, "request_invalid"),
            ({"config_revision": base["config_revision"] + 1}, "settings_changed"),
            ({"event_id": "mse_other"}, "event_invalid"),
            ({"turn_id": event["turn_id"] + 1}, "event_invalid"),
            ({"account_scope_id": 999999}, "scope_denied"),
            ({"group_scope_id": 999999}, "scope_denied"),
            ({"temperature": 1.5}, "request_invalid"),
            ({"max_output_tokens": 77}, "request_invalid"),
            ({"remaining_ms": 0}, "deadline_exceeded"),
            ({"remaining_ms": -5}, "deadline_exceeded"),
            ({"timeout_ms": 0}, "request_invalid"),
            ({"messages": []}, "request_invalid"),
            ({"stage": "other"}, "request_invalid"),
        ]
        for change, code in cases:
            with self.subTest(change=change):
                request = dict(base, **change)
                with self.adapter(fake) as adapter:
                    with self.assertRaises(MemoryModelError) as caught:
                        adapter(request)
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(fake.calls, 0)

    def test_injected_provider_is_rejected_before_outbound(self):
        self.configure_memory({"judge": chain(("injected", "memory-judge", 30000)),
                               "draft": chain(("injected", "memory-draft", 30000))})
        event = self.claim(self.enqueue())
        fake = DummyClient()
        with self.adapter(fake) as adapter:
            with self.assertRaises(MemoryModelError) as caught:
                adapter(self.make_request(event, "judge"))
        self.assertEqual(caught.exception.code, "injected_not_supported")
        self.assertEqual(fake.calls, 0)


class AuthorizationAndStateTests(Base):
    def _ready(self):
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 20000)),
                               "draft": chain(("svc-a", "draft-m", 20000))})
        return self.claim(self.enqueue())

    def test_revoked_account_refuses_followup_outbound(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")
        with self.adapter(fake) as adapter:
            self.assertEqual(adapter(request), {"text": "{}", "usage": {"prompt_tokens": 11, "completion_tokens": 7,
                                               "total_tokens": 18, "latency_ms": 5}})
            self.world.execute("UPDATE accounts SET enabled=0 WHERE scope_id=?", (self.account,))
            with self.assertRaises(MemoryModelError) as caught:
                adapter(request)
        self.assertEqual(caught.exception.code, "scope_denied")
        self.assertEqual(fake.calls, 1)

    def test_identity_rebind_refuses_followup_outbound(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")
        with self.adapter(fake) as adapter:
            adapter(request)
            self.world.execute("UPDATE accounts SET account_id='acct-rebound' WHERE scope_id=?", (self.account,))
            with self.assertRaises(MemoryModelError) as caught:
                adapter(request)
            self.assertEqual(caught.exception.code, "identity_changed")
            self.world.execute("UPDATE accounts SET account_id='acct-1' WHERE scope_id=?", (self.account,))
            self.world.execute("UPDATE groups SET wx_group_id='room-rebound@chatroom' WHERE scope_id=?", (self.room,))
            with self.assertRaises(MemoryModelError) as caught:
                adapter(request)
            self.assertEqual(caught.exception.code, "identity_changed")
        self.assertEqual(fake.calls, 1)

    def test_disabled_and_paused_settings_refuse_followup_outbound(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")
        with self.adapter(fake) as adapter:
            adapter(request)
            memory_drafts.configure(self.world, self.account, self.room, enabled=False, now=self.t0 + 2)
            with self.assertRaises(MemoryModelError) as caught:
                adapter(request)
        self.assertEqual(caught.exception.code, "settings_disabled")
        self.assertEqual(fake.calls, 1)

    def test_paused_settings_refuse_followup_outbound(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")
        with self.adapter(fake) as adapter:
            adapter(request)
            memory_drafts.set_paused(self.world, self.account, self.room, True, now=self.t0 + 2)
            with self.assertRaises(MemoryModelError) as caught:
                adapter(request)
        self.assertEqual(caught.exception.code, "settings_paused")
        self.assertEqual(fake.calls, 1)

    def test_changed_settings_revision_refuses_followup_outbound(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")
        with self.adapter(fake) as adapter:
            adapter(request)
            memory_drafts.configure(self.world, self.account, self.room, enabled=True,
                                    rules="只收录本人明确说明且可复用的约定。", now=self.t0 + 2)
            with self.assertRaises(MemoryModelError) as caught:
                adapter(request)
        self.assertEqual(caught.exception.code, "settings_changed")
        self.assertEqual(fake.calls, 1)

    def test_applied_account_profile_change_between_calls_refuses_outbound(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")
        with self.adapter(fake) as adapter:
            adapter(request)
            self.apply_profile(curator=[routing_row("draft-m", timeout=20, effort="high")])
            with self.assertRaises(MemoryModelError) as caught:
                adapter(self.make_request(event, "draft"))
        self.assertEqual(caught.exception.code, "target_changed")
        self.assertEqual(fake.calls, 1)
    def test_invalid_endpoint_and_destination_verification_failure_refuse_before_outbound(self):
        self.cfg.raw["llm"]["providers"] = [provider(base_url="http://127.0.0.1:8892/v1")]
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        original_endpoint = catalog.endpoint
        with patch.object(catalog, "endpoint", wraps=original_endpoint) as endpoint_mock:
            with self.adapter(fake) as adapter:
                with self.assertRaises(MemoryModelError) as caught:
                    adapter(self.make_request(event, "judge"))
        self.assertEqual(caught.exception.code, "destination_invalid")
        self.assertGreaterEqual(endpoint_mock.call_count, 1)
        self.assertEqual(fake.calls, 0)
        self.cfg.raw["llm"]["providers"] = [provider()]
        with patch.object(catalog, "verify_destination", side_effect=catalog.CatalogError("bad target")) as verify:
            with self.adapter(fake) as adapter:
                with self.assertRaises(MemoryModelError) as caught:
                    adapter(self.make_request(event, "judge"))
        self.assertEqual(caught.exception.code, "destination_invalid")
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(fake.calls, 0)


class AppliedChainInheritanceTests(Base):
    def test_same_position_same_service_model_inherits_four_params_and_effort(self):
        self.cfg.raw["llm"]["providers"] = [provider(
            timeout_s=60, use_streaming=True, connect_timeout_s=5.0,
            first_response_timeout_s=6.0, stall_timeout_s=7.0)]
        self.apply_profile(
            screen=[routing_row("judge-m", timeout=27, window=4096, output=512, effort="high",
                                use_streaming=False, connect_timeout_s=1.2,
                                first_response_timeout_s=2.3, stall_timeout_s=3.4)],
            curator=[routing_row("draft-m", timeout=31, window=4096, output=512, effort="off",
                                 use_streaming=True, connect_timeout_s=0.5,
                                 first_response_timeout_s=0.6, stall_timeout_s=0.7)],
        )
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 20000)),
                               "draft": chain(("svc-a", "draft-m", 25000))})
        event = self.claim(self.enqueue())
        fake = DummyClient(lambda request: ok_result(
            request, judge_json(event["uid"]) if request.purpose == "screen" else draft_json(event["uid"])))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge"))
            adapter(self.make_request(event, "draft"))
        judged, drafted = fake.requests
        self.assertIs(judged.spec.use_streaming, False)
        self.assertEqual((judged.spec.connect_timeout_s, judged.spec.first_response_timeout_s,
                          judged.spec.stall_timeout_s), (1.2, 2.3, 3.4))
        self.assertEqual(judged.extra.get("reasoning_effort"), "high")
        self.assertNotIn("thinking", judged.extra)
        self.assertEqual(judged.spec.timeout_s, 20.0)
        self.assertIs(resolve_streaming(judged), False)
        self.assertEqual(resolve_timeouts(judged).to_trace(),
                         {"connect_s": 1.2, "first_response_s": 2.3, "stall_s": 3.4, "total_s": 20.0})
        self.assertIs(drafted.spec.use_streaming, True)
        self.assertEqual((drafted.spec.connect_timeout_s, drafted.spec.first_response_timeout_s,
                          drafted.spec.stall_timeout_s), (0.5, 0.6, 0.7))
        self.assertEqual(drafted.extra.get("thinking"), {"type": "disabled"})
        self.assertNotIn("reasoning_effort", drafted.extra)
        self.assertEqual(drafted.spec.timeout_s, 25.0)
        self.assertIs(resolve_streaming(drafted), True)

    def test_other_service_position_or_model_never_borrows_applied_parameters(self):
        self.cfg.raw["llm"]["providers"] = [
            provider(timeout_s=60, use_streaming=True, connect_timeout_s=5.0,
                     first_response_timeout_s=6.0, stall_timeout_s=7.0),
            provider("svc-b", model="base-b", base_url=BASE_B, timeout_s=45, use_streaming=False,
                     connect_timeout_s=0.2, first_response_timeout_s=0.3, stall_timeout_s=0.4),
        ]
        self.apply_profile(
            screen=[routing_row("applied-a", provider="svc-a", timeout=9, effort="high",
                                use_streaming=False, connect_timeout_s=1.1,
                                first_response_timeout_s=1.2, stall_timeout_s=1.3)],
            curator=[
                routing_row("memory-b1", provider="svc-b", timeout=9, effort="high",
                            use_streaming=True, connect_timeout_s=3.1,
                            first_response_timeout_s=3.2, stall_timeout_s=3.3),
                routing_row("other-model", provider="svc-b", timeout=11, effort="low",
                            use_streaming=True, connect_timeout_s=4.1,
                            first_response_timeout_s=4.2, stall_timeout_s=4.3),
            ],
        )
        self.configure_memory({
            "judge": chain(("svc-b", "memory-b0", 12000)),
            "draft": chain(("svc-b", "d0", 9000), ("svc-b", "memory-b1", 14000)),
        })
        event = self.claim(self.enqueue())
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge", 0))
            adapter(self.make_request(event, "draft", 1))
        judged, drafted = fake.requests
        self.assertEqual((judged.purpose, judged.spec.name, judged.spec.model_id), ("screen", "svc-b", "memory-b0"))
        self.assertEqual(judged.spec.base_url, BASE_B)
        self.assertIs(judged.spec.use_streaming, False)
        self.assertEqual((judged.spec.connect_timeout_s, judged.spec.first_response_timeout_s,
                          judged.spec.stall_timeout_s), (0.2, 0.3, 0.4))
        self.assertNotIn("reasoning_effort", judged.extra)
        self.assertEqual(judged.spec.timeout_s, 12.0)
        self.assertEqual((drafted.purpose, drafted.spec.name, drafted.spec.model_id), ("curator", "svc-b", "memory-b1"))
        self.assertIs(drafted.spec.use_streaming, False)
        self.assertEqual((drafted.spec.connect_timeout_s, drafted.spec.first_response_timeout_s,
                          drafted.spec.stall_timeout_s), (0.2, 0.3, 0.4))
        self.assertNotIn("reasoning_effort", drafted.extra)
        self.assertNotIn("thinking", drafted.extra)
        self.assertEqual(drafted.spec.timeout_s, 14.0)


class ServiceAndSecretTests(Base):
    def test_managed_overlay_decrypts_only_used_services_and_pin_holds_no_secret(self):
        self.cfg.raw["llm"]["providers"] = []
        self.add_managed("svc-used", address=BASE_A, model="managed-used", protected=b"cipher-used")
        self.add_managed("svc-unused", address=BASE_B, model="managed-unused", protected=b"cipher-unused")
        self.configure_memory({"judge": chain(("svc-used", "managed-m", 20000)),
                               "draft": chain(("svc-used", "managed-d", 20000))})
        event = self.claim(self.enqueue())
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        seen = []

        def fake_unseal(cipher, binding):
            seen.append((cipher, binding))
            return "sk-managed-secret" if cipher == b"cipher-used" else "sk-unused-secret"

        with patch.object(catalog.local_secrets, "unseal", side_effect=fake_unseal):
            with self.adapter(fake) as adapter:
                adapter(self.make_request(event, "judge"))
                self.assertEqual(fake.requests[0].spec.api_key, "sk-managed-secret")
                self.assertEqual(fake.requests[0].spec.base_url, BASE_A)
                pinned = adapter._pinned
                self.assertIsNotNone(pinned)
                blob = json.dumps(pinned, ensure_ascii=False, default=str)
                self.assertNotIn("sk-managed-secret", blob)
                self.assertNotIn("cipher-used", blob)
            self.assertIsNone(adapter._pinned)
            self.assertIsNone(adapter.pinned_event_id)
            self.assertIsNone(adapter._client)
        self.assertEqual(fake.calls, 1)
        self.assertTrue(seen)
        self.assertEqual({cipher for cipher, _ in seen}, {b"cipher-used"})
        expected = catalog.binding(self.owner, "model", "svc-used", BASE_A)
        self.assertTrue(all(binding == expected for _, binding in seen))

    def test_service_version_change_between_candidates_refuses_further_outbound(self):
        self.add_managed("svc-b", address=BASE_B, model="managed-b", version=1)
        self.configure_memory({"judge": chain(("svc-a", "ja", 20000), ("svc-b", "jb", 20000)),
                               "draft": chain(("svc-a", "da", 20000))})
        event = self.claim(self.enqueue())
        fake = None

        def handle(request):
            if fake.calls == 1:
                with worklog.open_work(self.f.path, write=True) as log:
                    log.execute("UPDATE studio_services SET version=version+1 WHERE name='svc-b'")
                return ok_result(request, judge_json(event["uid"]))
            raise AssertionError("no further outbound expected")

        fake = DummyClient(handle)
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge", 0))
            with self.assertRaises(MemoryModelError) as caught:
                adapter(self.make_request(event, "judge", 1))
        self.assertEqual(caught.exception.code, "target_changed")
        self.assertEqual(fake.calls, 1)

    def test_service_change_between_candidates_blocks_backup_and_job_stops(self):
        self.add_managed("svc-b", address=BASE_B, model="managed-b", version=1)
        self.configure_memory({"judge": chain(("svc-a", "ja", 20000), ("svc-b", "jb", 20000)),
                               "draft": chain(("svc-a", "da", 20000))})
        event = self.enqueue()
        fake = None

        def handle(request):
            with worklog.open_work(self.f.path, write=True) as log:
                log.execute("UPDATE studio_services SET version=version+1 WHERE name='svc-b'")
            raise ProviderUnavailable("stub offline")

        fake = DummyClient(handle)
        with self.adapter(fake) as adapter:
            result = memory_drafts.process_pending(self.f.path, adapter, now=self.t0, limit=1, deadline_ms=5000)
        self.assertEqual(result["processed"], 1, result)
        self.assertEqual((result["results"][0]["status"], result["results"][0]["reason"]), ("failed", "judge_failed"))
        self.assertEqual(fake.calls, 1)
        self.assertEqual((fake.requests[0].spec.name, fake.requests[0].spec.model_id), ("svc-a", "ja"))
        job = memory_drafts.get_job(self.f.path, event["event_id"])
        self.assertEqual((job["status"], job["reason"]), ("failed", "judge_failed"))
        self.assertEqual(memory_drafts.list_drafts(self.world, self.account, self.room), [])


class PreSendRecheckTests(Base):
    def _ready(self):
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 20000)),
                               "draft": chain(("svc-a", "draft-m", 20000))})
        return self.claim(self.enqueue())

    def test_lease_expiry_during_destination_check_refuses_before_client(self):
        event = self._ready()
        now_state = {"t": self.t0}
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")

        def destination(url):
            self.assertEqual(url, BASE_A)
            now_state["t"] = event["lease_until_ms"] + 1

        with patch.object(catalog, "verify_destination", side_effect=destination) as verify:
            with self.adapter(fake, now=lambda: now_state["t"]) as adapter:
                with self.assertRaises(MemoryModelError) as caught:
                    adapter(request)
        self.assertEqual(caught.exception.code, "lease_expired")
        self.assertEqual(verify.call_count, 1)
        self.assertEqual(fake.calls, 0)

    def test_lease_generation_change_during_destination_check_refuses_before_client(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")

        def destination(url):
            with worklog.open_work(self.f.path, write=True) as log:
                log.execute("UPDATE memory_jobs SET lease_token='lease-next' WHERE event_id=?",
                            (event["event_id"],))

        with patch.object(catalog, "verify_destination", side_effect=destination):
            with self.adapter(fake) as adapter:
                with self.assertRaises(MemoryModelError) as caught:
                    adapter(request)
        self.assertEqual(caught.exception.code, "lease_changed")
        self.assertEqual(fake.calls, 0)

    def test_revocation_during_destination_check_refuses_before_client(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")

        def destination(url):
            self.world.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=? AND group_scope_id=?",
                               (self.account, self.room))

        with patch.object(catalog, "verify_destination", side_effect=destination):
            with self.adapter(fake) as adapter:
                with self.assertRaises(MemoryModelError) as caught:
                    adapter(request)
        self.assertEqual(caught.exception.code, "scope_denied")
        self.assertEqual(fake.calls, 0)

    def test_settings_change_during_destination_check_refuses_before_client(self):
        event = self._ready()
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        request = self.make_request(event, "judge")

        def destination(url):
            memory_drafts.configure(self.world, self.account, self.room, enabled=True,
                                    rules="只收录由本人明确说明且可复用的约定。", now=self.t0 + 3)

        with patch.object(catalog, "verify_destination", side_effect=destination):
            with self.adapter(fake) as adapter:
                with self.assertRaises(MemoryModelError) as caught:
                    adapter(request)
        self.assertEqual(caught.exception.code, "settings_changed")
        self.assertEqual(fake.calls, 0)


class TimeoutAndResponseTests(Base):
    def _ready(self, *, timeout_ms=20000):
        self.configure_memory({"judge": chain(("svc-a", "judge-m", timeout_ms)),
                               "draft": chain(("svc-a", "draft-m", timeout_ms))})
        return self.claim(self.enqueue())

    def test_total_timeout_is_min_of_service_row_request_remaining_and_validation_time(self):
        event = self._ready(timeout_ms=20000)
        # request timeout_ms=8s < 行 20s < 剩余 11s < 服务 60s；校验耗时 1.5s 计入。
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        ticks = iter([10.0, 11.5])
        with self.adapter(fake, monotonic=lambda: next(ticks)) as adapter:
            adapter(self.make_request(event, "judge", timeout_ms=8000, remaining_ms=11000))
        request = fake.requests[0]
        self.assertEqual(request.spec.timeout_s, 20.0)
        self.assertEqual(request.timeout_s, 6.5)
        self.assertEqual(request.effective_timeout(), 6.5)
        self.assertEqual(resolve_timeouts(request).total_s, 6.5)
        # remaining_ms 最小。
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge", remaining_ms=4000))
        self.assertEqual(fake.requests[0].effective_timeout(), 4.0)
        # 服务 timeout_s 最小。
        self.cfg.raw["llm"]["providers"] = [provider(timeout_s=3.0)]
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge"))
        self.assertEqual(fake.requests[0].effective_timeout(), 3.0)
        self.cfg.raw["llm"]["providers"] = [provider(timeout_s=60)]
        # 记忆链行 timeout_ms 最小（新配置下为新事件）。
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 4000)),
                               "draft": chain(("svc-a", "draft-m", 4000))})
        second = self.claim(self.enqueue(), token="lease-2")
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(second, "judge"))
        self.assertEqual(fake.requests[0].effective_timeout(), 4.0)
        # 校验耗时耗尽预算时拒绝外发。
        ticks = iter([0.0, 5.5])
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        with self.adapter(fake, monotonic=lambda: next(ticks)) as adapter:
            with self.assertRaises(MemoryModelError) as caught:
                adapter(self.make_request(second, "judge"))
        self.assertEqual(caught.exception.code, "deadline_exceeded")
        self.assertEqual(fake.calls, 0)

    def test_truncated_or_non_json_response_rejected_and_unknown_usage_not_zero(self):
        event = self._ready()
        request = self.make_request(event, "judge")
        partial = Usage(prompt_tokens=7, completion_tokens=None, total_tokens=None, latency_ms=12)
        fake = DummyClient(lambda req: ok_result(req, judge_json(event["uid"]), usage=partial))
        with self.adapter(fake) as adapter:
            out = adapter(request)
        self.assertEqual(out, {"text": judge_json(event["uid"]),
                               "usage": {"prompt_tokens": 7, "latency_ms": 12}})
        none_usage = DummyClient(lambda req: SimpleNamespace(
            text='{"useful": false, "skip_reason": "", "candidates": []}', usage=None, finish_reason="stop"))
        with self.adapter(none_usage) as adapter:
            self.assertEqual(adapter(request)["usage"], {})
        for finish in ("length", "max_tokens"):
            truncated = DummyClient(lambda req, finish=finish: ok_result(
                req, judge_json(event["uid"]), finish_reason=finish))
            with self.subTest(finish=finish), self.adapter(truncated) as adapter:
                with self.assertRaises(MemoryModelError) as caught:
                    adapter(request)
            self.assertEqual(caught.exception.code, "response_truncated")
        non_json = DummyClient(lambda req: SimpleNamespace(text="not-json", usage=None, finish_reason="stop"))
        with self.adapter(non_json) as adapter:
            with self.assertRaises(MemoryModelError) as caught:
                adapter(request)
        self.assertEqual(caught.exception.code, "response_not_json")

    def test_client_failure_is_propagated_once_without_retry_or_failover(self):
        self.configure_memory({"judge": chain(("svc-a", "j1", 20000), ("svc-a", "j2", 20000)),
                               "draft": chain(("svc-a", "d1", 20000))})
        event = self.claim(self.enqueue())
        fake = DummyClient(lambda request: (_ for _ in ()).throw(ProviderUnavailable("down")))
        with self.adapter(fake) as adapter:
            with self.assertRaises(ProviderUnavailable):
                adapter(self.make_request(event, "judge", 0))
        self.assertEqual(fake.calls, 1)
        self.assertEqual((fake.requests[0].spec.model_id, fake.requests[0].purpose), ("j1", "screen"))

    def test_payload_has_no_tools_and_owned_client_disables_proxy_and_redirects(self):
        self.cfg.raw["llm"]["providers"] = [provider(extra={
            "tools": [{"type": "function", "function": {"name": "lookup"}}],
            "tool_choice": "auto",
            "functions": [{"name": "lookup"}],
            "function_call": "auto",
            "thinking": {"type": "disabled"},
        })]
        event = self._ready()
        seen = []

        def handle(request):
            seen.append(request)
            body = json.loads(request.content.decode("utf-8"))
            for forbidden in ("tools", "tool_choice", "functions", "function_call"):
                self.assertNotIn(forbidden, body)
            self.assertEqual(body["model"], "judge-m")
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertEqual((body["temperature"], body["max_tokens"]), (0.0, 1200))
            self.assertEqual(len(body["messages"]), 2)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": judge_json(event["uid"])}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
            })

        transport = httpx.MockTransport(handle)
        with MemoryModelAdapter(self.cfg, self.f.path, transport=transport, now=lambda: self.t0,
                                monotonic=lambda: 100.0) as adapter:
            out = adapter(self.make_request(event, "judge"))
            self.assertIsNotNone(adapter.pinned_event_id)
            inner = adapter._client._client
            self.assertIs(inner.trust_env, False)
            self.assertIs(inner.follow_redirects, False)
        self.assertIsNone(adapter._client)
        self.assertIsNone(adapter.pinned_event_id)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].method, "POST")
        self.assertEqual(str(seen[0].url), BASE_A + "/chat/completions")
        self.assertEqual(out["text"], judge_json(event["uid"]))
        self.assertEqual({k: out["usage"].get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")},
                         {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7})
        self.assertIs(type(out["usage"].get("latency_ms")), int)
        # 注入客户端同样只拿到清理过的请求，不携带工具字段。
        direct = DummyClient(lambda req: ok_result(req, "{}"))
        with self.adapter(direct) as adapter:
            adapter(self.make_request(event, "judge"))
        req = direct.requests[0]
        for forbidden in ("tools", "tool_choice", "functions", "function_call"):
            self.assertNotIn(forbidden, req.spec.extra)
            self.assertNotIn(forbidden, req.extra)

    def test_redirect_response_is_not_followed(self):
        event = self._ready()
        seen = []

        def handle(request):
            seen.append(request)
            return httpx.Response(307, headers={"Location": "http://127.0.0.1:18063/redirected"})

        transport = httpx.MockTransport(handle)
        with MemoryModelAdapter(self.cfg, self.f.path, transport=transport, now=lambda: self.t0,
                                monotonic=lambda: 100.0) as adapter:
            with self.assertRaises(LLMError):
                adapter(self.make_request(event, "judge"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(str(seen[0].url), BASE_A + "/chat/completions")


class LifecycleAndIntegrationTests(Base):
    def _ready(self):
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 20000)),
                               "draft": chain(("svc-a", "draft-m", 25000))})

    def test_process_pending_end_to_end_with_adapter_creates_review_draft(self):
        self._ready()
        event = self.enqueue()
        fake = DummyClient(standard_handler)
        with self.adapter(fake) as adapter:
            result = memory_drafts.process_pending(self.f.path, adapter, now=self.t0, limit=1, deadline_ms=5000)
            self.assertEqual(adapter.pinned_event_id, event["event_id"])
        self.assertIsNone(adapter.pinned_event_id)
        self.assertEqual(result["processed"], 1, result)
        self.assertEqual((result["results"][0]["status"], result["results"][0]["reason"]),
                         ("completed", "draft_created"))
        self.assertEqual([request.purpose for request in fake.requests], ["screen", "curator"])
        self.assertEqual([request.spec.model_id for request in fake.requests], ["judge-m", "draft-m"])
        draft = memory_drafts.read_draft(self.world, self.account, self.room, result["results"][0]["draft_id"])
        self.assertEqual(draft["content"]["items"][0]["fields"]["term"], "群精华整理")
        self.assertEqual(draft["content"]["usage"], {
            "judge": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18, "latency_ms": 5},
            "draft": {"prompt_tokens": 13, "completion_tokens": 9, "total_tokens": 22, "latency_ms": 6},
        })
        job = memory_drafts.get_job(self.f.path, event["event_id"])
        self.assertEqual((job["status"], job["attempts"]), ("completed", 1))

    def test_adapter_pins_one_event_until_close_and_rejects_closed_or_second_event(self):
        self._ready()
        first = self.claim(self.enqueue(), token="lease-1")
        second = self.claim(self.enqueue(), token="lease-2")
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(first, "judge"))
            self.assertEqual(adapter.pinned_event_id, first["event_id"])
            with self.assertRaises(MemoryModelError) as caught:
                adapter(self.make_request(second, "judge"))
            self.assertEqual(caught.exception.code, "event_scope_exhausted")
        self.assertEqual(fake.calls, 1)
        self.assertIsNone(adapter.pinned_event_id)
        self.assertIs(adapter.closed, True)
        with self.assertRaises(MemoryModelError) as caught:
            adapter(self.make_request(first, "judge"))
        self.assertEqual(caught.exception.code, "adapter_closed")
        self.assertEqual(fake.calls, 1)
        other = DummyClient(lambda request: ok_result(request, "{}"))
        with self.adapter(other) as fresh:
            fresh(self.make_request(second, "judge"))
            self.assertEqual(fresh.pinned_event_id, second["event_id"])
        self.assertEqual(other.calls, 1)
        self.assertIsNone(fresh.pinned_event_id)


class AuthorizedBudgetBoundaryTests(Base):
    def test_matched_account_row_caps_timeout_output_and_window_without_widening(self):
        self.cfg.raw["llm"]["providers"] = [provider(
            timeout_s=60, context_window=8192, max_output_tokens=2048,
            use_streaming=True, connect_timeout_s=5.0,
            first_response_timeout_s=6.0, stall_timeout_s=7.0)]
        self.apply_profile(
            screen=[routing_row("judge-m", timeout=2, window=640, output=256, effort="high",
                                use_streaming=False, connect_timeout_s=1.1,
                                first_response_timeout_s=1.2, stall_timeout_s=1.3)],
            curator=[routing_row("draft-m", timeout=2, window=640, output=256, effort="high")],
        )
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 30000)),
                               "draft": chain(("svc-a", "draft-m", 30000))})
        event = self.claim(self.enqueue())
        fake = DummyClient(lambda request: ok_result(request, judge_json(event["uid"])))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge"))
        request = fake.requests[0]
        self.assertEqual(request.spec.timeout_s, 2.0)
        self.assertEqual(request.timeout_s, 2.0)
        self.assertEqual(request.effective_timeout(), 2.0)
        self.assertEqual(resolve_timeouts(request).total_s, 2.0)
        self.assertEqual(request.spec.max_output_tokens, 256)
        self.assertEqual(request.max_output_tokens, 256)
        self.assertEqual(request.effective_max_output(), 256)
        self.assertEqual(request.spec.context_window, 640)
        self.assertIs(request.spec.use_streaming, False)
        self.assertEqual((request.spec.connect_timeout_s, request.spec.first_response_timeout_s,
                          request.spec.stall_timeout_s), (1.1, 1.2, 1.3))
        self.assertEqual(request.extra.get("reasoning_effort"), "high")

    def test_service_limits_cap_matched_account_row_and_memory_params(self):
        self.cfg.raw["llm"]["providers"] = [provider(
            timeout_s=1.5, context_window=600, max_output_tokens=400)]
        self.apply_profile(
            screen=[routing_row("judge-m", timeout=5, window=4096, output=3000, effort="low")],
            curator=[routing_row("draft-m", timeout=5, window=4096, output=3000)],
        )
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 30000)),
                               "draft": chain(("svc-a", "draft-m", 30000))})
        event = self.claim(self.enqueue())
        fake = DummyClient(lambda request: ok_result(request, judge_json(event["uid"])))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge"))
        request = fake.requests[0]
        self.assertEqual(request.spec.timeout_s, 1.5)
        self.assertEqual(request.effective_timeout(), 1.5)
        self.assertEqual(request.spec.max_output_tokens, 400)
        self.assertEqual(request.max_output_tokens, 400)
        self.assertEqual(request.effective_max_output(), 400)
        self.assertEqual(request.spec.context_window, 600)

    def test_memory_params_window_and_remaining_budget_cap_matched_row(self):
        self.cfg.raw["llm"]["providers"] = [provider(
            timeout_s=60, context_window=8192, max_output_tokens=2048)]
        self.apply_profile(
            screen=[routing_row("judge-m", timeout=5, window=4096, output=1024, effort="high")],
            curator=[routing_row("draft-m", timeout=5, window=4096, output=1024)],
        )
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 3000)),
                               "draft": chain(("svc-a", "draft-m", 3000))},
                             params={"max_output_tokens": 128})
        event = self.claim(self.enqueue())
        fake = DummyClient(lambda request: ok_result(request, judge_json(event["uid"])))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge"))
        request = fake.requests[0]
        self.assertEqual(request.spec.timeout_s, 3.0)
        self.assertEqual(request.effective_timeout(), 3.0)
        self.assertEqual(request.spec.max_output_tokens, 128)
        self.assertEqual(request.max_output_tokens, 128)
        self.assertEqual(request.effective_max_output(), 128)
        self.assertEqual(request.spec.context_window, 4096)
        fake = DummyClient(lambda request: ok_result(request, judge_json(event["uid"])))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge", remaining_ms=1500))
        self.assertEqual(fake.requests[0].effective_timeout(), 1.5)
        self.assertEqual(fake.requests[0].spec.timeout_s, 3.0)
        fake = DummyClient(lambda request: ok_result(request, judge_json(event["uid"])))
        with self.adapter(fake) as adapter:
            adapter(self.make_request(event, "judge", timeout_ms=2500))
        self.assertEqual(fake.requests[0].effective_timeout(), 2.5)
        self.assertEqual(fake.requests[0].spec.timeout_s, 3.0)

    def test_over_window_request_is_rejected_without_truncation_or_outbound(self):
        self.cfg.raw["llm"]["providers"] = [provider(
            timeout_s=60, context_window=8192, max_output_tokens=2048)]
        self.apply_profile(
            screen=[routing_row("judge-m", timeout=2, window=640, output=256, effort="high")],
            curator=[routing_row("draft-m", timeout=2, window=640, output=256)],
        )
        self.configure_memory({"judge": chain(("svc-a", "judge-m", 30000)),
                               "draft": chain(("svc-a", "draft-m", 30000))})
        event = self.claim(self.enqueue())
        request = self.make_request(event, "judge", messages=[
            {"role": "system", "content": "只输出 JSON 对象。"},
            {"role": "user", "content": "长" * 600},
        ])
        original = json.loads(json.dumps(request, ensure_ascii=False))
        fake = DummyClient(lambda request: ok_result(request, "{}"))
        with self.adapter(fake) as adapter:
            with self.assertRaises(MemoryModelError) as caught:
                adapter(request)
        self.assertEqual(caught.exception.code, "context_window_exceeded")
        self.assertEqual(fake.calls, 0)
        self.assertEqual(request, original)


class FailureUsageBoundaryTests(Base):
    def _ready(self, judge_rows=None):
        self.configure_memory({
            "judge": chain(*(judge_rows or [("svc-a", "judge-m", 20000)])),
            "draft": chain(("svc-a", "draft-m", 20000)),
        })

    def _run(self, fake):
        with self.adapter(fake) as adapter:
            return memory_drafts.process_pending(self.f.path, adapter, now=self.t0, limit=1, deadline_ms=5000)

    def test_truncated_response_failure_keeps_known_usage_not_unknown_zero_or_text(self):
        self._ready()
        event = self.enqueue()
        secret_text = '{"reason":"PRIVATE_RESPONSE_SENTINEL"}'
        fake = DummyClient(lambda request: ok_result(
            request, secret_text,
            usage=Usage(prompt_tokens=17, completion_tokens=5, total_tokens=None, latency_ms=23),
            finish_reason="length"))
        result = self._run(fake)
        self.assertEqual(fake.calls, 1)
        self.assertEqual((result["results"][0]["status"], result["results"][0]["reason"]),
                         ("failed", "judge_failed"))
        job = memory_drafts.get_job(self.f.path, event["event_id"])
        self.assertEqual((job["status"], job["reason"]), ("failed", "judge_failed"))
        attempts = job["stages"]["judge"]["attempts"]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["usage"], {"prompt_tokens": 17, "completion_tokens": 5,
                                                "latency_ms": 23})
        blob = json.dumps(job, ensure_ascii=False) + json.dumps(result, ensure_ascii=False)
        self.assertNotIn("PRIVATE_RESPONSE_SENTINEL", blob)

    def test_bad_json_usage_is_preserved_on_failed_attempt_and_backup_success(self):
        self._ready(judge_rows=[("svc-a", "j0", 20000), ("svc-a", "j1", 20000)])
        event = self.enqueue()

        def handle(request):
            if request.purpose == "screen":
                if request.spec.model_id == "j0":
                    return ok_result(request, "not-json PRIVATE_BAD_SENTINEL",
                                     usage=Usage(prompt_tokens=9, completion_tokens=4,
                                                 total_tokens=13, latency_ms=12))
                return ok_result(request, judge_json(event["uid"]),
                                 prompt_tokens=11, completion_tokens=7, latency_ms=5)
            return ok_result(request, draft_json(event["uid"]),
                             prompt_tokens=13, completion_tokens=9, latency_ms=6)

        fake = DummyClient(handle)
        result = self._run(fake)
        self.assertEqual(result["results"][0]["status"], "completed")
        job = memory_drafts.get_job(self.f.path, event["event_id"])
        attempts = job["stages"]["judge"]["attempts"]
        self.assertEqual([row["reason"] for row in attempts], ["provider_error", "ok"])
        self.assertEqual(attempts[0]["usage"], {"prompt_tokens": 9, "completion_tokens": 4,
                                                "total_tokens": 13, "latency_ms": 12})
        self.assertEqual(job["stages"]["judge"]["usage"],
                         {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18, "latency_ms": 5})
        self.assertNotIn("PRIVATE_BAD_SENTINEL", json.dumps(job, ensure_ascii=False))
        self.assertEqual(len(memory_drafts.list_drafts(self.world, self.account, self.room)), 1)

    def test_truncated_usage_is_preserved_when_backup_answers(self):
        self._ready(judge_rows=[("svc-a", "j0", 20000), ("svc-a", "j1", 20000)])
        event = self.enqueue()

        def handle(request):
            if request.purpose == "screen":
                if request.spec.model_id == "j0":
                    return ok_result(request, judge_json(event["uid"]),
                                     usage=Usage(prompt_tokens=19, completion_tokens=6,
                                                 total_tokens=25, latency_ms=31),
                                     finish_reason="max_tokens")
                return ok_result(request, judge_json(event["uid"]),
                                 prompt_tokens=11, completion_tokens=7, latency_ms=5)
            return ok_result(request, draft_json(event["uid"]),
                             prompt_tokens=13, completion_tokens=9, latency_ms=6)

        fake = DummyClient(handle)
        result = self._run(fake)
        self.assertEqual(result["results"][0]["status"], "completed")
        job = memory_drafts.get_job(self.f.path, event["event_id"])
        attempts = job["stages"]["judge"]["attempts"]
        self.assertEqual([row["reason"] for row in attempts], ["provider_error", "ok"])
        self.assertEqual(attempts[0]["usage"], {"prompt_tokens": 19, "completion_tokens": 6,
                                                "total_tokens": 25, "latency_ms": 31})
        self.assertEqual(job["stages"]["judge"]["usage"],
                         {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18, "latency_ms": 5})

    def test_llm_error_detail_partial_usage_preserved_without_detail_text_or_zero_fill(self):
        self._ready()
        event = self.enqueue()
        detail = {
            "usage": {"prompt_tokens": 13, "completion_tokens": None, "total_tokens": -1,
                      "latency_ms": 41, "cached_tokens": 5},
            "failure_kind": "stream_interrupted", "partial_usage": True,
            "raw_body": "PRIVATE_DETAIL_SENTINEL",
        }
        fake = DummyClient(lambda request: (_ for _ in ()).throw(
            ProviderBadResponse("PRIVATE_ERROR_MESSAGE_SENTINEL", detail=detail)))
        result = self._run(fake)
        self.assertEqual(fake.calls, 1)
        self.assertEqual((result["results"][0]["status"], result["results"][0]["reason"]),
                         ("failed", "judge_failed"))
        job = memory_drafts.get_job(self.f.path, event["event_id"])
        attempts = job["stages"]["judge"]["attempts"]
        self.assertEqual(attempts[0]["error_type"], "ProviderBadResponse")
        self.assertEqual(attempts[0]["usage"], {"prompt_tokens": 13, "latency_ms": 41})
        blob = json.dumps(job, ensure_ascii=False) + json.dumps(result, ensure_ascii=False)
        self.assertNotIn("PRIVATE_DETAIL_SENTINEL", blob)
        self.assertNotIn("PRIVATE_ERROR_MESSAGE_SENTINEL", blob)
        self.assertNotIn("cached_tokens", blob)

    def test_llm_error_partial_usage_survives_backup_and_keeps_unknown_absent(self):
        self._ready(judge_rows=[("svc-a", "j0", 20000), ("svc-a", "j1", 20000)])
        event = self.enqueue()

        def handle(request):
            if request.purpose == "screen":
                if request.spec.model_id == "j0":
                    raise ProviderUnavailable("PRIVATE_UPSTREAM_SENTINEL", detail={
                        "usage": {"prompt_tokens": 21, "completion_tokens": None,
                                  "total_tokens": None, "latency_ms": 7},
                        "raw": "PRIVATE_DETAIL_SENTINEL",
                    })
                return ok_result(request, judge_json(event["uid"]),
                                 prompt_tokens=11, completion_tokens=7, latency_ms=5)
            return ok_result(request, draft_json(event["uid"]),
                             prompt_tokens=13, completion_tokens=9, latency_ms=6)

        fake = DummyClient(handle)
        result = self._run(fake)
        self.assertEqual(result["results"][0]["status"], "completed")
        job = memory_drafts.get_job(self.f.path, event["event_id"])
        attempts = job["stages"]["judge"]["attempts"]
        self.assertEqual([row["reason"] for row in attempts], ["provider_error", "ok"])
        self.assertEqual(attempts[0]["usage"], {"prompt_tokens": 21, "latency_ms": 7})
        self.assertEqual(job["stages"]["judge"]["usage"],
                         {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18, "latency_ms": 5})
        blob = json.dumps(job, ensure_ascii=False) + json.dumps(result, ensure_ascii=False)
        for sentinel in ("PRIVATE_UPSTREAM_SENTINEL", "PRIVATE_DETAIL_SENTINEL"):
            self.assertNotIn(sentinel, blob)

if __name__ == "__main__":
    result = unittest.main(exit=False).result
    bad = len(result.failures) + len(result.errors)
    print(f"{result.testsRun - bad} passed, {bad} failed")
    raise SystemExit(bool(bad))
