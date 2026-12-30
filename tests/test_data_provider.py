"""Unit tests for dashboard/data_provider.py. Every database and process is temporary or mocked."""

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import psutil

# data_provider imports the Groq SDK through blackbox.nl_query, and CI does not install it.
_STUB_NL_QUERY = "blackbox.nl_query" not in sys.modules
if _STUB_NL_QUERY:
    sys.modules["blackbox.nl_query"] = MagicMock()
from dashboard import data_provider as dp  # noqa: E402
if _STUB_NL_QUERY:
    del sys.modules["blackbox.nl_query"]


class TempDirTestCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.alerts_db = os.path.join(self.tmp, "alerts.db")
        self.blackbox_db = os.path.join(self.tmp, "blackbox.db")
        self.telemetry_db = os.path.join(self.tmp, "telemetry.db")
        for name, value in (("ALERTS_DB_PATH", self.alerts_db),
                            ("BLACKBOX_DB_PATH", self.blackbox_db),
                            ("DB_PATH", self.telemetry_db),
                            ("BASE_DIR", self.tmp)):
            patcher = patch.object(dp, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def execute(self, path, sql, rows=((),)):
        with contextlib.closing(sqlite3.connect(path)) as conn, conn:
            conn.executemany(sql, rows)


class TestOsDoctorDiagnoses(TempDirTestCase):

    def make_tables(self):
        self.execute(self.alerts_db,
                     "CREATE TABLE alerts (id INTEGER PRIMARY KEY, metadata TEXT, data TEXT)")
        self.execute(self.alerts_db,
                     "CREATE TABLE diagnoses (id INTEGER PRIMARY KEY, alert_id INTEGER, issue TEXT,"
                     " cause TEXT, severity TEXT, suggested_action TEXT, confidence REAL,"
                     " created_at TEXT)")

    def add(self, row_id, issue="issue", cause="cause", severity="Low", action="action",
            confidence=80.0, metadata="{}", data="{}"):
        self.execute(self.alerts_db, "INSERT INTO alerts VALUES (?, ?, ?)",
                     [(row_id, metadata, data)])
        self.execute(self.alerts_db, "INSERT INTO diagnoses VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     [(row_id, row_id, issue, cause, severity, action, confidence,
                       "2026-01-01 10:20:30")])

    def ids(self, **kwargs):
        return [d["id"] for d in dp.get_os_doctor_diagnoses(**kwargs)]

    def test_missing_database_or_table_gives_empty_list(self):
        self.assertEqual(self.ids(), [])
        self.execute(self.alerts_db, "CREATE TABLE other (x)")
        self.assertEqual(self.ids(), [])

    def test_newest_first_and_limit(self):
        self.make_tables()
        for i in (1, 2, 3):
            self.add(i)
        self.assertEqual(self.ids(), [3, 2, 1])
        self.assertEqual(self.ids(limit=2), [3, 2])

    def test_severity_filter(self):
        self.make_tables()
        self.add(1, severity="High")
        self.add(2, severity=None)
        self.add(3, severity="medium")
        for value in ("high", "HIGH"):
            self.assertEqual(self.ids(severity_filter=value), [1])
        for value in ("All", None):
            self.assertEqual(self.ids(severity_filter=value), [3, 2, 1])
        self.assertEqual(self.ids(severity_filter="Low"), [2])

    def test_search_matches_issue_cause_and_action_in_any_case(self):
        self.make_tables()
        self.add(1, issue="Memory Leak")
        self.add(2, cause="runaway CHROME tab")
        self.add(3, action="Restart the indexer")
        self.assertEqual(self.ids(search_query="memory"), [1])
        self.assertEqual(self.ids(search_query="Chrome"), [2])
        self.assertEqual(self.ids(search_query="INDEXER"), [3])
        self.assertEqual(self.ids(search_query="nothing like this"), [])

    def test_broken_or_empty_json_and_missing_confidence(self):
        self.make_tables()
        self.add(1, metadata="{broken", data="", confidence=None)
        self.add(2, metadata=json.dumps({"pid": 7}),
                 data=json.dumps({"raw": {"cpu": 90}, "scaled": {"cpu": 0.9}}))
        self.add(3, data="{broken")
        bad_data, good, broken = dp.get_os_doctor_diagnoses()
        self.assertEqual((bad_data["raw_metrics"], bad_data["scaled_metrics"]), ({}, {}))
        self.assertEqual((broken["metadata"], broken["raw_metrics"], broken["scaled_metrics"]),
                         ({}, {}, {}))
        self.assertEqual(broken["confidence"], 60.0)
        self.assertEqual((good["metadata"], good["raw_metrics"], good["scaled_metrics"]),
                         ({"pid": 7}, {"cpu": 90}, {"cpu": 0.9}))
        # SQLite timestamps are UTC and shown in local time.
        local = datetime(2026, 1, 1, 10, 20, 30, tzinfo=timezone.utc).astimezone()
        self.assertEqual(good["created_at"], local.strftime("%H:%M:%S"))


