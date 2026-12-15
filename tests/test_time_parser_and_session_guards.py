"""Unit and numerical parity tests for shared UTC timestamp parsing and session guards."""

from datetime import datetime, timedelta, timezone
import inspect
import io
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

import cognios_as_daemon
import config
import dashboard.data_provider as dp
import db
from focusos.state_manager import WorkloadState, WorkloadStateManager
from os_doctor import alerts_db, featuring, llm_layer
from os_doctor.featuring import (
    ML_FEATURES as OS_DOCTOR_FEATURES,
    build_unified_vector,
    extract_and_engineer_processes,
    extract_and_engineer_sys,
    get_inference_payload_predict,
)
from os_doctor.i_forest_predict import flag_anomaly
from os_doctor.os_doctor_db import generate_linux_workload_dataframe
from utils.helpers import (
    format_local_hms,
    format_utc_iso,
    parse_utc_timestamp,
    to_utc_epoch,
)


def _reference_legacy_focusos_features(df: pd.DataFrame) -> pd.DataFrame:
    """Reference pre-consolidation FocusOS steady-state feature calculation for parity checks."""
    cpu_cores = os.cpu_count() or 4
    t_series = pd.to_datetime(df["timestamp"])
    dt = max(1.0, float((t_series.iloc[-1] - t_series.iloc[0]).total_seconds()))

    cpu_mean = float(df["cpu_usage_percent"].mean())
    cpu_max = float(df["cpu_usage_percent"].max())
    cpu_variance = float(df["cpu_usage_percent"].var(ddof=0))
    ram_mean = float(df["memory_percent"].mean())
    ram_growth_rate = float(df["memory_percent"].iloc[-1] - df["memory_percent"].iloc[0])
    swap_percent = float(df["swap_percent"].mean())

    sent_delta = float(max(0, df["net_bytes_sent"].iloc[-1] - df["net_bytes_sent"].iloc[0]))
    recv_delta = float(max(0, df["net_bytes_recv"].iloc[-1] - df["net_bytes_recv"].iloc[0]))
    sent_rate_mb = sent_delta / (1024 * 1024 * dt)
    recv_rate_mb = recv_delta / (1024 * 1024 * dt)
    net_mean = sent_rate_mb + recv_rate_mb
    net_var = float(df["net_rate_mb_s"].var(ddof=0))
    if net_mean > 0.02 and (sent_rate_mb > 0.005 and recv_rate_mb > 0.005):
        net_symmetry = float(min(sent_rate_mb, recv_rate_mb) / (max(sent_rate_mb, recv_rate_mb) + 1e-5))
    else:
        net_symmetry = 0.03

    disk_io_mean = float((df["disk_write_mb_s"] + df["disk_read_mb_s"]).mean())
    process_count_mean = float(df["total_processes"].mean())
    thread_count_mean = (
        float(df["num_threads"].dropna().mean())
        if ("num_threads" in df.columns and not df["num_threads"].isna().all())
        else float(process_count_mean * 2.5)
    )
    load_avg = float(df["load_avg_1"].mean() / cpu_cores)
    ctx_delta = float(max(0, df["cpu_ctx_switches"].iloc[-1] - df["cpu_ctx_switches"].iloc[0]))
    ctx_switches = float(ctx_delta / (dt * cpu_cores))

    u_delta = float(max(0, df["cpu_user_time"].iloc[-1] - df["cpu_user_time"].iloc[0]))
    s_delta = float(max(0, df["cpu_system_time"].iloc[-1] - df["cpu_system_time"].iloc[0]))
    cpu_user_system_ratio = float(u_delta / (s_delta + 1e-5)) if (u_delta > 0 or s_delta > 0) else 10.0

    psi_cpu_some = (
        float(df["cpu_psi_some_avg10"].dropna().mean())
        if ("cpu_psi_some_avg10" in df.columns and not df["cpu_psi_some_avg10"].isna().all())
        else 0.0
    )
    if "memory_psi_some_avg10" in df.columns and not df["memory_psi_some_avg10"].isna().all():
        psi_mem_some = float(df["memory_psi_some_avg10"].dropna().mean())
    elif "memory_psi_full_avg10" in df.columns and not df["memory_psi_full_avg10"].isna().all():
        psi_mem_some = float(df["memory_psi_full_avg10"].dropna().mean())
    else:
        psi_mem_some = 0.0
    psi_io_some = (
        float(df["io_psi_some_avg10"].dropna().mean())
        if ("io_psi_some_avg10" in df.columns and not df["io_psi_some_avg10"].isna().all())
        else 0.0
    )
    udp_tcp = float(df["udp_tcp_ratio"].mean())

    process_col = df["process_data"].fillna("").astype(str).str.lower()
    vscode_active = int(process_col.str.contains("code|code-insiders|vsls-agent|antigravity|sublime|pycharm|cursor", regex=True).any())
    browser_active = int(process_col.str.contains("chrome|chromium|firefox|brave|msedge|opera", regex=True).any())
    compiler_active = 0

    row = {
        "cpu_mean": cpu_mean,
        "cpu_max": cpu_max,
        "cpu_variance": cpu_variance,
        "ram_mean": ram_mean,
        "ram_growth_rate": ram_growth_rate,
        "swap_percent": swap_percent,
        "network_mean": net_mean,
        "network_symmetry": net_symmetry,
        "net_variance": net_var,
        "udp_tcp_ratio": udp_tcp,
        "disk_io_mean": disk_io_mean,
        "process_count_mean": process_count_mean,
        "thread_count_mean": thread_count_mean,
        "load_avg": load_avg,
        "ctx_switches_per_core": ctx_switches,
        "cpu_user_system_ratio": cpu_user_system_ratio,
        "psi_cpu_some": psi_cpu_some,
        "psi_mem_some": psi_mem_some,
        "psi_io_some": psi_io_some,
        "vscode_active": vscode_active,
        "browser_active": browser_active,
        "compiler_active": compiler_active,
    }
    return pd.DataFrame([row], columns=FOCUSOS_FEATURES)


