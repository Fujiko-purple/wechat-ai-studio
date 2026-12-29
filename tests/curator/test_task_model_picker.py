"""Per-task choices use registered models only. All HTTP traffic is simulated."""
from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_model_routes import DONE, REQ, SCOPE, Problem, manual, runner, sample, worklog, launch
from test_live_notes import fx, envelope
from wxbot_studio.llm import catalog
from wxbot_studio.curator import gateway_capabilities, native_tools

FAST = dict(id="fast-demo", label="日常", window=9000, output=1024, inputs=["text"], efforts=[])
LONG = dict(id="long-demo", label="长文", window=64000, output=8192, inputs=["text"],
            efforts=[dict(label="精读", value="long_read")])
SETTINGS = dict(address="http://127.0.0.1:17863/v1", timeout=42, model="fast-demo",
                window=9000, output=1024, profiles=[FAST, LONG])


class Picker(unittest.TestCase):
    def setUp(self):
        cfg, self.w = self.enterContext(sample())
        self.enterContext(patch.dict(os.environ, STUDIO_EVAL_KEY=""))
        self.client = self.enterContext(patch.object(runner, "OpenAICompatClient")).return_value
        self.client.complete.return_value = SimpleNamespace(text=json.dumps(DONE), usage=SimpleNamespace(total_tokens=8))
        self.m = manual.Manual(cfg, spawn=lambda fn: fn())
        self.owner = worklog.identity(self.w, SCOPE["account"])
        self.save()
        options = self.m.request("options", {})
        self.assertNotIn("127.0.0.1", str(options))
        self.choices = options["groups"][0]["model_choices"]
        self.request = dict(REQ, model="account", target_id=self.choices[1]["id"], effort="long_read")

    def save(self, version=0, enabled=True):
        with worklog.open_work(self.m.world_path, write=True) as log:
            catalog.save(log, self.m.cfg, self.owner, name="测试网关", settings=SETTINGS,
                         enabled=enabled, secret="", version=version)

    def test_registered_choice_without_activating_an_account_route(self):
        self.assertEqual([x["label"] for x in self.choices], ["日常", "长文"])
        p = self.m.request("preview", dict(self.request, screen=True))
        self.assertEqual(set(p["model_routes"]), {"screen", "curator"})
        self.assertTrue(all(len(rows) == 1 and rows[0]["model"] == LONG["id"] for rows in p["model_routes"].values()))
        self.assertEqual(p["effort"], "long_read")
        self.assertEqual(p["target_id"], self.request["target_id"])
        self.assertNotIn("127.0.0.1", str(p))
        self.assertFalse(self.client.complete.called)
        task = launch(self.m, self.request)
        self.assertEqual(task["status"], "completed", task.get("error"))
        self.assertEqual(task["target_id"], self.request["target_id"])
        call = self.client.complete.call_args.args[0]
        self.assertEqual(call.spec.model_id, LONG["id"])
        self.assertEqual(call.effective_max_output(), 8192)
        self.assertEqual(call.extra["reasoning_effort"], "long_read")
        self.assertEqual(call.effective_timeout(), 42)
        with worklog.open_work(self.m.world_path) as conn:
            self.assertIsNone(worklog.revision(conn, self.owner, applied=True))

    def test_preview_cannot_be_reused_after_provider_or_level_change(self):
        ticket = self.m.request("preview", self.request)["token"]
        for fields in [dict(effort="off"), dict(effort="unsupported"), dict(effort={"effort":"long_read"}),
                       dict(target_id="x"*64), dict(target_id=self.choices[0]["id"]), dict(model="local")]:
            with self.assertRaises(Problem):
                self.m.request("start", dict(self.request, token=ticket, consent=True, **fields))
        self.save(1)
        with self.assertRaises(Problem):
            self.m.request("start", dict(self.request, token=ticket, consent=True))
        self.save(2, enabled=False)
        self.assertFalse(self.m.request("options", {})["groups"][0].get("model_choices"))
        self.assertFalse(self.client.complete.called)

    def test_wrong_owner_or_channel_cannot_reuse_an_id(self):
        self.w.execute("UPDATE accounts SET subject_wxid='fixture-replacement'")
        self.m.cfg.raw.setdefault("llm", {})["managed"] = [
            dict(SETTINGS, name="不属于新账号", enabled=True, version=1)
        ]
        self.assertNotIn("不属于新账号", str(self.m.request("options", {})))
        with self.assertRaises(Problem):
            self.m.request("preview", self.request)
        with self.assertRaises(Problem):
            self.m.request("preview", dict(self.request, model="local"))
        self.assertFalse(self.client.complete.called)

    def test_registered_model_note_is_display_only(self):
        def respond(request):
            request.on_governance_metadata(envelope(fx.FINISH, reasoning_summary="本轮核对说明"))
            return SimpleNamespace(text=json.dumps(DONE), usage=SimpleNamespace(total_tokens=8))

        self.client.complete.side_effect = respond
        detail = launch(self.m, self.request)
        self.assertEqual(detail["status"], "completed")
        self.assertNotIn("本轮核对说明", str(detail))
        shown = self.m.request("detail", dict(SCOPE, id=detail["id"], show_thought=True))
        self.assertIn("本轮核对说明", [e.get("thought") for e in shown["events"]])

    def test_fixed_route_effort_and_no_implicit_chain_override(self):
        service = manual.Manual(self.m.cfg, spawn=lambda f: f())
        self.enterContext(patch.dict(os.environ, STUDIO_EVAL_KEY=fx.KEY))
        read = self.enterContext(patch.object(gateway_capabilities, "_read", return_value=[
            dict(id=fx.MODEL, reasoning_supported_efforts=["low", "max"])
        ]))
        self.assertEqual(service.request("options", {})["models"][1]["efforts"], [])
        read.assert_not_called()
        service.request("options", dict(SCOPE, refresh_gateway=True))
        opts = service.request("options", {})
        self.assertIn("max", [v["value"] for v in opts["models"][1]["efforts"]])
        p = service.request("preview", dict(REQ, model=fx.MODEL, effort="max"))
        self.assertEqual(p["effort"], "max")
        with self.assertRaises(Problem):
            service.request("preview", dict(REQ, model=fx.MODEL, effort="pretend"))
        with patch.dict(os.environ, STUDIO_EVAL_KEY=fx.KEY):
            for effort in ("off", "max", "xhigh"):
                client = self.client
                client.post.return_value.status_code = 200
                client.post.return_value.json.return_value = envelope(fx.FINISH)
                native_tools.Pinned(None, client, effort=effort).plan([], [{}], 2)
                body = client.post.call_args.kwargs["json"]
                self.assertEqual(body["thinking"]["type"], "disabled" if effort=="off" else "enabled")
                self.assertEqual(body.get("reasoning_effort"), None if effort=="off" else effort)


if __name__ == "__main__":
    unittest.main()
