"""Synthetic coverage for BlackBox process attribution."""

import unittest
import os
import sqlite3
import tempfile

from blackbox import recorder
from blackbox.process_attribution import attribute_processes
from blackbox.replay import build_llm_context, replay
from db import init_layer2_db


def snapshot(timestamp, *processes):
    return {"timestamp": timestamp, "processes": list(processes)}


def proc(pid, ppid, name, cpu=None, ram=None, **extra):
    value = {"pid": pid, "ppid": ppid, "name": name}
    if cpu is not None:
        value["cpu_peak"] = cpu
    if ram is not None:
        value["ram_peak"] = ram
    value.update(extra)
    return value


class TestProcessAttribution(unittest.TestCase):

    def test_incident_rise_beats_process_already_high(self):
        rows = [
            snapshot(t, proc(10, 1, "steady", 60, 200), proc(20, 1, "compiler", 5, 20))
            for t in (0, 10, 20, 30, 40, 50)
        ]
        rows.extend(
            snapshot(t, proc(10, 1, "steady", 60, 200), proc(20, 1, "compiler", 90, 180))
            for t in (60, 70, 80)
        )
        result = attribute_processes(rows, 60, 80, baseline_seconds=60)
        self.assertEqual(result[0]["name"], "compiler")
        self.assertAlmostEqual(result[0]["cpu_baseline"], 5.0)
        self.assertEqual(result[0]["cpu_rise"], 85.0)
        self.assertNotIn("steady", [item["name"] for item in result])

    def test_missing_metrics_use_available_dimensions(self):
        rows = [
            snapshot(t, proc(30, 1, "worker", ram=10))
            for t in (0, 10, 20, 30, 40, 50)
        ]
        rows.extend(snapshot(t, proc(30, 1, "worker", ram=100)) for t in (60, 70))
        result = attribute_processes(rows, 60, 70, baseline_seconds=60)
        self.assertEqual(result[0]["name"], "worker")
        self.assertGreater(result[0]["ram_rise"], 0)
        self.assertFalse(result[0]["io_available"])

    def test_children_group_under_parent_app(self):
        rows = [
            snapshot(t, proc(100, 1, "chrome", 5, 20), proc(101, 100, "chrome-renderer", 5, 10))
            for t in (0, 10, 20, 30, 40, 50)
        ]
        rows.extend(
            snapshot(t, proc(100, 1, "chrome", 30, 80), proc(101, 100, "chrome-renderer", 40, 90))
            for t in (60, 70)
        )
        result = attribute_processes(rows, 60, 70, baseline_seconds=60)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["name"], "chrome")
        self.assertEqual(result[0]["pids"], [100, 101])

    def test_pid_reuse_does_not_inherit_old_process_baseline(self):
        rows = [
            snapshot(t, proc(7, 1, "old-worker", 80, 200))
            for t in (0, 10, 20, 30, 40, 50)
        ]
        rows.extend(snapshot(t, proc(7, 1, "new-worker", 80, 200)) for t in (60, 70))
        result = attribute_processes(rows, 60, 70, baseline_seconds=60)
        self.assertEqual(result[0]["name"], "new-worker")
        self.assertEqual(result[0]["cpu_baseline"], 0.0)

    def test_pid_reuse_with_start_identity_does_not_inherit_baseline(self):
        rows = [
            snapshot(t, proc(8, 1, "worker", 80, 200, start_time=100))
            for t in (0, 10, 20, 30, 40, 50)
        ]
        rows.extend(
            snapshot(t, proc(8, 1, "worker", 80, 200, start_time=200))
            for t in (60, 70)
        )
        result = attribute_processes(rows, 60, 70, baseline_seconds=60)
        self.assertEqual(result[0]["name"], "worker")
        self.assertEqual(result[0]["cpu_baseline"], 0.0)

    def test_appearance_and_disappearance_are_handled(self):
        rows = [
            snapshot(t, proc(10, 1, "old", 70, 150))
            for t in (0, 10, 20, 30, 40, 50)
        ]
        rows.extend(snapshot(t, proc(20, 1, "new", 55, 100)) for t in (60, 70))
        result = attribute_processes(rows, 60, 70, baseline_seconds=60)
        self.assertEqual(result[0]["name"], "new")
        self.assertEqual(result[0]["cpu_baseline"], 0.0)

    def test_top_three_order_is_deterministic(self):
        rows = []
        for t in (0, 10, 20, 30, 40, 50):
            rows.append(snapshot(t, proc(1, 0, "alpha", 1), proc(2, 0, "beta", 1), proc(3, 0, "gamma", 1)))
        for t in (60, 70):
            rows.append(snapshot(t, proc(3, 0, "gamma", 11), proc(2, 0, "beta", 11), proc(1, 0, "alpha", 11)))
        first = attribute_processes(rows, 60, 70, baseline_seconds=60, top_n=3)
        second = attribute_processes(list(reversed(rows)), 60, 70, baseline_seconds=60, top_n=3)
        self.assertEqual([item["name"] for item in first], ["alpha", "beta", "gamma"])
        self.assertEqual(first, second)

    def test_replay_attaches_processes_and_llm_context_keeps_them(self):
        start = 1_700_000_000
        with tempfile.TemporaryDirectory() as temp_dir:
            conn = recorder.get_blackbox_conn(os.path.join(temp_dir, "blackbox.db"))
            recorder.create_blackbox_table(conn)
            for index in range(60):
                recorder.write_telemetry(
                    conn,
                    {
                        "timestamp": start + index,
                        "cpu_usage_percent": 95.0 if index >= 50 else 10.0,
                        "memory_percent": 40.0,
                        "total_processes": 1,
                    },
                )
            process_rows = [
                snapshot(ts, proc(9, 1, "steady", 50, 100), proc(20, 1, "culprit", 5, 10))
                for ts in range(start + 40, start + 50)
            ]
            process_rows.extend(
                snapshot(ts, proc(9, 1, "steady", 50, 100), proc(20, 1, "culprit", 80, 100))
                for ts in range(start + 50, start + 60)
            )
            result = replay(conn, crash_time=start + 59, process_rows=process_rows)
            event = next(item for item in result["events"] if item["type"] == "cpu_spike")
            self.assertEqual(event["top_processes"][0]["name"], "culprit")
            context = build_llm_context(conn, crash_time=start + 59, process_rows=process_rows)
            self.assertIn("Top Process Contributors", context)
            self.assertIn("culprit", context)
            conn.close()

    def test_real_layer2_schema_reads_ram_peak_column(self):
        """Regression test for db.py's ``ram_N_peak`` column spelling."""
        with tempfile.TemporaryDirectory() as temp_dir:
            conn = sqlite3.connect(os.path.join(temp_dir, "telemetry.db"))
            init_layer2_db(conn)
            columns = [item[1] for item in conn.execute("PRAGMA table_info(layer2_proc)")]

            def insert(timestamp, cpu, ram):
                values = {column: None for column in columns}
                values.update(
                    timestamp=timestamp,
                    cpu_1_pid=42,
                    cpu_1_ppid=1,
                    cpu_1_name="culprit",
                    cpu_1_status="running",
                    cpu_1_cpu_peak=cpu,
                    ram_1_pid=42,
                    ram_1_ppid=1,
                    ram_1_name="culprit",
                    ram_1_status="running",
                    ram_1_peak=ram,
                )
                names = list(values)
                conn.execute(
                    f"INSERT INTO layer2_proc ({','.join(names)}) VALUES ({','.join('?' for _ in names)})",
                    [values[name] for name in names],
                )

            for timestamp in (0, 10, 20, 30, 40, 50):
                insert(timestamp, 5, 10)
            for timestamp in (60, 70):
                insert(timestamp, 80, 100)
            conn.commit()
            rows = [
                dict(zip(columns, row))
                for row in conn.execute("SELECT * FROM layer2_proc ORDER BY timestamp")
            ]
            result = attribute_processes(rows, 60, 70, baseline_seconds=60)
            conn.close()

        self.assertEqual(result[0]["name"], "culprit")
        self.assertEqual(result[0]["ram_baseline"], 10.0)
        self.assertEqual(result[0]["ram_rise"], 90.0)


if __name__ == "__main__":
    unittest.main()