def _write_layer1_row(
    conn: sqlite3.Connection,
    ts_str: str,
    idx: int,
    *,
    cpu: float = 28.0,
    freq: float = 2800.0,
    mem_pct: float = 44.0,
    net_sent: int | None = None,
    net_recv: int | None = None,
    net_rate: float = 0.25,
    ctx_switches: int | None = None,
    user_time: float | None = None,
    sys_time: float | None = None,
    disk_read_time: int | None = None,
    disk_write_time: int | None = None,
    d_state: int = 0,
    open_fds: int = 1200,
    process_data: str = '[["code", 18.5, 4.2]]',
    udp_tcp_ratio: float = 0.12,
) -> None:
    db.write_layer1(
        conn,
        ts_str,
        cpu,
        freq,
        user_time if user_time is not None else (200.0 + idx * 0.6),
        sys_time if sys_time is not None else (40.0 + idx * 0.15),
        800.0 + idx * 1.0,
        0.5,
        240.0 + idx * 0.75,
        ctx_switches if ctx_switches is not None else (5000 + idx * 320),
        mem_pct,
        4 * 1024 * 1024 * 1024,
        4 * 1024 * 1024 * 1024,
        1024 * 1024 * 1024,
        256 * 1024 * 1024,
        1.5,
        0,
        0,
        42.0,
        0.8,
        0.6,
        disk_read_time if disk_read_time is not None else (300 + idx * 5),
        disk_write_time if disk_write_time is not None else (400 + idx * 6),
        1.1,
        0.9,
        0.8,
        240,
        3,
        237,
        0,
        50.0,
        56.0,
        90.0,
        net_rate,
        net_sent if net_sent is not None else (1_000_000 + idx * 65_536),
        net_recv if net_recv is not None else (2_000_000 + idx * 131_072),
        1000 + idx * 20,
        2000 + idx * 40,
        0,
        0,
        process_data,
        210 + (idx % 3),
        nr_running_per_core=0.5,
        involuntary_context_switch_rate=420.0,
        uninterruptible_d_state_count=d_state,
        cpu_iowait_percent=0.5,
        cpu_psi_some_avg10=0.8,
        memory_psi_full_avg10=0.0,
        io_psi_some_avg10=0.4,
        io_psi_full_avg10=0.0,
        direct_reclaim_rate=0.0,
        major_page_fault_rate=0.3,
        swap_out_rate=0.0,
        io_latency=1.1,
        system_open_fds=open_fds,
        thermal_throttling_events=0.0,
        tcp_retrans_rate=0.05,
        udp_tcp_ratio=udp_tcp_ratio,
    )


