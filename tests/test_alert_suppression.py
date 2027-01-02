"""Unit tests for OS Doctor: skipping alerts the user marked as normal."""

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from os_doctor import alert_suppression, alerts_db, i_forest_predict
from os_doctor.featuring import ML_FEATURES

# Issue #129 creates this table; the tests stand in for it.
FEEDBACK_SQL = (
    "CREATE TABLE IF NOT EXISTS alert_feedback (alert_id INTEGER NOT NULL, "
    "label TEXT NOT NULL CHECK (label IN ('real','normal')), ts REAL NOT NULL);"
)
RAW = {
    **{feature: 0.0 for feature in ML_FEATURES},
    "involuntary_context_switch_rate": 3000.0,
    "cpu_usage_percent": 45.0,
    "memory_percent": 60.0,
}
METADATA = {"cpu_1_name": "python", "cpu_1_cpu_peak": 80.0, "ram_1_name": "firefox", "ram_1_peak": 500.0}


def alert(workload_id=2, **raw):
    return {"raw": {**RAW, **raw}, "scaled": {}, "workload_id": workload_id}


def meta(**changes):
    return {**METADATA, **changes}


def sql(path, query, args=()):
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        return conn.execute(query, args).fetchall()


class TempDbCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.count = 0

    def new_path(self):
        self.count += 1
        return os.path.join(self.tmp, f"alerts{self.count}.db")

    def store(self, path, data=None, metadata=None):
        alerts_db.write_to_alerts_table(data or alert(), metadata or meta(), db_path=path)
        return sql(path, "SELECT max(id) FROM alerts")[0][0]

    def mark(self, path, alert_id, label="normal", age=60.0, ts=None):
        sql(path, FEEDBACK_SQL)
        sql(path, "INSERT INTO alert_feedback VALUES (?, ?, ?)",
            (alert_id, label, time.time() - age if ts is None else ts))

    def marked_db(self, data=None, metadata=None, **feedback):
        """A fresh DB holding one alert the user answered."""
        path = self.new_path()
        self.mark(path, self.store(path, data, metadata), **feedback)
        return path

    def match(self, path, data=None, metadata=None):
        return alert_suppression.find_normal_match(data or alert(), metadata or meta(), db_path=path)


