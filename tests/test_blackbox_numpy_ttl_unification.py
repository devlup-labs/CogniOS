"""Deterministic parity, lifecycle, TTL caching, and cProfile benchmark tests
for unified NumPy BlackBox baselines, FocusOS fallback persistence, and OS Doctor fixes.
"""

import cProfile
import gc
import inspect
import io
import multiprocessing
import os
import pstats
import sqlite3
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

import numpy as np

import config
import main as cognios_main
from blackbox import heartbeat, recorder, replay as bb_replay
from collectors.process_monitor import get_process_monitor
from dashboard import data_provider as dp


def _cpu_spin_worker(stop_event):
    x = 1.0001
    while not stop_event.is_set():
        for _ in range(50_000):
            x = (x * 1.000001) % 9999.0


def _seed_blackbox_rows(conn: sqlite3.Connection, rows: list[dict]) -> None:
    recorder.create_blackbox_table(conn)
    cols = recorder.BLACKBOX_METRICS_KEYS
    placeholders = ", ".join("?" for _ in cols)
    payloads = [[r.get(k) for k in cols] for r in rows]
    conn.executemany(
        f"INSERT INTO blackbox_telemetry ({', '.join(cols)}) VALUES ({placeholders})",
        payloads,
    )
    conn.commit()


def _make_base_row(ts: float, **overrides) -> dict:
    base = {
        "timestamp": ts,
        "cpu_usage_percent": 18.0,
        "cpu_ctx_switches": 1200.0,
        "cpu_busy_time": 18.0,
        "cpu_iowait_time": 0.4,
        "memory_percent": 42.1,
        "memory_used": 6_800_000_000,
        "swap_percent": 4.0,
        "disk_read": 1.2,
        "disk_write": 0.8,
        "net_rate_mb_s": 0.5,
        "net_bytes_sent": 102400,
        "net_bytes_received": 204800,
        "total_processes": 185,
        "running_processes": 2,
        "zombie_processes": 0,
        "load_avg1": 0.65,
        "load_avg5": 0.58,
        "avg_temp": 52.0,
    }
    base.update(overrides)
    return base


