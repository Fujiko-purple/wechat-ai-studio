"""W6 模型联网兜底：协议能力、来源判定、本地 HTTP 替身与配置版本（全部离线）。"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _scratch import scratch_dir  # noqa: E402
from wxbot_studio.core.config import Config  # noqa: E402
from wxbot_studio.search import model_fallback as mf, public_policy, public_providers, public_settings  # noqa: E402
from wxbot_studio.storage import worklog  # noqa: E402

QUERY = "北京今天公开天气预报"
URL = "https://example.org/public-page"
CHAT = "openai_chat_web_search_options"
RESPONSES = "openai_responses_web_search"


def target(**over):
    base = dict(
        name="first",
        service="local-model",
        model="fake-model",
        base_url="https://model.example/v1",
        api_key="sk-w6-model-dummy",
        protocol=CHAT,
        capability="supported",
        timeout=5.0,
    )
    base.update(over)
    return mf.ModelTarget(**base)


def chat_ok(annotation=True, content="根据公开预报，周末晴朗。"):
    message = {"content": content}
    if annotation:
        message["annotations"] = [{"type": "url_citation", "url_citation": {"url": URL, "title": "公开天气"}}]
    return httpx.Response(200, json={"choices": [{"message": message}]})


def responses_ok():
    return httpx.Response(200, json={"output": [{"type": "message", "content": [{
        "type": "output_text", "text": "模型整理后的公开答案。",
        "annotations": [{"type": "url_citation", "url_citation": {"url": URL, "title": "来源标题"}}],
    }]}]})


class ModelStorageTests(unittest.TestCase):
    def setUp(self):
        folder = scratch_dir(prefix="w6-model-")
        self.world = folder / "world.db"
        self.path = worklog.location(self.world)

    def test_default_off_schema_validation_and_does_not_touch_other_config(self):
        with worklog.open_work(self.world) as log:
            self.assertEqual(mf.current(log, "owner-1"), (0, mf.defaults(), 0))
        legacy = dict(
            public_settings.defaults(),
            chain=[dict(provider="tavily", timeout=3)],
        )
        with worklog.open_work(self.world, write=True) as log:
            log.execute(
                "INSERT INTO studio_search VALUES(?,?,?,?)",
                ("owner-1", 1, worklog.encode(dict(value=legacy, audiences={})), "2026-12-20T00:00:00Z"),
            )
        legacy_before = None
        with worklog.open_work(self.world) as log:
            legacy_before = log.execute("SELECT version,settings FROM studio_search WHERE owner=?", ("owner-1",)).fetchone()
        base = dict(
            enabled=True,
            members=[dict(name="m1", service="local-model", model="model-a", protocol=CHAT, capability="unknown", timeout=5)],
            total_timeout_ms=5000,
        )
        bad_cases = []
        v = dict(base); v.pop("enabled"); bad_cases.append(v)
        bad_cases.append(dict(base, enabled="yes"))
        bad_cases.append(dict(base, enabled=True, members=[]))
        bad_cases.append(dict(base, total_timeout_ms=999))
        bad_cases.append(dict(base, total_timeout_ms=True))
        bad_cases.append(dict(base, members=[dict(base["members"][0], name="m1"), dict(base["members"][0], name="M1")]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], protocol="made_up_protocol")]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], capability="supported", protocol="")]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], capability="maybe")]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], timeout=0)]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], timeout=121)]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], service="https://evil.example/v1")]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], model="model with\nnewline")]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], model="https://evil.example/model")]))
        bad_cases.append(dict(base, members=[dict(base["members"][0], name="x" * 41)]))
        bad_cases.append(dict(base, extra=1))
        for value in bad_cases:
            with self.assertRaises(ValueError, msg=str(value)):
                with worklog.open_work(self.world, write=True) as log:
                    mf.save(log, "owner-1", 0, value)
        # 上面故意只做纯校验：确认没有留下任何已保存配置（表由 CONSOLE 统一准备）。
        with worklog.open_work(self.world) as log:
            self.assertEqual(log.execute("SELECT COUNT(*) FROM studio_model_search").fetchone()[0], 0)
        with worklog.open_work(self.world, write=True) as log:
            version = mf.save(log, "owner-1", 0, base)
        self.assertEqual(version, 1)
        with worklog.open_work(self.world) as log:
            stored, value, epoch = mf.current(log, "owner-1")
            self.assertEqual((stored, epoch), (1, 1))
            self.assertEqual(value, mf.normalize(base))
            view = mf.view(log, "owner-1", services=["local-model"])
            self.assertEqual(view["protocols"], list(mf.PROTOCOLS))
            self.assertEqual(view["services"], ["local-model"])
            self.assertEqual(log.execute("SELECT version,settings FROM studio_search WHERE owner=?", ("owner-1",)).fetchone(), legacy_before)
            self.assertEqual(log.execute("SELECT COUNT(*) FROM studio_public_policy").fetchone()[0], 0)
        with worklog.open_work(self.world, write=True) as log:
            with self.assertRaises(worklog.Conflict):
                mf.save(log, "owner-1", 0, base)
            updated = mf.set_capability(log, "owner-1", 1, "m1", "supported", protocol=CHAT)
            self.assertEqual(updated, 2)
            with self.assertRaises(ValueError):
                mf.set_capability(log, "owner-1", 2, "missing", "supported", protocol=CHAT)
            self.assertEqual(mf.set_capability(log, "owner-1", 2, "m1", "unknown", protocol=""), 3)
            with self.assertRaises(ValueError):
                mf.set_capability(log, "owner-1", 3, "m1", "supported")
            self.assertEqual(mf.set_capability(log, "owner-1", 3, "m1", "supported", protocol=CHAT), 4)
        with worklog.open_work(self.world) as log:
            _, value, epoch = mf.current(log, "owner-1")
            self.assertEqual(epoch, 4)
            self.assertEqual(value["members"][0]["capability"], "supported")
            self.assertEqual(value["members"][0]["protocol"], CHAT)

    def test_normalize_keys_are_not_allowed_in_public_fields(self):
        value = dict(
            enabled=False,
            members=[dict(name="m1", service="local-model", model="model-a", protocol=CHAT, capability="unknown", timeout=5)],
            total_timeout_ms=5000,
        )
        with self.assertRaises(ValueError):
            mf.normalize(dict(value, members=[dict(value["members"][0], model="secret-model-key")]), keys=("secret-model-key",))
        with self.assertRaises(ValueError):
            mf.normalize(dict(value, members=[dict(value["members"][0], service="api secret-model-key")]), keys=("secret-model-key",))

    def test_resolve_targets_from_cfg_and_registered_service_without_leaking_key(self):
        value = dict(
            enabled=True,
            members=[dict(name="m1", service="w6-model", model="model-a", protocol=CHAT, capability="supported", timeout=5)],
            total_timeout_ms=5000,
        )
        cfg = Config(raw={"llm": {"providers": [{
            "provider": "w6-model", "base_url": "https://model.example/v1",
            "api_key": ("sk-RXHETm" + "daPKwXm5b"), "api_key_env": "W6_UNUSED_ENV",
        }]}})
        with worklog.open_work(self.world) as log:
            targets = mf.resolve_targets(cfg, log, "owner-1", value)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].base_url, "https://model.example/v1")
        self.assertEqual(targets[0].api_key, ("sk-RXHETm" + "daPKwXm5b"))
        self.assertNotIn(("sk-RXHETm" + "daPKwXm5b"), repr(targets[0]))
        self.assertEqual(mf.resolve_targets(cfg, None, "owner-1", dict(value, enabled=False)), [])
        missing = mf.resolve_targets(Config(raw={}), None, "owner-1", value)
        self.assertEqual(missing[0].base_url, "")
        with worklog.open_work(self.world, write=True) as log:
            log.execute(
                "INSERT INTO studio_services VALUES(?,?,?,?,?,?,?)",
                ("owner-1", "svc-db", 1, "model", 1,
                 json.dumps({"address": "https://svc.example/v1", "model": "model-b"}), b"cipher"),
            )
        db_value = dict(value, members=[dict(value["members"][0], service="svc-db", name="from-db")])
        with worklog.open_work(self.world) as log:
            with patch.object(mf.local_secrets, "unseal", return_value="sk-from-db") as unseal:
                targets = mf.resolve_targets(Config(raw={}), log, "owner-1", db_value)
        self.assertEqual(targets[0].base_url, "https://svc.example/v1")
        self.assertEqual(targets[0].api_key, "sk-from-db")
        unseal.assert_called_once()


class CapabilityTests(unittest.TestCase):
    def test_protocol_capability_never_guesses_from_model_name(self):
        name_model = target(model="gpt-4o-search-preview", name="web-search-联网", capability="unknown")
        self.assertEqual(mf.assess(name_model).status, "unknown")
        self.assertFalse(mf.assess(name_model).executable)
        calls = []
        chain = mf.ModelFallbackChain([name_model], transport=httpx.MockTransport(lambda req: calls.append(req) or chat_ok()))
        result = chain.search(QUERY)
        self.assertEqual(result.status, "unknown")
        self.assertFalse(result.ok)
        self.assertEqual(calls, [])
        self.assertEqual(result.attempts[0]["sent"], False)
        self.assertEqual(mf.assess(target(capability="unsupported")).status, "unsupported")
        self.assertFalse(mf.assess(target(capability="unsupported")).executable)
        self.assertEqual(mf.assess(target(capability="supported", protocol="")).status, "unknown")
        self.assertFalse(mf.assess(target(capability="supported", protocol="")).executable)
        self.assertEqual(mf.assess(target(capability="bogus")).status, "unknown")
        decision = mf.assess(target())
        self.assertEqual((decision.status, decision.executable), ("supported", True))


class FallbackChainTests(unittest.TestCase):
    def test_chat_protocol_success_sends_only_query_and_accepts_structured_sources(self):
        seen = []
        def handler(req):
            seen.append(req)
            return chat_ok()
        chain = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(handler))
        result = chain.search(QUERY, timeout_ms=5000)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.answer, "根据公开预报，周末晴朗。")
        self.assertEqual(result.sources[0]["url"], URL)
        self.assertEqual(result.sources[0]["title"], "公开天气")
        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertEqual(str(req.url), "https://model.example/v1/chat/completions")
        self.assertEqual(req.headers.get("authorization"), "Bearer sk-w6-model-dummy")
        self.assertNotIn("cookie", req.headers)
        body = json.loads(req.content)
        self.assertEqual(body["model"], "fake-model")
        self.assertEqual(body["messages"], [{"role": "user", "content": QUERY}])
        self.assertIn("web_search_options", body)
        self.assertNotIn("tools", body)
        self.assertNotIn("sk-w6-model-dummy", json.dumps(result.to_dict(), ensure_ascii=False))
        rows = mf.rows_from_result(result)
        self.assertEqual(rows[0]["url"], URL)
        self.assertIn("周末晴朗", rows[0]["snippet"])
        self.assertEqual(result.attempts[0]["status"], "ok")
        self.assertEqual(result.attempts[0]["sent"], True)
        self.assertEqual(result.attempts[0]["hits"], 1)

    def test_citations_and_responses_protocol(self):
        def chat(req):
            return httpx.Response(200, json={"choices": [{"message": {"content": "带引用", "citations": [URL]}}]})
        result = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(chat)).search(QUERY)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.sources[0]["url"], URL)
        seen = []
        def responses(req):
            seen.append(req)
            return responses_ok()
        chain = mf.ModelFallbackChain([target(protocol=RESPONSES)], transport=httpx.MockTransport(responses))
        result = chain.search(QUERY, timeout_ms=5000)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.answer, "模型整理后的公开答案。")
        self.assertEqual(result.sources[0]["url"], URL)
        self.assertEqual(str(seen[0].url), "https://model.example/v1/responses")
        body = json.loads(seen[0].content)
        self.assertEqual(body["tools"], [{"type": "web_search"}])
        self.assertEqual(body["input"][0]["content"][0], {"type": "input_text", "text": QUERY})
        self.assertEqual(result.attempts[0]["protocol"], RESPONSES)

    def test_no_sources_empty_and_invalid_url_are_not_success(self):
        for response, expected in (
            (chat_ok(annotation=False), "no_sources"),
            (chat_ok(annotation=True, content=""), "empty"),
            (chat_ok(annotation=False, content="   "), "empty"),
        ):
            result = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(lambda req, response=response: response)).search(QUERY)
            self.assertFalse(result.ok)
            self.assertEqual(result.status, expected)
            self.assertEqual(result.sources, ())
            self.assertEqual(mf.rows_from_result(result), [])
        for bad_url in ("file:///etc/passwd", "http://127.0.0.1/x", "javascript:alert(1)", "ftp://example.org/a", "https://localhost/a"):
            response = httpx.Response(200, json={"choices": [{"message": {
                "content": "有正文但没有有效来源",
                "annotations": [{"type": "url_citation", "url_citation": {"url": bad_url, "title": "bad"}}],
            }}]})
            result = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(lambda req, r=response: r)).search(QUERY)
            self.assertEqual(result.status, "no_sources", bad_url)
            self.assertFalse(result.ok)

    def test_http_timeout_redirect_size_and_json_error_statuses(self):
        cases = [
            (httpx.Response(500), "http_error"),
            (httpx.Response(429), "rate"),
            (httpx.Response(401), "auth"),
            (httpx.Response(400, json={"error": "unsupported parameter web_search_options"}), "unsupported"),
            (httpx.Response(400, json={"error": "bad request"}), "http_error"),
            (httpx.Response(302, headers={"location": URL}), "http_error"),
            (httpx.Response(200, content=b"not-json"), "error"),
        ]
        for response, expected in cases:
            with self.subTest(expected=expected, status=response.status_code):
                calls = []
                def handler(req, response=response, calls=calls):
                    calls.append(req)
                    return response
                result = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(handler)).search(QUERY, timeout_ms=1000)
                self.assertEqual(result.status, expected)
                self.assertFalse(result.ok)
                self.assertEqual(len(calls), 1)
        async def slow(_req):
            await asyncio.sleep(1.0)
            return chat_ok()
        result = mf.ModelFallbackChain([target(timeout=0.05)], transport=httpx.MockTransport(slow)).search(QUERY, timeout_ms=200)
        self.assertEqual(result.status, "timeout")
        self.assertLess(result.elapsed_ms, 900)
        with patch.object(mf, "CAP", 60):
            result = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(lambda req: chat_ok())).search(QUERY)
        self.assertEqual(result.status, "response_size")
        result = mf.ModelFallbackChain([target()], transport=None).search(QUERY)
        self.assertEqual(result.status, "transport_missing")
        self.assertFalse(result.attempts[0]["sent"])
        echoed = httpx.Response(200, json={"choices": [{"message": {
            "content": "泄漏 sk-w6-model-dummy", "annotations": [],
        }}]})
        result = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(lambda req: echoed)).search(QUERY)
        self.assertEqual(result.status, "bad_response")
        self.assertNotIn("sk-w6-model-dummy", json.dumps(result.to_dict(), ensure_ascii=False))

    def test_chain_switch_success_and_terminal_statuses(self):
        calls = []
        def handler(req):
            calls.append(str(req.url))
            if len(calls) == 1:
                return chat_ok(annotation=False)
            return responses_ok()
        targets = [target(name="first"), target(name="second", protocol=RESPONSES)]
        result = mf.ModelFallbackChain(targets, transport=httpx.MockTransport(handler)).search(QUERY, timeout_ms=5000)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.status, "ok")
        self.assertEqual([a["status"] for a in result.attempts], ["no_sources", "ok"])
        self.assertEqual(len(calls), 2)
        self.assertIn("/chat/completions", calls[0])
        self.assertIn("/responses", calls[1])
        # 全部无来源 -> no_sources，不再伪造成功。
        result = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(lambda req: chat_ok(annotation=False))).search(QUERY)
        self.assertEqual(result.status, "no_sources")
        self.assertFalse(result.ok)
        # 全部不支持/未知 -> 一个请求都不发。
        unused = []
        unsupported = [target(name="a", capability="unsupported"), target(name="b", capability="unsupported")]
        result = mf.ModelFallbackChain(unsupported, transport=httpx.MockTransport(lambda req: unused.append(req) or chat_ok())).search(QUERY)
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(unused, [])
        result = mf.ModelFallbackChain([target(capability="unknown")], transport=httpx.MockTransport(lambda req: unused.append(req) or chat_ok())).search(QUERY)
        self.assertEqual(result.status, "unknown")
        self.assertEqual(unused, [])
        result = mf.ModelFallbackChain([target(base_url="")], transport=httpx.MockTransport(lambda req: unused.append(req) or chat_ok())).search(QUERY)
        self.assertEqual(result.status, "missing_service")
        self.assertEqual(unused, [])
        result = mf.ModelFallbackChain([], transport=httpx.MockTransport(lambda req: chat_ok())).search(QUERY)
        self.assertEqual(result.status, "not_configured")
        async def slow(_req):
            await asyncio.sleep(1.0)
            return chat_ok()
        result = mf.ModelFallbackChain([target(timeout=0.03), target(name="b", timeout=0.03)], transport=httpx.MockTransport(slow)).search(QUERY, timeout_ms=1000)
        self.assertEqual(result.status, "timeout")
        self.assertEqual(len(result.attempts), 2)
        result = mf.ModelFallbackChain([target()], transport=httpx.MockTransport(lambda req: chat_ok(annotation=False, content=""))).search(QUERY)
        self.assertEqual(result.status, "empty")

    def test_cancel_propagates_and_records_cancelled(self):
        calls = []
        stopped = False
        class StopTask(Exception):
            pass
        def handler(req):
            nonlocal stopped
            calls.append(req)
            stopped = True
            return chat_ok(annotation=False)
        def guard():
            if stopped:
                raise StopTask("取消")
        chain = mf.ModelFallbackChain([target(name="a"), target(name="b")], transport=httpx.MockTransport(handler))
        with self.assertRaises(StopTask):
            chain.search(QUERY, guard=guard)
        self.assertEqual(len(calls), 1)
        self.assertEqual(chain.last.status, "cancelled")
        self.assertEqual(len(chain.last.attempts), 1)

    def test_probe_is_explicit_and_only_ok_with_sources_is_supported(self):
        ok = mf.probe_target(target(capability="unknown"), QUERY, transport=httpx.MockTransport(lambda req: chat_ok()))
        self.assertEqual((ok["status"], ok["capability"]), ("ok", "supported"))
        no_source = mf.probe_target(target(capability="unknown"), QUERY, transport=httpx.MockTransport(lambda req: chat_ok(annotation=False)))
        self.assertEqual((no_source["status"], no_source["capability"]), ("no_sources", "unknown"))
        rejected = mf.probe_target(target(capability="unknown"), QUERY, transport=httpx.MockTransport(lambda req: httpx.Response(400, json={"error": "unknown field web_search_options"})))
        self.assertEqual((rejected["status"], rejected["capability"]), ("unsupported", "unsupported"))
        failed = mf.probe_target(target(capability="unknown", timeout=0.03), QUERY, transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("x"))))
        self.assertEqual((failed["status"], failed["capability"]), ("timeout", "unknown"))
        bad_protocol = mf.probe_target(target(protocol=""), QUERY, transport=httpx.MockTransport(lambda req: chat_ok()))
        self.assertEqual(bad_protocol["capability"], "unsupported")


if __name__ == "__main__":
    unittest.main()