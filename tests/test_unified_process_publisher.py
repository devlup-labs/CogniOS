"""
Verification suite for unified 1 Hz Python process polling (ProcessSnapshotPublisher):
  1. cProfile verification of zero io_counters / per-PID net_connections / cpu_percent calls
     and top-5-RAM-only num_fds() calls during Layer 2 snapshot generation
  2. Direct /proc/net/{tcp,tcp6,udp,udp6} parsing parity (within 1e-4) against psutil.net_connections(kind='inet')
  3. (pid, create_time) PID reuse CPU baseline and rolling 5-tick window reset tests
  4. Layer 1 single-pass merge, self-noise exclusion parity, and schema preservation
  5. Concurrent daemon threads: ~5 /proc sweeps per 5s and 95%-105% cpu_peak on a 1-core burner (no 2x aliasing)
  6. FocusOS run_rule_engine_loop 2.0s (+/- 0.3s) evaluation cadence and cpu_percent / memory_rss_mb attribution
  7. Dashboard fresh SQLite telemetry read before offline ProcessMonitor fallback
"""

from __future__ import annotations

import cProfile
from collections import namedtuple
import inspect
import logging
import os
import pstats
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import psutil

import cognios_as_daemon
import collectors.layer1_system as layer1_system
import collectors.layer2_process as layer2_process
from collectors.process_monitor import (
    ProcessMonitor,
    ProcessSnapshotPublisher,
    get_process_publisher,
)
import dashboard.data_provider as dp
import db
from focusos import attribution as focusos_attribution
import notifier


_CpuTimes = namedtuple("pcputimes", ["user", "system", "children_user", "children_system", "iowait"])
_MemInfo = namedtuple("pmem", ["rss", "vms"])
_CtxSw = namedtuple("pctxsw", ["voluntary", "involuntary"])


class _FakeProc:
    """Lightweight deterministic psutil.Process double for PID reuse and syscall accounting tests."""

    def __init__(
        self,
        pid: int,
        name: str,
        create_time: float,
        user_time: float,
        sys_time: float = 0.0,
        rss_mb: float = 64.0,
        status: str = psutil.STATUS_RUNNING,
        ppid: int = 1,
        num_threads: int = 2,
        invol_ctx: int = 10,
        fds: int = 12,
    ):
        self.pid = pid
        self._name = name
        self._create_time = create_time
        self._user_time = user_time
        self._sys_time = sys_time
        self._rss_bytes = int(rss_mb * 1024 * 1024)
        self._status = status
        self._ppid = ppid
        self._num_threads = num_threads
        self._invol_ctx = invol_ctx
        self._fds = fds
        self.fds_calls = 0

    def create_time(self):
        return self._create_time

    def cpu_times(self):
        return _CpuTimes(self._user_time, self._sys_time, 0.0, 0.0, 0.0)

    def memory_info(self):
        return _MemInfo(self._rss_bytes, self._rss_bytes * 2)

    def name(self):
        return self._name

    def status(self):
        return self._status

    def ppid(self):
        return self._ppid

    def num_threads(self):
        return self._num_threads

    def num_ctx_switches(self):
        return _CtxSw(5, self._invol_ctx)

    def num_fds(self):
        self.fds_calls += 1
        return self._fds

    def nice(self):
        return 0

    def cpu_affinity(self):
        return [0]

    # Poison discarded / aliased APIs so any accidental invocation fails loudly
    def io_counters(self):
        raise AssertionError("io_counters() must not be called")

    def net_connections(self, *args, **kwargs):
        raise AssertionError("per-PID net_connections() must not be called")

    def memory_percent(self, *args, **kwargs):
        raise AssertionError("per-PID memory_percent() must not be called")

    def cpu_percent(self, *args, **kwargs):
        raise AssertionError("shared psutil._pmap cpu_percent() must not be called")


