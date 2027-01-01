"""Synthetic coverage for BlackBox process attribution."""

import copy
from contextlib import ExitStack, closing, contextmanager
import os
import sqlite3
import tempfile
import unittest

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

    def test_no_attribution_without_an_incident_snapshot(self):
        baseline = snapshot(0, proc(1, 0, "innocent", 1, 10))
        self.assertEqual(attribute_processes([baseline], 10, 11), [])
        for timestamp in (11.001, 1800):
            future = snapshot(timestamp, proc(1, 0, "innocent", 80, 100))
            for rows in ([future], [baseline, future]):
                with self.subTest(timestamp=timestamp, has_baseline=len(rows) == 2):
                    self.assertEqual(attribute_processes(rows, 10, 11), [])

    def test_incident_boundaries_are_inclusive_and_future_is_ignored(self):
        baseline = snapshot(0, proc(1, 0, "worker", 1, 10))
        future = snapshot(12, proc(1, 0, "worker", 90, 200))
        for timestamp, start, end in ((10, 10, 11), (11, 10, 11), (10, 10, 10)):
            with self.subTest(timestamp=timestamp, start=start, end=end):
                during = snapshot(timestamp, proc(1, 0, "worker", 10, 20))
                result = attribute_processes([baseline, during, future], start, end)
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0]["name"], "worker")
                self.assertEqual(result[0]["cpu_rise"], 9.0)
                self.assertEqual(result[0]["ram_rise"], 10.0)
                self.assertEqual(result[0]["first_rise"], timestamp)

    def test_missing_metrics_use_available_dimensions(self):
        rows = [
            snapshot(t, proc(30, 1, "worker", ram=10))
            for t in (0, 10, 20, 30, 40, 50)
        ]
        rows.extend(snapshot(t, proc(30, 1, "worker", ram=100)) for t in (60, 70))
        result = attribute_processes(rows, 60, 70, baseline_seconds=60)
        self.assertEqual(result[0]["name"], "worker")
        self.assertGreater(result[0]["ram_rise"], 0)

    def test_unsupported_io_fields_do_not_affect_ranking_or_onset(self):
        rows = [
            snapshot(0, proc(1, 0, "alpha", 5, 10), proc(2, 0, "beta", 5, 10)),
            snapshot(10, proc(1, 0, "alpha", 5, 10), proc(2, 0, "beta", 5, 10)),
            snapshot(20, proc(1, 0, "alpha", 15, 10), proc(2, 0, "beta", 5, 10)),
            snapshot(30, proc(1, 0, "alpha", 25, 10), proc(2, 0, "beta", 20, 10)),
        ]
        with_io = copy.deepcopy(rows)
        for row in with_io:
            beta = row["processes"][1]
            beta.update(io=1_000_000 if row["timestamp"] >= 20 else 0,
                        io_read=500_000, io_write_mb_s=500_000)

        expected = attribute_processes(rows, 20, 30, baseline_seconds=20)
        actual = attribute_processes(with_io, 20, 30, baseline_seconds=20)
        self.assertEqual(actual, expected)
        self.assertEqual([item["name"] for item in actual], ["alpha", "beta"])
        self.assertEqual([item["first_rise"] for item in actual], [20, 30])
        self.assertFalse(any(key.startswith("io_") for item in actual for key in item))

    def test_prefixed_io_fields_do_not_affect_attribution(self):
        rows = [
            {"timestamp": timestamp, "cpu_1_pid": 42, "cpu_1_name": "worker",
             "cpu_1_cpu_peak": cpu, "ram_1_pid": 42, "ram_1_name": "worker",
             "ram_1_peak": ram}
            for timestamp, cpu, ram in ((0, 5, 10), (10, 5, 10), (20, 15, 20))
        ]
        with_io = copy.deepcopy(rows)
        for row in with_io:
            row["cpu_1_io_rate"] = 1_000_000 if row["timestamp"] == 20 else 0
            row["ram_1_disk_write"] = 999_999
        self.assertEqual(
            attribute_processes(with_io, 20, 20, baseline_seconds=20),
            attribute_processes(rows, 20, 20, baseline_seconds=20),
        )

    def test_io_alone_cannot_produce_attribution(self):
        rows = [snapshot(0, proc(1, 0, "worker", io=0)),
                snapshot(10, proc(1, 0, "worker", io=1000))]
        self.assertEqual(attribute_processes(rows, 10, 10), [])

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
                        "disk_read": 95.0 if index >= 50 else 1.0,
                        "memory_percent": 40.0,
                        "total_processes": 1,
                    },
                )
            process_rows = [
                snapshot(ts, proc(9, 1, "steady", 50, 100), proc(20, 1, "culprit", 5, 10))
                for ts in range(start + 40, start + 50)
            ]
            process_rows.extend(
                snapshot(ts, proc(9, 1, "steady", 50, 100),
                         proc(20, 1, "culprit", 80, 100, io=999_999))
                for ts in range(start + 50, start + 60)
            )
            result = replay(conn, crash_time=start + 59, process_rows=process_rows)
            event = next(item for item in result["events"] if item["type"] == "cpu_spike")
            self.assertEqual(event["top_processes"][0]["name"], "culprit")
            self.assertTrue(any(item["type"] == "io_storm" for item in result["events"]))
            context = build_llm_context(conn, crash_time=start + 59, process_rows=process_rows)
            self.assertIn("Top Process Contributors", context)
            self.assertIn("culprit", context)
            self.assertIn("Disk read high", context)
            self.assertNotIn("I/O +", context)
            conn.close()

    def test_replay_does_not_report_a_process_seen_only_after_incident(self):
        start = 1_700_000_000
        conn = sqlite3.connect(":memory:")
        try:
            recorder.create_blackbox_table(conn)
            conn.executemany(
                "INSERT INTO blackbox_telemetry "
                "(timestamp, cpu_usage_percent, memory_percent, total_processes) "
                "VALUES (?, ?, ?, ?)",
                [(start + i, 95.0 if 20 <= i <= 24 else 10.0, 40.0, 1)
                 for i in range(60)],
            )
            rows = [
                snapshot(start + 10, proc(1, 0, "innocent", 1, 10)),
                snapshot(start + 50, proc(1, 0, "innocent", 80, 100)),
            ]
            result = replay(conn, crash_time=start + 59, process_rows=rows)
            event = next(item for item in result["events"] if item["type"] == "cpu_spike")
            self.assertEqual((event["timestamp"], event["end_timestamp"]),
                             (start + 20, start + 24))
            self.assertEqual(event["top_processes"], [])
            context = build_llm_context(conn, crash_time=start + 59, process_rows=rows)
            self.assertNotIn("innocent", context)
        finally:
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


