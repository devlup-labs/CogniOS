"""Parity, regression, rolling IQR, kernel guardrail, and contract tests for OS Doctor."""
from datetime import datetime, timedelta, timezone
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import warnings

import numpy as np
import pandas as pd
import sklearn

import config
from config import OS_DOCTOR_MODELS_DIR, WORKLOADS
import db
from os_doctor import alerts_db, llm_layer, rule_diagnosis
from os_doctor.featuring import (
    CONTINUOUS_LINUX_FEATURES,
    JsonRobustScaler,
    ML_FEATURES,
    PROC_ML_FEATURES,
    ZERO_AT_REST_FEATURES,
    evaluate_kernel_guardrails,
    fit_and_save_scaler,
    load_scaler,
)
from os_doctor.i_forest_predict import (
    JsonIsolationForest,
    RollingIQRCalibrator,
    evaluate_anomaly_tick,
    flag_anomaly,
    load_available_models,
    verify_forest_manifest_entry,
)
from os_doctor.i_forest_train import (
    MANIFEST_FILENAME,
    MIN_TRAINING_ROWS,
    count_feature_splits,
    train_isolation_forest_model,
)
from os_doctor.os_doctor_db import (
    create_connection as create_train_conn,
    generate_linux_workload_dataframe,
    resolve_workload_id,
    write_to_os_doctor_train,
)


# All 16 Linux features that had 0 splits in the previously shipped macOS-trained models.
PREVIOUSLY_BLIND_LINUX_FEATURES = {
    "nr_running_per_core": 6.5,
    "involuntary_context_switch_rate": 18000.0,
    "uninterruptible_d_state_count": 4.0,
    "cpu_iowait_time": 35.0,
    "cpu_psi_some_avg10": 40.0,
    "memory_psi_full_avg10": 8.5,
    "direct_reclaim_rate": 45.0,
    "major_page_fault_rate": 60.0,
    "swap_out_rate": 12.0,
    "io_psi_some_avg10": 35.0,
    "io_psi_full_avg10": 15.0,
    "open_fds_gradient": 55.0,
    "zombie_process_count": 9.0,
    "cpu_frequency_deviation": -900.0,
    "thermal_throttling_events": 4.0,
    "tcp_retrans_rate": 18.0,
}


def _populate_telemetry_db(db_path: str, workload_row: dict, n_sys: int = 125, n_proc: int = 26) -> None:
    """Populate a minimal SQLite telemetry DB (layer1_sys + layer2_proc) for end-to-end flag_anomaly tests."""
    conn = db.create_connection(db_path)
    db.init_layer2_db(conn)
    base_ts = datetime.now(timezone.utc) - timedelta(seconds=n_sys)

    for i in range(n_sys):
        ts = (base_ts + timedelta(seconds=i)).isoformat()
        db.write_layer1(
            conn,
            ts,
            workload_row["cpu_usage_percent"],
            2800.0 + (workload_row["cpu_frequency_deviation"] if i == n_sys - 1 else 0.0),
            100.0 + i,
            20.0 + i * 0.2,
            500.0 + i,
            workload_row["cpu_iowait_time"],
            120.0 + i,
            1000 + i * 50,
            workload_row["memory_percent"],
            4 * 1024 * 1024 * 1024,
            4 * 1024 * 1024 * 1024,
            1024 * 1024 * 1024,
            256 * 1024 * 1024,
            2.0,
            0,
            0,
            45.0,
            workload_row["disk_read_mb_s"],
            workload_row["disk_write_mb_s"],
            100 + i,
            100 + i,
            0.5,
            0.2,
            0.2,
            220,
            2,
            218,
            int(workload_row["zombie_process_count"]),
            52.0,
            58.0,
            95.0,
            0.05,
            10000 + i * 100,
            20000 + i * 200,
            100 + i,
            200 + i,
            0,
            0,
            "[]",
            180,
            nr_running_per_core=workload_row["nr_running_per_core"],
            involuntary_context_switch_rate=workload_row["involuntary_context_switch_rate"],
            uninterruptible_d_state_count=int(workload_row["uninterruptible_d_state_count"]),
            cpu_iowait_percent=workload_row["cpu_iowait_time"],
            cpu_psi_some_avg10=workload_row["cpu_psi_some_avg10"],
            memory_psi_full_avg10=workload_row["memory_psi_full_avg10"],
            io_psi_some_avg10=workload_row["io_psi_some_avg10"],
            io_psi_full_avg10=workload_row["io_psi_full_avg10"],
            direct_reclaim_rate=workload_row["direct_reclaim_rate"],
            major_page_fault_rate=workload_row["major_page_fault_rate"],
            swap_out_rate=workload_row["swap_out_rate"],
            io_latency=workload_row["io_latency"],
            system_open_fds=1200 + (int(workload_row["open_fds_gradient"]) if i == n_sys - 1 else 0),
            thermal_throttling_events=workload_row["thermal_throttling_events"],
            tcp_retrans_rate=workload_row["tcp_retrans_rate"],
            udp_tcp_ratio=0.12,
        )

    top_cpu = [{"pid": 4242, "ppid": 1, "name": "app_worker", "status": "running", "cpu_peak": workload_row["cpu_usage_percent"]}]
    top_mem = [{"pid": 4242, "ppid": 1, "name": "app_worker", "status": "running", "ram_peak": 512.0, "open_fds": 64}]
    for _ in range(n_proc):
        db.write_layer2(conn, top_cpu, top_mem)
    conn.close()


