"""Unit tests for the OS Doctor accuracy benchmark scoring and safety helpers."""

import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from os_doctor import alerts_db
from os_doctor import benchmark
from os_doctor.benchmark import parse_faults
from os_doctor.benchmark_scoring import render_markdown_report, score_fault_windows


class TestScoreFaultWindows(unittest.TestCase):

    def test_detects_fault_from_first_alert_in_window(self):
        windows = [{"fault": "cpu", "run": 1, "start": 100.0, "end": 110.0}]
        alerts = [105.0, 101.5]
        score = score_fault_windows(windows, alerts, [(0.0, 99.0), (120.0, 180.0)], grace_seconds=10.0)

        self.assertEqual(score["overall"]["fault_runs"], 1)
        self.assertEqual(score["overall"]["detected"], 1)
        self.assertEqual(score["overall"]["detection_rate"], 1.0)
        self.assertAlmostEqual(score["overall"]["mean_time_to_detect_sec"], 1.5)
        self.assertAlmostEqual(score["overall"]["median_time_to_detect_sec"], 1.5)
        self.assertEqual(score["per_fault"]["cpu"]["runs"], 1)
        self.assertEqual(score["per_fault"]["cpu"]["detected"], 1)
        self.assertEqual(score["per_fault"]["cpu"]["times_to_detect_sec"], [1.5])
        self.assertEqual(score["windows"][0]["alerts_in_window"], 2)
        self.assertEqual(score["false_alarms"]["false_alarms"], 0)
        self.assertAlmostEqual(score["false_alarms"]["clean_seconds"], 159.0)
        self.assertEqual(score["false_alarms"]["false_alarms_per_hour"], 0.0)

    def test_alert_in_grace_period_is_detection_not_false_alarm(self):
        windows = [{"fault": "memory", "start": 100.0, "end": 110.0}]
        # The clean interval starts inside the grace period on purpose: the alert
        # in the grace period must still be assigned to the fault.
        score = score_fault_windows(windows, [119.5, 120.5], [(115.0, 200.0)], grace_seconds=10.0)

        self.assertTrue(score["windows"][0]["detected"])
        self.assertAlmostEqual(score["windows"][0]["time_to_detect_sec"], 19.5)
        self.assertEqual(score["windows"][0]["alerts_in_window"], 1)
        self.assertEqual(score["false_alarms"]["false_alarms"], 1)
        self.assertAlmostEqual(score["false_alarms"]["clean_seconds"], 85.0)
        self.assertEqual(score["false_alarms"]["clean_hours"], 0.023611)
        self.assertEqual(score["false_alarms"]["unclassified_alerts"], 0)

    def test_missed_fault_has_no_detection_or_latency(self):
        windows = [{"fault": "disk_io", "start": 100.0, "end": 110.0}]
        score = score_fault_windows(windows, [], [(0.0, 60.0)], grace_seconds=10.0)

        self.assertEqual(score["overall"]["detected"], 0)
        self.assertEqual(score["overall"]["detection_rate"], 0.0)
        self.assertIsNone(score["overall"]["mean_time_to_detect_sec"])
        self.assertIsNone(score["overall"]["median_time_to_detect_sec"])
        self.assertEqual(score["per_fault"]["disk_io"]["detected"], 0)
        self.assertEqual(score["per_fault"]["disk_io"]["times_to_detect_sec"], [])
        self.assertFalse(score["windows"][0]["detected"])
        self.assertIsNone(score["windows"][0]["time_to_detect_sec"])
        self.assertEqual(score["windows"][0]["alerts_in_window"], 0)

    def test_alert_before_fault_in_clean_period_is_false_alarm(self):
        windows = [{"fault": "processes", "start": 100.0, "end": 110.0}]
        score = score_fault_windows(windows, [95.0], [(0.0, 99.0)], grace_seconds=10.0)

        self.assertFalse(score["windows"][0]["detected"])
        self.assertEqual(score["false_alarms"]["false_alarms"], 1)
        self.assertEqual(score["false_alarms"]["false_alarms_per_hour"], 36.364)

    def test_multiple_alerts_in_one_window_count_one_detection(self):
        windows = [{"fault": "cpu", "start": 100.0, "end": 110.0}]
        score = score_fault_windows(windows, [102.0, 104.0, 106.0], [], grace_seconds=10.0)

        self.assertEqual(score["overall"]["detected"], 1)
        self.assertEqual(score["windows"][0]["alerts_in_window"], 3)
        self.assertAlmostEqual(score["windows"][0]["time_to_detect_sec"], 2.0)

    def test_detection_boundaries_are_inclusive(self):
        windows = [{"fault": "cpu", "start": 100.0, "end": 110.0}]
        at_start = score_fault_windows(windows, [100.0], [], grace_seconds=10.0)
        at_grace_end = score_fault_windows(windows, [120.0], [], grace_seconds=10.0)
        after_grace = score_fault_windows(windows, [120.001], [(115.0, 200.0)], grace_seconds=10.0)

        self.assertTrue(at_start["windows"][0]["detected"])
        self.assertEqual(at_start["windows"][0]["time_to_detect_sec"], 0.0)
        self.assertTrue(at_grace_end["windows"][0]["detected"])
        self.assertEqual(at_grace_end["windows"][0]["time_to_detect_sec"], 20.0)
        self.assertFalse(after_grace["windows"][0]["detected"])
        self.assertEqual(after_grace["false_alarms"]["false_alarms"], 1)

    def test_false_alarm_rate_uses_total_clean_time(self):
        windows = [{"fault": "cpu", "start": 6000.0, "end": 6010.0}]
        clean_intervals = [(0.0, 1800.0), (3600.0, 5400.0)]  # 3600 s = 1 hour
        alerts = [100.0, 200.0, 3700.0, 6005.0]

        score = score_fault_windows(windows, alerts, clean_intervals, grace_seconds=10.0)

        self.assertTrue(score["windows"][0]["detected"])
        self.assertEqual(score["false_alarms"]["false_alarms"], 3)
        self.assertAlmostEqual(score["false_alarms"]["clean_seconds"], 3600.0)
        self.assertEqual(score["false_alarms"]["clean_hours"], 1.0)
        self.assertEqual(score["false_alarms"]["false_alarms_per_hour"], 3.0)

    def test_zero_clean_time_has_no_rate(self):
        windows = [{"fault": "cpu", "start": 100.0, "end": 110.0}]
        score = score_fault_windows(windows, [5.0], [], grace_seconds=10.0)

        self.assertEqual(score["false_alarms"]["false_alarms"], 0)
        self.assertEqual(score["false_alarms"]["clean_seconds"], 0.0)
        self.assertIsNone(score["false_alarms"]["false_alarms_per_hour"])
        self.assertEqual(score["false_alarms"]["unclassified_alerts"], 1)

    def test_per_fault_aggregation_and_overall_stats(self):
        windows = [
            {"fault": "cpu", "run": 1, "start": 100.0, "end": 110.0},
            {"fault": "cpu", "run": 2, "start": 200.0, "end": 210.0},
            {"fault": "cpu", "run": 3, "start": 300.0, "end": 310.0},
            {"fault": "memory", "run": 1, "start": 400.0, "end": 410.0},
        ]
        alerts = [102.0, 206.0, 403.0]  # cpu run 3 is missed

        score = score_fault_windows(windows, alerts, [], grace_seconds=10.0)
        cpu = score["per_fault"]["cpu"]
        memory = score["per_fault"]["memory"]

        self.assertEqual(cpu["runs"], 3)
        self.assertEqual(cpu["detected"], 2)
        self.assertAlmostEqual(cpu["detection_rate"], 0.6667)
        self.assertEqual(cpu["times_to_detect_sec"], [2.0, 6.0])
        self.assertAlmostEqual(cpu["mean_time_to_detect_sec"], 4.0)
        self.assertAlmostEqual(cpu["median_time_to_detect_sec"], 4.0)
        self.assertEqual(memory["runs"], 1)
        self.assertEqual(memory["detection_rate"], 1.0)
        self.assertAlmostEqual(memory["mean_time_to_detect_sec"], 3.0)
        self.assertEqual(score["overall"]["fault_runs"], 4)
        self.assertEqual(score["overall"]["detected"], 3)
        self.assertAlmostEqual(score["overall"]["detection_rate"], 0.75)
        self.assertAlmostEqual(score["overall"]["mean_time_to_detect_sec"], 3.667)
        self.assertAlmostEqual(score["overall"]["median_time_to_detect_sec"], 3.0)

    def test_grace_zero_still_counts_alert_at_fault_end(self):
        windows = [{"fault": "cpu", "start": 100.0, "end": 110.0}]
        score = score_fault_windows(windows, [110.0], [], grace_seconds=0.0)
        self.assertTrue(score["windows"][0]["detected"])


