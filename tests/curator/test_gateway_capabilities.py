"""Pinned gateway metadata, authorization and preview checks. Synthetic transports only."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_manual import MODEL, REQ, SCOPE, manual, sample, service
from test_discovery import seed
from wxbot_studio.curator import gateway_capabilities as caps, native_tools
from wxbot_studio.curator.manifest import Problem


def declared(**changes):
    return dict(dict(id=MODEL, reasoning_supported_efforts=["medium", "max"],
                     reasoning_default_effort="medium", can_disable_thinking=False,
                     supports_reasoning=True, context_length=64000, max_output_tokens=4096), **changes)


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.cfg, self.world = self.enterContext(sample())
        self.enterContext(patch.dict(os.environ, STUDIO_EVAL_KEY="temporary-mock"))
        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request",
                                       side_effect=AssertionError("live HTTP forbidden")))
        self.worker = manual.Manual(self.cfg, spawn=lambda fn: self.fail("must not start"))

    def test_exact_model_closed_levels_no_redirects_or_raw_fields(self):
        def handler(req):
            self.assertEqual((req.method, str(req.url), req.content),
                             ("GET", native_tools.BASE + "/models", b""))
            self.assertEqual(req.headers["authorization"], "Bearer temporary-mock")
            return httpx.Response(200, json={"data": [
                dict(id="not-the-model", supports_reasoning=True, reasoning_supported_efforts=["low"]),
                dict(id=MODEL, capabilities=dict(supported_reasoning_levels=[
                    {"effort": "high", "description": "untrusted-level"}, "unconfirmed-value"],
                                                can_disable_thinking=True),
                     detail="untrusted-data", base_url="https://unused.invalid"),
            ]})

        info = caps.snapshot(self.cfg, transport=httpx.MockTransport(handler))
        self.assertEqual(info["efforts"], [dict(value="high", label="High")])
        self.assertNotIn("untrusted", str(info))
        self.assertNotIn("unused.invalid", str(info))
        self.assertNotIn("unconfirmed-value", str(info))
        self.assertIsNone(info["window"])
        caps.validate(info, "off", "default")
        attempts = []

        def redirect(req):
            attempts.append(str(req.url))
            return httpx.Response(302, headers={"location": "https://unused.invalid"})

        denied = caps.snapshot(self.cfg, transport=httpx.MockTransport(redirect))
        self.assertEqual(attempts, [native_tools.BASE + "/models"])
        self.assertEqual(denied["gateway"]["status"], "unavailable")
        self.assertEqual(caps.cached(self.cfg)["efforts"], [])

    def test_unknown_conflicting_or_unsupported_does_not_enable_any_override(self):
        for rows, status in [
            ([], "undeclared"),
            ([dict(id=MODEL, supports_reasoning=True)], "undeclared"),
            ([dict(id=MODEL, supports_reasoning=False)], "unsupported"),
            ([declared(supported_reasoning_levels=["low"])], "conflict"),
            ([declared(supports_reasoning=False)], "conflict"),
            ([declared(reasoning_default_effort="high")], "conflict"),
            ([declared(can_disable_thinking=1)], "conflict"),
            ([declared(), declared(can_disable_thinking=True)], "conflict"),
            ([declared(reasoning_supported_efforts=[None])], "conflict"),
            ([declared(reasoning_supported_efforts=[dict(effort="high", value="low")])], "conflict"),
            ([declared(reasoning_default_effort={"value": "medium"})], "conflict"),
        ]:
            with self.subTest(rows=rows):
                result = caps.parse(rows)
                self.assertEqual(result["gateway"]["status"], status)
                self.assertFalse(result["efforts"])
                caps.validate(result, "default", "default")
                for effort in ("high", "off"):
                    with self.assertRaises(Problem):
                        caps.validate(result, effort, "default")

    def test_explicit_refresh_scope_cache_expiration_and_simulation(self):
        with patch.object(caps, "_read", return_value=[declared()]) as read:
            self.assertFalse(self.worker.request("options", {})["models"][1]["efforts"])
            for bad in [dict(SCOPE, room=4), dict(SCOPE, task="no"), dict(SCOPE, account=True)]:
                with self.assertRaises(Problem):
                    self.worker.request("options", dict(bad, refresh_gateway=True))
            ids = seed(self.world)
            compared = self.worker.request("options", dict(SCOPE, prepare_comparison=list(ids[:2])))
            self.assertEqual(len(compared["comparison"]["items"]), 2)
            service(self.cfg).request("options", dict(SCOPE, refresh_gateway=True))
            read.assert_not_called()
            result = self.worker.request("options", dict(SCOPE, refresh_gateway=True))
            self.assertEqual([row["value"] for row in result["efforts"]], ["medium", "max"])
            self.assertFalse(result["gateway"]["can_disable"])
            self.assertEqual(result["gateway"]["default_effort"], "medium")
            self.assertEqual(self.worker.request("options", {})["models"][1]["efforts"], result["efforts"])
            with patch.dict(os.environ, STUDIO_EVAL_KEY="changed-mock"):
                self.assertFalse(caps.cached(self.cfg)["efforts"])
            with patch.object(caps.time, "monotonic", return_value=caps.time.monotonic()+181):
                self.assertFalse(caps.cached(self.cfg)["efforts"])
            with patch.dict(os.environ, STUDIO_EVAL_KEY=""):
                with self.assertRaises(Problem):
                    self.worker.request("options", dict(SCOPE, refresh_gateway=True))
                self.assertFalse(caps.snapshot(self.cfg)["efforts"])
            read.assert_called_once()

    def test_start_rechecks_metadata_even_if_cache_fresh(self):
        with patch.object(caps, "_read", return_value=[declared()]) as read:
            req = dict(REQ, effort="max")
            pre = self.worker.request("preview", req)
            self.assertEqual(pre["budget"]["window"], 64000)
            self.assertEqual(pre["gateway_capabilities"]["gateway"]["status"], "ready")
            self.assertEqual(read.call_count, 1)
            for rows in ([declared(reasoning_default_effort="max")],
                         [declared(reasoning_supported_efforts=["medium"])], []):
                read.return_value = rows
                with self.assertRaises(Problem) as err:
                    self.worker.request("start", dict(req, consent=True, token=pre["token"]))
                self.assertEqual(err.exception.status, 409)
            self.assertEqual(read.call_count, 4)
            with self.assertRaises(Problem):
                self.worker.request("preview", dict(REQ, effort="off"))
            self.assertEqual(self.worker.request("preview", REQ)["effort"], "default")


if __name__ == "__main__":
    unittest.main()
