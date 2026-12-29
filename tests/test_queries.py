"""Unit tests for the queries that run on every tick."""

import os
import tempfile
import unittest

import pandas as pd

import db
from focusos import sliding_window
from focusos.feature_engineer import extract_features
from os_doctor.featuring import count_rows


class TestTelemetryQueries(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "telemetry.db")
        self.conn = db.create_connection(self.path)
        self.addCleanup(self.conn.close)

    def add_rows(self, *rows):
        self.conn.executemany(
            "INSERT INTO layer1_sys (timestamp, cpu_usage_percent, process_data) VALUES (?, ?, ?)", rows)
        self.conn.commit()

    def test_window_does_not_sort_the_table(self):
        plan = self.conn.execute("EXPLAIN QUERY PLAN " + sliding_window.WINDOW_QUERY, (30,)).fetchall()
        self.assertNotIn("TEMP B-TREE", str(plan))

    def test_window_holds_the_newest_rows_oldest_first(self):
        self.add_rows(*((f"2027-01-01T10:00:{i:02}", i, "[]") for i in range(40)))
        window = sliding_window.get_window_from_db(self.path, limit=30)
        self.assertEqual(list(window["cpu_usage_percent"]), list(range(10, 40)))

    def test_window_follows_insert_order_when_the_clock_jumps_back(self):
        self.add_rows(("2027-01-01T10:00:00", 1, "[]"), ("2027-01-01T09:00:00", 2, "[]"))
        window = sliding_window.get_window_from_db(self.path, limit=1)
        self.assertEqual(list(window["cpu_usage_percent"]), [2])

    def test_features_are_the_same_as_with_every_column(self):
        self.conn.executemany(
            """INSERT INTO layer1_sys (timestamp, cpu_usage_percent, memory_percent, swap_percent,
                   net_bytes_sent, net_bytes_recv, net_rate_mb_s, udp_tcp_ratio, disk_read_mb_s,
                   disk_write_mb_s, total_processes, load_avg_1, cpu_ctx_switches, cpu_user_time,
                   cpu_system_time, process_data)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(f"2027-01-01T10:00:{i:02}", 10 + i, 40 + i, 5, i * 4_000_000, i * 9_000_000, i / 7, 0.4,
              i / 3, i / 2, 300 + i, 1.5, i * 5000, i * 3, i * 2, '[["firefox", 3], ["gcc", 80]]')
             for i in range(30)])
        self.conn.commit()
        everything = pd.read_sql("SELECT * FROM layer1_sys ORDER BY id", self.conn)
        window = sliding_window.get_window_from_db(self.path)
        pd.testing.assert_frame_equal(extract_features(window), extract_features(everything))

    def test_row_count_stops_at_the_limit(self):
        cursor = self.conn.cursor()
        self.assertEqual(count_rows(cursor, "layer1_sys", 120), 0)
        self.add_rows(*(("2027-01-01T10:00:00", 0, "[]") for _ in range(119)))
        self.assertEqual(count_rows(cursor, "layer1_sys", 120), 119)
        self.add_rows(*(("2027-01-01T10:00:00", 0, "[]") for _ in range(50)))
        self.assertEqual(count_rows(cursor, "layer1_sys", 120), 120)


if __name__ == "__main__":
    unittest.main()