class TestMarkdownReport(unittest.TestCase):

    def test_markdown_report_has_tables_and_key_results(self):
        windows = [{"fault": "cpu", "run": 1, "start": 100.0, "end": 110.0}]
        score = score_fault_windows(windows, [102.0], [(0.0, 1800.0)], grace_seconds=10.0)
        report = {
            "generated_at": "2026-01-01T00:00:00+00:00",
            "machine": {
                "system": "Linux",
                "release": "6.8.0",
                "machine": "x86_64",
                "cpu_count": 8,
                "total_memory_mb": 8192.0,
            },
            "baseline": {"workload": "coding", "workload_id": 2},
            "config": {
                "faults": ["cpu"],
                "runs": 1,
                "fault_duration_sec": 10.0,
                "clean_duration_sec": 20.0,
                "baseline_clean_sec": 20.0,
                "grace_seconds": 10.0,
                "predict_interval_sec": 5.0,
                "cpu_workers": 8,
                "max_memory_mb": 256.0,
                "effective_max_memory_mb": 256.0,
                "memory_rate_mb_s": 16.0,
                "max_disk_mb": 128.0,
                "effective_max_disk_mb": 128.0,
                "disk_rate_mb_s": 64.0,
                "max_total_seconds": 900.0,
            },
            "timing": {"warmup_sec": 120.0, "total_sec": 160.0, "stopped_early": False},
            "score": score,
        }
        markdown = render_markdown_report(report)

        self.assertIn("# OS Doctor Accuracy Benchmark Report", markdown)
        self.assertIn("Linux 6.8.0", markdown)
        self.assertIn("coding (workload id 2)", markdown)
        self.assertIn("## Summary", markdown)
        report["detector_overhead"] = benchmark.DetectorProfiler().summary(1.0)
        with tempfile.TemporaryDirectory() as directory:
            json_file, md_file = benchmark._write_reports(report, directory)
            self.assertIn('"detector_overhead"', json_file.read_text(encoding="utf-8"))
            self.assertIn("## Detector overhead", md_file.read_text(encoding="utf-8"))
        self.assertIn("100.0%", markdown)
        self.assertIn("CPU overload", markdown)
        self.assertIn("## Results by fault", markdown)
        self.assertIn("## Safety limits and configuration", markdown)
        self.assertIn("False alarms per hour", markdown)
        self.assertIn("temporary directory", markdown)

    def test_markdown_handles_missed_fault_and_no_clean_time(self):
        windows = [{"fault": "memory", "run": 1, "start": 100.0, "end": 110.0}]
        score = score_fault_windows(windows, [], [], grace_seconds=10.0)
        report = {
            "generated_at": "2026-01-01T00:00:00+00:00",
            "machine": {},
            "baseline": {"workload": "coding", "workload_id": 2},
            "config": {"faults": ["memory"], "runs": 1},
            "timing": {"stopped_early": True, "stop_reason": "time limit"},
            "score": score,
        }
        markdown = render_markdown_report(report)
        self.assertIn("0.0%", markdown)
        self.assertIn("missed", markdown)
        self.assertIn("Stop reason: time limit", markdown)
        self.assertIn("n/a", markdown)


