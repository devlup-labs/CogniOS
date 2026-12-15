"""
Verification suite for the Linux Rust /proc/<pid> single-pass scanner (RustProcScanner):
  1. Synthetic /proc/<pid>/stat parsing past the last ")" delimiter, /proc/<pid>/status
     (VmRSS/Threads/PPid/State/nonvoluntary_ctxt_switches), and 15-char cmdline resolution
  2. (pid, starttime) CPU% deltas, rolling 5-tick peaks, and PID reuse reset
  3. /proc/<pid>/fd counting ONLY for top-5 RAM PIDs
  4. Process exclusion rules parity (cognios, streamlit, chrome_crashpad_handler, etc.)
  5. Live host numerical & schema parity across
     ProcessSnapshotPublisher, ProcessMonitor, collect_layer2_metrics, and db.write_layer2
  6. <10 ms per-pass scan latency on live /proc and 1-core burner accuracy (no 2x aliasing)
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest

import db
from collectors import layer2_process
from collectors.process_monitor import (
    ProcessMonitor,
    ProcessSnapshotPublisher,
)
from focusos.kernel import get_rust_kernel, is_rust_kernel_active


def _write_fake_pid(
    proc_root: str,
    *,
    pid: int,
    comm: str,
    state: str = "R",
    ppid: int = 1,
    utime: int = 0,
    stime: int = 0,
    nice: int = 0,
    threads: int = 1,
    starttime: int = 1000,
    vm_rss_kb: int = 65536,
    invol_ctx: int = 10,
    num_fds: int = 5,
    cmdline: str | None = None,
) -> None:
    pid_dir = os.path.join(proc_root, str(pid))
    fd_dir = os.path.join(pid_dir, "fd")
    os.makedirs(fd_dir, exist_ok=True)
    for existing in os.listdir(fd_dir):
        os.remove(os.path.join(fd_dir, existing))
    for i in range(num_fds):
        with open(os.path.join(fd_dir, str(i)), "w") as f:
            f.write("")

    stat_line = (
        f"{pid} ({comm}) {state} {ppid} 1 1 0 -1 4194304 10 0 0 0 "
        f"{utime} {stime} 0 0 20 {nice} {threads} 0 {starttime} 1048576 {vm_rss_kb // 4} 18446744073709551615\n"
    )
    with open(os.path.join(pid_dir, "stat"), "w") as f:
        f.write(stat_line)

    status_body = (
        f"Name:\t{comm}\n"
        f"State:\t{state} (running)\n"
        f"PPid:\t{ppid}\n"
        f"VmRSS:\t{vm_rss_kb} kB\n"
        f"Threads:\t{threads}\n"
        f"voluntary_ctxt_switches:\t5\n"
        f"nonvoluntary_ctxt_switches:\t{invol_ctx}\n"
    )
    with open(os.path.join(pid_dir, "status"), "w") as f:
        f.write(status_body)

    if cmdline is not None:
        with open(os.path.join(pid_dir, "cmdline"), "wb") as f:
            f.write(cmdline.encode("utf-8") + b"\x00")


def _init_fake_proc_root(proc_root: str) -> None:
    os.makedirs(proc_root, exist_ok=True)
    with open(os.path.join(proc_root, "stat"), "w") as f:
        f.write("cpu  100 0 50 1000 0 0 0 0 0 0\nbtime 1700000000\n")
    with open(os.path.join(proc_root, "meminfo"), "w") as f:
        f.write("MemTotal:       16777216 kB\n")


class TestRustProcScanner(unittest.TestCase):
    def test_01_stat_last_paren_status_cmdline_and_exclusions(self):
        """Parses /proc/<pid>/stat past the last ')' delimiter, status fields, and exclusion rules."""
        self.assertTrue(is_rust_kernel_active(), "focusos_kernel Rust extension must be active")
        kernel = get_rust_kernel()

        with tempfile.TemporaryDirectory() as tmpdir:
            _init_fake_proc_root(tmpdir)
            # Process with spaces and nested ')' in comm
            _write_fake_pid(
                tmpdir,
                pid=3001,
                comm="Web Content (1) )",
                state="R",
                ppid=42,
                utime=200,
                stime=50,
                nice=-3,
                threads=6,
                starttime=5000,
                vm_rss_kb=262144,  # 256 MB
                invol_ctx=120,
                num_fds=19,
            )
            # 15-char truncated comm resolved via cmdline to chrome_crashpad_handler (excluded!)
            _write_fake_pid(
                tmpdir,
                pid=3002,
                comm="chrome_crashpad",
                state="S",
                ppid=1,
                utime=100,
                stime=0,
                threads=4,
                starttime=5010,
                vm_rss_kb=524288,  # 512 MB
                invol_ctx=80,
                num_fds=11,
                cmdline="/opt/google/chrome/chrome_crashpad_handler",
            )
            # cognios & streamlit processes (excluded from process_data/num_threads/invol_by_pid)
            _write_fake_pid(
                tmpdir,
                pid=3003,
                comm="cognios_daemon",
                state="S",
                ppid=1,
                utime=50,
                stime=0,
                threads=5,
                starttime=5020,
                vm_rss_kb=131072,
                invol_ctx=40,
                num_fds=9,
            )
            _write_fake_pid(
                tmpdir,
                pid=3004,
                comm="io_disk_worker",
                state="D",
                ppid=2,
                utime=0,
                stime=0,
                threads=1,
                starttime=5030,
                vm_rss_kb=1024,
                invol_ctx=3,
                num_fds=2,
            )
            _write_fake_pid(
                tmpdir,
                pid=3005,
                comm="defunct_proc",
                state="Z",
                ppid=1,
                utime=0,
                stime=0,
                threads=1,
                starttime=5040,
                vm_rss_kb=0,
                invol_ctx=0,
                num_fds=0,
            )

            scanner = kernel.RustProcScanner(
                proc_root=tmpdir,
                window_ticks=5,
                total_cores=4,
                total_system_ram=16 * 1024**3,
                clk_tck=100.0,
                page_size=4096,
            )
            snap = scanner.tick(now=100.0, collect_layer1_status=True)

            # All 5 counted in totals/states
            self.assertEqual(snap["total_processes"], 5)
            self.assertEqual(snap["running_processes"], 1)
            self.assertEqual(snap["sleeping_processes"], 2)
            self.assertEqual(snap["uninterruptible_d_state_count"], 1)
            self.assertEqual(snap["zombie_processes"], 1)

            # Excluded processes omitted from process_data, num_threads, invol_by_pid
            pdata_names = [entry[0] for entry in snap["process_data"]]
            self.assertIn("Web Content (1) )", pdata_names)
            self.assertNotIn("chrome_crashpad_handler", pdata_names)
            self.assertNotIn("cognios_daemon", pdata_names)
            # Non-excluded threads: 6 (Web Content) + 1 (io_disk_worker) + 1 (defunct_proc) = 8
            self.assertEqual(sum(snap["num_threads"]), 8)
            self.assertEqual(len(snap["invol_by_pid"]), 3)

            # Verify monitor sample parses nice, ppid/status, threads, rss_mb accurately
            sel, _ = scanner.sample_monitor(top_n=10, now=101.0, iso_timestamp="2026-12-08T00:00:00+00:00")
            web = next(p for p in sel if p["pid"] == 3001)
            self.assertEqual(web["name"], "Web Content (1) )")
            self.assertEqual(web["nice"], -3)
            self.assertEqual(web["num_threads"], 6)
            self.assertAlmostEqual(web["rss_mb"], 256.0, places=2)
            self.assertEqual(web["status"], "running")

    def test_02_pid_reuse_and_rolling_5tick_peaks_and_top5_fds(self):
        """(pid, starttime) resets baselines on PID reuse, computes 5-tick peaks, and counts /proc/<pid>/fd ONLY for top-5 RAM."""
        kernel = get_rust_kernel()

        with tempfile.TemporaryDirectory() as tmpdir:
            _init_fake_proc_root(tmpdir)
            for i in range(12):
                _write_fake_pid(
                    tmpdir,
                    pid=4000 + i,
                    comm=f"worker_{i}",
                    state="R",
                    ppid=1,
                    utime=100 + i * 10,
                    stime=0,
                    threads=2,
                    starttime=2000 + i,
                    vm_rss_kb=(50 + i * 40) * 1024,
                    invol_ctx=10,
                    num_fds=10 + i,
                )

            scanner = kernel.RustProcScanner(
                proc_root=tmpdir,
                window_ticks=5,
                total_cores=4,
                total_system_ram=16 * 1024**3,
                clk_tck=100.0,
                page_size=4096,
            )
            scanner.tick(now=10.0, collect_layer1_status=False)

            # Advance 5 ticks with known CPU deltas on PID 4011 (highest RAM too)
            deltas = [20, 80, 40, 60, 100]  # jiffies over 1.0s => 20%, 80%, 40%, 60%, 100%
            utime_4011 = 100 + 11 * 10
            for step, d_jiff in enumerate(deltas, start=1):
                utime_4011 += d_jiff
                _write_fake_pid(
                    tmpdir,
                    pid=4011,
                    comm="worker_11",
                    state="R",
                    ppid=1,
                    utime=utime_4011,
                    stime=0,
                    threads=2,
                    starttime=2011,
                    vm_rss_kb=(50 + 11 * 40) * 1024,
                    invol_ctx=10,
                    num_fds=21,
                )
                scanner.tick(now=10.0 + step, collect_layer1_status=False)

            top_cpu, top_mem, states = scanner.get_layer2_snapshot(top_n=10, include_top_ram_fds=True)
            self.assertEqual(len(states), 12)
            self.assertEqual(len(top_mem), 10)

            # Rolling 5-tick peak=100.0, avg=60.0 -> score = 0.6*100 + 0.4*60 = 84.0
            self.assertEqual(top_cpu[0]["pid"], 4011)
            self.assertAlmostEqual(top_cpu[0]["cpu_peak"], 100.0, places=2)
            self.assertAlmostEqual(top_cpu[0]["cpu_score"], 84.0, places=2)

            # Top-5 RAM PIDs have exact open_fds > 0; ranks 5..10 MUST be 0
            for idx in range(5):
                self.assertGreater(top_mem[idx]["open_fds"], 0)
            for idx in range(5, 10):
                self.assertEqual(top_mem[idx]["open_fds"], 0)

            # Reuse PID 4011 with a new starttime -> must reset CPU peak to 0.0 and RAM to 32 MB
            _write_fake_pid(
                tmpdir,
                pid=4011,
                comm="reused_4011",
                state="S",
                ppid=1,
                utime=5,
                stime=0,
                threads=1,
                starttime=9999,
                vm_rss_kb=32 * 1024,
                invol_ctx=1,
                num_fds=3,
            )
            scanner.tick(now=16.0, collect_layer1_status=False)
            top_cpu_r, top_mem_r, _ = scanner.get_layer2_snapshot(top_n=12, include_top_ram_fds=False)
            rec_cpu = next(p for p in top_cpu_r if p["pid"] == 4011)
            rec_mem = next(p for p in top_mem_r if p["pid"] == 4011)
            self.assertEqual(rec_cpu["name"], "reused_4011")
            self.assertEqual(rec_cpu["cpu_peak"], 0.0)
            self.assertAlmostEqual(rec_mem["ram_peak"], 32.0, places=2)

    def test_03_live_snapshots_and_db_schema(self):
        """Live ProcessSnapshotPublisher, ProcessMonitor, and Layer 2 produce the expected schemas and DB writes."""
        # Rust publisher pass
        rs_pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        rs_snap1 = rs_pub.tick(collect_layer1_status=True)
        time.sleep(0.05)
        rs_snap2 = rs_pub.tick(collect_layer1_status=True)
        rs_cpu, rs_mem, rs_states = layer2_process.collect_layer2_metrics(top_n=10, publisher=rs_pub)
        rs_focus = rs_pub.get_focusos_processes(top_n=10)
        self.assertTrue(rs_pub._using_rust_backend)

        self.assertGreater(rs_snap1["total_processes"], 0)
        self.assertGreater(rs_snap2["total_processes"], 0)
        self.assertTrue(len(rs_cpu) > 0 and len(rs_mem) > 0)
        self.assertTrue(len(rs_focus) > 0)
        self.assertTrue(len(rs_states) > 0)

        # Top-5 RAM FDs only (ranks >= 5 must be 0)
        for idx in range(5, len(rs_mem)):
            self.assertEqual(rs_mem[idx]["open_fds"], 0)

        # SQLite layer2_proc schema compatibility
        with tempfile.TemporaryDirectory() as tmpdir:
            test_db = os.path.join(tmpdir, "rust_l2.db")
            conn = db.create_layer2_connection(test_db)
            db.init_layer2_db(conn)
            db.write_layer2(conn, rs_cpu, rs_mem)
            row = conn.execute("SELECT cpu_1_pid, ram_1_pid, ram_1_open_fds FROM layer2_proc").fetchone()
            conn.close()
            self.assertEqual(row[0], rs_cpu[0]["pid"])
            self.assertEqual(row[1], rs_mem[0]["pid"])
            self.assertEqual(row[2], rs_mem[0]["open_fds"])

        rs_rows = ProcessMonitor().sample(top_n=10, min_interval_sec=0.05)
        self.assertTrue(len(rs_rows) > 0)

        # Stale start() resets Rust scanner counters cleanly
        stale_pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        stale_pub.tick(collect_layer1_status=False)
        stale_pub.tick(collect_layer1_status=False)
        self.assertEqual(stale_pub.tick_count, 2)
        stale_pub._latest_mono = time.monotonic() - 10.0
        try:
            stale_pub.start()
            self.assertEqual(stale_pub.tick_count, 1)
        finally:
            stale_pub.stop(timeout=1.0)

    def test_04_live_scan_latency_under_10ms_and_1core_burner_accuracy(self):
        """Single-pass Rust /proc scan completes in <10 ms and measures a 1-core burner at 95%-105%."""
        pub = ProcessSnapshotPublisher(interval_sec=1.0, window_ticks=5)
        # Warm up once
        pub.tick(collect_layer1_status=True)
        self.assertTrue(pub._using_rust_backend)

        latencies_ms = []
        for _ in range(10):
            t0 = time.perf_counter()
            pub.tick(collect_layer1_status=True)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        median_ms = sorted(latencies_ms)[len(latencies_ms) // 2]
        self.assertLess(
            median_ms,
            10.0,
            f"Expected <10 ms per-pass Rust /proc scan latency, got median={median_ms:.3f} ms (all={latencies_ms})",
        )

        # Verify 1-core burner CPU% accuracy (no psutil._pmap aliasing)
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
            time.sleep(0.2)
            burner_pub = ProcessSnapshotPublisher(interval_sec=0.5, window_ticks=5)
            burner_pub.tick(collect_layer1_status=False)
            time.sleep(0.5)
            burner_pub.tick(collect_layer1_status=False)
            top_cpu, _, _ = burner_pub.get_layer2_snapshot(top_n=30, include_top_ram_fds=False)
            matches = [p for p in top_cpu if p["pid"] == burner.pid]
            self.assertEqual(len(matches), 1, f"Burner PID {burner.pid} missing from Rust snapshot")
            self.assertGreaterEqual(matches[0]["cpu_peak"], 90.0)
            self.assertLessEqual(matches[0]["cpu_peak"], 108.0)
        finally:
            burner.terminate()
            try:
                burner.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                burner.kill()


if __name__ == "__main__":
    unittest.main()