class TestOSDoctorBaselines(unittest.TestCase):
    """End-to-end validation of Linux baselines, rolling IQR calibration, and kernel guardrails."""

    def test_01_shipped_models_exist_and_unpickle_cleanly(self):
        """All 4 pinned JSON IsolationForest models, 4 scaler_*.json files, and manifest.json load cleanly without joblib."""
        self.assertEqual(sorted(WORKLOADS.keys()), [0, 1, 2, 3])
        manifest_path = os.path.join(OS_DOCTOR_MODELS_DIR, MANIFEST_FILENAME)
        self.assertTrue(os.path.isfile(manifest_path), "Missing OS Doctor manifest.json")
        stale_joblibs = [
            f for f in os.listdir(OS_DOCTOR_MODELS_DIR)
            if f.endswith(".joblib")
        ]
        self.assertEqual(stale_joblibs, [], f"Legacy joblib files remain: {stale_joblibs}")

        for wid, cfg in WORKLOADS.items():
            self.assertTrue(os.path.isfile(cfg["model_path"]), f"Missing model for {cfg['name']}")
            self.assertTrue(cfg["model_path"].endswith(".json"), f"Model path must be JSON: {cfg['model_path']}")
            self.assertTrue(os.path.isfile(cfg["scaler_path"]), f"Missing scaler for {cfg['name']}")
            self.assertTrue(cfg["scaler_path"].endswith(".json"), f"Scaler path must be JSON: {cfg['scaler_path']}")

            with warnings.catch_warnings(record=True) as caught, \
                 patch.dict(sys.modules, {"joblib": None}):
                warnings.simplefilter("always")
                entry = verify_forest_manifest_entry(cfg["model_path"], wid, cfg["name"])
                model = JsonIsolationForest.from_json_file(cfg["model_path"], manifest_entry=entry)
                scaler = load_scaler(cfg["scaler_path"])

            sklearn_warns = [
                w for w in caught
                if "sklearn" in str(w.filename).lower()
                or "InconsistentVersionWarning" in type(w.message).__name__
            ]
            self.assertEqual(sklearn_warns, [], f"Unexpected sklearn warnings for {cfg['name']}: {sklearn_warns}")
            self.assertEqual(entry["sklearn_version"], sklearn.__version__)
            self.assertIsInstance(scaler, JsonRobustScaler)
            self.assertEqual(len(scaler.center_), len(ML_FEATURES))
            self.assertEqual(len(scaler.scale_), len(ML_FEATURES))
            self.assertEqual(list(scaler.feature_names_in_), ML_FEATURES)
            self.assertEqual(model.n_features_in_, len(ML_FEATURES))

    def test_02_shipped_models_max_samples_and_continuous_feature_splits(self):
        """Each shipped IsolationForest has max_samples_ == 256 and positive splits on all continuous Linux features."""
        for wid, cfg in WORKLOADS.items():
            entry = verify_forest_manifest_entry(cfg["model_path"], wid, cfg["name"])
            model = JsonIsolationForest.from_json_file(cfg["model_path"], manifest_entry=entry)
            scaler = load_scaler(cfg["scaler_path"])
            self.assertEqual(
                model.max_samples_,
                256,
                f"Workload '{cfg['name']}' expected max_samples_ == 256, got {model.max_samples_}",
            )

            splits = count_feature_splits(model)
            zero_continuous = [feat for feat in CONTINUOUS_LINUX_FEATURES if splits[feat] <= 0]
            self.assertEqual(
                zero_continuous,
                [],
                f"Workload '{cfg['name']}' has zero splits on continuous features: {zero_continuous}",
            )

            # Verify stall score delta is strictly negative when spiking continuous Linux features
            baseline_vec = np.array([scaler.center_], dtype=np.float64)
            normal_scaled = scaler.transform(baseline_vec)
            normal_score = float(model.decision_function(normal_scaled)[0])

            for feat in ("cpu_psi_some_avg10", "io_psi_some_avg10", "open_fds_gradient", "tcp_retrans_rate"):
                idx = ML_FEATURES.index(feat)
                fault_vec = baseline_vec.copy()
                fault_vec[0, idx] = baseline_vec[0, idx] + max(40.0, 12.0 * scaler.scale_[idx])
                fault_score = float(model.decision_function(scaler.transform(fault_vec))[0])
                self.assertLess(
                    fault_score,
                    normal_score,
                    f"Expected negative IsolationForest score delta on {feat} for {cfg['name']}",
                )

    def test_03_training_blocks_non_linux_small_samples_and_null_proc(self):
        """train_isolation_forest_model blocks export on non-Linux, <256 rows, or NULL /proc columns."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "train_test.db")
            m_path = os.path.join(tmpdir, "model.json")
            s_path = os.path.join(tmpdir, "scaler.json")

            df_valid, ts_valid = generate_linux_workload_dataframe(0, n_rows=260, seed=7)
            write_to_os_doctor_train(df_valid, ts_valid, os_doctor_db_path=db_path, workload_id=0)

            # 1. Non-Linux platform blocked
            with patch("os_doctor.i_forest_train.sys.platform", "darwin"):
                with self.assertRaises(RuntimeError):
                    train_isolation_forest_model(0, os_doctor_db_path=db_path, model_path=m_path, scaler_path=s_path)
            self.assertFalse(os.path.exists(m_path))
            self.assertFalse(os.path.exists(s_path))

            # 2. Fewer than 256 rows blocked
            small_db = os.path.join(tmpdir, "small.db")
            write_to_os_doctor_train(df_valid.iloc[:25], ts_valid[:25], os_doctor_db_path=small_db, workload_id=0)
            with self.assertRaises(ValueError):
                train_isolation_forest_model(0, os_doctor_db_path=small_db, model_path=m_path, scaler_path=s_path)
            self.assertFalse(os.path.exists(m_path))
            self.assertFalse(os.path.exists(s_path))

            # 3. NULL /proc column blocked
            null_db = os.path.join(tmpdir, "null_proc.db")
            conn = create_train_conn(null_db, workload_id=0)
            df_null = df_valid.copy()
            df_null.insert(0, "timestamp", ts_valid)
            df_null.loc[5, "cpu_psi_some_avg10"] = None
            df_null.to_sql(WORKLOADS[0]["table"], conn, if_exists="append", index=False)
            conn.close()

            with self.assertRaises(ValueError):
                train_isolation_forest_model(0, os_doctor_db_path=null_db, model_path=m_path, scaler_path=s_path)
            self.assertFalse(os.path.exists(m_path))
            self.assertFalse(os.path.exists(s_path))

            # 4. Valid Linux >= 256 rows succeeds and writes JSON scaler + manifest.json
            model, scaler = train_isolation_forest_model(
                0, os_doctor_db_path=db_path, model_path=m_path, scaler_path=s_path
            )
            self.assertTrue(os.path.isfile(m_path))
            self.assertTrue(os.path.isfile(s_path))
            self.assertTrue(os.path.isfile(os.path.join(tmpdir, MANIFEST_FILENAME)))
            self.assertIsInstance(scaler, JsonRobustScaler)
            self.assertEqual(model.max_samples_, MIN_TRAINING_ROWS)

    def test_04_parameterized_linux_collector_all_workloads(self):
        """Duplicate collectors are removed and os_doctor_db.py supports WORKLOADS[0..3]."""
        os_doc_dir = os.path.join(config.BASE_DIR, "os_doctor")
        for suffix in ("i", "b", "c", "g"):
            dup_file = os.path.join(os_doc_dir, f"os_doctor_db_{suffix}.py")
            self.assertFalse(os.path.exists(dup_file), f"Duplicate collector {dup_file} should be removed")

        self.assertEqual(resolve_workload_id(0), 0)
        self.assertEqual(resolve_workload_id("idle"), 0)
        self.assertEqual(resolve_workload_id("browsing"), 1)
        self.assertEqual(resolve_workload_id("coding"), 2)
        self.assertEqual(resolve_workload_id("gaming"), 3)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "collector.db")
            df_sample, ts_sample = generate_linux_workload_dataframe(2, n_rows=256, seed=11)

            for wid, cfg in WORKLOADS.items():
                written = write_to_os_doctor_train(
                    df_sample.iloc[:4],
                    ts_sample[:4],
                    os_doctor_db_path=db_path,
                    workload_id=wid,
                )
                self.assertEqual(written, 4)
                conn = sqlite3.connect(db_path)
                cnt = conn.execute(f"SELECT COUNT(*) FROM {cfg['table']}").fetchone()[0]
                conn.close()
                self.assertEqual(cnt, 4)

            # Rejects NULL /proc row
            bad_df = df_sample.iloc[:2].copy()
            bad_df.loc[bad_df.index[0], "nr_running_per_core"] = np.nan
            with self.assertRaises(ValueError):
                write_to_os_doctor_train(bad_df, ts_sample[:2], os_doctor_db_path=db_path, workload_id=0)

    def test_05_idle_uses_idle_baseline_and_missing_assets_never_fallback_to_coding(self):
        """flag_anomaly with workload_id=0 uses idle baseline and logs degraded state if missing (no coding fallback)."""
        idle_df, _ = generate_linux_workload_dataframe(0, n_rows=256, seed=21)
        idle_row = idle_df.iloc[0].to_dict()

        with tempfile.TemporaryDirectory() as tmpdir:
            telem_db = os.path.join(tmpdir, "telem.db")
            _populate_telemetry_db(telem_db, idle_row)
            captured_alerts = []

            # 1. Normal execution with all 4 models present: workload_id=0 uses 'idle'
            res_normal = flag_anomaly(
                get_workload_id=lambda: (0, 0.92),
                max_ticks=1,
                poll_interval=0.0,
                db_path=telem_db,
                alert_writer=lambda d, m: captured_alerts.append((d, m)),
            )
            self.assertEqual(len(res_normal), 1)
            self.assertEqual(res_normal[0]["workload_id"], 0)
            self.assertEqual(res_normal[0]["workload_name"], "idle")
            self.assertFalse(res_normal[0]["degraded"])
            self.assertFalse(res_normal[0]["is_anomaly"])
            self.assertEqual(captured_alerts, [])

            # 2. Missing idle assets: logs explicit DEGRADED STATE and NEVER substitutes coding (id=2)
            partial_workloads = {wid: dict(cfg) for wid, cfg in WORKLOADS.items()}
            partial_workloads[0]["model_path"] = os.path.join(tmpdir, "nonexistent_idle.json")
            partial_workloads[0]["scaler_path"] = os.path.join(tmpdir, "nonexistent_scaler.json")

            stdout_buf = io.StringIO()
            with patch("sys.stdout", stdout_buf):
                res_degraded = flag_anomaly(
                    get_workload_id=lambda: (0, 0.92),
                    max_ticks=1,
                    poll_interval=0.0,
                    db_path=telem_db,
                    workloads_cfg=partial_workloads,
                    alert_writer=lambda d, m: captured_alerts.append((d, m)),
                )
            output = stdout_buf.getvalue()
            self.assertIn("DEGRADED STATE", output)
            self.assertEqual(len(res_degraded), 1)
            self.assertTrue(res_degraded[0]["degraded"])
            self.assertEqual(res_degraded[0]["workload_id"], 0)
            self.assertEqual(res_degraded[0]["workload_name"], "idle")
            self.assertNotEqual(res_degraded[0]["workload_name"], "coding")

    def test_06_config_dead_shims_pruned_and_linux_diagnosis_guidance(self):
        """Dead MODEL_PATH/SCALER_PATH shims are pruned and macOS Activity Monitor guidance is replaced."""
        self.assertFalse(hasattr(config, "MODEL_PATH"))
        self.assertFalse(hasattr(config, "SCALER_PATH"))

        macos_terms = ("Activity Monitor", "Time Machine", "Spotlight", "Disk Utility", "iStatMenus")
        for cat, tmpl in rule_diagnosis.CATEGORY_TEMPLATES.items():
            joined = " ".join(tmpl["recommendations_fmt"])
            for term in macos_terms:
                self.assertNotIn(term, joined, f"macOS term '{term}' still present in {cat} recommendations")

        baselines = rule_diagnosis.load_all_baselines()
        self.assertEqual(sorted(baselines.keys()), [0, 1, 2, 3])
        diag = rule_diagnosis.diagnose(
            raw={"cpu_usage_percent": 96.0, "nr_running_per_core": 6.0},
            baseline=baselines[3],
            metadata={"cpu_1_name": "shader_compile", "cpu_1_pid": 999, "cpu_1_cpu_peak": 95.0},
            workload_name="gaming",
            focusos_confidence=90.0,
        )
        self.assertTrue(any("htop" in r or "ps " in r for r in diag["recommendations"]))

    def test_07_parity_100_percent_recall_across_all_16_previously_blind_linux_features(self):
        """Injecting faults in any of the 16 previously blind Linux features achieves 100% anomaly recall."""
        models = load_available_models()
        self.assertEqual(sorted(models.keys()), [0, 1, 2, 3])

        for wid in sorted(WORKLOADS):
            df_clean, _ = generate_linux_workload_dataframe(wid, n_rows=256, seed=55 + wid)
            clean_median = df_clean.median(numeric_only=True).to_dict()
            calibrator = RollingIQRCalibrator()

            recalled = 0
            for feat, fault_value in PREVIOUSLY_BLIND_LINUX_FEATURES.items():
                fault_row = dict(clean_median)
                fault_row[feat] = fault_value
                if feat == "cpu_frequency_deviation":
                    # Frequency drops are pathological only under active CPU demand / thermal contention
                    # (low-load idle downclocking with 0 thermal events is normal DVFS power saving).
                    fault_row["cpu_usage_percent"] = max(float(fault_row.get("cpu_usage_percent", 0.0)), 60.0)
                fault_df = pd.DataFrame([fault_row], columns=ML_FEATURES)
                res = evaluate_anomaly_tick(
                    raw_df=fault_df,
                    metadata={"timestamp": "2026-12-05T00:00:00+00:00"},
                    workload_id=wid,
                    focusos_confidence=0.90,
                    models=models,
                    calibrator=calibrator,
                    persist_alert=False,
                )
                self.assertTrue(
                    res["is_anomaly"],
                    f"Missed fault on '{feat}'={fault_value} under workload '{WORKLOADS[wid]['name']}'",
                )
                recalled += 1

            self.assertEqual(recalled, len(PREVIOUSLY_BLIND_LINUX_FEATURES))

    def test_08_zero_false_positives_idle_cooldown_and_65pct_gaming_with_rolling_iqr(self):
        """
        Clean IDLE cooldown and normal 65% CPU gaming across 8 GB and 64 GB hosts produce 0 false alerts,
        and anomalous incidents never corrupt rolling host quantiles.
        """
        models = load_available_models()
        calibrator = RollingIQRCalibrator(window_size=60, min_ticks=5, warmup_ticks=15, max_blend=0.80)

        # 1. Clean IDLE cooldown after active coding (30 ticks, negative CPU gradient during cooldown)
        idle_df, _ = generate_linux_workload_dataframe(0, n_rows=256, seed=301)
        idle_false_alerts = 0
        for i in range(30):
            row = idle_df.iloc[i].copy()
            row["cpu_usage_percent"] = 2.8
            row["cpu_usage_percent_gradient"] = -1.4 if i < 5 else -0.1
            res = evaluate_anomaly_tick(
                raw_df=pd.DataFrame([row], columns=ML_FEATURES),
                metadata={"timestamp": f"2026-12-05T01:00:{i:02d}+00:00"},
                workload_id=0,
                focusos_confidence=0.92,
                models=models,
                calibrator=calibrator,
                persist_alert=False,
            )
            if res["is_anomaly"]:
                idle_false_alerts += 1
        self.assertEqual(idle_false_alerts, 0, "Expected zero false alerts during clean IDLE cooldown")

        # 2. Sustained 65% CPU gaming on an 8 GB laptop (steady ~82% RAM) and a 64 GB desktop (steady ~20% RAM)
        gaming_df, _ = generate_linux_workload_dataframe(3, n_rows=256, seed=401)
        for host_label, steady_ram in (("8GB_laptop", 82.0), ("64GB_desktop", 20.0)):
            host_cal = RollingIQRCalibrator(window_size=60, min_ticks=5, warmup_ticks=15, max_blend=0.80)
            gaming_false_alerts = 0
            for i in range(25):
                row = gaming_df.iloc[i].copy()
                row["cpu_usage_percent"] = 65.0 + (i % 5 - 2) * 0.8
                row["memory_percent"] = steady_ram + (i % 3 - 1) * 0.4
                res = evaluate_anomaly_tick(
                    raw_df=pd.DataFrame([row], columns=ML_FEATURES),
                    metadata={"timestamp": f"2026-12-05T02:00:{i:02d}+00:00"},
                    workload_id=3,
                    focusos_confidence=0.94,
                    models=models,
                    calibrator=host_cal,
                    persist_alert=False,
                )
                if res["is_anomaly"]:
                    gaming_false_alerts += 1

            self.assertEqual(
                gaming_false_alerts,
                0,
                f"Expected zero false alerts on 65% CPU gaming for {host_label}",
            )
            eff_center, _ = host_cal.effective_center_and_scale(3, models[3]["scaler"])
            mem_idx = ML_FEATURES.index("memory_percent")
            # Calibrated center moved toward local steady_ram
            static_mem_center = models[3]["scaler"].center_[mem_idx]
            self.assertLess(
                abs(eff_center[mem_idx] - steady_ram),
                abs(static_mem_center - steady_ram),
                f"Rolling IQR center did not adapt toward {host_label} RAM median",
            )

            # 3. Inject anomalous kernel stall + memory thrash ticks and verify baseline centers do not shift
            pre_count = host_cal.sample_count(3)
            pre_center, _ = host_cal.effective_center_and_scale(3, models[3]["scaler"])

            incident_row = gaming_df.iloc[0].copy()
            incident_row["cpu_usage_percent"] = 99.5
            incident_row["memory_percent"] = 98.5
            incident_row["memory_psi_full_avg10"] = 18.0
            incident_row["direct_reclaim_rate"] = 120.0
            incident_row["uninterruptible_d_state_count"] = 6.0

            inc_res = evaluate_anomaly_tick(
                raw_df=pd.DataFrame([incident_row], columns=ML_FEATURES),
                metadata={"timestamp": "2026-12-05T02:30:00+00:00"},
                workload_id=3,
                focusos_confidence=0.94,
                models=models,
                calibrator=host_cal,
                persist_alert=False,
            )
            self.assertTrue(inc_res["is_anomaly"])
            post_center, _ = host_cal.effective_center_and_scale(3, models[3]["scaler"])
            self.assertEqual(host_cal.sample_count(3), pre_count)
            np.testing.assert_allclose(pre_center, post_center)

    def test_09_alerts_db_downstream_contract_llm_layer_and_dashboard(self):
        """Alerts from IsolationForest and kernel guardrails process cleanly in llm_layer and dashboard."""
        import dashboard.data_provider as dp

        models = load_available_models()
        calibrator = RollingIQRCalibrator()
        coding_df, _ = generate_linux_workload_dataframe(2, n_rows=256, seed=601)

        # Guardrail-triggered D-state + PSI fault
        guardrail_row = coding_df.iloc[0].copy()
        guardrail_row["uninterruptible_d_state_count"] = 5.0
        guardrail_row["io_psi_full_avg10"] = 14.0

        # IsolationForest multivariate outlier
        if_row = coding_df.iloc[1].copy()
        if_row["cpu_usage_percent"] = 99.0
        if_row["cpu_usage_percent_gradient"] = 45.0
        if_row["memory_percent"] = 97.0
        if_row["disk_write_mb_s"] = 180.0
        if_row["thread_count_gradient"] = 90.0

        metadata = {
            "timestamp": "2026-12-05T03:00:00+00:00",
            "cpu_1_pid": 31337,
            "cpu_1_ppid": 1,
            "cpu_1_name": "cargo_build",
            "cpu_1_status": "disk-sleep",
            "cpu_1_cpu_peak": 88.5,
            "ram_1_pid": 31337,
            "ram_1_ppid": 1,
            "ram_1_name": "cargo_build",
            "ram_1_status": "disk-sleep",
            "ram_1_peak": 1420.0,
            "ram_1_open_fds": 512,
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_alerts_db = os.path.join(tmpdir, "alerts.db")
            with patch.object(alerts_db, "ALERTS_DB_PATH", temp_alerts_db), \
                 patch.object(llm_layer, "ALERTS_DB_PATH", temp_alerts_db), \
                 patch.object(dp, "ALERTS_DB_PATH", temp_alerts_db), \
                 patch.object(llm_layer, "notify_critical", lambda *a, **k: None), \
                 patch.object(
                     llm_layer,
                     "call_gemma",
                     return_value=json.dumps({
                         "cause": "Processes blocked in D-state under heavy block I/O stall.",
                         "suggested_action": "Inspect stuck tasks with 'iotop -o' and 'ps -eo stat,pid,comm'.",
                     }),
                 ):
                llm_layer._recent_calls.clear()

                for row in (if_row, guardrail_row):
                    res = evaluate_anomaly_tick(
                        raw_df=pd.DataFrame([row], columns=ML_FEATURES),
                        metadata=metadata,
                        workload_id=2,
                        focusos_confidence=0.91,
                        models=models,
                        calibrator=calibrator,
                        persist_alert=True,
                    )
                    self.assertTrue(res["is_anomaly"])
                    self.assertIn("raw", res["payload"])
                    self.assertIn("scaled", res["payload"])
                    self.assertIn("anomaly_score", res["payload"])
                    self.assertLess(res["payload"]["anomaly_score"], 0.0)

                conn = alerts_db.create_connection(temp_alerts_db)
                llm_layer.init_diagnoses_table(conn)
                undiagnosed = llm_layer.fetch_undiagnosed_alerts(conn)
                self.assertEqual(len(undiagnosed), 2)

                for alert_id, meta_json, data_json in undiagnosed:
                    llm_layer.process_alert(conn, alert_id, meta_json, data_json)
                conn.close()

                score_info = dp.get_os_doctor_anomaly_score()
                self.assertGreater(score_info["score"], 45)
                diagnoses = dp.get_os_doctor_diagnoses(limit=10)
                self.assertEqual(len(diagnoses), 2)
                self.assertIn("uninterruptible_d_state_count", diagnoses[0]["raw_metrics"])
                self.assertIn("uninterruptible_d_state_count", diagnoses[0]["scaled_metrics"])


    def test_11_json_robust_scaler_1e6_parity_and_diagnosis_no_joblib(self):
        """JsonRobustScaler matches sklearn RobustScaler within 1e-6 and diagnosis loaders never call joblib.load."""
        from sklearn.preprocessing import RobustScaler

        with tempfile.TemporaryDirectory() as tmpdir:
            for wid in sorted(WORKLOADS):
                df_train, _ = generate_linux_workload_dataframe(wid, n_rows=512, seed=42)
                df_eval, _ = generate_linux_workload_dataframe(wid, n_rows=256, seed=900 + wid)

                sk_scaler = RobustScaler()
                sk_train = sk_scaler.fit_transform(df_train[ML_FEATURES].values)
                sk_eval = sk_scaler.transform(df_eval[ML_FEATURES].values)

                s_path = os.path.join(tmpdir, f"scaler_{WORKLOADS[wid]['name']}.json")
                j_scaler, j_train_df = fit_and_save_scaler(
                    df_train, scaler_path=s_path, threshold=0.0, offset=-0.54
                )
                reloaded = load_scaler(s_path)
                j_eval = reloaded.transform(df_eval[ML_FEATURES].values)

                np.testing.assert_allclose(j_train_df.values, sk_train, atol=1e-6, rtol=0.0)
                np.testing.assert_allclose(j_eval, sk_eval, atol=1e-6, rtol=0.0)
                np.testing.assert_allclose(reloaded.center_, sk_scaler.center_, atol=1e-6, rtol=0.0)
                np.testing.assert_allclose(reloaded.scale_, sk_scaler.scale_, atol=1e-6, rtol=0.0)
                self.assertAlmostEqual(reloaded.offset_, -0.54, places=6)

            # Verify rule_diagnosis loads all 4 baselines without ever importing or calling joblib
            with patch.dict(sys.modules, {"joblib": None}):
                rule_bases = rule_diagnosis.load_all_baselines()

            self.assertEqual(sorted(rule_bases.keys()), [0, 1, 2, 3])
            for wid in sorted(WORKLOADS):
                shipped_scaler = load_scaler(WORKLOADS[wid]["scaler_path"])
                for idx, feat in enumerate(ML_FEATURES):
                    self.assertAlmostEqual(rule_bases[wid]["center"][feat], float(shipped_scaler.center_[idx]), places=6)
                    self.assertAlmostEqual(rule_bases[wid]["scale"][feat], float(shipped_scaler.scale_[idx]), places=6)

    def test_12_manifest_version_and_digest_tamper_rejected_before_unpickling(self):
        """Manifest validation rejects sklearn version drift, feature mismatch, and SHA-256 tampering before loading models."""
        import shutil

        with tempfile.TemporaryDirectory() as tmpdir:
            m_copy = os.path.join(tmpdir, "iso_forest_idle.json")
            s_copy = os.path.join(tmpdir, "scaler_idle.json")
            manifest_copy = os.path.join(tmpdir, MANIFEST_FILENAME)
            shutil.copy2(WORKLOADS[0]["model_path"], m_copy)
            shutil.copy2(WORKLOADS[0]["scaler_path"], s_copy)
            shutil.copy2(os.path.join(OS_DOCTOR_MODELS_DIR, MANIFEST_FILENAME), manifest_copy)

            # 1. Version mismatch rejected before loading
            with open(manifest_copy, "r", encoding="utf-8") as fh:
                manifest_data = json.load(fh)
            orig_ver = manifest_data["models"]["iso_forest_idle.json"]["sklearn_version"]
            manifest_data["models"]["iso_forest_idle.json"]["sklearn_version"] = "1.9.0"
            with open(manifest_copy, "w", encoding="utf-8") as fh:
                json.dump(manifest_data, fh)

            custom_cfg = {0: {"name": "idle", "table": "os_doctor_train_i", "model_path": m_copy, "scaler_path": s_copy}}
            with patch.object(JsonIsolationForest, "from_json_file", side_effect=AssertionError("from_json_file should not run on bad manifest")):
                with self.assertRaisesRegex(ValueError, "scikit-learn version mismatch"):
                    verify_forest_manifest_entry(m_copy, 0, "idle")
                self.assertEqual(load_available_models(workloads_cfg=custom_cfg), {})

            # Restore version, corrupt SHA-256 -> rejected before loading
            manifest_data["models"]["iso_forest_idle.json"]["sklearn_version"] = orig_ver
            manifest_data["models"]["iso_forest_idle.json"]["sha256"] = "0" * 64
            with open(manifest_copy, "w", encoding="utf-8") as fh:
                json.dump(manifest_data, fh)

            with patch.object(JsonIsolationForest, "from_json_file", side_effect=AssertionError("from_json_file should not run on bad sha256")):
                with self.assertRaisesRegex(ValueError, "SHA-256 digest mismatch"):
                    verify_forest_manifest_entry(m_copy, 0, "idle")
                self.assertEqual(load_available_models(workloads_cfg=custom_cfg), {})

            # Degraded mode cleanly handles manifest validation failure without crashing
            loaded = load_available_models(workloads_cfg=custom_cfg)
            self.assertEqual(loaded, {})

    def test_13_ui_status_states_and_cpu_time_split(self):
        """Dashboard sidebar badge, OS Doctor warmup/host-adapted states, and CPU User/Sys bar use real telemetry."""
        import db
        from dashboard import app as dash_app
        from dashboard import data_provider as dp
        from dashboard.views import os_doctor_view

        self.assertIn("DAEMON ONLINE", dash_app.render_sidebar_daemon_badge({"is_running": True}))
        self.assertIn("DAEMON IDLE", dash_app.render_sidebar_daemon_badge({"is_running": False}))
        self.assertEqual(os_doctor_view.compute_cpu_time_split(8.0, 2.0), (80.0, 20.0))
        self.assertEqual(os_doctor_view.compute_cpu_time_split("N/A", "N/A"), (0.0, 0.0))

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_alerts = os.path.join(tmpdir, "alerts.db")
            temp_telem = os.path.join(tmpdir, "telemetry.db")
            temp_osd = os.path.join(tmpdir, "os_doctor.db")
            conn = db.create_connection(temp_telem)
            db.init_layer2_db(conn)
            conn.close()

            with patch.object(config, "ALERTS_DB_PATH", temp_alerts), \
                 patch.object(config, "DB_PATH", temp_telem), \
                 patch.object(config, "OS_DOCTOR_DB_PATH", temp_osd), \
                 patch.object(config, "HOST_WORKLOADS", {}):
                dp.clear_dashboard_caches()
                warmup_info = dp.get_os_doctor_anomaly_score()
                self.assertEqual(warmup_info["score"], 0)
                self.assertEqual(warmup_info["status"], "WARMING UP")
                self.assertEqual(warmup_info["model_label"], "MODEL: i-Forest (Warming Up)")

                host_dir = os.path.join(tmpdir, "host_models")
                os.makedirs(host_dir, exist_ok=True)
                hm = os.path.join(host_dir, "iso_forest_idle.json")
                hs = os.path.join(host_dir, "scaler_idle.json")
                with open(hm, "wb") as f1, open(hs, "w", encoding="utf-8") as f2:
                    f1.write(b"stub")
                    f2.write("{}")
                with patch.object(
                    config,
                    "HOST_WORKLOADS",
                    {0: {"name": "idle", "table": "os_doctor_train_i", "model_path": hm, "scaler_path": hs}},
                ):
                    dp.clear_dashboard_caches()
                    adapted_info = dp.get_os_doctor_anomaly_score()
                    self.assertEqual(adapted_info["score"], 0)
                    self.assertEqual(adapted_info["status"], "NOMINAL")
                    self.assertEqual(adapted_info["model_label"], "MODEL: i-Forest (Host-Adapted 1/4)")
            dp.clear_dashboard_caches()

    def test_14_os_doctor_30s_warmup_scores_without_2min_wait(self):
        """OS Doctor begins scoring once 30 contiguous L1 ticks and 6 L2 rows exist instead of waiting 2 full minutes."""
        from os_doctor.featuring import get_inference_payload_predict

        with tempfile.TemporaryDirectory() as tmpdir:
            telem_db = os.path.join(tmpdir, "warmup30.db")
            conn = db.create_connection(telem_db)
            db.init_layer2_db(conn)
            base_dt = datetime.now(timezone.utc) - timedelta(seconds=35)
            for i in range(30):
                ts_iso = (base_dt + timedelta(seconds=i)).isoformat()
                db.write_layer1(
                    conn, ts_iso, 15.0, 2400.0, 100.0 + i, 20.0, 800.0, 1.0, 120.0 + i,
                    1000, 35.0, 4e9, 4e9, 1e9, 2e8, 0.0, 0, 0, 25.0, 0.1, 0.1, 1.0, 1.0,
                    0.4, 0.3, 0.2, 120, 2, 118, 0, 50.0, 55.0, 80.0, 0.1, 100, 100, 10, 10, 0, 0, "[]", 10,
                )
            for j in range(6):
                ep = (base_dt + timedelta(seconds=j * 5 + 2)).timestamp()
                conn.execute(
                    "INSERT INTO layer2_proc (timestamp, cpu_1_pid, cpu_1_name, cpu_1_cpu_peak, ram_1_pid, ram_1_name) "
                    "VALUES (?, 1234, 'code', 18.0, 1234, 'code')",
                    (ep,),
                )
            conn.commit()
            conn.close()

            raw_df, _, meta = get_inference_payload_predict(telem_db, now=base_dt + timedelta(seconds=31))
            self.assertIsNotNone(raw_df)
            self.assertIsNotNone(meta)
            self.assertEqual(meta["cpu_1_name"], "code")


if __name__ == "__main__":
    unittest.main()
