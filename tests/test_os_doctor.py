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
        cause, severity, engine = conn.execute("SELECT cause, severity, engine FROM diagnoses").fetchone()
        self.assertIn("firefox", cause)
        self.assertEqual(severity, "High")
        self.assertEqual(engine, llm_layer.RULE_BASED_ENGINE)

    def test_process_alert_records_the_llm_that_answered(self):
        conn = sqlite3.connect(":memory:")
        conn.execute(f"CREATE TABLE {config.ALERTS_TABLE_NAME} (id INTEGER PRIMARY KEY, timestamp REAL, metadata TEXT, data TEXT)")
        llm_layer.init_diagnoses_table(conn)
        data = {"raw": self.RAW, "scaled": self.SCALED, "anomaly_score": -0.2}

        def fake_llm(prompt):
            llm_layer.last_llm_source = "Ollama (qwen3.5:4b)"
            return '{"cause": "c", "suggested_action": "a"}'

        with patch.object(llm_layer, "call_gemma", side_effect=fake_llm), \
             patch.object(llm_layer, "notify_critical"):
            llm_layer._recent_calls.clear()
            llm_layer.process_alert(conn, 1, json.dumps(self.METADATA), json.dumps(data))
        engine = conn.execute("SELECT engine FROM diagnoses").fetchone()[0]
        self.assertEqual(engine, "Ollama (qwen3.5:4b)")

    def test_init_diagnoses_table_adds_engine_to_old_tables(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE diagnoses (id INTEGER PRIMARY KEY, alert_id INTEGER NOT NULL, issue TEXT)")
        llm_layer.init_diagnoses_table(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(diagnoses)")}
        self.assertIn("engine", cols)

    def test_system_wide_explanation_does_not_point_at_a_process(self):
        metrics = [("cpu_usage_percent", 96.0, 4.2)]
        issue = llm_layer.determine_issue_label(None, metrics)
        self.assertEqual(issue, "High CPU utilization")
        result = llm_layer.build_rule_based_explanation(issue, None, metrics)
        self.assertNotIn("that process", result["suggested_action"])
        self.assertIn("No single process", result["suggested_action"])

    def test_explanation_does_not_call_the_scaled_value_a_baseline_delta(self):
        metrics = [("cpu_frequency_deviation", 1070.23, 1070.23)]
        result = llm_layer.build_rule_based_explanation("CPU frequency change", None, metrics)
        self.assertNotIn("from baseline", result["cause"])
        self.assertIn("anomaly score +1070.2, typical is 0", result["cause"])

    def test_frequency_and_context_switch_labels(self):
        self.assertEqual(
            llm_layer.determine_issue_label(None, [("cpu_frequency_deviation", 700.0, 700.0)]),
            "CPU frequency change",
        )
        self.assertEqual(
            llm_layer.determine_issue_label(None, [("involuntary_context_switch_rate", 80.0, 80.0)]),
            "Scheduler congestion",
        )


class _FakeResponse:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


class TestOllamaFallback(unittest.TestCase):

    TAGS = {"models": [
        {"name": "qwen3.5:4b-q4_K_M", "size": 3_300_000_000},
        {"name": "llama3.2:1b", "size": 1_300_000_000},
    ]}

    def setUp(self):
        llm_layer._ollama_model_cache.update(checked_at=0.0, model=None, size=0)
        self.addCleanup(llm_layer._ollama_model_cache.update, checked_at=0.0, model=None, size=0)
        self.addCleanup(setattr, llm_layer, "_last_ollama_call", llm_layer._last_ollama_call)
        llm_layer._last_ollama_call = 0.0

    def _skip_reason(self, loaded_models, available_gb, model_size_gb=3.0):
        llm_layer._ollama_model_cache["size"] = int(model_size_gb * 1024 ** 3)
        ps = _FakeResponse(200, {"models": [{"name": n} for n in loaded_models]})
        memory = type("Mem", (), {"available": int(available_gb * 1024 ** 3)})()
        with patch.object(llm_layer.requests, "get", return_value=ps), \
             patch.object(llm_layer.psutil, "virtual_memory", return_value=memory), \
             patch.dict(os.environ, {"OLLAMA_MIN_FREE_GB": "1.0", "OLLAMA_MIN_INTERVAL_S": "300"}):
            return llm_layer.ollama_skip_reason("qwen3.5:4b-q4_K_M")

    def test_does_not_load_a_model_that_would_exhaust_memory(self):
        self.assertEqual(self._skip_reason([], available_gb=3.5), "not enough free memory to load the model")

    def test_loads_the_model_when_memory_allows(self):
        self.assertIsNone(self._skip_reason([], available_gb=5.0))

    def test_an_already_loaded_model_needs_no_extra_memory(self):
        self.assertIsNone(self._skip_reason(["qwen3.5:4b-q4_K_M"], available_gb=0.5))

    def test_rate_limits_local_model_calls(self):
        llm_layer._last_ollama_call = llm_layer.time.time()
        self.assertEqual(self._skip_reason(["qwen3.5:4b-q4_K_M"], available_gb=8.0), "rate limit")

    def _resolve(self, configured, get_result):
        with patch.dict(os.environ, {"OLLAMA_MODEL": configured}), \
             patch.object(llm_layer.requests, "get", **get_result):
            return llm_layer.resolve_ollama_model()

    def test_uses_configured_model_when_installed(self):
        model = self._resolve("qwen3.5:4b-q4_K_M", {"return_value": _FakeResponse(200, self.TAGS)})
        self.assertEqual(model, "qwen3.5:4b-q4_K_M")

    def test_falls_back_to_smallest_installed_model(self):
        model = self._resolve("gemma2:2b", {"return_value": _FakeResponse(200, self.TAGS)})
        self.assertEqual(model, "llama3.2:1b")

    def test_no_model_when_ollama_is_not_running(self):
        model = self._resolve("gemma2:2b", {"side_effect": OSError("connection refused")})
        self.assertIsNone(model)

    def test_disables_thinking_and_retries_without_it_when_rejected(self):
        responses = [
            _FakeResponse(400, text='{"error":"model does not support think"}'),
            _FakeResponse(200, {"response": '{"cause": "c", "suggested_action": "a"}'}),
        ]
        with patch.object(llm_layer.requests, "post", side_effect=responses) as post:
            text = llm_layer._call_ollama("gemma2:2b", "prompt")
        self.assertEqual(text, '{"cause": "c", "suggested_action": "a"}')
        first, second = (c.kwargs["json"] for c in post.call_args_list)
        self.assertIs(first["think"], False)
        self.assertNotIn("think", second)
        self.assertEqual(first["format"], "json")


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


if __name__ == "__main__":
    unittest.main()
