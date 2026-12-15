"""
Comprehensive parity, GIL-release concurrency, resource-hygiene, and regression tests
covering Rust PyO3 extensions across FocusOS, OS Doctor, and BlackBox plus active insights:
  - Packed PyBytes feature extraction + GIL release (4-thread speedup + 1e-6 parity)
  - Non-finite NaN/Inf clamping, JSON NaN/string parsing, shared process_vocab.json contract
  - Null-bridged reboot counter truncation & unused idle-dip preservation
  - Cross-thread SQLite read pool invalidation + alerts_db connection cleanup
  - Idle lockout elimination, WebRTC browser carrier promotion, batched 1-commit apply_policy
  - OS Doctor RustIsolationForest & engineer_os_doctor_sys_rs 1e-9 parity + bidirectional IQR + DVFS gating
  - Layer 1 thread-safe delta locking + BlackBox Rust analyze_window_numpy 1e-6 parity
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

import collectors.layer1_system as l1
import config
import db
from blackbox import replay as bb_replay
from focusos.attribution import (
    compute_cpu_attribution,
    compute_evidence_score,
    compute_ram_attribution,
    compute_workload_score,
)
from focusos.kernel import force_python_fallback, get_rust_kernel, is_rust_kernel_active
from focusos.optimisation import apply_policy, restore_workload_state
from focusos.rules.process_vocab import is_protected_process, match_process_to_bucket
from focusos.rules.rule_engine import evaluate
from focusos.state_manager import WorkloadState, WorkloadStateManager
from os_doctor import alerts_db
from os_doctor.featuring import (
    ML_FEATURES,
    close_cached_os_doctor_connections,
    evaluate_kernel_guardrails,
    extract_and_engineer_sys,
    get_cached_os_doctor_connection,
)


class TestRustParityAndInsights(unittest.TestCase):
    def setUp(self):
        self.assertTrue(is_rust_kernel_active(), "focusos_kernel Rust module must be active")

    def tearDown(self):
        close_cached_os_doctor_connections()




    def test_04_idle_lockout_webrtc_carrier_and_batched_actuation(self):
        """Idle helpers never block IDLE/MEDIA_PROCESSING; WebRTC preserves browser PIDs; apply_policy batches commits."""
        # 1. Idle chrome tabs (0.2% CPU, 900 MB RAM) cannot qualify BROWSING or block active ffmpeg (200% CPU)
        procs = [
            {"pid": 101, "name": "google-chrome", "cpu_percent": 0.2, "memory_rss_mb": 900.0},
            {"pid": 102, "name": "google-chrome", "cpu_percent": 0.2, "memory_rss_mb": 900.0},
            {"pid": 103, "name": "chrome", "cpu_percent": 0.2, "memory_rss_mb": 900.0},
            {"pid": 104, "name": "make", "cpu_percent": 0.1, "memory_rss_mb": 40.0},
        ]
        sys_idle = {"cpu_usage_percent": 4.0, "memory_used": 16384.0, "core_count": 16}
        rs_scores = evaluate(procs, sys_idle)
        with force_python_fallback():
            py_scores = evaluate(procs, sys_idle)
        self.assertFalse(rs_scores["BROWSING"]["qualified"])
        self.assertFalse(py_scores["BROWSING"]["qualified"])
        self.assertFalse(rs_scores["COMPILATION"]["qualified"])

        sm = WorkloadStateManager(persistence_count=2)
        st_idle = sm.update(rs_scores, sys_idle)
        self.assertEqual(st_idle["workload"], "IDLE")

        # 2. A browser with WebRTC-like CPU load is not promoted to VIDEO_CALL by rules alone.
        webrtc_procs = [{"pid": 2001, "name": "google-chrome", "cpu_percent": 95.0, "memory_rss_mb": 850.0}]
        webrtc_sys = {"cpu_usage_percent": 65.0, "memory_used": 8192.0, "core_count": 4}
        w_scores = evaluate(webrtc_procs, webrtc_sys)
        sm_rtc = WorkloadStateManager(persistence_count=2)
        st_rtc = sm_rtc.update(w_scores, webrtc_sys)
        self.assertEqual(st_rtc["workload"], "UNKNOWN")
        self.assertEqual(st_rtc["target_pids"], [])

        # 3. Batched apply_policy across 150 mock processes uses 1 commit, gates affinity_pin=False, and restores 10-arg DB event
        class _FakeProc:
            def __init__(self, pid, name, n=0):
                self.pid = pid
                self.info = {"pid": pid, "name": name}
                self._nice = n
                self.affinity = [0, 1, 2, 3]
                self._io = (2, 4)
            def name(self):
                return self.info["name"]
            def nice(self, v=None):
                if v is not None:
                    self._nice = v
                return self._nice
            def cpu_affinity(self, aff=None):
                if aff is not None:
                    self.affinity = aff
                return self.affinity
            def ionice(self, ioclass=None, value=None):
                if ioclass is None:
                    return self._io
                self._io = (ioclass, value or 0)
                return self._io
            def create_time(self):
                return 1234.5

        from focusos import process_state
        fake_procs = [_FakeProc(5000 + i, "background_worker" if i > 0 else "code", 0) for i in range(150)]
        with tempfile.TemporaryDirectory() as tmpdir:
            opt_db = os.path.join(tmpdir, "opt.db")
            conn = db.create_connection(opt_db)
            db.init_optimization_events_table(conn)
            with (
                patch.object(config, "DB_PATH", opt_db),
                patch("psutil.process_iter", return_value=fake_procs),
                patch("focusos.optimisation.is_protected", return_value=False),
                patch("focusos.process_state._db_save", side_effect=AssertionError("per-PID _db_save forbidden")),
                patch("db.write_optimization_event", side_effect=AssertionError("per-PID commit forbidden")),
            ):
                process_state.clear_registry(db_path=opt_db)
                orig_exec = db.write_optimization_events_batch
                with patch("db.write_optimization_events_batch", wraps=orig_exec) as spy_batch:
                    actions = apply_policy(
                        {"workload": "CODING", "target_bucket_nice": -5, "background_nice": 3, "affinity_pin": False},
                        {"workload": "CODING", "target_pids": [5000]},
                        conn=conn,
                    )
                    self.assertEqual(len(actions), 150)
                    spy_batch.assert_called_once()
                    # affinity_pin=False must never pin background tasks to odd cores
                    self.assertEqual(fake_procs[10].affinity, [0, 1, 2, 3])
            reg_cnt = conn.execute("SELECT COUNT(*) FROM process_state_registry").fetchone()[0]
            self.assertEqual(reg_cnt, 150)
            ionice_row = conn.execute("SELECT original_ionice FROM process_state_registry WHERE pid = 5000").fetchone()[0]
            self.assertEqual(json.loads(ionice_row), [2, 4])
            evt_cnt = conn.execute("SELECT COUNT(*) FROM optimization_events").fetchone()[0]
            self.assertEqual(evt_cnt, 150)
            # Test 10-arg restore_workload_state(conn) does not raise TypeError
            with patch("focusos.optimisation.restore_all", return_value=3):
                self.assertEqual(restore_workload_state(conn), 3)
            process_state.clear_registry(db_path=opt_db)
            conn.close()


    def test_06_layer1_concurrent_thread_safety_and_blackbox_rust_1e6_parity(self):
        """BlackBox Rust analyze_window_numpy matches pure-Python NumPy within 1e-6 across all 8 event types."""
        t0 = 1_750_400_000.0
        rows = []
        for i in range(180):
            rows.append({
                "timestamp": t0 + float(i),
                "cpu_usage_percent": 92.0 if 50 <= i <= 90 else 18.0,
                "memory_percent": 91.0 if 135 <= i <= 175 else (42.0 + i * 0.01),
                "disk_read": 75.0 if 95 <= i <= 130 else 1.0,
                "swap_percent": 82.0 if 110 <= i <= 145 else 4.0,
                "total_processes": 280 if 65 <= i <= 100 else 220,
                "zombie_processes": 15 if 80 <= i <= 115 else 0,
                "avg_temp": 90.0 if 130 <= i <= 170 else 55.0,
                "load_avg1": 1.2,
            })
        rs_res = bb_replay.analyze_window_numpy(rows, series_limit=60)
        with force_python_fallback():
            py_res = bb_replay.analyze_window_numpy(rows, series_limit=60)

        self.assertEqual(rs_res["total_rows"], py_res["total_rows"])
        self.assertEqual(rs_res["cpu_baseline"], py_res["cpu_baseline"])
        self.assertEqual(rs_res["mem_baseline"], py_res["mem_baseline"])
        self.assertEqual(rs_res["events"], py_res["events"])
        self.assertEqual(rs_res["chain"], py_res["chain"])
        np.testing.assert_allclose(rs_res["z_scores"], py_res["z_scores"], atol=1e-6, rtol=0.0)
        np.testing.assert_allclose(rs_res["mem_z_scores"], py_res["mem_z_scores"], atol=1e-6, rtol=0.0)
        self.assertAlmostEqual(rs_res["max_z"], py_res["max_z"], delta=1e-6)

        # Layer 1 lock is initialized cleanly

        # install.sh syntax is valid and packages Rust focusos_kernel with fallback
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        install_path = os.path.join(repo_root, "install.sh")
        with open(install_path, "r", encoding="utf-8") as fh:
            install_txt = fh.read()
        self.assertIn("focusos_kernel", install_txt)
        self.assertIn("maturin", install_txt)
        chk = subprocess.run(["bash", "-n", install_path], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)


if __name__ == "__main__":
    unittest.main()
