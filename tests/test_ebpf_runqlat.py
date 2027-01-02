import os
import tempfile
import unittest
from collections import namedtuple

import db
from collectors.ebpf_runqlat import COLUMNS, RunqLatencyCollector, percentile_from_log2


Cell = namedtuple("Cell", "value")  # stands in for the ctypes keys and values


def fake_table(counts):
    return {Cell(k): Cell(v) for k, v in counts.items()}


class TestPercentiles(unittest.TestCase):

    def test_empty(self):
        self.assertIsNone(percentile_from_log2({}, 50))
        self.assertIsNone(percentile_from_log2({3: 0}, 50))

    def test_interpolates_inside_a_slot(self):
        # Slot 4 covers 8 to 16 us.
        self.assertEqual(percentile_from_log2({4: 10}, 50), 12)

    def test_tail_lands_in_the_slow_slot(self):
        counts = {1: 90, 11: 10}
        self.assertLessEqual(percentile_from_log2(counts, 50), 2)
        self.assertGreater(percentile_from_log2(counts, 99), 1024)


class TestCollector(unittest.TestCase):

    def test_unavailable_logs_once_and_returns_nulls(self):
        def loader():
            raise ImportError("no bcc")

        with self.assertLogs("collectors.ebpf_runqlat", "WARNING") as logs:
            collector = RunqLatencyCollector(loader)
            for _ in range(3):
                self.assertEqual(collector.sample(), dict.fromkeys(COLUMNS))
        self.assertEqual(len(logs.output), 1)

    def test_each_sample_covers_only_new_events(self):
        table = {"dist": fake_table({4: 10})}
        collector = RunqLatencyCollector(lambda: table)
        self.assertEqual(collector.sample()["runq_latency_p50_us"], 12)
        self.assertIsNone(collector.sample()["runq_latency_p50_us"])

    def test_read_failure_disables_collector(self):
        collector = RunqLatencyCollector(lambda: {})
        with self.assertLogs("collectors.ebpf_runqlat", "WARNING") as logs:
            collector.sample()
            collector.sample()
        self.assertEqual(len(logs.output), 1)


class TestColumns(unittest.TestCase):

    def test_layer1_table_gets_the_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.create_connection(os.path.join(tmp, "t.db"))
            try:
                names = {row[1] for row in conn.execute("PRAGMA table_info(layer1_sys)")}
            finally:
                conn.close()
        self.assertTrue(set(COLUMNS) <= names)


if __name__ == "__main__":
    unittest.main()
