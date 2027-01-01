import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import db
from usage_profile import run_profile_worker, update_batch


class TestUsageProfile(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.db"
        self.conn = db.create_connection(self.path)
        self.addCleanup(self.conn.close)

    def add(self, stamp, cpu, memory=None, io=None):
        with self.conn:
            self.conn.execute("""
                INSERT INTO layer1_sys
                    (timestamp, cpu_usage_percent, memory_percent, io_psi_some_avg10)
                VALUES (?, ?, ?, ?)
            """, (stamp, cpu, memory, io))

    def rows(self):
        return self.conn.execute("SELECT * FROM usage_profile ORDER BY weekday, hour, metric").fetchall()

    def test_restart_and_missing_values(self):
        self.assertEqual(update_batch(self.conn), 0)
        self.add("2026-01-05T10:01", 10, 60)
        self.add("2026-01-12T10:45", 30, None, 5)
        self.assertEqual(update_batch(self.conn, limit=1), 1)
        self.conn.close()
        self.conn = db.create_connection(self.path)
        self.addCleanup(self.conn.close)
        self.assertEqual(update_batch(self.conn), 1)
        self.assertEqual(update_batch(self.conn), 0)
        self.assertEqual(self.rows(), [
            (0, 10, "cpu_percent", 20, 10, 2),
            (0, 10, "mem_percent", 60, 0, 1),
            (0, 10, "psi_io", 5, 0, 1),
        ])
        self.add("2026-01-19T10:00", 20)
        update_batch(self.conn)
        self.assertAlmostEqual(self.rows()[0][4], (200 / 3) ** 0.5)

    @patch("usage_profile.MAX_WEIGHT", 2)
    def test_old_data_loses_weight_across_checkpoints(self):
        for value in (0, 0, 100, 100):
            self.add("2026-01-05T10:00", value)
        update_batch(self.conn, limit=3)
        self.assertEqual(self.rows()[0][3:], (50, 50, 3))
        update_batch(self.conn)
        mean, std, samples = self.rows()[0][3:]
        self.assertEqual(samples, 4)
        self.assertEqual(mean, 75)
        self.assertAlmostEqual(std ** 2, 1875)

    def test_local_week_boundary_and_invalid_timestamp(self):
        self.add("bad", 30)
        for local in (datetime(2026, 1, 4, 23, 59), datetime(2026, 1, 5, 0, 0)):
            self.add(local.astimezone(timezone.utc).isoformat(), 0)
        update_batch(self.conn)
        self.assertEqual([row[:2] for row in self.rows()], [(0, 0), (6, 23)])
        self.assertEqual(update_batch(self.conn), 0)

    def test_checkpoint_failure_rolls_back_profile(self):
        self.add("2026-01-05T00:00", 15)
        self.conn.execute("""
            CREATE TRIGGER fail BEFORE INSERT ON usage_checkpoint
            BEGIN SELECT RAISE(ABORT, 'checkpoint error'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            update_batch(self.conn)
        self.assertEqual(self.rows(), [])
        self.conn.execute("DROP TRIGGER fail")
        self.assertEqual(update_batch(self.conn), 1)

    def test_worker_updates_on_startup_then_waits(self):
        self.add("2026-01-05T00:00", 20)
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        run_profile_worker(self.path, stop)
        stop.wait.assert_called_once_with(3600)
        self.assertEqual(self.rows(), [(0, 0, "cpu_percent", 20, 0, 1)])
