import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from os_doctor import alerts_db


class TestAlertsConnectionOwnership(unittest.TestCase):
    def test_closes_own_connection(self):
        conn = sqlite3.connect(":memory:")
        with patch.object(alerts_db, "create_connection", return_value=conn):
            alerts_db.init_alerts_db()
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_closes_own_connection_on_error(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA query_only = ON")
        with patch.object(alerts_db, "create_connection", return_value=conn):
            with self.assertRaises(sqlite3.OperationalError):
                alerts_db.init_alerts_db()
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_leaves_caller_connection_open(self):
        with closing(sqlite3.connect(":memory:")) as conn:
            alerts_db.init_alerts_db(conn)
            row = conn.execute(f"SELECT COUNT(*) FROM {alerts_db.ALERTS_TABLE_NAME}").fetchone()
            self.assertEqual(row, (0,))