class TestDetectorProfiler(unittest.TestCase):
    def test_predictor_records_one_step_per_score_and_prediction(self):
        from threading import Event, Lock

        profiler = benchmark.DetectorProfiler()
        stop = Event()
        ready = Event()
        errors = []
        frame = benchmark.pd.DataFrame([{key: 1 for key in benchmark.ML_FEATURES}])

        def predict(values):
            stop.set()
            return [1]

        model = SimpleNamespace(decision_function=lambda values: [0.5], predict=predict)
        scaler = SimpleNamespace(transform=lambda values: values)
        with patch.object(benchmark, "get_inference_payload_predict", return_value=(frame, None, {})):
            with patch.object(stop, "wait", side_effect=lambda timeout: stop.set()):
                benchmark._predictor_loop(
                    None, None, 0, "test", model, scaler, 1, stop, ready, [], Lock(), errors, profiler
                )
        self.assertEqual(errors, [])
        self.assertTrue(ready.is_set())
        self.assertEqual(profiler.summary(1.0)["predictions"], 1)

    def test_empty_and_failed_inference(self):
        profiler = benchmark.DetectorProfiler()
        def predict():
            raise ValueError("failed prediction")

        with self.assertRaises(ValueError):
            with profiler.measure():
                predict()
        self.assertEqual(profiler.summary(1.0)["predictions"], 0)
        self.assertIn("No completed", benchmark.format_overhead(profiler.summary(1.0)))

    def test_overhead_statistics(self):
        profiler = benchmark.DetectorProfiler()
        with (
            patch.object(benchmark.time, "perf_counter_ns", side_effect=[0, 1000000, 9000000, 12000000]),
            patch.object(benchmark.time, "thread_time_ns", side_effect=[0, 500000, 800000, 1300000]),
            patch.object(profiler.process, "memory_info", side_effect=[
                SimpleNamespace(rss=8 * benchmark.MB), SimpleNamespace(rss=6 * benchmark.MB)
            ]),
        ):
            with profiler.measure():
                pass
            self.assertEqual(profiler.summary(1.0)["p95_ms"], 1)
            with profiler.measure():
                pass
        stats = profiler.summary(1.0)
        self.assertEqual(stats["mean_ms"], 2)
        self.assertAlmostEqual(stats["p95_ms"], 2.9)
        # 1 ms of CPU across a one-second run, including idle time.
        self.assertAlmostEqual(stats["thread_cpu_percent"], 0.1)
        self.assertAlmostEqual(profiler.summary(2.0)["thread_cpu_percent"], 0.05)
        self.assertIsNone(profiler.summary(0)["thread_cpu_percent"])
        self.assertEqual(stats["peak_sampled_rss_mb"], 8)
        self.assertIn("p95 2.900 ms", benchmark.format_overhead(stats))


