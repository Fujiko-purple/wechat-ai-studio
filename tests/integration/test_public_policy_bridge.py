"""R1 F04 集成：真实 PolicyChain 授权/传输替身，与 turn 的实际规划外发边界。"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tests" / "search"))
sys.path.insert(0, str(ROOT / "tests" / "pipeline"))

from test_planner_privacy import web_plan
from test_public_policy import RESULT, Base as PolicyBase
from test_turn import FakeCall, FakeClock, TS_MS, _cfg, _message, _recall_ok, _run, turnmod
from wxbot_studio.core.config import Config
from wxbot_studio.search import public_providers as providers
from wxbot_studio.search import model_fallback
from wxbot_studio.storage import db, worklog


class PublicPolicyTurnBridge(PolicyBase):
    def setUp(self):
        super().setUp()
        self.save_legacy(0, self.legacy_value())
        self.save_policy(0, self.policy_value())

    def _turn_config(self):
        return Config(raw=_cfg(paths={"world_db": str(self.path)}), base_dir=self.path.parent)

    def _chain(self, cfg, handler):
        chain = providers.for_policy_group(
            cfg, self.w, self.account, self.room, transport=httpx.MockTransport(handler))
        self.assertIsNotNone(chain)
        self.assertTrue(chain.available)
        return chain

    def _turn(self, cfg, chain, ai, message):
        with patch.object(providers, "for_policy_group", return_value=chain):
            return _run(self.w, {"account": self.account, "group": self.room}, cfg=cfg,
                        call=ai, recall=_recall_ok(self.room), message=message, web_search=None)

    def test_public_planner_material_reaches_real_policy_chain_and_blocks_private_marker(self):
        calls = []
        def handler(req):
            calls.append(req)
            return httpx.Response(200, json={"results": [RESULT]})

        cfg = self._turn_config()
        chain = self._chain(cfg, handler)
        public_query = "北京今天公开天气预报"
        ai = FakeCall(plan_text=json.dumps(web_plan(public_query), ensure_ascii=False))
        good = self._turn(cfg, chain, ai, _message("@示例助手 查一下今天的外部公开信息", group_scope_id=self.room))
        self.assertEqual(good.status, "replied", (good.reason_code, good.trace.notes))
        self.assertEqual(good.trace.notes["web"]["results"]["w"], "ok", good.trace.notes["web"])
        self.assertEqual(good.trace.notes["web"]["calls"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0].content)["query"], public_query)

        calls.clear()
        private_marker = "QK7Z"
        blocked_chain = self._chain(cfg, handler)
        ai2 = FakeCall(plan_text=json.dumps(web_plan(private_marker + " 公开资料"), ensure_ascii=False))
        bad_message = _message("@示例助手 关于" + private_marker + "七号方案，后续怎么安排？", group_scope_id=self.room)
        blocked = self._turn(cfg, blocked_chain, ai2, bad_message)
        self.assertEqual(blocked.status, "replied", (blocked.reason_code, blocked.trace.notes))
        self.assertEqual(blocked.trace.notes["web"]["results"]["w"], "contains_private_fragment",
                         (blocked.trace.notes["web"], blocked_chain.last))
        self.assertEqual(blocked.trace.notes["web"]["calls"], 0)
        self.assertEqual(calls, [], "真实 PolicyChain 授权拒绝后，传输层一次也不能调用")
        self.assertIn(private_marker, ai2.router_requests[0].messages[-1]["content"])


class PublicModelRuntimeBridge(PolicyBase):
    """Use the production run_turn factory and real sockets, only on a synthetic loopback server."""

    query = "北京今天公开天气预报"
    secret = "synthetic-public-model-runtime-key"

    def setUp(self):
        super().setUp()
        self.save_legacy(0, self.legacy_value(chain=[]))
        self.save_policy(0, self.policy_value())
        self.requests = []
        self.respond = lambda _body: (200, self.answer())
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.requests.append((self.path, self.headers.get("Authorization"), body))
                code, payload = case.respond(body)
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except ConnectionError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.base = "http://127.0.0.1:" + str(self.server.server_port) + "/v1"
        raw = _cfg(paths={"world_db": str(self.path)})
        raw["llm"]["providers"].append({
            "provider": "public-model", "base_url": self.base,
            "model_id": "public-first", "api_key": self.secret,
        })
        self.cfg = Config(raw=raw, base_dir=self.path.parent)
        with worklog.open_work(self.path, write=True) as log:
            model_fallback.save(log, self.owner, 0, {
                "enabled": True, "total_timeout_ms": 4000,
                "members": [{"name": name, "service": "public-model", "model": name,
                             "protocol": "openai_chat_web_search_options",
                             "capability": "supported", "timeout": 2}
                            for name in ("public-first", "public-backup")],
            })

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    @staticmethod
    def answer(*, sources=True):
        message = {"content": "公开天气预报显示天气晴朗。"}
        if sources:
            message["annotations"] = [{"type": "url_citation", "url_citation": {
                "url": "https://example.org/weather", "title": "公开天气预报"}}]
        return {"choices": [{"message": message}], "usage": {
            "prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10,
            "private_unrecognized_field": "must-not-leak-from-usage",
        }}

    def turn(self, query=None, message=None, guard=None):
        ai = FakeCall(plan_text=json.dumps(web_plan(query or self.query), ensure_ascii=False))
        request = turnmod.TurnRequest(
            message=_message(message or "@示例助手 查一下今天的外部公开信息", group_scope_id=self.room),
            is_group=True, recent_uids=frozenset(), now_ms=TS_MS,
        )
        deps = turnmod.TurnDeps(world=self.w, cfg=self.cfg, call=ai, recall=_recall_ok(self.room),
                               clock=FakeClock(), web_search=None, guard=guard)
        result = turnmod.run_turn(request, deps=deps)
        self.assertTrue(all(not getattr(request, "tools", None) for request in ai.reply_requests))
        self.assertNotIn(self.secret, json.dumps(result.trace.notes, ensure_ascii=False))
        self.assertNotIn("must-not-leak-from-usage", json.dumps(result.trace.notes, ensure_ascii=False))
        return result, ai

    def test_runtime_network_reaches_loopback_backup_without_injected_transport(self):
        self.respond = lambda body: (500, {}) if body["model"] == "public-first" else (200, self.answer())
        result, ai = self.turn()
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "ok", result.trace.notes["web"])
        self.assertEqual([request[2]["model"] for request in self.requests], ["public-first", "public-backup"])
        for path, auth, body in self.requests:
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(auth, "Bearer " + self.secret)
            self.assertEqual(body["messages"], [{"role": "user", "content": self.query}])
            self.assertIn("web_search_options", body)
        attempts = result.trace.notes["web"]["policy"]["model_attempts"]
        self.assertEqual([item["status"] for item in attempts], ["http_error", "ok"])
        self.assertTrue(all(item["sent"] for item in attempts))
        self.assertEqual(attempts[1]["usage"]["total_tokens"], 10)
        self.assertNotIn("usage", attempts[0], "HTTP failure without reported usage must not invent counts")
        self.assertIn("https://example.org/weather", str(ai.reply_requests[0].messages))
        second, _ = self.turn()
        self.assertEqual(second.trace.notes["web"]["results"]["w"], "cache")
        self.assertEqual(len(self.requests), 2, "a rebuilt chain must reuse the verified result")

    def test_private_planner_material_never_reaches_model_socket(self):
        result, _ = self.turn("QK7Z 公开资料", "@示例助手 关于QK7Z七号方案，后续怎么安排？")
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "contains_private_fragment")
        self.assertEqual(self.requests, [])

    def test_policy_revocation_after_first_request_blocks_backup_and_late_answer(self):
        def revoke(_body):
            with worklog.open_work(self.path, write=True) as log:
                with closing(db.connect(self.path, readonly=True)) as world:
                    from wxbot_studio.search import public_policy
                    public_policy.revoke(log, world, self.account, 1, None)
            return 200, self.answer()
        self.respond = revoke
        result, ai = self.turn()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "changed")
        self.assertNotIn("https://example.org/weather", str(ai.reply_requests[0].messages))

    def test_startup_service_binding_change_stops_backup(self):
        def change(_body):
            self.cfg.raw["llm"]["providers"][-1]["api_key"] = "replacement-synthetic-key"
            return 500, {}
        self.respond = change
        result, _ = self.turn()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "changed")

    def test_registered_service_revocation_discards_response_and_blocks_backup(self):
        self.cfg.raw["llm"]["providers"].pop()
        with worklog.open_work(self.path, write=True) as log:
            log.execute("INSERT INTO studio_services VALUES(?,?,?,?,?,?,?)", (
                self.owner, "public-model", 1, "model", 1,
                json.dumps({"address": self.base, "model": "public-first"}), b""))
        def disable(_body):
            with worklog.open_work(self.path, write=True) as log:
                log.execute("UPDATE studio_services SET enabled=0,version=version+1 WHERE owner=?", (self.owner,))
            return 200, self.answer()
        self.respond = disable
        result, ai = self.turn()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "changed")
        self.assertNotIn("https://example.org/weather", str(ai.reply_requests[0].messages))

    def test_runtime_cancel_closes_inflight_request_without_backup_or_replay(self):
        received, release = threading.Event(), threading.Event()
        def blocked(_body):
            received.set()
            release.wait(3)
            return 200, self.answer()
        self.respond = blocked
        def guard():
            if received.is_set():
                raise RuntimeError("synthetic_cancel")
        started = time.monotonic()
        try:
            with self.assertRaisesRegex(RuntimeError, "synthetic_cancel"):
                self.turn(guard=guard)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual(len(self.requests), 1)
            again, _ = self.turn()
            self.assertEqual(again.trace.notes["web"]["results"]["w"], "cancelled")
            self.assertEqual(len(self.requests), 1)
            attempts = again.trace.notes["web"]["policy"]["model_attempts"]
            self.assertEqual([(a["sent"], a["status"]) for a in attempts], [(True, "cancelled")])
        finally:
            release.set()

    def test_registered_service_address_change_blocks_backup(self):
        self.cfg.raw["llm"]["providers"].pop()
        with worklog.open_work(self.path, write=True) as log:
            log.execute("INSERT INTO studio_services VALUES(?,?,?,?,?,?,?)", (
                self.owner, "public-model", 1, "model", 1,
                json.dumps({"address": self.base, "model": "public-first"}), b""))
        def retarget(_body):
            with worklog.open_work(self.path, write=True) as log:
                log.execute("UPDATE studio_services SET settings=?,version=version+1 WHERE owner=?", (
                    json.dumps({"address": self.base.replace("/v1", "/openai/v1"), "model": "public-first"}), self.owner))
            return 500, {}
        self.respond = retarget
        result, _ = self.turn()
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "changed")

    def test_configured_model_total_deadline_prevents_late_result_and_backup(self):
        with worklog.open_work(self.path, write=True) as log:
            version, value, _ = model_fallback.current(log, self.owner)
            model_fallback.save(log, self.owner, version, dict(value, total_timeout_ms=1000))
        def slow(_body):
            time.sleep(1.6)
            return 200, self.answer()
        self.respond = slow
        started = time.monotonic()
        result, ai = self.turn()
        self.assertLess(time.monotonic() - started, 1.8)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "timeout")
        self.assertNotIn("https://example.org/weather", str(ai.reply_requests[0].messages))

    def test_standalone_factory_still_requires_explicit_network_permission(self):
        chain = providers.for_policy_group(self.cfg, self.w, self.account, self.room)
        from wxbot_studio.search.public_policy import PrivateMaterial
        self.assertTrue(chain.authorize(self.query, PrivateMaterial(texts=("合成私密片段",), complete=True)).allowed)
        self.assertEqual(chain(self.query), [])
        self.assertEqual(chain.last["fallback"]["status"], "transport_missing")
        self.assertEqual(self.requests, [])

    def test_real_async_client_never_repeats_hostname_dns_during_connection(self):
        self.cfg.raw["llm"]["providers"][-1]["base_url"] = "https://model.example:" + str(self.server.server_port) + "/v1"
        with worklog.open_work(self.path, write=True) as log:
            version, value, _ = model_fallback.current(log, self.owner)
            model_fallback.save(log, self.owner, version, dict(value, total_timeout_ms=1000))
        lookups = []
        def second_dns(*args, **kwargs):
            lookups.append(args)
            time.sleep(0.5)
            raise OSError("synthetic-second-dns-failure")
        # A controlled resolver supplies only the test server's loopback address.
        # The real AsyncClient then attempts TLS against that HTTP-only server and
        # must fail locally, without any replacement client or transport.
        with patch.object(model_fallback.catalog, "resolve_destination", return_value=("127.0.0.1",)), \
             patch.object(socket, "getaddrinfo", side_effect=second_dns):
            started = time.monotonic()
            result, _ = self.turn()
            self.assertEqual(lookups, [], "HTTPX must connect to the checked IP without repeating DNS")
            self.assertLess(time.monotonic() - started, 1.5)
        self.assertNotEqual(result.trace.notes["web"]["results"]["w"], "ok")
        self.assertEqual(self.requests, [])

    def test_no_sources_is_failure_and_rebuilt_turn_does_not_send_again(self):
        self.respond = lambda _body: (200, self.answer(sources=False))
        result, ai = self.turn()
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(result.trace.notes["web"]["results"]["w"], "no_sources")
        self.assertEqual(result.trace.notes["web"]["hits"], 0)
        self.assertNotIn("公开天气预报显示天气晴朗", str(ai.reply_requests[0].messages))
        again, _ = self.turn()
        self.assertEqual(again.trace.notes["web"]["results"]["w"], "no_sources")
        self.assertEqual(len(self.requests), 2)


class PublicModelResolutionBounds(unittest.TestCase):
    """Blocking destination verification cannot outlive the request or start late HTTP."""

    def setUp(self):
        self.posts = []
        self.release = threading.Event()
        self.entered = threading.Event()
        self.finished = threading.Event()
        self.verified = []
        self.lock = threading.Lock()
        self.finished_count = 0
        self.http_client = httpx.AsyncClient
        self.addCleanup(self.release.set)

    def slow_verify(self, url):
        with self.lock:
            self.verified.append(url)
        self.entered.set()
        self.release.wait(2)
        with self.lock:
            self.finished_count += 1
            if self.finished_count == len(self.verified):
                self.finished.set()
        return ("93.184.216.34",)

    def http(self, **kwargs):
        def response(request):
            self.posts.append(request)
            return httpx.Response(200, json=PublicModelRuntimeBridge.answer())
        return self.http_client(**dict(kwargs, transport=httpx.MockTransport(response)))

    def chain(self, budget=50):
        target = model_fallback.ModelTarget(
            name="resolver-test", service="resolver-service", model="resolver-model",
            base_url="https://model.example/v1", protocol="openai_chat_web_search_options",
            capability="supported", timeout=budget / 1000,
        )
        return model_fallback.ModelFallbackChain([target], allow_network=True, total_timeout_ms=budget)

    def release_checks(self):
        self.release.set()
        self.assertTrue(self.finished.wait(1), "synthetic verification workers must finish")
        # Let their final capacity-release steps complete; never wait on real DNS.
        time.sleep(0.02)

    def test_destination_timeout_does_not_send_after_late_verification(self):
        with patch.object(model_fallback.catalog, "resolve_destination", side_effect=self.slow_verify), \
             patch.object(httpx, "AsyncClient", side_effect=self.http):
            started = time.monotonic()
            result = self.chain().search("公开天气预报")
            elapsed = time.monotonic() - started
            try:
                self.assertEqual(result.status, "timeout")
                self.assertLess(elapsed, 0.3, "DNS must not block the per-member deadline")
                self.assertFalse(result.attempts[0]["sent"])
                self.assertEqual(self.posts, [])
            finally:
                self.release_checks()
            self.assertEqual(self.posts, [], "abandoned DNS completion cannot send HTTP")

    def test_cancel_during_destination_verification_returns_without_waiting_or_sending(self):
        chain = self.chain(1000)
        def guard():
            if self.entered.is_set():
                raise RuntimeError("cancel-during-dns")
        with patch.object(model_fallback.catalog, "resolve_destination", side_effect=self.slow_verify), \
             patch.object(httpx, "AsyncClient", side_effect=self.http):
            started = time.monotonic()
            try:
                with self.assertRaisesRegex(RuntimeError, "cancel-during-dns"):
                    chain.search("公开天气预报", guard=guard)
                self.assertLess(time.monotonic() - started, 0.3)
                self.assertEqual(chain.last.status, "cancelled")
                self.assertFalse(chain.last.attempts[0]["sent"])
                self.assertEqual(self.posts, [])
            finally:
                self.release_checks()
            self.assertEqual(self.posts, [])

    def test_destination_capacity_is_bounded_without_queue_and_returns_after_completion(self):
        with patch.object(model_fallback.catalog, "resolve_destination", side_effect=self.slow_verify), \
             patch.object(httpx, "AsyncClient", side_effect=self.http):
            try:
                for _ in range(2):
                    self.assertEqual(self.chain().search("公开天气预报").status, "timeout")
                started = time.monotonic()
                result = self.chain(1000).search("公开天气预报")
                self.assertLess(time.monotonic() - started, 0.2)
                self.assertEqual(result.status, "resolver_busy")
                self.assertEqual(providers._final_policy_status([], False, result.status), "resolver_busy")
                self.assertFalse(result.attempts[0]["sent"])
                self.assertEqual(len(self.verified), 2, "at most two checks, without a waiting queue")
                workers = [thread for thread in threading.enumerate() if thread.name == "studio-search-destination"]
                self.assertEqual(len(workers), 2)
                self.assertTrue(all(thread.daemon for thread in workers), "stuck OS DNS cannot delay interpreter shutdown")
                self.assertEqual(self.posts, [])
            finally:
                self.release_checks()
            self.assertEqual(self.posts, [], "released late checks must remain HTTP-free")
            result = self.chain(1000).search("公开天气预报")
            self.assertEqual(result.status, "ok")
            self.assertEqual(len(self.verified), 3)
            self.assertEqual(len(self.posts), 1, "only the new, still-authorized attempt may send")

    def test_guard_rechecked_after_fast_resolution_before_any_http(self):
        chain = self.chain(1000)
        def verify(_url):
            self.entered.set()
            return ("93.184.216.34",)
        def guard():
            if self.entered.is_set():
                raise ValueError("cancel-before-send")
        with patch.object(model_fallback.catalog, "resolve_destination", side_effect=verify), \
             patch.object(httpx, "AsyncClient", side_effect=self.http):
            with self.assertRaisesRegex(ValueError, "cancel-before-send"):
                chain.search("公开天气预报", guard=guard)
            self.assertEqual(chain.last.status, "cancelled")
            self.assertFalse(chain.last.attempts[0]["sent"])
            self.assertEqual(self.posts, [])

    def test_response_after_absolute_deadline_cannot_be_accepted_as_ok(self):
        chain = self.chain(30)
        def slow_response(request):
            self.posts.append(request)
            time.sleep(0.08)
            return httpx.Response(200, json=PublicModelRuntimeBridge.answer())
        chain.transport = httpx.MockTransport(slow_response)
        result = chain.search("公开天气预报")
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.sources, ())
        self.assertEqual(result.answer, "")
        self.assertEqual(len(self.posts), 1)
        self.assertTrue(result.attempts[0]["sent"])
        self.assertEqual(result.attempts[0]["usage"]["total_tokens"], 10)

    def test_pinned_ip_keeps_host_port_path_and_tls_hostname(self):
        target = model_fallback.ModelTarget(
            name="pinned", service="registered", model="public-model",
            base_url="https://model.example:8443/api/v1",
            protocol="openai_chat_web_search_options", capability="supported", timeout=1,
        )
        chain = model_fallback.ModelFallbackChain([target], allow_network=True, total_timeout_ms=1000)
        with patch.object(model_fallback.catalog, "resolve_destination", return_value=("93.184.216.34", "1.1.1.1")), \
             patch.object(httpx, "AsyncClient", side_effect=self.http):
            result = chain.search("公开天气预报")
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(self.posts), 1)
        request = self.posts[0]
        self.assertEqual(str(request.url), "https://93.184.216.34:8443/api/v1/chat/completions")
        self.assertEqual(request.headers["host"], "model.example:8443")
        self.assertEqual(request.extensions["sni_hostname"], "model.example")

    def test_catalog_checks_every_resolved_address_and_keeps_verify_compatibility(self):
        def row(ip):
            return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 8443))
        with patch.object(socket, "getaddrinfo", return_value=[row("93.184.216.34"), row("127.0.0.1")]):
            with self.assertRaises(model_fallback.catalog.CatalogError):
                model_fallback.catalog.resolve_destination("https://model.example:8443/v1")
        with patch.object(socket, "getaddrinfo", return_value=[row("93.184.216.34"), row("93.184.216.34"), row("1.1.1.1")]):
            self.assertEqual(model_fallback.catalog.resolve_destination("https://model.example:8443/v1"),
                             ("93.184.216.34", "1.1.1.1"))
            self.assertIsNone(model_fallback.catalog.verify_destination("https://model.example:8443/v1"))
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("loopback requires no DNS")):
            self.assertEqual(model_fallback.catalog.resolve_destination("http://localhost:7863/v1"), ("127.0.0.1",))
            self.assertIsNone(model_fallback.catalog.verify_destination("http://localhost:7863/v1"))


if __name__ == "__main__":
    unittest.main()
