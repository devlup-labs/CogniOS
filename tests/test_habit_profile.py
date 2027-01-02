"""Unit tests for the habit-aware OS Doctor rules (usage_profile, issue #132)."""

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import joblib
import pandas as pd

import config
from os_doctor import benchmark, i_forest_predict, llm_layer
from os_doctor.benchmark_scoring import render_markdown_report, score_fault_windows
from os_doctor.featuring import ML_FEATURES
from os_doctor.habit_profile import HabitRules

CPU, MEM, PSI = "cpu_usage_percent", "memory_percent", "io_psi_some_avg10"
START = datetime(2026, 3, 4, 10, 0, 0)  # local wall clock, no DST change near it


def ts(seconds=0):
    return (START + timedelta(seconds=seconds)).astimezone().isoformat()


class _Base(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.model = joblib.load(config.WORKLOADS[2]["model_path"])
        cls.scaler = joblib.load(config.WORKLOADS[2]["scaler_path"])
        cls.base = {f: float(v) for f, v in zip(ML_FEATURES, cls.scaler.center_)}
        # The coding forest flags this; with the three profiled values habitual it does not.
        cls.hot = dict(cls.base, **{
            CPU: 96.79, "cpu_usage_percent_gradient": 11.91, MEM: 81.76,
            "disk_read_mb_s": 39.23, "disk_write_mb_s": 76.57, PSI: 32.92,
        })
        cls.cpu60 = dict(cls.base, **{CPU: 60.0})  # normal for the forest

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.count = 0

    def profile(self, metrics, slots=None):
        """A usage_profile DB. metrics: name -> (mean, std, samples); slots: (weekday, hour)."""
        self.count += 1
        path = os.path.join(self.tmp, f"profile{self.count}.db")
        slots = slots or [(d, h) for d in range(7) for h in range(24)]
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("CREATE TABLE usage_profile (weekday INTEGER, hour INTEGER, "
                         "metric TEXT, mean REAL, std REAL, samples INTEGER)")
            conn.executemany(
                "INSERT INTO usage_profile VALUES (?, ?, ?, ?, ?, ?)",
                [(d, h, name, *values) for d, h in slots for name, values in metrics.items()],
            )
        return path

    def busy(self, **changes):
        metrics = {CPU: (96.79, 5, 9000), MEM: (81.76, 5, 9000), PSI: (32.92, 5, 9000)}
        metrics.update(changes)
        return HabitRules(self.profile(metrics))

    def quiet(self, **changes):
        metrics = {CPU: (5, 1, 9000), MEM: (30, 1, 9000), PSI: (1, 1, 9000)}
        metrics.update(changes)
        return HabitRules(self.profile(metrics))

    def score(self, row, habit=None, timestamp=None):
        return i_forest_predict.score_sample(
            pd.DataFrame([row]), self.model, self.scaler, 2, "coding", 0.9, habit, timestamp)

    def expected(self, row):
        """The alert dict of the plain forest, built without score_sample."""
        scaled = self.scaler.transform([[row[f] for f in ML_FEATURES]])
        return {
            "raw": {f: row[f] for f in ML_FEATURES},
            "detectors": ["isolation_forest"],
            "triggered_features": [],
            "scaled": {f: float(v) for f, v in zip(ML_FEATURES, scaled[0])},
            "workload_id": 2,
            "workload_name": "coding",
            "focusos_confidence": 0.9,
            "anomaly_score": round(float(self.model.decision_function(scaled)[0]), 4),
        }

    def assert_forest_only(self, habit, timestamp=None):
        """A flagged sample is stored exactly as without habit, plus the rule."""
        with contextlib.redirect_stdout(io.StringIO()):
            _, data = self.score(self.hot, habit, timestamp or ts())
        self.assertEqual(data, dict(self.expected(self.hot), rule="forest"))


class TestScoring(_Base):

    def test_same_load_is_normal_when_busy_and_alerts_when_quiet(self):
        self.assertEqual(self.score(self.hot)[1], self.expected(self.hot))
        self.assertIsNone(self.score(self.hot, self.busy(), ts())[1])
        habit = self.quiet()
        for i in range(3):
            score, data = self.score(self.hot, habit, ts(5 * i))
            self.assertEqual(data["rule"], "forest")
        self.assertLess(score, 0)
        self.assertEqual([u["metric"] for u in data["unusual_for_hour"]], [CPU, MEM, PSI])

    def test_load_the_forest_accepts_alerts_only_in_a_quiet_hour_on_third_check(self):
        self.assertIsNone(self.score(self.cpu60)[1])
        busy = self.busy(**{CPU: (60, 5, 9000), MEM: (self.base[MEM], 5, 9000),
                            PSI: (self.base[PSI], 5, 9000)})
        quiet = self.quiet(**{MEM: (self.base[MEM], 5, 9000), PSI: (self.base[PSI], 5, 9000)})
        results = []
        for i in range(4):
            self.assertIsNone(self.score(self.cpu60, busy, ts(5 * i))[1])
            results.append(self.score(self.cpu60, quiet, ts(5 * i))[1])
        self.assertEqual([r is not None for r in results], [False, False, True, False])
        self.assertEqual(results[2]["rule"], "quiet_hour")
        self.assertGreater(results[2]["anomaly_score"], 0)
        self.assertEqual(results[2]["unusual_for_hour"],
                         [{"metric": CPU, "value": 60.0, "usual": 5.0, "z": 11.0}])

    def test_too_few_samples_changes_nothing(self):
        few = {CPU: (96.79, 5, 7200), MEM: (81.76, 5, 7200), PSI: (32.92, 5, 7200)}
        self.assert_forest_only(HabitRules(self.profile(few)))
        habit = self.quiet(**{CPU: (5, 1, 7200)})
        for i in range(3):
            _, data = self.score(self.hot, habit, ts(5 * i))
        self.assertEqual([u["metric"] for u in data["unusual_for_hour"]], [MEM, PSI])

    def test_young_metric_keeps_its_forest_scaling(self):
        habit = self.busy(**{CPU: (96.79, 5, 7499), MEM: (81.76, 5, 7500)})
        scaled = self.scaler.transform([[self.hot[f] for f in ML_FEATURES]])
        rescaled, _ = habit.check(self.hot, scaled, ts())
        self.assertEqual(rescaled[0, ML_FEATURES.index(CPU)], scaled[0, ML_FEATURES.index(CPU)])
        self.assertEqual(rescaled[0, ML_FEATURES.index(MEM)], 0.0)
        self.assertNotEqual(scaled[0, ML_FEATURES.index(MEM)], 0.0)  # the input is not modified

    def test_rescoring_never_adds_a_forest_alert(self):
        class Flags:
            def check(_, raw, scaled, timestamp):
                return self.scaler.transform([[self.hot[f] for f in ML_FEATURES]]), []

        self.assertIsNone(self.score(self.base, Flags(), ts())[1])

    def test_habit_mode_keeps_a_sustained_spike_the_forest_excuses(self):
        detector = SimpleNamespace(evaluate=lambda raw, prediction: (
            ["sustained"] if prediction == 1 else ["isolation_forest"], [CPU]))
        _, data = i_forest_predict.score_sample(
            pd.DataFrame([self.hot]), self.model, self.scaler, 2, "coding", 0.9,
            self.busy(), ts(), detector)
        self.assertEqual((data["detectors"], data["rule"]), (["sustained"], "forest"))

    def test_fault_in_unprofiled_metrics_still_alerts_in_a_busy_hour(self):
        row = dict(self.hot)
        for feature in ("cpu_usage_percent_gradient", "memory_percent_gradient", "disk_read_mb_s",
                        "disk_write_mb_s", "io_latency", "thread_count_gradient", "swap_out_rate"):
            i = ML_FEATURES.index(feature)
            row[feature] = float(self.scaler.center_[i] + 30 * self.scaler.scale_[i])
        _, data = self.score(row, self.busy(), ts())
        self.assertEqual(data["rule"], "forest")

    def test_value_far_above_a_busy_mean_or_a_huge_spread_is_not_excused(self):
        only_cpu = lambda mean, std: HabitRules(self.profile({CPU: (mean, std, 9000)}))
        self.assertIsNone(self.score(self.hot, only_cpu(90, 5), ts())[1])
        self.assert_forest_only(only_cpu(50, 5))
        self.assert_forest_only(only_cpu(90, 40))
        scaled = self.scaler.transform([[self.hot[f] for f in ML_FEATURES]])
        rescaled, _ = only_cpu(50, 5).check(self.hot, scaled, ts())
        self.assertEqual(rescaled.tolist(), scaled.tolist())

    def test_unreadable_profile_changes_nothing(self):
        missing = os.path.join(self.tmp, "missing.db")
        self.assertEqual(HabitRules(missing).usual(START), {})
        self.assert_forest_only(HabitRules(missing))
        self.assertFalse(os.path.exists(missing))

        empty = os.path.join(self.tmp, "empty.db")
        sqlite3.connect(empty).close()
        self.assert_forest_only(HabitRules(empty))

        for mean, std in ((None, 5), ("nan", 5), (float("inf"), 5), ("abc", 5),
                          (96.79, None), (96.79, "nan"), (96.79, -1)):
            with self.subTest(mean=mean, std=std):
                habit = HabitRules(self.profile({CPU: (mean, std, 9000)}))
                self.assertEqual(habit.usual(START), {})
                self.assert_forest_only(habit)

        self.assert_forest_only(self.busy(), "not a timestamp")

    def test_locked_profile_changes_nothing(self):
        habit = self.busy()
        path = os.path.join(self.tmp, "profile1.db")
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("BEGIN EXCLUSIVE")
            self.assert_forest_only(habit)
        self.assertIn(CPU, habit.usual(START))

    def test_steady_hour_uses_the_minimum_std(self):
        for value, alerts in ((20.0, 0), (35.0, 1)):
            habit = HabitRules(self.profile({CPU: (10, 0, 9000)}))
            found = []
            for i in range(6):
                found += habit.check({CPU: value}, self.scaler.transform([[0] * len(ML_FEATURES)]),
                                     ts(5 * i))[1]
            self.assertEqual(len(found), alerts, value)

    def test_both_metric_spellings(self):
        old = self.profile({"cpu_percent": (1, 6, 9000), "mem_percent": (2, 6, 9000),
                            "psi_io": (3, 6, 9000)})
        self.assertEqual(HabitRules(old).usual(START), {CPU: (1, 6), MEM: (2, 6), PSI: (3, 6)})
        both = self.profile({"cpu_percent": (1, 6, 9000), CPU: (7, 6, 9000)})
        self.assertEqual(HabitRules(both).usual(START), {CPU: (7, 6)})


class TestStreaks(_Base):

    def setUp(self):
        super().setUp()
        self.habit = HabitRules(self.profile({CPU: (5, 1, 9000)}))

    def alerts(self, *checks):
        """checks: (seconds, high). Returns the seconds at which an alert was raised."""
        scaled = self.scaler.transform([[0] * len(ML_FEATURES)])
        return [at for at, high in checks
                if self.habit.check({CPU: 60.0 if high else 5.0}, scaled, ts(at))[1]]

    def test_one_alert_per_episode_and_rearm_after_three_normal_checks(self):
        high = [(5 * i, True) for i in range(8)]
        self.assertEqual(self.alerts(*high), [10])
        # A single normal check does not re-arm.
        self.assertEqual(self.alerts((40, False), (45, True), (50, True), (55, True)), [])
        self.assertEqual(self.alerts((60, False), (65, False), (70, False),
                                     (75, True), (80, True), (85, True)), [85])

    def test_load_drop_restarts_the_streak(self):
        self.assertEqual(self.alerts((0, True), (5, True), (10, False),
                                     (15, True), (20, True), (25, True)), [25])

    def test_gap_restarts_the_streak_and_60_seconds_is_not_a_gap(self):
        self.assertEqual(self.alerts((0, True), (5, True), (66, True), (71, True), (131, True)),
                         [131])

    def test_clock_step_back_restarts_the_streak(self):
        self.assertEqual(self.alerts((100, True), (105, True), (50, True), (55, True), (60, True)),
                         [60])

    def test_repeated_row_does_not_count(self):
        self.assertEqual(self.alerts((0, True), (0, True), (0, True), (5, True), (5, True),
                                     (10, True)), [10])

    def test_next_hour_restarts_the_streak_and_reminds_again(self):
        self.assertEqual(self.alerts((3590, True), (3595, True), (3600, True), (3605, True),
                                     (3610, True)), [3610])
        self.habit._last = None
        self.assertEqual(self.alerts((3580, True), (3585, True), (3590, True), (3595, True),
                                     (3600, True), (3605, True), (3610, True)), [3590, 3610])


@unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset")
class TestLocalTime(_Base):

    def set_tz(self, value):
        old = os.environ.get("TZ")

        def restore():
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

        self.addCleanup(restore)
        os.environ["TZ"] = value
        time.tzset()

    def alerts(self, slot, timestamps):
        habit = HabitRules(self.profile({CPU: (5, 1, 9000)}, slots=[slot]))
        scaled = self.scaler.transform([[0] * len(ML_FEATURES)])
        return [bool(habit.check({CPU: 60.0}, scaled, stamp)[1]) for stamp in timestamps]

    def test_utc_timestamp_maps_to_the_local_weekday_and_hour(self):
        self.set_tz("IST-5:30")
        # Sunday 20:00 UTC is Monday 01:30 in India.
        stamps = [f"2026-03-01T20:00:{s:02d}+00:00" for s in (0, 5, 10)]
        self.assertEqual(self.alerts((0, 1), stamps), [False, False, True])
        self.assertEqual(self.alerts((6, 20), stamps), [False, False, False])

    def test_repeated_autumn_dst_hour_stays_one_hour(self):
        self.set_tz("EST5EDT,M3.2.0,M11.1.0")
        # Sunday 2026-11-01: 01:59:50 EDT, 01:59:55 EDT, then 01:00:00 EST.
        stamps = ["2026-11-01T05:59:50+00:00", "2026-11-01T05:59:55+00:00",
                  "2026-11-01T06:00:00+00:00"]
        self.assertEqual(self.alerts((6, 1), stamps), [False, False, True])


class TestDaemon(_Base):

    def run_daemon(self, rows, switch, profile=None):
        """Run flag_anomaly() for one tick per row. Returns (stored, stdout)."""
        stored = []
        samples = [(pd.DataFrame([row]), None, {"timestamp": ts(5 * i)})
                   for i, row in enumerate(rows)]
        out = io.StringIO()
        with patch.object(i_forest_predict, "OS_DOCTOR_HABIT_AWARE", switch), \
             patch.object(i_forest_predict, "DB_PATH", profile or os.path.join(self.tmp, "no.db")), \
             patch.object(i_forest_predict, "get_inference_payload_predict", side_effect=samples), \
             patch.object(i_forest_predict, "write_to_alerts_table",
                          lambda data, metadata: stored.append((data, metadata))), \
             patch.object(i_forest_predict.time, "sleep",
                          side_effect=[None] * (len(rows) - 1) + [KeyboardInterrupt]), \
             contextlib.redirect_stdout(out):
            i_forest_predict.flag_anomaly(lambda: (2, 0.9))
        return stored, out.getvalue()

    def test_switch_off_stores_the_plain_forest_alert(self):
        busy = self.profile({CPU: (96.79, 5, 9000), MEM: (81.76, 5, 9000), PSI: (32.92, 5, 9000)})
        for switch in (False, "false"):
            with self.subTest(switch=switch):
                stored, out = self.run_daemon([self.hot], switch, busy)
                self.assertEqual(len(stored), 1)
                self.assertEqual(json.dumps(stored[0][0]), json.dumps(self.expected(self.hot)))
                self.assertEqual(stored[0][1], {"timestamp": ts()})
                self.assertNotIn("Habit", out)

    def test_switch_on_uses_the_sample_time_and_stores_the_rule(self):
        slot = [(START.weekday(), START.hour)]
        busy = self.profile({CPU: (96.79, 5, 9000), MEM: (81.76, 5, 9000),
                             PSI: (32.92, 5, 9000)}, slots=slot)
        self.assertEqual(self.run_daemon([self.hot], True, busy)[0], [])

        quiet = self.profile({CPU: (5, 1, 9000)}, slots=slot)
        stored, out = self.run_daemon([self.cpu60] * 3, True, quiet)
        self.assertEqual([data["rule"] for data, _ in stored], ["quiet_hour"])
        self.assertIn("Unusual load for this hour: cpu_usage_percent 60.0 (usually 5.0)", out)
        self.assertNotIn("ANOMALY detected", out)


def _data_provider():
    """dashboard.data_provider; groq (imported on the way, unused here) may be absent."""
    stubbed = False
    try:
        import groq  # noqa: F401
    except ImportError:
        if "groq" not in sys.modules:
            sys.modules["groq"] = ModuleType("groq")
            sys.modules["groq"].Groq = object
            stubbed = True
    try:
        from dashboard import data_provider
    finally:
        if stubbed:
            del sys.modules["groq"]
    return data_provider


class TestAlertPresentation(_Base):

    def alert(self, metric=CPU, rule="quiet_hour"):
        data = self.expected(self.cpu60)
        if rule:
            data["rule"] = rule
            data["unusual_for_hour"] = [{"metric": metric, "value": 45.0, "usual": 5.0, "z": 8.0}]
        return data

    def diagnose(self, data, answer=None):
        prompts = []
        with contextlib.closing(sqlite3.connect(":memory:")) as conn, \
             patch.object(llm_layer, "call_gemma",
                          lambda prompt: prompts.append(prompt) or answer), \
             contextlib.redirect_stdout(io.StringIO()):
            llm_layer.init_diagnoses_table(conn)
            llm_layer.process_alert(conn, 1, "{}", json.dumps(data))
            row = conn.execute("SELECT issue, severity, confidence, cause, suggested_action "
                               "FROM diagnoses").fetchone()
        keys = ("issue", "severity", "confidence", "cause", "suggested_action")
        return dict(zip(keys, row)), prompts

    def setUp(self):
        super().setUp()
        patcher = patch.dict(llm_layer._recent_calls, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_quiet_hour_diagnosis(self):
        note = "cpu_usage_percent is 45.0, usually about 5.0 at this hour."
        result, prompts = self.diagnose(self.alert())
        self.assertEqual(
            (result["issue"], result["severity"], result["confidence"]),
            ("Unusual load for this hour", "Medium", 60.0))
        self.assertTrue(result["cause"].startswith(note))
        self.assertIn("top or htop", result["suggested_action"])
        self.assertTrue(prompts[0].startswith(note))

    def test_unusual_metric_is_listed_first_even_if_barely_scaled(self):
        _, prompts = self.diagnose(self.alert(metric=ML_FEATURES[-1]))
        metric_lines = [line for line in prompts[0].splitlines() if line.startswith("  - ")]
        self.assertTrue(metric_lines[0].startswith(f"  - {ML_FEATURES[-1]}:"))
        self.assertEqual(len(metric_lines), llm_layer.TOP_N_METRICS)

    def test_alert_without_the_rule_is_diagnosed_as_before(self):
        result, prompts = self.diagnose(self.alert(rule=None))
        self.assertEqual((result["issue"], result["severity"]), ("High CPU utilization", "Low"))
        score = self.alert(rule=None)["anomaly_score"]
        self.assertEqual(result["confidence"], round(min(99.0, max(50.0, abs(score) * 400)), 1))
        self.assertTrue(result["cause"].startswith("No single process stood out"))
        self.assertTrue(prompts[0].startswith("ANOMALY DETECTED"))

    def test_forest_alert_mentions_the_unusual_load_but_keeps_its_severity(self):
        data = dict(self.expected(self.hot), rule="forest", unusual_for_hour=[
            {"metric": PSI, "value": 32.92, "usual": 1.0, "z": 6.4}])
        plain = self.diagnose(self.expected(self.hot))[0]
        result, prompts = self.diagnose(data)
        note = "io_psi_some_avg10 is 32.9, usually about 1.0 at this hour."
        self.assertTrue(result["cause"].startswith(note))
        self.assertTrue(prompts[0].startswith(note))
        for key in ("issue", "severity", "confidence"):
            self.assertEqual(result[key], plain[key])

    def test_cached_explanation_is_not_shared_between_metrics(self):
        answer = lambda cause: json.dumps({"cause": cause, "suggested_action": "a"})
        self.assertEqual(self.diagnose(self.alert(CPU), answer("cpu"))[0]["cause"], "cpu")
        self.assertEqual(self.diagnose(self.alert(MEM), answer("mem"))[0]["cause"], "mem")
        self.assertEqual(self.diagnose(self.alert(CPU), answer("new"))[0]["cause"], "cpu")

    def test_malformed_unusual_list_does_not_raise(self):
        for bad in (5, "x", [None, {"metric": CPU}, {"metric": CPU, "value": "?", "usual": 1}]):
            with self.subTest(bad=bad):
                result, _ = self.diagnose(dict(self.alert(), unusual_for_hour=bad))
                self.assertEqual(result["severity"], "Medium")

    def test_dashboard_risk_score(self):
        data_provider = _data_provider()
        path = os.path.join(self.tmp, "alerts.db")
        for rule, expected in (("quiet_hour", {"score": 50, "status": "ELEVATED RISK"}),
                               (None, {"score": 99, "status": "HIGH RISK"})):
            with contextlib.closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("CREATE TABLE IF NOT EXISTS alerts "
                             "(id INTEGER PRIMARY KEY, data TEXT)")
                conn.execute("INSERT INTO alerts (data) VALUES (?)",
                             (json.dumps({"anomaly_score": 0.3, "rule": rule}),))
            with patch.object(data_provider, "ALERTS_DB_PATH", path):
                self.assertEqual(data_provider.get_os_doctor_anomaly_score(), expected)


class _Ticks:
    """A stop event that ends a loop after a number of iterations."""

    def __init__(self, ticks):
        self.ticks = ticks

    def is_set(self):
        self.ticks -= 1
        return self.ticks < 0

    def wait(self, timeout):
        pass


class TestBenchmark(_Base):

    def predict(self, row, habit=None, ticks=4):
        samples = [(pd.DataFrame([row]), None, {"timestamp": ts(5 * i)}) for i in range(ticks)]
        alerts, habit_alerts, errors, stored = [], [], [], []
        with patch.object(benchmark, "get_inference_payload_predict", side_effect=samples), \
             patch.object(benchmark.alerts_db, "write_to_alerts_table",
                          lambda data, metadata, db_path: stored.append(data)), \
             contextlib.redirect_stdout(io.StringIO()):
            benchmark._predictor_loop(
                "t.db", "a.db", 2, "coding", self.model, self.scaler, 5.0, _Ticks(ticks),
                threading.Event(), alerts, threading.Lock(), errors,
                habit, habit_alerts)
        self.assertEqual(errors, [])
        return alerts, habit_alerts, stored

    def test_habit_profile_only_adds_a_second_list(self):
        alerts, habit_alerts, stored = self.predict(self.hot)
        score = self.expected(self.hot)["anomaly_score"]
        self.assertEqual([sorted(a) for a in alerts],
                         [["anomaly_score", "detectors", "iso", "timestamp",
                           "triggered_features", "workload"]] * 4)
        self.assertEqual({a["anomaly_score"] for a in alerts}, {score})
        self.assertEqual(habit_alerts, [])
        self.assertEqual(stored, [dict(self.expected(self.hot), focusos_confidence=0.85)] * 4)

        with_busy = self.predict(self.hot, self.busy())
        self.assertEqual((len(with_busy[0]), with_busy[1], with_busy[2]), (4, [], stored))

        alerts, habit_alerts, stored = self.predict(self.cpu60, self.quiet())
        self.assertEqual((alerts, stored), ([], []))
        self.assertEqual([a["rule"] for a in habit_alerts], ["quiet_hour"])
        self.assertIn(CPU, [u["metric"] for u in habit_alerts[0]["unusual_for_hour"]])

    def test_usage_profile_must_be_an_existing_file(self):
        parser = benchmark.build_parser()
        self.assertIsNone(parser.parse_args([]).usage_profile)
        with patch.object(benchmark.sys, "platform", "linux"), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            benchmark._validate_args(parser, parser.parse_args(
                ["--usage-profile", self.profile({CPU: (5, 1, 9000)})]))
            with self.assertRaises(SystemExit):
                benchmark._validate_args(parser, parser.parse_args(
                    ["--usage-profile", os.path.join(self.tmp, "none.db")]))
        self.assertIn("--usage-profile is not a file", err.getvalue())

    def test_markdown_has_the_comparison_only_when_given(self):
        windows = [{"fault": "cpu", "run": 1, "start": 100, "end": 115}]
        clean = [(200, 3800)]
        report = {"score": score_fault_windows(windows, [101, 300, 400], clean)}
        self.assertNotIn("Habit-aware", render_markdown_report(report))
        report["habit_aware"] = {"score": score_fault_windows(windows, [300], clean)}
        markdown = render_markdown_report(report)
        self.assertIn("## Habit-aware comparison (same samples)", markdown)
        self.assertIn("| Detected: CPU overload | 1/1 (100.0%) | 0/1 (0.0%) |", markdown)
        self.assertIn("| False alarms | 2 | 1 |", markdown)


if __name__ == "__main__":
    unittest.main()
