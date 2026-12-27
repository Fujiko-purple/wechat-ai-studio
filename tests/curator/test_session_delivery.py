"""Only complete observations in a successful actual model request grant reading credit."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.curator import session
from wxbot_studio.curator.manifest import Problem
from wxbot_studio.curator.workspace import Stopped


DONE = {"content": json.dumps({"done": True, "summary": "已核对。"}), "usage": {"total_tokens": 100}}


class Trace:
    def __init__(self):
        self.notes, self.events = [], []

    def note(self, *args, **kwargs):
        self.notes.append((args, kwargs))

    @contextmanager
    def running(self, kind, label, *, inputs):
        event = SimpleNamespace(header={}, body={"input": deepcopy(inputs)})
        event.result = lambda *a, **kw: None
        self.events.append(event)
        yield event


def make(llm=None, checkpoint=None, **limits):
    budget = dict(calls=20, tokens=100_000, total_tokens=500_000, seconds=100)
    budget.update(limits)
    trace = Trace()
    driver = session.Session(llm or (lambda messages: deepcopy(DONE)), trace, budget,
                             {"calls": 0, "tokens": 0}, checkpoint or (lambda *a: None),
                             [{"role": "system", "content": "只做合成协议检查。"}])
    delivered = []
    driver.on_observations_delivered = delivered.append
    return driver, delivered, trace


def remember(driver, content="合成材料"):
    return driver.remember({"tool": "read_material", "arguments": {"kind": "object", "id": 1}},
                           {"field": "content", "text": content, "reading_receipt": "synthetic-receipt"}, "读取合成片段")


class Approved:
    def __init__(self, complete):
        self.complete_impl = complete

    def choices(self, _):
        return [SimpleNamespace(provider="synthetic", model=f"model-{i}", index=i,
                                task="curator", timeout=20) for i in range(2)]

    def fits(self, choice, context):
        return True

    def complete(self, choice, context, timeout):
        return self.complete_impl(choice, context)


class DeliveryTests(unittest.TestCase):
    def test_queue_and_context_are_not_delivery_but_success_acknowledges_once(self):
        driver, delivered, _ = make()
        self.assertIsNotNone(remember(driver))
        driver.context()
        self.assertEqual(delivered, [])
        action, *_ = driver.call("接收材料")
        self.assertEqual(action["kind"], "done")
        self.assertEqual(delivered, [(0,)])
        driver.call("再次检查")
        self.assertEqual(delivered, [(0,)])

    def test_never_sent_budget_exhausted_observation_has_no_credit(self):
        driver, delivered, _ = make(calls=0)
        remember(driver)
        with self.assertRaises(session.Halt):
            driver.call("预算已用完")
        self.assertEqual(delivered, [])

    def test_transport_empty_response_and_cancel_dont_acknowledge(self):
        def failed(_):
            raise OSError("synthetic transport failure")
        def cancelled(label, _):
            if label == "收到模型结果":
                raise Stopped("synthetic cancel")
        for kwargs in ({"llm": failed}, {"llm": lambda _: {"content": ""}}, {"checkpoint": cancelled}):
            with self.subTest(kind=list(kwargs)):
                driver, delivered, _ = make(**kwargs)
                remember(driver)
                with self.assertRaises((session.Halt, Stopped)):
                    driver.call("受限请求")
                self.assertEqual(delivered, [])

    def test_response_that_exceeds_budget_or_time_has_no_credit(self):
        driver, delivered, _ = make(tokens=50)
        remember(driver)
        with self.assertRaises(session.Halt):
            driver.call("超用量")
        self.assertEqual(delivered, [])
        now = [0.0]
        def late(_):
            now[0] = 101
            return deepcopy(DONE)
        with patch.object(session.time, "monotonic", side_effect=lambda: now[0]):
            driver, delivered, _ = make(llm=late)
            remember(driver)
            with self.assertRaises(session.Halt):
                driver.call("超时")
            self.assertEqual(delivered, [])

    def test_compacted_and_pruned_observations_cannot_be_acknowledged(self):
        with patch.object(session, "_MAX_HISTORY", 400):
            driver, delivered, _ = make()
            for i in range(3):
                remember(driver, str(i) * 450)
            driver.call("仅发送最后完整片段")
            self.assertEqual(delivered, [(2,)])
            remember(driver, "0" * 450)
            driver.call("重新实际读取早期片段")
            self.assertEqual(delivered, [(2,), (3,)])
        with patch.object(session, "_MAX_OBSERVATION", 250):
            driver, delivered, _ = make()
            self.assertIsNone(remember(driver, "长" * 400))
            driver.call("发送首尾摘要")
            self.assertEqual(delivered, [])

    def test_independent_probe_does_not_acknowledge_governance_history(self):
        probe = [{"role": "user", "content": "独立对照"}]
        def llm(messages):
            return {"content": '{"matches":[true]}', "usage": {"total_tokens": 100}} if messages == probe else deepcopy(DONE)
        driver, delivered, _ = make(llm=llm)
        remember(driver)
        self.assertEqual(driver.call("独立检查", probe=probe, questions={"questions": ["样例"]}), [True])
        self.assertEqual(delivered, [])
        driver.call("治理主循环")
        self.assertEqual(delivered, [(0,)])

    def test_retry_acknowledges_frozen_request_not_later_queued_material(self):
        requests = []
        def complete(choice, context):
            requests.append(deepcopy(context))
            if len(requests) == 1:
                remember(driver, "NEW_NOT_IN_REQUEST")
                driver.context()  # Must not change the already prepared fallback request.
                raise OSError("first synthetic provider failed")
            return deepcopy(DONE)
        with patch.object(session.model_routes, "Approved", Approved):
            driver, delivered, _ = make(llm=Approved(complete))
            remember(driver, "OLD_SENT_MATERIAL")
            driver.call("备用请求")
            self.assertEqual(delivered, [(0,)])
            self.assertEqual(requests[0], requests[1])
            self.assertNotIn("NEW_NOT_IN_REQUEST", str(requests[1]))
            driver.call("发送新排队材料")
            self.assertEqual(delivered, [(0,), (1,)])

    def test_callback_failure_cannot_trigger_provider_fallback_or_credit(self):
        attempts = []
        def complete(choice, context):
            attempts.append(choice.index)
            return deepcopy(DONE)
        def invalidated(indexes):
            raise Problem("合成资料已改版", 409)
        with patch.object(session.model_routes, "Approved", Approved):
            driver, _, _ = make(llm=Approved(complete))
            remember(driver)
            driver.on_observations_delivered = invalidated
            with self.assertRaises(Problem):
                driver.call("收到后核对")
            self.assertEqual(attempts, [0])
            self.assertEqual(driver._delivered_observations, set())


if __name__ == "__main__":
    unittest.main()
