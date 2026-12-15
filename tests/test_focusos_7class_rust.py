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
from focusos.feature_engineer import (
    FEATURE_COLUMNS,
    extract_features,
    extract_features_from_db,
    extract_features_py,
)
from focusos.kernel import force_python_fallback, is_rust_kernel_active
from focusos.models.classifier import (
    EXPECTED_CLASSES,
    MODELS_DIR,
    PREPROCESSOR_FILENAME,
    WorkloadPredictor,
    predict_live_workload,
)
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
from focusos.sliding_window import close_cached_read_connections
from focusos.state_manager import WorkloadState, WorkloadStateManager
import overhead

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
                close_cached_read_connections()


    def test_02_new_dataset_7_classes_and_unit_alignment(self):
        shipped_csv = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "collectors",
            "focusos_training_data_v5.csv",
        )
        assert os.path.exists(shipped_csv)
        full_df = pd.read_csv(shipped_csv)
        assert set(full_df["workload_label"].unique()) == SEVEN_CLASSES
        assert list(full_df.columns) == FEATURE_COLUMNS + ["workload_label"]
        assert np.isfinite(full_df[FEATURE_COLUMNS].to_numpy()).all()
        assert len(full_df) >= 4200

        # Verify live layer1_sys unit ranges
        assert (full_df["net_variance"] >= 0.0).all()
        assert (full_df["net_variance"] < 350.0).all()  # (MB/s)^2 rather than raw byte^2
        assert (full_df["network_symmetry"].between(0.0, 1.0)).all()
        assert (full_df["thread_count_mean"] >= full_df["process_count_mean"]).all()
        assert (full_df["psi_cpu_some"].between(0.0, 100.0)).all()
        assert (full_df["psi_mem_some"].between(0.0, 100.0)).all()
        assert (full_df["psi_io_some"].between(0.0, 100.0)).all()


    def test_03_json_artifacts_7class_predictions_and_consumer_compat(self):
        assert os.path.exists(os.path.join(MODELS_DIR, PREPROCESSOR_FILENAME))
        assert os.path.exists(os.path.join(MODELS_DIR, "xgboost_model.json"))
        pkl_files = [f for f in os.listdir(MODELS_DIR) if f.endswith(".pkl")]
        assert pkl_files == [], f"Unexpected pickle files in {MODELS_DIR}: {pkl_files}"
        duplicate_mirror = os.path.join(os.path.dirname(os.path.dirname(MODELS_DIR)), "models_saved")
        assert not os.path.exists(duplicate_mirror), f"Duplicate directory still exists: {duplicate_mirror}"

        predictor = WorkloadPredictor()
        assert set(predictor.label_encoder.classes_) == SEVEN_CLASSES
        assert set(EXPECTED_CLASSES) == SEVEN_CLASSES
        assert set(ALL_WORKLOAD_CLASSES) == SEVEN_CLASSES

        eval_csv = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "collectors",
            "focusos_training_data_v5.csv",
        )
        eval_df = pd.read_csv(eval_csv)
        preds = predictor.predict(eval_df[FEATURE_COLUMNS])
        assert isinstance(preds, list) and len(preds) == len(eval_df)

        predicted_classes = {p["workload"] for p in preds}
        assert predicted_classes == SEVEN_CLASSES

        correct = sum(
            1 for p, truth in zip(preds, eval_df["workload_label"]) if p["workload"] == truth
        )
        assert (correct / len(eval_df)) >= 0.96

        for p in preds[:14]:
            prob_sum = sum(p["probabilities"].values())
            assert set(p["probabilities"].keys()) == SEVEN_CLASSES
            assert abs(prob_sum - 100.0) < 0.25

        # Verify live DB -> predict_live_workload -> db.write_workload_event -> OS Doctor & Dashboard consumers
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_db = os.path.join(tmpdir, "consumer_compat.db")
            conn = db.create_connection(tmp_db)
            try:
                win_df = _make_synthetic_window_df(n_rows=30, seed=17)
                for row in win_df.to_dict(orient="records"):
                    conn.execute(
                        """
                        INSERT INTO layer1_sys (
                            timestamp, cpu_usage_percent, memory_percent, swap_percent,
                            net_bytes_sent, net_bytes_recv, net_rate_mb_s, udp_tcp_ratio,
                            disk_read_mb_s, disk_write_mb_s, total_processes, num_threads,
                            load_avg_1, cpu_ctx_switches, cpu_user_time, cpu_system_time,
                            cpu_psi_some_avg10, memory_psi_some_avg10, memory_psi_full_avg10,
                            io_psi_some_avg10, process_data
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            row["timestamp"], row["cpu_usage_percent"], row["memory_percent"],
                            row["swap_percent"], row["net_bytes_sent"], row["net_bytes_recv"],
                            row["net_rate_mb_s"], row["udp_tcp_ratio"], row["disk_read_mb_s"],
                            row["disk_write_mb_s"], row["total_processes"], row["num_threads"],
                            row["load_avg_1"], row["cpu_ctx_switches"], row["cpu_user_time"],
                            row["cpu_system_time"], row["cpu_psi_some_avg10"],
                            row["memory_psi_some_avg10"], row["memory_psi_full_avg10"],
                            row["io_psi_some_avg10"], row["process_data"],
                        ),
                    )
                conn.commit()

                live_res = predict_live_workload(db_path=tmp_db)
                assert live_res["is_valid"] is True
                assert live_res["workload"] in SEVEN_CLASSES
                assert set(live_res["probabilities"].keys()) == SEVEN_CLASSES
                assert live_res["sample_count"] == 30

                db.init_workload_events_table(conn)
                db.write_workload_event(
                    conn,
                    time.time(),
                    "MEDIA_PROCESSING",
                    "OPTIMIZED",
                    0.84,
                    0.31,
                    0.78,
                    76.5,
                    8192.0,
                    "ffmpeg",
                    json.dumps(["ffmpeg (PID 4200) — CPU: 84%, RAM: 920 MB"]),
                    4,
                )

                # Verify OS Doctor consumer reads 7-class workload_events cleanly without consumer changes
                import os_doctor.i_forest_predict as ifp
                with patch.object(ifp, "DB_PATH", tmp_db):
                    wid, conf = ifp._get_default_workload_id()
                    assert wid == 2  # MEDIA_PROCESSING maps to workload_id=2
                    assert abs(conf - 0.78) < 1e-6  # deterministic workload_score, never ML confidence

                # Verify Streamlit Dashboard data_provider reads workload_events cleanly without consumer changes
                import dashboard.data_provider as dp
                with patch.object(dp, "DB_PATH", tmp_db):
                    state_snap = dp.get_latest_focusos_state()
                    assert state_snap is not None
                    assert state_snap["state"] == "OPTIMIZED"
                    assert state_snap["workload"] == "MEDIA_PROCESSING"
                    assert abs(state_snap["score"] - 0.78) < 1e-6
            finally:
                conn.close()
                close_cached_read_connections()


    def test_04_rust_pyo3_numerical_parity_1e6(self):
        assert is_rust_kernel_active() is True

        # 4a. 22-feature sliding-window extraction parity across 24 diverse windows
        modes = ("json_list", "json_dict", "raw_str")
        for idx in range(24):
            cores = (4, 8, 16)[idx % 3]
            n_rows = 1 if idx == 0 else 30
            df = _make_synthetic_window_df(
                n_rows=n_rows,
                seed=500 + idx,
                process_mode=modes[idx % 3],
                inject_nans=(idx % 2 == 1),
            )
            rs_df = extract_features(df, cpu_cores=cores)
            py_df = extract_features_py(df, cpu_cores=cores)
            assert rs_df is not None and py_df is not None
            assert list(rs_df.columns) == FEATURE_COLUMNS
            assert list(py_df.columns) == FEATURE_COLUMNS
            np.testing.assert_allclose(
                rs_df.to_numpy(dtype=np.float64),
                py_df.to_numpy(dtype=np.float64),
                atol=1e-6,
                rtol=0.0,
            )

        # 4b. Process vocabulary & protected process RegexSet parity
        edge_names = [
            "",
            "   ",
            "dash",          # must NOT match 'as' in COMPILATION
            "taskbar",       # must NOT match 'as' in COMPILATION
            "bash",          # must match CODING, NOT 'as' in COMPILATION
            "vivaldi",       # must match BROWSING, not 'ld'
            "google-chrome", # must match BROWSING, not 'go'
            "/usr/bin/clang++-18",
            "/opt/blender/blender",
            "systemd-journald",
            "kworker/u16:2-events_unbound",
            "pipewire-pulse",
            "custom_unlisted_daemon",
        ]
        for bucket_tokens in WORKLOAD_BUCKETS.values():
            edge_names.extend(bucket_tokens)
        edge_names.extend(PROTECTED_NAMES)

        for pname in edge_names:
            assert match_process_to_bucket(pname) == match_process_to_bucket_py(pname), f"Mismatch on {pname!r}"
            assert is_protected_process(pname) == is_protected_process_py(pname), f"Protected mismatch on {pname!r}"

        assert match_processes_batch(edge_names) == match_processes_batch_py(edge_names)
        assert match_process_to_bucket("dash") is None
        assert match_process_to_bucket("bash") == "CODING"

        # 4c. Attribution & dominance score parity across 250 randomized + boundary vectors
        rng = random.Random(2026)
        buckets = list(SEVEN_CLASSES) + ["UNKNOWN"]
        for i in range(250):
            b_cpu = 0.0 if i == 0 else rng.uniform(-5.0, 240.0)
            s_cpu = 0.0 if i == 1 else rng.uniform(0.0, 100.0)
            b_ram = 0.0 if i == 2 else rng.uniform(-10.0, 16384.0)
            s_ram = 0.0 if i == 3 else rng.uniform(0.0, 32768.0)
            p_cnt = 0 if i % 10 == 0 else rng.randint(0, 20)
            b_name = buckets[i % len(buckets)]
            active_w = rng.randint(-2, 12)
            win_n = rng.choice([0, 1, 8, 12])

            c_rs = compute_cpu_attribution(b_cpu, s_cpu)
            c_py = compute_cpu_attribution_py(b_cpu, s_cpu)
            assert abs(c_rs - c_py) <= 1e-6

            r_rs = compute_ram_attribution(b_ram, s_ram)
            r_py = compute_ram_attribution_py(b_ram, s_ram)
            assert abs(r_rs - r_py) <= 1e-6

            e_rs = compute_evidence_score(p_cnt, b_name)
            e_py = compute_evidence_score_py(p_cnt, b_name)
            assert abs(e_rs - e_py) <= 1e-6

            p_rs = compute_persistence_ratio(active_w, win_n)
            p_py = compute_persistence_ratio_py(active_w, win_n)
            assert abs(p_rs - p_py) <= 1e-6

            w_rs = compute_workload_score(c_rs, r_rs, e_rs, p_rs)
            w_py = compute_workload_score_py(c_py, r_py, e_py, p_py)
            assert abs(w_rs - w_py) <= 1e-6


    def test_05_pure_python_fallback_context_and_subprocess(self):
        df = _make_synthetic_window_df(n_rows=30, seed=88)
        procs = [
            {"pid": 301, "name": "ffmpeg", "cpu_percent": 68.0, "memory_rss_mb": 950.0, "username": "user"},
            {"pid": 302, "name": "blender", "cpu_percent": 22.0, "memory_rss_mb": 1400.0, "username": "user"},
            {"pid": 303, "name": "chrome", "cpu_percent": 4.0, "memory_rss_mb": 420.0, "username": "user"},
        ]
        sys_metrics = {"cpu_usage_percent": 94.0, "memory_used": 8192.0, "core_count": 8}

        rs_feats = extract_features(df, cpu_cores=8)
        rs_scores = evaluate(
            procs,
            sys_metrics,
            persistence_ratios={"MEDIA_PROCESSING": 0.75},
        )

        with force_python_fallback():
            assert is_rust_kernel_active() is False
            py_feats = extract_features(df, cpu_cores=8)
            py_scores = evaluate(
                procs,
                sys_metrics,
                persistence_ratios={"MEDIA_PROCESSING": 0.75},
            )

        assert is_rust_kernel_active() is True
        np.testing.assert_allclose(rs_feats.to_numpy(), py_feats.to_numpy(), atol=1e-6)
        for bucket in rs_scores:
            if bucket == "UNKNOWN":
                continue
            assert abs(rs_scores[bucket]["score"] - py_scores[bucket]["score"]) <= 1e-6
            assert abs(rs_scores[bucket]["cpu_attribution"] - py_scores[bucket]["cpu_attribution"]) <= 1e-6
            assert abs(rs_scores[bucket]["ram_attribution"] - py_scores[bucket]["ram_attribution"]) <= 1e-6
            assert rs_scores[bucket]["qualified"] == py_scores[bucket]["qualified"]

        # Explicit fallback remains available for parity testing even when the
        # compiled extension cannot be imported.
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = textwrap.dedent("""
import sys
sys.modules["focusos_kernel"] = None  # Simulate missing compiled Rust wheel
import pandas as pd
from focusos.kernel import is_rust_kernel_active
from focusos.feature_engineer import extract_features
from focusos.models.classifier import WorkloadPredictor
from focusos.rules.rule_engine import evaluate

assert is_rust_kernel_active() is False
df = pd.DataFrame([{
    "timestamp": "2026-12-05T00:00:00+00:00",
    "cpu_usage_percent": 75.0,
    "memory_percent": 55.0,
    "swap_percent": 2.0,
    "net_bytes_sent": 1000.0,
    "net_bytes_recv": 2000.0,
    "net_rate_mb_s": 0.5,
    "udp_tcp_ratio": 0.1,
    "disk_read_mb_s": 12.0,
    "disk_write_mb_s": 18.0,
    "total_processes": 420.0,
    "num_threads": 1300.0,
    "load_avg_1": 6.5,
    "cpu_ctx_switches": 12000.0,
    "cpu_user_time": 100.0,
    "cpu_system_time": 15.0,
    "cpu_psi_some_avg10": 18.0,
    "memory_psi_some_avg10": 1.2,
    "io_psi_some_avg10": 8.5,
    "process_data": '[["ffmpeg", 72.0, 10.0]]',
}])
feats = extract_features(df, cpu_cores=8)
assert feats is not None and len(feats.columns) == 22
pred = WorkloadPredictor().predict(feats)
assert pred["workload"] in {"IDLE","CODING","BROWSING","VIDEO_CALL","COMPILATION","GAMING","MEDIA_PROCESSING"}
scores = evaluate(
    [{"pid": 11, "name": "ffmpeg", "cpu_percent": 72.0, "memory_rss_mb": 900.0}],
    {"cpu_usage_percent": 75.0, "memory_used": 8000.0, "core_count": 1},
)
assert scores["MEDIA_PROCESSING"]["qualified"] is True
assert scores["MEDIA_PROCESSING"]["score"] > 0.4
print("FALLBACK_OK")
        """)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo_root,
            env={
                **os.environ,
                "PYTHONPATH": repo_root,
                "FOCUSOS_FORCE_PYTHON_FALLBACK": "1",
            },
            capture_output=True,
            text=True,
            check=True,
        )
        assert "FALLBACK_OK" in proc.stdout

        # Ordinary missing/broken native imports are fatal on Linux. The
        # original ImportError remains chained for actionable diagnostics.
        fail_fast_code = textwrap.dedent("""
import sys
sys.modules["focusos_kernel"] = None

if sys.platform.startswith("linux"):
    try:
        import focusos.kernel
    except RuntimeError as exc:
        assert isinstance(exc.__cause__, ImportError)
        assert "required on Linux" in str(exc)
        print("LINUX_FAIL_FAST_OK")
    else:
        raise AssertionError("Linux silently accepted a missing focusos_kernel extension")
else:
    from focusos.kernel import is_rust_kernel_active
    assert is_rust_kernel_active() is False
    print("NON_LINUX_FALLBACK_OK")
        """)
        fail_fast_env = {
            key: value
            for key, value in {**os.environ, "PYTHONPATH": repo_root}.items()
            if key != "FOCUSOS_FORCE_PYTHON_FALLBACK"
        }
        fail_fast_proc = subprocess.run(
            [sys.executable, "-c", fail_fast_code],
            cwd=repo_root,
            env=fail_fast_env,
            capture_output=True,
            text=True,
            check=True,
        )
        expected_marker = (
            "LINUX_FAIL_FAST_OK" if sys.platform.startswith("linux") else "NON_LINUX_FALLBACK_OK"
        )
        assert expected_marker in fail_fast_proc.stdout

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


    def test_07_sub_half_ms_and_50k_sqlite_latency_benchmarks(self):
        report = overhead.profile_focusos_hotspots(iterations=40, sqlite_rows=50_000)
        assert report["rust_kernel_active"] is True
        assert report["rust_combined_ms"] < 0.5, (
            f"Expected 30-row feature + 40-proc RegexSet < 0.5 ms, got {report['rust_combined_ms']} ms"
        )
        assert report["sqlite_50k_end_to_end_ms"] < 1.0, (
            f"Expected 50k-row SQLite window + feature + vocab < 1.0 ms, got {report['sqlite_50k_end_to_end_ms']} ms"
        )


if __name__ == "__main__":
    unittest.main()
