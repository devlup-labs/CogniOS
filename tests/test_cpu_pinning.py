import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import config
from collectors.cpu_topology import detect_cpu_topology
from focusos.optimisation import get_pin_cores


def topology(smt_groups=(), p_cores=(), e_cores=()):
    return SimpleNamespace(
        is_hybrid=bool(e_cores),
        smt_groups=list(smt_groups),
        p_cores=list(p_cores),
        e_cores=list(e_cores),
    )


HYBRID = topology(p_cores=[0, 1, 2, 3], e_cores=[4, 5])
SMT = topology(smt_groups=[[0, 4], [1, 5], [2, 6], [3, 7]])
NO_SMT = topology(smt_groups=[[0], [1], [2], [3]])


class TestPinCores(unittest.TestCase):

    def pin(self, topo, affinity_pin=True, enabled=False):
        with patch("collectors.cpu_topology.get_topology", return_value=topo), \
             patch.object(config, "FOCUSOS_PIN_NON_HYBRID", enabled):
            return get_pin_cores(affinity_pin)

    def test_hybrid_uses_p_and_e_cores(self):
        self.assertEqual(self.pin(HYBRID), ([0, 1, 2, 3], [4, 5]))

    def test_non_hybrid_not_pinned_by_default(self):
        for topo in (SMT, NO_SMT):
            self.assertEqual(self.pin(topo), ([], []))

    def test_smt_siblings_stay_together(self):
        self.assertEqual(self.pin(SMT, enabled=True), ([0, 1, 2, 4, 5, 6], [3, 7]))

    def test_no_smt(self):
        self.assertEqual(self.pin(NO_SMT, enabled=True), ([0, 1, 2], [3]))

    def test_flag_respects_policy(self):
        self.assertEqual(self.pin(SMT, affinity_pin=False, enabled=True), ([], []))

    def test_single_or_unknown_core_not_pinned(self):
        for groups in ([], [[0, 1]]):
            self.assertEqual(self.pin(topology(groups), enabled=True), ([], []))


class TestSmtGroups(unittest.TestCase):

    def test_same_core_id_on_two_sockets_is_not_merged(self):
        with tempfile.TemporaryDirectory() as root:
            for cpu, socket in enumerate((0, 1, 0, 1)):
                topo_dir = os.path.join(root, f"cpu{cpu}", "topology")
                os.makedirs(topo_dir)
                for name, value in (("core_id", 0), ("physical_package_id", socket)):
                    with open(os.path.join(topo_dir, name), "w") as f:
                        f.write(str(value))
            self.assertEqual(detect_cpu_topology(root).smt_groups, [[0, 2], [1, 3]])


if __name__ == "__main__":
    unittest.main()
