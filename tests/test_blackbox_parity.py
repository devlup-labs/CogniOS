"""
Isolated parity and regression test suite for BlackBox:
  - `blackbox/recorder.py` (WAL mode, 19-metric persistence, inclusive window fetch,
    rolling 30-minute pruning, and offline heartbeat anchor protection)
  - `blackbox/replay.py` (1e-6 baseline Z-score & polyfit slope parity, all 7 anomaly
    event types, 30s chain deduplication, 25-event severity truncation, `replay()`,
    and `build_llm_context()`)
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
import unittest

import numpy as np

import config
from blackbox import heartbeat, recorder, replay


def _snapshot_file(path: str) -> tuple[bool, int | None, str | None]:
    abs_path = path if os.path.isabs(path) else os.path.join(config.BASE_DIR, path)
    if not os.path.exists(abs_path):
        return (False, None, None)
    digest = hashlib.sha256()
    with open(abs_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return (True, os.path.getsize(abs_path), digest.hexdigest())


def _make_metric_row(ts: float, **overrides) -> dict:
    base = {
        "timestamp": float(ts),
        "cpu_usage_percent": 18.0,
        "cpu_ctx_switches": 1400.0,
        "cpu_busy_time": 120.0,
        "cpu_iowait_time": 0.4,
        "memory_percent": 42.0,
        "memory_used": 4_294_967_296,
        "swap_percent": 5.0,
        "disk_read": 1.2,
        "disk_write": 0.8,
        "net_rate_mb_s": 0.25,
        "net_bytes_sent": 100_000,
        "net_bytes_received": 250_000,
        "total_processes": 240,
        "running_processes": 2,
        "zombie_processes": 0,
        "load_avg1": 0.65,
        "load_avg5": 0.55,
        "avg_temp": 51.0,
    }
    base.update(overrides)
    return base


class TestBlackBoxParity(unittest.TestCase):
    """Isolated 1e-6 parity tests for BlackBox recorder and crash replay engine."""

    def setUp(self):
        self._orig_last_prune = recorder._last_prune_time
        recorder._last_prune_time = 0.0
        self._live_bb_snapshot = _snapshot_file(config.BLACKBOX_DB_PATH)

    def tearDown(self):
        recorder._last_prune_time = self._orig_last_prune
        self.assertEqual(
            self._live_bb_snapshot,
            _snapshot_file(config.BLACKBOX_DB_PATH),
            "Live blackbox.db was modified during test!",
        )

    def test_01_recorder_wal_persistence_window_and_offline_heartbeat_prune(self):
        """Recorder persists all 19 keys in WAL mode and preserves pre-crash window across offline gaps."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bb_db = os.path.join(tmpdir, "blackbox_test.db")
            conn = recorder.get_blackbox_conn(bb_db)
            try:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")

                recorder.create_blackbox_table(conn)
                heartbeat.create_heartbeat_table(conn)

                t0 = time.time()
                # Old record outside 1800s window, plus 5 records inside window
                sample_old = _make_metric_row(t0 - 2400.0, cpu_usage_percent=11.25)
                in_window = [
                    _make_metric_row(t0 - 600.0 + idx * 60.0, cpu_usage_percent=20.0 + idx * 1.125)
                    for idx in range(5)
                ]

                recorder._last_prune_time = t0 + 10_000.0  # suppress auto-prune during seeding
                recorder.write_telemetry(conn, sample_old)
                for row in in_window:
                    recorder.write_telemetry(conn, row)

                fetched = recorder.get_window_rows(conn, t0 - 600.0, t0 - 360.0)
                self.assertEqual(len(fetched), 5)
                for src, got in zip(in_window, fetched):
                    for key in recorder.BLACKBOX_METRICS_KEYS:
                        if isinstance(src[key], float):
                            self.assertAlmostEqual(float(got[key]), float(src[key]), delta=1e-6)
                        else:
                            self.assertEqual(got[key], src[key])

                # Simulate crash at t0 followed by a 3-hour offline gap before restart at t0 + 10800:
                # heartbeat last_beat is anchored at t0, so pruning at now=t0+10800 must delete sample_old
                # (< t0 - 1800) while keeping all 5 pre-crash rows in [t0 - 600, t0 - 360]!
                conn.execute(
                    "INSERT OR REPLACE INTO blackbox_heartbeat (id, last_beat, graceful_shutdown) VALUES (1, ?, 0)",
                    (t0,),
                )
                conn.commit()
                recorder._last_prune_time = 0.0
                recorder._prune_old_records(conn, now=t0 + 10_800.0)
                conn.commit()

                surviving = recorder.get_window_rows(conn, t0 - 3000.0, t0 + 10_800.0)
                self.assertEqual(len(surviving), 5)
                self.assertAlmostEqual(surviving[0]["timestamp"], t0 - 600.0, delta=1e-6)
            finally:
                conn.close()

    def test_02_replay_event_detection_zscore_and_slope_parity_1e6(self):
        """_build_events matches analytical NumPy Z-scores & OLS slope within 1e-6 across all 7 event types."""
        # Fewer than 10 rows returns empty list
        self.assertEqual(replay._build_events([_make_metric_row(1000.0 + i) for i in range(9)]), [])

        t_base = 1_700_010_000.0
        rows = []
        # 180 rows at 1s cadence -> baseline window is first max(10, 180 // 5) = 36 rows
        for i in range(180):
            mem_val = 40.0 + (0.05 if i % 2 == 0 else -0.05)
            cpu_val = 15.0 + (0.2 if i % 2 == 0 else -0.2)
            disk_val = 1.0 + (0.05 if i % 2 == 0 else -0.05)
            swap_val = 4.0 + (0.1 if i % 2 == 0 else -0.1)
            proc_cnt = 220
            zombies = 0

            if 50 <= i <= 85:
                cpu_val = 92.0  # cpu_spike (sustained >= 30s)
            if 65 <= i <= 100:
                proc_cnt = 265  # process_explosion (> +30 jump, sustained)
            if 80 <= i <= 115:
                zombies = 14    # zombie_buildup (> BLACKBOX_ZOMBIE_LIMIT=10, sustained)
            if 95 <= i <= 130:
                disk_val = 85.0 # io_storm (Z > 2.8, sustained)
            if 110 <= i <= 145:
                swap_val = 85.0 # swap_spike (Z > 2.8 and >= 80, sustained)
            if 135 <= i <= 175:
                mem_val = 91.0  # memory_growth (Z > 2.8 and >= 90, sustained)

            rows.append(
                _make_metric_row(
                    t_base + float(i),
                    cpu_usage_percent=cpu_val,
                    memory_percent=mem_val,
                    disk_read=disk_val,
                    swap_percent=swap_val,
                    total_processes=proc_cnt,
                    zombie_processes=zombies,
                )
            )

        # Analytical reference baseline & floored Z-score parity check (atol=1e-6)
        b_win = rows[:36]
        ref_cpu_mean = float(np.mean([r["cpu_usage_percent"] for r in b_win]))
        ref_cpu_std = max(float(np.std([r["cpu_usage_percent"] for r in b_win])), replay.CPU_STD_FLOOR)
        analytics = replay.analyze_window_numpy(rows, series_limit=180)
        self.assertAlmostEqual(analytics["cpu_std"], ref_cpu_std, delta=1e-6)
        for idx in (0, 50, 75, 179):
            ref_z = round((rows[idx]["cpu_usage_percent"] - ref_cpu_mean) / ref_cpu_std, 2)
            self.assertAlmostEqual(analytics["z_scores"][idx], ref_z, delta=1e-6)

        events = analytics["events"]
        detected_types = {e["type"] for e in events}
        self.assertTrue(
            {
                "cpu_spike",
                "memory_growth",
                "process_explosion",
                "zombie_buildup",
                "io_storm",
                "swap_spike",
            }.issubset(detected_types)
        )

        # Dedicated linear memory drift check -> exact %/s OLS slope parity
        leak_rows = [
            _make_metric_row(t_base + float(i), memory_percent=40.0 + i * 0.05)
            for i in range(120)
        ]
        t_series = np.array([r["timestamp"] for r in leak_rows], dtype=np.float64)
        m_series = np.array([r["memory_percent"] for r in leak_rows], dtype=np.float64)
        ref_slope = float(np.polyfit(t_series - t_series[0], m_series, 1)[0])
        leak_events = [e for e in replay._build_events(leak_rows) if e["type"] == "memory_leak"]
        self.assertEqual(len(leak_events), 1)
        self.assertIn(f"{ref_slope:.4f}%/s", leak_events[0]["detail"])

    def test_03_replay_chain_deduplication_truncation_and_llm_context(self):
        """_build_chain enforces 30s deduplication, _format_chain truncates cleanly, and replay/build_llm_context work end-to-end."""
        raw_events = [
            {"time": "10:00:00", "timestamp": 1000.0, "type": "cpu_spike", "detail": "CPU 1", "severity": "medium"},
            {"time": "10:00:12", "timestamp": 1012.0, "type": "cpu_spike", "detail": "CPU dup", "severity": "high"},
            {"time": "10:00:31", "timestamp": 1031.0, "type": "cpu_spike", "detail": "CPU 2", "severity": "high"},
        ]
        chain = replay._build_chain(raw_events, min_gap_sec=30.0)
        self.assertEqual([e["detail"] for e in chain], ["CPU 1", "CPU 2"])

        # Severity-prioritized truncation at 25 events while preserving chronological order
        many_events = [
            {
                "time": f"10:{i:02d}:00",
                "timestamp": 2000.0 + i * 60.0,
                "type": f"evt_{i}",
                "detail": f"Event {i}",
                "severity": "high" if i >= 20 else "medium",
            }
            for i in range(30)
        ]
        formatted = replay._format_chain(many_events, max_events=25)
        self.assertIn("chain truncated to 25 most significant events", formatted)
        for hi_idx in range(20, 30):
            self.assertIn(f"Event {hi_idx}", formatted)

        # Full end-to-end SQLite replay() + build_llm_context() on isolated temp DB
        with tempfile.TemporaryDirectory() as tmpdir:
            bb_db = os.path.join(tmpdir, "replay_e2e.db")
            conn = recorder.get_blackbox_conn(bb_db)
            try:
                recorder.create_blackbox_table(conn)
                crash_ts = time.time()
                recorder._last_prune_time = crash_ts + 10_000.0
                for idx in range(20):
                    ts = crash_ts - (20 - idx) * 30.0
                    cpu_v = 14.0 if idx < 15 else 95.0
                    mem_v = 45.0 + idx * 1.8
                    recorder.write_telemetry(
                        conn,
                        _make_metric_row(ts, cpu_usage_percent=cpu_v, memory_percent=mem_v),
                    )

                rep = replay.replay(conn, crash_time=crash_ts, window_minutes=30)
                self.assertEqual(rep["total_rows"], 20)
                self.assertAlmostEqual(rep["crash_time"], crash_ts, delta=1e-6)
                self.assertAlmostEqual(rep["window_start"], crash_ts - 1800.0, delta=1e-6)
                self.assertGreater(len(rep["chain"]), 0)
                self.assertIn("CPU:", rep["trend_summary"])
                self.assertIn("Memory:", rep["trend_summary"])

                ctx = replay.build_llm_context(
                    conn,
                    crash_time=crash_ts,
                    heartbeat_gap=74.5,
                    systemd_crash=True,
                )
                self.assertIn("CogniOS BlackBox Crash Report", ctx)
                self.assertIn("Heartbeat gap: 74.5s", ctx)
                self.assertIn("Systemd journal: crash detected.", ctx)
            finally:
                conn.close()

    def test_04_cold_start_warmup_zscore_smoothing_parity(self):
        """Cold-start warmup buffers (<120 samples) smooth 26%->36% RAM jumps instead of 46.5sigma false alerts."""
        t0 = 1_750_300_000.0
        rows = [
            _make_metric_row(
                t0 + float(i),
                cpu_usage_percent=16.0,
                memory_percent=26.0 if i < 20 else 36.0,
            )
            for i in range(60)
        ]

        rs_out = replay.analyze_window_numpy(rows, series_limit=60)

        self.assertLess(rs_out["max_z"], 3.0)
        self.assertGreater(rs_out["mem_std"], 4.0)
        self.assertFalse(any(ev["type"] == "memory_growth" for ev in rs_out["events"]))


if __name__ == "__main__":
    unittest.main()
