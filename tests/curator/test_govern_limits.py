"""Model limits describe one request. A task cap must be explicit and confirmed."""

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import DONE, FIND, REQ, launch, manual, refused, sample, service
from wxbot_studio.curator import gateway_capabilities, native_tools
from wxbot_studio.curator.manifest import MODEL, Problem


class LimitsTest(unittest.TestCase):
    def test_total_usage_is_accounting_only_unless_chosen(self):
        with sample() as (cfg, _):
            iterator = iter((FIND, DONE))
            def large(_):
                return dict(content=json.dumps(next(iterator)), usage=dict(total_tokens=140000))
            run = manual.Manual(cfg, llm=large, spawn=lambda fn: fn())
            result = launch(run)
            self.assertEqual(result["status"], "completed", result["summary"])
            self.assertEqual(result["usage"]["tokens"], 280000)
            self.assertIsNone(result["budget"]["tokens"])
            self.assertIsNone(result["budget"]["total_tokens"])

    def test_cap_is_validated_and_cannot_change_between_preview_and_start(self):
        with sample() as (cfg, _):
            m = service(cfg, FIND, DONE)
            for invalid in (0, False, -1, 0.1, None, "50", 2**31):
                refused(lambda: m.request("preview", dict(REQ, token_limit=invalid)))
            req = dict(REQ, token_limit=100)
            preview = m.request("preview", req)
            self.assertEqual(preview["budget"]["total_tokens"], 100)
            for changed in (REQ, dict(req, token_limit=101)):
                refused(lambda: m.request("start", dict(changed, consent=True, token=preview["token"])), 409)
            result = launch(m, req)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["usage"]["calls"], 1)
            self.assertFalse(result["finished_batches"])

    @patch.dict(os.environ, STUDIO_EVAL_KEY="synthetic-local-fixture")
    def test_read_exact_model_only_and_keep_unknown_limits_unknown(self):
        def gateway(req):
            self.assertEqual(str(req.url), native_tools.BASE + "/models")
            self.assertEqual(req.method, "GET")
            self.assertFalse(req.content)
            return httpx.Response(200, json={"data": [
                dict(id="other", context_length=7000, max_output_tokens=456),
                dict(id=MODEL, context_length=30000, max_output_tokens=9000, base_url="https://example.invalid"),
            ]})

        caps = native_tools.limits({}, transport=httpx.MockTransport(gateway))
        self.assertEqual(caps, dict(window=30000, output=9000))
        moved = httpx.MockTransport(lambda _: httpx.Response(302, headers={"location": "https://example.invalid"}))
        self.assertEqual(native_tools.limits({}, transport=moved), dict(window=None, output=None))
        entry = dict(model_id=MODEL, base_url=native_tools.BASE, context_window=9000, max_output_tokens=4100)
        self.assertEqual(native_tools.limits({"llm.providers": [entry]}, transport=moved),
                         dict(window=9000, output=4100))
        self.assertIsNone(native_tools._capacity([dict(entry, max_output_tokens=True)]))

    @patch.dict(os.environ, STUDIO_EVAL_KEY="synthetic-local-fixture")
    def test_tools_included_in_single_request_and_no_made_up_maximum(self):
        bodies = []
        def handle(req):
            bodies.append(json.loads(req.content))
            return httpx.Response(200, json={"choices": [
                dict(finish_reason="stop", message=dict(content="{}"))
            ]})
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            pinned = native_tools.Pinned(None, client, dict(window=20000, output=9000))
            msg = [dict(role="user", content="核对本次任务")]
            pinned(msg)
            self.assertEqual(bodies[-1]["max_tokens"], 9000)
            self.assertNotIn("tools", bodies[-1])
            pinned.plan(msg, native_tools.Protocol({"catalog"}).tools, 10)
            self.assertEqual(bodies[-1]["max_tokens"], 9000)
            with self.assertRaises(Problem):
                pinned.plan(msg, [dict(description="字" * 100000)], 10)
            self.assertEqual(len(bodies), 2)
            native_tools.Pinned(None, client)(msg)
            self.assertNotIn("max_tokens", bodies[-1])

    @patch.dict(os.environ, STUDIO_EVAL_KEY="synthetic-local-fixture")
    def test_no_available_account_stops_without_retries_or_raw_errors(self):
        def blocked(req):
            return httpx.Response(503, json={"error": {
                "code": "no_healthy_account", "message": "opaque-private-message"
            }})
        with sample() as (cfg, _), httpx.Client(transport=httpx.MockTransport(blocked)) as client:
            m = manual.Manual(cfg, llm=native_tools.Pinned(None, client), spawn=lambda fn: fn())
            j = launch(m)
            self.assertEqual(j["status"], "failed")
            self.assertIn("暂无可用账号", j["summary"])
            self.assertNotIn("opaque-private", str(j))
            self.assertEqual(j["usage"]["calls"], 1)
            self.assertFalse(j["finished_batches"])

    @patch.dict(os.environ, STUDIO_EVAL_KEY="synthetic-local-fixture")
    def test_capability_change_invalidates_confirmation_before_dispatch(self):
        with sample() as (cfg, _), patch.object(gateway_capabilities, "_read") as probe:
            m = manual.Manual(cfg, spawn=lambda fn: self.fail("must not start"))
            probe.return_value = [dict(id=MODEL, context_length=256000, max_output_tokens=16000)]
            preview = m.request("preview", REQ)
            self.assertEqual(preview["budget"]["window"], 256000)
            probe.return_value = [dict(id=MODEL, context_length=32000, max_output_tokens=8000)]
            refused(lambda: m.request("start", dict(REQ, token=preview["token"], consent=True)), 409)


if __name__ == "__main__":
    unittest.main()
