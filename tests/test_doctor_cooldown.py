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
        reusable = doctor._metrics_close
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
        first = doctor._metric_snapshot(None, [("a", 100, 2), ("b", 10, 1)])
        reordered = doctor._metric_snapshot(None, [("b", 10, 2), ("a", 104, 1)])
        drifted = doctor._metric_snapshot(None, [("a", 108, 2), ("b", 10, 1)])
        self.assertTrue(doctor._metrics_close(first, reordered))
        self.assertFalse(doctor._metrics_close(first, drifted))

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

    def test_unquoted_pid_and_score_changes_reuse_numeric_cause(self):
        process = dict(name="app", kind="cpu", pid=42, metric_label="CPU peak %", metric_value=92)
        self.llm.return_value = '{"cause": "CPU peak 92.00%"}'
        with patch.object(doctor, "get_top_process", return_value=process):
            self.alert()
            process["pid"] = 71
            self.assertEqual(self.alert()[2], "Groq (cached)")
            self.assertEqual(self.alert(91.6, scaled=5.3)[2], "Groq (cached)")
        self.llm.assert_called_once()

    def test_quoted_precision(self):
        self.llm.return_value = '{"cause": "Memory 91.1%"}'
        self.alert()
        self.assertEqual(self.alert(91.13)[2], "Groq (cached)")
        self.assertEqual(self.alert(91.18)[2], doctor.RULE_BASED_ENGINE)
        self.llm.assert_called_once()

    def test_pressure_and_iowait_are_percentages(self):
        self.llm.return_value = '{"cause": "Busy"}'
        for name in ("cpu_psi_some_avg10", "memory_psi_full_avg10",
                     "io_psi_some_avg10", "io_psi_full_avg10", "cpu_iowait_time"):
            with self.subTest(name=name):
                doctor._recent_calls.clear()
                self.alert(80, metric=name)
                self.assertEqual(self.alert(81, metric=name)[2], "Groq (cached)")
                self.assertEqual(self.alert(81.1, metric=name)[2], doctor.RULE_BASED_ENGINE)
                doctor._recent_calls.clear()
                self.alert(2, metric=name)
                self.assertEqual(self.alert(2.9, metric=name)[2], "Groq (cached)")

    def test_decimal_pid_and_ppid_in_action(self):
        process = dict(name="app", kind="cpu", pid=42, ppid=11,
                       metric_label="CPU peak %", metric_value=92)
        self.llm.return_value = '{"cause": "Busy", "suggested_action": "Check PID 42.0 and PPID 11"}'
        with patch.object(doctor, "get_top_process", return_value=process):
            self.alert()
            process["pid"] = 71
            self.assertEqual(self.alert()[2], doctor.RULE_BASED_ENGINE)
            process.update(pid=42, ppid=12)
            self.assertEqual(self.alert()[2], doctor.RULE_BASED_ENGINE)
        self.llm.assert_called_once()

    def test_halfway_rounding_and_signed_values(self):
        for quote, old, new in [("92%", 92.5, 92.51),
                                ("-2", -2.5, -2.51),
                                ("+2", 2.5, 2.51)]:
            with self.subTest(quote=quote):
                previous = {("raw", "metric"): f"{old:.2f}"}
                current = {("raw", "metric"): f"{new:.2f}"}
                self.assertFalse(doctor._quotes_match({"cause": f"Value {quote}."}, previous, current))

    def test_ambiguous_values_all_have_to_match(self):
        previous = {("raw", "a"): "10.00", ("raw", "b"): "10.00"}
        current = {("raw", "a"): "10.00", ("raw", "b"): "10.10"}
        self.assertFalse(doctor._quotes_match({"cause": "Measured 10.00"}, previous, current))
        self.assertTrue(doctor._quotes_match({"cause": "Review in 30 minutes"}, previous, current))

    def test_invalid_pid_does_not_crash(self):
        previous = {"pid": "unknown", ("raw", "cpu"): "90.00"}
        current = {"pid": "unknown", ("raw", "cpu"): "90.00"}
        self.assertTrue(doctor._quotes_match({"cause": "CPU 90%"}, previous, current))

    def test_grouped_pid_and_leading_decimal(self):
        previous = {"pid": "1234", ("raw", "cpu"): "0.50"}
        self.assertFalse(doctor._quotes_match({"cause": "PID 1,234"}, previous,
                                            {"pid": "1235", ("raw", "cpu"): "0.50"}))
        self.assertFalse(doctor._quotes_match({"cause": "CPU .5%"}, previous,
                                            {"pid": "1234", ("raw", "cpu"): "0.60"}))

    def test_attached_units_and_identifiers(self):
        process = dict(name="app900MB", kind="ram", pid=42,
                       metric_label="RAM peak (MB)", metric_value=900)
        for field, quote in (("cause", "900MB"), ("suggested_action", "900.00MB")):
            with self.subTest(field=field):
                doctor._recent_calls.clear()
                process["metric_value"] = 900
                self.llm.return_value = json.dumps({"cause": "Busy", field: quote})
                with patch.object(doctor, "get_top_process", return_value=process):
                    self.alert()
                    self.assertEqual(self.alert(scaled=5.1)[2], "Groq (cached)")
                    process["metric_value"] = 910
                    self.assertEqual(self.alert()[2], doctor.RULE_BASED_ENGINE)

        previous = {("raw", "ram"): "900.00"}
        current = {("raw", "ram"): "910.00"}
        for text in ("app900MB", "app900", "900MBprocess", "900widget"):
            with self.subTest(identifier=text):
                self.assertTrue(doctor._quotes_match({"cause": text}, previous, current))
