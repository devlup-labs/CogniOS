import unittest
from unittest.mock import patch
from types import SimpleNamespace

from collectors.system_cpu import SystemCpuMonitor


def counters(user, system, idle):
    return [user, 0, system, idle, 0, 0, 0, 0, 0, 0]


class TestSystemCpuMonitor(unittest.TestCase):

    def setUp(self):
        self.monitor = SystemCpuMonitor()
        self.clock = patch(
            "collectors.system_cpu.time.time",
            side_effect=[100.0, 100.0, 101.0, 101.0],
        )
        sleep_patcher = patch("collectors.system_cpu.time.sleep")
        self.sleep = sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def test_first_sample_calculates_total_and_per_core(self):
        readings = [
            (
                counters(10, 10, 80),
                [counters(5, 5, 40), counters(5, 5, 40)],
            ),
            (
                counters(30, 20, 150),
                [counters(15, 10, 75), counters(15, 10, 75)],
            ),
        ]

        with patch.object(
            self.monitor, "_read_proc_stat", side_effect=readings
        ), patch("collectors.system_cpu.time.time",
                 side_effect=[100.0, 100.0, 101.0, 101.0]):
            result = self.monitor.sample()

        self.assertTrue(result["is_valid"])
        self.assertEqual(result["cpu_usage_percent"], 30.0)
        self.assertEqual(result["per_core_percent"], [30.0, 30.0])
        self.assertEqual(result["core_count"], 2)
        self.sleep.assert_called_once_with(0.05)

    def test_unchanged_counters_return_invalid_result(self):
        reading = (counters(10, 10, 80), [counters(10, 10, 80)])

        with patch.object(
            self.monitor, "_read_proc_stat",
            side_effect=[reading, reading],
        ), patch("collectors.system_cpu.time.time",
                 side_effect=[100.0, 100.0, 101.0, 101.0]):
            result = self.monitor.sample()

        self.assertFalse(result["is_valid"])
        self.assertTrue(result["is_stale"])

    def test_decreasing_counters_return_invalid_result(self):
        readings = [
            (counters(20, 20, 160), [counters(20, 20, 160)]),
            (counters(10, 10, 80), [counters(10, 10, 80)]),
        ]

        with patch.object(
            self.monitor, "_read_proc_stat", side_effect=readings
        ), patch("collectors.system_cpu.time.time",
                 side_effect=[100.0, 100.0, 101.0, 101.0]):
            result = self.monitor.sample()

        self.assertFalse(result["is_valid"])
        self.assertTrue(result["is_stale"])

    def test_proc_unavailable_uses_psutil(self):
        cpu_times = SimpleNamespace(
            user=20, nice=0, system=10, idle=70,
            iowait=0, irq=0, softirq=0, steal=0,
        )

        with patch.object(
            self.monitor, "_read_proc_stat", return_value=None
        ), patch("psutil.cpu_times",
                 side_effect=[cpu_times, [cpu_times]]), patch(
                     "collectors.system_cpu.time.time",
                     return_value=100.0,
                 ):
            reading = self.monitor._make_reading()

        self.assertIsNotNone(reading)
        self.assertEqual(reading.total, 100)
        self.assertEqual(reading.busy, 30)
        self.assertEqual(reading.cores_busy, [30])

    def test_proc_stat_parsing(self):
        from unittest.mock import mock_open

        data = (
            "cpu 20 0 10 70 0 0 0 0 0 0\n"
            "cpu0 10 0 5 35 0 0 0 0 0 0\n"
            "cpu1 10 0 5 35 0 0 0 0 0 0\n"
        )

        with patch("collectors.system_cpu.os.path.exists",
                   return_value=True), patch(
                       "builtins.open", mock_open(read_data=data)
                   ):
            host, cores = self.monitor._read_proc_stat()

        self.assertEqual(host, counters(20, 10, 70))
        self.assertEqual(len(cores), 2)
        self.assertEqual(cores[0], counters(10, 5, 35))
        self.assertEqual(cores[1], counters(10, 5, 35))

    def test_get_last_measurement_returns_cached_result(self):
        readings = [
            (counters(10, 10, 80), [counters(10, 10, 80)]),
            (counters(30, 20, 150), [counters(30, 20, 150)]),
        ]

        with patch.object(
            self.monitor, "_read_proc_stat", side_effect=readings
        ) as reader, patch(
            "collectors.system_cpu.time.time",
            side_effect=[100.0, 100.0, 101.0, 101.1],
        ):
            result = self.monitor.sample()
            cached = self.monitor.get_last_measurement()

        self.assertEqual(result, cached)
        self.assertEqual(reader.call_count, 2)
        self.assertFalse(cached["is_stale"])
