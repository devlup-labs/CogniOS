"""Unit tests for OS Doctor: alert storage, diagnosis helpers, trained models."""

import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import config
from os_doctor import alerts_db
from os_doctor import llm_layer
from os_doctor.featuring import ML_FEATURES


class TestAlertsDb(unittest.TestCase):

    def test_write_and_read_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "alerts.db")
            with patch.object(alerts_db, "ALERTS_DB_PATH", path):
                alerts_db.write_to_alerts_table({"raw": {"a": 1.0}, "scaled": {"a": 2.0}}, {"cpu_1_name": "x"})

            row = sqlite3.connect(path).execute("SELECT metadata, data FROM alerts").fetchone()
            self.assertEqual(json.loads(row[0]), {"cpu_1_name": "x"})
            self.assertEqual(json.loads(row[1])["scaled"], {"a": 2.0})


class TestDiagnosisHelpers(unittest.TestCase):

    METADATA = {
        "cpu_1_pid": 42, "cpu_1_name": "stress", "cpu_1_status": "running",
        "ram_1_pid": 7, "ram_1_name": "firefox", "ram_1_status": "sleeping",
        "cpu_2_pid": 0, "cpu_2_name": "", "cpu_2_status": "",
    }
    RAW = {"cpu_1_cpu_peak": 97.5, "ram_1_peak": 850.0, "cpu_usage_percent": 96.0, "io_latency": 1.0}
    SCALED = {"cpu_usage_percent": 4.2, "io_latency": -0.3}

    def test_top_process_is_worst_offender(self):
        table = llm_layer.build_process_table(self.METADATA, self.RAW)
        top = llm_layer.get_top_process(table)
        self.assertEqual(top["name"], "firefox")  # 850 MB outranks 97.5 %
        self.assertEqual(top["kind"], "ram")

    def test_empty_slots_are_ignored(self):
        table = llm_layer.build_process_table({"cpu_1_name": "", "cpu_1_pid": 0}, {"cpu_1_cpu_peak": 99})
        self.assertIsNone(llm_layer.get_top_process(table))

    def test_top_system_metrics_ranked_by_deviation(self):
        metrics = llm_layer.get_top_system_metrics(self.RAW, self.SCALED)
        self.assertEqual(metrics[0][0], "cpu_usage_percent")
        self.assertEqual(metrics[0][1], 96.0)

    def test_severity_thresholds(self):
        cpu_proc = {"kind": "cpu", "metric_value": 90}
        self.assertEqual(llm_layer.compute_severity_and_confidence(-0.01, cpu_proc)[0], "High")
        self.assertEqual(llm_layer.compute_severity_and_confidence(-0.2, None)[0], "High")
        self.assertEqual(llm_layer.compute_severity_and_confidence(-0.06, None)[0], "Medium")
        self.assertEqual(llm_layer.compute_severity_and_confidence(-0.01, None)[0], "Low")
        confidence = llm_layer.compute_severity_and_confidence(-0.5, None)[1]
        self.assertTrue(50.0 <= confidence <= 99.0)

    def test_rule_based_explanation_uses_only_measured_values(self):
        table = llm_layer.build_process_table(self.METADATA, self.RAW)
        top = llm_layer.get_top_process(table)
        metrics = llm_layer.get_top_system_metrics(self.RAW, self.SCALED)
        issue = llm_layer.determine_issue_label(top, metrics)
        result = llm_layer.build_rule_based_explanation(issue, top, metrics)
        self.assertIn("firefox", result["cause"])
        self.assertIn("850.0", result["cause"])
        self.assertIn("cpu_usage_percent = 96.00", result["cause"])
        self.assertTrue(result["suggested_action"])

    def test_parse_llm_response_strips_fences(self):
        parsed = llm_layer.parse_llm_response('```json\n{"cause": "c", "suggested_action": "a"}\n```')
        self.assertEqual(parsed, {"cause": "c", "suggested_action": "a"})

    def test_process_alert_without_llm_writes_rule_based_diagnosis(self):
        conn = sqlite3.connect(":memory:")
        conn.execute(f"CREATE TABLE {config.ALERTS_TABLE_NAME} (id INTEGER PRIMARY KEY, timestamp REAL, metadata TEXT, data TEXT)")
        llm_layer.init_diagnoses_table(conn)
        data = {"raw": self.RAW, "scaled": self.SCALED, "anomaly_score": -0.2}
        with patch.object(llm_layer, "call_gemma", return_value=None), \
             patch.object(llm_layer, "notify_critical"):
            llm_layer._recent_calls.clear()
            llm_layer.process_alert(conn, 1, json.dumps(self.METADATA), json.dumps(data))
        cause, severity = conn.execute("SELECT cause, severity FROM diagnoses").fetchone()
        self.assertIn("firefox", cause)
        self.assertEqual(severity, "High")


