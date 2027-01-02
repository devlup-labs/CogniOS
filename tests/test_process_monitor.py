"""Deterministic sampling tests without reading the host process table."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import psutil

from collectors import process_monitor


def fake_process(pid, cpu, ram_mb=1, created=10):
    proc = Mock(pid=pid, info={"create_time": created})
    proc.create_time.return_value = created
    proc.is_running.return_value = True
    proc.cpu_times.side_effect = [SimpleNamespace(user=t, system=0) for t in cpu]
    proc.memory_info.return_value = SimpleNamespace(rss=ram_mb * 1024**2)
    proc.name.return_value = f"job-{pid}"
    proc.status.return_value = "running"
    proc.nice.return_value = 5
    proc.cpu_affinity.return_value = [1]
    proc.num_threads.return_value = 4
    return proc


class TestProcessMonitor(unittest.TestCase):
    def setUp(self):
        clock = self.enterContext(patch.object(process_monitor, "time"))
        # Initial check, priming, then one second per sample.
        clock.time.side_effect = [100, 100, 101, 102, 103]
        self.scan = self.enterContext(patch.object(psutil, "process_iter"))
        with patch.object(
            psutil, "virtual_memory", return_value=SimpleNamespace(total=1024**3)
        ):
            self.monitor = process_monitor.ProcessMonitor(total_cores=2)

    def test_top_n_prefers_cpu_then_ram(self):
        self.scan.return_value = [
            fake_process(1, [0, 0.25], 16),
            fake_process(2, [0, 0.25], 32),
            fake_process(3, [0, 0.5], 8),
        ]
        rows = self.monitor.sample(top_n=2)
        self.assertEqual([(r["pid"], r["cpu"]) for r in rows], [(3, 50), (2, 25)])

    def test_exit_during_scan_keeps_other_processes(self):
        gone = fake_process(1, [0, 1])
        gone.memory_info.side_effect = psutil.NoSuchProcess(1)
        live = fake_process(2, [0, 1])
        self.scan.side_effect = [[gone, live], [live]]
        self.assertEqual([r["pid"] for r in self.monitor.sample()], [2])
        gone.memory_info.assert_called_once()

    def test_denied_fields_use_fallbacks(self):
        proc = fake_process(1, [0, 1])
        for field in (proc.nice, proc.cpu_affinity, proc.num_threads):
            field.side_effect = psutil.AccessDenied(1)
        self.scan.return_value = [proc]
        (row,) = self.monitor.sample()
        self.assertEqual(row["nice"], 0)
        self.assertEqual(row["affinity"], [0, 1])
        self.assertEqual(row["num_threads"], 1)

    def test_reused_pid_starts_from_new_cpu_baseline(self):
        old = fake_process(1, [40, 41])
        new = fake_process(1, [1, 1.25], created=101)
        self.scan.side_effect = [[old], [old], [new], [new]]
        self.assertEqual(self.monitor.sample()[0]["cpu"], 100)
        old.create_time.return_value = 101
        self.assertEqual(self.monitor.sample(), [])
        (row,) = self.monitor.sample()
        self.assertEqual(row["create_time"], 101)
        self.assertEqual(row["cpu"], 25)

    def test_byte_format_boundaries(self):
        for size, expected in [
            (0, "0.0 B"),
            (1023, "1023.0 B"),
            (1024, "1.0 KB"),
            (1536, "1.5 KB"),
            (1024**2, "1.0 MB"),
            (1024**3, "1.0 GB"),
            (1024**4, "1.0 TB"),
            (1024**5, "1024.0 TB"),
        ]:
            with self.subTest(size=size):
                self.assertEqual(process_monitor._format_bytes_human(size), expected)
