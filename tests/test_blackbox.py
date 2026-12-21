"""Unit tests for the BlackBox recorder, heartbeat crash detection and replay."""

import os
import random
import tempfile
import time
import unittest
from unittest.mock import patch

import config
from blackbox import heartbeat, recorder
from blackbox.replay import _build_events


class BlackBoxTestCase(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = recorder.get_blackbox_conn(os.path.join(self._tmp.name, "bb.db"))
        recorder.create_blackbox_table(self.conn)
        heartbeat.create_heartbeat_table(self.conn)

    def tearDown(self):
        self.conn.close()
        self._tmp.cleanup()


class TestRecorder(BlackBoxTestCase):

    def test_write_and_read_window(self):
        now = time.time()
        recorder.write_telemetry(self.conn, {"timestamp": now, "cpu_usage_percent": 12.5, "memory_percent": 40.0})
        rows = recorder.get_window_rows(self.conn, now - 1, now + 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cpu_usage_percent"], 12.5)

    def test_non_numeric_timestamp_is_replaced(self):
        recorder.write_telemetry(self.conn, {"timestamp": "2026-01-01T00:00:00Z", "cpu_usage_percent": 1.0})
        rows = recorder.get_window_rows(self.conn, time.time() - 5, time.time() + 5)
        self.assertEqual(len(rows), 1)

    def test_prune_drops_rows_older_than_window(self):
        now = time.time()
        old = now - config.BLACKBOX_WINDOW_SEC - 60
        self.conn.execute("INSERT INTO blackbox_telemetry (timestamp, cpu_usage_percent) VALUES (?, 1)", (old,))
        self.conn.execute("INSERT INTO blackbox_telemetry (timestamp, cpu_usage_percent) VALUES (?, 2)", (now,))
        heartbeat.update_heartbeat(self.conn)
        with patch.object(recorder, "_last_prune_time", 0.0):
            recorder.prune_old_records(self.conn)
        remaining = [r[0] for r in self.conn.execute("SELECT cpu_usage_percent FROM blackbox_telemetry")]
        self.assertEqual(remaining, [2])

    def test_db_path_is_absolute(self):
        self.assertTrue(os.path.isabs(config.BLACKBOX_DB_PATH))


class TestHeartbeat(BlackBoxTestCase):

    def _set_beat(self, last_beat, graceful):
        self.conn.execute(
            "UPDATE blackbox_heartbeat SET last_beat = ?, graceful_shutdown = ? WHERE id = 1",
            (last_beat, graceful),
        )
        self.conn.commit()

    def test_graceful_shutdown_is_not_a_crash(self):
        heartbeat.mark_graceful_shutdown(self.conn)
        self._set_beat(time.time() - 3600, 1)
        crashed, gap = heartbeat.check_crash_on_startup(self.conn)
        self.assertFalse(crashed)
        self.assertGreater(gap, 3000)

    def test_stale_heartbeat_without_graceful_flag_is_a_crash(self):
        self._set_beat(time.time() - config.BLACKBOX_CRASH_GAP_SEC - 10, 0)
        crashed, _ = heartbeat.check_crash_on_startup(self.conn)
        self.assertTrue(crashed)

    def test_recent_heartbeat_is_not_a_crash(self):
        self._set_beat(time.time() - 1, 0)
        crashed, _ = heartbeat.check_crash_on_startup(self.conn)
        self.assertFalse(crashed)

    def test_startup_check_clears_graceful_flag(self):
        self._set_beat(time.time(), 1)
        heartbeat.check_crash_on_startup(self.conn)
        flag = self.conn.execute("SELECT graceful_shutdown FROM blackbox_heartbeat").fetchone()[0]
        self.assertEqual(flag, 0)

    def test_journal_classification(self):
        class Result:
            def __init__(self, stdout, returncode=0):
                self.stdout, self.returncode = stdout, returncode

        cases = [
            ("systemd-shutdown: Powering off. Reached target power-off", False),
            ("kernel: Out of memory: Killed process 1234", True),
            ("", True),
        ]
        for output, expected in cases:
            with patch("blackbox.heartbeat.subprocess.run", return_value=Result(output, 0 if output else 1)):
                self.assertEqual(heartbeat.detect_crash_via_systemd(), expected, output)


class TestFullCrashCheck(BlackBoxTestCase):

    def _set_beat(self, last_beat, graceful):
        self.conn.execute(
            "UPDATE blackbox_heartbeat SET last_beat = ?, graceful_shutdown = ? WHERE id = 1",
            (last_beat, graceful),
        )
        self.conn.commit()

    def test_fresh_db_does_not_consult_journal(self):
        with patch("blackbox.heartbeat.detect_crash_via_systemd", return_value=True) as journal:
            result = heartbeat.full_crash_check(self.conn)
        self.assertFalse(result["any_crash"])
        journal.assert_not_called()

    def test_clean_stop_in_previous_boot_is_not_a_crash(self):
        self._set_beat(time.time() - 7200, 1)
        with patch("blackbox.heartbeat._boot_time", return_value=time.time() - 600), \
             patch("blackbox.heartbeat.detect_crash_via_systemd", return_value=True) as journal:
            result = heartbeat.full_crash_check(self.conn)
        self.assertFalse(result["any_crash"])
        journal.assert_not_called()

    def test_running_when_previous_boot_crashed(self):
        self._set_beat(time.time() - 7200, 0)
        with patch("blackbox.heartbeat._boot_time", return_value=time.time() - 600), \
             patch("blackbox.heartbeat.detect_crash_via_systemd", return_value=True):
            result = heartbeat.full_crash_check(self.conn)
        self.assertTrue(result["systemd_crash"])
        self.assertTrue(result["any_crash"])


class TestReplay(unittest.TestCase):

    def test_detects_cpu_spike_against_baseline(self):
        start = time.time() - 100
        rows = [{"timestamp": start + i, "cpu_usage_percent": 10.0 + (i % 2), "memory_percent": 40.0,
                 "total_processes": 300} for i in range(60)]
        rows[50]["cpu_usage_percent"] = 95.0
        events = _build_events(rows)
        spikes = [e for e in events if e["type"] == "cpu_spike"]
        self.assertEqual(len(spikes), 1)
        self.assertEqual(spikes[0]["severity"], "high")

    def test_too_few_rows_yields_no_events(self):
        self.assertEqual(_build_events([{"timestamp": 1, "cpu_usage_percent": 99}] * 5), [])

    def _rows(self, cpu=lambda i: 10.0, memory=lambda i: 50.0, count=600):
        rng = random.Random(1)
        return [{"timestamp": 1_700_000_000 + i, "cpu_usage_percent": cpu(i) + rng.gauss(0, 1.5),
                 "memory_percent": memory(i) + rng.gauss(0, 0.2), "total_processes": 300}
                for i in range(count)]

    def test_long_busy_period_is_one_incident(self):
        events = _build_events(self._rows(cpu=lambda i: 60.0 if 200 <= i < 500 else 10.0))
        self.assertEqual([e["type"] for e in events], ["cpu_spike"])
        self.assertEqual(events[0]["timestamp"], 1_700_000_200)
        self.assertEqual(events[0]["duration_sec"], 299)
        self.assertAlmostEqual(events[0]["peak"], 60, delta=6)

    def test_short_dip_does_not_split_an_incident(self):
        rows = self._rows(cpu=lambda i: 60.0 if 200 <= i < 500 and not 300 <= i < 310 else 10.0)
        self.assertEqual(len(_build_events(rows)), 1)

    def test_steady_noise_is_not_an_incident(self):
        self.assertEqual(_build_events(self._rows()), [])

    def test_small_memory_change_is_not_an_incident(self):
        rows = self._rows(memory=lambda i: 51.0 if i >= 200 else 50.0)
        self.assertEqual(_build_events(rows), [])

    def test_busy_start_does_not_hide_later_load(self):
        rows = self._rows(cpu=lambda i: 60.0 if i < 150 or i > 400 else 10.0)
        events = _build_events(rows)
        self.assertEqual([e["timestamp"] - 1_700_000_000 for e in events], [0, 401])

    def test_brief_moderate_rise_is_ignored(self):
        rows = self._rows(cpu=lambda i: 35.0 if 200 <= i < 205 else 10.0)
        self.assertEqual(_build_events(rows), [])

    def test_persistent_zombies_are_one_incident(self):
        rows = self._rows()
        for row in rows[100:400]:
            row["zombie_processes"] = 8
        self.assertEqual([e["type"] for e in _build_events(rows)], ["zombie_buildup"])


if __name__ == "__main__":
    unittest.main()
