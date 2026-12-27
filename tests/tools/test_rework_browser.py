"""tests.tools · R8 临时浏览器预检工具的路由、清理、失败退出回归。

单元测试只用临时合成库、随机 loopback 端口和替身，验证：仅允许临时端口的
HTTP/WebSocket、拒绝重定向、main 的预检编排、失败非零、资源清理，以及未
显式选择模式时不得冒充验收通过。单元测试不启动真实浏览器、不依赖本机安装的
Playwright；真实双尺寸 headless 预检由显式命令
`python -X utf8 -B tools/eval/rework_browser.py --preflight` 单独执行。
"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.eval import rework_browser as rb  # noqa: E402


class _FakeRoute:
    def __init__(self, url: str, *, method: str = "GET", resource_type: str = "document"):
        self.request = SimpleNamespace(url=url, method=method, resource_type=resource_type)
        self.actions: list[object] = []

    def continue_(self) -> None:
        self.actions.append("continue")

    def abort(self, reason: str) -> None:
        self.actions.append(("abort", reason))

    def fallback(self, *args, **kwargs) -> None:  # pragma: no cover - must never be used
        self.actions.append("fallback")


class _FakeWebSocket:
    def __init__(self, url: str):
        self.url = url
        self.actions: list[object] = []

    def connect_to_server(self) -> None:
        self.actions.append("connect")

    def close(self, *args, **kwargs) -> None:
        self.actions.append(("close", args, kwargs))


def _bare_acceptance(port: int):
    acc = object.__new__(rb.BrowserAcceptance)
    acc.server = SimpleNamespace(port=port)
    acc.external_attempts = []
    return acc


class _FakeBrowser:
    """Stands in for Playwright launch/smoke/close so unit tests never start Chromium."""

    def __init__(self, *, smoke_result=None, open_error=None, close_report=None):
        self.calls: list[str] = []
        self.smoke_result = smoke_result if smoke_result is not None else {
            "ok": True,
            "checks": [{"id": "preflight.fake", "ok": True, "evidence": "stub"}],
            "failures": [],
            "external_network_attempts": 0,
            "viewports": {},
        }
        self.open_error = open_error
        self.close_report = close_report if close_report is not None else {
            "ok": True,
            "browser_opened": True,
            "context_closed": True,
            "playwright_stopped": True,
            "isolated_contexts_opened": 2,
            "isolated_contexts_closed": 2,
            "errors": [],
        }

    def enter(self, stack: ExitStack) -> None:
        def open_browser(acc):
            self.calls.append("open")
            if self.open_error is not None:
                raise self.open_error
            acc.profile_was_fresh = True
            acc.browser_version = "fake-headless-0"

        def run_smoke(acc):
            self.calls.append("smoke")
            return self.smoke_result

        def close_browser(acc):
            self.calls.append("close")
            acc.close_report = dict(self.close_report)
            return acc.close_report

        stack.enter_context(mock.patch.object(rb.BrowserAcceptance, "open_browser", open_browser))
        stack.enter_context(mock.patch.object(rb.BrowserAcceptance, "run_read_only_smoke", run_smoke))
        stack.enter_context(mock.patch.object(rb.BrowserAcceptance, "close_browser", close_browser))


def _track_tempdirs():
    created: list[Path] = []
    real = tempfile.mkdtemp

    def tracking(*args, **kwargs):
        path = real(*args, **kwargs)
        # The fixture's FTS builder may create its own child dirs under the root;
        # track only the browser tool's throw-away root prefix.
        if Path(path).name.startswith("rework-browser-"):
            created.append(Path(path))
        return path

    return created, mock.patch.object(tempfile, "mkdtemp", side_effect=tracking)


def _run_cli(argv: list[str]):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = rb.main(argv)
    text = out.getvalue()
    report = json.loads(text) if text.strip().startswith("{") else None
    return code, report, text, err.getvalue()


def _all_ok_viewport(scenario_name: str, viewport_name: str) -> dict:
    return {
        "viewport": viewport_name,
        "viewport_size": list(rb.VIEWPORTS[viewport_name]),
        "status": "passed",
        "fatal": "",
        "http_preflight": {"ok": True, "redirects": []},
        "checks": [
            {"id": scenario_name + "." + viewport_name + ".one", "ok": True, "evidence": "stub"},
            {"id": scenario_name + "." + viewport_name + ".two", "ok": True, "evidence": "stub"},
        ],
        "failures": [],
        "failure_detail": None,
        "requests": {"post_count": 2, "posts": [], "total_requests": 5,
                      "external_network_attempts": []},
        "external_network_attempts": [],
        "cleanup": {
            "ok": True,
            "temp_root": {"ok": True, "removed": True},
            "server": {"ok": True, "thread_joined": True, "socket_closed": True},
            "browser": {"ok": True, "context_closed": True, "playwright_stopped": True},
        },
        "calls": {"scenario_runs": 1, "browser_opens": 1},
        "duration_ms": 1,
    }


def _all_ok_child_report(scenario_name: str) -> dict:
    return {
        "tool": "tools/eval/rework_browser.py",
        "mode": "scenario",
        "scenario": scenario_name,
        "status": "passed",
        "acceptance": False,
        "accepted": False,
        "fatal": "",
        "viewports": {vp: _all_ok_viewport(scenario_name, vp) for vp in rb.VIEWPORTS},
        "summary": {"exit_code": 0, "acceptance": False},
    }


def _all_ok_reports() -> dict:
    return {name: _all_ok_child_report(name) for name in rb.SCENARIO_NAMES}


class ReworkBrowserPolicyTest(unittest.TestCase):
    def test_url_policy_allows_only_temporary_loopback_port(self):
        port = 54321
        for url, expected in (
            (f"http://127.0.0.1:{port}/records", "allow"),
            (f"https://127.0.0.1:{port}/api/health", "allow"),
            (f"http://127.0.0.1:{port + 1}/records", "block"),
            (f"https://127.0.0.1:{port + 1}/records", "block"),
            (f"http://localhost:{port}/records", "block"),
            (f"http://127.0.0.1.evil.invalid:{port}/", "block"),
            (f"http://127.0.0.1:{port}@evil.invalid/", "block"),
            ("http://example.invalid/", "block"),
            ("https://example.invalid/redirect", "block"),
            ("http://127.0.0.1:notaport/x", "block"),
            ("http://127.0.0.1:/x", "block"),
            ("file:///C:/Windows/win.ini", "block"),
            ("ftp://127.0.0.1/x", "block"),
            ("data:text/plain,hello", "pass"),
            ("about:blank", "pass"),
            ("blob:http://127.0.0.1:1/uuid", "pass"),
            ("", "block"),
        ):
            with self.subTest(url=url):
                self.assertEqual(rb._classify_request(url, port), expected)
        for url, expected in (
            (f"ws://127.0.0.1:{port}/events", "allow"),
            (f"wss://127.0.0.1:{port}/events", "allow"),
            (f"ws://127.0.0.1:{port + 1}/events", "block"),
            (f"wss://127.0.0.1:{port + 1}/events", "block"),
            ("ws://example.invalid/events", "block"),
            (f"ws://localhost:{port}/events", "block"),
            (f"http://127.0.0.1:{port}/events", "block"),
            ("file:///C:/x", "block"),
            ("", "block"),
        ):
            with self.subTest(ws_url=url):
                self.assertEqual(rb._classify_websocket(url, port), expected)

    def test_http_route_guard_blocks_external_other_port_and_file(self):
        port = 54321
        acc = _bare_acceptance(port)
        local = _FakeRoute(f"http://127.0.0.1:{port}/records")
        acc._guard_request(local)
        self.assertEqual(local.actions, ["continue"])
        data = _FakeRoute("data:image/png;base64,AAAA", resource_type="image")
        acc._guard_request(data)
        self.assertEqual(data.actions, ["continue"])
        self.assertEqual(acc.external_attempts, [])

        blocked = [
            "https://example.invalid/a.js",
            f"http://127.0.0.1:{port + 1}/records",
            f"http://localhost:{port}/records",
            "file:///C:/Windows/win.ini",
            "http://127.0.0.1:bad/records",
        ]
        for url in blocked:
            route = _FakeRoute(url)
            acc._guard_request(route)
            self.assertEqual(route.actions, [("abort", "blockedbyclient")], url)
            self.assertNotIn("continue", route.actions)
        self.assertEqual([entry["url"] for entry in acc.external_attempts], blocked)
        self.assertTrue(all(entry["kind"] == "http" for entry in acc.external_attempts))

    def test_websocket_route_guard_allows_only_local_port(self):
        port = 54321
        acc = _bare_acceptance(port)
        ok = _FakeWebSocket(f"ws://127.0.0.1:{port}/events")
        acc._guard_websocket(ok)
        self.assertEqual(ok.actions, ["connect"])
        self.assertEqual(acc.external_attempts, [])

        blocked = [
            f"ws://127.0.0.1:{port + 1}/events",
            "wss://example.invalid/events",
            f"ws://localhost:{port}/events",
        ]
        for url in blocked:
            ws = _FakeWebSocket(url)
            acc._guard_websocket(ws)
            self.assertEqual(len(ws.actions), 1, url)
            self.assertEqual(ws.actions[0][0], "close", url)
            self.assertNotIn("connect", ws.actions)
        self.assertEqual([entry["url"] for entry in acc.external_attempts], blocked)
        self.assertTrue(all(entry["kind"] == "websocket" for entry in acc.external_attempts))

    def test_http_preflight_opener_refuses_redirect_without_following(self):
        hits: list[str] = []
        target_hits: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - stdlib callback name
                hits.append(self.path)
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port + 1}/target")
                    self.end_headers()
                else:
                    target_hits.append(self.path)
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"must-not-be-reached")

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        redirects: list[dict] = []
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            opener = rb._build_local_opener(base, redirects)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                opener.open(base + "/start", timeout=5)
            self.assertEqual(caught.exception.code, 302)
            caught.exception.close()
            self.assertEqual(hits, ["/start"])
            self.assertEqual(target_hits, [])
            self.assertEqual(len(redirects), 1, redirects)
            self.assertEqual(redirects[0]["status"], 302)
            self.assertIn("/target", redirects[0]["location"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())


class ReworkBrowserMainTest(unittest.TestCase):
    def test_http_only_preflight_real_loopback_cleans_up(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "report.json"
            created, patcher = _track_tempdirs()
            with patcher, mock.patch.object(
                rb.BrowserAcceptance, "open_browser",
                side_effect=AssertionError("HTTP-only preflight must not launch a browser"),
            ):
                code, report, out, err = _run_cli(
                    ["--preflight-only", "--report", str(report_path), "--timeout-ms", "8000"]
                )
            self.assertEqual(code, 0, (out[:800], err))
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "preflight_only")
            self.assertEqual(report["status"], "passed")
            self.assertIs(report["acceptance"], False)
            self.assertEqual(report["fatal"], "")
            hp = report["http_preflight"]
            self.assertIs(hp["ok"], True)
            self.assertEqual(hp["redirects"], [])
            self.assertEqual(hp["config_sources"], [])
            self.assertEqual(hp["health"]["status"], 200)
            self.assertEqual(hp["health"]["payload"]["status"], "ok")
            for page in ("/records", "/reorganize", "/views", "/inbox"):
                self.assertEqual(hp[page]["status"], 200, page)
                self.assertTrue(all(hp[page]["markers"].values()), hp[page])
            self.assertIsNone(report.get("browser_smoke"))
            self.assertEqual(report["summary"]["external_network_attempts"], 0)
            self.assertIs(report["summary"]["acceptance"], False)
            env = report["environment"]
            self.assertRegex(env["loopback_url"], r"^http://127\.0\.0\.1:\d+$")
            port = int(env["loopback_url"].rsplit(":", 1)[1])
            self.assertNotIn(port, (0, 8892))
            self.assertTrue(env["temp_root_basename"].startswith("rework-browser-"))
            cleanup = report["cleanup"]
            self.assertIs(cleanup["ok"], True)
            self.assertIs(cleanup["server"]["ok"], True)
            self.assertIs(cleanup["server"]["thread_joined"], True)
            self.assertIs(cleanup["server"]["socket_closed"], True)
            self.assertIs(cleanup["temp_root"]["ok"], True)
            self.assertIs(cleanup["temp_root"]["removed"], True)
            self.assertIs(cleanup["browser"]["ok"], True)
            self.assertIs(cleanup["browser"]["browser_opened"], False)
            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].exists())

    def test_preflight_orchestration_passes_with_fake_browser(self):
        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "preflight.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                code, report, out, err = _run_cli(["--preflight", "--report", str(report_path)])
            self.assertEqual(code, 0, (out[-1200:], err))
            self.assertEqual(fake.calls, ["open", "smoke", "close"])
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "preflight")
            self.assertEqual(report["status"], "passed")
            self.assertIs(report["acceptance"], False)
            self.assertEqual(report["fatal"], "")
            self.assertIs(report["http_preflight"]["ok"], True)
            self.assertEqual(report["browser_smoke"]["ok"], True)
            self.assertEqual(report["cleanup"]["ok"], True)
            self.assertIs(report["cleanup"]["browser"]["ok"], True)
            self.assertEqual(report["cleanup"]["browser"]["isolated_contexts_closed"], 2)
            self.assertIs(report["environment"]["fresh_user_data_dir"], True)
            self.assertEqual(report["environment"]["browser_version"], "fake-headless-0")
            self.assertEqual(report["summary"]["checks_total"], 1)
            self.assertEqual(report["summary"]["checks_passed"], 1)
            self.assertIs(report["summary"]["acceptance"], False)
            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].exists())

    def test_preflight_smoke_failure_is_nonzero_and_cleans_up(self):
        fake = _FakeBrowser(smoke_result={
            "ok": False,
            "checks": [{"id": "preflight.synthetic", "ok": False, "evidence": "forced"}],
            "failures": [{"check": "preflight.synthetic", "evidence": "forced"}],
            "external_network_attempts": 0,
            "viewports": {},
        })
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                code, report, out, err = _run_cli(["--preflight", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1200:], err))
            self.assertEqual(fake.calls, ["open", "smoke", "close"])
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            self.assertEqual(report["fatal"], "")
            self.assertIs(report["browser_smoke"]["ok"], False)
            self.assertEqual(report["summary"]["checks_total"], 1)
            self.assertEqual(report["summary"]["checks_passed"], 0)
            self.assertTrue(any(f.get("check") == "preflight.synthetic" for f in report["failures"]), report["failures"])
            cleanup = report["cleanup"]
            self.assertIs(cleanup["ok"], True)
            self.assertIs(cleanup["server"]["ok"], True)
            self.assertIs(cleanup["temp_root"]["ok"], True)
            self.assertIs(cleanup["browser"]["ok"], True)
            self.assertFalse(created[0].exists())

    def test_preflight_browser_launch_failure_is_nonzero_and_cleans_up(self):
        fake = _FakeBrowser(open_error=RuntimeError("synthetic launch failure"))
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "launch-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                code, report, out, err = _run_cli(["--preflight", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1200:], err))
            self.assertEqual(fake.calls, ["open", "close"])
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            self.assertIn("synthetic launch failure", report["fatal"])
            self.assertIsNone(report["browser_smoke"])
            self.assertTrue(any(f.get("check") == "fatal" for f in report["failures"]), report["failures"])
            cleanup = report["cleanup"]
            self.assertIs(cleanup["ok"], True)
            self.assertIs(cleanup["server"]["ok"], True)
            self.assertIs(cleanup["temp_root"]["ok"], True)
            self.assertIs(cleanup["browser"]["ok"], True)
            self.assertFalse(created[0].exists())

    def test_preflight_http_failure_skips_browser_and_exits_nonzero(self):
        fake = _FakeBrowser()
        bad = {
            "ok": False,
            "health": {"status": 503, "payload": {"status": "degraded"}},
            "redirects": [{"status": 302, "location": "http://127.0.0.1:1/other"}],
            "config_sources": [],
        }
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "http-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(rb.BrowserAcceptance, "http_preflight", lambda acc: dict(bad)))
                code, report, out, err = _run_cli(["--preflight", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1200:], err))
            self.assertEqual(fake.calls, ["close"])
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["http_preflight"]["ok"], False)
            self.assertIsNone(report["browser_smoke"])
            self.assertTrue(any(f.get("check") == "http_preflight" for f in report["failures"]), report["failures"])
            cleanup = report["cleanup"]
            self.assertIs(cleanup["ok"], True)
            self.assertIs(cleanup["server"]["ok"], True)
            self.assertIs(cleanup["temp_root"]["ok"], True)
            self.assertFalse(created[0].exists())

    def test_seed_failure_is_nonzero_and_removes_temp_root(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "seed-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, mock.patch.object(rb, "seed_fixture", side_effect=RuntimeError("synthetic seed failure")):
                code, report, out, err = _run_cli(["--preflight-only", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1200:], err))
            self.assertEqual(report["status"], "failed")
            self.assertIn("synthetic seed failure", report["fatal"])
            cleanup = report["cleanup"]
            self.assertIs(cleanup["ok"], True)
            self.assertIsNone(cleanup["server"])
            self.assertIs(cleanup["temp_root"]["ok"], True)
            self.assertIs(cleanup["temp_root"]["removed"], True)
            self.assertEqual(len(created), 1)
            self.assertFalse(created[0].exists())

    def test_acceptance_mode_without_explicit_selection_never_reports_passed(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "acceptance.json"
            with mock.patch.object(
                rb.BrowserAcceptance, "open_browser",
                side_effect=AssertionError("must not launch a browser without an explicit mode"),
            ), mock.patch.object(
                tempfile, "mkdtemp",
                side_effect=AssertionError("must not create a temp root without an explicit mode"),
            ):
                code, report, out, err = _run_cli(["--report", str(report_path)])
            self.assertNotEqual(code, 0, out[-800:])
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "acceptance")
            self.assertEqual(report["status"], "selection_required")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            self.assertNotEqual(report["status"], "passed")
            self.assertEqual(report["scenarios"], [])
            self.assertTrue(report["fatal"])
            self.assertIn("显式选择", report["fatal"])
            self.assertEqual(report["available_scenarios"], list(rb.SCENARIO_NAMES))
            self.assertTrue(any(f.get("check") == "acceptance.selection_required" for f in report["failures"]))
            self.assertEqual(report["summary"]["passed"], 0)
            self.assertIs(report["summary"]["acceptance"], False)
            self.assertEqual(report["summary"]["exit_code"], rb.EXIT_SELECTION_REQUIRED)
            rendered = json.dumps(report, ensure_ascii=False)
            self.assertNotIn("尚未实现", rendered)
            self.assertNotIn("没有场景", rendered)
            self.assertNotIn("no_scenarios", rendered)


class ReworkBrowserRecordsScenarioTest(unittest.TestCase):
    """--scenario records orchestration: independent seed per viewport + cleanup guard.

    These unit cases patch the per-viewport records runner and Playwright launch, so
    they never start a browser. The real dual-viewport records scenario is executed
    separately with `--scenario records`.
    """

    def test_records_scenario_runs_two_independent_seeds_and_cleans_each_viewport(self):
        module = getattr(rb, "records_scenario", None)
        self.assertIsNotNone(module, "records 场景模块尚未接入")
        seen: list[dict] = []
        titles_seen: list[str] = []

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update, evidence_dir):
            self.assertTrue(Path(acc.root).is_dir(), "运行场景时临时根必须存在")
            spec = fixture["records_scenario"]
            conn = sqlite3.connect(fixture["world_db"])
            try:
                title, tv = conn.execute(
                    "SELECT title, template_version FROM records WHERE object_id=?", (spec["record_ids"]["a1"],)
                ).fetchone()
                head = conn.execute(
                    "SELECT head_version FROM field_templates WHERE template_id=?", (spec["template_a_id"],)
                ).fetchone()[0]
                pending = conn.execute(
                    "SELECT COUNT(*) FROM proposals WHERE review_status='pending'"
                ).fetchone()[0]
                pending_upgrades = conn.execute(
                    "SELECT COUNT(*) FROM proposals WHERE review_status='pending' AND action_type='update_object' "
                    "AND target_object_id=?", (spec["record_ids"]["a1"],)
                ).fetchone()[0]
                if not seen:
                    # Prove the next viewport gets a fresh seed, not this mutated world.
                    conn.execute("UPDATE records SET title=? WHERE object_id=?",
                                 ("FIRST-VIEWPORT-MUTATION", spec["record_ids"]["a1"]))
                    conn.commit()
            finally:
                conn.close()
            seen.append({"viewport": viewport_name, "viewport_size": list(viewport), "root": Path(acc.root),
                         "title": title, "template_version": tv, "head": head,
                         "pending": pending, "pending_upgrades": pending_upgrades})
            titles_seen.append(title)
            return {"status": "passed", "checks": [{"id": "records.fake." + viewport_name, "ok": True, "evidence": "stub"}],
                    "failures": [], "requests": {"post_count": 1, "posts": []}}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "records.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "records", "--report", str(report_path)])
            self.assertEqual(code, 0, (out[-1500:], err))
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "records")
            self.assertEqual(report["status"], "passed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            self.assertEqual(list(report["viewports"].keys()), list(rb.VIEWPORTS.keys()))
            self.assertEqual(fake.calls, ["open", "close", "open", "close"])
            self.assertEqual(len(seen), 2)
            self.assertEqual([item["viewport"] for item in seen], list(rb.VIEWPORTS.keys()))
            self.assertEqual([item["viewport_size"] for item in seen],
                             [list(rb.VIEWPORTS[name]) for name in rb.VIEWPORTS])
            self.assertEqual(titles_seen, [titles_seen[0], titles_seen[0]])
            self.assertNotEqual(seen[0]["title"], "FIRST-VIEWPORT-MUTATION")
            self.assertNotEqual(seen[0]["root"], seen[1]["root"])
            for item in seen:
                self.assertTrue(item["root"].name.startswith("rework-browser-"))
                self.assertEqual(item["head"], 2)
                self.assertEqual(item["template_version"], 1)
                self.assertEqual(item["pending_upgrades"], 0)
                self.assertEqual(item["pending"], 1)
                self.assertFalse(item["root"].exists())
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))
            for vp_name, vp in report["viewports"].items():
                self.assertEqual(vp["viewport"], vp_name)
                self.assertEqual(vp["status"], "passed")
                self.assertEqual(len(vp["checks"]), 1)
                self.assertIs(vp["http_preflight"]["ok"], True)
                self.assertIs(vp["cleanup"]["ok"], True)
                self.assertIs(vp["cleanup"]["temp_root"]["removed"], True)
                self.assertIs(vp["cleanup"]["server"]["ok"], True)
                self.assertIs(vp["cleanup"]["browser"]["ok"], True)
            self.assertIs(report["cleanup"]["ok"], True)
            summary = report["summary"]
            self.assertEqual(summary["viewports_total"], 2)
            self.assertEqual(summary["viewports_passed"], 2)
            self.assertEqual(summary["viewports_failed"], 0)
            self.assertEqual(summary["checks_total"], 2)
            self.assertEqual(summary["checks_passed"], 2)
            self.assertIs(summary["cleanup_ok"], True)
            self.assertIs(summary["acceptance"], False)
            self.assertEqual(summary["exit_code"], 0)

    def test_records_scenario_failure_is_nonzero_keeps_details_and_runs_other_viewport(self):
        module = getattr(rb, "records_scenario", None)
        self.assertIsNotNone(module, "records 场景模块尚未接入")

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update, evidence_dir):
            if viewport_name == "desktop-1280x900":
                raise RuntimeError("synthetic records step failure")
            return {"status": "passed", "checks": [{"id": "records.fake.mobile", "ok": True, "evidence": "ok"}],
                    "failures": []}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "records-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "records", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1500:], err))
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            desktop = report["viewports"]["desktop-1280x900"]
            mobile = report["viewports"]["mobile-375x812"]
            self.assertEqual(desktop["status"], "failed")
            self.assertIn("synthetic records step failure", desktop["fatal"])
            self.assertTrue(any(f.get("check") == "fatal" for f in desktop["failures"]), desktop["failures"])
            self.assertIn("synthetic records step failure", json.dumps(desktop["failure_detail"]))
            self.assertIs(desktop["cleanup"]["ok"], True)
            self.assertIs(desktop["cleanup"]["temp_root"]["removed"], True)
            self.assertEqual(mobile["status"], "passed")
            self.assertIs(mobile["cleanup"]["ok"], True)
            summary = report["summary"]
            self.assertEqual(summary["viewports_total"], 2)
            self.assertEqual(summary["viewports_passed"], 1)
            self.assertEqual(summary["viewports_failed"], 1)
            self.assertEqual(summary["exit_code"], 1)
            self.assertIs(report["cleanup"]["ok"], True)
            self.assertTrue(any(f.get("viewport") == "desktop-1280x900" and f.get("check") == "fatal"
                                for f in report["failures"]), report["failures"])
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))

    def test_records_scenario_cleanup_failure_fails_even_if_checks_pass(self):
        module = getattr(rb, "records_scenario", None)
        self.assertIsNotNone(module, "records 场景模块尚未接入")

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update, evidence_dir):
            return {"status": "passed", "checks": [{"id": "records.fake." + viewport_name, "ok": True}], "failures": []}

        real_remove = rb._remove_temp_root
        calls = {"n": 0}

        def remove_but_report_first_failure(root, *args, **kwargs):
            report = real_remove(root, *args, **kwargs)
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ok": False, "removed": False, "attempts": 8, "errors": ["synthetic cleanup failure"]}
            return report

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "records-cleanup-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                stack.enter_context(mock.patch.object(rb, "_remove_temp_root", side_effect=remove_but_report_first_failure))
                code, report, out, err = _run_cli(["--scenario", "records", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1500:], err))
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["cleanup"]["ok"], False)
            desktop = report["viewports"]["desktop-1280x900"]
            mobile = report["viewports"]["mobile-375x812"]
            self.assertEqual(desktop["status"], "failed")
            self.assertIs(desktop["cleanup"]["ok"], False)
            self.assertIs(desktop["cleanup"]["temp_root"]["ok"], False)
            self.assertEqual(mobile["status"], "passed")
            self.assertIs(mobile["cleanup"]["ok"], True)
            self.assertTrue(any(f.get("viewport") == "desktop-1280x900" and f.get("check") == "cleanup.temp_root"
                                for f in report["failures"]), report["failures"])
            self.assertEqual(report["summary"]["exit_code"], 1)
            self.assertIs(report["summary"]["cleanup_ok"], False)
            self.assertTrue(all(not p.exists() for p in created))

    def test_records_scenario_returned_failure_keeps_reproducible_detail(self):
        module = getattr(rb, "records_scenario", None)
        self.assertIsNotNone(module, "records 场景模块尚未接入")
        detail = {"step": "upgrade_a1_preview", "message": "升级预览结果未出现",
                  "url": "http://127.0.0.1:<temp>/records?record_id=16",
                  "flash": "升级预览未完成", "body_excerpt": "只保留有界页面摘要",
                  "last_responses": [{"method": "POST", "path": "/api/records/record_upgrade_preview", "status": 200}]}

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update, evidence_dir):
            if viewport_name == "desktop-1280x900":
                return {
                    "ok": False, "status": "failed",
                    "checks": [{"id": "records.upgrade.a1.preview_result_wait", "ok": False, "evidence": "升级预览结果未出现"}],
                    "failures": [{"check": "records.upgrade.a1.preview_result_wait", "message": "升级预览结果未出现",
                                  "evidence": "升级预览结果未出现"}],
                    "failure_detail": detail,
                }
            return {"ok": True, "status": "passed", "checks": [{"id": "records.fake.mobile", "ok": True}], "failures": []}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "records-detail-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "records", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1500:], err))
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            desktop = report["viewports"]["desktop-1280x900"]
            mobile = report["viewports"]["mobile-375x812"]
            self.assertEqual(desktop["status"], "failed")
            self.assertEqual(desktop["fatal"], "")
            self.assertEqual(desktop["failure_detail"], detail)
            self.assertEqual(desktop["checks"], [{"id": "records.upgrade.a1.preview_result_wait", "ok": False,
                                                  "evidence": "升级预览结果未出现"}])
            self.assertTrue(any(f.get("check") == "records.upgrade.a1.preview_result_wait" for f in desktop["failures"]))
            self.assertTrue(any(f.get("viewport") == "desktop-1280x900"
                                and f.get("check") == "records.upgrade.a1.preview_result_wait"
                                and f.get("message") == "升级预览结果未出现" for f in report["failures"]), report["failures"])
            self.assertIs(desktop["cleanup"]["ok"], True)
            self.assertEqual(mobile["status"], "passed")
            self.assertIs(mobile["cleanup"]["ok"], True)
            self.assertEqual(report["summary"]["viewports_passed"], 1)
            self.assertEqual(report["summary"]["viewports_failed"], 1)
            self.assertEqual(report["summary"]["checks_total"], 2)
            self.assertEqual(report["summary"]["checks_passed"], 1)
            self.assertEqual(report["summary"]["exit_code"], 1)
            self.assertTrue(all(not p.exists() for p in created))


class ReworkBrowserMergeScenarioTest(unittest.TestCase):
    """--scenario reorg-merge orchestration: baseline seed per viewport + cleanup guard.

    These unit cases patch the per-viewport merge runner and Playwright launch, so
    they never start Chromium. The real dual-viewport merge scenario runs with
    `--scenario reorg-merge`.
    """

    def test_reorg_merge_scenario_runs_two_independent_baseline_seeds_and_cleans_up(self):
        module = getattr(rb, "merge_scenario", None)
        self.assertIsNotNone(module, "reorg-merge 场景模块尚未接入")
        seen: list[dict] = []
        names_seen: list[str] = []

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            self.assertTrue(Path(acc.root).is_dir(), "运行场景时临时根必须存在")
            conn = sqlite3.connect(fixture["world_db"])
            try:
                head = conn.execute(
                    "SELECT head_version FROM field_templates WHERE template_id=?", (fixture["templates"]["a"],)
                ).fetchone()[0]
                retain_name = conn.execute(
                    "SELECT canonical_name FROM entities WHERE object_id=?", (fixture["entities"]["a1"],)
                ).fetchone()[0]
                absorb_name = conn.execute(
                    "SELECT canonical_name FROM entities WHERE object_id=?", (fixture["entities"]["a2"],)
                ).fetchone()[0]
                drafts = conn.execute("SELECT COUNT(*) FROM reorg_changesets WHERE status='draft'").fetchone()[0]
                pending = conn.execute("SELECT COUNT(*) FROM proposals WHERE review_status='pending'").fetchone()[0]
                if not seen:
                    # First viewport mutates its seed; the second must still get fresh baseline data.
                    conn.execute("UPDATE entities SET canonical_name=? WHERE object_id=?",
                                 ("FIRST-VIEWPORT-MUTATION", fixture["entities"]["a2"]))
                    conn.commit()
            finally:
                conn.close()
            idx = sqlite3.connect(fixture["index_db"])
            try:
                chunks = idx.execute(
                    "SELECT COUNT(*) FROM chunks WHERE parent_type='object' AND parent_id IN (?,?)",
                    (str(fixture["entities"]["a1"]), str(fixture["entities"]["a2"])),
                ).fetchone()[0]
            finally:
                idx.close()
            seen.append({"viewport": viewport_name, "viewport_size": list(viewport), "root": Path(acc.root),
                         "head": head, "retain_name": retain_name, "absorb_name": absorb_name,
                         "drafts": drafts, "pending": pending, "chunks": chunks,
                         "has_records_scenario_key": "records_scenario" in fixture})
            names_seen.append(absorb_name)
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "merge.fake." + viewport_name, "ok": True, "evidence": "stub"}],
                    "failures": [], "requests": {"post_count": 1, "posts": []}}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "reorg-merge.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "reorg-merge", "--report", str(report_path)])
            self.assertEqual(code, 0, (out[-1500:], err))
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "reorg-merge")
            self.assertEqual(report["status"], "passed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            self.assertEqual(list(report["viewports"].keys()), list(rb.VIEWPORTS.keys()))
            self.assertEqual(fake.calls, ["open", "close", "open", "close"])
            self.assertEqual([item["viewport"] for item in seen], list(rb.VIEWPORTS.keys()))
            self.assertEqual([item["viewport_size"] for item in seen],
                             [list(rb.VIEWPORTS[name]) for name in rb.VIEWPORTS])
            self.assertEqual(names_seen, ["回滚步骤与责任人表", "回滚步骤与责任人表"])
            self.assertNotEqual(seen[0]["root"], seen[1]["root"])
            for item in seen:
                self.assertTrue(item["root"].name.startswith("rework-browser-"))
                self.assertEqual(item["head"], 1, "reorg-merge 必须用基线合成夹具，而不是记录场景的模板 v2 种子")
                self.assertEqual(item["retain_name"], "发布前交接核对清单")
                self.assertEqual(item["absorb_name"], "回滚步骤与责任人表")
                self.assertEqual(item["drafts"], 6)
                self.assertEqual(item["pending"], 1)
                self.assertEqual(item["chunks"], 2)
                self.assertFalse(item["has_records_scenario_key"])
                self.assertFalse(item["root"].exists())
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))
            for vp_name, vp in report["viewports"].items():
                self.assertEqual(vp["viewport"], vp_name)
                self.assertEqual(vp["status"], "passed")
                self.assertEqual(len(vp["checks"]), 1)
                self.assertIs(vp["http_preflight"]["ok"], True)
                self.assertIs(vp["cleanup"]["ok"], True)
                self.assertIs(vp["cleanup"]["temp_root"]["removed"], True)
                self.assertIs(vp["cleanup"]["server"]["ok"], True)
                self.assertIs(vp["cleanup"]["browser"]["ok"], True)
            self.assertIs(report["cleanup"]["ok"], True)
            summary = report["summary"]
            self.assertEqual(summary["viewports_total"], 2)
            self.assertEqual(summary["viewports_passed"], 2)
            self.assertEqual(summary["viewports_failed"], 0)
            self.assertEqual(summary["checks_total"], 2)
            self.assertEqual(summary["checks_passed"], 2)
            self.assertEqual(summary["post_requests_observed"], 2)
            self.assertIs(summary["cleanup_ok"], True)
            self.assertIs(summary["acceptance"], False)
            self.assertEqual(summary["exit_code"], 0)

    def test_reorg_merge_scenario_failure_is_nonzero_keeps_details_and_cleans_up(self):
        module = getattr(rb, "merge_scenario", None)
        self.assertIsNotNone(module, "reorg-merge 场景模块尚未接入")

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            if viewport_name == "desktop-1280x900":
                raise RuntimeError("synthetic reorg-merge failure")
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "merge.fake.mobile", "ok": True, "evidence": "ok"}], "failures": []}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "reorg-merge-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "reorg-merge", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1500:], err))
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "reorg-merge")
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            desktop = report["viewports"]["desktop-1280x900"]
            mobile = report["viewports"]["mobile-375x812"]
            self.assertEqual(desktop["status"], "failed")
            self.assertIn("synthetic reorg-merge failure", desktop["fatal"])
            self.assertIn("synthetic reorg-merge failure", json.dumps(desktop["failure_detail"]))
            self.assertTrue(any(f.get("check") == "fatal" for f in desktop["failures"]), desktop["failures"])
            self.assertIs(desktop["cleanup"]["ok"], True)
            self.assertEqual(mobile["status"], "passed")
            self.assertIs(mobile["cleanup"]["ok"], True)
            self.assertEqual(report["summary"]["viewports_passed"], 1)
            self.assertEqual(report["summary"]["viewports_failed"], 1)
            self.assertEqual(report["summary"]["exit_code"], 1)
            self.assertIs(report["cleanup"]["ok"], True)
            self.assertTrue(any(f.get("viewport") == "desktop-1280x900" and f.get("check") == "fatal"
                                for f in report["failures"]), report["failures"])
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))


class ReworkBrowserSplitScenarioTest(unittest.TestCase):
    """--scenario reorg-split orchestration: independent split seeds + cleanup.

    Unit cases patch the per-viewport split runner and Playwright launch, so they
    never start Chromium. The real dual-viewport split/trial/approval/recall/
    compensation flow runs separately with `--scenario reorg-split`.
    """

    def test_reorg_split_scenario_runs_two_independent_split_seeds_and_cleans_up(self):
        module = getattr(rb, "split_scenario", None)
        self.assertIsNotNone(module, "reorg-split 场景模块尚未接入")
        seen: list[dict] = []
        names_seen: list[str] = []

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            self.assertTrue(Path(acc.root).is_dir(), "运行场景时临时根必须存在")
            spec = fixture["split_source"]
            source_id = int(spec["object_id"])
            conn = sqlite3.connect(fixture["world_db"])
            try:
                name, status, version = conn.execute(
                    "SELECT e.canonical_name,o.status,o.version FROM entities e JOIN objects o ON o.id=e.object_id "
                    "WHERE o.id=?", (source_id,)
                ).fetchone()
                sources = conn.execute(
                    "SELECT COUNT(*) FROM object_sources WHERE object_id=?", (source_id,)
                ).fetchone()[0]
                links = conn.execute(
                    "SELECT COUNT(*) FROM links WHERE src_object_id=?", (source_id,)
                ).fetchone()[0]
                head = conn.execute(
                    "SELECT head_version FROM field_templates WHERE template_id=?", (fixture["templates"]["a"],)
                ).fetchone()[0]
                drafts = conn.execute("SELECT COUNT(*) FROM reorg_changesets WHERE status='draft'").fetchone()[0]
                pending = conn.execute("SELECT COUNT(*) FROM proposals WHERE review_status='pending'").fetchone()[0]
                if not seen:
                    # First viewport mutates its seed; the second must still get fresh source data.
                    conn.execute("UPDATE entities SET canonical_name=? WHERE object_id=?",
                                 ("FIRST-SPLIT-MUTATION", source_id))
                    conn.commit()
            finally:
                conn.close()
            idx = sqlite3.connect(fixture["index_db"])
            try:
                chunks = idx.execute(
                    "SELECT COUNT(*) FROM chunks WHERE parent_type='object' AND parent_id=?", (str(source_id),)
                ).fetchone()[0]
            finally:
                idx.close()
            seen.append({"viewport": viewport_name, "viewport_size": list(viewport), "root": Path(acc.root),
                         "name": name, "status": status, "version": version, "sources": sources,
                         "links": links, "head": head, "drafts": drafts, "pending": pending, "chunks": chunks})
            names_seen.append(name)
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "split.fake." + viewport_name, "ok": True, "evidence": "stub"}],
                    "failures": [], "requests": {"post_count": 1, "posts": []}}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "reorg-split.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "reorg-split", "--report", str(report_path)])
            self.assertEqual(code, 0, (out[-1500:], err))
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "reorg-split")
            self.assertEqual(report["status"], "passed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            self.assertEqual(list(report["viewports"].keys()), list(rb.VIEWPORTS.keys()))
            self.assertEqual(fake.calls, ["open", "close", "open", "close"])
            self.assertEqual([item["viewport"] for item in seen], list(rb.VIEWPORTS.keys()))
            self.assertEqual([item["viewport_size"] for item in seen],
                             [list(rb.VIEWPORTS[name]) for name in rb.VIEWPORTS])
            self.assertEqual(names_seen, ["发布交接与回滚综合条目（拆分源合成）", "发布交接与回滚综合条目（拆分源合成）"])
            self.assertNotEqual(seen[0]["root"], seen[1]["root"])
            for item in seen:
                self.assertTrue(item["root"].name.startswith("rework-browser-"))
                self.assertEqual(item["status"], "active")
                self.assertEqual(item["version"], 1)
                self.assertEqual(item["sources"], 2)
                self.assertEqual(item["links"], 2)
                self.assertGreaterEqual(item["chunks"], 1)
                self.assertEqual(item["head"], 1, "reorg-split 必须用基线合成夹具，而不是记录场景的模板 v2 种子")
                self.assertEqual(item["drafts"], 6)
                self.assertEqual(item["pending"], 1)
                self.assertFalse(item["root"].exists())
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))
            for vp_name, vp in report["viewports"].items():
                self.assertEqual(vp["viewport"], vp_name)
                self.assertEqual(vp["status"], "passed")
                self.assertEqual(len(vp["checks"]), 1)
                self.assertIs(vp["http_preflight"]["ok"], True)
                self.assertIs(vp["cleanup"]["ok"], True)
                self.assertIs(vp["cleanup"]["temp_root"]["removed"], True)
                self.assertIs(vp["cleanup"]["server"]["ok"], True)
                self.assertIs(vp["cleanup"]["browser"]["ok"], True)
            self.assertIs(report["cleanup"]["ok"], True)
            summary = report["summary"]
            self.assertEqual(summary["viewports_total"], 2)
            self.assertEqual(summary["viewports_passed"], 2)
            self.assertEqual(summary["viewports_failed"], 0)
            self.assertEqual(summary["checks_total"], 2)
            self.assertEqual(summary["checks_passed"], 2)
            self.assertEqual(summary["post_requests_observed"], 2)
            self.assertIs(summary["cleanup_ok"], True)
            self.assertIs(summary["acceptance"], False)
            self.assertEqual(summary["exit_code"], 0)

    def test_reorg_split_scenario_failure_is_nonzero_keeps_details_and_cleans_up(self):
        module = getattr(rb, "split_scenario", None)
        self.assertIsNotNone(module, "reorg-split 场景模块尚未接入")

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            if viewport_name == "desktop-1280x900":
                raise RuntimeError("synthetic reorg-split failure")
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "split.fake.mobile", "ok": True, "evidence": "ok"}], "failures": []}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "reorg-split-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "reorg-split", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1500:], err))
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "reorg-split")
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            desktop = report["viewports"]["desktop-1280x900"]
            mobile = report["viewports"]["mobile-375x812"]
            self.assertEqual(desktop["status"], "failed")
            self.assertIn("synthetic reorg-split failure", desktop["fatal"])
            self.assertIn("synthetic reorg-split failure", json.dumps(desktop["failure_detail"]))
            self.assertTrue(any(f.get("check") == "fatal" for f in desktop["failures"]), desktop["failures"])
            self.assertIs(desktop["cleanup"]["ok"], True)
            self.assertEqual(mobile["status"], "passed")
            self.assertIs(mobile["cleanup"]["ok"], True)
            self.assertEqual(report["summary"]["viewports_passed"], 1)
            self.assertEqual(report["summary"]["viewports_failed"], 1)
            self.assertEqual(report["summary"]["exit_code"], 1)
            self.assertIs(report["cleanup"]["ok"], True)
            self.assertTrue(any(f.get("viewport") == "desktop-1280x900" and f.get("check") == "fatal"
                                for f in report["failures"]), report["failures"])
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))


class ReworkBrowserClassificationScenarioTest(unittest.TestCase):
    """--scenario classification orchestration: independent seeds per viewport + cleanup.

    Unit cases patch the per-viewport classification runner and Playwright launch, so
    they never start Chromium. The real dual-viewport template/classification form
    scenario runs separately with `--scenario classification`.
    """

    def test_classification_scenario_runs_two_independent_seeds_and_cleans_up(self):
        module = getattr(rb, "classification_scenario", None)
        self.assertIsNotNone(module, "classification 场景模块尚未接入")
        seen: list[dict] = []
        heads_seen: list[list] = []

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            self.assertTrue(Path(acc.root).is_dir(), "运行场景时临时根必须存在")
            conn = sqlite3.connect(fixture["world_db"])
            try:
                tpl_heads = [tuple(r) for r in conn.execute(
                    "SELECT template_id,head_version FROM field_templates ORDER BY template_id").fetchall()]
                cls_heads = [tuple(r) for r in conn.execute(
                    "SELECT class_id,head_version FROM semantic_classes ORDER BY class_id").fetchall()]
                tpl_versions = conn.execute("SELECT COUNT(*) FROM field_template_versions").fetchone()[0]
                cls_versions = conn.execute("SELECT COUNT(*) FROM semantic_class_versions").fetchone()[0]
                cls_names = [str(r[0]) for r in conn.execute(
                    "SELECT definition_json FROM semantic_class_versions ORDER BY class_id,version").fetchall()]
                pending = conn.execute("SELECT COUNT(*) FROM proposals WHERE review_status='pending'").fetchone()[0]
                if not seen:
                    # First viewport mutates its seed; the second must get the untouched baseline.
                    conn.execute("UPDATE field_templates SET head_version=99 WHERE template_id=1")
                    conn.execute("UPDATE semantic_classes SET head_version=99 WHERE class_id=1")
                    conn.commit()
            finally:
                conn.close()
            seen.append({"viewport": viewport_name, "viewport_size": list(viewport), "root": Path(acc.root),
                         "tpl_heads": tpl_heads, "cls_heads": cls_heads, "tpl_versions": tpl_versions,
                         "cls_versions": cls_versions, "pending": pending, "cls_names": cls_names})
            heads_seen.append(cls_heads)
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "classification.fake." + viewport_name, "ok": True, "evidence": "stub"}],
                    "failures": [], "requests": {"post_count": 1, "posts": []}}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "classification.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "classification", "--report", str(report_path)])
            self.assertEqual(code, 0, (out[-1500:], err))
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "classification")
            self.assertEqual(report["status"], "passed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            self.assertEqual(list(report["viewports"].keys()), list(rb.VIEWPORTS.keys()))
            self.assertEqual(fake.calls, ["open", "close", "open", "close"])
            self.assertEqual([item["viewport"] for item in seen], list(rb.VIEWPORTS.keys()))
            self.assertEqual([item["viewport_size"] for item in seen],
                             [list(rb.VIEWPORTS[name]) for name in rb.VIEWPORTS])
            self.assertNotEqual(seen[0]["root"], seen[1]["root"])
            for item in seen:
                self.assertTrue(item["root"].name.startswith("rework-browser-"))
                self.assertEqual(item["tpl_heads"], [(1, 1), (2, 1)])
                self.assertEqual(item["cls_heads"], [(1, 1), (2, 1), (3, 1)])
                self.assertEqual(item["tpl_versions"], 2)
                self.assertEqual(item["cls_versions"], 3)
                self.assertEqual(item["pending"], 1)
                self.assertTrue(any("发布交接与回滚（合成）" in name for name in item["cls_names"]))
                self.assertTrue(any("版本排期与灰度观察（合成）" in name for name in item["cls_names"]))
                self.assertTrue(any("读书会排期（合成）" in name for name in item["cls_names"]))
                self.assertFalse(item["root"].exists())
            self.assertEqual(heads_seen, [[(1, 1), (2, 1), (3, 1)], [(1, 1), (2, 1), (3, 1)]])
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))
            for vp_name, vp in report["viewports"].items():
                self.assertEqual(vp["viewport"], vp_name)
                self.assertEqual(vp["status"], "passed")
                self.assertEqual(len(vp["checks"]), 1)
                self.assertIs(vp["http_preflight"]["ok"], True)
                self.assertIs(vp["cleanup"]["ok"], True)
                self.assertIs(vp["cleanup"]["temp_root"]["removed"], True)
                self.assertIs(vp["cleanup"]["server"]["ok"], True)
                self.assertIs(vp["cleanup"]["browser"]["ok"], True)
            self.assertIs(report["cleanup"]["ok"], True)
            summary = report["summary"]
            self.assertEqual(summary["viewports_total"], 2)
            self.assertEqual(summary["viewports_passed"], 2)
            self.assertEqual(summary["viewports_failed"], 0)
            self.assertEqual(summary["checks_total"], 2)
            self.assertEqual(summary["checks_passed"], 2)
            self.assertEqual(summary["post_requests_observed"], 2)
            self.assertIs(summary["cleanup_ok"], True)
            self.assertIs(summary["acceptance"], False)
            self.assertEqual(summary["exit_code"], 0)

    def test_classification_scenario_failure_is_nonzero_keeps_details_and_cleans_up(self):
        module = getattr(rb, "classification_scenario", None)
        self.assertIsNotNone(module, "classification 场景模块尚未接入")

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            if viewport_name == "desktop-1280x900":
                raise RuntimeError("synthetic classification failure")
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "classification.fake.mobile", "ok": True, "evidence": "ok"}], "failures": []}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "classification-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "classification", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1500:], err))
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "classification")
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            desktop = report["viewports"]["desktop-1280x900"]
            mobile = report["viewports"]["mobile-375x812"]
            self.assertEqual(desktop["status"], "failed")
            self.assertIn("synthetic classification failure", desktop["fatal"])
            self.assertIn("synthetic classification failure", json.dumps(desktop["failure_detail"]))
            self.assertTrue(any(f.get("check") == "fatal" for f in desktop["failures"]), desktop["failures"])
            self.assertIs(desktop["cleanup"]["ok"], True)
            self.assertEqual(mobile["status"], "passed")
            self.assertIs(mobile["cleanup"]["ok"], True)
            self.assertEqual(report["summary"]["viewports_passed"], 1)
            self.assertEqual(report["summary"]["viewports_failed"], 1)
            self.assertEqual(report["summary"]["exit_code"], 1)
            self.assertIs(report["cleanup"]["ok"], True)
            self.assertTrue(any(f.get("viewport") == "desktop-1280x900" and f.get("check") == "fatal"
                                for f in report["failures"]), report["failures"])
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))


class ReworkBrowserModelSettingsScenarioTest(unittest.TestCase):
    """--scenario model-settings orchestration: fresh virtual local provider per viewport."""

    def test_model_settings_scenario_runs_two_independent_seeds_and_cleans_up(self):
        module = getattr(rb, "models_scenario", None)
        self.assertIsNotNone(module, "model-settings 场景模块尚未接入")
        seen: list[dict] = []

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            service = fixture["model_service"]
            spec = fixture["models_scenario"]
            self.assertEqual(service.hits, [], "虚拟本地服务在场景开始前不得收到请求")
            self.assertTrue(service.url.startswith("http://127.0.0.1:"), service.url)
            self.assertEqual(spec["primary"], "synth-primary")
            self.assertEqual(spec["backup"], "synth-backup")
            conn = sqlite3.connect(fixture["world_db"])
            try:
                status = conn.execute("SELECT review_status FROM proposals WHERE id=1").fetchone()[0]
                if not seen:
                    conn.execute("UPDATE proposals SET review_status='conflict' WHERE id=1")
                    conn.commit()
            finally:
                conn.close()
            work = sqlite3.connect(fixture["worklog_db"])
            try:
                profiles = work.execute("SELECT COUNT(*) FROM studio_profiles").fetchone()[0]
            finally:
                work.close()
            seen.append({"viewport": viewport_name, "viewport_size": list(viewport), "root": Path(acc.root),
                         "service": service, "url": service.url, "proposal_status": status, "profiles": profiles})
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "model-settings.fake." + viewport_name, "ok": True, "evidence": "stub"}],
                    "failures": [], "requests": {"post_count": 1, "posts": []}}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "model-settings.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "model-settings", "--report", str(report_path)])
            self.assertEqual(code, 0, (out[-1500:], err))
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "model-settings")
            self.assertEqual(report["status"], "passed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            self.assertEqual(list(report["viewports"].keys()), list(rb.VIEWPORTS.keys()))
            self.assertEqual(fake.calls, ["open", "close", "open", "close"])
            self.assertEqual([item["viewport"] for item in seen], list(rb.VIEWPORTS.keys()))
            self.assertEqual([item["viewport_size"] for item in seen], [list(rb.VIEWPORTS[n]) for n in rb.VIEWPORTS])
            self.assertNotEqual(seen[0]["root"], seen[1]["root"])
            self.assertNotEqual(seen[0]["url"], seen[1]["url"])
            for item in seen:
                self.assertTrue(item["root"].name.startswith("rework-browser-"))
                self.assertEqual(item["proposal_status"], "approved")
                self.assertEqual(item["profiles"], 0)
                self.assertEqual(item["service"].hits, [])
                self.assertFalse(item["service"].thread.is_alive(), "虚拟本地服务线程应随视口清理停止")
                self.assertFalse(item["root"].exists())
            for vp_name, vp in report["viewports"].items():
                self.assertEqual(vp["status"], "passed")
                self.assertEqual(len(vp["checks"]), 1)
                self.assertIs(vp["cleanup"]["ok"], True)
                self.assertIs(vp["cleanup"]["model_service"]["ok"], True)
                self.assertEqual(vp["cleanup"]["model_service"]["hits"], 0)
                self.assertIs(vp["cleanup"]["temp_root"]["removed"], True)
            self.assertIs(report["cleanup"]["ok"], True)
            self.assertEqual(report["summary"]["checks_total"], 2)
            self.assertEqual(report["summary"]["checks_passed"], 2)
            self.assertIs(report["summary"]["cleanup_ok"], True)
            self.assertIs(report["summary"]["acceptance"], False)
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))

    def test_model_settings_scenario_failure_is_nonzero_keeps_details_and_cleans_up(self):
        module = getattr(rb, "models_scenario", None)
        self.assertIsNotNone(module, "model-settings 场景模块尚未接入")
        services: list[Any] = []

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            services.append(fixture["model_service"])
            if viewport_name == "desktop-1280x900":
                raise RuntimeError("synthetic model-settings failure")
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "model-settings.fake.mobile", "ok": True, "evidence": "ok"}], "failures": []}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "model-settings-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "model-settings", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1500:], err))
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["scenario"], "model-settings")
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            desktop = report["viewports"]["desktop-1280x900"]
            mobile = report["viewports"]["mobile-375x812"]
            self.assertEqual(desktop["status"], "failed")
            self.assertIn("synthetic model-settings failure", desktop["fatal"])
            self.assertIn("synthetic model-settings failure", json.dumps(desktop["failure_detail"]))
            self.assertIs(desktop["cleanup"]["ok"], True)
            self.assertIs(desktop["cleanup"]["model_service"]["ok"], True)
            self.assertEqual(desktop["cleanup"]["model_service"]["hits"], 0)
            self.assertEqual(mobile["status"], "passed")
            self.assertIs(mobile["cleanup"]["ok"], True)
            self.assertEqual(report["summary"]["viewports_passed"], 1)
            self.assertEqual(report["summary"]["viewports_failed"], 1)
            self.assertIs(report["cleanup"]["ok"], True)
            self.assertTrue(all(not svc.thread.is_alive() for svc in services))
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))


class ReworkBrowserMemoryReviewScenarioTest(unittest.TestCase):
    """--scenario memory-review orchestration: fresh pending_review draft per viewport."""

    def test_memory_review_scenario_runs_two_independent_seeds_and_cleans_up(self):
        module = getattr(rb, "memory_scenario", None)
        self.assertIsNotNone(module, "memory-review 场景模块尚未接入")
        seen: list[dict] = []

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            spec = fixture["memory_scenario"]
            self.assertEqual(spec["calls"], ["screen", "curator"])
            self.assertIs(spec["worker_running_after_fixture"], False)
            self.assertEqual(spec["draft_status"], "pending_review")
            self.assertEqual(spec["item_count"], 2)
            self.assertEqual(spec["titles"], ["小林整理群精华", "周三资料群公告"])
            self.assertEqual(spec["source_uids"], ["apirev-src1", "apirev-src2"])
            work = sqlite3.connect(fixture["worklog_db"])
            try:
                status = work.execute("SELECT status FROM memory_drafts WHERE id=?", (spec["draft_id"],)).fetchone()[0]
                if not seen:
                    work.execute("UPDATE memory_drafts SET status='superseded' WHERE id=?", (spec["draft_id"],))
                    work.commit()
            finally:
                work.close()
            world = sqlite3.connect(fixture["world_db"])
            try:
                proposals = world.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
                turns = world.execute("SELECT COUNT(*) FROM runtime_turns WHERE status='confirmed'").fetchone()[0]
            finally:
                world.close()
            seen.append({"viewport": viewport_name, "viewport_size": list(viewport), "root": Path(acc.root),
                         "draft_status": status, "proposals": proposals, "turns": turns})
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "memory-review.fake." + viewport_name, "ok": True, "evidence": "stub"}],
                    "failures": [], "requests": {"post_count": 1, "posts": []}}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "memory-review.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "memory-review", "--report", str(report_path)])
            self.assertEqual(code, 0, (out[-1500:], err))
            self.assertIsNotNone(report)
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["mode"], "scenario")
            self.assertEqual(report["scenario"], "memory-review")
            self.assertEqual(report["status"], "passed")
            self.assertIs(report["acceptance"], False)
            self.assertIs(report["accepted"], False)
            self.assertEqual(fake.calls, ["open", "close", "open", "close"])
            self.assertEqual([item["viewport"] for item in seen], list(rb.VIEWPORTS.keys()))
            self.assertEqual([item["viewport_size"] for item in seen], [list(rb.VIEWPORTS[n]) for n in rb.VIEWPORTS])
            self.assertNotEqual(seen[0]["root"], seen[1]["root"])
            for item in seen:
                self.assertTrue(item["root"].name.startswith("rework-browser-"))
                self.assertEqual(item["draft_status"], "pending_review")
                self.assertEqual(item["proposals"], 9)
                self.assertEqual(item["turns"], 1)
                self.assertFalse(item["root"].exists())
            for vp_name, vp in report["viewports"].items():
                self.assertEqual(vp["status"], "passed")
                self.assertEqual(len(vp["checks"]), 1)
                self.assertIs(vp["cleanup"]["ok"], True)
                self.assertIs(vp["cleanup"]["temp_root"]["removed"], True)
                self.assertNotIn("model_service", vp["cleanup"])
            self.assertIs(report["cleanup"]["ok"], True)
            self.assertEqual(report["summary"]["checks_total"], 2)
            self.assertEqual(report["summary"]["checks_passed"], 2)
            self.assertIs(report["summary"]["acceptance"], False)
            self.assertEqual(len(created), 2)
            self.assertTrue(all(not p.exists() for p in created))

    def test_memory_review_scenario_failure_is_nonzero_keeps_details_and_cleans_up(self):
        module = getattr(rb, "memory_scenario", None)
        self.assertIsNotNone(module, "memory-review 场景模块尚未接入")

        def fake_run(acc, *, viewport_name, viewport, fixture, force_record_update=None, evidence_dir=None):
            if viewport_name == "desktop-1280x900":
                raise RuntimeError("synthetic memory-review failure")
            return {"ok": True, "status": "passed",
                    "checks": [{"id": "memory-review.fake.mobile", "ok": True, "evidence": "ok"}], "failures": []}

        fake = _FakeBrowser()
        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "memory-review-failed.json"
            created, patcher = _track_tempdirs()
            with patcher, ExitStack() as stack:
                fake.enter(stack)
                stack.enter_context(mock.patch.object(module, "run_viewport_scenario", side_effect=fake_run))
                code, report, out, err = _run_cli(["--scenario", "memory-review", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1500:], err))
            self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
            self.assertEqual(report["scenario"], "memory-review")
            self.assertEqual(report["status"], "failed")
            self.assertIs(report["acceptance"], False)
            desktop = report["viewports"]["desktop-1280x900"]
            mobile = report["viewports"]["mobile-375x812"]
            self.assertEqual(desktop["status"], "failed")
            self.assertIn("synthetic memory-review failure", desktop["fatal"])
            self.assertIn("synthetic memory-review failure", json.dumps(desktop["failure_detail"]))
            self.assertIs(desktop["cleanup"]["ok"], True)
            self.assertEqual(mobile["status"], "passed")
            self.assertIs(mobile["cleanup"]["ok"], True)
            self.assertIs(report["cleanup"]["ok"], True)
            self.assertEqual(len(created), 2)
    def test_memory_fixture_really_consumes_one_queued_event_and_closes_worker(self):
        with tempfile.TemporaryDirectory(prefix="wxbot-memory-fixture-test-") as folder:
            info = rb.seed_memory_fixture(Path(folder))
            spec = info["memory_scenario"]
            self.assertEqual(spec["calls"], ["screen", "curator"])
            self.assertIs(spec["worker_running_after_fixture"], False)
            self.assertEqual(spec["draft_status"], "pending_review")
            self.assertEqual(spec["item_count"], 2)
            self.assertEqual(spec["titles"], ["小林整理群精华", "周三资料群公告"])
            self.assertNotIn("model_service", info)
            self.assertNotIn("api_key", json.dumps(info, ensure_ascii=False))
            self.assertIs(rb.cleanup_fixture(info), None)
            work_uri = Path(info["worklog_db"]).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(work_uri, uri=True)) as work:
                drafts = work.execute("SELECT id,status,account_scope_id,group_scope_id,content_json FROM memory_drafts").fetchall()
                jobs = work.execute("SELECT status,attempts,draft_id FROM memory_jobs").fetchall()
                events = work.execute("SELECT COUNT(*) FROM memory_events").fetchone()[0]
            self.assertEqual(len(drafts), 1)
            self.assertEqual(str(drafts[0][0]), spec["draft_id"])
            self.assertEqual(drafts[0][1:4], ("pending_review", info["accounts"]["a"], info["groups"]["a"]))
            self.assertEqual(jobs, [("completed", 1, spec["draft_id"])])
            self.assertEqual(events, 1)
            items = json.loads(drafts[0][4])["items"]
            self.assertEqual([item["fields"] for item in items], [
                {"term": "小林整理群精华", "meaning": "每周三负责整理群精华"},
                {"term": "周三资料群公告", "meaning": "资料放群公告"},
            ])
            world_uri = Path(info["world_db"]).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(world_uri, uri=True)) as world:
                self.assertEqual(world.execute("SELECT COUNT(*) FROM proposals").fetchone()[0], 9)
                self.assertEqual(world.execute("SELECT COUNT(*) FROM objects").fetchone()[0], 18)
                self.assertEqual(world.execute("SELECT COUNT(*) FROM memes").fetchone()[0], 0)
                self.assertEqual(world.execute("SELECT COUNT(*) FROM object_sources").fetchone()[0], 0)
                self.assertEqual(world.execute("SELECT COUNT(*) FROM runtime_turns WHERE status='confirmed'").fetchone()[0], 1)


class ReworkBrowserAllScenariosTest(unittest.TestCase):
    """--all aggregate gate: unit doubles only, never launches a browser."""

    def test_all_aggregate_accepts_only_six_scenarios_two_viewports_all_green(self):
        report = rb._aggregate_all_scenario_reports(_all_ok_reports())
        self.assertEqual(report["mode"], "all")
        self.assertEqual(report["status"], "passed")
        self.assertIs(report["acceptance"], True)
        self.assertIs(report["accepted"], True)
        self.assertEqual(report["expected_scenarios"], list(rb.SCENARIO_NAMES))
        self.assertEqual(report["expected_viewports"], list(rb.VIEWPORTS))
        self.assertEqual(report["scenario_order"], list(rb.SCENARIO_NAMES))
        self.assertEqual(list(report["scenarios"].keys()), list(rb.SCENARIO_NAMES))
        expected_gates = {
            "six_scenarios_complete": True,
            "both_viewports_passed": True,
            "checks_nonzero_all": True,
            "zero_external_network": True,
            "cleanup_ok": True,
            "no_unexpected_scenarios": True,
        }
        self.assertEqual(report["acceptance_gates"], expected_gates)
        for name in rb.SCENARIO_NAMES:
            entry = report["scenarios"][name]
            self.assertIs(entry["present"], True)
            self.assertEqual(entry["status"], "passed")
            self.assertEqual(list(entry["viewports"].keys()), list(rb.VIEWPORTS))
            for vp_name in rb.VIEWPORTS:
                detail = entry["viewports"][vp_name]
                self.assertEqual(detail["status"], "passed")
                self.assertEqual((detail["checks_total"], detail["checks_passed"], detail["checks_failed"]), (2, 2, 0))
                self.assertEqual(detail["failed_steps"], [])
                self.assertIs(detail["http_ok"], True)
                self.assertIs(detail["http_preflight"]["ok"], True)
                self.assertIs(detail["network"]["ok"], True)
                self.assertEqual(detail["network"]["external_network_attempts"], [])
                self.assertEqual(detail["network"]["external_attempts_count"], 0)
                self.assertEqual(detail["network"]["http_posts"], 2)
                self.assertEqual(detail["network"]["local_http_requests"], 5)
                self.assertIs(detail["cleanup_ok"], True)
                self.assertIs(detail["cleanup"]["ok"], True)
                self.assertEqual(detail["calls"]["scenario_runs"], 1)
                self.assertEqual(detail["calls"]["browser_opens"], 1)
                self.assertEqual(detail["calls"]["http_posts"], 2)
                self.assertEqual(detail["calls"]["local_http_requests"], 5)
        summary = report["summary"]
        self.assertEqual(summary["scenarios_expected"], 6)
        self.assertEqual(summary["scenarios_present"], 6)
        self.assertEqual(summary["scenarios_passed"], 6)
        self.assertEqual(summary["scenarios_failed"], 0)
        self.assertEqual(summary["scenarios_missing"], [])
        self.assertEqual(summary["unexpected_scenarios"], [])
        self.assertEqual(summary["viewports_expected"], 12)
        self.assertEqual(summary["viewports_passed"], 12)
        self.assertEqual(summary["viewports_failed"], 0)
        self.assertEqual(summary["checks_total"], 24)
        self.assertEqual(summary["checks_passed"], 24)
        self.assertEqual(summary["checks_failed"], 0)
        self.assertIs(summary["http_ok_all"], True)
        self.assertIs(summary["network_ok_all"], True)
        self.assertEqual(summary["external_network_attempts"], 0)
        self.assertIs(summary["cleanup_ok"], True)
        self.assertEqual(summary["calls"], {"scenario_runs": 12, "browser_opens": 12,
                                                "http_posts": 24, "local_http_requests": 60})
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(summary["status"], "passed")
        self.assertIs(summary["acceptance"], True)
        self.assertIs(summary["accepted"], True)
        self.assertTrue(all(summary["scenario_results"][name]["viewports"][vp]["status"] == "passed"
                            for name in rb.SCENARIO_NAMES for vp in rb.VIEWPORTS))
        self.assertIs(report["cleanup"]["ok"], True)
        self.assertEqual(report["failures"], [])

    def test_all_aggregate_rejects_missing_scenario(self):
        reports = _all_ok_reports()
        reports.pop("model-settings")
        report = rb._aggregate_all_scenario_reports(reports)
        self.assertIs(report["acceptance"], False)
        self.assertIs(report["accepted"], False)
        self.assertEqual(report["status"], "failed")
        summary = report["summary"]
        self.assertEqual(summary["exit_code"], 1)
        self.assertEqual(summary["scenarios_present"], 5)
        self.assertEqual(summary["scenarios_passed"], 5)
        self.assertEqual(summary["scenarios_failed"], 0)
        self.assertEqual(summary["scenarios_missing"], ["model-settings"])
        self.assertEqual(summary["viewports_passed"], 10)
        self.assertEqual(summary["viewports_failed"], 2)
        self.assertIs(report["acceptance_gates"]["six_scenarios_complete"], False)
        self.assertIs(report["acceptance_gates"]["both_viewports_passed"], False)
        self.assertIs(report["acceptance_gates"]["checks_nonzero_all"], False)
        self.assertIs(report["acceptance_gates"]["cleanup_ok"], False)
        entry = report["scenarios"]["model-settings"]
        self.assertIs(entry["present"], False)
        self.assertEqual(entry["status"], "missing")
        self.assertEqual(list(entry["viewports"].keys()), list(rb.VIEWPORTS))
        for detail in entry["viewports"].values():
            self.assertEqual(detail["status"], "missing")
            self.assertEqual(detail["checks_total"], 0)
            self.assertIs(detail["http_ok"], False)
            self.assertIs(detail["network"]["ok"], False)
            self.assertIs(detail["cleanup_ok"], False)
            self.assertEqual([item["step"] for item in detail["failed_steps"]], ["scenario.missing"])
        self.assertTrue(any(item.get("scenario") == "model-settings" and item.get("check") == "scenario.missing"
                            for item in report["failures"]), report["failures"])

    def test_all_aggregate_rejects_half_failed_suite_but_keeps_per_viewport_truth(self):
        reports = _all_ok_reports()
        failed_names = ("records", "reorg-split", "model-settings")
        for name in failed_names:
            mobile = reports[name]["viewports"]["mobile-375x812"]
            mobile.update({
                "status": "failed",
                "checks": [
                    {"id": name + ".mobile.ok", "ok": True, "evidence": "passed"},
                    {"id": name + ".mobile.broken", "ok": False, "evidence": "forced failure"},
                ],
                "failures": [{"check": name + ".mobile.broken", "message": "synthetic half failure",
                              "evidence": "forced failure"}],
                "failure_detail": {"step": "mobile.step", "message": "forced"},
            })
        report = rb._aggregate_all_scenario_reports(reports)
        self.assertIs(report["acceptance"], False)
        self.assertEqual(report["status"], "failed")
        summary = report["summary"]
        self.assertEqual(summary["exit_code"], 1)
        self.assertEqual(summary["scenarios_present"], 6)
        self.assertEqual(summary["scenarios_passed"], 3)
        self.assertEqual(summary["scenarios_failed"], 3)
        self.assertEqual(summary["viewports_passed"], 9)
        self.assertEqual(summary["viewports_failed"], 3)
        self.assertEqual((summary["checks_total"], summary["checks_passed"], summary["checks_failed"]), (24, 21, 3))
        self.assertIs(summary["http_ok_all"], True)
        self.assertIs(summary["network_ok_all"], True)
        self.assertIs(summary["cleanup_ok"], True)
        self.assertIs(report["acceptance_gates"]["both_viewports_passed"], False)
        self.assertIs(report["acceptance_gates"]["six_scenarios_complete"], True)
        self.assertEqual(report["scenarios"]["records"]["status"], "failed")
        self.assertEqual(report["scenarios"]["records"]["viewports"]["desktop-1280x900"]["status"], "passed")
        mobile = report["scenarios"]["records"]["viewports"]["mobile-375x812"]
        self.assertEqual(mobile["status"], "failed")
        self.assertEqual((mobile["checks_total"], mobile["checks_passed"], mobile["checks_failed"]), (2, 1, 1))
        self.assertEqual(mobile["failure_detail"], {"step": "mobile.step", "message": "forced"})
        self.assertEqual(mobile["failed_steps"][0]["step"], "records.mobile.broken")
        self.assertEqual(mobile["failed_steps"][0]["message"], "synthetic half failure")
        self.assertTrue(all(report["scenarios"][name]["status"] == "passed"
                            for name in rb.SCENARIO_NAMES if name not in failed_names))
        self.assertEqual(len(report["failures"]), 3)
        self.assertTrue(all(row["scenario"] in failed_names and row["viewport"] == "mobile-375x812"
                            for row in report["failures"]), report["failures"])
        self.assertTrue(any(row["scenario"] == "records" and row["check"] == "records.mobile.broken"
                            for row in report["failures"]), report["failures"])


    def test_all_aggregate_rejects_cleanup_failure_even_with_passing_checks(self):
        reports = _all_ok_reports()
        target = reports["classification"]["viewports"]["desktop-1280x900"]
        target["cleanup"] = {
            "ok": False,
            "temp_root": {"ok": False, "removed": False, "errors": ["synthetic cleanup failure"]},
            "server": {"ok": True},
            "browser": {"ok": True},
        }
        report = rb._aggregate_all_scenario_reports(reports)
        self.assertIs(report["acceptance"], False)
        self.assertIs(report["accepted"], False)
        self.assertEqual(report["status"], "failed")
        summary = report["summary"]
        self.assertEqual(summary["exit_code"], 1)
        self.assertEqual(summary["scenarios_passed"], 5)
        self.assertEqual(summary["scenarios_failed"], 1)
        self.assertEqual(summary["viewports_passed"], 11)
        self.assertEqual(summary["viewports_failed"], 1)
        self.assertIs(summary["cleanup_ok"], False)
        self.assertIs(summary["http_ok_all"], True)
        self.assertIs(summary["network_ok_all"], True)
        self.assertIs(report["acceptance_gates"]["cleanup_ok"], False)
        self.assertIs(report["acceptance_gates"]["both_viewports_passed"], False)
        self.assertIs(report["acceptance_gates"]["checks_nonzero_all"], True)
        detail = report["scenarios"]["classification"]["viewports"]["desktop-1280x900"]
        self.assertEqual(detail["status"], "failed")
        self.assertEqual((detail["checks_total"], detail["checks_passed"], detail["checks_failed"]), (2, 2, 0))
        self.assertIs(detail["http_ok"], True)
        self.assertIs(detail["cleanup_ok"], False)
        self.assertIs(detail["cleanup"]["temp_root"]["removed"], False)
        self.assertIn("cleanup.not_ok", [item["step"] for item in detail["failed_steps"]])
        self.assertEqual(report["scenarios"]["classification"]["viewports"]["mobile-375x812"]["status"], "passed")
        self.assertTrue(any(row["scenario"] == "classification" and row["viewport"] == "desktop-1280x900"
                            and row["check"] == "cleanup.not_ok" for row in report["failures"]), report["failures"])

    def test_all_aggregate_rejects_external_network_attempts_in_either_evidence_field(self):
        for where in ("viewport", "requests", "both"):
            with self.subTest(where=where):
                reports = _all_ok_reports()
                target = reports["classification"]["viewports"]["mobile-375x812"]
                attempt = {"kind": "http", "url": "https://example.invalid/external.js"}
                if where in ("viewport", "both"):
                    target["external_network_attempts"] = [dict(attempt)]
                if where in ("requests", "both"):
                    target["requests"]["external_network_attempts"] = [dict(attempt)]
                report = rb._aggregate_all_scenario_reports(reports)
                self.assertIs(report["acceptance"], False)
                self.assertEqual(report["status"], "failed")
                summary = report["summary"]
                self.assertEqual(summary["exit_code"], 1)
                self.assertIs(summary["http_ok_all"], True)
                self.assertIs(summary["network_ok_all"], False)
                self.assertEqual(summary["external_network_attempts"], 1)
                self.assertEqual(summary["viewports_passed"], 11)
                self.assertEqual(summary["viewports_failed"], 1)
                self.assertIs(summary["cleanup_ok"], True)
                self.assertIs(report["acceptance_gates"]["zero_external_network"], False)
                detail = report["scenarios"]["classification"]["viewports"]["mobile-375x812"]
                self.assertEqual(detail["status"], "failed")
                self.assertEqual((detail["checks_total"], detail["checks_passed"]), (2, 2))
                self.assertIs(detail["network"]["ok"], False)
                self.assertEqual(detail["network"]["external_network_attempts"], [attempt])
                self.assertEqual(detail["network"]["external_attempts_count"], 1)
                self.assertIn("network.external_network_attempts_nonzero",
                              [item["step"] for item in detail["failed_steps"]])
                self.assertEqual(report["scenarios"]["classification"]["viewports"]["desktop-1280x900"]["status"], "passed")
                self.assertTrue(any(row["scenario"] == "classification" and row["viewport"] == "mobile-375x812"
                                    and row["check"] == "network.external_network_attempts_nonzero"
                                    for row in report["failures"]), report["failures"])

    def test_all_aggregate_rejects_zero_checks_even_if_raw_status_says_passed(self):
        reports = _all_ok_reports()
        target = reports["classification"]["viewports"]["desktop-1280x900"]
        target.update({"status": "passed", "checks": [], "failures": [], "failure_detail": None})
        report = rb._aggregate_all_scenario_reports(reports)
        self.assertIs(report["acceptance"], False)
        self.assertEqual(report["status"], "failed")
        summary = report["summary"]
        self.assertEqual(summary["exit_code"], 1)
        self.assertIs(report["acceptance_gates"]["checks_nonzero_all"], False)
        self.assertIs(report["acceptance_gates"]["both_viewports_passed"], False)
        self.assertEqual(summary["checks_total"], 22)
        self.assertEqual(summary["checks_passed"], 22)
        self.assertEqual(summary["checks_failed"], 0)
        detail = report["scenarios"]["classification"]["viewports"]["desktop-1280x900"]
        self.assertEqual(detail["status"], "failed")
        self.assertEqual((detail["checks_total"], detail["checks_passed"], detail["checks_failed"]), (0, 0, 0))
        self.assertEqual([item["step"] for item in detail["failed_steps"]], ["checks.zero"])
        self.assertEqual(report["scenarios"]["classification"]["viewports"]["mobile-375x812"]["status"], "passed")
        self.assertTrue(any(row["scenario"] == "classification" and row["viewport"] == "desktop-1280x900"
                            and row["check"] == "checks.zero" for row in report["failures"]), report["failures"])

    def test_all_aggregate_rejects_unexpected_extra_scenario(self):
        reports = _all_ok_reports()
        reports["unexpected-extra"] = _all_ok_child_report("unexpected-extra")
        report = rb._aggregate_all_scenario_reports(reports)
        self.assertIs(report["acceptance"], False)
        self.assertEqual(report["summary"]["exit_code"], 1)
        self.assertEqual(report["summary"]["unexpected_scenarios"], ["unexpected-extra"])
        self.assertIs(report["acceptance_gates"]["no_unexpected_scenarios"], False)
        self.assertIn("unexpected-extra", [row["scenario"] for row in report["failures"]])

    def test_all_cli_reuses_six_scenario_runtimes_prints_summary_and_saves_full_report(self):
        seen: list[tuple[str, object]] = []

        def fake_report(child_args, started_at, started):
            seen.append((child_args.scenario, child_args.report))
            return 0, _all_ok_child_report(child_args.scenario)

        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "all.json"
            with mock.patch.object(rb, "_run_scenario_mode_report", side_effect=fake_report):
                code, console, out, err = _run_cli(["--all", "--report", str(report_path)])
            self.assertEqual(code, 0, (out[-1200:], err))
            self.assertEqual(seen, [(name, None) for name in rb.SCENARIO_NAMES])
            self.assertEqual(console, json.loads(out))
            self.assertEqual(console["mode"], "all")
            self.assertEqual(console["status"], "passed")
            self.assertIs(console["acceptance"], True)
            self.assertIs(console["accepted"], True)
            self.assertIs(console["report_saved"], True)
            self.assertEqual(console["report_path"], str(report_path))
            self.assertNotIn("expected_scenarios", console)
            self.assertNotIn("failure_detail", out)
            self.assertNotIn('"checks"', out)
            self.assertEqual(console["summary"]["scenario_results"]["records"]["viewports"]["desktop-1280x900"]["checks_passed"], 2)
            full = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(full["mode"], "all")
            self.assertIs(full["acceptance"], True)
            self.assertEqual(full["summary"], console["summary"])
            self.assertEqual(full["expected_scenarios"], list(rb.SCENARIO_NAMES))
            self.assertEqual(full["expected_viewports"], list(rb.VIEWPORTS))
            self.assertEqual(full["scenario_order"], list(rb.SCENARIO_NAMES))
            self.assertEqual(list(full["scenarios"].keys()), list(rb.SCENARIO_NAMES))
            for name in rb.SCENARIO_NAMES:
                for vp_name in rb.VIEWPORTS:
                    detail = full["scenarios"][name]["viewports"][vp_name]
                    self.assertEqual(len(detail["checks"]), 2)
                    self.assertEqual(detail["status"], "passed")
                    self.assertIs(detail["cleanup_ok"], True)
                    self.assertIs(detail["network"]["ok"], True)
                    self.assertEqual(detail["calls"]["scenario_runs"], 1)

    def test_all_cli_failure_is_nonzero_prints_only_summary_and_keeps_full_details(self):
        def fake_report(child_args, started_at, started):
            child = _all_ok_child_report(child_args.scenario)
            if child_args.scenario == "reorg-merge":
                desktop = child["viewports"]["desktop-1280x900"]
                desktop.update({
                    "status": "failed",
                    "checks": [
                        {"id": "merge.desktop.passed_before", "ok": True, "evidence": "passed"},
                        {"id": "merge.desktop.broken", "ok": False, "evidence": "forced failure"},
                    ],
                    "failures": [{"check": "merge.desktop.broken", "message": "synthetic merge failure",
                                  "evidence": "forced failure"}],
                    "failure_detail": {"step": "merge.desktop.step", "message": "synthetic detail marker"},
                })
                child["status"] = "failed"
                return 1, child
            return 0, child

        with tempfile.TemporaryDirectory(prefix="wxbot-rework-browser-test-") as folder:
            report_path = Path(folder) / "all-failed.json"
            with mock.patch.object(rb, "_run_scenario_mode_report", side_effect=fake_report):
                code, console, out, err = _run_cli(["--all", "--report", str(report_path)])
            self.assertEqual(code, 1, (out[-1200:], err))
            self.assertEqual(console["mode"], "all")
            self.assertEqual(console["status"], "failed")
            self.assertIs(console["acceptance"], False)
            self.assertIs(console["accepted"], False)
            self.assertEqual(console["summary"]["exit_code"], 1)
            self.assertEqual(console["summary"]["scenarios_passed"], 5)
            self.assertEqual(console["summary"]["scenarios_failed"], 1)
            self.assertEqual(console["summary"]["viewports_passed"], 11)
            self.assertEqual(console["summary"]["viewports_failed"], 1)
            self.assertNotIn("synthetic detail marker", out)
            self.assertNotIn("failure_detail", out)
            self.assertEqual(console["summary"]["scenario_results"]["reorg-merge"]["viewports"]["desktop-1280x900"]["failed_steps"][0]["step"],
                             "merge.desktop.broken")
            full = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertIs(full["acceptance"], False)
            self.assertEqual(full["summary"]["exit_code"], 1)
            self.assertEqual(full["status"], "failed")
            desktop = full["scenarios"]["reorg-merge"]["viewports"]["desktop-1280x900"]
            self.assertEqual(desktop["failure_detail"], {"step": "merge.desktop.step", "message": "synthetic detail marker"})
            self.assertEqual((desktop["checks_total"], desktop["checks_passed"], desktop["checks_failed"]), (2, 1, 1))
            self.assertEqual(desktop["failed_steps"][0]["message"], "synthetic merge failure")
            self.assertEqual(full["scenarios"]["reorg-merge"]["viewports"]["mobile-375x812"]["status"], "passed")
            self.assertTrue(any(row["scenario"] == "reorg-merge" and row["viewport"] == "desktop-1280x900"
                                and row["check"] == "merge.desktop.broken" for row in full["failures"]))

    def test_all_flag_cannot_be_combined_with_other_modes(self):
        for argv in (["--all", "--scenario", "records"], ["--all", "--preflight"],
                     ["--all", "--preflight-only"]):
            with self.subTest(argv=argv):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as caught:
                    rb.main(argv)
                self.assertEqual(caught.exception.code, 2)
                self.assertTrue(err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
