import unittest
from unittest.mock import MagicMock, patch

import config
import dashboard.data_provider as dp
from collectors.process_monitor import ProcessMonitor


def fake_process():
    proc = MagicMock()
    proc.pid = 123
    proc.info = {"create_time": 1.0}
    proc.create_time.return_value = 1.0
    proc.cpu_times.return_value = MagicMock(user=1.0, system=0.0)
    proc.memory_info.return_value = MagicMock(rss=1024)
    proc.name.return_value = "fake"
    proc.status.return_value = "running"
    proc.nice.return_value = 0
    proc.cpu_affinity.return_value = [0]
    proc.num_threads.return_value = 1
    return proc


class TestProcessSnapshot(unittest.TestCase):
    def setUp(self):
        dp._scan_cache = None
        self.addCleanup(setattr, dp, "_scan_cache", None)
        monitor = ProcessMonitor(total_cores=1)
        patchers = [
            patch("psutil.process_iter", return_value=[fake_process()]),
            patch.object(dp, "get_active_simulation", return_value=None),
            patch.object(dp, "sample_top_processes", side_effect=monitor.sample),
            patch.object(dp.time, "monotonic", return_value=100.0),
        ]
        mocks = [p.start() for p in patchers]
        self.addCleanup(patch.stopall)
        self.scan, self.clock = mocks[2], mocks[3]

    def test_one_scan_within_interval(self):
        dp.get_top_processes_list(6)
        dp.get_resource_hogs_heatmap()
        self.assertEqual(self.scan.call_count, 1)

    def test_scans_again_after_interval(self):
        dp.get_top_processes_list(6)
        self.clock.return_value = 100.0 + config.AUTO_REFRESH
        dp.get_top_processes_list(6)
        self.assertEqual(self.scan.call_count, 2)