class TestBenchmarkHelpers(unittest.TestCase):

    def test_parse_faults_supports_all_and_deduplicates(self):
        self.assertEqual(parse_faults("all"), list(benchmark.FAULT_ORDER))
        self.assertEqual(parse_faults("cpu, memory, cpu"), ["cpu", "memory"])
        with self.assertRaises(ValueError):
            parse_faults("cpu,banana")
        with self.assertRaises(ValueError):
            parse_faults(" , ")

    def test_compute_limits_clamps_memory_and_disk_to_safe_caps(self):
        args = SimpleNamespace(
            cpu_workers=None,
            max_memory_mb=256.0,
            max_disk_mb=128.0,
            fault_list=["memory", "disk_io"],
        )
        fake_vm = SimpleNamespace(available=512 * benchmark.MB)
        fake_disk = SimpleNamespace(free=1000 * benchmark.MB)
        with patch("os_doctor.benchmark.os.cpu_count", return_value=4), \
             patch("os_doctor.benchmark.psutil.virtual_memory", return_value=fake_vm), \
             patch("os_doctor.benchmark.shutil.disk_usage", return_value=fake_disk):
            limits = benchmark._compute_limits(args, "/tmp")
        self.assertEqual(limits["cpu_workers"], 4)
        self.assertEqual(limits["effective_max_memory_mb"], 128.0)  # 25% of 512 MB
        self.assertEqual(limits["effective_max_disk_mb"], 100.0)  # 10% of 1000 MB

    def test_compute_limits_rejects_unsafe_memory(self):
        args = SimpleNamespace(
            cpu_workers=1,
            max_memory_mb=256.0,
            max_disk_mb=128.0,
            fault_list=["memory"],
        )
        fake_vm = SimpleNamespace(available=100 * benchmark.MB)
        with patch("os_doctor.benchmark.psutil.virtual_memory", return_value=fake_vm):
            with self.assertRaises(ValueError):
                benchmark._compute_limits(args, "/tmp")

    def test_compute_limits_rejects_unsafe_disk(self):
        args = SimpleNamespace(
            cpu_workers=1,
            max_memory_mb=256.0,
            max_disk_mb=128.0,
            fault_list=["disk_io"],
        )
        fake_vm = SimpleNamespace(available=4096 * benchmark.MB)
        fake_disk = SimpleNamespace(free=70 * benchmark.MB)
        with patch("os_doctor.benchmark.psutil.virtual_memory", return_value=fake_vm), \
             patch("os_doctor.benchmark.shutil.disk_usage", return_value=fake_disk):
            with self.assertRaises(ValueError):
                benchmark._compute_limits(args, "/tmp")

    def test_temp_paths_are_isolated_and_alerts_use_given_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "bench")
            os.makedirs(root)
            default_alerts = os.path.join(tmp, "user_alerts.db")
            temp_alerts = os.path.join(root, "alerts.db")
            with patch.object(alerts_db, "ALERTS_DB_PATH", default_alerts):
                alerts_db.write_to_alerts_table(
                    {"raw": {"a": 1.0}, "scaled": {"a": 2.0}},
                    {"cpu_1_name": "worker"},
                    db_path=temp_alerts,
                )
            self.assertTrue(os.path.exists(temp_alerts))
            self.assertFalse(os.path.exists(default_alerts))
            row = sqlite3.connect(temp_alerts).execute(
                "SELECT metadata, data FROM alerts"
            ).fetchone()
            self.assertIn("worker", row[0])
            self.assertIn("scaled", row[1])


if __name__ == "__main__":
    unittest.main()
