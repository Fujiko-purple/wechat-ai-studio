"""The opt-in governance callback never changes the request payload or another request."""

from contextlib import closing
from dataclasses import replace
import json
import unittest

import httpx

import test_streaming as stub
from wxbot_studio.llm.providers import OpenAICompatClient, build_payload
from wxbot_studio.llm.types import CancelToken, LLMError

NOTE = "合成网关返回片段"
KEY = "synth-gateway-value"


def response(**fields):
    message = {"role": "assistant", "content": "正常结果", **fields}
    return dict(choices=[dict(message=message, finish_reason="stop")], usage=dict(total_tokens=7))


def metadata(**fields):
    return {"choices": [{"message": {"role": "assistant", **fields}}]}


def request(callback, *, purpose="curator"):
    spec = stub._spec("http://model.invalid/v1", api_key=KEY)
    return stub._request(spec, stream=False, purpose=purpose, on_governance_metadata=callback)


def run_json(req, body, *, code=200):
    def handle(call):
        assert json.loads(call.content) == build_payload(req)
        return httpx.Response(code, json=body)

    with closing(OpenAICompatClient(transport=httpx.MockTransport(handle))) as client:
        return client.complete(req)


class GovernanceMetadataTest(unittest.TestCase):
    def test_success_only_releases_explicit_fields_and_default_provider_is_unchanged(self):
        notes = []
        req = request(notes.append)
        plain = replace(req, on_governance_metadata=None)
        self.assertEqual(req, plain)
        self.assertEqual(repr(req), repr(plain))
        self.assertEqual(build_payload(req), build_payload(plain))
        body = response(reasoning_content=NOTE, reasoning_summary="可读摘要", private_field="不应转交")
        result = run_json(req, body)
        self.assertEqual(notes, [metadata(reasoning_content=NOTE, reasoning_summary="可读摘要")])
        self.assertEqual(result.text, "正常结果")
        self.assertEqual(result.usage.total_tokens, 7)
        self.assertNotIn(NOTE, repr(result))
        self.assertEqual(run_json(plain, body).raw, body)
        for purpose in ("reply", "router", "eval", "memory", "curator-extra"):
            self.assertEqual(run_json(request(notes.append, purpose=purpose), body).raw, body)
        self.assertEqual(len(notes), 1)

    def test_cancelled_truncated_multiple_or_missing_metadata_produce_no_callback(self):
        notes = []
        req = request(notes.append)
        bad = response(reasoning_content=NOTE)
        for body in (
            response(reasoning=NOTE, summary=NOTE),
            response(content="<think>合成文本</think>"),
            response(reasoning_content=["不接受结构化原始字段"]),
            response(reasoning_content=" ", reasoning_summary=None),
            response(role="user", reasoning_content=NOTE),
            response(reasoning_content="x" * 64_001),
            dict(choices=bad["choices"] * 2),
            dict(choices=[dict(bad["choices"][0], finish_reason="length")]),
            dict(choices=[dict(response()["choices"][0], delta={"reasoning_content": NOTE})]),
        ):
            run_json(req, body)
        token = CancelToken()
        token.cancel()
        run_json(replace(req, cancel=token), bad)
        self.assertEqual(notes, [])

    def test_failures_never_publish_or_echo_notes(self):
        notes = []
        for code, body in (
            (200, response(content="", reasoning_content=NOTE)),
            (200, {"error": NOTE}),
            (503, response(reasoning_content=NOTE)),
        ):
            with self.assertRaises(LLMError) as error:
                run_json(request(notes.append), body, code=code)
            self.assertNotIn(NOTE, str((error.exception, error.exception.detail)))
        self.assertEqual(notes, [])

    def test_display_failure_does_not_fail_the_model_call(self):
        def broken(_):
            raise ValueError("显示组件不可用")

        result = run_json(request(broken), response(reasoning_summary=NOTE))
        self.assertEqual(result.text, "正常结果")

    def test_streamed_chunks_are_concatenated_and_redacted_once_after_success(self):
        def send(handler, _):
            stub._start_sse(handler)
            for chunk in (stub._chunk(reasoning=NOTE + KEY[:5], role="assistant"),
                          stub._chunk(reasoning=KEY[5:]), stub._chunk("正常结果", finish="stop"), stub._DONE):
                stub._write_chunk(handler, chunk)
            stub._end_chunks(handler)

        notes = []
        with stub.stub_server(send) as (base, requests), closing(OpenAICompatClient()) as client:
            req = stub._request(stub._spec(base, api_key=KEY), purpose="curator", on_governance_metadata=notes.append)
            result = client.complete(req)
            self.assertTrue(result.streamed)
            self.assertNotIn(NOTE, str(result))
            self.assertEqual(notes, [metadata(reasoning_content=NOTE + "〔已隐藏〕")])
            self.assertNotIn("on_governance_metadata", str(requests[0]["payload"]))

    def test_interrupted_stream_and_json_fallback_are_independent(self):
        def send(handler, _):
            stub._start_sse(handler)
            stub._write_chunk(handler, stub._chunk(reasoning=NOTE, role="assistant"))
            stub._end_chunks(handler)

        notes = []
        with stub.stub_server(send) as (base, _), closing(OpenAICompatClient()) as client:
            with self.assertRaises(LLMError):
                client.complete(stub._request(stub._spec(base), purpose="curator", on_governance_metadata=notes.append))
        self.assertEqual(notes, [])
        body = response(reasoning_summary="兼容返回")
        with stub.stub_server(lambda h, _: stub._send_json(h, 200, body)) as (base, _), closing(OpenAICompatClient()) as client:
            result = client.complete(stub._request(stub._spec(base), purpose="curator", on_governance_metadata=notes.append))
            self.assertFalse(result.streamed)
            self.assertEqual(notes, [metadata(reasoning_summary="兼容返回")])


if __name__ == "__main__":
    unittest.main()