class TestBlackBoxNumpyTTLUnification(unittest.TestCase):
    def setUp(self):
        dp.clear_dashboard_caches()
        dp.reset_fallback_focusos_state()

    def tearDown(self):
        dp.clear_dashboard_caches()
        dp.reset_fallback_focusos_state()

    def test_01_anchored_paths_and_external_cwd_zero_stray_dbs(self):
        """Requirement 1 & AC 2: Anchored paths resolve identically outside /app with zero stray DBs."""
        self.assertTrue(os.path.isabs(config.BLACKBOX_DB_PATH))
        self.assertTrue(os.path.isabs(config.TRAINING_DATA_PATH))
        self.assertEqual(
            os.path.normpath(config.BLACKBOX_DB_PATH),
            os.path.normpath(os.path.join(config.BASE_DIR, "blackbox", "blackbox.db")),
        )
        self.assertEqual(
            os.path.normpath(config.TRAINING_DATA_PATH),
            os.path.normpath(os.path.join(config.BASE_DIR, "blackbox", "training_vectors.jsonl")),
        )

        with tempfile.TemporaryDirectory() as db_dir, tempfile.TemporaryDirectory() as ext_cwd:
            anchored_bb = os.path.join(db_dir, "anchored_blackbox.db")
            now = 1_750_000_000.0
            conn = recorder.get_blackbox_conn(anchored_bb)
            heartbeat.create_heartbeat_table(conn)
            conn.execute(
                "UPDATE blackbox_heartbeat SET last_beat = ?, graceful_shutdown = 0 WHERE id = 1",
                (now - 2.0,),
            )
            rows = [_make_base_row(now - 1800 + i) for i in range(60)]
            _seed_blackbox_rows(conn, rows)
            conn.close()

            orig_cwd = os.getcwd()
            try:
                os.chdir(ext_cwd)
                with (
                    patch.object(config, "BLACKBOX_DB_PATH", anchored_bb),
                    patch("dashboard.data_provider.time.time", return_value=now),
                    patch("main.time.time", return_value=now),
                ):
                    dp.clear_dashboard_caches()
                    buf = dp.get_blackbox_buffer_status()
                    inc = dp.get_blackbox_incident_status(0)
                    chain = dp.get_forensic_event_chain(0)
                    running = cognios_main._daemon_running()

                    default_conn = recorder.get_blackbox_conn()
                    fetched = recorder.get_window_rows(default_conn, now - 1800, now)
                    default_conn.close()

                self.assertTrue(buf["exists"])
                self.assertEqual(buf["row_count"], 60)
                self.assertEqual(inc["total_rows"], 60)
                self.assertEqual(inc["incident_count"], len(chain))
                self.assertTrue(running)
                self.assertEqual(len(fetched), 60)
                # Zero stray blackbox.db or directory created inside external CWD
                self.assertEqual(os.listdir(ext_cwd), [])
            finally:
                os.chdir(orig_cwd)

    def test_02_connection_lock_weakref_and_close_cleanup(self):
        """Requirement 2 & AC 3: Opening/closing 100 connections leaves zero stale lock objects."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "locks_test.db"
            gc.collect()
            baseline_locks = len(recorder._conn_locks)
            self.assertEqual(baseline_locks, 0)

            for _ in range(100):
                conn = recorder.get_blackbox_conn(db_path)
                self.assertIsNotNone(recorder._get_lock(conn))
                conn.close()

            self.assertEqual(len(recorder._conn_locks), 0)

            # Verify GC cleanup when callers drop connections without explicit close()
            ephemeral = [recorder.get_blackbox_conn(db_path) for _ in range(25)]
            self.assertEqual(len(recorder._conn_locks), 25)
            for idx in range(len(ephemeral)):
                sqlite3.Connection.close(ephemeral[idx])
            del ephemeral
            gc.collect()
            self.assertEqual(len(recorder._conn_locks), 0)

            # Plain sqlite3.Connection remains safe via fallback context
            raw_conn = sqlite3.connect(":memory:")
            recorder.create_blackbox_table(raw_conn)
            recorder.write_telemetry(raw_conn, _make_base_row(time.time()))
            self.assertEqual(len(recorder.get_window_rows(raw_conn, 0, time.time() + 10)), 1)
            raw_conn.close()

    def test_03_steady_ram_plus_0_2_shift_zero_false_positives_and_zscore_parity(self):
        """Requirements 3, 4, 5 & AC 1: 1,800-row trace with 42.1% RAM and +0.2% shift reports 0 false spikes."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bb_path = os.path.join(tmpdir, "steady_bb.db")
            end_ts = 1_750_100_000.0
            start_ts = end_ts - 1799.0

            rows = []
            for i in range(1800):
                mem_val = 42.1 if i < 900 else 42.3  # +0.2% shift on 0.2% std floor => Z = 1.0 <= 2.8
                cpu_val = 18.0 if i < 900 else 18.4  # +0.4% shift on 0.5% std floor => Z = 0.8 <= 2.8
                rows.append(_make_base_row(start_ts + i, cpu_usage_percent=cpu_val, memory_percent=mem_val))

            conn = recorder.get_blackbox_conn(bb_path)
            _seed_blackbox_rows(conn, rows)
            rep = bb_replay.replay(conn, crash_time=end_ts, window_minutes=30)
            conn.close()

            # Preserve exact replay() return dictionary keys
            self.assertEqual(
                set(rep.keys()),
                {
                    "crash_time",
                    "window_start",
                    "total_rows",
                    "events",
                    "chain",
                    "timeline_text",
                    "trend_summary",
                },
            )
            self.assertEqual(rep["total_rows"], 1800)
            self.assertEqual(rep["events"], [])
            self.assertEqual(rep["chain"], [])

            with (
                patch.object(config, "BLACKBOX_DB_PATH", bb_path),
                patch("dashboard.data_provider.time.time", return_value=end_ts),
            ):
                dp.clear_dashboard_caches()
                z_series = dp.get_blackbox_zscore_series(0)
                inc = dp.get_blackbox_incident_status(0)
                chain = dp.get_forensic_event_chain(0)

            self.assertFalse(inc["has_incidents"])
            self.assertEqual(inc["incident_count"], 0)
            self.assertEqual(inc["status_label"], "ALL BASELINES NOMINAL")
            self.assertEqual(chain, [])

            # Verify exact baseline and floored Z-score parity across replay() and get_blackbox_zscore_series
            analytics = bb_replay.analyze_window_numpy(rows)
            self.assertAlmostEqual(analytics["cpu_baseline"], 18.0, places=2)
            self.assertAlmostEqual(analytics["mem_baseline"], 42.1, places=2)
            self.assertAlmostEqual(analytics["cpu_std"], 0.5, places=4)
            self.assertAlmostEqual(analytics["mem_std"], 0.2, places=4)
            self.assertEqual(z_series["cpu_baseline"], analytics["cpu_baseline"])
            self.assertEqual(z_series["mem_baseline"], analytics["mem_baseline"])
            self.assertEqual(z_series["z_scores"], [0.8] * 60)
            self.assertEqual(z_series["mem_z_scores"], [1.0] * 60)
            self.assertAlmostEqual(z_series["max_z"], 1.0, places=2)

    def test_04_sustained_spikes_transient_bursts_dynamic_thresholds_and_chain_alignment(self):
        """Requirements 3, 4, 5: Transient <15s bursts ignored; >=30s sustained spikes & dynamic thresholds align."""
        end_ts = 1_750_200_000.0
        start_ts = end_ts - 1799.0

        # Part A: Transient 10-second bursts across all metrics must yield 0 events
        transient_rows = [_make_base_row(start_ts + i) for i in range(1800)]
        for i in range(500, 510):
            transient_rows[i]["cpu_usage_percent"] = 96.0
            transient_rows[i]["memory_percent"] = 95.0
            transient_rows[i]["disk_read"] = 120.0
            transient_rows[i]["swap_percent"] = 88.0
            transient_rows[i]["zombie_processes"] = 25
            transient_rows[i]["total_processes"] = 300
            transient_rows[i]["avg_temp"] = 92.0
        self.assertEqual(bb_replay._build_events(transient_rows), [])

        # Part B: Sustained 45-second spikes across detectors produce aligned chain counts
        sustained_rows = [_make_base_row(start_ts + i) for i in range(1800)]
        for i in range(600, 645):
            sustained_rows[i]["cpu_usage_percent"] = 78.0
        for i in range(800, 845):
            sustained_rows[i]["memory_percent"] = 68.0
        for i in range(1000, 1045):
            sustained_rows[i]["disk_read"] = 45.0
        for i in range(1200, 1245):
            sustained_rows[i]["swap_percent"] = 35.0
        for i in range(1350, 1395):
            sustained_rows[i]["zombie_processes"] = 14
        for i in range(1500, 1545):
            sustained_rows[i]["total_processes"] = 240
        for i in range(1650, 1695):
            sustained_rows[i]["avg_temp"] = 89.0

        with tempfile.TemporaryDirectory() as tmpdir:
            bb_path = os.path.join(tmpdir, "sustained_bb.db")
            conn = recorder.get_blackbox_conn(bb_path)
            _seed_blackbox_rows(conn, sustained_rows)
            rep = bb_replay.replay(conn, crash_time=end_ts, window_minutes=30)

            detected_types = {e["type"] for e in rep["chain"]}
            self.assertTrue(
                {
                    "cpu_spike",
                    "memory_growth",
                    "io_storm",
                    "swap_spike",
                    "zombie_buildup",
                    "process_explosion",
                    "thermal_spike",
                }.issubset(detected_types)
            )
            # Raw sample-level events exceed deduplicated chain; dashboard must match deduplicated chain
            self.assertGreater(len(rep["events"]), len(rep["chain"]))

            with (
                patch.object(config, "BLACKBOX_DB_PATH", bb_path),
                patch("dashboard.data_provider.time.time", return_value=end_ts),
            ):
                dp.clear_dashboard_caches()
                inc = dp.get_blackbox_incident_status(0)
                f_chain = dp.get_forensic_event_chain(0)

            self.assertEqual(inc["incident_count"], len(rep["chain"]))
            self.assertEqual(len(f_chain), len(rep["chain"]))

            # Dynamic config threshold verification: raising BLACKBOX_ZOMBIE_LIMIT suppresses zombie_buildup
            with patch.object(config, "BLACKBOX_ZOMBIE_LIMIT", 20):
                rep_raised = bb_replay.replay(conn, crash_time=end_ts, window_minutes=30)
                self.assertNotIn("zombie_buildup", {e["type"] for e in rep_raised["chain"]})
            conn.close()

    def test_05_linear_memory_drift_detection(self):
        """Requirements 3, 4 & Guardrail 3: Linear memory drift over BLACKBOX_TREND_WINDOW triggers memory_leak."""
        end_ts = 1_750_300_000.0
        start_ts = end_ts - 1799.0

        # Steady baseline for first 1,200s, then +0.005%/s linear leak over trailing 600s (+3.0% net climb)
        leak_rows = []
        for i in range(1800):
            if i < 1200:
                mem_pct = 45.0
            else:
                mem_pct = 45.0 + (i - 1200) * 0.005
            leak_rows.append(_make_base_row(start_ts + i, memory_percent=mem_pct))

        analytics = bb_replay.analyze_window_numpy(leak_rows)
        leak_events = [e for e in analytics["chain"] if e["type"] == "memory_leak"]
        self.assertEqual(len(leak_events), 1)
        self.assertIn("0.0050%/s", leak_events[0]["detail"])

        # Sub-threshold drift (0.0005%/s < 0.003%/s) must NOT trigger memory_leak
        benign_rows = [
            _make_base_row(start_ts + i, memory_percent=45.0 + max(0, i - 1200) * 0.0005)
            for i in range(1800)
        ]
        benign_analytics = bb_replay.analyze_window_numpy(benign_rows)
        self.assertNotIn("memory_leak", {e["type"] for e in benign_analytics["chain"]})

    def test_06_timeline_scrubbing_alignment_minus_30_to_0(self):
        """Requirement 5 & Guardrail 3: Scrubbing -30..0 shares exact window boundaries, baselines, and chains."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bb_path = os.path.join(tmpdir, "scrub_bb.db")
            now = 1_750_400_000.0
            # Seed 65 minutes of 1 Hz history:
            # - Historical CPU spike around (now - 38m), visible at scrub = -25/-15, gone by scrub = 0
            # - Recent memory spike around (now - 3m), visible at scrub = 0, absent at scrub <= -5
            rows = []
            first_ts = now - (65 * 60)
            for i in range(65 * 60 + 1):
                ts = first_ts + i
                cpu_v = 82.0 if (now - 38 * 60) <= ts <= (now - 37 * 60) else 20.0
                mem_v = 76.0 if (now - 3 * 60) <= ts <= (now - 2 * 60) else 40.0
                rows.append(_make_base_row(ts, cpu_usage_percent=cpu_v, memory_percent=mem_v))

            conn = recorder.get_blackbox_conn(bb_path)
            _seed_blackbox_rows(conn, rows)

            with (
                patch.object(config, "BLACKBOX_DB_PATH", bb_path),
                patch("dashboard.data_provider.time.time", return_value=now),
            ):
                dp.clear_dashboard_caches()
                for scrub in (-30, -20, -15, -5, 0):
                    end_time = now + scrub * 60
                    direct_rep = bb_replay.replay(conn, crash_time=end_time, window_minutes=30)
                    direct_analytics = bb_replay.get_last_replay_analytics(end_time, 30)

                    z_series = dp.get_blackbox_zscore_series(scrub)
                    inc = dp.get_blackbox_incident_status(scrub)
                    chain = dp.get_forensic_event_chain(scrub)

                    self.assertEqual(inc["total_rows"], direct_rep["total_rows"])
                    self.assertEqual(inc["incident_count"], len(direct_rep["chain"]))
                    self.assertEqual(len(chain), len(direct_rep["chain"]))
                    self.assertEqual(z_series["cpu_baseline"], direct_analytics["cpu_baseline"])
                    self.assertEqual(z_series["mem_baseline"], direct_analytics["mem_baseline"])
                    self.assertEqual(z_series["z_scores"], direct_analytics["z_scores"])
                    self.assertEqual(z_series["mem_z_scores"], direct_analytics["mem_z_scores"])

                # Specifically verify historical vs live separation across scrub offsets
                types_at_m20 = {e["type"] for e in dp.get_forensic_event_chain(-20)}
                types_at_0 = {e["type"] for e in dp.get_forensic_event_chain(0)}
                self.assertIn("cpu_spike", types_at_m20)
                self.assertNotIn("memory_growth", types_at_m20)
                self.assertIn("memory_growth", types_at_0)
                self.assertNotIn("cpu_spike", types_at_0)

            conn.close()

    def test_07_heartbeat_crash_gap_single_replay_tick_and_override_cache_invalidation(self):
        """Requirements 6, 7, 8 & AC 4: Heartbeat gap matches BLACKBOX_CRASH_GAP_SEC; 2s tick runs replay() once."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bb_path = os.path.join(tmpdir, "tick_bb.db")
            overrides_path = os.path.join(tmpdir, "config_overrides.json")
            now = 1_750_500_000.0

            conn = recorder.get_blackbox_conn(bb_path)
            heartbeat.create_heartbeat_table(conn)
            rows = [_make_base_row(now - 1799 + i) for i in range(1800)]
            for i in range(1700, 1750):
                rows[i]["cpu_usage_percent"] = 72.0  # Between 65% and 90% critical
            _seed_blackbox_rows(conn, rows)

            # 20s gap (< BLACKBOX_CRASH_GAP_SEC = 30): NOT a crash in either heartbeat.py or data_provider.py
            conn.execute(
                "UPDATE blackbox_heartbeat SET last_beat = ?, graceful_shutdown = 0 WHERE id = 1",
                (now - 20.0,),
            )
            conn.commit()
            with (
                patch.object(config, "BLACKBOX_DB_PATH", bb_path),
                patch("dashboard.data_provider.time.time", return_value=now),
                patch("blackbox.heartbeat.time.time", return_value=now),
            ):
                dp.clear_dashboard_caches()
                hb_20 = dp.get_blackbox_heartbeat_status()
                crashed_20, gap_20 = heartbeat.check_crash_on_startup(conn)
                self.assertFalse(hb_20["is_crash"])
                self.assertFalse(crashed_20)
                self.assertAlmostEqual(gap_20, 20.0, places=1)

            # 35s gap (> BLACKBOX_CRASH_GAP_SEC = 30): IS a crash in both
            conn.execute(
                "UPDATE blackbox_heartbeat SET last_beat = ?, graceful_shutdown = 0 WHERE id = 1",
                (now - 35.0,),
            )
            conn.commit()
            with (
                patch.object(config, "BLACKBOX_DB_PATH", bb_path),
                patch("dashboard.data_provider.time.time", return_value=now),
                patch("blackbox.heartbeat.time.time", return_value=now),
            ):
                dp.clear_dashboard_caches()
                hb_35 = dp.get_blackbox_heartbeat_status()
                crashed_35, gap_35 = heartbeat.check_crash_on_startup(conn)
                self.assertTrue(hb_35["is_crash"])
                self.assertTrue(crashed_35)
                self.assertAlmostEqual(gap_35, 35.0, places=1)
            conn.close()

            # Verify a 2s BlackBox tick + get_ai_post_mortem executes replay() ONCE and passes replay_result
            replay_calls = []
            orig_replay = dp.replay
            llm_kwargs = []
            orig_build_llm = dp.build_llm_context

            def _counting_replay(*args, **kwargs):
                replay_calls.append((args, kwargs))
                return orig_replay(*args, **kwargs)

            def _spy_build_llm(*args, **kwargs):
                llm_kwargs.append(kwargs)
                return orig_build_llm(*args, **kwargs)

            orig_z = config.BLACKBOX_Z_THRESHOLD
            orig_cpu_crit = config.BLACKBOX_CPU_CRITICAL
            try:
                with (
                    patch.object(config, "BLACKBOX_DB_PATH", bb_path),
                    patch.object(config, "CONFIG_OVERRIDES_PATH", overrides_path),
                    patch.object(dp, "replay", side_effect=_counting_replay),
                    patch.object(dp, "build_llm_context", side_effect=_spy_build_llm),
                    patch.dict(os.environ, {"GROQ_API_KEY": ""}, clear=False),
                    patch.object(config, "GROQ_API_KEY", ""),
                    patch("dashboard.data_provider.time.time", return_value=now),
                ):
                    dp.clear_dashboard_caches()
                    z_res = dp.get_blackbox_zscore_series(0)
                    c_res = dp.get_forensic_event_chain(0)
                    i_res = dp.get_blackbox_incident_status(0)
                    ai_md = dp.get_ai_post_mortem(scrub_minutes=0)

                    self.assertEqual(len(replay_calls), 1)
                    self.assertEqual(len(llm_kwargs), 1)
                    self.assertIsNotNone(llm_kwargs[0].get("replay_result"))
                    self.assertEqual(i_res["incident_count"], len(c_res))
                    self.assertGreater(z_res["max_z"], 0.0)
                    self.assertIn("Executive Summary", ai_md)

                    # Saving config overrides clears cache & updates snapshot immediately
                    config.save_config_overrides(
                        {"BLACKBOX_Z_THRESHOLD": 500.0, "BLACKBOX_CPU_CRITICAL": 99.0}
                    )
                    i_after = dp.get_blackbox_incident_status(0)
                    self.assertEqual(len(replay_calls), 2)
                    self.assertEqual(i_after["incident_count"], 0)
            finally:
                config.BLACKBOX_Z_THRESHOLD = orig_z
                config.BLACKBOX_CPU_CRITICAL = orig_cpu_crit

    def test_08_focusos_fallback_persistence_primed_hogs_net_connections_and_lazy_expander(self):
        """Requirements 9, 10, 11 & AC 5: FocusOS reaches CONFIRMED, throttles layer1, hogs primed, no p.connections."""
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_db = os.path.join(tmpdir, "offline_telem.db")
            fake_procs = [
                {
                    "pid": 4242,
                    "name": "code",
                    "cpu": 65.0,
                    "ram": 8.5,
                    "rss_mb": 650.0,
                    "rss_human": "650.0 MB",
                    "status": "running",
                    "nice": 0,
                    "affinity": [0, 1],
                    "num_threads": 12,
                },
                {
                    "pid": 4243,
                    "name": "nvim",
                    "cpu": 45.0,
                    "ram": 4.0,
                    "rss_mb": 320.0,
                    "rss_human": "320.0 MB",
                    "status": "running",
                    "nice": 0,
                    "affinity": [0, 1],
                    "num_threads": 4,
                },
            ]
            fake_layer1 = {
                "cpu_usage_percent": 55.0,
                "memory_used": 8 * 1024 * 1024 * 1024,
                "memory_percent": 50.0,
                "core_count": 2,
            }
            layer1_calls = []

            def _fake_collect_layer1():
                layer1_calls.append(1)
                return dict(fake_layer1)

            with (
                patch.object(config, "DB_PATH", missing_db),
                patch.object(config, "RULE_PERSISTENCE_COUNT", 3),
                patch("collectors.layer1_system.collect_layer1_metrics", side_effect=_fake_collect_layer1),
                patch.object(dp, "get_top_processes_list", side_effect=lambda limit=20: [dict(p) for p in fake_procs]),
                patch.object(dp, "get_active_simulation", return_value=None),
            ):
                dp.clear_dashboard_caches()
                dp.reset_fallback_focusos_state()

                s1 = dp.get_latest_focusos_state()
                s2 = dp.get_latest_focusos_state()
                s3 = dp.get_latest_focusos_state()

                self.assertEqual(s1["workload"], "CODING")
                self.assertEqual(s1["consecutive_cycles"], 1)
                self.assertEqual(s1["state"], "OBSERVING")
                self.assertEqual(s2["consecutive_cycles"], 2)
                self.assertEqual(s3["consecutive_cycles"], 3)
                self.assertEqual(s3["state"], "CONFIRMED")
                # Blocking collect_layer1_metrics throttled to 1 call across rapid 1s ticks
                self.assertEqual(len(layer1_calls), 1)

        # Verify get_resource_hogs_heatmap() reports primed non-zero CPU% for a live CPU worker
        mp_ctx = multiprocessing.get_context("spawn")
        stop_evt = mp_ctx.Event()
        worker = mp_ctx.Process(target=_cpu_spin_worker, args=(stop_evt,), daemon=True)
        worker.start()
        try:
            pm = get_process_monitor()
            pm.sample(top_n=None)  # Baseline prime for newly spawned worker PID
            time.sleep(0.18)
            dp.clear_dashboard_caches()
            hogs = dp.get_resource_hogs_heatmap()
            # Also verify immediate sub-interval call on ProcessMonitor preserves primed CPU%
            sub_interval_sample = pm.sample(top_n=None)

            all_sampled_by_pid = {p["pid"]: p for p in sub_interval_sample}
            self.assertIn(worker.pid, all_sampled_by_pid)
            self.assertGreater(all_sampled_by_pid[worker.pid]["cpu"], 0.0)
            self.assertTrue(any(h["cpu"] > 0.0 for h in hogs))
        finally:
            stop_evt.set()
            worker.join(timeout=2.0)

        # Verify get_process_drilldown uses net_connections with zero deprecation warnings
        dp_src = inspect.getsource(dp)
        self.assertNotIn("p.connections", dp_src)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            drill = dp.get_process_drilldown(os.getpid())
        dep_warnings = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        self.assertEqual(dep_warnings, [])
        self.assertEqual(drill["pid"], os.getpid())

        # Verify os_doctor_view lazy expander rendering guard
        from dashboard.views import os_doctor_view
        view_src = inspect.getsource(os_doctor_view)
        self.assertIn('on_change="rerun"', view_src)
        self.assertIn("if exp.open:", view_src)

    def test_09_cprofile_latency_benchmarks(self):
        """Guardrail 3: cProfile latency benchmarks for vectorized replay() and TTL-cached dashboard ticks."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bb_path = os.path.join(tmpdir, "bench_bb.db")
            telem_path = os.path.join(tmpdir, "bench_telem.db")
            now = 1_750_600_000.0
            rows = [
                _make_base_row(
                    now - 1799 + i,
                    cpu_usage_percent=22.0 + (45.0 if 900 <= i < 945 else np.sin(i * 0.05) * 0.4),
                    memory_percent=48.0 + (i - 1200) * 0.004 if i >= 1200 else 48.0,
                )
                for i in range(1800)
            ]
            conn = recorder.get_blackbox_conn(bb_path)
            heartbeat.create_heartbeat_table(conn)
            _seed_blackbox_rows(conn, rows)

            # Warmup
            bb_replay.replay(conn, crash_time=now, window_minutes=30)

            # 1. Profile uncached vectorized replay() (20 iterations over 1,800 SQLite rows)
            prof_replay = cProfile.Profile()
            t0 = time.perf_counter()
            prof_replay.enable()
            for _ in range(20):
                bb_replay.replay(conn, crash_time=now, window_minutes=30)
            prof_replay.disable()
            avg_replay_ms = ((time.perf_counter() - t0) * 1000.0) / 20.0
            conn.close()

            # 2. Profile 20 simulated BlackBox fragment ticks within 2s TTL window
            prof_bb_tick = cProfile.Profile()
            with (
                patch.object(config, "BLACKBOX_DB_PATH", bb_path),
                patch.object(config, "DB_PATH", telem_path),
                patch.dict(os.environ, {"GROQ_API_KEY": ""}, clear=False),
                patch.object(config, "GROQ_API_KEY", ""),
                patch("dashboard.data_provider.time.time", return_value=now),
            ):
                dp.clear_dashboard_caches()
                t1 = time.perf_counter()
                prof_bb_tick.enable()
                for _ in range(20):
                    dp.get_blackbox_buffer_status()
                    dp.get_blackbox_heartbeat_status()
                    dp.get_blackbox_incident_status(0)
                    dp.get_blackbox_zscore_series(0)
                    dp.get_forensic_event_chain(0)
                    dp.get_ai_post_mortem(scrub_minutes=0)
                prof_bb_tick.disable()
                avg_bb_tick_ms = ((time.perf_counter() - t1) * 1000.0) / 20.0

            # 3. Profile 20 simulated FocusOS offline fallback ticks (1s cadence)
            prof_focus_tick = cProfile.Profile()
            with (
                patch.object(config, "DB_PATH", telem_path),
                patch.object(dp, "get_active_simulation", return_value=None),
            ):
                dp.clear_dashboard_caches()
                dp.reset_fallback_focusos_state()
                # Prime once before steady-state tick loop
                get_process_monitor().sample(top_n=None)
                t2 = time.perf_counter()
                prof_focus_tick.enable()
                for _ in range(20):
                    dp.get_latest_focusos_state()
                    dp.get_processor_affinity_matrix()
                    dp.get_focusos_events()
                prof_focus_tick.disable()
                avg_focus_tick_ms = ((time.perf_counter() - t2) * 1000.0) / 20.0

            report_buf = io.StringIO()
            report_buf.write("=== CogniOS Unified NumPy + @st.cache_data cProfile Benchmark ===\n")
            report_buf.write(f"Uncached 1,800-row replay() avg latency:      {avg_replay_ms:.2f} ms\n")
            report_buf.write(f"BlackBox full fragment tick avg (20 ticks):   {avg_bb_tick_ms:.2f} ms (was 145.23 ms)\n")
            report_buf.write(f"FocusOS fallback fragment tick avg (20 ticks): {avg_focus_tick_ms:.2f} ms (was 263.99 ms)\n\n")
            for label, prof in (
                ("Vectorized replay() (20x 1,800 rows)", prof_replay),
                ("BlackBox Fragment Tick (20x)", prof_bb_tick),
                ("FocusOS Fallback Tick (20x)", prof_focus_tick),
            ):
                report_buf.write(f"--- {label} ---\n")
                ps = pstats.Stats(prof, stream=report_buf).sort_stats("cumulative")
                ps.print_stats(12)
                report_buf.write("\n")

            profile_path = "/tmp/blackbox_ttl_cprofile.txt"
            with open(profile_path, "w") as f:
                f.write(report_buf.getvalue())

            self.assertLess(avg_replay_ms, 40.0)
            self.assertLess(avg_bb_tick_ms, 20.0)
            self.assertLess(avg_focus_tick_ms, 30.0)

    def test_10_blackbox_ai_postmortem_tracks_incident_count_and_scrub_changes(self):
        """ai_postmortem refreshes automatically when incident_count or scrub_val changes, while keeping same-window custom Q&A."""
        from dashboard.views.blackbox_view import sync_ai_postmortem_state

        session_state: dict = {}
        calls = []

        def fake_fetcher(scrub_minutes=0):
            idx = len(calls)
            cnt = 8 if idx == 0 else (6 if scrub_minutes == 0 else 2)
            calls.append((scrub_minutes, cnt))
            return f"Incident scan detected {cnt} significant event(s) in the 30-minute window."

        # Tick 1: 8 incidents
        sig_8 = (0, 100, "100s", 8, "12:00:00", 8)
        out1 = sync_ai_postmortem_state(session_state, fake_fetcher, scrub_val=0, signature=sig_8)
        self.assertIn("8 significant event(s)", out1)

        # Tick 2: same signature uses cached postmortem without redundant refetch
        out_same = sync_ai_postmortem_state(session_state, fake_fetcher, scrub_val=0, signature=sig_8)
        self.assertEqual(out_same, out1)
        self.assertEqual(len(calls), 1)

        # Tick 3: Replay & Baselines updates 8 -> 6 incidents -> summary updates in lockstep
        sig_6 = (0, 105, "105s", 6, "12:00:05", 6)
        out2 = sync_ai_postmortem_state(session_state, fake_fetcher, scrub_val=0, signature=sig_6)
        self.assertIn("6 significant event(s)", out2)
        self.assertEqual(len(calls), 2)

        # Custom Q&A answer at scrub=0 stays visible across sample ticks on scrub=0
        session_state["ai_postmortem"] = "Custom answer for T-0m"
        session_state["ai_postmortem_is_custom"] = True
        session_state["ai_postmortem_query"] = "Why did CPU spike?"
        session_state["ai_postmortem_query_scrub"] = 0
        out_custom = sync_ai_postmortem_state(session_state, fake_fetcher, scrub_val=0, signature=(0, 110, "110s", 6, "12:00:10", 6))
        self.assertEqual(out_custom, "Custom answer for T-0m")

        # Moving scrub slider to T-10m clears custom Q&A and refreshes summary for T-10m
        out_scrub = sync_ai_postmortem_state(session_state, fake_fetcher, scrub_val=10, signature=(10, 110, "110s", 2, "12:00:10", 2))
        self.assertIn("2 significant event(s)", out_scrub)
        self.assertFalse(session_state["ai_postmortem_is_custom"])


if __name__ == "__main__":
    unittest.main()
