import tempfile
import time
import unittest
from pathlib import Path

from blackbox import recorder
from blackbox.incidents import create_incidents_table, list_incidents, open_incident, save_incident
from blackbox.replay import replay


class TestIncidents(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        recorder._last_prune_time = 0.0
        self.conn = recorder.get_blackbox_conn(Path(folder.name) / "blackbox.db")
        self.addCleanup(self.conn.close)
        recorder.create_blackbox_table(self.conn)
        create_incidents_table(self.conn)

    def add_rows(self, start, count=20):
        for offset in range(count):
            recorder.write_telemetry(self.conn, {"timestamp": start + offset, "cpu_usage_percent": 10.0})

    def test_incident_survives_pruning(self):
        crash = time.time() - 7200
        self.add_rows(crash - 19)
        incident_id = save_incident(self.conn, crash, ["stale heartbeat"])

        recorder._last_prune_time = 0.0
        recorder.prune_old_records(self.conn)

        live = self.conn.execute("SELECT count(*) FROM blackbox_telemetry").fetchone()[0]
        self.assertEqual(live, 0)
        memory, crash_time = open_incident(self.conn, incident_id)
        self.addCleanup(memory.close)
        self.assertEqual(replay(memory, crash_time=crash_time)["total_rows"], 20)

    def test_oldest_incident_is_dropped_beyond_the_limit(self):
        start = time.time() - 300
        ids = []
        for n in range(3):
            self.add_rows(start + n * 60)
            ids.append(save_incident(self.conn, start + n * 60 + 19, ["stale heartbeat"], keep=2))

        self.assertEqual([i["id"] for i in list_incidents(self.conn)], [ids[2], ids[1]])

    def test_same_crash_is_saved_once(self):
        now = time.time()
        self.add_rows(now - 19)
        self.assertIsNotNone(save_incident(self.conn, now, ["stale heartbeat"]))
        self.assertIsNone(save_incident(self.conn, now, ["stale heartbeat"]))
        self.assertEqual(len(list_incidents(self.conn)), 1)

    def test_incident_saved_under_an_older_schema_still_opens(self):
        now = time.time()
        self.add_rows(now - 19)
        incident_id = save_incident(self.conn, now, ["stale heartbeat"])
        # A column the incident has is later renamed, so the saved name is unknown.
        self.conn.execute("ALTER TABLE blackbox_telemetry RENAME COLUMN cpu_usage_percent TO cpu_percent")

        memory, _ = open_incident(self.conn, incident_id)
        self.addCleanup(memory.close)

        count, cpu = memory.execute("SELECT count(*), max(cpu_percent) FROM blackbox_telemetry").fetchone()
        self.assertEqual(count, 20)
        self.assertIsNone(cpu)

    def test_nothing_is_saved_without_telemetry(self):
        self.assertIsNone(save_incident(self.conn, time.time(), ["system journal"]))
        self.assertEqual(list_incidents(self.conn), [])


if __name__ == "__main__":
    unittest.main()
