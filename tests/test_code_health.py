"""Automated code-health tests enforcing module reachability, import safety,
fallback diagnosis schema parity, sqlite3 training, and dependency pruning.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]

ENTRYPOINTS = (
    "main.py",
    "cognios_as_daemon.py",
    "dashboard/app.py",
    "os_doctor/os_doctor_db.py",
    "os_doctor/i_forest_train.py",
)

DELETED_FILES = (
    "os_doctor/groq_diagnosis.py",
    "focusos/models/cluster_trainer.py",
    "focusos/models/label_mapper.py",
    "focusos/collector.py",
    "collectors/new_dataset.py",
    "collectors/layer4_diagnostics.py",
    "collectors/layer3_metadata.py",
    "collectors/data_visualisation.py",
    "focusos/models/classifier.py",
    "focusos/feature_engineer.py",
    "focusos/sliding_window.py",
    "collectors/focusos_training_data_v5.csv",
)

REMOVED_PACKAGES = ("seaborn", "umap-learn", "matplotlib", "sqlalchemy", "xgboost")


def _iter_repo_non_test_py_files() -> set[str]:
    excluded_top_dirs = {"tests", "rust", ".venv", "venv", ".git", "__pycache__", "data"}
    py_files: set[str] = set()
    for path in REPO_ROOT.rglob("*.py"):
        rel = path.relative_to(REPO_ROOT)
        if any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            continue
        if rel.parts[0] in excluded_top_dirs:
            continue
        py_files.add(rel.as_posix())
    return py_files


def _module_name_to_rel_paths(mod_name: str, all_files: set[str]) -> set[str]:
    hits: set[str] = set()
    if not mod_name:
        return hits
    parts = mod_name.split(".")
    as_py = "/".join(parts) + ".py"
    as_pkg = "/".join(parts) + "/__init__.py"
    if as_py in all_files:
        hits.add(as_py)
    if as_pkg in all_files:
        hits.add(as_pkg)
    # Importing a submodule implicitly loads parent __init__.py packages
    for depth in range(1, len(parts)):
        parent_init = "/".join(parts[:depth]) + "/__init__.py"
        if parent_init in all_files:
            hits.add(parent_init)
    return hits


def _resolve_ast_imports(rel_file: str, all_files: set[str]) -> set[str]:
    file_path = REPO_ROOT / rel_file
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    current_parts = list(Path(rel_file).parts[:-1])
    deps: set[str] = set()

    # Ensure enclosing package __init__.py files are marked reachable
    for depth in range(1, len(current_parts) + 1):
        pkg_init = "/".join(current_parts[:depth]) + "/__init__.py"
        if pkg_init in all_files:
            deps.add(pkg_init)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                deps |= _module_name_to_rel_paths(alias.name, all_files)
        elif isinstance(node, ast.ImportFrom):
            base_parts: list[str] = []
            if node.level > 0:
                anchor = current_parts[: max(0, len(current_parts) - (node.level - 1))]
                base_parts = list(anchor)
                if node.module:
                    base_parts.extend(node.module.split("."))
            elif node.module:
                base_parts = node.module.split(".")

            base_mod = ".".join(base_parts)
            if base_mod:
                deps |= _module_name_to_rel_paths(base_mod, all_files)

            for alias in node.names:
                if alias.name == "*":
                    continue
                candidate = f"{base_mod}.{alias.name}" if base_mod else alias.name
                deps |= _module_name_to_rel_paths(candidate, all_files)

    deps.discard(rel_file)
    return deps


class TestCodeHealth(unittest.TestCase):
    def test_01_dead_modules_and_duplicate_models_removed(self):
        for rel in DELETED_FILES:
            self.assertFalse(
                (REPO_ROOT / rel).exists(),
                f"Obsolete module '{rel}' should have been deleted.",
            )

        self.assertFalse(
            (REPO_ROOT / "focusos" / "models_saved").exists(),
            "Duplicate focusos/models_saved/ directory must not exist.",
        )

        self.assertFalse(
            (REPO_ROOT / "focusos" / "models").exists(),
            "The XGBoost model directory focusos/models/ must not exist.",
        )

        import db
        from os_doctor import featuring, llm_layer, rule_diagnosis

        self.assertFalse(hasattr(db, "init_db"), "Dead db.init_db helper must be removed.")
        self.assertFalse(
            hasattr(db, "insert_process_snapshot"),
            "Dead db.insert_process_snapshot helper must be removed.",
        )
        self.assertTrue(
            hasattr(featuring, "_has_warmed_up_session"),
            "os_doctor.featuring must expose shared _has_warmed_up_session helper.",
        )

        for forbidden_fn in (
            "init_diagnoses_table",
            "write_diagnosis",
            "fetch_undiagnosed_alerts",
            "run_diagnosis_daemon",
        ):
            self.assertFalse(
                hasattr(rule_diagnosis, forbidden_fn),
                f"os_doctor.rule_diagnosis must not define conflicting DB writer '{forbidden_fn}'.",
            )
        self.assertTrue(hasattr(llm_layer, "init_diagnoses_table"))
        self.assertTrue(hasattr(llm_layer, "write_diagnosis"))

        stale_doc_tokens = (
            "groq_diagnosis",
            "cluster_trainer",
            "label_mapper",
            "collector.py",
            "data_visualisation",
            "layer3_metadata",
            "layer4_diagnostics",
            "new_dataset",
            "packaging/linux",
            "llm_narrative",
            "sqlalchemy",
        )
        for doc_rel in ("README.md", "os_doctor/README.md", "focusos/readme.md"):
            content = (REPO_ROOT / doc_rel).read_text(encoding="utf-8")
            for token in stale_doc_tokens:
                self.assertNotIn(
                    token,
                    content,
                    f"Documentation '{doc_rel}' still contains stale reference '{token}'.",
                )

    def test_02_zero_unreachable_non_test_modules_from_entrypoints(self):
        all_files = _iter_repo_non_test_py_files()
        for ep in ENTRYPOINTS:
            self.assertIn(ep, all_files, f"Entrypoint '{ep}' missing from repository.")

        visited: set[str] = set()
        queue = list(ENTRYPOINTS)
        while queue:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)
            for neighbor in sorted(_resolve_ast_imports(current, all_files)):
                if neighbor not in visited:
                    queue.append(neighbor)

        unreachable = sorted(all_files - visited)
        self.assertEqual(
            unreachable,
            [],
            f"Found unreachable non-test Python modules from the 6 entrypoints: {unreachable}",
        )
        self.assertIn("os_doctor/rule_diagnosis.py", visited)
        self.assertIn("overhead.py", visited)

    def test_03_import_safety_zero_sqlite_connections_and_zero_model_fits(self):
        all_files = sorted(_iter_repo_non_test_py_files())
        module_names = []
        for rel in all_files:
            if rel.endswith("/__init__.py"):
                module_names.append(rel[: -len("/__init__.py")].replace("/", "."))
            else:
                module_names.append(rel[: -len(".py")].replace("/", "."))

        probe_script = """
