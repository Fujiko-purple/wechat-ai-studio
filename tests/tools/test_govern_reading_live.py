"""The optional live reading check cannot silently load an instance's configuration."""
from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("govern_reading_live", ROOT / "tools/eval/govern_reading_live.py")
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)


class LiveReadingOptInTests(unittest.TestCase):
    def run_check(self, argv, env=None):
        output = io.StringIO()
        with patch.dict(os.environ, env or {}, clear=True), redirect_stdout(output):
            code = CHECK.main(argv)
        return code, json.loads(output.getvalue())

    def test_default_makes_no_model_call_even_with_environment_settings(self):
        code, report = self.run_check([], {
            "STUDIO_EVAL_BASE_URL": "https://gateway.example.invalid/v1",
            "STUDIO_EVAL_MODEL": "synthetic-evaluation-model",
            "STUDIO_EVAL_KEY": "fixture-value-not-a-secret",
        })
        self.assertEqual(code, 0)
        self.assertEqual(report, {"status": "not_requested", "model_calls": 0})

    def test_live_requires_explicit_endpoint_and_model(self):
        code, report = self.run_check(["--live"])
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "model_configuration_required")
        self.assertEqual(report["model_calls"], 0)

    def test_credentials_are_not_taken_from_local_configuration(self):
        code, report = self.run_check(["--live", "--base-url", "https://gateway.example.invalid/v1",
                                      "--model", "synthetic-evaluation-model"])
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "credential_unavailable")
        self.assertEqual(report["model_calls"], 0)

    def test_invalid_endpoint_never_echoes_values(self):
        for endpoint in ("file:///private", "https://user:private-value@example.invalid/v1",
                         "https://example.invalid/v1?token=private-value", "https://example.invalid:bad/v1"):
            with self.subTest(endpoint=endpoint):
                code, report = self.run_check(["--live", "--base-url", endpoint, "--model", "synthetic"])
                self.assertEqual(code, 2)
                self.assertEqual(report, {"status": "invalid_endpoint", "model_calls": 0})

    def test_explicit_environment_reference_does_not_embed_credential(self):
        options = SimpleNamespace(base_url="http://127.0.0.1:18993/v1/", model="synthetic",
                                  key_env="SYNTHETIC_EVAL_CREDENTIAL")
        with patch.dict(os.environ, {options.key_env: "fixture-value-not-a-secret"}, clear=True):
            provider, error = CHECK.live_settings(options)
        self.assertIsNone(error)
        self.assertEqual(provider["base_url"], "http://127.0.0.1:18993/v1")
        self.assertEqual(provider["model_id"], "synthetic")
        self.assertEqual(provider["api_key_env"], "SYNTHETIC_EVAL_CREDENTIAL")
        self.assertNotIn("fixture-value-not-a-secret", json.dumps(provider))

    def test_invalid_environment_variable_name_is_rejected(self):
        options = SimpleNamespace(base_url="https://example.invalid/v1", model="synthetic", key_env="not a name")
        self.assertEqual(CHECK.live_settings(options), (None, "invalid_credential_environment"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
