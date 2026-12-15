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
    _extract_proc_and_create_time,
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

    def test_01_cprofile_zero_discarded_syscalls_and_top5_ram_fds(self):
        """cProfile confirms 0 calls to io_counters / net_connections / cpu_percent and <=5 num_fds calls."""
        fake_procs = [
            _FakeProc(
                pid=1000 + i,
                name=f"worker_{i}",
                create_time=5000.0 + i,
                user_time=float(i) * 0.2,
                rss_mb=float(20 + i * 35),
                fds=10 + i,
            )
            for i in range(12)
        ]

        pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        with patch("psutil.process_iter", side_effect=lambda *a, **k: iter(fake_procs)):
            pub.tick(now=100.0, collect_layer1_status=False)
            for step in range(1, 6):
                for idx, fp in enumerate(fake_procs):
                    fp._user_time += (idx + 1) * 0.05
                pub.tick(now=100.0 + step, collect_layer1_status=False)

            prof = cProfile.Profile()
            prof.enable()
            top_cpu, top_mem, states = layer2_process.collect_layer2_metrics(
                prev_states={},
                top_n=10,
                publisher=pub,
            )
            prof.disable()

        stats = pstats.Stats(prof)
        called_func_names = {func_name for (_file, _line, func_name) in stats.stats.keys()}
        self.assertNotIn("io_counters", called_func_names)
        self.assertNotIn("net_connections", called_func_names)
        self.assertNotIn("memory_percent", called_func_names)
        self.assertNotIn("cpu_percent", called_func_names)

        # Also profile live host Layer 2 snapshot generation end-to-end
        live_pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        live_pub.tick(collect_layer1_status=False)
        time.sleep(0.06)
        live_pub.tick(collect_layer1_status=False)

        live_prof = cProfile.Profile()
        live_prof.enable()
        live_cpu, live_mem, _ = layer2_process.collect_layer2_metrics(top_n=15, publisher=live_pub)
        live_prof.disable()

        live_func_names = {func_name for (_file, _line, func_name) in pstats.Stats(live_prof).stats.keys()}
        self.assertNotIn("io_counters", live_func_names)
        self.assertNotIn("net_connections", live_func_names)
        self.assertNotIn("memory_percent", live_func_names)
        self.assertNotIn("cpu_percent", live_func_names)
        self.assertTrue(len(live_cpu) > 0 and len(live_mem) > 0)

        # Verify num_fds() was called ONLY for the top-5 RAM processes (5 out of 12)
        total_fds_calls = sum(fp.fds_calls for fp in fake_procs)
        self.assertEqual(total_fds_calls, 5)
        self.assertEqual(len(top_mem), 10)
        for i in range(5):
            self.assertGreater(top_mem[i]["open_fds"], 0)
        for i in range(5, 10):
            self.assertEqual(top_mem[i]["open_fds"], 0)
        self.assertEqual(len(states), 12)

        # Verify SQLite layer2_proc schema compatibility
        with tempfile.TemporaryDirectory() as tmpdir:
            test_db = os.path.join(tmpdir, "l2.db")
            conn = db.create_layer2_connection(test_db)
            db.init_layer2_db(conn)
            db.write_layer2(conn, top_cpu, top_mem)
            row = conn.execute("SELECT ram_1_open_fds, ram_5_open_fds, cpu_1_cpu_peak FROM layer2_proc").fetchone()
            conn.close()
            self.assertEqual(row[0], top_mem[0]["open_fds"])
            self.assertEqual(row[1], top_mem[4]["open_fds"])
            self.assertEqual(row[2], top_cpu[0]["cpu_peak"])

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

    def test_03_pid_reuse_resets_cpu_baselines_and_rolling_window(self):
        """(pid, create_time) resets CPU baselines and rolling 5-tick history when an exited PID is reused."""
        old_proc = _FakeProc(pid=4242, name="old_burner", create_time=1000.0, user_time=50.0, rss_mb=512.0)
        pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)

        with patch("psutil.process_iter", side_effect=lambda *a, **k: iter([old_proc])):
            pub.tick(now=10.0)
            old_proc._user_time = 51.0  # 1.0s CPU over 1.0s wall = 100.0%
            pub.tick(now=11.0)

        top_cpu_before, _, _ = pub.get_layer2_snapshot(top_n=5, include_top_ram_fds=False)
        self.assertEqual(top_cpu_before[0]["name"], "old_burner")
        self.assertAlmostEqual(top_cpu_before[0]["cpu_peak"], 100.0, places=2)

        # PID 4242 exits and a new process immediately reuses PID 4242 with a new create_time
        reused_proc = _FakeProc(pid=4242, name="new_helper", create_time=1012.0, user_time=0.05, rss_mb=32.0)
        with patch("psutil.process_iter", side_effect=lambda *a, **k: iter([reused_proc])):
            # First observation of (4242, 1012.0): must establish fresh 0.0% baseline and evict (4242, 1000.0)
            pub.tick(now=12.0)
            top_cpu_reset, top_mem_reset, states_reset = pub.get_layer2_snapshot(top_n=5, include_top_ram_fds=False)
            self.assertEqual(list(states_reset.keys()), [(4242, 1012.0)])
            self.assertEqual(top_cpu_reset[0]["name"], "new_helper")
            self.assertEqual(top_cpu_reset[0]["cpu_peak"], 0.0)
            self.assertEqual(top_mem_reset[0]["ram_peak"], 32.0)

            # Next 1.0s tick: 0.12s CPU delta -> 12.0%
            reused_proc._user_time = 0.17
            pub.tick(now=13.0)
            top_cpu_after, _, _ = pub.get_layer2_snapshot(top_n=5, include_top_ram_fds=False)
            self.assertAlmostEqual(top_cpu_after[0]["cpu_peak"], 12.0, places=2)

        # Also verify offline ProcessMonitor resets baseline on PID reuse
        mon = ProcessMonitor(total_cores=4)
        p_a = _FakeProc(pid=777, name="first_proc", create_time=200.0, user_time=10.0, rss_mb=100.0)
        with patch("psutil.process_iter", side_effect=lambda *a, **k: iter([p_a])), \
             patch("collectors.process_monitor.time.monotonic", side_effect=[1.0, 1.0, 2.0, 2.0]), \
             patch("collectors.process_monitor.time.sleep", lambda _s: None):
            p_a._user_time = 10.5
            res1 = mon.sample(top_n=5, min_interval_sec=0.1)
            self.assertEqual(res1[0]["name"], "first_proc")

        p_b = _FakeProc(pid=777, name="reused_proc", create_time=205.0, user_time=0.01, rss_mb=20.0)
        with patch("psutil.process_iter", side_effect=lambda *a, **k: iter([p_b])), \
             patch("collectors.process_monitor.time.monotonic", side_effect=[3.0, 3.0]):
            res2 = mon.sample(top_n=5, min_interval_sec=0.1)
            self.assertEqual(res2[0]["name"], "reused_proc")
            self.assertEqual(res2[0]["cpu_percent"], 0.0)
            self.assertEqual(list(mon._tracked.keys()), [(777, 205.0)])

        # Verify in-place psutil._pmap cached Process stale _ctime detection
        class _StaleImpl:
            _ctime = 100.0
            @staticmethod
            def _parse_stat_file():
                # 25000 jiffies / 100 Hz = 250.0s != 100.0s -> reused!
                return {"create_time": b"25000"}

        class _StaleCachedWrapper:
            pid = 8888
            _proc = _StaleImpl()

        fresh_replacement = _FakeProc(pid=8888, name="fresh", create_time=9999.0, user_time=0.0)
        fake_psutil = type(
            "FakePsutil",
            (),
            {
                "_pslinux": type("FakePsLinux", (), {"CLOCK_TICKS": 100}),
                "_pmap": {8888: _StaleCachedWrapper()},
                "Process": staticmethod(lambda _pid: fresh_replacement),
            },
        )
        resolved_proc, resolved_ct = _extract_proc_and_create_time(_StaleCachedWrapper(), fake_psutil)
        self.assertIs(resolved_proc, fresh_replacement)
        self.assertEqual(resolved_ct, 9999.0)
        self.assertIs(fake_psutil._pmap[8888], fresh_replacement)

    def test_04_layer1_merged_single_sweep_and_self_noise_exclusion_parity(self):
        """Layer 1 merges process sweeps into 1 pass and preserves _is_excluded_process self-noise filtering."""
        procs = [
            _FakeProc(pid=101, name="cognios-daemon", create_time=1.0, user_time=5.0, rss_mb=200.0, status=psutil.STATUS_RUNNING, num_threads=6, invol_ctx=50),
            _FakeProc(pid=102, name="streamlit", create_time=1.0, user_time=3.0, rss_mb=300.0, status=psutil.STATUS_SLEEPING, num_threads=8, invol_ctx=40),
            _FakeProc(pid=103, name="chrome_crashpad_handler", create_time=1.0, user_time=1.0, rss_mb=150.0, status=psutil.STATUS_SLEEPING, num_threads=2, invol_ctx=10),
            _FakeProc(pid=104, name="gcc", create_time=1.0, user_time=10.0, rss_mb=512.0, status=psutil.STATUS_RUNNING, num_threads=4, invol_ctx=120),
            _FakeProc(pid=105, name="io_worker", create_time=1.0, user_time=0.0, rss_mb=1.0, status=psutil.STATUS_DISK_SLEEP, num_threads=1, invol_ctx=5),
            _FakeProc(pid=106, name="defunct_child", create_time=1.0, user_time=0.0, rss_mb=0.0, status=psutil.STATUS_ZOMBIE, num_threads=1, invol_ctx=0),
        ]

        iter_calls = {"count": 0}
        def counting_iter(*_a, **_k):
            iter_calls["count"] += 1
            return iter(procs)

        pub = get_process_publisher()
        pub.reset()
        with patch("psutil.process_iter", side_effect=counting_iter):
            m1 = layer1_system.collect_layer1_metrics()
            self.assertEqual(iter_calls["count"], 1)  # Single pass instead of 2!
            procs[3]._user_time += 0.80  # gcc burns 80% CPU over 1s
            procs[3]._invol_ctx += 30
            time.sleep(0.05)
            snap2 = pub.tick(now=pub._latest_mono + 1.0, collect_layer1_status=True)
            m2 = layer1_system.collect_layer1_metrics(process_snapshot=snap2)

        # Total process counts include all 6 processes regardless of _is_excluded_process
        self.assertEqual(m2["total_processes"], 6)
        self.assertEqual(m2["running_processes"], 2)
        self.assertEqual(m2["sleeping_processes"], 2)
        self.assertEqual(m2["uninterruptible_d_state_count"], 1)
        self.assertEqual(m2["zombie_processes"], 1)

        # Self-noise excluded from process_data, num_threads, and invol_by_pid
        proc_names = [entry[0] for entry in m2["process_data"]]
        self.assertIn("gcc", proc_names)
        self.assertNotIn("cognios-daemon", proc_names)
        self.assertNotIn("streamlit", proc_names)
        self.assertNotIn("chrome_crashpad_handler", proc_names)
        # Only non-excluded processes (gcc=4, io_worker=1, defunct_child=1) contribute to num_threads
        self.assertEqual(sum(m2["num_threads"]), 6)
        self.assertIsNotNone(m1)

    def test_05_concurrent_daemon_5_sweeps_per_5s_and_1core_burner_no_aliasing(self):
        """Concurrent daemon threads run ~5 /proc sweeps per 5s and keep a 1-core burner within 95%-105% cpu_peak."""
        burner_code = (
            "import os\n"
            "try:\n"
            "    cores = sorted(os.sched_getaffinity(0))\n"
            "    if cores:\n"
            "        os.sched_setaffinity(0, {cores[0]})\n"
            "except Exception:\n"
            "    pass\n"
            "while True:\n"
            "    pass\n"
        )
        burner = subprocess.Popen([sys.executable, "-c", burner_code])
        try:
            # Give burner 0.25s to hit steady 100% 1-core execution
            time.sleep(0.25)

            with tempfile.TemporaryDirectory() as tmpdir:
                temp_db = os.path.join(tmpdir, "daemon_telem.db")
                temp_bb = os.path.join(tmpdir, "daemon_bb.db")
                db.ensure_wal_mode(temp_db)

                sweep_timestamps: list[float] = []
                sweep_lock = threading.Lock()
                real_process_iter = psutil.process_iter

                def counting_process_iter(*args, **kwargs):
                    with sweep_lock:
                        sweep_timestamps.append(time.monotonic())
                    return real_process_iter(*args, **kwargs)

                stop_event = threading.Event()
                l2_committed = threading.Event()
                sweep_interval = 0.35
                pub = ProcessSnapshotPublisher(interval_sec=sweep_interval, window_ticks=5)
                orig_write_layer2 = cognios_as_daemon.write_layer2

                def spy_write_layer2(c, tc, tm):
                    orig_write_layer2(c, tc, tm)
                    l2_committed.set()

                with patch.object(cognios_as_daemon, "DB_PATH", temp_db), \
                     patch.object(db, "DB_PATH", temp_db), \
                     patch.object(
                         cognios_as_daemon,
                         "create_layer2_connection",
                         lambda: db.create_layer2_connection(temp_db),
                     ), \
                     patch.object(cognios_as_daemon, "write_layer2", side_effect=spy_write_layer2), \
                     patch("blackbox.recorder.BLACKBOX_DB_PATH", temp_bb), \
                     patch.object(cognios_as_daemon, "notify", lambda *_a, **_k: None), \
                     patch.object(cognios_as_daemon, "notify_critical", lambda *_a, **_k: None), \
                     patch.object(cognios_as_daemon, "apply_policy", return_value=[]), \
                     patch("psutil.process_iter", side_effect=counting_process_iter):

                    pub.start(stop_event)
                    t_l1 = threading.Thread(
                        target=cognios_as_daemon.run_layer1_loop,
                        args=(stop_event, pub, sweep_interval),
                        daemon=True,
                    )
                    t_l2 = threading.Thread(
                        target=cognios_as_daemon.run_layer2_loop,
                        args=(stop_event, 1.0, pub, 5 * sweep_interval + 0.15),
                        daemon=True,
                    )
                    t_fo = threading.Thread(
                        target=cognios_as_daemon.run_rule_engine_loop,
                        args=(stop_event, pub, 2 * sweep_interval),
                        daemon=True,
                    )

                    window_start = time.monotonic()
                    t_l1.start()
                    t_l2.start()
                    t_fo.start()

                    # Wait deterministically on the 5-tick Layer 2 commit barrier (instead of 5.35s blind sleep)
                    self.assertTrue(
                        l2_committed.wait(timeout=3.0),
                        "Layer 2 daemon did not commit snapshot within 3.0s",
                    )
                    window_end = window_start + (5 * sweep_interval)

                    top_cpu, _, _ = pub.get_layer2_snapshot(top_n=30, include_top_ram_fds=False)

                    stop_event.set()
                    pub.stop(timeout=2.0)
                    t_l1.join(timeout=2.0)
                    t_l2.join(timeout=2.0)
                    t_fo.join(timeout=2.0)

                # 1. Verify /proc sweeps over the 5-tick window match ~5 sweeps (no 2x+ polling)
                steady_sweeps = [t for t in sweep_timestamps if window_start < t <= window_end + 0.15]
                self.assertGreaterEqual(len(steady_sweeps), 4)
                self.assertLessEqual(
                    len(steady_sweeps),
                    6,
                    f"Expected ~5 sweeps over {5 * sweep_interval:.2f}s, got {len(steady_sweeps)}",
                )

                # 2. Verify steady 1-core burner cpu_peak is within 95%..105% (no 207.6% psutil._pmap aliasing)
                burner_rows = [p for p in top_cpu if p["pid"] == burner.pid]
                self.assertEqual(len(burner_rows), 1, f"Burner PID {burner.pid} missing from Layer 2 snapshot")
                burner_peak = burner_rows[0]["cpu_peak"]
                self.assertGreaterEqual(
                    burner_peak,
                    95.0,
                    f"Expected 1-core burner cpu_peak >= 95%, got {burner_peak}%",
                )
                self.assertLessEqual(
                    burner_peak,
                    105.0,
                    f"Expected 1-core burner cpu_peak <= 105% (no 2x aliasing), got {burner_peak}%",
                )

                # 3. Verify SQLite tables received rows with intact schemas
                conn = sqlite3.connect(temp_db)
                l1_count = conn.execute("SELECT COUNT(*) FROM layer1_sys").fetchone()[0]
                l2_count = conn.execute("SELECT COUNT(*) FROM layer2_proc").fetchone()[0]
                wl_count = conn.execute("SELECT COUNT(*) FROM workload_events").fetchone()[0]
                conn.close()
                self.assertGreaterEqual(l1_count, 4)
                self.assertGreaterEqual(l2_count, 1)
                self.assertGreaterEqual(wl_count, 2)
        finally:
            burner.terminate()
            try:
                burner.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                burner.kill()

    def test_06_rule_engine_2s_cadence_and_attribution_inputs(self):
        """run_rule_engine_loop evaluates every 2.0s (+/- 0.3s) and passes cpu_percent and memory_rss_mb to attribution."""
        gcc_proc = _FakeProc(pid=5555, name="gcc", create_time=3000.0, user_time=20.0, rss_mb=256.0)
        pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        with patch("psutil.process_iter", side_effect=lambda *a, **k: iter([gcc_proc])):
            pub.tick(now=100.0)
            gcc_proc._user_time = 20.75  # 75.0% CPU
            pub.tick(now=101.0)

        notifier.update_metrics({
            "timestamp": "2026-12-05T10:00:00.000000+00:00",
            "cpu_usage_percent": 80.0,
            "memory_used": 2048 * 1024 * 1024,
            "core_count": 1,
        })

        eval_interval = 0.20
        self.assertEqual(
            inspect.signature(cognios_as_daemon.run_rule_engine_loop).parameters["eval_interval"].default,
            2.0,
        )
        log_times: list[float] = []
        done_event = threading.Event()
        captured_procs: list[list[dict]] = []
        attribution_calls: list[tuple[float, float]] = []

        real_evaluate = cognios_as_daemon.evaluate
        real_cpu_attr = focusos_attribution.compute_cpu_attribution
        real_ram_attr = focusos_attribution.compute_ram_attribution

        def spy_evaluate(processes, system_metrics, **kwargs):
            captured_procs.append(list(processes))
            # Force pure-Python attribution call path in spy to verify exact inputs
            comp_procs = [p for p in processes if p.get("name") == "gcc"]
            if comp_procs:
                c_val = real_cpu_attr(comp_procs[0]["cpu_percent"], system_metrics["cpu_usage_percent"], total_cores=1)
                r_val = real_ram_attr(comp_procs[0]["memory_rss_mb"], system_metrics["memory_used"])
                attribution_calls.append((c_val, r_val))
            return real_evaluate(processes, system_metrics, **kwargs)

        class _TimingHandler(logging.Handler):
            def emit(self, record):
                if "FocusOS State:" in record.getMessage():
                    log_times.append(time.monotonic())
                    if len(log_times) >= 3:
                        done_event.set()

        focus_logger = cognios_as_daemon.get_layer_logger("focusos")
        handler = _TimingHandler()
        focus_logger.addHandler(handler)

        stop_event = threading.Event()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                temp_db = os.path.join(tmpdir, "rule_cadence.db")
                with patch.object(cognios_as_daemon, "DB_PATH", temp_db), \
                     patch.object(cognios_as_daemon, "evaluate", side_effect=spy_evaluate), \
                     patch.object(cognios_as_daemon, "apply_policy", return_value=[]), \
                     patch.object(cognios_as_daemon, "notify", lambda *_a, **_k: None):

                    t = threading.Thread(
                        target=cognios_as_daemon.run_rule_engine_loop,
                        args=(stop_event, pub, eval_interval),
                        daemon=True,
                    )
                    t.start()
                    self.assertTrue(
                        done_event.wait(timeout=2.0),
                        f"Expected >=3 evaluations within 2.0s, got {len(log_times)}",
                    )
                    stop_event.set()
                    t.join(timeout=2.0)
        finally:
            focus_logger.removeHandler(handler)

        # Must complete 3 evaluations cleanly at eval_interval cadence without blocking
        self.assertGreaterEqual(len(log_times), 3, f"Expected >=3 evaluations, got {len(log_times)}")
        intervals = [log_times[i + 1] - log_times[i] for i in range(len(log_times) - 1)]
        for dt in intervals:
            self.assertAlmostEqual(dt, eval_interval, delta=0.10, msg=f"Rule engine cadence drifted to {dt:.3f}s")

        self.assertTrue(len(captured_procs) >= 3)
        gcc_entry = next(p for p in captured_procs[0] if p["name"] == "gcc")
        self.assertAlmostEqual(gcc_entry["cpu_percent"], 75.0, places=2)
        self.assertAlmostEqual(gcc_entry["memory_rss_mb"], 256.0, places=2)
        self.assertTrue(len(attribution_calls) >= 3)
        self.assertAlmostEqual(attribution_calls[0][0], round(75.0 / 80.0, 4), places=4)
        self.assertAlmostEqual(attribution_calls[0][1], round(256.0 / 2048.0, 4), places=4)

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
