"""Tests that FocusOS features are read from columns that exist in the layer1 schema."""

import inspect
import os
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

import db
from focusos import feature_engineer
from focusos.feature_engineer import extract_features
from focusos.sliding_window import get_window_from_db

ROWS = 30


class TestFeatureEngineer(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = os.path.join(tmp.name, "telemetry.db")

    def _rows(self):
        """One dict per second, with a different non-zero value range for each source column."""
        return [
            {
                "timestamp": f"2026-01-01T00:00:{i:02d}",
                "cpu_usage_percent": 20.0 + i,
                "memory_percent": 40.0,
                "total_processes": 400,
                "net_bytes_sent": 1000 * i,
                "net_bytes_recv": 5000 * i,
                "disk_read_mb_s": 0.1,
                "disk_write_mb_s": 0.2,
                "cpu_ctx_switches": 2000 * i,
                "cpu_user_time": 100.0 + i,
                "cpu_system_time": 50.0 + i,
                "cpu_psi_some_avg10": 1.0 + i,
                "memory_psi_some_avg10": 100.0 + i,
                "memory_psi_full_avg10": 500.0,
                "io_psi_some_avg10": 200.0 + i,
                "num_threads": 1000 + i,
            }
            for i in range(ROWS)
        ]

    def _window(self, rows):
        """Writes the rows to a temp DB with the real schema and reads them back as a window."""
        conn = db.create_connection(self.db_path)
        try:
            for row in rows:
                marks = ", ".join("?" for _ in row)
                conn.execute(f"INSERT INTO layer1_sys ({', '.join(row)}) VALUES ({marks})", tuple(row.values()))
            conn.commit()
        finally:
            conn.close()
        return get_window_from_db(db_path=self.db_path)

    def _features(self, df):
        features = extract_features(df)
        self.assertIsNotNone(features, "extract_features failed")
        return features.iloc[0]

    def test_01_source_columns_exist(self):
        """Every column the feature code reads must be in the real schema."""
        conn = db.create_connection(self.db_path)
        try:
            schema = {row[1] for row in conn.execute("PRAGMA table_info(layer1_sys)")}
        finally:
            conn.close()

        read = set(re.findall(r'df\["(\w+)"\]', inspect.getsource(extract_features)))
        self.assertIn("cpu_usage_percent", read)
        read.discard("load_avg1")  # older name, only a fallback for load_avg_1
        read.update(feature_engineer.PSI_SOURCE_COLUMNS.values())
        read.add(feature_engineer.THREAD_SOURCE_COLUMN)
        self.assertEqual(read - schema, set())

    def test_02_values_flow_through(self):
        """PSI and thread features carry the recorded values, not 0 or an estimate."""
        rows = self._rows()
        features = self._features(self._window(rows))

        def mean(col):
            return sum(r[col] for r in rows) / ROWS

        self.assertAlmostEqual(features["psi_cpu_some"], mean("cpu_psi_some_avg10"))
        self.assertAlmostEqual(features["psi_mem_some"], mean("memory_psi_some_avg10"))
        self.assertAlmostEqual(features["psi_io_some"], mean("io_psi_some_avg10"))
        self.assertAlmostEqual(features["thread_count_mean"], mean("num_threads") / (os.cpu_count() or 4))

    def test_03_partial_nulls(self):
        """A window with rows from before the new column averages only the recorded values."""
        rows = self._rows()
        for row in rows[:15]:
            row["memory_psi_some_avg10"] = None
        features = self._features(self._window(rows))
        self.assertAlmostEqual(features["psi_mem_some"], sum(100.0 + i for i in range(15, ROWS)) / 15)

    def test_04_old_window_fallback(self):
        """Without the columns, memory PSI is 0 and the thread count is estimated."""
        df = pd.DataFrame(self._rows()).drop(columns=["memory_psi_some_avg10", "num_threads"])
        features = self._features(df)
        self.assertEqual(features["psi_mem_some"], 0.0)
        self.assertAlmostEqual(features["thread_count_mean"], 400 * 2.5 / (os.cpu_count() or 4))

    def test_05_schema_has_memory_some(self):
        """memory some is stored next to full, which OS Doctor still uses."""
        self.assertIn("memory_psi_some_avg10", db.LAYER1_NEW_COLUMNS)
        self.assertIn("memory_psi_full_avg10", db.LAYER1_NEW_COLUMNS)

    def test_06_text_num_threads_is_skipped(self):
        """Old rows can hold num_threads as JSON text; they must not break the window."""
        rows = self._rows()
        for row in rows[:15]:
            row["num_threads"] = "[1, 4, 12]"
        features = self._features(self._window(rows))
        expected = sum(1000 + i for i in range(15, ROWS)) / 15
        self.assertAlmostEqual(features["thread_count_mean"], expected / (os.cpu_count() or 4))

    @unittest.skipUnless(sys.platform.startswith("linux"), "the layer 1 collector reads /proc")
    def test_07_collector_reports_memory_some(self):
        """The layer 1 collector passes memory some on under the schema's column name."""
        from collectors import layer1_system

        with patch.object(layer1_system, "_read_psi", return_value={"some": 1.5, "full": 0.5}):
            metrics = layer1_system.collect_layer1_metrics()
        self.assertEqual(metrics["memory_psi_some_avg10"], 1.5)
        self.assertEqual(metrics["memory_psi_full_avg10"], 0.5)


if __name__ == "__main__":
    unittest.main()
