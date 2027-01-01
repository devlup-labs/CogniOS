"""OS Doctor model versions, startup failures and recovery."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import joblib
import numpy as np
import pandas as pd
import sklearn

from os_doctor import alerts_db, i_forest_predict as predict, i_forest_train as train
from os_doctor.featuring import ML_FEATURES
from os_doctor.model_versions import training_version


class TestModelCompatibility(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "alerts.db"
        self.manifest = self.root / "manifest.json"
        self.workloads = {
            wid: dict(name=name, table=name, model_path=self.root / f"{name}.joblib",
                      scaler_path=self.root / f"scaler_{name}.joblib")
            for wid, name in enumerate(("idle", "browsing", "coding"))
        }
        self.coding = self.workloads[2]
        self.enterContext(patch.object(predict, "WORKLOADS", self.workloads))
        self.enterContext(patch.object(alerts_db, "ALERTS_DB_PATH", self.db))

    def save_pair(self, wid):
        for key in ("model_path", "scaler_path"):
            joblib.dump(key, self.workloads[wid][key])

    def test_training_records_version_and_preserves_other_workloads(self):
        self.manifest.write_text('{"browsing": "1.9.0"}')
        data = pd.DataFrame(np.random.default_rng(0).normal(size=(256, len(ML_FEATURES))),
                            columns=ML_FEATURES)
        with patch.object(train, "WORKLOADS", self.workloads), \
             patch.object(train, "OS_DOCTOR_DB_PATH", self.root / "training.db"), \
             patch.object(pd, "read_sql_table", return_value=data):
            train.train_isolation_forest_model(2)
        self.assertEqual(json.loads(self.manifest.read_text()),
                         {"coding": sklearn.__version__, "browsing": "1.9.0"})
        model, scaler, _ = predict._load_workload_assets(2)
        self.assertIn(model.predict(scaler.transform(data.values[:1]))[0], (-1, 1))

    def test_legacy_files_load_without_valid_metadata(self):
        self.save_pair(2)
        for content in (None, "{broken"):
            if content:
                self.manifest.write_text(content)
            self.assertEqual(training_version(self.coding["model_path"], "coding"), "unknown")
            self.assertEqual(predict._load_workload_assets(2)[2], "coding")

    def test_incompatible_model_keeps_healthy_workload_and_reports_versions(self):
        self.save_pair(1)
        self.save_pair(2)
        self.manifest.write_text('{"coding": "1.9.0"}')
        load = joblib.load

        def incompatible(path):
            if path == self.coding["model_path"]:
                raise AttributeError("incompatible estimator")
            return load(path)

        with patch.object(joblib, "load", side_effect=incompatible), self.assertLogs(predict.logger) as logs:
            self.assertEqual(list(predict._load_models()), [1])
        loaded, message = alerts_db.read_model_status(self.db)
        self.assertEqual(loaded, 1)
        for detail in ("coding.joblib", "1.9.0", sklearn.__version__,
                       "python -m os_doctor.i_forest_train --workload coding"):
            self.assertIn(detail, message)
            self.assertIn(detail, logs.output[0])

    def test_corrupt_scaler_and_missing_model_then_recovery(self):
        self.save_pair(2)
        self.coding["scaler_path"].write_bytes(b"")
        with self.assertLogs(predict.logger):
            self.assertEqual(predict._load_models(), {})
        loaded, errors = alerts_db.read_model_status(self.db)
        self.assertEqual(loaded, 0)
        self.assertIn("scaler_coding.joblib", errors)
        self.assertIn("--workload browsing", errors)
        self.assertNotIn("idle", errors)
        self.save_pair(1)
        self.save_pair(2)
        self.assertEqual(len(predict._load_models()), 2)
        self.assertEqual(alerts_db.read_model_status(self.db), (2, ""))

    def test_dashboard_before_first_start(self):
        self.assertIsNone(alerts_db.read_model_status(self.db))
        sqlite3.connect(self.db).close()
        self.assertIsNone(alerts_db.read_model_status(self.db))