class TestSimilarity(TempDbCase):

    def test_similar_alert_returns_id_and_distance(self):
        path = self.marked_db()
        self.assertEqual(self.match(path), (1, 0.0))
        alert_id, distance = self.match(path, alert(involuntary_context_switch_rate=3900.0))
        self.assertEqual(alert_id, 1)
        self.assertAlmostEqual(distance, 0.229, places=3)

    def test_one_different_metric_is_enough(self):
        path = self.marked_db()
        for feature in ML_FEATURES:
            with self.subTest(feature):
                big = 100.0 if feature in alert_suppression._PERCENT_FEATURES else 10000.0
                self.assertIsNone(self.match(path, alert(**{feature: big})))

    def test_percent_signed_and_lower_values(self):
        cases = [  # feature, marked value, new value, similar
            ("memory_percent", 60, 95, False),
            ("memory_percent", 80, 97, False),
            ("memory_percent", 85, 96, False),
            ("memory_percent", 60, 75, True),
            ("cpu_usage_percent", 45, 90, False),
            ("cpu_usage_percent", 80, 95, True),
            ("memory_psi_full_avg10", 0, 25, False),
            ("disk_write_mb_s", 0, 3, True),
            ("disk_write_mb_s", 0, 100, False),
            ("disk_write_mb_s", 100, 0, False),
            ("cpu_frequency_deviation", 800, -1500, False),
            ("memory_percent_gradient", 5, -0.5, True),
            ("memory_percent_gradient", 5, 0, True),
            ("memory_percent_gradient", 5, 0.5, True),
            ("memory_percent_gradient", -5, 5, False),
            ("thermal_throttling_events", 0, 1, False),
        ]
        for feature, old, new, similar in cases:
            with self.subTest(feature=feature, old=old, new=new):
                path = self.marked_db(alert(**{feature: old}))
                self.assertEqual(self.match(path, alert(**{feature: new})) is not None, similar)

    def test_workload_must_match(self):
        self.assertIsNone(self.match(self.marked_db(), alert(workload_id=1)))
        stored = alert()
        del stored["workload_id"]
        self.assertIsNone(self.match(self.marked_db(stored)))

    def test_marked_alert_must_cover_every_detector(self):
        forest, spike = "isolation_forest", "sustained"
        for stored, new, similar in (
                (None, [forest], True), (None, [spike], False), ([forest], [forest, spike], False),
                ([spike], [spike], True), ([forest, spike], [forest], True), ([spike], [forest], False)):
            with self.subTest(stored=stored, new=new):
                old_alert = {**alert(), **({"detectors": stored} if stored else {})}
                match = self.match(self.marked_db(old_alert), {**alert(), "detectors": new})
                self.assertEqual(match is not None, similar)

    def test_rule_must_match(self):
        # Alerts stored without a rule came from the forest.
        for stored, new, similar in ((None, None, True), (None, "forest", True), ("quiet_hour", "quiet_hour", True),
                                     (None, "quiet_hour", False), ("quiet_hour", "forest", False)):
            with self.subTest(stored=stored, new=new):
                old_alert, new_alert = ({**alert(), **({"rule": rule} if rule else {})} for rule in (stored, new))
                self.assertEqual(self.match(self.marked_db(old_alert), new_alert) is not None, similar)

    def test_top_processes_must_match_by_name(self):
        path = self.marked_db()
        self.assertIsNone(self.match(path, metadata=meta(cpu_1_name="gcc")))
        self.assertIsNone(self.match(path, metadata=meta(ram_1_name="chrome")))

    def test_idle_cpu_leader_is_arbitrary(self):
        idle = self.marked_db(metadata=meta(cpu_1_cpu_peak=1.0))
        self.assertIsNotNone(self.match(idle, metadata=meta(cpu_1_name="sshd", cpu_1_cpu_peak=0.5)))
        self.assertIsNone(self.match(idle))
        self.assertIsNone(self.match(self.marked_db(), metadata=meta(cpu_1_cpu_peak=1.0)))

    def test_unknown_names_are_never_similar(self):
        for key in ("cpu_1_name", "ram_1_name"):
            for name in ("", "  ", 0.0, None, "missing key"):
                with self.subTest(key=key, name=name):
                    unknown = meta(**{key: name})
                    if name == "missing key":
                        del unknown[key]
                    path = self.marked_db(metadata=unknown)
                    self.assertIsNone(self.match(path, metadata=unknown))

    def test_stored_alert_with_missing_or_nan_feature(self):
        missing = alert()
        del missing["raw"]["io_latency"]
        for stored in (missing, alert(io_latency=float("nan"))):
            self.assertIsNone(self.match(self.marked_db(stored)))

    def test_extra_stored_feature_is_ignored(self):
        self.assertIsNotNone(self.match(self.marked_db(alert(retired_feature=999.0))))

    def test_tables_only_name_real_features(self):
        for table in ("_FEATURE_UNITS", "_PERCENT_FEATURES", "_SIGNED_FEATURES"):
            self.assertLessEqual(set(getattr(alert_suppression, table)), set(ML_FEATURES), table)


class TestFeedback(TempDbCase):

    def test_expiry(self):
        self.assertIsNone(self.match(self.marked_db(age=31 * 86400)))
        self.assertIsNotNone(self.match(self.marked_db(age=29 * 86400)))
        path = self.marked_db()
        with patch.object(alert_suppression, "OS_DOCTOR_FEEDBACK_EXPIRY_DAYS", 0):
            self.assertIsNone(self.match(path))

    def test_future_answers(self):
        self.assertIsNone(self.match(self.marked_db(age=-3600)))
        path = self.marked_db()
        self.mark(path, 1, "real", age=-3600)
        self.assertIsNone(self.match(path))

    def test_latest_answer_wins(self):
        now = time.time()
        for first, second, expected in (("normal", "real", None), ("real", "normal", (1, 0.0))):
            for gap in (10, 0):  # equal timestamps: the later row wins
                with self.subTest(first=first, second=second, gap=gap):
                    path = self.marked_db(label=first, ts=now - 100)
                    self.mark(path, 1, second, ts=now - 100 + gap)
                    self.assertEqual(self.match(path), expected)

    def test_newest_similar_alert_decides(self):
        for older, newer, expected in (("normal", "real", None), ("real", "normal", (2, 0.0))):
            with self.subTest(newer=newer):
                path = self.marked_db(label=older, age=100)
                self.mark(path, self.store(path), newer, age=10)
                self.assertEqual(self.match(path), expected)

    def test_real_answer_on_a_different_alert_does_not_count(self):
        path = self.marked_db(age=100)
        self.mark(path, self.store(path, alert(memory_percent=99.0)), "real", age=10)
        self.assertEqual(self.match(path), (1, 0.0))

    def test_broken_row_is_skipped_alone(self):
        for column, value in (("data", "{"), ("metadata", "[]")):
            with self.subTest(column=column):
                path = self.marked_db(age=100)
                bad = self.store(path)
                sql(path, f"UPDATE alerts SET {column} = ? WHERE id = ?", (value, bad))
                self.mark(path, bad, age=10)
                self.assertEqual(self.match(path), (1, 0.0))

    def test_deleted_alert_is_ignored(self):
        path = self.marked_db()
        sql(path, "DELETE FROM alerts")
        self.assertIsNone(self.match(path))


