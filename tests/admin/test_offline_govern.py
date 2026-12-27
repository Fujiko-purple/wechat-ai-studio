"""Exercise offline governance against temporary, synthetic archives only."""
from __future__ import annotations

from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools"), str(ROOT / "tools" / "eval")]

import run_admin
from governance import BASE, MODEL, sample
from wxbot_studio.admin.app import create_app, serve
from wxbot_studio.admin.security import AdminSecurityError, CSRF_HEADER, TOKEN_HEADER
from wxbot_studio.curator.manual import Manual
from wxbot_studio.storage import db, schema_world

BASE_URL = "http://127.0.0.1:18895"
SCOPE = {"account": 2, "room": 3}


class OfflineGovernance(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        cfg, self.world = stack.enter_context(sample())
        cfg.raw.update(admin={"port": 18895}, v3={"db_path": str(cfg.path("paths.index_db"))},
                       bot={"send_enabled": True, "shadow_mode": False}, web_search={"enabled": True})
        self.cfg = cfg
        self.app = create_app(cfg, offline_govern=True)
        self.client = stack.enter_context(TestClient(self.app, base_url=BASE_URL))
        self.client.get("/api/health")
        self.client.headers.update({
            "Origin": BASE_URL, CSRF_HEADER: self.client.cookies[self.app.state.policy.csrf_cookie],
        })

    def test_offline_serve_starts_no_background_workers_and_leaves_config_alone(self):
        isolated = self.app.state.cfg
        self.assertIsNone(isolated.path("v3.db_path"))
        self.assertFalse(isolated.get("bot.send_enabled"))
        self.assertTrue(isolated.get("bot.shadow_mode"))
        self.assertFalse(isolated.get("web_search.enabled"))
        self.assertFalse(isolated.get("admin.show_examples"))
        self.assertTrue(self.cfg.get("bot.send_enabled"))
        self.assertIsNotNone(self.cfg.path("v3.db_path"))
        with ExitStack() as stack:
            for name in ("channels", "calendar", "memo_calendar", "media_calendar", "memory_worker", "rehearsal"):
                stack.enter_context(patch.object(getattr(self.app.state, name), "start", side_effect=AssertionError(name)))
            server = stack.enter_context(patch("uvicorn.Server"))
            serve(self.app, host="127.0.0.1", port=18895)
            server.return_value.run.assert_called_once()
        self.assertTrue(self.app.state.memory_worker.closed)
        self.assertFalse((self.cfg.base_dir / "incoming.db").exists())
        self.assertFalse((self.cfg.base_dir / "world.db.govern.db").exists())

    def test_direct_requests_cannot_activate_ingestion_delivery_or_other_models(self):
        for endpoint in ("channels/ingest", "channels/start", "channels/rebind", "channels/resume",
                         "rehearsal/preview", "rehearsal/start", "rooms/compare", "rooms/append",
                         "rooms/save_policy", "daily/enable", "memo/automatic", "memo/generate",
                         "internal/memory_retry", "internal/program_run", "games/start", "media/sync_intake",
                         "media/import_legacy", "media-upload", "assistant/trial", "services/probe",
                         "public-search/test", "discussions/topic-compare"):
            with self.subTest(endpoint=endpoint):
                res = self.client.post("/api/" + endpoint, json=SCOPE)
                self.assertEqual(res.status_code, 403, res.text)
        for page in ("/channels", "/rehearsal", "/rooms/daily", "/rooms/memo", "/rooms/games",
                     "/assistant", "/internal", "/media", "/api/media-legacy/2/shared/sample/image"):
            with self.subTest(page=page):
                self.assertEqual(self.client.get(page).status_code, 403)
        self.assertFalse((self.cfg.base_dir / "incoming.db").exists())

    def test_local_archive_knowledge_and_retrieval_are_available_without_live_sources(self):
        for page in ("/studio", "/rooms", "/govern", "/views", "/reorganize", "/logs", "/usage"):
            with self.subTest(page=page):
                page_view = self.client.get(page)
                self.assertEqual(page_view.status_code, 200)
                self.assertTrue(page_view.context["offline_govern"])
                self.assertFalse({"media", "internal", "assistant"} & {x["key"] for x in page_view.context["nav_items"]})
        self.assertFalse(self.client.post("/api/rooms/open", json={}).json()["recent"])
        for action in ("messages", "members"):
            endpoint = "/api/rooms/" + action
            self.assertEqual(self.client.post(endpoint, json=dict(SCOPE, source="recent")).status_code, 403)
            self.assertEqual(self.client.post(endpoint, json=dict(SCOPE, source="archive")).status_code, 200)
        with patch("wxbot_studio.admin.data_studio._ai_plan", side_effect=AssertionError("model request")):
            body = dict(SCOPE, text="蓝灯", ai=False)
            self.assertEqual(self.client.post("/api/studio/experiment", json=body).status_code, 200)
            self.assertEqual(self.client.post("/api/studio/experiment", json=dict(body, ai=True)).status_code, 403)
        for action in ("options", "history", "coverage"):
            self.assertEqual(self.client.post("/api/govern/" + action, json=SCOPE).status_code, 200)

    def test_manual_task_only_runs_after_consent_and_confirmation(self):
        model = Mock(return_value={"content": json.dumps({"done": True, "summary": "完成核对"}),
                                   "usage": {"total_tokens": 25}})
        service = Manual(self.app.state.cfg, llm=model, spawn=lambda fn: fn())
        with patch("wxbot_studio.admin.routers.govern.Manual", return_value=service):
            body = dict(BASE, model=MODEL)
            preview = self.client.post("/api/govern/preview", json=body)
            self.assertEqual(preview.status_code, 200, preview.text)
            body["token"] = preview.json()["token"]
            self.assertGreaterEqual(self.client.post("/api/govern/start", json=body).status_code, 400)
            model.assert_not_called()
            result = self.client.post("/api/govern/start", json=dict(body, consent=True))
            self.assertEqual(result.status_code, 200, result.text)
            model.assert_called_once()
            detail = self.client.post("/api/govern/detail", json=dict(SCOPE, **result.json()))
            self.assertEqual(detail.json()["status"], "completed")
        self.assertEqual(self.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)

    def test_offline_allowlist_does_not_bypass_auth_or_csrf(self):
        self.client.headers.pop(CSRF_HEADER)
        self.assertEqual(self.client.post("/api/govern/options", json={}).json()["error"], "csrf_missing")
        self.assertEqual(self.client.post("/api/channels/start", json={}).json()["error"], "csrf_missing")
        self.cfg.raw["admin"]["access_token"] = "synthetic-local-operator"
        with TestClient(create_app(self.cfg, offline_govern=True), base_url=BASE_URL) as client:
            self.assertEqual(client.post("/api/govern/options", json={}).status_code, 401)
            client.headers[TOKEN_HEADER] = self.cfg.get("admin.access_token")
            self.assertEqual(client.post("/api/govern/options", json={}).status_code, 200)
            self.assertEqual(client.post("/api/rehearsal/start", json={}).status_code, 403)

    def test_suggestion_can_be_handed_to_human_review_and_applied_only_on_copy(self):
        from test_govern_workbench_flow import DONE, scripted, template_step
        llm = scripted(template_step(), DONE)
        service = Manual(self.app.state.cfg, llm=llm, spawn=lambda fn: fn())
        with patch("wxbot_studio.admin.routers.govern.Manual", return_value=service):
            body = dict(BASE, model=MODEL)
            token = self.client.post("/api/govern/preview", json=body).json()["token"]
            task = self.client.post("/api/govern/start", json=dict(body, token=token, consent=True)).json()
            detail = self.client.post("/api/govern/detail", json=dict(SCOPE, **task)).json()
            self.assertEqual(self.world.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
            payload = dict(SCOPE, **task, item_id=detail["work_items"][0]["id"])
            preview = self.client.post("/api/govern/work_preview", json=payload).json()
            receipt = self.client.post("/api/govern/work_submit",
                json=dict(payload, confirmed=True, token=preview["token"])).json()
        self.assertEqual(self.world.execute("SELECT count(*) FROM field_templates").fetchone()[0], 0)
        self.client.post(f"/inbox/{receipt['proposal_id']}/approve", json={})
        self.assertEqual(self.world.execute("SELECT count(*) FROM field_templates").fetchone()[0], 1)
        self.assertEqual(llm.calls, 2)

    def test_offline_refuses_non_loopback_even_with_auth_and_rejects_shared_paths(self):
        for host in ("0.0.0.0", "192.168.1.1", "127.example.invalid"):
            with self.subTest(host=host), self.assertRaises(AdminSecurityError):
                serve(self.app, host=host, port=18895)
        self.cfg.raw["admin"].update(host="0.0.0.0", access_token="synthetic-operator")
        with self.assertRaises(AdminSecurityError):
            create_app(self.cfg, offline_govern=True)
        self.cfg.raw["admin"]["host"] = "127.0.0.1"
        forbidden = self.cfg.base_dir / "wechat-ai-bot-v3" / "world.db"
        forbidden.parent.mkdir()
        forbidden.touch()
        for index in (self.cfg.path("paths.world_db"), forbidden, ROOT / "README.md", self.cfg.base_dir / "missing"):
            self.cfg.raw["paths"]["index_db"] = str(index)
            with self.subTest(index=index.name), self.assertRaises(AdminSecurityError):
                create_app(self.cfg, offline_govern=True)

    def test_offline_cli_requires_external_config_and_does_not_probe_gateway(self):
        source = self.cfg.base_dir / "example.yaml"
        source.write_text(json.dumps(self.cfg.raw), encoding="utf-8")
        args = ["--offline-govern", "--config", str(source)]
        with (patch("wxbot_studio.admin.app.serve") as start,
              patch.object(run_admin, "_configured_gateway", side_effect=AssertionError("gateway probe")),
              patch.object(run_admin, "load_config", wraps=run_admin.load_config) as load,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            for bad in (["--offline-govern"], ["--offline-govern", "--config", str(ROOT / "README.md")],
                        args + ["--list-gateway-models", "--configured-gateway"]):
                with self.assertRaises(SystemExit):
                    run_admin.main(bad)
            load.assert_not_called()
            self.assertEqual(run_admin.main(args + ["--check-only", "--configured-gateway"]), 0)
            start.assert_not_called()
            self.assertFalse(load.call_args.kwargs["include_local"])
            self.assertEqual(run_admin.main(args), 0)
            self.assertTrue(start.call_args.args[0].state.offline_govern)

    def test_old_world_is_refused_without_auto_migration(self):
        current = schema_world.WORLD_SCHEMA_VERSION
        self.world.execute("DELETE FROM schema_migrations WHERE version > 6")
        with self.assertRaisesRegex(AdminSecurityError, "世界库版本"):
            create_app(self.cfg, offline_govern=True)
        self.assertEqual(schema_world.applied_version(self.world), 6)
        self.assertGreater(current, 6)
        self.assertFalse((self.cfg.base_dir / "world.db.govern.db").exists())

    def test_invalid_external_yaml_does_not_echo_private_lines(self):
        path = self.cfg.base_dir / "invalid.yaml"
        path.write_text("private: [SYNTHETIC_PRIVATE_LINE}\n", encoding="utf8")
        with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit):
            run_admin.main(["--offline-govern", "--config", str(path)])
        self.assertNotIn("SYNTHETIC_PRIVATE_LINE", stderr.getvalue())

    def test_incompatible_index_does_not_get_initialized(self):
        with closing(db.connect(self.cfg.path("paths.index_db"))) as ix:
            ix.execute("UPDATE index_meta SET value='99999' WHERE key='synced_seq'")
            with self.assertRaisesRegex(AdminSecurityError, "同步位置"):
                create_app(self.cfg, offline_govern=True)
            ix.execute("UPDATE index_meta SET value='0' WHERE key='synced_seq'")
            ix.execute("DROP TABLE fts_messages")
            with self.assertRaisesRegex(AdminSecurityError, "索引版本"):
                create_app(self.cfg, offline_govern=True)
            self.assertNotIn("fts_messages", db.table_names(ix))

    def test_existing_unknown_worklog_and_git_checkout_are_refused(self):
        log = self.cfg.base_dir / "world.db.govern.db"
        log.touch()
        with self.assertRaisesRegex(AdminSecurityError, "工作库"):
            create_app(self.cfg, offline_govern=True)
        self.assertEqual(log.stat().st_size, 0)
        (self.cfg.base_dir / ".git").touch()
        with self.assertRaisesRegex(AdminSecurityError, "仓库外"):
            create_app(self.cfg, offline_govern=True)


if __name__ == "__main__":
    unittest.main()
