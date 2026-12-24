"""System power monitoring using Linux battery and RAPL interfaces."""

from pathlib import Path
import psutil
import re
import time


class PowerMonitor:
    """Reads system power without requiring privileged access."""

    def __init__(
        self,
        power_supply_root="/sys/class/power_supply",
        powercap_root="/sys/class/powercap",
        clock=time.monotonic,
    ):
        self.power_supply_root = Path(power_supply_root)
        self.powercap_root = Path(powercap_root)
        self.clock = clock
        self._rapl_previous = {}
        self._rapl_previous_time = None

    @staticmethod
    def _read_int(path):
        """Read an integer from a sysfs file, returning None if unavailable."""
        try:
            return int(path.read_text().strip())
        except (OSError, ValueError):
            return None

    def _read_battery_power(self):
        """Return total battery discharge power in watts, if readable."""
        if not self.power_supply_root.is_dir():
            return None

        total_watts = 0.0
        found_battery = False

        try:
            batteries = list(self.power_supply_root.iterdir())
        except OSError:
            return None

        for battery in batteries:
            battery_type = battery / "type"

            try:
                if battery_type.read_text().strip().lower() != "battery":
                    continue
            except OSError:
                continue

            try:
                status = (battery / "status").read_text().strip().lower()
            except OSError:
                continue

            # Battery power represents system consumption only while discharging.
            if status != "discharging":
                continue

            power_uw = self._read_int(battery / "power_now")

            if power_uw is not None and power_uw > 0:
                total_watts += power_uw / 1_000_000
                found_battery = True
                continue

            current_ua = self._read_int(battery / "current_now")
            voltage_uv = self._read_int(battery / "voltage_now")

            if (
                current_ua is not None
                and voltage_uv is not None
                and current_ua != 0
                and voltage_uv > 0
            ):
                total_watts += abs(current_ua) * voltage_uv / 1_000_000_000_000
                found_battery = True

        return total_watts if found_battery else None

    def _read_rapl_power(self):
        """Estimate power from RAPL energy-counter changes."""
        if not self.powercap_root.is_dir():
            return None

        try:
            zones = list(self.powercap_root.iterdir())
        except OSError:
            return None

        # Read package-level zones only to avoid double-counting subzones.
        package_zones = []

        for zone in zones:
            if not re.fullmatch(r"intel-rapl(?::|-)\d+", zone.name):
                continue

            energy_path = zone / "energy_uj"
            energy = self._read_int(energy_path)

            if energy is not None:
                max_range = self._read_int(zone / "max_energy_range_uj")
                package_zones.append((zone.name, energy, max_range))

        if not package_zones:
            return None

        now = self.clock()
        current = {name: (energy, maximum) for name, energy, maximum in package_zones}

        if self._rapl_previous_time is None:
            self._rapl_previous = current
            self._rapl_previous_time = now
            return None

        elapsed = now - self._rapl_previous_time
        if elapsed <= 0:
            self._rapl_previous = current
            self._rapl_previous_time = now
            return None

        total_energy_uj = 0
        has_delta = False

        for name, (energy, maximum) in current.items():
            previous = self._rapl_previous.get(name)
            if previous is None:
                continue

            previous_energy, _ = previous
            delta = energy - previous_energy

            # Handle the energy counter wrapping around.
            if delta < 0 and maximum is not None and maximum > previous_energy:
                delta = (maximum - previous_energy) + energy

            if delta >= 0:
                total_energy_uj += delta
                has_delta = True

        self._rapl_previous = current
        self._rapl_previous_time = now

        if not has_delta:
            return None

        return (total_energy_uj / 1_000_000) / elapsed

    def sample(self):
        """Return the best available system power reading."""
        battery_watts = self._read_battery_power()

        if battery_watts is not None:
            return {
                "available": True,
                "power_w": battery_watts,
                "source": "Battery",
                "status": "available",
            }

        rapl_watts = self._read_rapl_power()

        if rapl_watts is not None:
            return {
                "available": True,
                "power_w": rapl_watts,
                "source": "RAPL",
                "status": "available",
            }

        # RAPL needs two readings before it can calculate power.
        if self._rapl_previous_time is not None:
            return {
                "available": False,
                "power_w": None,
                "source": "RAPL",
                "status": "warming_up",
            }

        return {
            "available": False,
            "power_w": None,
            "source": None,
            "status": "not_available",
        }
class ProcessPowerEstimator:
    """Estimates per-process power using CPU-time share."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.previous = {}

    def sample(self, total_power_w, top_n=5):
        """Return estimated power shares for accessible processes."""
        now = self.clock()
        current = {}
        app_cpu = {}
        total_cpu = 0.0

        for proc in psutil.process_iter(
            ["pid", "name", "create_time", "cpu_times"]
        ):
            try:
                info = proc.info
                pid = info.get("pid")
                name = info.get("name") or f"Process {pid}"
                create_time = info.get("create_time")
                cpu_times = info.get("cpu_times")

                if cpu_times is None or create_time is None:
                    continue

                cpu_total = cpu_times.user + cpu_times.system
                key = (pid, create_time)
                current[key] = cpu_total

                previous_cpu = self.previous.get(key)

                if previous_cpu is None:
                    continue

                delta = cpu_total - previous_cpu

                if delta <= 0:
                    continue

                app_cpu[name] = app_cpu.get(name, 0.0) + delta
                total_cpu += delta

            except (
                psutil.NoSuchProcess,
                psutil.AccessDenied,
                psutil.ZombieProcess,
                AttributeError,
            ):
                continue

        self.previous = current

        if total_cpu <= 0 or total_power_w is None:
            return []

        results = []

        for name, cpu_delta in app_cpu.items():
            share = cpu_delta / total_cpu
            estimated_watts = total_power_w * share

            results.append({
                "name": name,
                "cpu_time_share_pct": round(share * 100, 1),
                "estimated_power_w": round(estimated_watts, 2),
            })

        return sorted(
            results,
            key=lambda item: item["estimated_power_w"],
            reverse=True,
        )[:top_n]