class TestZScoreSeries(TempDirTestCase):

    def fill(self, path, table, values, start=None):
        start = time.time() - len(values) if start is None else start
        self.execute(path, f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, timestamp REAL,"
                           " cpu_usage_percent REAL, memory_percent REAL)")
        self.execute(path, f"INSERT INTO {table} (timestamp, cpu_usage_percent, memory_percent)"
                           " VALUES (?, ?, ?)",
                     [(start + i, cpu, mem) for i, (cpu, mem) in enumerate(values)])

    def assert_flat_fallback(self, series):
        self.assertEqual(len(series["timestamps"]), 30)
        for key in ("z_scores", "mem_z_scores", "raw_cpu", "raw_mem"):
            self.assertEqual(series[key], [0.0] * 30)
        self.assertEqual((series["max_z"], series["cpu_baseline"], series["mem_baseline"]),
                         (0.0, 0.0, 0.0))

    def test_no_database_or_too_few_rows_gives_flat_series(self):
        self.assert_flat_fallback(dp.get_blackbox_zscore_series())
        self.fill(self.blackbox_db, "blackbox_telemetry", [(10, 20), (30, 40)])
        self.assert_flat_fallback(dp.get_blackbox_zscore_series())

    def test_known_z_scores_and_baselines(self):
        self.fill(self.blackbox_db, "blackbox_telemetry",
                  [(10, 50), (20, 51), (30, 52), (40, 53), (50, 54)])
        series = dp.get_blackbox_zscore_series()
        self.assertEqual(series["raw_cpu"], [10.0, 20.0, 30.0, 40.0, 50.0])
        self.assertEqual(series["z_scores"], [-1.26, -0.63, 0.0, 0.63, 1.26])
        self.assertEqual(series["mem_z_scores"], [-1.26, -0.63, 0.0, 0.63, 1.26])
        self.assertEqual((series["cpu_baseline"], series["mem_baseline"]), (30.0, 52.0))
        self.assertEqual(series["max_z"], 1.26)

    def test_baseline_covers_more_than_the_visible_window(self):
        self.fill(self.blackbox_db, "blackbox_telemetry", [(10, 10)] * 60 + [(30, 30)] * 60)
        series = dp.get_blackbox_zscore_series()
        self.assertEqual(series["raw_cpu"], [30.0] * 60)
        self.assertEqual((series["cpu_baseline"], series["mem_baseline"]), (20.0, 20.0))

    def test_falls_back_to_layer1_sys_without_blackbox_database(self):
        self.fill(self.telemetry_db, "layer1_sys", [(10, 50), (20, 51), (30, 52)])
        self.assertEqual(dp.get_blackbox_zscore_series()["raw_cpu"], [10.0, 20.0, 30.0])

    def test_flat_data_uses_the_minimum_std(self):
        self.fill(self.blackbox_db, "blackbox_telemetry", [(25, 40)] * 10)
        series = dp.get_blackbox_zscore_series()
        self.assertEqual(series["z_scores"], [0.0] * 10)
        self.assertEqual((series["cpu_baseline"], series["mem_baseline"]), (25.0, 40.0))

    def test_scrubbing_past_the_oldest_data_shows_the_earliest_window(self):
        self.fill(self.blackbox_db, "blackbox_telemetry", [(i, i) for i in range(100)])
        series = dp.get_blackbox_zscore_series(scrub_minutes=-30)
        self.assertEqual(series["raw_cpu"], [float(i) for i in range(60)])


