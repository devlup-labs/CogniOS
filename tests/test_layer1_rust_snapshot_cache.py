"""
Verification suite for Rust /proc + /sys Layer 1 telemetry parsing, Mutex-guarded
monotonic deltas (py.allow_threads), atomic cached snapshots, and zero-redundant-sweep
consumption in cognios_as_daemon.py (Loop 3) and dashboard/data_provider.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import psutil

import cognios_as_daemon
import collectors.layer1_system as l1
from collectors.process_monitor import ProcessSnapshotPublisher
import dashboard.data_provider as dp
import db
from focusos.kernel import force_python_fallback, get_rust_kernel, is_rust_kernel_active
import notifier
from utils.helpers import format_utc_iso, rate_mb_s


def _write_proc_sys_fixture(
    proc_root: str,
    sys_root: str,
    *,
    user: int,
    nice: int,
    system: int,
    idle: int,
    iowait: int,
    irq: int,
    softirq: int,
    steal: int,
    ctxt: int,
    procs_running: int,
    allocstall_normal: int,
    allocstall_movable: int,
    pgmajfault: int,
    pswpin: int,
    pswpout: int,
    retrans_segs: int,
    open_fds: int,
    tcp_sockets: int,
    udp_sockets: int,
    throttle_cpu0: int,
    throttle_cpu1: int,
    disk_rcnt: int,
    disk_rsec: int,
    disk_rtime: int,
    disk_wcnt: int,
    disk_wsec: int,
    disk_wtime: int,
    net_rx_bytes: int,
    net_tx_bytes: int,
    cpu_psi_some: float = 1.25,
    mem_psi_some: float = 2.50,
    mem_psi_full: float = 0.75,
    io_psi_some: float = 3.10,
    io_psi_full: float = 0.45,
) -> None:
    os.makedirs(os.path.join(proc_root, "pressure"), exist_ok=True)
    os.makedirs(os.path.join(proc_root, "net"), exist_ok=True)
    os.makedirs(os.path.join(proc_root, "sys", "fs"), exist_ok=True)
    for cpu_idx in (0, 1):
        os.makedirs(
            os.path.join(sys_root, "devices", "system", "cpu", f"cpu{cpu_idx}", "thermal_throttle"),
            exist_ok=True,
        )
        os.makedirs(
            os.path.join(sys_root, "devices", "system", "cpu", f"cpu{cpu_idx}", "cpufreq"),
            exist_ok=True,
        )
    os.makedirs(os.path.join(sys_root, "block", "sda"), exist_ok=True)

    with open(os.path.join(proc_root, "stat"), "w") as f:
        f.write(
            f"cpu  {user} {nice} {system} {idle} {iowait} {irq} {softirq} {steal} 0 0\n"
            f"cpu0 {user // 2} {nice // 2} {system // 2} {idle // 2} {iowait // 2} {irq // 2} {softirq // 2} {steal // 2} 0 0\n"
            f"cpu1 {user - user // 2} {nice - nice // 2} {system - system // 2} {idle - idle // 2} {iowait - iowait // 2} {irq - irq // 2} {softirq - softirq // 2} {steal - steal // 2} 0 0\n"
            f"ctxt {ctxt}\n"
            f"procs_running {procs_running}\n"
        )

    with open(os.path.join(proc_root, "pressure", "cpu"), "w") as f:
        f.write(f"some avg10={cpu_psi_some:.2f} avg60=0.50 avg300=0.25 total=1000\n")
    with open(os.path.join(proc_root, "pressure", "memory"), "w") as f:
        f.write(
            f"some avg10={mem_psi_some:.2f} avg60=1.00 avg300=0.50 total=2000\n"
            f"full avg10={mem_psi_full:.2f} avg60=0.20 avg300=0.10 total=500\n"
        )
    with open(os.path.join(proc_root, "pressure", "io"), "w") as f:
        f.write(
            f"some avg10={io_psi_some:.2f} avg60=1.10 avg300=0.40 total=3000\n"
            f"full avg10={io_psi_full:.2f} avg60=0.15 avg300=0.05 total=400\n"
        )

    with open(os.path.join(proc_root, "vmstat"), "w") as f:
        f.write(
            f"allocstall_normal {allocstall_normal}\n"
            f"allocstall_movable {allocstall_movable}\n"
            f"pgmajfault {pgmajfault}\n"
            f"pswpin {pswpin}\n"
            f"pswpout {pswpout}\n"
        )

    with open(os.path.join(proc_root, "net", "snmp"), "w") as f:
        f.write(
            "Tcp: RtoAlgorithm ActiveOpens RetransSegs OutRsts\n"
            f"Tcp: 1 50 {retrans_segs} 2\n"
        )

    with open(os.path.join(proc_root, "sys", "fs", "file-nr"), "w") as f:
        f.write(f"{open_fds} 0 100000\n")

    hdr = "  sl  local_address rem_address st\n"
    row = "   0: 0100007F:1F90 00000000:0000 0A\n"
    with open(os.path.join(proc_root, "net", "tcp"), "w") as f:
        f.write(hdr + row * tcp_sockets)
    with open(os.path.join(proc_root, "net", "udp"), "w") as f:
        f.write(hdr + row * udp_sockets)

    with open(
        os.path.join(sys_root, "devices", "system", "cpu", "cpu0", "thermal_throttle", "core_throttle_count"),
        "w",
    ) as f:
        f.write(f"{throttle_cpu0}\n")
    with open(
        os.path.join(sys_root, "devices", "system", "cpu", "cpu1", "thermal_throttle", "core_throttle_count"),
        "w",
    ) as f:
        f.write(f"{throttle_cpu1}\n")
    with open(
        os.path.join(sys_root, "devices", "system", "cpu", "cpu0", "cpufreq", "scaling_cur_freq"),
        "w",
    ) as f:
        f.write("2400000\n")
    with open(
        os.path.join(sys_root, "devices", "system", "cpu", "cpu1", "cpufreq", "scaling_cur_freq"),
        "w",
    ) as f:
        f.write("2600000\n")

    with open(os.path.join(proc_root, "meminfo"), "w") as f:
        f.write(
            "MemTotal:       16384000 kB\n"
            "MemFree:         4096000 kB\n"
            "MemAvailable:    8192000 kB\n"
            "Buffers:          512000 kB\n"
            "Cached:          2048000 kB\n"
            "SReclaimable:     512000 kB\n"
            "SwapTotal:       4096000 kB\n"
            "SwapFree:        3072000 kB\n"
        )

    with open(os.path.join(proc_root, "loadavg"), "w") as f:
        f.write("1.25 0.90 0.75 2/300 1234\n")

    with open(os.path.join(proc_root, "diskstats"), "w") as f:
        f.write(
            f"   8       0 sda {disk_rcnt} 0 {disk_rsec} {disk_rtime} {disk_wcnt} 0 {disk_wsec} {disk_wtime} 0 0 0\n"
            f"   8       1 sda1 {disk_rcnt} 0 {disk_rsec} {disk_rtime} {disk_wcnt} 0 {disk_wsec} {disk_wtime} 0 0 0\n"
        )

    with open(os.path.join(proc_root, "net", "dev"), "w") as f:
        f.write(
            "Inter-|   Receive |  Transmit\n"
            " face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop fifo colls carrier compressed\n"
            f"  eth0: {net_rx_bytes} 100 1 2 0 0 0 0 {net_tx_bytes} 80 3 4 0 0 0 0\n"
        )


class TestLayer1RustSnapshotCache(unittest.TestCase):
    def setUp(self):
        l1.clear_layer1_snapshot_cache()
        dp.clear_dashboard_caches()

    def tearDown(self):
        l1.clear_layer1_snapshot_cache()
        dp.clear_dashboard_caches()

    def test_01_rust_fixture_1e6_parity_and_counter_reset_clamping(self):
        """RustLayer1Collector matches Python reference formulas within 1e-6 across multi-tick /proc + /sys fixtures."""
        self.assertTrue(is_rust_kernel_active(), "focusos_kernel Rust extension must be active")
        kernel = get_rust_kernel()

        with tempfile.TemporaryDirectory() as tmpdir:
            proc_root = os.path.join(tmpdir, "proc")
            sys_root = os.path.join(tmpdir, "sys")
            collector = kernel.RustLayer1Collector(proc_root=proc_root, sys_root=sys_root, clk_tck=100.0, cores=2)

            # Tick 0 (t=10.0s)
            _write_proc_sys_fixture(
                proc_root, sys_root,
                user=1000, nice=50, system=500, idle=8000, iowait=100, irq=20, softirq=30, steal=10,
                ctxt=50000, procs_running=4,
                allocstall_normal=10, allocstall_movable=20, pgmajfault=100, pswpin=100, pswpout=50,
                retrans_segs=40, open_fds=1200, tcp_sockets=8, udp_sockets=3,
                throttle_cpu0=3, throttle_cpu1=2,
                disk_rcnt=100, disk_rsec=10000, disk_rtime=500,
                disk_wcnt=200, disk_wsec=20000, disk_wtime=800,
                net_rx_bytes=1_000_000, net_tx_bytes=500_000,
            )
            t0 = collector.sample(
                invol_by_pid=[(101, 1000.0, 50), (202, 2000.0, 10)],
                now_mono=10.0,
                prime_interval_sec=0.0,
            )
            self.assertEqual(t0["seq"], 1)
            self.assertIsNone(t0["direct_reclaim_rate"])
            self.assertIsNone(t0["major_page_fault_rate"])
            self.assertIsNone(t0["tcp_retrans_rate"])
            self.assertIsNone(t0["thermal_throttling_events"])
            self.assertIsNone(t0["involuntary_context_switch_rate"])
            self.assertAlmostEqual(t0["nr_running_per_core"], 4 / 2, delta=1e-6)
            self.assertAlmostEqual(t0["cpu_current_freq"], 2500.0, delta=1e-6)
            self.assertAlmostEqual(t0["udp_tcp_ratio"], round(3 / 8, 4), delta=1e-6)

            # Tick 1 (t=12.5s, dt=2.5s)
            dt = 2.5
            _write_proc_sys_fixture(
                proc_root, sys_root,
                user=1120, nice=60, system=540, idle=8200, iowait=150, irq=25, softirq=35, steal=15,
                ctxt=55000, procs_running=6,
                allocstall_normal=15, allocstall_movable=25, pgmajfault=130, pswpin=104, pswpout=306,
                retrans_segs=55, open_fds=1350, tcp_sockets=8, udp_sockets=3,
                throttle_cpu0=6, throttle_cpu1=4,
                disk_rcnt=120, disk_rsec=14096, disk_rtime=580,
                disk_wcnt=230, disk_wsec=28192, disk_wtime=920,
                net_rx_bytes=1_000_000 + 2 * 1024 * 1024, net_tx_bytes=500_000 + 1 * 1024 * 1024,
            )
            # PID 101 kept same create_time (+35 switches), PID 202 reused with new create_time (ignored!)
            t1 = collector.sample(
                invol_by_pid=[(101, 1000.0, 85), (202, 2099.0, 999)],
                now_mono=10.0 + dt,
                prime_interval_sec=0.0,
            )
            self.assertEqual(t1["seq"], 2)

            # Pure-Python reference expectations
            d_user = (1120 + 60) - (1000 + 50)
            d_sys = (540 + 25 + 35) - (500 + 20 + 30)
            d_steal = 15 - 10
            d_idle = 8200 - 8000
            d_iowait = 150 - 100
            d_busy = d_user + d_sys + d_steal
            d_total = d_busy + d_idle + d_iowait

            expected = {
                "cpu_usage_percent": round((d_busy / d_total) * 100.0, 2),
                "cpu_iowait_percent": (d_iowait / d_total) * 100.0,
                "cpu_user_time": 1120 / 100.0,
                "cpu_system_time": 540 / 100.0,
                "cpu_idle_time": 8200 / 100.0,
                "cpu_iowait_time": 150 / 100.0,
                "cpu_busy_time": (1120 + 540) / 100.0,
                "nr_running_per_core": 6 / 2.0,
                "direct_reclaim_rate": ((15 + 25) - (10 + 20)) / dt,
                "major_page_fault_rate": (130 - 100) / dt,
                "swap_out_rate": rate_mb_s(306 * 4096, 50 * 4096, dt),
                "tcp_retrans_rate": (55 - 40) / dt,
                "thermal_throttling_events": ((6 + 4) - (3 + 2)) / dt,
                "involuntary_context_switch_rate": (85 - 50) / dt,
                "disk_read": rate_mb_s(14096 * 512, 10000 * 512, dt),
                "disk_write": rate_mb_s(28192 * 512, 20000 * 512, dt),
                "io_latency": ((580 - 500) + (920 - 800)) / ((120 - 100) + (230 - 200)),
                "net_rate_mb_s": rate_mb_s(
                    1_000_000 + 2 * 1024 * 1024, 1_000_000, dt
                ) + rate_mb_s(500_000 + 1024 * 1024, 500_000, dt),
                "cpu_psi_some_avg10": 1.25,
                "memory_psi_some_avg10": 2.50,
                "memory_psi_full_avg10": 0.75,
                "io_psi_some_avg10": 3.10,
                "io_psi_full_avg10": 0.45,
                "memory_percent": 50.0,
                "swap_percent": 25.0,
                "load_avg1": 1.25,
                "load_avg5": 0.90,
                "load_avg15": 0.75,
            }
            for key, exp_val in expected.items():
                self.assertIsNotNone(t1[key], f"Missing key {key}")
                self.assertAlmostEqual(
                    t1[key],
                    exp_val,
                    delta=1e-6,
                    msg=f"1e-6 parity mismatch on {key}: rust={t1[key]} vs py={exp_val}",
                )

            # Tick 2: counter reset clamps monotonic deltas to 0.0 (never negative)
            _write_proc_sys_fixture(
                proc_root, sys_root,
                user=10, nice=0, system=5, idle=100, iowait=0, irq=0, softirq=0, steal=0,
                ctxt=100, procs_running=1,
                allocstall_normal=0, allocstall_movable=0, pgmajfault=0, pswpin=0, pswpout=0,
                retrans_segs=0, open_fds=100, tcp_sockets=2, udp_sockets=1,
                throttle_cpu0=0, throttle_cpu1=0,
                disk_rcnt=1, disk_rsec=1, disk_rtime=0,
                disk_wcnt=1, disk_wsec=1, disk_wtime=0,
                net_rx_bytes=0, net_tx_bytes=0,
            )
            t2 = collector.sample(
                invol_by_pid=[(101, 1000.0, 0)],
                now_mono=14.0,
                prime_interval_sec=0.0,
            )
            for rate_key in (
                "direct_reclaim_rate",
                "major_page_fault_rate",
                "swap_out_rate",
                "tcp_retrans_rate",
                "thermal_throttling_events",
                "involuntary_context_switch_rate",
                "disk_read",
                "disk_write",
                "io_latency",
                "net_rate_mb_s",
            ):
                self.assertEqual(t2[rate_key], 0.0, f"Reset counter {rate_key} must clamp to 0.0")

            # Cached snapshot freshness check
            cached_fresh = collector.get_cached(max_age_sec=5.0, now_mono=16.0)
            self.assertIsNotNone(cached_fresh)
            self.assertEqual(cached_fresh["seq"], 3)
            self.assertIsNone(collector.get_cached(max_age_sec=1.0, now_mono=16.0))

    def test_02_exact_public_dict_keys_rust_vs_python_fallback(self):
        """collect_layer1_metrics returns identical public dict keys under Rust and pure-Python fallback."""
        pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        snap = pub.tick(collect_layer1_status=True)

        rs_metrics = l1.collect_layer1_metrics(process_snapshot=snap)
        with force_python_fallback():
            py_metrics = l1.collect_layer1_metrics(process_snapshot=snap)

        self.assertEqual(set(rs_metrics.keys()), set(py_metrics.keys()))
        self.assertEqual(len(rs_metrics), len(py_metrics))

        # Both Rust atomic store and Python snapshot cache are populated
        cached_py = l1.get_cached_layer1_snapshot(max_age_sec=5.0)
        self.assertIsNotNone(cached_py)
        self.assertEqual(set(cached_py.keys()), set(py_metrics.keys()))

        kernel = get_rust_kernel()
        cached_rs = kernel.get_cached_linux_layer1_rs(max_age_sec=5.0)
        self.assertIsNotNone(cached_rs)
        self.assertGreaterEqual(cached_rs["seq"], 1)

    def test_03_concurrent_threads_mutex_and_atomic_snapshot_safety(self):
        """Concurrent threads calling collect_layer1_metrics and get_cached_layer1_snapshot remain thread-safe."""
        pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        snap = pub.tick(collect_layer1_status=True)

        errors: list[Exception] = []
        results: list[dict] = []
        res_lock = threading.Lock()

        def worker():
            try:
                for _ in range(4):
                    m = l1.collect_layer1_metrics(process_snapshot=snap)
                    c = l1.get_cached_layer1_snapshot(max_age_sec=5.0)
                    with res_lock:
                        results.append(m)
                        if c is None:
                            raise AssertionError("Cached snapshot must be available immediately after collection")
            except Exception as exc:
                with res_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 16)
        for m in results:
            self.assertGreaterEqual(m["cpu_usage_percent"], 0.0)
            self.assertLessEqual(m["cpu_usage_percent"], 100.0)
            for rk in ("direct_reclaim_rate", "major_page_fault_rate", "tcp_retrans_rate", "swap_out_rate"):
                if m[rk] is not None:
                    self.assertGreaterEqual(m[rk], 0.0)

    def test_04_daemon_loop3_consumes_atomic_cached_snapshot_without_redundant_sweep(self):
        """cognios_as_daemon.run_rule_engine_loop consumes atomic Layer 1 snapshot cache with 0 collect_layer1_metrics calls."""
        l1.publish_layer1_snapshot(
            {
                "timestamp": format_utc_iso(datetime.now(timezone.utc)),
                "cpu_usage_percent": 42.5,
                "memory_used": 4 * 1024 * 1024 * 1024,
                "memory_percent": 25.0,
                "total_processes": 120,
                "running_processes": 2,
            }
        )

        pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        pub.tick(collect_layer1_status=True)

        stop_event = threading.Event()
        seen_sys: list[dict] = []

        def spy_evaluate(procs, sys_metrics, **kwargs):
            seen_sys.append(dict(sys_metrics))
            stop_event.set()
            return {}

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = os.path.join(tmpdir, "loop3.db")
            with patch.object(cognios_as_daemon, "DB_PATH", temp_db), \
                 patch.object(cognios_as_daemon, "get_latest_metrics", return_value=None), \
                 patch.object(
                     cognios_as_daemon,
                     "collect_layer1_metrics",
                     side_effect=AssertionError("Loop 3 must not run redundant collect_layer1_metrics sweep"),
                 ), \
                 patch.object(cognios_as_daemon, "evaluate", side_effect=spy_evaluate), \
                 patch.object(cognios_as_daemon, "apply_policy", return_value=[]), \
                 patch.object(cognios_as_daemon, "notify", lambda *_a, **_k: None):
                cognios_as_daemon.run_rule_engine_loop(stop_event, publisher=pub, eval_interval=0.2)

        self.assertEqual(len(seen_sys), 1)
        self.assertAlmostEqual(seen_sys[0]["cpu_usage_percent"], 42.5, delta=1e-6)
        self.assertAlmostEqual(seen_sys[0]["memory_used"], 4096.0, delta=1e-6)

    def test_05_dashboard_consumes_cached_snapshot_and_fresh_db_without_redundant_sweeps(self):
        """dashboard/data_provider.get_live_system_metrics uses cached snapshot or fresh layer1_sys DB rows before live sweeps."""
        expected_keys = {
            "timestamp",
            "cpu_pct",
            "cpu_sample_valid",
            "cpu_sample_interval",
            "cpu_user_pct",
            "cpu_sys_pct",
            "cpu_idle_pct",
            "cpu_iowait_pct",
            "memory_pct",
            "memory_used_gb",
            "memory_total_gb",
            "load_avg1",
            "load_avg5",
            "load_avg15",
            "disk_read_mb",
            "disk_write_mb",
            "net_in_mb",
            "net_out_mb",
            "total_procs",
            "running_procs",
            "net_interface",
        }

        # 1. Atomic in-process Layer 1 snapshot cache hit (zero psutil / /proc sweeps)
        l1.publish_layer1_snapshot(
            {
                "timestamp": format_utc_iso(datetime.now(timezone.utc)),
                "cpu_usage_percent": 33.5,
                "cpu_sample_valid": True,
                "cpu_sample_interval": 1.0,
                "cpu_iowait_percent": 1.25,
                "memory_percent": 50.0,
                "memory_used": 8 * 1024**3,
                "memory_available": 8 * 1024**3,
                "load_avg1": 1.4,
                "load_avg5": 1.2,
                "load_avg15": 1.0,
                "disk_read": 12.3,
                "disk_write": 4.7,
                "net_rate_mb_s": 2.0,
                "total_processes": 210,
                "running_processes": 3,
            },
            meta={
                "memory_total": 16 * 1024**3,
                "user_percent": 25.0,
                "system_percent": 8.5,
                "idle_percent": 66.5,
                "net_in_mbps": 10.5,
                "net_out_mbps": 5.5,
            },
        )
        with patch.object(dp, "get_active_simulation", return_value=None), \
             patch.object(dp, "sample_system_cpu", side_effect=AssertionError("sample_system_cpu must not run")), \
             patch("psutil.disk_io_counters", side_effect=AssertionError("disk_io_counters must not run")), \
             patch("psutil.net_io_counters", side_effect=AssertionError("net_io_counters must not run")), \
             patch("psutil.pids", side_effect=AssertionError("psutil.pids must not run")):
            dp.clear_dashboard_caches()
            live_from_cache = dp.get_live_system_metrics()

        self.assertEqual(set(live_from_cache.keys()), expected_keys)
        self.assertAlmostEqual(live_from_cache["cpu_pct"], 33.5, delta=1e-6)
        self.assertAlmostEqual(live_from_cache["memory_used_gb"], 8.0, delta=1e-2)
        self.assertAlmostEqual(live_from_cache["memory_total_gb"], 16.0, delta=1e-2)
        self.assertAlmostEqual(live_from_cache["net_in_mb"], 10.5, delta=1e-2)
        self.assertAlmostEqual(live_from_cache["net_out_mb"], 5.5, delta=1e-2)

        # 2. Empty snapshot cache + fresh SQLite layer1_sys rows (zero psutil / /proc sweeps)
        l1.clear_layer1_snapshot_cache()
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = os.path.join(tmpdir, "dash_l1.db")
            conn = db.create_connection(temp_db)
            now_dt = datetime.now(timezone.utc)
            ts0 = format_utc_iso(now_dt - timedelta(seconds=1.0))
            ts1 = format_utc_iso(now_dt)
            db.write_layer1(
                conn, ts0, 20.0, 2400.0, 100.0, 40.0, 800.0, 10.0, 140.0, 10000,
                40.0, 6 * 1024**3, 10 * 1024**3, 1024**3, 512 * 1024**2, 0.0, 0, 0,
                50.0, 1.0, 2.0, 100, 200, 1.0, 0.9, 0.8, 180, 2, 178, 0,
                None, None, None, 1.0, 1_000_000, 2_000_000, 10, 20, 0, 0, "[]", 500,
                cpu_iowait_percent=1.0,
            )
            db.write_layer1(
                conn, ts1, 45.0, 2500.0, 100.3, 40.15, 800.5, 10.05, 140.45, 12000,
                50.0, 8 * 1024**3, 8 * 1024**3, 1024**3, 512 * 1024**2, 0.0, 0, 0,
                50.0, 5.5, 3.2, 120, 230, 1.5, 1.2, 1.0, 190, 4, 186, 0,
                None, None, None, 1.5, 1_500_000, 3_000_000, 15, 30, 0, 0, "[]", 520,
                cpu_iowait_percent=5.0,
            )
            conn.close()

            with patch.object(dp, "DB_PATH", temp_db), \
                 patch.object(dp, "get_active_simulation", return_value=None), \
                 patch.object(dp, "sample_system_cpu", side_effect=AssertionError("sample_system_cpu must not run")), \
                 patch("psutil.disk_io_counters", side_effect=AssertionError("disk_io_counters must not run")), \
                 patch("psutil.net_io_counters", side_effect=AssertionError("net_io_counters must not run")), \
                 patch("psutil.pids", side_effect=AssertionError("psutil.pids must not run")):
                dp.clear_dashboard_caches()
                live_from_db = dp.get_live_system_metrics()

            self.assertEqual(set(live_from_db.keys()), expected_keys)
            self.assertAlmostEqual(live_from_db["cpu_pct"], 45.0, delta=1e-6)
            self.assertAlmostEqual(live_from_db["disk_read_mb"], 5.5, delta=1e-2)
            self.assertAlmostEqual(live_from_db["disk_write_mb"], 3.2, delta=1e-2)
            self.assertAlmostEqual(live_from_db["net_in_mb"], 8.0, delta=1e-2)
            self.assertAlmostEqual(live_from_db["net_out_mb"], 4.0, delta=1e-2)
            self.assertEqual(live_from_db["total_procs"], 190)
            self.assertEqual(live_from_db["running_procs"], 4)


if __name__ == "__main__":
    unittest.main()
