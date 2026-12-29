"""Provider profiles, scoped routing and discovery using a disposable Studio database."""

from contextlib import closing
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

import test_assistant as fixture
from wxbot_studio.admin import data_services
from wxbot_studio.llm import catalog, routing
from wxbot_studio.llm.providers import build_payload
from wxbot_studio.llm.types import CompletionRequest
from wxbot_studio.pipeline import preferences
from wxbot_studio.storage import db, worklog

NAME = "一号服务"
TEXT = dict(id="lab:small", label="快速模型", window=8192, output=512, inputs=["text"], efforts=[])
IMAGE = dict(id="lab:vision", label="长文与图像", window=65536, output=4096, inputs=["text", "image"],
             efforts=[dict(label="经济", value="low"), dict(label="深度", value="max")])
SETTINGS = dict(address="http://127.0.0.1:17863/v1", timeout=60, model=TEXT["id"],
                window=TEXT["window"], output=TEXT["output"], profiles=[TEXT, IMAGE])
ROW = dict(provider=NAME, model=IMAGE["id"], timeout=45, window=65536, output=4096, effort="max")


class ModelProfilesTest(unittest.TestCase):
    setUp = fixture.SettingsTest.setUp
    service = fixture.SettingsTest.service
    post = fixture.SettingsTest.post

    def save(self, version=0, settings=SETTINGS, status=200, secret=""):
        result = self.service("save", version=version, settings=settings, enabled=True, secret=secret)
        self.assertEqual(result.status_code, status, result.text)
        return result

    def open(self):
        response = self.post("open", account=3)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def combined(self):
        with closing(db.connect(self.world)) as world:
            owner = worklog.identity(world, 3)
        with worklog.open_work(self.world) as log:
            self.assertIs(catalog.overlay(self.cfg, log, "another-owner"), self.cfg)
            return catalog.overlay(self.cfg, log, owner)

    def test_roundtrip_model_labels_and_input_declarations_are_local_only(self):
        self.save()
        setup = self.open()["setup"]
        self.assertEqual(setup["registry"][0]["profiles"], [TEXT, IMAGE])
        model = next(m for m in setup["models"] if m["name"] == NAME)
        self.assertEqual(model["profiles"], [TEXT, IMAGE])
        self.assertEqual(model["ids"], [TEXT["id"], IMAGE["id"]])
        cfg = self.combined()
        self.assertEqual(catalog.profiles(cfg, NAME), [TEXT, IMAGE])
        entries = preferences.providers(cfg)
        self.assertEqual(entries[NAME].declared_capabilities, dict(text=True, image=False))
        spec = routing.resolve_row(ROW, entries)
        self.assertEqual(spec.declared_capabilities, dict(text=True, image=True))
        self.assertEqual((spec.context_window, spec.max_output_tokens), (65536, 4096))
        self.assertFalse(routing.resolve_row(dict(ROW, model="manual", effort="default"), entries).declared_capabilities)
        for role in preferences.STAGES:
            choices = [ROW, dict(ROW, effort="off"), dict(ROW, effort="low")]
            stage = routing.stage_config(self.cfg, entries, role, choices)
            staged = preferences.providers(stage)
            self.assertEqual(len(staged), 3)
            for spec, choice in zip(staged.values(), choices):
                req = CompletionRequest(messages=(), spec=spec, purpose=role, extra={"thinking": {"type": "disabled"}})
                payload = build_payload(routing.requested_effort(req, choice["effort"]))
                if choice["effort"] == "off":
                    self.assertNotIn("reasoning_effort", payload)
                    self.assertEqual(payload["thinking"], {"type": "disabled"})
                else:
                    self.assertEqual(payload["reasoning_effort"], choice["effort"])
                    self.assertNotIn("thinking", payload)
                self.assertFalse({"inputs", "profiles", "model_profiles", "label", "efforts"} & payload.keys())
                self.assertNotIn(IMAGE["label"], str(payload))
                self.assertEqual(payload["model"], IMAGE["id"])

    def test_explicit_catalog_values_only_and_referenced_custom_efforts_are_protected(self):
        self.save()
        state = self.open()
        for change in (dict(model=TEXT["id"]), dict(provider="alpha"), dict(effort="unregistered"),
                       dict(effort={"value": "max"}), dict(effort="max\n"), dict(temperature=1)):
            choice = dict(ROW, **change)
            result = self.post("draft", **{**self.form, "basis": state["basis"],
                                           "value": dict(self.form["value"], reply=[choice])})
            self.assertEqual(result.status_code, 400, result.text)
        proposal = {**self.form, "basis": state["basis"], "mode": "activate",
                    "value": dict(self.form["value"], reply=[ROW], classify=[ROW], curator=[ROW])}
        review = self.post("review", **proposal)
        self.assertEqual(review.status_code, 200, review.text)
        self.assertIn("长文与图像", review.text)
        self.assertIn("深度（max）", review.text)
        applied = self.post("apply", **proposal, ticket=review.json()["ticket"], confirm=True)
        self.assertEqual(applied.status_code, 200, applied.text)
        self.save(1, dict(SETTINGS, profiles=[TEXT]), 400)
        self.save(1, dict(SETTINGS, profiles=[TEXT, dict(IMAGE, efforts=[])]), 400)
        renamed = dict(IMAGE, efforts=[dict(label="详细", value="max")])
        self.save(1, dict(SETTINGS, profiles=[TEXT, renamed]))
        self.assertEqual(self.open()["active"]["value"]["curator"], [ROW])
        self.save(1, SETTINGS, 409)

    def test_legacy_editor_cannot_erase_profiles_and_previous_tickets_are_invalidated(self):
        settings = {k: v for k, v in SETTINGS.items() if k != "profiles"}
        self.save(settings=settings)
        self.assertEqual(self.open()["setup"]["registry"][0]["profiles"], [])
        self.save(1)
        before = self.open()
        self.save(2, dict(settings, timeout=80))
        self.assertEqual(self.open()["setup"]["registry"][0]["profiles"], [TEXT, IMAGE])
        self.assertEqual(self.post("draft", **{**self.form, "basis": before["basis"]}).status_code, 409)
        self.save(3, dict(SETTINGS, profiles=[TEXT]))
        self.assertEqual(self.open()["setup"]["registry"][0]["profiles"], [TEXT])

    def test_nested_fields_are_closed_and_sensitive_data_stays_out(self):
        for override in (
            dict(label="SECRET_SENTINEL"), dict(label=""), dict(label="a" * 81),
            dict(label="line\nbreak"), dict(label="<a>"), dict(label="test@example.org"),
            dict(inputs=["image"]), dict(inputs=["text", "audio"]), dict(inputs="text"),
            dict(id=TEXT["id"]), dict(id="constructor"), dict(id="https://example.com"),
            dict(window=True), dict(window=255), dict(output=True), dict(output=65536),
            dict(extra={"messages": []}), dict(efforts=None), dict(efforts=[{}]),
            dict(efforts=[dict(label="低", value="low", extra={})]),
            dict(efforts=IMAGE["efforts"] * 2),
            dict(efforts=[dict(label=str(i), value=f"v{i}") for i in range(17)]),
            *(dict(efforts=[dict(label="示例", value=value)]) for value in
              ("default", "off", "prototype", "X", "a=1", "a\n", "x" * 33, "a\"b", True, [], {})),
        ):
            with self.subTest(fields=override):
                result = self.save(settings=dict(SETTINGS, profiles=[TEXT, dict(IMAGE, **override)]), status=400)
                self.assertNotIn("SECRET_SENTINEL", result.text)
        for override in (dict(model="unknown"), dict(window=4096), dict(profiles=[TEXT] * 129), dict(profiles=None)):
            self.save(settings=dict(SETTINGS, **override), status=400)
        secret = "synthetic-credential"
        unsafe = dict(SETTINGS, profiles=[TEXT, dict(IMAGE, label=secret)])
        self.save(settings=unsafe, status=400, secret=secret)
        with patch.object(catalog.local_secrets, "seal", return_value=b"sealed"):
            self.save(secret=secret)
        with patch.object(catalog.local_secrets, "unseal", return_value=secret):
            self.save(1, unsafe, 400)
        self.assertNotIn(secret, str(self.open()))

    def test_probe_sends_wire_value_not_display_label(self):
        self.save()
        with patch.object(data_services, "OpenAICompatClient") as cls:
            client = cls.return_value
            client.complete.return_value = SimpleNamespace(text="OK", usage=None)
            checked = self.service("check", version=1, choice=ROW)
            self.assertEqual(checked.status_code, 200, checked.text)
            client.complete.assert_not_called()
            tested = self.service("test", version=1, choice=ROW, ticket=checked.json()["ticket"])
            self.assertEqual(tested.status_code, 200, tested.text)
            wire = build_payload(client.complete.call_args.args[0])
            self.assertEqual((wire["model"], wire["reasoning_effort"]), ("lab:vision", "max"))
            self.assertNotIn("深度", str(wire))

    def test_discovery_returns_only_unambiguous_integer_hints_and_does_not_save(self):
        self.save()
        records = [
            dict(id="one", context_length=1000000, max_output_tokens=128000, secret="ignored"),
            dict(id="two", context_window=65536, max_output_tokens=False),
            dict(id="three", context_window=1000, context_length=1001),
            dict(id="four", max_output_tokens=1024, context_length="8192"),
            dict(id="five", max_output_tokens=1024, context_length=1024),
            dict(id="six", context_length=1000), dict(id="six", context_length=2000),
        ]

        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/v1/models")
            return httpx.Response(200, json=dict(data=records))

        actual = catalog.discover
        with patch.object(catalog, "discover", side_effect=lambda spec, **kw: actual(
                spec, transport=httpx.MockTransport(respond), **kw)):
            response = self.service("models", version=1)
        self.assertEqual(response.json(), dict(
            models=["one", "two", "three", "four", "five", "six"],
            limits=[dict(id="one", window=1000000, output=128000),
                    dict(id="two", window=65536), dict(id="four", output=1024)],
        ))
        self.assertEqual(self.open()["setup"]["registry"][0]["profiles"], [TEXT, IMAGE])


if __name__ == "__main__":
    unittest.main()
