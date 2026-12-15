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
from focusos import feature_engineer
from focusos.feature_engineer import (
    FEATURE_COLUMNS as FOCUSOS_FEATURES,
    extract_features,
    truncate_contiguous_window,
)
from focusos.models.classifier import WorkloadPredictor, predict_live_workload
from focusos.sliding_window import get_window_from_db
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

    def test_01_shared_utc_parser_formats_and_consolidation(self):
        """Shared UTC parser normalizes epochs, ISO offsets/microseconds, and SQLite UTC strings identically."""
        expected_epoch = datetime(2026, 11, 27, 9, 45, 0, tzinfo=timezone.utc).timestamp()

        equivalent_inputs = [
            int(expected_epoch),
            float(expected_epoch),
            str(int(expected_epoch)),
            f"{expected_epoch:.6f}",
            "2026-11-27T09:45:00+00:00",
            "2026-11-27T09:45:00.000000+00:00",
            "2026-11-27T09:45:00Z",
            "2026-11-27T09:45:00.000Z",
            "2026-11-27T15:15:00+05:30",
            "2026-11-27T01:45:00-08:00",
            "2026-11-27 09:45:00",          # SQLite CURRENT_TIMESTAMP (UTC)
            "2026-11-27 09:45:00.000000",
            datetime(2026, 11, 27, 9, 45, 0),
            datetime(2026, 11, 27, 15, 15, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))),
        ]
        for raw in equivalent_inputs:
            dt = parse_utc_timestamp(raw)
            self.assertIsNotNone(dt, f"Failed to parse {raw!r}")
            self.assertEqual(dt.tzinfo, timezone.utc)
            self.assertAlmostEqual(to_utc_epoch(raw), expected_epoch, places=6)

        for invalid in (None, "", "   ", float("nan"), float("inf"), True, False, "01:45:00", "not-a-date"):
            self.assertIsNone(parse_utc_timestamp(invalid), f"Expected None for {invalid!r}")
            self.assertIsNone(to_utc_epoch(invalid), f"Expected None epoch for {invalid!r}")

        # Verify duplicate pd.to_datetime parsers were consolidated into utils.helpers
        self.assertNotIn("pd.to_datetime", inspect.getsource(feature_engineer))
        self.assertNotIn("pd.to_datetime", inspect.getsource(dp))
        self.assertNotIn("fromisoformat", inspect.getsource(featuring))
        self.assertNotIn("fromisoformat", inspect.getsource(dp))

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

    def test_03_numerical_parity_steady_state_and_schema_contracts(self):
        """Contiguous steady-state windows produce identical feature vectors (atol=1e-6) and preserve schemas."""
        self.assertEqual(len(FOCUSOS_FEATURES), 22)
        self.assertEqual(len(OS_DOCTOR_FEATURES), 24)

        with tempfile.TemporaryDirectory() as tmpdir:
            telem_db = os.path.join(tmpdir, "steady.db")
            conn = db.create_connection(telem_db)
            db.init_layer2_db(conn)
            base_dt = datetime.now(timezone.utc) - timedelta(seconds=155)

            for i in range(120):
                # Non-zero microseconds so legacy pd.to_datetime / fromisoformat reference succeeds
                ts_dt = base_dt + timedelta(seconds=i * 1.25, microseconds=123456)
                _write_layer1_row(
                    conn,
                    ts_dt.isoformat(timespec="microseconds"),
                    i,
                    cpu=24.0 + (i % 5) * 1.5,
                    freq=2800.0 + (i % 4) * 25.0,
                    mem_pct=42.0 + i * 0.02,
                    open_fds=1200 + i * 2,
                )

            now_ep = time.time()
            for j in range(24):
                _insert_layer2_at(conn, now_ep - (23 - j) * 5.0)
            conn.close()

            # 1. FocusOS 22-feature parity (atol=1e-6)
            win_df = get_window_from_db(db_path=telem_db, limit=30, now=base_dt + timedelta(seconds=119 * 1.25 + 1.0))
            self.assertIsNotNone(win_df)
            self.assertEqual(len(win_df), 30)
            actual_fo = extract_features(win_df)
            expected_fo = _reference_legacy_focusos_features(win_df)
            self.assertEqual(list(actual_fo.columns), FOCUSOS_FEATURES)
            np.testing.assert_allclose(
                actual_fo[FOCUSOS_FEATURES].to_numpy(dtype=np.float64),
                expected_fo[FOCUSOS_FEATURES].to_numpy(dtype=np.float64),
                atol=1e-6,
                rtol=0.0,
            )

            # 2. OS Doctor 24-feature parity (atol=1e-6)
            sys_vec = extract_and_engineer_sys(telem_db, window_size=120)
            self.assertEqual(list(sys_vec.columns), OS_DOCTOR_FEATURES + ["timestamp"])

            raw_conn = sqlite3.connect(telem_db)
            df_check = pd.read_sql_query("SELECT * FROM layer1_sys ORDER BY id ASC", raw_conn)
            raw_conn.close()

            # Verify gradient & rolling cpu_freq deviation exact parity on steady-state 120-row window
            expected_cpu_grad = round((df_check["cpu_usage_percent"].iloc[-1] - df_check["cpu_usage_percent"].iloc[-2]) / 1.25, 4)
            expected_fds_grad = round((df_check["system_open_fds"].iloc[-1] - df_check["system_open_fds"].iloc[-2]) / 1.25, 4)
            expected_freq_dev = round(df_check["cpu_freq"].iloc[-1] - df_check["cpu_freq"].mean(), 4)
            np.testing.assert_allclose(sys_vec["cpu_usage_percent_gradient"].iloc[0], expected_cpu_grad, atol=1e-6)
            np.testing.assert_allclose(sys_vec["open_fds_gradient"].iloc[0], expected_fds_grad, atol=1e-6)
            np.testing.assert_allclose(sys_vec["cpu_frequency_deviation"].iloc[0], expected_freq_dev, atol=1e-6)

            # 3. Verify SQLite schemas are preserved
            alert_conn = alerts_db.create_connection(os.path.join(tmpdir, "alerts.db"))
            alerts_db.init_alerts_db(alert_conn)
            llm_layer.init_diagnoses_table(alert_conn)
            alert_cols = [r[1] for r in alert_conn.execute("PRAGMA table_info(alerts)").fetchall()]
            diag_cols = [r[1] for r in alert_conn.execute("PRAGMA table_info(diagnoses)").fetchall()]
            alert_conn.close()
            self.assertEqual(alert_cols, ["id", "timestamp", "metadata", "data"])
            self.assertEqual(
                diag_cols,
                ["id", "alert_id", "issue", "cause", "severity", "suggested_action", "confidence", "created_at"],
            )

    def test_04_mixed_zero_microsecond_iso_has_zero_dt_fallback_inflation(self):
        """Mixed microsecond and zero-microsecond ISO windows parse with 0.0% dt fallback inflation."""
        base = datetime(2026, 12, 5, 9, 0, 0, tzinfo=timezone.utc)
        rows = []
        for i in range(30):
            # 1.44s real daemon tick cadence; every 5th row lands on exact 0 microseconds (dropping .ffffff)
            total_us = int(round(i * 1_440_000))
            if i % 5 == 0:
                total_us = (total_us // 1_000_000) * 1_000_000
            dt_i = base + timedelta(microseconds=total_us)
            # Legacy isoformat() without timespec drops .000000 when microsecond == 0
            ts_str = dt_i.isoformat()
            rows.append({
                "timestamp": ts_str,
                "cpu_usage_percent": 20.0,
                "memory_percent": 40.0,
                "swap_percent": 0.0,
                "net_bytes_sent": i * 104_857,
                "net_bytes_recv": i * 209_715,
                "net_rate_mb_s": 0.3,
                "disk_write_mb_s": 0.1,
                "disk_read_mb_s": 0.1,
                "total_processes": 200,
                "load_avg_1": 0.8,
                "cpu_ctx_switches": i * 1000,
                "cpu_user_time": i * 0.5,
                "cpu_system_time": i * 0.1,
                "udp_tcp_ratio": 0.1,
                "process_data": "[]",
            })

        df = pd.DataFrame(rows)
        # Confirm at least one zero-microsecond string without '.' is present
        self.assertTrue(any("." not in ts for ts in df["timestamp"]))

        true_dt = (to_utc_epoch(df["timestamp"].iloc[-1]) - to_utc_epoch(df["timestamp"].iloc[0]))
        expected_net_mean = (df["net_bytes_sent"].iloc[-1] + df["net_bytes_recv"].iloc[-1]) / (1024 * 1024 * true_dt)

        feats = extract_features(df)
        self.assertIsNotNone(feats)
        inflation_pct = abs(feats["network_mean"].iloc[0] - expected_net_mean) / expected_net_mean * 100.0
        self.assertAlmostEqual(inflation_pct, 0.0, places=9)

    def test_05_mixed_timezones_return_in_exact_id_insertion_order(self):
        """ISO rows with mixed timezones (+05:30 and +00:00) return in exact insertion order via ORDER BY id DESC."""
        with tempfile.TemporaryDirectory() as tmpdir:
            telem_db = os.path.join(tmpdir, "tz_mix.db")
            conn = db.create_connection(telem_db)

            ist = timezone(timedelta(hours=5, minutes=30))
            t0 = datetime(2026, 12, 5, 9, 0, 0, tzinfo=timezone.utc)
            inserted_timestamps = []
            for i in range(8):
                instant = t0 + timedelta(seconds=i)
                # Alternate +05:30 ("14:30:0i+05:30") and +00:00 ("09:00:0i+00:00")
                ts_str = instant.astimezone(ist).isoformat(timespec="microseconds") if i % 2 == 0 else instant.isoformat(timespec="microseconds")
                inserted_timestamps.append(ts_str)
                _write_layer1_row(conn, ts_str, i, cpu=10.0 + i)
            conn.close()

            win = get_window_from_db(db_path=telem_db, limit=8, now=t0 + timedelta(seconds=9))
            self.assertIsNotNone(win)
            self.assertEqual(list(win["timestamp"]), inserted_timestamps)
            self.assertEqual(list(win["id"]), list(range(1, 9)))

    def test_06_hybrid_ml_active_and_offline_2h_db_protects_state_manager_and_dashboard(self):
        """Hybrid ML stays active on fresh windows, while 2-hour offline DB returns is_valid=False and protects StateManager & Dashboard."""
        with tempfile.TemporaryDirectory() as tmpdir:
            # A. Fresh 10-row window keeps hybrid XGBoost live inference active (is_valid=True)
            fresh_db = os.path.join(tmpdir, "fresh.db")
            conn = db.create_connection(fresh_db)
            now_dt = datetime.now(timezone.utc)
            for i in range(10):
                ts = format_utc_iso(now_dt - timedelta(seconds=9 - i))
                _write_layer1_row(conn, ts, i, cpu=32.0, process_data='[["code", 25.0, 6.0]]')
            conn.close()

            live_pred = predict_live_workload(db_path=fresh_db)
            self.assertTrue(live_pred["is_valid"])
            self.assertEqual(live_pred["status"], "ok")
            self.assertEqual(live_pred["sample_count"], 10)
            self.assertIsInstance(WorkloadPredictor(), WorkloadPredictor)

            # B. 2-hour offline DB with high bidirectional VIDEO_CALL traffic returns is_valid=False
            stale_db = os.path.join(tmpdir, "stale_2h.db")
            conn = db.create_connection(stale_db)
            db.init_workload_events_table(conn)
            two_hours_ago = datetime.now(timezone.utc) - timedelta(hours=2)
            for i in range(30):
                ts = format_utc_iso(two_hours_ago + timedelta(seconds=i))
                _write_layer1_row(
                    conn,
                    ts,
                    i,
                    cpu=22.0,
                    net_sent=10_000_000 + i * 524_288,
                    net_recv=10_000_000 + i * 524_288,
                    net_rate=1.0,
                    udp_tcp_ratio=1.8,
                    process_data='[["zoom", 18.0, 5.0]]',
                )
            conn.close()

            stale_pred = predict_live_workload(db_path=stale_db)
            self.assertFalse(stale_pred["is_valid"])

            # C. Live WorkloadStateManager state is driven purely by deterministic attribution
            sm = WorkloadStateManager(persistence_count=2)
            coding_eval = {
                "CODING": {
                    "cpu_attribution": 0.75,
                    "ram_attribution": 0.30,
                    "evidence_score": 2.0,
                    "score": 0.72,
                    "process_count": 1,
                    "matched_processes": [{"pid": 501, "name": "code", "cpu_percent": 35.0, "memory_rss_mb": 450.0}],
                }
            }
            sm.update(coding_eval, {"cpu_usage_percent": 45.0})
            confirmed = sm.update(coding_eval, {"cpu_usage_percent": 45.0})
            self.assertEqual(confirmed["state"], WorkloadState.CONFIRMED)
            self.assertEqual(confirmed["workload"], "CODING")

            # Unattributed background task (rsync) is NOT overridden to stale VIDEO_CALL
            sm_unattributed = WorkloadStateManager(persistence_count=2)
            unattributed_state = sm_unattributed.update({}, {"cpu_usage_percent": 42.0})
            self.assertNotEqual(unattributed_state["workload"], "VIDEO_CALL")

            # D. Offline dashboard fallback rejects stale layer1_sys window (>15s)
            rsync_procs = [{"pid": 9001, "name": "rsync", "cpu": 40.0, "ram": 2.0, "rss_mb": 80.0}]
            fake_sys = {"cpu_usage_percent": 42.0, "memory_used": 2048 * 1024 * 1024}
            with patch.object(dp, "DB_PATH", stale_db), \
                 patch.object(dp, "get_active_simulation", return_value=None), \
                 patch.object(dp, "get_top_processes_list", return_value=rsync_procs), \
                 patch("collectors.layer1_system.collect_layer1_metrics", return_value=fake_sys):
                dash_state = dp.get_latest_focusos_state()

            self.assertNotEqual(dash_state["workload"], "VIDEO_CALL")

    def test_07_suspend_gap_and_reboot_counter_rollback_truncation(self):
        """Simulated 2-hour suspend and reboot counter resets drop pre-gap rows and require >=5 post-gap rows."""
        now_dt = datetime.now(timezone.utc)

        # 1. 2-hour laptop suspend: 22 rows pre-sleep + 8 rows post-sleep (1 MB/s Sent + 1 MB/s Recv = 2.0 MB/s)
        suspend_rows = []
        pre_base = now_dt - timedelta(hours=2, seconds=30)
        for i in range(22):
            suspend_rows.append({
                "timestamp": format_utc_iso(pre_base + timedelta(seconds=i)),
                "cpu_usage_percent": 30.0,
                "memory_percent": 45.0,
                "swap_percent": 0.0,
                "net_bytes_sent": 10_000_000 + i * 1_048_576,
                "net_bytes_recv": 20_000_000 + i * 1_048_576,
                "net_rate_mb_s": 2.0,
                "disk_write_mb_s": 0.5,
                "disk_read_mb_s": 0.5,
                "total_processes": 220,
                "load_avg_1": 1.2,
                "cpu_ctx_switches": 100_000 + i * 800,
                "cpu_user_time": 400.0 + i * 0.8,
                "cpu_system_time": 80.0 + i * 0.2,
                "udp_tcp_ratio": 0.9,
                "process_data": "[]",
            })
        post_base = now_dt - timedelta(seconds=8)
        base_sent_post = suspend_rows[-1]["net_bytes_sent"] + 1_048_576
        base_recv_post = suspend_rows[-1]["net_bytes_recv"] + 1_048_576
        base_ctx_post = suspend_rows[-1]["cpu_ctx_switches"] + 800
        for j in range(8):
            suspend_rows.append({
                "timestamp": format_utc_iso(post_base + timedelta(seconds=j)),
                "cpu_usage_percent": 30.0,
                "memory_percent": 45.0,
                "swap_percent": 0.0,
                "net_bytes_sent": base_sent_post + j * 1_048_576,
                "net_bytes_recv": base_recv_post + j * 1_048_576,
                "net_rate_mb_s": 2.0,
                "disk_write_mb_s": 0.5,
                "disk_read_mb_s": 0.5,
                "total_processes": 220,
                "load_avg_1": 1.2,
                "cpu_ctx_switches": base_ctx_post + j * 800,
                "cpu_user_time": 450.0 + j * 0.8,
                "cpu_system_time": 90.0 + j * 0.2,
                "udp_tcp_ratio": 0.9,
                "process_data": "[]",
            })

        suspend_df = pd.DataFrame(suspend_rows)
        suspend_feats = extract_features(suspend_df)
        # Post-sleep rate is 2.0 MB/s (NOT collapsed 248x to ~0.008 MB/s across 7200s!)
        self.assertAlmostEqual(suspend_feats["network_mean"].iloc[0], 2.0, places=5)
        suspend_pred = predict_live_workload(window_df=suspend_df, now=now_dt)
        self.assertTrue(suspend_pred["is_valid"])
        self.assertEqual(suspend_pred["sample_count"], 8)

        # 2. Reboot counter rollback with <5 post-reboot rows -> is_valid=False; with 6 rows -> accurate rate (not 0.0)
        reboot_rows = []
        t_start = now_dt - timedelta(seconds=15)
        for i in range(10):
            reboot_rows.append({
                "timestamp": format_utc_iso(t_start + timedelta(seconds=i)),
                "cpu_usage_percent": 25.0,
                "memory_percent": 35.0,
                "swap_percent": 0.0,
                "net_bytes_sent": 900_000_000 + i * 524_288,
                "net_bytes_recv": 950_000_000 + i * 524_288,
                "net_rate_mb_s": 1.0,
                "disk_write_mb_s": 0.4,
                "disk_read_mb_s": 0.4,
                "disk_read_time": 50_000 + i * 10,
                "disk_write_time": 60_000 + i * 10,
                "total_processes": 210,
                "load_avg_1": 1.0,
                "cpu_ctx_switches": 9_000_000 + i * 600,
                "cpu_user_time": 5000.0 + i * 0.6,
                "cpu_system_time": 1200.0 + i * 0.15,
                "udp_tcp_ratio": 0.2,
                "process_data": "[]",
            })
        # Counter reset at reboot (index 10)
        for j in range(6):
            reboot_rows.append({
                "timestamp": format_utc_iso(t_start + timedelta(seconds=10 + j)),
                "cpu_usage_percent": 25.0,
                "memory_percent": 35.0,
                "swap_percent": 0.0,
                "net_bytes_sent": 100_000 + j * 524_288,
                "net_bytes_recv": 200_000 + j * 524_288,
                "net_rate_mb_s": 1.0,
                "disk_write_mb_s": 0.4,
                "disk_read_mb_s": 0.4,
                "disk_read_time": 100 + j * 10,
                "disk_write_time": 120 + j * 10,
                "total_processes": 210,
                "load_avg_1": 1.0,
                "cpu_ctx_switches": 5_000 + j * 600,
                "cpu_user_time": 10.0 + j * 0.6,
                "cpu_system_time": 2.0 + j * 0.15,
                "udp_tcp_ratio": 0.2,
                "process_data": "[]",
            })

        short_post_reboot_df = pd.DataFrame(reboot_rows[:13])  # only 3 post-reboot rows (< 5)
        short_pred = predict_live_workload(window_df=short_post_reboot_df, now=now_dt)
        self.assertFalse(short_pred["is_valid"])
        self.assertEqual(short_pred["sample_count"], 3)
        self.assertEqual(short_pred["status"], "insufficient_window")

        full_post_reboot_df = pd.DataFrame(reboot_rows)  # 6 post-reboot rows (>= 5)
        truncated = truncate_contiguous_window(full_post_reboot_df)
        self.assertEqual(len(truncated), 6)
        reboot_feats = extract_features(full_post_reboot_df)
        # 0.5 MB/s sent + 0.5 MB/s recv = 1.0 MB/s (NOT clamped to 0.0!)
        self.assertAlmostEqual(reboot_feats["network_mean"].iloc[0], 1.0, places=5)
        self.assertGreater(reboot_feats["ctx_switches_per_core"].iloc[0], 0.0)
        full_pred = predict_live_workload(window_df=full_post_reboot_df, now=now_dt)
        self.assertTrue(full_pred["is_valid"])
        self.assertEqual(full_pred["sample_count"], 6)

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