class TestUnreadableFeedback(TempDbCase):

    def match_output(self, path):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = self.match(path)
        self.assertIsNone(result)
        return out.getvalue()

    def test_missing_table_is_quiet_and_not_created(self):
        path = self.new_path()
        self.store(path)
        self.assertEqual(self.match_output(path), "")
        self.assertEqual(sql(path, "SELECT name FROM sqlite_master WHERE name = 'alert_feedback'"), [])

    def test_empty_table(self):
        path = self.new_path()
        self.store(path)
        sql(path, FEEDBACK_SQL)
        self.assertEqual(self.match_output(path), "")

    def test_missing_db_file_is_not_created(self):
        path = self.new_path()
        self.assertIn("[predict]", self.match_output(path))
        self.assertFalse(os.path.exists(path))

    def test_path_with_uri_characters(self):
        folder = os.path.join(self.tmp, "a b?c#d")
        os.mkdir(folder)
        path = os.path.join(folder, "alerts.db")
        self.mark(path, self.store(path))
        self.assertEqual(self.match(path), (1, 0.0))

    def test_locked_db(self):
        path = self.marked_db()
        sql(path, "PRAGMA journal_mode=DELETE")  # WAL would let readers through
        real_connect = sqlite3.connect
        with contextlib.closing(real_connect(path)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            short_wait = lambda *args, **kwargs: real_connect(*args, **{**kwargs, "timeout": 0.05})
            with patch.object(sqlite3, "connect", short_wait):
                self.assertIn("locked", self.match_output(path))


class TestFlagAnomaly(TempDbCase):
    """The real prediction loop, with a stub model that flags every tick."""

    def run_loop(self, path, ticks, after_first_tick=lambda: None):
        model = SimpleNamespace(decision_function=lambda x: np.array([-0.1]), predict=lambda x: np.array([-1]))
        scaler = SimpleNamespace(transform=lambda x: x)
        frames = iter([(pd.DataFrame([data["raw"]]), None, meta()) for data in ticks])
        slept = []

        def sleep(_seconds):
            slept.append(None)
            if len(slept) == 1:
                after_first_tick()
            if len(slept) == len(ticks):
                raise KeyboardInterrupt  # flag_anomaly stops cleanly on this

        with patch.object(i_forest_predict, "_load_workload_assets", lambda wid: (model, scaler, "coding")), \
                patch.object(i_forest_predict, "get_inference_payload_predict", lambda db_path: next(frames)), \
                patch.object(i_forest_predict, "time", SimpleNamespace(sleep=sleep)), \
                patch.object(alerts_db, "ALERTS_DB_PATH", path), \
                patch.object(alert_suppression, "ALERTS_DB_PATH", path), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            i_forest_predict.flag_anomaly(lambda: 2)
        self.assertNotIn("Error", out.getvalue())
        return out.getvalue()

    def rows(self, path):
        return [(json.loads(d), json.loads(m)) for d, m in sql(path, "SELECT data, metadata FROM alerts ORDER BY id")]

    def test_marked_alert_is_not_stored_again(self):
        path = self.new_path()
        ticks = [alert(), alert(involuntary_context_switch_rate=3900.0), alert(memory_psi_full_avg10=25.0)]
        out = self.run_loop(path, ticks, after_first_tick=lambda: self.mark(path, 1))
        self.assertEqual([data["raw"] for data, _ in self.rows(path)], [ticks[0]["raw"], ticks[2]["raw"]])
        self.assertIn("Alert skipped: similar to alert #1, marked normal (distance 0.23)", out)

    def test_without_feedback_every_alert_is_stored_as_before(self):
        path, direct = self.new_path(), self.new_path()
        out = self.run_loop(path, [alert(), alert()])
        data = {
            "raw": RAW, "detectors": ["isolation_forest"], "triggered_features": [],
            "scaled": RAW, "workload_id": 2, "workload_name": "coding",
            "focusos_confidence": 0.85, "anomaly_score": -0.1,
        }
        for _ in range(2):
            self.store(direct, data)
        self.assertEqual(self.rows(path), self.rows(direct))
        # Only the first tick, before alerts.db exists, may mention it.
        self.assertLessEqual(out.count("Could not read alert feedback"), 1)


if __name__ == "__main__":
    unittest.main()