class TestReplayBaselineWindow(unittest.TestCase):
    """Exercise the real Layer 2 schema through every replay input path."""

    start = 1_700_000_000

    @staticmethod
    def _insert_process_rows(conn, samples):
        init_layer2_db(conn)
        conn.executemany(
            "INSERT INTO layer2_proc (timestamp, cpu_1_pid, cpu_1_ppid, "
            "cpu_1_name, cpu_1_cpu_peak) VALUES (?, 9, 1, ?, ?)",
            samples,
        )
        conn.commit()

    @contextmanager
    def _fixture(self, source, samples):
        with tempfile.TemporaryDirectory() as temp_dir, ExitStack() as stack:
            conn = stack.enter_context(closing(sqlite3.connect(":memory:")))
            recorder.create_blackbox_table(conn)
            conn.executemany(
                "INSERT INTO blackbox_telemetry "
                "(timestamp, cpu_usage_percent, memory_percent, total_processes) "
                "VALUES (?, ?, ?, ?)",
                [(self.start + i, 95.0 if 1 <= i <= 5 else 10.0, 40.0, 1)
                 for i in range(60)],
            )
            options = {"crash_time": self.start + 59, "window_minutes": 1}
            if source == "rows":
                options["process_rows"] = [
                    snapshot(timestamp, proc(9, 1, name, cpu))
                    for timestamp, name, cpu in samples
                ]
            else:
                if source == "same_db":
                    process_conn = conn
                elif source == "process_conn":
                    process_conn = stack.enter_context(closing(sqlite3.connect(":memory:")))
                    options["process_conn"] = process_conn
                else:
                    process_path = os.path.join(temp_dir, "process.db")
                    process_conn = stack.enter_context(closing(sqlite3.connect(process_path)))
                    options["process_db_path"] = process_path
                self._insert_process_rows(process_conn, samples)
            yield conn, options

    def _cpu_event(self, conn, options):
        result = replay(conn, **options)
        self.assertEqual(result["window_start"], self.start - 1)
        event = next(item for item in result["events"] if item["type"] == "cpu_spike")
        self.assertEqual((event["timestamp"], event["end_timestamp"]),
                         (self.start + 1, self.start + 5))
        return event

    def test_pre_window_baseline_prevents_false_replay_and_llm_attribution(self):
        samples = [(self.start - 5, "steady", 80), (self.start + 2, "steady", 80)]
        for source in ("same_db", "process_conn", "process_db_path", "rows"):
            with self.subTest(source=source), self._fixture(source, samples) as (conn, options):
                self.assertEqual(self._cpu_event(conn, options)["top_processes"], [])
                context = build_llm_context(conn, **options)
                self.assertNotIn("steady", context)
                self.assertIn("No process contributors identified", context)

    def test_replay_uses_bounded_baseline_and_ignores_later_peaks(self):
        samples = [
            (self.start - 300, "worker", 500),  # Outside the five-minute baseline.
            (self.start - 299, "worker", 5),    # Exactly five minutes before the incident.
            (self.start + 2, "worker", 40),
            (self.start + 8, "worker", 900),    # After the incident, within replay.
            (self.start + 60, "worker", 1000),  # After the replay window.
        ]
        for source in ("same_db", "process_conn", "process_db_path", "rows"):
            with self.subTest(source=source), self._fixture(source, samples) as (conn, options):
                top = self._cpu_event(conn, options)["top_processes"]
                self.assertEqual(len(top), 1)
                self.assertEqual(top[0]["name"], "worker")
                self.assertEqual(top[0]["cpu_baseline"], 5)
                self.assertEqual(top[0]["cpu_incident"], 40)
                self.assertEqual(top[0]["cpu_rise"], 35)
                self.assertEqual(top[0]["first_rise"], self.start + 2)
                context = build_llm_context(conn, **options)
                self.assertIn("worker", context)
                self.assertIn("CPU +35.00", context)

    def test_baseline_and_future_only_rows_do_not_attribute_an_incident(self):
        samples = [(self.start - 5, "innocent", 5), (self.start + 8, "innocent", 80)]
        for source in ("same_db", "process_conn", "process_db_path", "rows"):
            with self.subTest(source=source), self._fixture(source, samples) as (conn, options):
                self.assertEqual(self._cpu_event(conn, options)["top_processes"], [])
                self.assertNotIn("innocent", build_llm_context(conn, **options))

    def test_pre_window_only_same_db_does_not_override_process_database(self):
        samples = [(self.start - 5, "worker", 5), (self.start + 2, "worker", 40)]
        with self._fixture("process_db_path", samples) as (conn, options):
            self._insert_process_rows(conn, [(self.start - 5, "steady", 80)])
            top = self._cpu_event(conn, options)["top_processes"]
            self.assertEqual(len(top), 1)
            self.assertEqual((top[0]["name"], top[0]["cpu_baseline"], top[0]["cpu_rise"]),
                             ("worker", 5, 35))

    def test_same_db_with_replay_rows_keeps_priority_over_process_database(self):
        samples = [(self.start - 5, "external", 5), (self.start + 2, "external", 40)]
        with self._fixture("process_db_path", samples) as (conn, options):
            self._insert_process_rows(conn, [
                (self.start - 5, "local", 10), (self.start + 2, "local", 30),
            ])
            top = self._cpu_event(conn, options)["top_processes"]
            self.assertEqual(len(top), 1)
            self.assertEqual((top[0]["name"], top[0]["cpu_baseline"], top[0]["cpu_rise"]),
                             ("local", 10, 20))

    def test_missing_baseline_still_allows_a_new_in_window_process(self):
        samples = [(self.start + 2, "worker", 40)]
        for source in ("same_db", "process_conn", "process_db_path", "rows"):
            with self.subTest(source=source), self._fixture(source, samples) as (conn, options):
                top = self._cpu_event(conn, options)["top_processes"]
                self.assertEqual(len(top), 1)
                self.assertEqual((top[0]["name"], top[0]["cpu_baseline"], top[0]["cpu_rise"]),
                                 ("worker", 0, 40))


if __name__ == "__main__":
    unittest.main()
