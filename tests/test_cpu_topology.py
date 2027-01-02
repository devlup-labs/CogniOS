"""Tests for collectors/cpu_topology.py using fake /sys and /proc trees."""

import builtins
import os
import tempfile
import unittest
from unittest import mock

from collectors.cpu_topology import _parse_cpu_list, detect_cpu_topology

_real_exists = os.path.exists
_real_open = builtins.open


class DetectCpuTopologyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.sysfs = os.path.join(self.root, "sys/devices/system/cpu")
        os.makedirs(self.sysfs)

        # The module also reads fixed /proc and /sys paths: point them here.
        for target, replacement in (
            ("collectors.cpu_topology.os.path.exists", self._exists),
            ("builtins.open", self._open),
        ):
            patcher = mock.patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _redirect(self, path):
        path = os.fspath(path)
        if path.startswith(("/proc/", "/sys/")):
            return os.path.join(self.root, path.lstrip("/"))
        return path

    def _exists(self, path):
        return _real_exists(self._redirect(path))

    def _open(self, path, *args, **kwargs):
        return _real_open(self._redirect(path), *args, **kwargs)

    def write(self, relative, value):
        path = os.path.join(self.root, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _real_open(path, "w") as f:
            f.write(f"{value}\n")

    def add_cpu(self, index, core_id, package_id=0):
        base = f"sys/devices/system/cpu/cpu{index}/topology"
        self.write(f"{base}/core_id", core_id)
        self.write(f"{base}/physical_package_id", package_id)

    def test_non_hybrid_with_smt(self):
        self.write("proc/cpuinfo", "vendor_id\t: TestVendor\nmodel name\t: Test CPU")
        for cpu, core in enumerate([0, 1, 0, 1]):
            self.add_cpu(cpu, core)

        info = detect_cpu_topology(self.sysfs)

        self.assertEqual((info.logical_cpus, info.physical_cores, info.sockets), (4, 2, 1))
        self.assertEqual(info.threads_per_core, 2)
        self.assertEqual(info.core_map, {0: [0, 2], 1: [1, 3]})
        self.assertEqual(info.architecture_type, "HOMOGENEOUS_SMT")
        self.assertFalse(info.is_hybrid)
        self.assertEqual((info.p_cores, info.e_cores), ([0, 1, 2, 3], []))
        self.assertEqual((info.vendor_id, info.model_name), ("TestVendor", "Test CPU"))
        self.assertTrue(info.raw_data_available)

    def test_non_hybrid_without_smt(self):
        for cpu in range(4):
            self.add_cpu(cpu, cpu)

        info = detect_cpu_topology(self.sysfs)

        self.assertEqual((info.physical_cores, info.threads_per_core), (4, 1))
        self.assertEqual(info.architecture_type, "HOMOGENEOUS")

    def test_intel_hybrid(self):
        # Two P-cores with two threads each, then four single-thread E-cores.
        for cpu, core in enumerate([0, 0, 1, 1, 2, 3, 4, 5]):
            self.add_cpu(cpu, core)
        self.write("sys/devices/cpu_core/cpus", "0-3")
        self.write("sys/devices/cpu_atom/cpus", "4-7")

        info = detect_cpu_topology(self.sysfs)

        self.assertTrue(info.is_hybrid)
        self.assertEqual(info.architecture_type, "HYBRID_INTEL")
        self.assertEqual(info.p_cores, [0, 1, 2, 3])
        self.assertEqual(info.e_cores, [4, 5, 6, 7])
        self.assertEqual(info.physical_cores, 6)

    def test_single_cpu(self):
        self.add_cpu(0, 0)

        info = detect_cpu_topology(self.sysfs)

        self.assertEqual((info.logical_cpus, info.physical_cores, info.sockets), (1, 1, 1))
        self.assertEqual(info.p_cores, [0])

    def test_missing_sysfs_falls_back_to_cpu_count(self):
        with mock.patch("multiprocessing.cpu_count", return_value=6):
            info = detect_cpu_topology(os.path.join(self.root, "missing"))

        self.assertEqual((info.logical_cpus, info.physical_cores, info.sockets), (6, 6, 1))
        self.assertEqual(info.model_name, "Unknown CPU")
        self.assertFalse(info.raw_data_available)

    def test_unreadable_files_do_not_crash(self):
        # A directory where a file is expected makes open() fail, even as root.
        base = "sys/devices/system/cpu/cpu0"
        for name in ("topology/core_id", "topology/physical_package_id",
                     "cpufreq/cpuinfo_max_freq", "cpu_capacity"):
            os.makedirs(os.path.join(self.root, base, name))
        os.makedirs(os.path.join(self.root, "proc/cpuinfo"))

        info = detect_cpu_topology(self.sysfs)

        self.assertEqual((info.logical_cpus, info.physical_cores, info.sockets), (1, 1, 1))
        self.assertEqual((info.core_map, info.frequencies_khz), ({}, {}))


class ParseCpuListTest(unittest.TestCase):
    def test_ranges_and_single_values(self):
        self.assertEqual(_parse_cpu_list("0-3,8,10-11"), [0, 1, 2, 3, 8, 10, 11])
        self.assertEqual(_parse_cpu_list("5"), [5])

    def test_empty_and_whitespace(self):
        self.assertEqual(_parse_cpu_list(""), [])
        self.assertEqual(_parse_cpu_list("   "), [])
        self.assertEqual(_parse_cpu_list(" 0 - 1 , 3 ,\n"), [0, 1, 3])


if __name__ == "__main__":
    unittest.main()
