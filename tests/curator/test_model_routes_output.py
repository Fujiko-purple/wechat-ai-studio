"""Governance generation room is estimated per request. No model or account is loaded."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wxbot_studio.curator.model_routes import Approved, Attempt, request_output
from wxbot_studio.llm.types import ContextWindowExceeded, ProviderSpec


class ModelOutputTest(unittest.TestCase):
    def test_room_uses_the_smaller_of_output_and_remaining_window(self):
        # 12 request tokens + 8 message tokens + 100 estimated CJK tokens.
        messages = [{"role": "user", "content": "文" * 100}]
        self.assertEqual(request_output(1_000_000, 128_000, messages), 128_000)
        self.assertEqual(request_output(1_024, 1_000, messages), 904)
        self.assertEqual(request_output(184, 128, messages), 64)
        self.assertEqual(request_output(183, 128, messages), 0)
        self.assertEqual(request_output(119, 32, messages), 0)
        self.assertEqual(request_output(152, 32, messages), 32)
        self.assertEqual(request_output(151, 32, messages), 0)

    def test_non_text_call_history_and_long_identifiers_count_toward_input(self):
        parts = [{"type": "text", "text": "核对"}]
        messages = [{"role": "assistant", "content": parts},
                    {"role": "tool", "content": "结果", "tool_call_id": "call_1"}]
        self.assertEqual(request_output(512, 256, messages), 256)
        messages[0]["tool_calls"] = [
            {"id": "call_1", "type": "function",
             "function": {"name": "catalog", "arguments": '{"query":"' + "文" * 512 + '"}'}}
        ]
        self.assertEqual(request_output(512, 256, messages), 0)
        self.assertEqual(parts, [{"type": "text", "text": "核对"}])
        self.assertEqual(request_output(512, 256, [{"content": "a" * 4_096}]), 0)

    def test_too_little_room_never_reaches_the_client_even_if_called_directly(self):
        target = ProviderSpec("fixture", "short", 256, 128)
        choice = Attempt(target.name, target.model_id, 10, 0, "curator", target)
        client = Mock()
        worker = Approved(SimpleNamespace(llm=None), None, None, {}, client, None)
        messages = [{"role": "user", "content": "文" * 173}]
        self.assertFalse(worker.fits(choice, messages))
        with self.assertRaises(ContextWindowExceeded):
            worker.complete(choice, messages, 10)
        client.complete.assert_not_called()
        messages[0]["content"] = "文" * 172
        self.assertTrue(worker.fits(choice, messages))


if __name__ == "__main__":
    unittest.main()
