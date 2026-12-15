"""The daemon writes one SQLite file; legacy alert files are imported once."""
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import config
from os_doctor import alerts_db


class SingleDatabaseTests(unittest.TestCase):
    def test_01_every_feature_points_at_the_telemetry_db(self):
        for name in ("BLACKBOX_DB_PATH", "ALERTS_DB_PATH", "OS_DOCTOR_DB_PATH"):
            self.assertEqual(getattr(config, name), config.DB_PATH, name)

    def test_02_legacy_alerts_are_imported_once_and_left_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy = os.path.join(tmp, "old_alerts.db")
            old = sqlite3.connect(legacy)
            old.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp REAL NOT NULL, metadata TEXT NOT NULL, data TEXT NOT NULL)")
            old.execute("INSERT INTO alerts (timestamp, metadata, data) VALUES (1.0, ?, ?)", (json.dumps({"a": 1}), json.dumps({"b": 2})))
            old.commit()
            old.close()
            before = os.path.getsize(legacy)

            live = sqlite3.connect(os.path.join(tmp, "live.db"))
            alerts_db.init_alerts_db(live)
            self.assertEqual(alerts_db.import_legacy_alerts(live, legacy), 1)
            self.assertEqual(live.execute("SELECT count(*) FROM alerts").fetchone()[0], 1)
            # A second call must not duplicate rows.
            self.assertEqual(alerts_db.import_legacy_alerts(live, legacy), 0)
            self.assertEqual(live.execute("SELECT count(*) FROM alerts").fetchone()[0], 1)
            live.close()
            self.assertEqual(os.path.getsize(legacy), before)

    def test_03_missing_legacy_file_is_a_noop(self):
        live = sqlite3.connect(":memory:")
        alerts_db.init_alerts_db(live)
        self.assertEqual(alerts_db.import_legacy_alerts(live, "/nonexistent/alerts.db"), 0)
        live.close()


if __name__ == "__main__":
    unittest.main()
