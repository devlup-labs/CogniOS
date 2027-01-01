"""Unit tests for the OS Doctor telemetry window."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta

import db
from os_doctor.featuring import extract_and_engineer_sys, get_inference_payload_predict

START = datetime(2027, 1, 1, 10, 0)
HOUR = 3600


class TestTimeGaps(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "telemetry.db")
        self.conn = db.create_connection(self.path)
        self.addCleanup(self.conn.close)
        db.init_layer2_db(self.conn)
        for _ in range(24):
            self.add_processes("firefox")

    def add_telemetry(self, start, seconds, cpu_freq, step=1):
        """One row every step seconds, from start seconds after START."""
        self.conn.executemany(
            "INSERT INTO layer1_sys (timestamp, cpu_freq) VALUES (?, ?)",
            [((START + timedelta(seconds=start + s)).isoformat(), cpu_freq) for s in range(0, seconds + 1, step)])
        self.conn.commit()

    def add_processes(self, name, pid=1, cpu=5.0):
        db.write_layer2(self.conn, [{"pid": pid, "ppid": 0, "name": name, "status": "running", "cpu_peak": cpu}], [])

    def test_inference_waits_for_warm_up_after_a_two_hour_gap(self):
        self.add_telemetry(0, 300, cpu_freq=800)
        self.assertIsNotNone(get_inference_payload_predict(self.path)[0])

        self.add_telemetry(2 * HOUR, 119, cpu_freq=3000)
        self.assertEqual(get_inference_payload_predict(self.path), (None, None, None))

        self.add_telemetry(2 * HOUR + 120, 0, cpu_freq=3000)
        self.assertIsNotNone(get_inference_payload_predict(self.path)[0])

    def test_baseline_does_not_use_rows_from_before_the_gap(self):
        self.add_telemetry(0, 300, cpu_freq=800)
        self.add_telemetry(2 * HOUR, 125, cpu_freq=3000)
        self.assertEqual(extract_and_engineer_sys(self.path)["cpu_frequency_deviation"].iloc[0], 0)

    def test_short_pause_is_not_a_gap(self):
        self.add_telemetry(0, 60, cpu_freq=800)
        self.add_telemetry(70, 60, cpu_freq=800)
        self.assertFalse(extract_and_engineer_sys(self.path).empty)

    def test_clock_set_back_counts_as_a_gap(self):
        self.add_telemetry(2 * HOUR, 300, cpu_freq=800)
        self.add_telemetry(0, 60, cpu_freq=3000)
        self.assertTrue(extract_and_engineer_sys(self.path).empty)

    def test_slow_collection_under_load_still_works(self):
        self.add_telemetry(0, 600, cpu_freq=800, step=5)
        self.add_telemetry(605, 0, cpu_freq=1000)
        # 150 seconds hold 31 rows: 30 at 800 and the last one at 1000
        deviation = extract_and_engineer_sys(self.path)["cpu_frequency_deviation"].iloc[0]
        self.assertAlmostEqual(deviation, 1000 - (30 * 800 + 1000) / 31, places=3)

    def test_slot_change_does_not_produce_a_gradient(self):
        self.add_telemetry(0, 300, cpu_freq=800)
        self.add_processes("gcc", pid=2, cpu=95.0)
        metadata = get_inference_payload_predict(self.path)[2]
        self.assertEqual((metadata["cpu_1_name"], metadata["cpu_1_cpu_peak"]), ("gcc", 95.0))
        self.assertEqual([key for key in metadata if "gradient" in key], [])


if __name__ == "__main__":
    unittest.main()
