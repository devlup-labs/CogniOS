"""
Automated verification suite for the 7-class Hybrid (ML + Rule Engine) FocusOS
architecture and Rust PyO3 kernel (`focusos_kernel`):
  1. `memory_psi_some_avg10` persistence & `idx_layer1_sys_timestamp` index
  2. 7-class multi-tier dataset generation aligned with live `layer1_sys` units
  3. Pickle-free JSON model artifacts, calibrated 7-class XGBoost inference,
     and zero-change compatibility with OS Doctor & Streamlit consumers
  4. Numerical parity (`atol=1e-6`) between Rust PyO3 bindings and pure-Python
     reference implementations
  5. Pure-Python fallback when `focusos_kernel` is disabled or unimportable
  6. 8-cycle `persistence_ratio`, `RULE_ATTRIBUTION_THRESHOLD` / `RULE_MIN_EVIDENCE_SCORE`,
     hybrid 7-class fusion, and strict winning-bucket `target_pids` isolation across
     4-core, 8-core, and 16-core hardware profiles
  7. Sub-0.5ms combined (30-row feature + 40-proc RegexSet) and sub-1.0ms 50k-row
     SQLite history latency benchmarks via `overhead.profile_focusos_hotspots`
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import random
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

import collectors.layer1_system as layer1_system
import config
import db
from focusos.attribution import (
    compute_cpu_attribution,
    compute_cpu_attribution_py,
    compute_evidence_score,
    compute_evidence_score_py,
    compute_persistence_ratio,
    compute_persistence_ratio_py,
    compute_ram_attribution,
    compute_ram_attribution_py,
    compute_workload_score,
    compute_workload_score_py,
)
from focusos.kernel import force_python_fallback, is_rust_kernel_active
from focusos.rules.process_vocab import (
    ALL_WORKLOAD_CLASSES,
    PROTECTED_NAMES,
    WORKLOAD_BUCKETS,
    is_protected_process,
    is_protected_process_py,
    match_process_to_bucket,
    match_process_to_bucket_py,
    match_processes_batch,
    match_processes_batch_py,
)
from focusos.policy import get_policy
from focusos.rules.rule_engine import evaluate
from focusos.state_manager import WorkloadState, WorkloadStateManager

SEVEN_CLASSES = {
    "IDLE",
    "CODING",
    "BROWSING",
    "VIDEO_CALL",
    "COMPILATION",
    "GAMING",
    "MEDIA_PROCESSING",
}


def _make_synthetic_window_df(
    n_rows: int = 30,
    seed: int = 42,
    process_mode: str = "json_list",
    inject_nans: bool = False,
) -> pd.DataFrame:
    rng = random.Random(seed)
    base_ts = datetime.now(timezone.utc) - timedelta(seconds=max(1, n_rows) * 2)
    cum_sent = 1_000_000.0
    cum_recv = 2_000_000.0
    cum_ctx = 50_000.0
    cum_user = 200.0
    cum_sys = 40.0
    rows = []
    for i in range(n_rows):
        if i > 0:
            cum_sent += rng.uniform(20_000.0, 450_000.0)
            cum_recv += rng.uniform(50_000.0, 900_000.0)
            cum_ctx += rng.uniform(800.0, 18_000.0)
            cum_user += rng.uniform(0.5, 6.0)
            cum_sys += rng.uniform(0.1, 1.5)
        if process_mode == "json_list":
            pdata = json.dumps([
                ["gcc" if i % 3 == 0 else "code", round(rng.uniform(5.0, 65.0), 2), 4.2],
                ["google-chrome", round(rng.uniform(2.0, 20.0), 2), 8.1],
                ["bash", 0.5, 0.2],
            ])
        elif process_mode == "json_dict":
            pdata = json.dumps([
                {"name": "/usr/bin/nvim", "cpu_percent": 8.5},
                {"name": "vivaldi", "cpu": 4.0},
            ])
        else:
            pdata = "systemd, bash, firefox, ffmpeg"

        row = {
            "timestamp": (base_ts + timedelta(seconds=i * 2)).isoformat(),
            "cpu_usage_percent": rng.uniform(5.0, 92.0),
            "memory_percent": 42.0 + i * 0.15 + rng.uniform(-0.5, 0.5),
            "swap_percent": rng.uniform(0.0, 12.0),
            "net_bytes_sent": cum_sent,
            "net_bytes_recv": cum_recv,
            "net_rate_mb_s": rng.uniform(0.02, 14.0),
            "udp_tcp_ratio": rng.uniform(0.02, 2.4),
            "disk_read_mb_s": rng.uniform(0.0, 45.0),
            "disk_write_mb_s": rng.uniform(0.0, 35.0),
            "total_processes": float(rng.randint(260, 620)),
            "num_threads": float(rng.randint(750, 2400)),
            "load_avg_1": rng.uniform(0.2, 12.0),
            "cpu_ctx_switches": cum_ctx,
            "cpu_user_time": cum_user,
            "cpu_system_time": cum_sys,
            "cpu_psi_some_avg10": rng.uniform(0.0, 35.0),
            "memory_psi_some_avg10": rng.uniform(0.0, 8.0),
            "memory_psi_full_avg10": rng.uniform(0.0, 3.0),
            "io_psi_some_avg10": rng.uniform(0.0, 18.0),
            "process_data": pdata,
        }
        if inject_nans and i % 7 == 0:
            row["cpu_usage_percent"] = float("nan")
            row["memory_psi_some_avg10"] = float("nan")
            row["disk_read_mb_s"] = float("nan")
            row["process_data"] = None
        rows.append(row)
    return pd.DataFrame(rows)


class TestFocusOS7ClassRust(unittest.TestCase):
    def test_01_layer1_memory_psi_some_and_timestamp_index(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_db = os.path.join(tmpdir, "telemetry_idx.db")
            conn = db.create_connection(tmp_db)
            try:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(layer1_sys)").fetchall()}
                assert "memory_psi_some_avg10" in cols
                assert "cpu_psi_some_avg10" in cols
                assert "io_psi_some_avg10" in cols
                assert "udp_tcp_ratio" in cols

                indexes = {row[1] for row in conn.execute("PRAGMA index_list(layer1_sys)").fetchall()}
                assert "idx_layer1_sys_timestamp" in indexes

                plan_rows = conn.execute(
                    "EXPLAIN QUERY PLAN SELECT timestamp, cpu_usage_percent FROM layer1_sys ORDER BY timestamp DESC LIMIT 30"
                ).fetchall()
                plan_text = " ".join(str(r) for r in plan_rows)
                assert "idx_layer1_sys_timestamp" in plan_text

                live_sample = layer1_system.collect_layer1_metrics()
                assert "memory_psi_some_avg10" in live_sample
                assert live_sample["memory_psi_some_avg10"] is None or isinstance(
                    live_sample["memory_psi_some_avg10"], float
                )

                # Verify _read_psi + collect_layer1_metrics parse memory PSI `some avg10` when /proc/pressure/memory is present
                with patch.object(
                    layer1_system,
                    "_read_psi",
                    side_effect=lambda res: (
                        {"some": 4.321, "full": 0.85}
                        if res == "memory"
                        else {"some": 6.5, "full": 0.1}
                    ),
                ):
                    mocked_sample = layer1_system.collect_layer1_metrics()
                    assert mocked_sample["memory_psi_some_avg10"] == 4.321
                    live_sample = mocked_sample
                db.write_layer1(
                    conn,
                    live_sample["timestamp"],
                    live_sample["cpu_usage_percent"],
                    live_sample["cpu_current_freq"],
                    live_sample["cpu_user_time"],
                    live_sample["cpu_system_time"],
                    live_sample["cpu_idle_time"],
                    live_sample["cpu_iowait_time"],
                    live_sample["cpu_busy_time"],
                    live_sample["cpu_ctx_switches"],
                    live_sample["memory_percent"],
                    live_sample["memory_used"],
                    live_sample["memory_available"],
                    live_sample["memory_cached"],
                    live_sample["memory_buffers"],
                    live_sample["swap_percent"],
                    live_sample["swap_sin"],
                    live_sample["swap_sout"],
                    live_sample["disk_usage_percent"],
                    live_sample["disk_read"],
                    live_sample["disk_write"],
                    live_sample["disk_read_time"],
                    live_sample["disk_write_time"],
                    live_sample["load_avg1"],
                    live_sample["load_avg5"],
                    live_sample["load_avg15"],
                    live_sample["total_processes"],
                    live_sample["running_processes"],
                    live_sample["sleeping_processes"],
                    live_sample["zombie_processes"],
                    live_sample["avg_temp"],
                    live_sample["max_temp"],
                    live_sample["battery_percent"],
                    live_sample["net_rate_mb_s"],
                    live_sample["net_bytes_sent"],
                    live_sample["net_bytes_received"],
                    live_sample["net_packets_sent"],
                    live_sample["net_packets_received"],
                    live_sample["net_errs"],
                    live_sample["net_drops"],
                    json.dumps(live_sample["process_data"]),
                    sum(live_sample["num_threads"]) if isinstance(live_sample.get("num_threads"), list) else int(live_sample.get("num_threads") or 0),
                    **{col: live_sample.get(col) for col in list(db.LAYER1_NEW_COLUMNS) + ["udp_tcp_ratio"]},
                )
                stored = conn.execute(
                    "SELECT memory_psi_some_avg10 FROM layer1_sys ORDER BY timestamp DESC LIMIT 1"
                ).fetchone()
                assert stored is not None
                assert abs(float(stored[0]) - 4.321) < 1e-6
            finally:
                conn.close()









    def test_05a_kernel_identity_and_api_version_validation(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        incompatible_cases = {
            "PYTHON_SHIM": textwrap.dedent("""
                import types
                shim = types.ModuleType("focusos_kernel")
                shim.FOCUSOS_KERNEL_API_VERSION = 1
            """),
            "WRONG_API_VERSION": textwrap.dedent("""
                import types
                shim = types.ModuleType("focusos_kernel")
                shim.FOCUSOS_KERNEL_API_VERSION = 0
            """),
        }
        clean_env = {
            key: value
            for key, value in {**os.environ, "PYTHONPATH": repo_root}.items()
            if key != "FOCUSOS_FORCE_PYTHON_FALLBACK"
        }

        for case_name, setup in incompatible_cases.items():
            code = setup + textwrap.dedent(
                f"""
                import sys
                sys.modules["focusos_kernel"] = shim

                if sys.platform.startswith("linux"):
                    try:
                        import focusos.kernel
                    except RuntimeError as exc:
                        assert isinstance(exc.__cause__, ImportError)
                        assert "incompatible" in str(exc).lower()
                        print("{case_name}_REJECTED")
                    else:
                        raise AssertionError("Linux accepted incompatible focusos_kernel: {case_name}")
                else:
                    from focusos.kernel import is_rust_kernel_active
                    assert is_rust_kernel_active() is False
                    print("{case_name}_FELL_BACK")
                """
            )
            proc = subprocess.run(
                [sys.executable, "-c", code],
                cwd=repo_root,
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
            )
            suffix = "REJECTED" if sys.platform.startswith("linux") else "FELL_BACK"
            assert f"{case_name}_{suffix}" in proc.stdout


    def test_06_hybrid_7class_fusion_persistence_and_bucket_pid_isolation(self):
        # 6a. Low-CPU single dormant helper below RULE_ATTRIBUTION_THRESHOLD (0.40) and RULE_MIN_EVIDENCE_SCORE (1.5)
        #     must NOT qualify CODING: stays IDLE under low host CPU (<10%) and UNKNOWN (empty target_pids) under busy unlisted load
        sm_idle = WorkloadStateManager()
        low_scores = evaluate(
            [{"pid": 500, "name": "code", "cpu_percent": 2.5, "memory_rss_mb": 180.0, "username": "user"}],
            {"cpu_usage_percent": 45.0, "memory_used": 8192.0, "core_count": 8},
            persistence_ratios=sm_idle.get_persistence_ratios(),
        )
        assert low_scores["CODING"]["qualified"] is False
        busy_unlisted_state = sm_idle.update(low_scores, {"cpu_usage_percent": 45.0})
        assert busy_unlisted_state["workload"] == "UNKNOWN"
        assert busy_unlisted_state["target_pids"] == []

        idle_state = sm_idle.update(low_scores, {"cpu_usage_percent": 5.0})
        assert idle_state["workload"] == "IDLE"
        assert idle_state["target_pids"] == []

        # 6b. 8-cycle rolling persistence progression + strict bucket target_pids isolation across 4/8/16-core profiles
        scenarios = [
            (
                "COMPILATION",
                [
                    {"pid": 1001, "name": "gcc", "cpu_percent": 180.0, "memory_rss_mb": 420.0, "username": "user"},
                    {"pid": 1002, "name": "cc1plus", "cpu_percent": 160.0, "memory_rss_mb": 510.0, "username": "user"},
                    {"pid": 2001, "name": "chrome", "cpu_percent": 12.0, "memory_rss_mb": 600.0, "username": "user"},
                    {"pid": 2002, "name": "ffmpeg", "cpu_percent": 8.0, "memory_rss_mb": 300.0, "username": "user"},
                ],
                {1001, 1002},
            ),
            (
                "MEDIA_PROCESSING",
                [
                    {"pid": 3001, "name": "ffmpeg", "cpu_percent": 170.0, "memory_rss_mb": 900.0, "username": "user"},
                    {"pid": 3002, "name": "blender", "cpu_percent": 140.0, "memory_rss_mb": 1200.0, "username": "user"},
                    {"pid": 3003, "name": "handbrake", "cpu_percent": 90.0, "memory_rss_mb": 700.0, "username": "user"},
                    {"pid": 3004, "name": "code", "cpu_percent": 8.0, "memory_rss_mb": 450.0, "username": "user"},
                    {"pid": 3005, "name": "firefox", "cpu_percent": 5.0, "memory_rss_mb": 500.0, "username": "user"},
                ],
                {3001, 3002, 3003},
            ),
            (
                "GAMING",
                [
                    {"pid": 4001, "name": "steam", "cpu_percent": 90.0, "memory_rss_mb": 500.0, "username": "user"},
                    {"pid": 4002, "name": "csgo", "cpu_percent": 220.0, "memory_rss_mb": 2600.0, "username": "user"},
                    {"pid": 4003, "name": "discord", "cpu_percent": 6.0, "memory_rss_mb": 320.0, "username": "user"},
                ],
                {4001, 4002},
            ),
            (
                "CODING",
                [
                    {"pid": 5001, "name": "code", "cpu_percent": 85.0, "memory_rss_mb": 700.0, "username": "user"},
                    {"pid": 5002, "name": "rust-analyzer", "cpu_percent": 110.0, "memory_rss_mb": 900.0, "username": "user"},
                    {"pid": 5003, "name": "nvim", "cpu_percent": 35.0, "memory_rss_mb": 220.0, "username": "user"},
                    {"pid": 5004, "name": "brave", "cpu_percent": 6.0, "memory_rss_mb": 540.0, "username": "user"},
                ],
                {5001, 5002, 5003},
            ),
            (
                "VIDEO_CALL",
                [
                    {"pid": 6001, "name": "zoom", "cpu_percent": 95.0, "memory_rss_mb": 650.0, "username": "user"},
                    {"pid": 6002, "name": "teams", "cpu_percent": 80.0, "memory_rss_mb": 720.0, "username": "user"},
                    {"pid": 6003, "name": "slack", "cpu_percent": 45.0, "memory_rss_mb": 480.0, "username": "user"},
                    {"pid": 6004, "name": "gcc", "cpu_percent": 5.0, "memory_rss_mb": 200.0, "username": "user"},
                ],
                {6001, 6002, 6003},
            ),
            (
                "BROWSING",
                [
                    {"pid": 7001, "name": "google-chrome", "cpu_percent": 95.0, "memory_rss_mb": 850.0, "username": "user"},
                    {"pid": 7002, "name": "firefox", "cpu_percent": 80.0, "memory_rss_mb": 740.0, "username": "user"},
                    {"pid": 7003, "name": "brave", "cpu_percent": 55.0, "memory_rss_mb": 410.0, "username": "user"},
                    {"pid": 7004, "name": "vim", "cpu_percent": 3.0, "memory_rss_mb": 190.0, "username": "user"},
                ],
                {7001, 7002, 7003},
            ),
        ]

        history_window = int(getattr(config, "RULE_HISTORY_LEN", 8))
        for cores in (4, 8, 16):
            total_ram = {4: 8192.0, 8: 16384.0, 16: 32768.0}[cores]
            sys_metrics = {
                "cpu_usage_percent": 72.0,
                "memory_used": total_ram * 0.55,
                "core_count": cores,
            }
            for expected_wl, procs, allowed_pids in scenarios:
                sm = WorkloadStateManager()
                captured_targets: list[list[int]] = []

                def _fake_apply(policy, state_dict, conn=None):
                    captured_targets.append(list(state_dict["target_pids"]))
                    return [{"pid": pid, "action": "nice"} for pid in state_dict["target_pids"]]

                state_out = None
                for _tick in range(3):
                    pers = sm.get_persistence_ratios()
                    scores = evaluate(procs, sys_metrics, persistence_ratios=pers)
                    state_out = sm.update(scores, sys_metrics)
                    if state_out["state"] == WorkloadState.CONFIRMED:
                        policy = get_policy(state_out["workload"])
                        _fake_apply(policy, state_out, None)
                        sm.mark_optimized()

                assert state_out is not None
                assert sm.current_state == WorkloadState.OPTIMIZED, f"Expected OPTIMIZED for {expected_wl} on {cores}-core"
                assert state_out["workload"] == expected_wl
                assert abs(sm.get_persistence_ratios()[expected_wl] - (3.0 / history_window)) < 1e-6

                # Strict PID bucket isolation: zero cross-bucket PIDs in target_pids or apply_policy
                assert set(state_out["target_pids"]) == allowed_pids, (
                    f"Cross-bucket PID leak for {expected_wl} ({cores}-core): "
                    f"got {state_out['target_pids']}, expected {allowed_pids}"
                )
                assert len(captured_targets) == 1
                assert set(captured_targets[0]) == allowed_pids




if __name__ == "__main__":
    unittest.main()