class TestTrainedModels(unittest.TestCase):

    def test_committed_models_score_a_feature_vector(self):
        from os_doctor.i_forest_predict import _load_workload_assets

        loaded = 0
        for wid, workload in config.WORKLOADS.items():
            if not os.path.exists(workload["model_path"]):
                continue
            model, scaler, _ = _load_workload_assets(wid)
            scaled = scaler.transform(np.zeros((1, len(ML_FEATURES))))
            self.assertIn(model.predict(scaled)[0], (-1, 1))
            loaded += 1
        self.assertGreater(loaded, 0, "no Isolation Forest models found in os_doctor/models")

    def test_missing_model_raises(self):
        from os_doctor.i_forest_predict import _load_workload_assets

        missing = {0: {"name": "idle", "model_path": "/nonexistent.joblib", "scaler_path": "/nonexistent.joblib"}}
        with patch("os_doctor.i_forest_predict.WORKLOADS", missing):
            with self.assertRaises(FileNotFoundError):
                _load_workload_assets(0)

class TestGroqModelValidation(unittest.TestCase):

    @patch.dict(os.environ, {
        "GROQ_API_KEY": "test-key",
        "GROQ_MODEL": "test-model"
    })
    @patch.object(llm_layer, "Groq")
    def test_configured_model_is_available(self, mock_groq):
        from types import SimpleNamespace

        mock_groq.return_value.models.list.return_value = SimpleNamespace(
            data=[SimpleNamespace(id="test-model")]
        )

        warning = llm_layer.validate_groq_model()

        self.assertIsNone(warning)
        mock_groq.assert_called_once_with(
            api_key="test-key",
            timeout=15.0
        )

    @patch.dict(os.environ, {
        "GROQ_API_KEY": "test-key",
        "GROQ_MODEL": "unavailable-model"
    })
    @patch.object(llm_layer, "Groq")
    def test_configured_model_is_unavailable(self, mock_groq):
        from types import SimpleNamespace

        mock_groq.return_value.models.list.return_value = SimpleNamespace(
            data=[SimpleNamespace(id="another-model")]
        )

        warning = llm_layer.validate_groq_model()

        self.assertIsNotNone(warning)
        self.assertIn("unavailable-model", warning)

    @patch.dict(os.environ, {
        "GROQ_API_KEY": "",
        "GROQ_MODEL": "test-model"
    })
    @patch.object(config, "GROQ_API_KEY", "")
    @patch.object(llm_layer, "Groq")
    def test_missing_api_key_skips_validation(self, mock_groq):
        warning = llm_layer.validate_groq_model()

        self.assertIsNone(warning)
        mock_groq.assert_not_called()

    @patch.dict(os.environ, {
        "GROQ_API_KEY": "test-key",
        "GROQ_MODEL": "test-model"
    })
    @patch.object(llm_layer, "Groq")
    def test_api_error_returns_warning(self, mock_groq):
        mock_groq.return_value.models.list.side_effect = Exception(
            "Mock API error"
        )

        warning = llm_layer.validate_groq_model()

        self.assertIsNotNone(warning)
        self.assertIn("Could not validate", warning)
        self.assertIn("Mock API error", warning)


if __name__ == "__main__":
    unittest.main()
