"""Synthetic local gateway replies and a temporary world. No service or model is contacted."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_native_planner as fx
from test_manual import related
from wxbot_studio.core import events
from wxbot_studio.curator import activity, live_notes, session
from wxbot_studio.curator.manual import Manual

NOTE = "模拟网关返回的核对说明"


def envelope(example, **fields):
    result = deepcopy(example)
    message = result["choices"][0]["message"]
    message.pop("reasoning_content", None)
    message.update(fields)
    return result


def run(cfg, *replies):
    bodies = []
    log = events.RuntimeLog()

    def respond(request):
        bodies.append(json.loads(request.content))
        result = replies[len(bodies) - 1]
        return result if isinstance(result, httpx.Response) else httpx.Response(200, json=result)

    with (
        patch.dict("os.environ", {"STUDIO_EVAL_KEY": fx.KEY}),
        httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client,
        events.bind(log),
    ):
        worker = Manual(cfg, spawn=lambda fn: fn(), llm=fx.Pinned(
            None, client, thinking=cfg.get("curator.gateway_thinking", "default")))
        job = fx.launch(worker, fx.CATALOG)
    return job, bodies, log.read()


def model_steps(job):
    return [event for event in job["events"] if event["kind"] == "model"]


class LiveNotesTest(unittest.TestCase):
    def test_only_explicit_live_reads_can_see_the_authorized_model_step(self):
        with fx.sample() as (cfg, world):
            fx.seed(world)
            job, requests, log = run(
                cfg, envelope(fx.READ, reasoning_summary=NOTE, reasoning_content="未选择的字段"),
                envelope(fx.FINISH, reasoning_content="收尾说明"),
            )
            self.assertEqual(job["status"], "completed")
            self.assertTrue(all("thinking" not in body for body in requests))
            service = Manual(cfg)
            payload = dict(related(job), show_thought=True)
            detail = service.request("detail", payload)
            first, last = model_steps(detail)
            self.assertEqual([first["thought"], last["thought"]], [NOTE, "收尾说明"])
            self.assertTrue(0 < first["thought_ttl_ms"] <= 600_000)
            self.assertNotIn("未选择的字段", str(detail))
            self.assertEqual(sum("thought" in e for e in detail["events"]), 2)
            seq = first["seq"]
            item = service.request("event", dict(payload, seq=seq))
            self.assertEqual(item["event"]["thought"], NOTE)
            self.assertNotIn(NOTE, str(item["output"]))
            ordinary = service.request("event", dict(related(job), seq=seq))
            history = service.request("history", dict(fx.SCOPE, show_thought=True))
            self.assertEqual(job, service.request("detail", dict(payload, show_thought="true")))
            with service.log.open() as conn:
                saved = [r[0] for r in conn.execute("SELECT result FROM jobs")]
                saved.extend(r[0] for r in conn.execute("SELECT body FROM activity_details"))
            for value in (NOTE, "收尾说明", "未选择的字段"):
                self.assertNotIn(value, str((saved, job, ordinary, requests, history, log)))

    def test_gateway_requiring_echo_retries_once_without_resending_thought_or_tool(self):
        with fx.sample() as (cfg, world):
            fx.seed(world)
            rejection = httpx.Response(400, json={"error": {"message": "Missing reasoning_content in tool call"}})
            job, requests, log = run(cfg, envelope(fx.READ, reasoning_content=NOTE), rejection, envelope(fx.FINISH))
            self.assertEqual(job["status"], "completed")
            self.assertEqual(fx.executed(job), ["catalog"])
            self.assertEqual(len(requests), 3)
            self.assertNotIn("thinking", requests[1])
            self.assertEqual(requests[1]["messages"], requests[2]["messages"])
            self.assertEqual(requests[2]["thinking"], {"type": "disabled"})
            self.assertNotIn(NOTE, str((job, requests, log)))
            self.assertIn("兼容模式", str(job["events"]))

    def test_disabled_is_respected_and_unrelated_errors_are_not_retried(self):
        with fx.sample() as (cfg, world):
            fx.seed(world)
            error = httpx.Response(400, json={"error":{"message":"missing unrelated field"}})
            job, requests, _ = run(cfg, envelope(fx.READ), error)
            self.assertNotEqual(job["status"], "completed")
            self.assertEqual(len(requests), 2)
            cfg.raw.setdefault("curator", {})["gateway_thinking"] = "disabled"
            job, requests, _ = run(cfg, envelope(fx.FINISH))
            self.assertEqual(requests[0]["thinking"], {"type":"disabled"})

    def test_route_requires_current_scope_and_never_sets_a_cacheable_response(self):
        from fastapi.testclient import TestClient
        from wxbot_studio.admin.app import create_app
        from wxbot_studio.admin.security import CSRF_COOKIE

        with fx.sample() as (cfg, world):
            fx.seed(world)
            job, _, _ = run(cfg, envelope(fx.READ, reasoning_content=NOTE), envelope(fx.FINISH))
            app = create_app(cfg)
            base = "http://127.0.0.1:" + str(app.state.policy.port)
            client = TestClient(app, base_url=base)
            client.get("/govern")
            payload = dict(related(job), seq=model_steps(job)[0]["seq"], show_thought=True)

            def check(status, **opts):
                for route in ("detail", "event"):
                    response = client.post(
                        "/api/govern/" + route, json={**payload, **opts},
                        headers={"origin": base, "x-csrf-token": client.cookies.get(CSRF_COOKIE)},
                    )
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertEqual(NOTE in response.text, status == 200)

            check(200)
            check(403, room=4)
            world.execute("INSERT INTO account_groups(account_scope_id,group_scope_id,state,updated_at)"
                          " SELECT 2,4,'active',updated_at FROM account_groups WHERE group_scope_id=3")
            check(404, room=4)
            world.execute("UPDATE groups SET wx_group_id='replaced' WHERE scope_id=3")
            check(404)
            world.execute("UPDATE account_groups SET state='inactive'")
            check(403)

    def test_invalid_step_missing_fields_or_non_provider_text_have_no_display_note(self):
        with fx.sample() as (cfg, world):
            fx.seed(world)
            bad = fx.reply(reason="stop", content=NOTE)
            job, _, _ = run(cfg, bad, envelope(fx.READ), envelope(fx.FINISH, reasoning_summary=[NOTE]))
            detail = Manual(cfg).request("detail", dict(related(job), show_thought=True))
            self.assertEqual([e["status"] for e in model_steps(detail)], ["error", "ok", "ok"])
            self.assertNotIn("thought", str(detail))
            self.assertNotIn(NOTE, str(detail))
            self.assertNotIn(fx.PRIVATE, str(detail))
            self.assertIsNone(live_notes._note(envelope(fx.READ, role="user", reasoning_content=NOTE), cfg))
            self.assertIsNone(live_notes._note(envelope(fx.READ, content=NOTE, reasoning_content="   "), cfg))

    def test_isolated_window_is_time_and_count_bounded(self):
        with fx.sample() as (cfg, _), fx.sample() as (other, _), patch.object(live_notes, "LIMIT", 2):
            window = live_notes.Window(Manual(cfg), "scope", "task")
            steps = [dict(kind="model", seq=n, status="ok", at="t", provider="studio-govern", model=fx.MODEL)
                     for n in range(1, 4)]
            for event in steps:
                window.save(event, envelope(fx.READ, reasoning_summary=NOTE))
            self.assertEqual(["thought" in row for row in window.include(steps)], [False, True, True])
            self.assertEqual(live_notes.Window(Manual(other), "scope", "task").include(steps), steps)
            self.assertEqual(live_notes.Window(Manual(cfg), "scope", "other").include(steps), steps)
            self.assertEqual(live_notes.Window(Manual(cfg), "other", "task").include(steps), steps)
            self.assertNotIn("thought", window.include([dict(steps[1], at="later")])[0])
            with patch.object(live_notes, "monotonic", return_value=live_notes.monotonic() + live_notes.TTL):
                self.assertEqual(window.include(steps), steps)
            self.assertEqual(window.include(steps), steps)

    def test_redact_credentials_contacts_and_tags_before_truncating(self):
        with fx.sample() as (cfg, _), patch.dict("os.environ", {"STUDIO_EVAL_KEY": fx.KEY}):
            value = f"{fx.KEY} wxid_demo room@chatroom test@example.org <think>secret-note</think> " + "文" * 4010
            output = live_notes._note(envelope(fx.READ, reasoning_content=value), cfg)
            for secret in (fx.KEY, "wxid_demo", "@chatroom", "example.org", "secret-note"):
                self.assertNotIn(secret, output)
            self.assertEqual(len(output), 4000)
            self.assertTrue(output.endswith("〔已截断〕"))
            boundary = "文" * 3980 + " sk-abc12345678901234567890"
            self.assertNotIn("sk-", live_notes._note(envelope(fx.READ, reasoning_content=boundary), cfg))
            self.assertNotIn(NOTE, str(activity.public({"thought": NOTE})))

    def test_fixed_gateway_text_probe_only_publishes_after_validation(self):
        with fx.sample() as (cfg, _), patch.dict("os.environ", {"STUDIO_EVAL_KEY": fx.KEY}):
            window = live_notes.Window(Manual(cfg), "scope", "job")
            data = dict(events=[])
            trace = activity.Activity(data, lambda event: None, notes=window)

            def respond(_request):
                return httpx.Response(200, json=envelope(
                    fx.reply(reason="stop"), content='{"matches":[true]}', reasoning_content=NOTE,
                ))

            with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client:
                model = fx.Pinned(None, client)
                driver = session.Session(model, trace, dict(calls=4, seconds=60), dict(calls=0, tokens=0),
                                         lambda *_: None, [])
                probe = [dict(role="user", content="核对分类示例")]
                self.assertNotIn(NOTE, str(model(probe)))
                self.assertEqual(driver.call("校验", probe=probe, questions={"questions": ["示例"]}), [True])
                self.assertIsNone(driver.call("校验", probe=probe, questions={"questions": ["示例", "示例二"]}))
            self.assertNotIn(NOTE, str(data))
            success, failure = window.include(data["events"])
            self.assertEqual(success["thought"], NOTE)
            self.assertNotIn("thought", failure)


if __name__ == "__main__":
    unittest.main()