class TestForensicEventChain(TempDirTestCase):

    def chain(self, result=None, scrub_minutes=0, **replay_kwargs):
        with open(self.blackbox_db, "w"):
            pass
        with patch.object(dp, "get_blackbox_conn", return_value=MagicMock()), \
                patch.object(dp, "replay", return_value=result, **replay_kwargs) as replay, \
                patch.object(dp.time, "time", return_value=10_000.0):
            events = dp.get_forensic_event_chain(scrub_minutes)
        self.replay = replay
        return events

    def test_no_database_gives_empty_list(self):
        with patch.object(dp, "get_blackbox_conn") as get_conn:
            self.assertEqual(dp.get_forensic_event_chain(), [])
        get_conn.assert_not_called()

    def test_empty_chain_or_failing_replay_gives_empty_list(self):
        self.assertEqual(self.chain({"chain": []}), [])
        self.assertEqual(self.chain(side_effect=RuntimeError("boom")), [])

    def test_chain_and_events_keys_severity_and_defaults(self):
        high = {"severity": "high", "type": "cpu", "time": "10:00", "detail": "CPU spike"}
        for key in ("chain", "events"):
            first, second = self.chain({key: [high, {}]})
            self.assertEqual(first, {"time": "10:00", "level": "CRIT", "color": "#ef4444",
                                     "type": "cpu", "msg": "CPU spike", "severity": "high"})
            self.assertEqual(second, {"time": "??:??", "level": "EVENT", "color": "#03ef55",
                                      "type": "incident", "msg": "Anomaly event detected",
                                      "severity": "medium"})

    def test_scrub_minutes_shifts_the_crash_time(self):
        self.chain({"chain": []}, scrub_minutes=-5)
        self.assertEqual(self.replay.call_args.kwargs,
                         {"crash_time": 9_700.0, "window_minutes": 30})


class TestStopDaemonProcess(TempDirTestCase):

    def setUp(self):
        super().setUp()
        self.procs, self.alive = [], []
        self.which = self.patch(dp.shutil, "which", return_value="/bin/systemctl")
        self.run_cmd = self.patch(dp.subprocess, "run", return_value=MagicMock(returncode=3))
        self.patch(dp.psutil, "process_iter", side_effect=lambda *a, **k: iter(self.procs))
        self.patch(dp.psutil, "wait_procs", side_effect=lambda procs, timeout: ([], self.alive))

    def patch(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def daemon(self, pid=-1, name="cognios-daemon", cmdline=()):
        proc = MagicMock(pid=pid, info={"name": name, "cmdline": list(cmdline)})
        self.procs.append(proc)
        return proc

    def test_active_service_is_stopped(self):
        self.run_cmd.return_value = MagicMock(returncode=0)
        self.assertEqual(dp.stop_daemon_process(),
                         (True, "Daemon stopped the cognios systemd service."))
        self.assertEqual([call.args[0][2] for call in self.run_cmd.call_args_list],
                         ["is-active", "stop"])

    def test_inactive_service_or_no_systemctl_signals_the_process(self):
        for which in ("/bin/systemctl", None):
            self.which.return_value = which
            self.procs.clear()
            self.run_cmd.reset_mock()
            proc = self.daemon()
            self.assertEqual(dp.stop_daemon_process(),
                             (True, "Daemon terminated 1 daemon process(es)."))
            proc.terminate.assert_called_once()
            proc.kill.assert_not_called()
            # An inactive service is only queried, never stopped.
            self.assertEqual([call.args[0][2] for call in self.run_cmd.call_args_list],
                             ["is-active"] if which else [])

    def test_only_daemon_processes_are_signalled(self):
        script = self.daemon(name="python", cmdline=["python", "cognios_as_daemon.py"])
        other = self.daemon(name="python", cmdline=["python", "main.py"])
        itself = self.daemon(pid=os.getpid())
        self.assertEqual(dp.stop_daemon_process()[1], "Daemon terminated 1 daemon process(es).")
        script.terminate.assert_called_once()
        other.terminate.assert_not_called()
        itself.terminate.assert_not_called()

    def test_systemctl_timeout_still_signals_the_process(self):
        self.run_cmd.side_effect = subprocess.TimeoutExpired("systemctl", 5)
        proc = self.daemon()
        self.assertTrue(dp.stop_daemon_process()[0])
        proc.terminate.assert_called_once()

    def test_process_ignoring_sigterm_is_killed_and_pid_file_removed(self):
        proc = self.daemon()
        self.alive = [proc]
        pid_file = os.path.join(self.tmp, ".cognios_daemon.pid")
        with open(pid_file, "w"):
            pass
        message = dp.stop_daemon_process(timeout=7)[1]
        self.assertEqual(dp.psutil.wait_procs.call_args.kwargs, {"timeout": 7})
        proc.kill.assert_called_once()
        self.assertIn("force-killed 1 that ignored SIGTERM", message)
        self.assertFalse(os.path.exists(pid_file))

    def test_gone_or_access_denied_processes_are_skipped(self):
        gone, denied = self.daemon(), self.daemon()
        gone.terminate.side_effect = psutil.NoSuchProcess(1)
        denied.kill.side_effect = psutil.AccessDenied(2)
        self.alive = [denied]
        self.assertTrue(dp.stop_daemon_process()[0])
        denied.terminate.assert_called_once()

    def test_nothing_running(self):
        self.assertEqual(dp.stop_daemon_process(), (True, "Daemon was not running."))


if __name__ == "__main__":
    unittest.main()
