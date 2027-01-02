"""Exercise request payloads without a provider key or a network connection."""
import io
import json
import os
import sqlite3
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

import config
from os_doctor import llm_layer as doctor
from utils.llm_privacy import redact_messages, restore_names

# The CI environment doesn't install the optional Groq SDK.
try:
    import groq
except ImportError:
    groq = Mock()
with patch.dict(sys.modules, {"groq": groq}):
    from blackbox import nl_query as chat
    from dashboard import data_provider as dashboard


class PrivacyCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(config, "LLM_PRIVACY_MODE", "redact"))


class TestPrivacy(PrivacyCase):
    def test_round_trip_repeated_overlapping_and_literal_names(self):
        names = ["python", "python3.12", "c++", "foo[1]"] + [f"app{i}" for i in range(30)]
        original = "proc_1 pythons python python " + ", ".join(names)
        messages = [{"role": "user", "content": original}]
        outgoing, aliases = redact_messages(messages, names)
        text = outgoing[0]["content"]
        self.assertEqual(len(aliases), len(names))
        self.assertTrue(text.startswith("proc_1 pythons proc_2 proc_2 "))
        self.assertNotIn("python3.12", text)
        self.assertEqual(restore_names(text, aliases), original)
        self.assertEqual(messages[0]["content"], original)

    def test_off_preserves_prompt(self):
        config.LLM_PRIVACY_MODE = "off"
        messages = [{"role": "user", "content": "firefox"}]
        self.assertEqual(redact_messages(messages, ["firefox"]), (messages, {}))


class TestDoctorPrivacy(PrivacyCase):
    def setUp(self):
        super().setUp()
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("CREATE TABLE diagnoses (id INTEGER PRIMARY KEY, alert_id INTEGER, created_at TEXT)")
        doctor.init_diagnoses_table(self.conn)
        self.enterContext(patch.dict(doctor._recent_calls, clear=True))
        self.enterContext(patch.object(doctor, "notify_critical"))
        self.enterContext(patch.dict(os.environ, GROQ_API_KEY="test-only"))
        self.groq = self.enterContext(patch.object(doctor, "Groq"))
        self.send = self.groq.return_value.chat.completions.create
        self.enterContext(patch.object(doctor, "GEMMA_API_KEY", ""))

    def diagnose(self, pid=42):
        metadata = {"cpu_1_name": "private-app", "cpu_1_pid": pid, "cpu_1_status": "running"}
        data = {"raw": {"cpu_1_cpu_peak": 95}, "scaled": {}, "anomaly_score": -0.2}
        doctor.process_alert(self.conn, pid, json.dumps(metadata), json.dumps(data))
        cause, action, preview = self.conn.execute(
            "SELECT cause, suggested_action, prompt_json FROM diagnoses ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return cause, action, json.loads(preview)

    def test_groq_retry_and_cached_preview_use_original_prompt(self):
        response = Mock()
        response.choices = [Mock()]
        response.choices[0].message.content = '{"cause":"proc_1 CPU","suggested_action":"Check proc_1"}'
        self.send.side_effect = [ValueError("response_format"), response]
        cause, action, preview = self.diagnose()
        self.assertEqual((cause, action), ("private-app CPU", "Check private-app"))
        self.assertEqual(self.send.call_count, 2)
        for call in self.send.call_args_list:
            self.assertEqual(call.kwargs["messages"], preview["messages"])
            self.assertNotIn("private-app", str(call.kwargs))
        self.assertIn("name=proc_1 pid=42", str(preview))
        self.assertNotIn("test-only", str(preview))
        _, _, cached = self.diagnose(43)
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["messages"], preview["messages"])
        self.assertEqual(self.send.call_count, 2)

    def test_changing_privacy_mode_does_not_reuse_raw_prompt(self):
        self.send.return_value.choices[0].message.content = '{"cause":"high CPU"}'
        config.LLM_PRIVACY_MODE = "off"
        _, _, raw = self.diagnose()
        self.assertIn("private-app", str(raw))
        config.LLM_PRIVACY_MODE = "redact"
        _, _, redacted = self.diagnose()
        self.assertFalse(redacted["cached"])
        self.assertNotIn("private-app", str(redacted))
        self.assertEqual(self.send.call_count, 2)

    def test_gemini_uses_the_same_redacted_prompt(self):
        self.groq.side_effect = RuntimeError("unavailable")
        with patch.object(doctor, "genai") as genai, patch.object(doctor, "types") as types, \
             patch.object(doctor, "GEMMA_API_KEY", "test-only"):
            generate = genai.Client.return_value.models.generate_content
            generate.return_value.text = '{"cause":"proc_1"}'
            cause, _, preview = self.diagnose()
        self.assertEqual(cause, "private-app")
        self.assertEqual(preview["providers"], ["Gemini"])
        self.assertEqual(generate.call_args.kwargs["contents"], preview["messages"][1]["content"])
        self.assertEqual(types.GenerateContentConfig.call_args.kwargs["system_instruction"],
                         preview["messages"][0]["content"])
        self.assertNotIn("private-app", str(preview))

    def test_local_explanation_preserves_attempted_prompt(self):
        self.send.side_effect = RuntimeError("unavailable")
        cause, _, preview = self.diagnose()
        self.assertIn("private-app", cause)
        self.assertTrue(preview["local_fallback"])
        self.assertNotIn("private-app", str(preview))
        self.assertEqual(self.send.call_args.kwargs["messages"], preview["messages"])


