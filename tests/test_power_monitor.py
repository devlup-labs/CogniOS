import tempfile
import unittest
from pathlib import Path

from collectors.power_monitor import PowerMonitor
from unittest.mock import patch
from types import SimpleNamespace
from collectors.power_monitor import ProcessPowerEstimator


class TestPowerMonitor(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.battery_root = self.root / "power_supply"
        self.powercap_root = self.root / "powercap"
        self.battery_root.mkdir()
        self.powercap_root.mkdir()

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_file(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(value))

    def create_battery(self, name="BAT0", **values):
        battery = self.battery_root / name
        battery.mkdir()

        defaults = {
            "type": "Battery",
            "status": "Discharging",
        }
        defaults.update(values)

        for filename, value in defaults.items():
            self.write_file(battery / filename, value)

        return battery

    def make_monitor(self, clock=None):
        return PowerMonitor(
            power_supply_root=self.battery_root,
            powercap_root=self.powercap_root,
            clock=clock or (lambda: 1.0),
        )

    def test_battery_power_now(self):
        self.create_battery(power_now=12500000)

        result = self.make_monitor().sample()

        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["power_w"], 12.5)
        self.assertEqual(result["source"], "Battery")

    def test_battery_current_voltage_fallback(self):
        self.create_battery(
            current_now=2000000,
            voltage_now=12000000,
        )

        result = self.make_monitor().sample()

        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["power_w"], 24.0)

    def test_battery_not_discharging(self):
        self.create_battery(
            status="Charging",
            power_now=12500000,
        )

        result = self.make_monitor().sample()

        self.assertFalse(result["available"])
        self.assertIsNone(result["power_w"])

    def test_rapl_power_delta(self):
        times = iter([1.0, 3.0])
        monitor = self.make_monitor(clock=lambda: next(times))

        zone = self.powercap_root / "intel-rapl-0"
        self.write_file(zone / "energy_uj", 10000000)
        self.write_file(zone / "max_energy_range_uj", 100000000)

        first = monitor.sample()
        self.assertEqual(first["status"], "warming_up")

        self.write_file(zone / "energy_uj", 30000000)

        second = monitor.sample()

        self.assertTrue(second["available"])
        self.assertEqual(second["source"], "RAPL")
        self.assertAlmostEqual(second["power_w"], 10.0)

    def test_rapl_counter_wraparound(self):
        times = iter([1.0, 2.0])
        monitor = self.make_monitor(clock=lambda: next(times))

        zone = self.powercap_root / "intel-rapl-0"
        self.write_file(zone / "energy_uj", 90000000)
        self.write_file(zone / "max_energy_range_uj", 100000000)

        monitor.sample()

        self.write_file(zone / "energy_uj", 10000000)
        result = monitor.sample()

        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["power_w"], 20.0)

    def test_no_power_source(self):
        result = self.make_monitor().sample()

        self.assertFalse(result["available"])
        self.assertIsNone(result["power_w"])
        self.assertEqual(result["status"], "not_available")


    def test_process_power_estimator_calculates_cpu_time_shares(self):
        estimator = ProcessPowerEstimator()

        def make_process(pid, name, create_time, user, system):
            return SimpleNamespace(
                info={
                    "pid": pid,
                    "name": name,
                    "create_time": create_time,
                    "cpu_times": SimpleNamespace(
                        user=user,
                        system=system,
                    ),
                }
            )

        # First sample establishes the baseline.
        with patch(
            "collectors.power_monitor.psutil.process_iter",
            return_value=[
                make_process(1, "AppA", 100, 1.0, 0.0),
                make_process(2, "AppB", 200, 1.0, 0.0),
            ],
        ):
            self.assertEqual(estimator.sample(30.0), [])

        # Second sample: AppA uses 2 CPU seconds; AppB uses 1.
        with patch(
            "collectors.power_monitor.psutil.process_iter",
            return_value=[
                make_process(1, "AppA", 100, 3.0, 0.0),
                make_process(2, "AppB", 200, 2.0, 0.0),
            ],
        ):
            results = estimator.sample(30.0)

        self.assertEqual(
            results,
            [
                {
                    "name": "AppA",
                    "cpu_time_share_pct": 66.7,
                    "estimated_power_w": 20.0,
                },
                {
                    "name": "AppB",
                    "cpu_time_share_pct": 33.3,
                    "estimated_power_w": 10.0,
                },
            ],
        )


if __name__ == "__main__":
    unittest.main()
