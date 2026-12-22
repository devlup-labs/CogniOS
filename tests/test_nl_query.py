import sys
import unittest
from types import ModuleType
from unittest.mock import patch

# Stub Groq so tests can run without the optional package
groq_stub = ModuleType("groq")


class GroqStub:
    def __init__(self, *args, **kwargs):
        pass


groq_stub.Groq = GroqStub
sys.modules["groq"] = groq_stub

from blackbox import nl_query


class TestChatHistory(unittest.TestCase):

    def test_history_trimming(self):
        history = [
            {"role": "user", "content": "Question 1"},
            {"role": "assistant", "content": "Answer 1"},
            {"role": "user", "content": "Question 2"},
            {"role": "assistant", "content": "Answer 2"},
            {"role": "user", "content": "Question 3"},
            {"role": "assistant", "content": "Answer 3"},
        ]

        result = nl_query._trim_chat_history(history, 2)

        self.assertEqual(len(result), 4)
        self.assertEqual(result[0]["content"], "Question 2")

    def test_zero_history_limit(self):
        history = [
            {"role": "user", "content": "Question"},
            {"role": "assistant", "content": "Answer"},
        ]

        result = nl_query._trim_chat_history(history, 0)

        self.assertEqual(result, [])

    def test_failed_request_does_not_modify_history(self):
        history = [
            {"role": "user", "content": "Previous question"},
            {"role": "assistant", "content": "Previous answer"},
        ]

        original_history = history.copy()

        with patch.object(
            nl_query,
            "build_llm_context",
            return_value="Mock telemetry context"
        ), patch.object(
            nl_query,
            "ask_groq",
            side_effect=RuntimeError("API failure")
        ):
            with self.assertRaises(RuntimeError):
                nl_query.query_telemetry(
                    user_query="Why is CPU usage high?",
                    conn=object(),
                    stream=False,
                    history=history
                )

        self.assertEqual(history, original_history)


if __name__ == "__main__":
    unittest.main()
