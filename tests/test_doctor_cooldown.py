import json
import sqlite3
import unittest
from unittest.mock import patch

from os_doctor import llm_layer as doctor


class DoctorCooldownTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        doctor.init_diagnoses_table(self.db)
        self.start_patch(doctor, "_recent_calls", {})
        self.start_patch(doctor, "notify_critical")
        self.start_patch(doctor, "last_llm_source", "Groq")
        self.clock = self.start_patch(doctor.time, "time", return_value=1000)
        self.llm = self.start_patch(doctor, "call_gemma", return_value=json.dumps({
            "cause": "Memory reached 91.10%", "suggested_action": "Check memory",
        }))
        self.alert_id = 0

    def start_patch(self, obj, name, *args, **kwargs):
        mock = patch.object(obj, name, *args, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def alert(self, value=91.1, score=-0.049, metric="memory_percent", scaled=5):
        self.alert_id += 1
        data = {"raw": {metric: value}, "scaled": {metric: scaled}, "anomaly_score": score}
        doctor.process_alert(self.db, self.alert_id, "{}", json.dumps(data))
        return self.db.execute(
            f"SELECT issue, cause, engine FROM {doctor.DIAGNOSES_TABLE_NAME} WHERE alert_id=?",
            (self.alert_id,),
        ).fetchone()

    def test_issue_change_for_system(self):
        first = self.alert()
        self.llm.return_value = '{"cause": "CPU busy"}'
        second = self.alert(metric="cpu_usage_percent")
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(second[1], "CPU busy")
        self.assertEqual(self.llm.call_count, 2)

    def test_score_jitter_and_fixed_expiry(self):
        self.assertEqual(self.alert()[2], "Groq")
        self.clock.return_value += doctor.COOLDOWN_SECONDS - 1
        self.assertEqual(self.alert(score=-0.051)[2], "Groq (cached)")
        self.assertEqual(self.alert()[2], "Groq (cached)")
        self.llm.assert_called_once()
        self.clock.return_value += 1
        self.assertEqual(self.alert()[2], "Groq")
        self.assertEqual(self.llm.call_count, 2)

    def test_drift_uses_current_values_without_replacing_original(self):
        self.alert()
        for value in (90.8, 63.0):
            _, cause, engine = self.alert(value)
            self.assertIn(f"{value:.2f}", cause)
            self.assertNotIn("91.10", cause)
            self.assertEqual(engine, doctor.RULE_BASED_ENGINE)
        self.assertEqual(self.alert()[2], "Groq (cached)")
        self.llm.assert_called_once()

    def test_tolerance_is_relative_to_original(self):
        self.llm.return_value = '{"cause": "Memory pressure"}'
        self.alert()
        self.assertEqual(self.alert(92.1)[2], "Groq (cached)")
        self.assertEqual(self.alert(92.2)[2], doctor.RULE_BASED_ENGINE)
        self.llm.assert_called_once()

    def test_pid_change_does_not_trigger_new_call(self):
        process = dict(name="app", kind="cpu", pid=42, metric_label="CPU peak %", metric_value=92)
        self.llm.return_value = '{"cause": "PID 42 is busy"}'
        with patch.object(doctor, "get_top_process", return_value=process):
            self.alert()
            process["pid"] = 71
            _, cause, engine = self.alert()
        self.assertIn("PID 71", cause)
        self.assertEqual(engine, doctor.RULE_BASED_ENGINE)
        self.llm.assert_called_once()

    def test_changed_metric_set_and_relative_tolerance(self):
        self.llm.return_value = '{"cause": "Disk busy"}'
        self.alert(100, metric="disk_read")
        self.assertEqual(self.alert(105, metric="disk_read")[2], "Groq (cached)")
        self.assertEqual(self.alert(106, metric="disk_read")[2], doctor.RULE_BASED_ENGINE)
        self.assertEqual(self.alert(100, metric="disk_write")[2], doctor.RULE_BASED_ENGINE)
        self.llm.assert_called_once()

    def test_changed_scaled_value_in_action(self):
        self.llm.return_value = '{"cause": "Busy", "suggested_action": "Check score +5.00"}'
        self.alert()
        self.assertEqual(self.alert(scaled=5.1)[2], doctor.RULE_BASED_ENGINE)
        self.llm.assert_called_once()

    def test_snapshot_boundaries_and_invalid_values(self):
        fields = {"cause": "Busy", "suggested_action": "Inspect"}
        def reusable(old, new):
            return doctor._can_reuse(fields, old, new, False)
        for name, old, new, expected in [
            ("cpu_percent", 0, 1, True), ("cpu_percent", 0, 1.01, False),
            ("disk_read", 100, 105, True), ("disk_read", 100, 105.01, False),
            ("disk_read", 0, 0, True), ("disk_read", 0, 0.01, False),
            ("disk_read", float("nan"), 0, False),
            ("disk_read", 1, float("inf"), False),
            ("disk_read", None, 1, False),
        ]:
            with self.subTest(name=name, old=old, new=new):
                self.assertEqual(reusable({("system", name): old}, {("system", name): new}), expected)
        self.assertFalse(reusable({("system", "a"): 1}, {}))

    def test_metric_order_and_original_snapshot(self):
        fields = {"cause": "Busy"}
        first = doctor._metric_snapshot(None, [("a", 100, 2), ("b", 10, 1)])
        reordered = doctor._metric_snapshot(None, [("b", 10, 2), ("a", 104, 1)])
        drifted = doctor._metric_snapshot(None, [("a", 108, 2), ("b", 10, 1)])
        self.assertTrue(doctor._can_reuse(fields, first, reordered, False))
        self.assertFalse(doctor._can_reuse(fields, first, drifted, False))

    def test_process_peak_and_numeric_action(self):
        process = dict(name="app", kind="cpu", pid=1, metric_label="CPU peak %", metric_value=90)
        self.llm.return_value = '{"cause": "Busy", "suggested_action": "Check 90%"}'
        with patch.object(doctor, "get_top_process", return_value=process):
            self.alert()
            process["metric_value"] = 90.5
            self.assertEqual(self.alert()[2], doctor.RULE_BASED_ENGINE)
            process["metric_value"] = 92
            self.assertEqual(self.alert()[2], doctor.RULE_BASED_ENGINE)
        self.llm.assert_called_once()

    def test_process_and_issue_isolation(self):
        process = dict(name="app", kind="cpu", pid=1, metric_label="CPU peak %", metric_value=90)
        self.llm.return_value = '{"cause": "Busy"}'
        with patch.object(doctor, "get_top_process", return_value=process):
            self.alert()
            process["name"] = "other"
            self.alert()
            process.update(name="app", kind="ram", metric_label="RAM peak (MB)")
            self.alert()
        self.assertEqual(self.llm.call_count, 3)

    def test_expired_entries_are_removed(self):
        self.alert()
        self.clock.return_value += doctor.COOLDOWN_SECONDS
        self.alert(metric="cpu_usage_percent")
        self.assertEqual(len(doctor._recent_calls), 1)

    def test_failed_attempt_retries_and_recovers(self):
        self.llm.return_value = None
        self.alert()
        self.llm.return_value = '{"cause": "Recovered"}'
        _, cause, engine = self.alert(70)
        self.assertEqual(cause, "Recovered")
        self.assertEqual(engine, "Groq")
        self.assertEqual(self.llm.call_count, 2)