def _insert_layer2_at(conn: sqlite3.Connection, ts_epoch: float, proc_name: str = "code", pid: int = 4242) -> None:
    values = [
        ts_epoch,
        pid, 1, proc_name, "running", 24.5,
        0, 0, "", "", None,
        0, 0, "", "", None,
        0, 0, "", "", None,
        0, 0, "", "", None,
        pid, 1, proc_name, "running", 512.0, 64.0,
        0, 0, "", "", None, None,
        0, 0, "", "", None, None,
        0, 0, "", "", None, None,
        0, 0, "", "", None, None,
    ]
    placeholders = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO layer2_proc VALUES (NULL, {placeholders})", values)
    conn.commit()


class TestTimeParserAndSessionGuards(unittest.TestCase):
    """Comprehensive verification of shared UTC timestamp parsing and session guards."""


    def test_02_layer1_collector_fixed_microseconds_on_zero_tick(self):
        """collect_layer1_metrics emits UTC ISO timestamps retaining .000000 on zero-microsecond ticks."""
        zero_dt = datetime(2026, 12, 5, 9, 0, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(format_utc_iso(zero_dt), "2026-12-05T09:00:00.000000+00:00")

        import collectors.layer1_system as l1

        class _ZeroMicrosecondDatetime:
            @staticmethod
            def now(tz=None):
                return zero_dt

        with patch.object(l1, "datetime", _ZeroMicrosecondDatetime), \
             patch.object(l1.time, "sleep", lambda *_a, **_k: None):
            sample = l1.collect_layer1_metrics()

        self.assertEqual(sample["timestamp"], "2026-12-05T09:00:00.000000+00:00")
        self.assertIn(".000000+00:00", sample["timestamp"])






    def test_08_os_doctor_restart_warmup_contiguous_baselines_proc_lag_and_dedup(self):
        """OS Doctor enters warm-up on 3h-old tables, isolates session cpu_freq/gradients, drops stale proc metadata, and deduplicates alerts."""
        with tempfile.TemporaryDirectory() as tmpdir:
            telem_db = os.path.join(tmpdir, "os_doc.db")
            temp_alerts_db = os.path.join(tmpdir, "alerts.db")
            conn = db.create_connection(telem_db)
            db.init_layer2_db(conn)

            # 1. Populate 130 anomalous rows from 3 hours ago
            three_hours_ago = datetime.now(timezone.utc) - timedelta(hours=3)
            for i in range(130):
                ts = format_utc_iso(three_hours_ago + timedelta(seconds=i))
                _write_layer1_row(conn, ts, i, freq=1200.0, d_state=6)
            old_ep = three_hours_ago.timestamp()
            for j in range(28):
                _insert_layer2_at(conn, old_ep + j * 5.0, proc_name="stale_compiler", pid=777)
            conn.close()

            with patch.object(alerts_db, "ALERTS_DB_PATH", temp_alerts_db):
                # Restarting OS Doctor on 3-hour-old tables enters warm-up and writes ZERO alerts
                raw_df, scaled_df, meta = get_inference_payload_predict(telem_db)
                self.assertIsNone(raw_df)
                self.assertIsNone(scaled_df)
                self.assertIsNone(meta)

                res_stale = flag_anomaly(
                    get_workload_id=lambda: (2, 0.90),
                    max_ticks=2,
                    poll_interval=0.0,
                    db_path=telem_db,
                )
                self.assertEqual(res_stale, [])
                self.assertFalse(os.path.exists(temp_alerts_db))

            # 2. Append 1 post-gap row -> extract_and_engineer_sys returns empty (cannot take 2-row gradient across >5s gap)
            conn = db.create_connection(telem_db)
            now_dt = datetime.now(timezone.utc)
            _write_layer1_row(conn, format_utc_iso(now_dt - timedelta(seconds=9)), 200, freq=3600.0, d_state=0)
            conn.close()
            self.assertTrue(extract_and_engineer_sys(telem_db).empty)

            # Append 9 more contiguous rows at 3600 MHz -> rolling cpu_freq baseline stays strictly in new session (dev == 0.0)
            conn = db.create_connection(telem_db)
            for k in range(1, 10):
                _write_layer1_row(conn, format_utc_iso(now_dt - timedelta(seconds=9 - k)), 200 + k, freq=3600.0, d_state=0)
            conn.close()
            sys_post_gap = extract_and_engineer_sys(telem_db)
            self.assertFalse(sys_post_gap.empty)
            self.assertAlmostEqual(float(sys_post_gap["cpu_frequency_deviation"].iloc[0]), 0.0, places=6)

            # Stale layer2_proc (3 hours behind layer1_sys) -> build_unified_vector omits process metadata
            proc_stale = extract_and_engineer_processes(telem_db)
            _, unified_meta = build_unified_vector(sys_post_gap, proc_stale)
            self.assertIn("timestamp", unified_meta)
            self.assertNotIn("cpu_1_name", unified_meta)
            self.assertNotIn("ram_1_name", unified_meta)

            # 3. Full active session with anomalous newest row -> scores once and deduplicates across ticks AND restarts
            active_db = os.path.join(tmpdir, "active_dedup.db")
            conn = db.create_connection(active_db)
            db.init_layer2_db(conn)
            idle_df, _ = generate_linux_workload_dataframe(0, n_rows=256, seed=99)
            base_row = idle_df.iloc[0].to_dict()
            start_active = datetime.now(timezone.utc) - timedelta(seconds=125)
            for i in range(125):
                ts = format_utc_iso(start_active + timedelta(seconds=i))
                _write_layer1_row(
                    conn,
                    ts,
                    i,
                    cpu=base_row["cpu_usage_percent"],
                    freq=2800.0,
                    mem_pct=base_row["memory_percent"],
                    d_state=5 if i == 124 else 0,  # Trigger guardrail anomaly on id=125
                )
            now_ep = time.time()
            for j in range(25):
                _insert_layer2_at(conn, now_ep - (24 - j) * 5.0, proc_name="live_worker", pid=8888)
            conn.close()

            with patch.object(alerts_db, "ALERTS_DB_PATH", temp_alerts_db):
                # Run 1 with 3 polling ticks on unchanged DB -> scores id=125 only ONCE
                run1 = flag_anomaly(
                    get_workload_id=lambda: (0, 0.91),
                    max_ticks=3,
                    poll_interval=0.0,
                    db_path=active_db,
                )
                self.assertEqual(len(run1), 1)
                self.assertTrue(run1[0]["is_anomaly"])

                # Run 2 (simulated OS Doctor restart) before any new row arrives -> skips already-scored id=125
                run2 = flag_anomaly(
                    get_workload_id=lambda: (0, 0.91),
                    max_ticks=2,
                    poll_interval=0.0,
                    db_path=active_db,
                )
                self.assertEqual(run2, [])

                aconn = sqlite3.connect(temp_alerts_db)
                alert_count = aconn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
                meta_saved = json.loads(aconn.execute("SELECT metadata FROM alerts LIMIT 1").fetchone()[0])
                aconn.close()
                self.assertEqual(alert_count, 1)
                self.assertEqual(meta_saved.get("cpu_1_name"), "live_worker")
                self.assertEqual(meta_saved.get("sys_id"), 125)

    def test_09_daemon_layer2_loop_retries_transient_exceptions(self):
        """run_layer2_loop logs and retries transient startup and collection errors instead of exiting permanently."""
        stop_event = threading.Event()
        conn_attempts = {"count": 0}
        collect_attempts = {"count": 0}
        writes = []

        class _DummyConn:
            def close(self):
                pass

        def fake_create_conn():
            conn_attempts["count"] += 1
            if conn_attempts["count"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return _DummyConn()

        def fake_collect(baselines):
            collect_attempts["count"] += 1
            if collect_attempts["count"] == 1:
                raise RuntimeError("transient procfs read error")
            return (
                [{"pid": 10, "ppid": 1, "name": "code", "status": "running", "cpu_peak": 12.0, "cpu_score": 10.0}],
                [{"pid": 10, "ppid": 1, "name": "code", "status": "running", "ram_peak": 250.0, "open_fds": 20, "ram_score": 250.0}],
                baselines,
            )

        def fake_write(_conn, top_cpu, top_mem):
            writes.append((top_cpu, top_mem))
            stop_event.set()

        with patch.object(cognios_as_daemon, "create_layer2_connection", side_effect=fake_create_conn), \
             patch.object(cognios_as_daemon, "init_layer2_db", lambda _c: None), \
             patch.object(cognios_as_daemon, "collect_layer2_metrics", side_effect=fake_collect), \
             patch.object(cognios_as_daemon, "write_layer2", side_effect=fake_write):
            cognios_as_daemon.run_layer2_loop(stop_event, retry_delay=0.01)

        self.assertGreaterEqual(conn_attempts["count"], 2)
        self.assertEqual(collect_attempts["count"], 2)
        self.assertEqual(len(writes), 1)

    def test_10_dashboard_los_angeles_local_time_alignment(self):
        """Under TZ=America/Los_Angeles, SQLite UTC, ISO, and epoch timestamps all format to 01:45:00."""
        utc_epoch = datetime(2026, 11, 27, 9, 45, 0, tzinfo=timezone.utc).timestamp()

        with patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
            self.assertEqual(dp._parse_timestamp("2026-11-27 09:45:00"), "01:45:00")
            self.assertEqual(dp._parse_timestamp("2026-11-27T09:45:00+00:00"), "01:45:00")
            self.assertEqual(dp._parse_timestamp("2026-11-27T09:45:00.000000+00:00"), "01:45:00")
            self.assertEqual(dp._parse_timestamp("2026-11-27T09:45:00Z"), "01:45:00")
            self.assertEqual(dp._parse_timestamp("2026-11-27T15:15:00+05:30"), "01:45:00")
            self.assertEqual(dp._parse_timestamp(utc_epoch), "01:45:00")
            self.assertEqual(dp._parse_timestamp(int(utc_epoch)), "01:45:00")
            self.assertEqual(dp._parse_timestamp(str(int(utc_epoch))), "01:45:00")
            self.assertEqual(format_local_hms("2026-11-27 09:45:00"), "01:45:00")

            # Verify get_os_doctor_diagnoses converts SQLite UTC created_at to local time
            with tempfile.TemporaryDirectory() as tmpdir:
                temp_alerts_db = os.path.join(tmpdir, "alerts_tz.db")
                conn = alerts_db.create_connection(temp_alerts_db)
                alerts_db.init_alerts_db(conn)
                llm_layer.init_diagnoses_table(conn)
                conn.execute(
                    "INSERT INTO alerts (id, timestamp, metadata, data) VALUES (1, ?, '{}', '{}')",
                    (utc_epoch,),
                )
                conn.execute(
                    """INSERT INTO diagnoses
                       (alert_id, issue, cause, severity, suggested_action, confidence, created_at)
                       VALUES (1, 'High CPU', 'Test cause', 'High', 'Inspect htop', 85.0, '2026-11-27 09:45:00')"""
                )
                conn.commit()
                conn.close()

                with patch.object(dp, "ALERTS_DB_PATH", temp_alerts_db):
                    diags = dp.get_os_doctor_diagnoses(limit=5)
                self.assertEqual(len(diags), 1)
                self.assertEqual(diags[0]["created_at"], "01:45:00")

        # Also verify in a fresh child Python process started with TZ=America/Los_Angeles
        env = dict(os.environ, TZ="America/Los_Angeles", PYTHONPATH=config.BASE_DIR)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import dashboard.data_provider as dp; print(dp._parse_timestamp('2026-11-27 09:45:00'))",
            ],
            cwd=config.BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "01:45:00")

    def test_11_clean_daemon_shutdown_and_no_journalctl_false_crash(self):
        """run_llm_daemon stops via stop_event, missing journalctl never flags crash, and BlackBox prune timers stay DB-isolated."""
        import threading
        from blackbox import heartbeat, recorder

        with tempfile.TemporaryDirectory() as tmpdir:
            # 1. Missing/empty/timed-out journalctl does not trigger false crash after clean shutdown
            bb_clean = os.path.join(tmpdir, "bb_clean.db")
            conn_clean = recorder.get_blackbox_conn(bb_clean)
            try:
                heartbeat.create_heartbeat_table(conn_clean)
                heartbeat.mark_graceful_shutdown(conn_clean)
                with patch.object(heartbeat.subprocess, "run", side_effect=FileNotFoundError("no journalctl")):
                    res_missing = heartbeat.full_crash_check(conn_clean)
                self.assertFalse(res_missing["systemd_crash"])
                self.assertFalse(res_missing["any_crash"])

                empty_proc = subprocess.CompletedProcess(["journalctl"], returncode=1, stdout="", stderr="")
                with patch.object(heartbeat.subprocess, "run", return_value=empty_proc):
                    res_empty = heartbeat.full_crash_check(conn_clean)
                self.assertFalse(res_empty["systemd_crash"])
                self.assertFalse(res_empty["any_crash"])

                oom_proc = subprocess.CompletedProcess(["journalctl"], returncode=0, stdout="Out of memory: Killed process 123\n", stderr="")
                with patch.object(heartbeat.subprocess, "run", return_value=oom_proc):
                    self.assertTrue(heartbeat.detect_crash_via_systemd())
            finally:
                conn_clean.close()

            # 2. BlackBox per-connection prune timers do not throttle separate databases
            bb_a = os.path.join(tmpdir, "bb_a.db")
            bb_b = os.path.join(tmpdir, "bb_b.db")
            conn_a = recorder.get_blackbox_conn(bb_a)
            conn_b = recorder.get_blackbox_conn(bb_b)
            orig_prune = recorder._last_prune_time
            try:
                recorder.create_blackbox_table(conn_a)
                heartbeat.create_heartbeat_table(conn_a)
                recorder.create_blackbox_table(conn_b)
                heartbeat.create_heartbeat_table(conn_b)
                now = time.time()
                old_row = {k: 1.0 for k in recorder.BLACKBOX_METRICS_KEYS}
                old_row["timestamp"] = now - 3600.0
                old_row["uptime_seconds"] = 100.0
                for c in (conn_a, conn_b):
                    recorder._last_prune_time = now + 10_000.0
                    recorder.write_telemetry(c, old_row)
                    fresh_row = dict(old_row, timestamp=now)
                    recorder.write_telemetry(c, fresh_row)
                recorder._last_prune_time = 0.0
                with patch.object(heartbeat.time, "time", return_value=now):
                    heartbeat.update_heartbeat(conn_a)
                    heartbeat.update_heartbeat(conn_b)
                recorder._prune_old_records(conn_a, now=now + 200.0)
                conn_a.commit()
                # Pruning conn_a must not prevent conn_b from pruning at the exact same timestamp
                recorder._prune_old_records(conn_b, now=now + 200.0)
                conn_b.commit()
                self.assertEqual(len(recorder.get_window_rows(conn_a, 0.0, now + 500.0)), 1)
                self.assertEqual(len(recorder.get_window_rows(conn_b, 0.0, now + 500.0)), 1)
            finally:
                recorder._last_prune_time = orig_prune
                conn_a.close()
                conn_b.close()

            # 3. run_llm_daemon exits promptly on stop_event and closes SQLite connection
            temp_alerts = os.path.join(tmpdir, "alerts_stop.db")
            stop_ev = threading.Event()
            with patch.object(llm_layer, "ALERTS_DB_PATH", temp_alerts):
                t = threading.Thread(target=llm_layer.run_llm_daemon, kwargs={"poll_interval": 30.0, "stop_event": stop_ev}, daemon=True)
                t.start()
                time.sleep(0.05)
                stop_ev.set()
                t.join(timeout=1.5)
            self.assertFalse(t.is_alive())

            # 4. cognios_as_daemon.run_layer1_loop closes both connections if startup crash check fails
            closed = []
            class _TrackedConn:
                def __init__(self, tag):
                    self.tag = tag
                def close(self):
                    closed.append(self.tag)

            with patch.object(cognios_as_daemon, "create_connection", return_value=_TrackedConn("l1")), \
                 patch.object(cognios_as_daemon, "get_blackbox_conn", return_value=_TrackedConn("bb")), \
                 patch.object(cognios_as_daemon, "create_blackbox_table", lambda _c: None), \
                 patch.object(cognios_as_daemon, "create_heartbeat_table", lambda _c: None), \
                 patch.object(cognios_as_daemon, "mark_graceful_shutdown", lambda _c: None), \
                 patch.object(cognios_as_daemon, "full_crash_check", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    cognios_as_daemon.run_layer1_loop(threading.Event())
            self.assertEqual(sorted(closed), ["bb", "l1"])


if __name__ == "__main__":
    unittest.main()