import importlib
import json
import sqlite3
import sys

sqlite_calls = []
fit_calls = []

orig_connect = sqlite3.connect
def guarded_connect(*args, **kwargs):
    sqlite_calls.append(str(args[0]) if args else str(kwargs.get("database")))
    return orig_connect(*args, **kwargs)

sqlite3.connect = guarded_connect

import sklearn.base
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import RobustScaler, StandardScaler

for cls in (IsolationForest, RobustScaler, StandardScaler):
    orig_fit = cls.fit
    def make_guard(c, fn):
        def guarded_fit(self, *a, **kw):
            fit_calls.append(c.__name__)
            return fn(self, *a, **kw)
        return guarded_fit
    cls.fit = make_guard(cls, orig_fit)

modules = json.loads(sys.argv[1])
for mod in modules:
    importlib.import_module(mod)

print(json.dumps({"sqlite_calls": sqlite_calls, "fit_calls": fit_calls, "imported": len(modules)}))
"""
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_ROOT)
        proc = subprocess.run(
            [sys.executable, "-c", probe_script, json.dumps(module_names)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Import safety probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(
            payload["sqlite_calls"],
            [],
            f"Modules opened SQLite connections at import time: {payload['sqlite_calls']}",
        )
        self.assertEqual(
            payload["fit_calls"],
            [],
            f"Modules executed ML model fits at import time: {payload['fit_calls']}",
        )
        self.assertEqual(payload["imported"], len(module_names))

    def test_04_llm_fallback_calls_rule_diagnosis_with_dashboard_schema_parity(self):
        from dashboard import data_provider
        from os_doctor import alerts_db, llm_layer, rule_diagnosis
        from os_doctor.featuring import ML_FEATURES

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_alerts_db = os.path.join(tmpdir, "alerts.db")
            conn = alerts_db.create_connection(temp_alerts_db)
            try:
                alerts_db.init_alerts_db(conn)
                llm_layer.init_diagnoses_table(conn)

                raw_metrics = {feat: 0.0 for feat in ML_FEATURES}
                raw_metrics.update({
                    "cpu_usage_percent": 32.0,
                    "memory_percent": 94.5,
                    "memory_psi_full_avg10": 18.4,
                    "direct_reclaim_rate": 640.0,
                    "major_page_fault_rate": 85.0,
                    "swap_out_rate": 42.0,
                })
                scaled_metrics = {feat: 0.0 for feat in ML_FEATURES}
                scaled_metrics.update({
                    "memory_percent": 6.8,
                    "memory_psi_full_avg10": 12.0,
                    "direct_reclaim_rate": 9.5,
                    "major_page_fault_rate": 7.2,
                })
                metadata = {
                    "timestamp": "2026-12-05T10:00:00+00:00",
                    "cpu_1_name": "firefox",
                    "cpu_1_pid": 4242,
                    "cpu_1_peak": 38.5,
                    "ram_1_name": "firefox",
                    "ram_1_pid": 4242,
                    "ram_1_peak_mb": 5120.0,
                    "ram_1_fd_grad": 0.5,
                    "ram_1_thr_grad": 1.0,
                }
                data_payload = {
                    "raw": raw_metrics,
                    "scaled": scaled_metrics,
                    "anomaly_score": -0.28,
                    "workload_id": 1,
                    "workload_name": "browsing",
                    "focusos_confidence": 0.91,
                }
                with mock.patch.object(alerts_db, "ALERTS_DB_PATH", temp_alerts_db):
                    alerts_db.write_to_alerts_table(data_payload, metadata)

                undiagnosed = llm_layer.fetch_undiagnosed_alerts(conn)
                self.assertEqual(len(undiagnosed), 1)
                alert_id, metadata_json, data_json = undiagnosed[0]

                with (
                    mock.patch.object(llm_layer, "_get_cached_explanation", return_value=None),
                    mock.patch.object(llm_layer, "call_llm", return_value=None) as mock_llm,
                    mock.patch.object(
                        llm_layer,
                        "rule_diagnose",
                        wraps=rule_diagnosis.diagnose,
                    ) as spy_rule_diag,
                    mock.patch.object(llm_layer, "notify_critical"),
                ):
                    llm_layer.process_alert(conn, alert_id, metadata_json, data_json)
                    self.assertEqual(mock_llm.call_count, 1)
                    self.assertEqual(spy_rule_diag.call_count, 1)

                with mock.patch.object(data_provider, "ALERTS_DB_PATH", temp_alerts_db):
                    rows = data_provider.get_os_doctor_diagnoses(limit=10)
                    stats = data_provider.get_os_doctor_summary_stats()

                self.assertEqual(len(rows), 1)
                diag_row = rows[0]
                self.assertEqual(diag_row["alert_id"], alert_id)
                self.assertTrue(diag_row["issue"].strip())
                self.assertTrue(diag_row["cause"].strip())
                self.assertTrue(diag_row["suggested_action"].strip())
                self.assertNotIn("GROQ_API_KEY", diag_row["suggested_action"])
                self.assertIsInstance(diag_row["confidence"], float)
                self.assertGreater(diag_row["confidence"], 0.0)
                self.assertLessEqual(diag_row["confidence"], 100.0)

                combined_text = f"{diag_row['issue']} {diag_row['cause']} {diag_row['suggested_action']}"
                for mac_term in ("vm_stat", "Activity Monitor", "launchd", "macOS"):
                    self.assertNotIn(mac_term, combined_text)

                self.assertEqual(stats["total_diagnoses"], 1)
                self.assertEqual(stats["latest_issue"], diag_row["issue"])
                self.assertGreater(stats["avg_confidence"], 0.0)
            finally:
                conn.close()

    def test_05_sqlite3_training_and_removed_dependencies(self):
        for rel in ("os_doctor/os_doctor_db.py", "os_doctor/i_forest_train.py"):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("sqlalchemy", src.lower(), f"{rel} must not reference sqlalchemy.")

        for manifest_rel in ("pyproject.toml", "requirements.txt", "check_requirements.py", "uv.lock"):
            manifest_text = (REPO_ROOT / manifest_rel).read_text(encoding="utf-8").lower()
            for pkg in REMOVED_PACKAGES:
                self.assertNotIn(
                    pkg,
                    manifest_text,
                    f"Manifest '{manifest_rel}' still references removed package '{pkg}'.",
                )

        from os_doctor.i_forest_train import train_isolation_forest_model
        from os_doctor.os_doctor_db import (
            generate_linux_workload_dataframe,
            write_to_os_doctor_train,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_train_db = os.path.join(tmpdir, "os_doctor.db")
            temp_model = os.path.join(tmpdir, "iso_forest_idle.json")
            temp_scaler = os.path.join(tmpdir, "scaler_idle.json")

            df, timestamps = generate_linux_workload_dataframe(0, n_rows=256, seed=7)
            with mock.patch.dict(sys.modules, {"sqlalchemy": None}):
                written = write_to_os_doctor_train(
                    df,
                    timestamps,
                    os_doctor_db_path=temp_train_db,
                    workload_id=0,
                )
                self.assertEqual(written, 256)
                model, scaler = train_isolation_forest_model(
                    0,
                    os_doctor_db_path=temp_train_db,
                    model_path=temp_model,
                    scaler_path=temp_scaler,
                )
                self.assertIsNotNone(model)
                self.assertIsNotNone(scaler)
                self.assertTrue(os.path.isfile(temp_model))
                self.assertTrue(os.path.isfile(temp_scaler))

    def test_06_cli_profile_overhead_and_installer_command(self):
        install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("--ui|--profile-overhead)", install_sh)
        self.assertIn("profile)", install_sh)
        self.assertIn('exec "$VENV_PYTHON" main.py --profile-overhead "$@"', install_sh)

        import main

        self.assertTrue(main.build_arg_parser().parse_args(["--profile-overhead"]).profile_overhead)

    def test_07_optional_desktop_extra_and_ui_arguments(self):
        import tomllib
        import check_requirements
        import main
        from dashboard import desktop as dash_desktop

        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        core_deps = [d.lower() for d in pyproject["project"]["dependencies"]]
        self.assertTrue(all("pyside6" not in d for d in core_deps), f"PySide6 must be optional: {core_deps}")
        desktop_extra = pyproject["project"]["optional-dependencies"]["desktop"]
        self.assertTrue(any("pyside6" in d.lower() for d in desktop_extra))

        req_lines = [r.lower() for r in check_requirements.parse_requirements()]
        self.assertTrue(all("pyside6" not in r for r in req_lines))

        parser = main.build_arg_parser()
        self.assertEqual(parser.parse_args([]).ui, "browser")
        self.assertEqual(parser.parse_args(["--ui", "browser"]).ui, "browser")
        self.assertEqual(parser.parse_args(["--ui", "desktop"]).ui, "desktop")

        with mock.patch.dict(
            sys.modules,
            {
                "PySide6": None,
                "PySide6.QtCore": None,
                "PySide6.QtWebEngineWidgets": None,
                "PySide6.QtWidgets": None,
            },
        ):
            with self.assertRaisesRegex(RuntimeError, r"--ui browser"):
                dash_desktop.run_dashboard()

        with mock.patch.object(main, "_ensure_environment", return_value=None), \
             mock.patch.object(dash_desktop, "is_desktop_ui_available", return_value=False):
            with self.assertRaisesRegex(SystemExit, r"desktop"):
                main.main("desktop")

    def test_08_dashboard_ro_sqlite_queries_and_no_ad_hoc_connects(self):
        import sqlite3
        from dashboard import data_provider as dp
        from dashboard import sqlite_queries

        dp_src = (REPO_ROOT / "dashboard" / "data_provider.py").read_text(encoding="utf-8")
        self.assertNotIn("sqlite3.connect(", dp_src)
        self.assertLess(len(dp_src.splitlines()), 2100)

        with tempfile.TemporaryDirectory() as tmpdir:
            ro_db = os.path.join(tmpdir, "sample.db")
            rw = sqlite3.connect(ro_db)
            rw.execute("PRAGMA journal_mode=WAL;")
            rw.execute("CREATE TABLE t (x INTEGER)")
            rw.execute("INSERT INTO t VALUES (42)")
            rw.commit()
            rw.close()

            with sqlite_queries.open_ro_sqlite(ro_db) as conn:
                self.assertEqual(conn.execute("SELECT x FROM t").fetchone()[0], 42)
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("INSERT INTO t VALUES (99)")

    def test_09_dashboard_ui_glue_is_split_from_data_provider(self):
        import inspect
        from dashboard import data_provider as dp
        from dashboard import ui_helpers

        dp_src = (REPO_ROOT / "dashboard" / "data_provider.py").read_text(encoding="utf-8")
        self.assertLessEqual(len(dp_src.splitlines()), 1400)
        self.assertNotIn("_sim_key", inspect.signature(dp._cached_live_system_metrics).parameters)
        self.assertNotIn("_sim_key", inspect.signature(dp._cached_telemetry_history).parameters)
        self.assertNotIn("_sim_key", inspect.signature(dp._cached_processor_affinity_matrix).parameters)

        markdown = "### Executive Summary\n- **CPU** remained stable"
        self.assertEqual(dp.format_ai_response_to_html(markdown), ui_helpers.format_ai_response_to_html(markdown))

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "simulation.json")
            feed = ui_helpers.SimulationFeed(state_path)
            self.assertIsNone(feed.get_active())
            Path(state_path).write_text(json.dumps({"active": True, "workload": "IDLE"}), encoding="utf-8")
            self.assertEqual(feed.get_active()["workload"], "IDLE")


if __name__ == "__main__":
    unittest.main()
