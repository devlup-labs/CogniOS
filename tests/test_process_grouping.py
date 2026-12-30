import unittest

from collectors.process_grouping import group_processes_by_app


class TestProcessGrouping(unittest.TestCase):

    def make_process(self, pid, name, ppid=0, exe=None, cpu=0, rss=0,
                     status="running", is_valid=True):
        return {
            "pid": pid,
            "ppid": ppid,
            "name": name,
            "exe": exe,
            "cpu": cpu,
            "ram": 1.0,
            "rss_bytes": rss,
            "status": status,
            "is_valid": is_valid,
        }

    def test_groups_processes_with_same_executable(self):
        processes = [
            self.make_process(100, "browser", exe="/usr/bin/browser", cpu=10),
            self.make_process(101, "browser", ppid=100,
                              exe="/usr/bin/browser", cpu=5),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["process_count"], 2)
        self.assertEqual(groups[0]["cpu"], 15)

    def test_different_executables_are_not_grouped(self):
        processes = [
            self.make_process(100, "terminal", exe="/usr/bin/terminal"),
            self.make_process(101, "editor", ppid=100,
                              exe="/usr/bin/editor"),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 2)

    def test_child_without_identity_inherits_parent_identity(self):
        processes = [
            self.make_process(100, "browser", exe="/usr/bin/browser"),
            self.make_process(101, None, ppid=100, exe=None),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["process_count"], 2)

    def test_orphan_process_remains_independent(self):
        processes = [
            self.make_process(101, "helper", ppid=999,
                              exe="/usr/bin/helper"),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["process_count"], 1)

    def test_exited_and_invalid_processes_are_excluded(self):
        processes = [
            self.make_process(100, "browser", exe="/usr/bin/browser"),
            self.make_process(101, "browser", exe="/usr/bin/browser",
                              status="zombie"),
            self.make_process(102, "browser", exe="/usr/bin/browser",
                              is_valid=False),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["process_count"], 1)

    def test_aggregates_cpu_and_memory(self):
        processes = [
            self.make_process(100, "browser", exe="/usr/bin/browser",
                              cpu=10, rss=10 * 1024 * 1024),
            self.make_process(101, "browser", ppid=100,
                              exe="/usr/bin/browser",
                              cpu=5, rss=20 * 1024 * 1024),
        ]

        group = group_processes_by_app(processes)[0]

        self.assertEqual(group["cpu"], 15)
        self.assertEqual(group["rss_bytes"], 30 * 1024 * 1024)
        self.assertEqual(group["rss_mb"], 30)
        self.assertEqual(group["process_count"], 2)
        self.assertEqual(len(group["processes"]), 2)


    def test_unidentified_processes_with_missing_pids_stay_separate(self):
        processes = [
            self.make_process(None, None, ppid=None, exe=None),
            self.make_process(None, None, ppid=None, exe=None),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 2)
        self.assertEqual(
            sorted(group["process_count"] for group in groups),
            [1, 1],
        )

    def test_parent_cycle_does_not_cause_infinite_traversal(self):
        processes = [
            self.make_process(100, None, ppid=101, exe=None),
            self.make_process(101, None, ppid=100, exe=None),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 2)
        self.assertEqual(
            sorted(group["process_count"] for group in groups),
            [1, 1],
        )

    def test_same_executable_in_separate_branches_stays_separate(self):
        processes = [
            self.make_process(100, "node", exe="/usr/bin/node"),
            self.make_process(101, "python", ppid=100,
                              exe="/usr/bin/python"),
            self.make_process(102, "bash", ppid=100,
                              exe="/usr/bin/bash"),
            self.make_process(103, "python", ppid=102,
                              exe="/usr/bin/python"),
        ]

        groups = group_processes_by_app(processes)
        python_groups = [
            group for group in groups
            if group["executable"] == "/usr/bin/python"
        ]

        self.assertEqual(len(python_groups), 2)
        self.assertTrue(
            all(group["process_count"] == 1 for group in python_groups)
        )

    def test_same_executable_parent_child_chain_stays_grouped(self):
        processes = [
            self.make_process(100, "node", exe="/usr/bin/node"),
            self.make_process(101, "node", ppid=100,
                              exe="/usr/bin/node"),
            self.make_process(102, "node", ppid=101,
                              exe="/usr/bin/node"),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["process_count"], 3)

    def test_same_executable_with_unrelated_roots_stays_separate(self):
        processes = [
            self.make_process(100, "sh", ppid=0, exe="/bin/sh"),
            self.make_process(200, "sh", ppid=0, exe="/bin/sh"),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 2)
    def test_app_name_uses_executable_basename(self):
        processes = [
            self.make_process(
                100,
                "MainThread",
                exe="/usr/bin/node",
            ),
            self.make_process(
                101,
                "MainThread",
                ppid=100,
                exe="/usr/bin/node",
            ),
        ]

        groups = group_processes_by_app(processes)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["app_name"], "node")


    def test_kernel_threads_with_different_names_and_executables_share_group(self):
        processes = [
            self.make_process(
                2, "kthreadd", ppid=1, exe="/sbin/kthreadd"
            ),
            self.make_process(
                10, "cpuhp/0", ppid=2, cpu=1.5, rss=1024
            ),
            self.make_process(
                11, "card1-crtc0", ppid=2,
                exe="/kernel/thread-a", cpu=2.0, rss=2048
            ),
            self.make_process(
                12, "worker/0", ppid=2,
                exe="/kernel/thread-b", cpu=0.5, rss=4096
            ),
            self.make_process(
                20, "browser", ppid=1,
                exe="/usr/bin/browser", cpu=3.0
            ),
        ]

        groups = group_processes_by_app(processes)

        kernel_groups = [
            group for group in groups
            if group["app_name"] == "Kernel threads"
        ]

        self.assertEqual(len(kernel_groups), 1)

        kernel_group = kernel_groups[0]
        self.assertEqual(kernel_group["process_count"], 3)
        self.assertEqual(
            [process["pid"] for process in kernel_group["processes"]],
            [10, 11, 12],
        )
        self.assertEqual(kernel_group["cpu"], 4.0)
        self.assertEqual(kernel_group["rss_bytes"], 7168)

        # kthreadd itself and an unrelated ordinary process stay separate.
        self.assertNotIn(
            2,
            [process["pid"] for process in kernel_group["processes"]],
        )
        self.assertNotIn(
            20,
            [process["pid"] for process in kernel_group["processes"]],
        )


if __name__ == "__main__":
    unittest.main()