class TestChatPrivacy(PrivacyCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, GROQ_API_KEY="test-only-key"))
        self.processes = self.enterContext(patch.object(chat.psutil, "process_iter"))
        self.processes.return_value = [SimpleNamespace(info={"name": "private-app"})]
        client = self.enterContext(patch.object(chat, "Groq"))
        self.send = client.return_value.chat.completions.create
        self.send.return_value.choices = [Mock()]
        self.send.return_value.choices[0].message.content = "proc_1 CPU"

    def test_chat_context_question_and_previous_turns(self):
        history, sent, names = [], [], set()
        for context in ("private-app active", "no activity"):
            with patch.object(chat, "build_llm_context", return_value=context):
                answer = chat.query_telemetry("Why is private-app using CPU?", conn=Mock(), stream=False,
                                              history=history, sent_messages=sent, known_names=names)
            self.assertEqual(answer, "private-app CPU")
            self.assertEqual(sent, self.send.call_args.kwargs["messages"])
            self.assertNotIn("private-app", str(sent))
            self.assertIn("private-app", history[-1]["content"])
            self.processes.return_value = []
        self.assertIn("proc_1 CPU", str(sent))

    def test_off_skips_process_lookup_and_keeps_preview(self):
        config.LLM_PRIVACY_MODE = "off"
        sent = []
        chat.ask_groq("private-app", stream=False, sent_messages=sent)
        self.processes.assert_not_called()
        self.assertEqual(sent[-1]["content"], "private-app")
        self.assertEqual(sent, self.send.call_args.kwargs["messages"])

    def test_enumeration_failure_does_not_send_raw_chat(self):
        self.processes.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            chat.ask_groq("private-app", stream=False)
        self.send.assert_not_called()

    def test_streamed_alias_across_chunks(self):
        chunks = [Mock(), Mock()]
        for chunk, text in zip(chunks, ["CPU: proc_", "1"]):
            chunk.choices = [Mock()]
            chunk.choices[0].delta.content = text
        self.send.return_value = chunks
        with redirect_stdout(io.StringIO()) as output:
            result = chat.ask_groq("private-app", stream=True)
        self.assertEqual(result, "CPU: private-app")
        self.assertEqual(output.getvalue().strip(), result)

    def test_automatic_report_and_local_fallback(self):
        sent = []
        with patch.object(dashboard, "get_blackbox_conn"), patch.object(dashboard, "replay", return_value={}), \
             patch.object(dashboard, "build_llm_context", return_value="private-app"):
            answer = dashboard.get_ai_post_mortem(sent_messages=sent)
            self.assertEqual(answer, "private-app CPU")
            self.assertEqual(sent, self.send.call_args.kwargs["messages"])
            self.assertNotIn("private-app", str(sent))
            with patch.dict(os.environ, GROQ_API_KEY="your_groq_api_key_here"):
                dashboard.get_ai_post_mortem(sent_messages=sent)
            self.assertEqual(sent, [])