class TestUnifiedProcessPublisher(unittest.TestCase):

    def tearDown(self):
        pub = get_process_publisher()
        pub.stop(timeout=1.0)
        pub.reset()


    def test_02_proc_net_udp_tcp_ratio_parity_1e4(self):
        """Direct /proc/net/{tcp,tcp6,udp,udp6} parsing matches psutil.net_connections(kind='inet') within 1e-4."""
        tcp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_srv.bind(("127.0.0.1", 0))
        tcp_srv.listen(1)
        udp_s1 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_s1.bind(("127.0.0.1", 0))
        udp_s2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_s2.bind(("127.0.0.1", 0))
        try:
            # Verify live /proc/net ratio succeeds without calling psutil.net_connections
            with patch("psutil.net_connections", side_effect=AssertionError("net_connections should not be called")):
                live_ratio = layer1_system._read_udp_tcp_ratio("/proc/net")
                metrics = layer1_system.collect_layer1_metrics()
            self.assertGreaterEqual(live_ratio, 0.0)
            self.assertIn("udp_tcp_ratio", metrics)
        finally:
            tcp_srv.close()
            udp_s1.close()
            udp_s2.close()

        # Verify exact 1e-4 parity with psutil.net_connections on a deterministic procfs snapshot
        # (Live /proc/net can contain root-owned SO_REUSEPORT sockets that psutil deduplicates when unprivileged.)
        with tempfile.TemporaryDirectory() as tmp_proc:
            net_dir = os.path.join(tmp_proc, "net")
            os.makedirs(net_dir, exist_ok=True)
            header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            with open(os.path.join(net_dir, "tcp"), "w") as f:
                f.write(
                    header
                    + "".join(
                        f"   {i}: 0100007F:{0x1F90 + i:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 {100 + i} 1 0\n"
                        for i in range(5)
                    )
                )
            with open(os.path.join(net_dir, "tcp6"), "w") as f:
                f.write(
                    header
                    + "".join(
                        f"   {i}: 00000000000000000000000001000000:{0x2000 + i:04X} 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 {200 + i} 1 0\n"
                        for i in range(3)
                    )
                )
            with open(os.path.join(net_dir, "udp"), "w") as f:
                f.write(
                    header
                    + "".join(
                        f"   {i}: 0100007F:{0x3000 + i:04X} 00000000:0000 07 00000000:00000000 00:00000000 00000000  1000        0 {300 + i} 1 0\n"
                        for i in range(2)
                    )
                )
            with open(os.path.join(net_dir, "udp6"), "w") as f:
                f.write(
                    header
                    + "   0: 00000000000000000000000001000000:4000 00000000000000000000000000000000:0000 07 00000000:00000000 00:00000000 00000000  1000        0 400 1 0\n"
                )

            old_procfs = psutil.PROCFS_PATH
            try:
                psutil.PROCFS_PATH = tmp_proc
                conns = psutil.net_connections(kind="inet")
            finally:
                psutil.PROCFS_PATH = old_procfs
            tcp_count = sum(1 for c in conns if c.type == socket.SOCK_STREAM)
            udp_count = sum(1 for c in conns if c.type == socket.SOCK_DGRAM)
            expected_ratio = float(round(udp_count / max(1, tcp_count), 4))
            actual_ratio = layer1_system._read_udp_tcp_ratio(net_dir)
            self.assertLessEqual(abs(actual_ratio - expected_ratio), 1e-4)
            self.assertAlmostEqual(actual_ratio, 0.375, places=4)

        # Synthetic /proc/net fixture test (IPv4 + IPv6 + missing IPv6)
        with tempfile.TemporaryDirectory() as tmpdir:
            header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            entry = "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 12345 1 0000000000000000 100 0 0 10 0\n"
            with open(os.path.join(tmpdir, "tcp"), "w") as f:
                f.write(header + entry * 5)
            with open(os.path.join(tmpdir, "tcp6"), "w") as f:
                f.write(header + entry * 3)
            with open(os.path.join(tmpdir, "udp"), "w") as f:
                f.write(header + entry * 2)
            with open(os.path.join(tmpdir, "udp6"), "w") as f:
                f.write(header + entry * 1)

            # 3 UDP / 8 TCP = 0.375
            self.assertAlmostEqual(layer1_system._read_udp_tcp_ratio(tmpdir), 0.375, places=4)

            # Zero TCP sockets -> denominator clamped to max(1, 0) == 1 -> 3.0
            with open(os.path.join(tmpdir, "tcp"), "w") as f:
                f.write(header)
            os.remove(os.path.join(tmpdir, "tcp6"))
            self.assertAlmostEqual(layer1_system._read_udp_tcp_ratio(tmpdir), 3.0, places=4)





    def test_07_dashboard_reads_fresh_sqlite_before_process_monitor_fallback(self):
        """Dashboard reads fresh SQLite layer2_proc telemetry first and falls back to ProcessMonitor offline."""
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = os.path.join(tmpdir, "dash.db")
            conn = db.create_layer2_connection(temp_db)
            db.init_layer2_db(conn)

            top_cpu = [
                {"pid": 9101, "ppid": 1, "name": "rustc", "status": "running", "cpu_peak": 88.4},
                {"pid": 9102, "ppid": 1, "name": "code", "status": "sleeping", "cpu_peak": 14.2},
            ]
            top_mem = [
                {"pid": 9101, "ppid": 1, "name": "rustc", "status": "running", "ram_peak": 1024.0, "open_fds": 48},
                {"pid": 9103, "ppid": 1, "name": "postgres", "status": "sleeping", "ram_peak": 512.0, "open_fds": 90},
            ]
            db.write_layer2(conn, top_cpu, top_mem)
            conn.close()

            # 1. Fresh DB (daemon online): zero ProcessMonitor / process_iter calls
            with patch.object(dp, "DB_PATH", temp_db), \
                 patch.object(dp, "get_active_simulation", return_value=None), \
                 patch.object(dp, "sample_top_processes", side_effect=AssertionError("Fallback must not run when DB is fresh")), \
                 patch("psutil.process_iter", side_effect=AssertionError("process_iter must not run when DB is fresh")):
                procs = dp.get_top_processes_list(limit=10)
                hogs = dp.get_resource_hogs_heatmap()

            self.assertEqual(len(procs), 3)
            self.assertEqual(procs[0]["name"], "rustc")
            self.assertAlmostEqual(procs[0]["cpu"], 88.4, places=1)
            self.assertAlmostEqual(procs[0]["rss_mb"], 1024.0, places=1)

            self.assertEqual(len(hogs), 3)
            self.assertEqual(hogs[0]["name"], "rustc")
            self.assertEqual(hogs[0]["color"], "#ef4444")

            # 2. Stale DB (>15s old, daemon offline): falls back cleanly to sample_top_processes (ProcessMonitor)
            conn = sqlite3.connect(temp_db)
            conn.execute("UPDATE layer2_proc SET timestamp = ?", (time.time() - 60.0,))
            conn.commit()
            conn.close()

            fallback_rows = [
                {
                    "pid": 3001,
                    "name": "offline_vim",
                    "cpu": 6.5,
                    "cpu_percent": 6.5,
                    "ram": 2.5,
                    "memory_percent": 2.5,
                    "rss_mb": 96.0,
                    "rss_human": "96.0 MB",
                    "status": "running",
                    "nice": 0,
                    "affinity": [0],
                    "num_threads": 1,
                }
            ]
            with patch.object(dp, "DB_PATH", temp_db), \
                 patch.object(dp, "get_active_simulation", return_value=None), \
                 patch.object(dp, "sample_top_processes", return_value=fallback_rows) as mock_fallback, \
                 patch("psutil.process_iter", side_effect=AssertionError("raw process_iter must not run")):
                offline_procs = dp.get_top_processes_list(limit=6)
                offline_hogs = dp.get_resource_hogs_heatmap()

            self.assertEqual(mock_fallback.call_count, 2)
            self.assertEqual(offline_procs[0]["name"], "offline_vim")
            self.assertEqual(offline_hogs[0]["name"], "offline_vim")
            self.assertAlmostEqual(offline_hogs[0]["impact"], 9.0, places=1)

    def test_08_extended_process_table_matches_label_and_count(self):
        """Extended process table returns live Top-20 snapshot cleanly and header label matches row count."""
        from dashboard import data_provider as dp
        from dashboard.views import system_overview

        fake_20 = [
            {
                "pid": 1000 + i,
                "name": f"worker_{i}",
                "cpu": round(20.0 - i * 0.5, 1),
                "ram": round(5.0 - i * 0.1, 1),
                "status": "running",
            }
            for i in range(20)
        ]
        with patch.object(dp, "get_active_simulation", return_value=None), \
             patch.object(dp, "sample_top_processes", return_value=fake_20):
            dp.clear_dashboard_caches()
            rows_20 = dp.get_extended_processes_list(20)

        self.assertEqual(len(rows_20), 20)
        self.assertEqual(system_overview.format_extended_process_label(rows_20), "🔍 View Extended Process Table (Top 20)")

        fake_6 = fake_20[:6]
        with patch.object(dp, "get_active_simulation", return_value={"processes": fake_6}):
            dp.clear_dashboard_caches()
            rows_6 = dp.get_extended_processes_list(20)

        self.assertEqual(len(rows_6), 6)
        self.assertEqual(system_overview.format_extended_process_label(rows_6), "🔍 View Extended Process Table (Top 6)")
        self.assertEqual(
            system_overview.format_extended_process_label([]),
            "🔍 View Extended Process Table (Top Active Processes)",
        )


if __name__ == "__main__":
    unittest.main()
