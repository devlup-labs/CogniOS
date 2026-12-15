"""TD4 contract tests for deterministic-first OS Doctor diagnoses."""

import json
import unittest
from unittest.mock import patch

from os_doctor import llm_layer


class TestDeterministicFirstDiagnosis(unittest.TestCase):
    def setUp(self):
        llm_layer._recent_calls.clear()

    def tearDown(self):
        llm_layer._recent_calls.clear()

    @staticmethod
    def _payload():
        return json.dumps({
            "raw": {"cpu_usage_percent": 92.0},
            "scaled": {"cpu_usage_percent": 5.0},
            "anomaly_score": -0.25,
            "workload_id": 1,
            "workload_name": "compile",
        })

    def test_polisher_can_only_replace_cause_and_action(self):
        deterministic = {
            "issue": "Deterministic issue",
            "cause": "Deterministic cause.",
            "suggested_action": "Deterministic action.",
            "confidence": 87.0,
        }
        polished = json.dumps({
            "issue": "Invented issue",
            "cause": "Clearer deterministic cause.",
            "suggested_action": "Clearer deterministic action.",
            "severity": "Critical",
            "confidence": 1.0,
        })
        written = {}

        with (
            patch.object(llm_layer, "explain", return_value=deterministic) as rules,
            patch.object(llm_layer, "call_llm", return_value=polished) as model,
            patch.object(llm_layer, "write_diagnosis", side_effect=lambda _c, _a, d: written.update(d)),
        ):
            llm_layer.process_alert(object(), 7, "{}", self._payload())

        rules.assert_called_once()
        model.assert_called_once()
        self.assertIn("Deterministic cause.", model.call_args.args[0])
        self.assertEqual(written["issue"], "Deterministic issue")
        self.assertEqual(written["cause"], "Clearer deterministic cause.")
        self.assertEqual(written["suggested_action"], "Clearer deterministic action.")

    def test_invalid_polish_keeps_complete_offline_diagnosis(self):
        deterministic = {
            "issue": "Memory pressure",
            "cause": "Swap activity exceeded the baseline.",
            "suggested_action": "Inspect the largest memory consumers.",
            "confidence": 91.0,
        }
        written = {}

        with (
            patch.object(llm_layer, "explain", return_value=deterministic),
            patch.object(llm_layer, "call_llm", return_value="```json\nnot valid\n```") as model,
            patch.object(llm_layer, "write_diagnosis", side_effect=lambda _c, _a, d: written.update(d)),
        ):
            llm_layer.process_alert(object(), 8, "{}", self._payload())

        model.assert_called_once()
        self.assertEqual(written["issue"], deterministic["issue"])
        self.assertEqual(written["cause"], deterministic["cause"])
        self.assertEqual(written["suggested_action"], deterministic["suggested_action"])

    def test_call_llm_delegates_provider_work_to_shared_client(self):
        fake_config = object()
        with (
            patch.object(llm_layer.LLMConfig, "from_environment", return_value=fake_config) as load_config,
            patch.object(llm_layer, "generate_text", return_value='{"cause":"ok"}') as shared,
        ):
            result = llm_layer.call_llm("prompt", retries=3)

        self.assertEqual(result, '{"cause":"ok"}')
        load_config.assert_called_once_with(config_module=llm_layer.config)
        shared.assert_called_once_with(
            "prompt",
            system_prompt=llm_layer.SYSTEM_PROMPT,
            config=fake_config,
            response_json=True,
            temperature=0.2,
            max_tokens=300,
            retries=3,
            offline_fallback=None,
        )


if __name__ == "__main__":
    unittest.main()
