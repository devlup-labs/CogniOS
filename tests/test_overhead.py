"""overhead.py measures the real daemon process, not synthetic benchmarks."""

import overhead
import io
import json
import os
import contextlib
import unittest
from unittest import mock



class OverheadToolTests(unittest.TestCase):
    def test_01_measure_reports_cpu_rss_threads_for_a_live_pid(self):
        report = overhead.measure(os.getpid(), seconds=2.0, interval=0.5)
        self.assertGreaterEqual(report["samples"], 3)
        self.assertGreater(report["rss_mb"]["max"], 1.0)
        self.assertGreaterEqual(report["threads_max"], 1)
        self.assertGreaterEqual(report["cpu_pct_of_one_core"]["mean"], 0.0)
        self.assertEqual(set(report["db_growth_kb"]), set(overhead.DB_FILES))
        json.dumps(report, allow_nan=False)
        self.assertIn("RAM (RSS)", overhead.format_report(report))

    def test_02_no_daemon_and_no_spawn_exits_2_with_a_hint(self):
        err = io.StringIO()
        with mock.patch.object(overhead, "find_daemon_pid", return_value=None), \
             contextlib.redirect_stderr(err):
            code = overhead.main(["--seconds", "1"])
        self.assertEqual(code, 2)
        self.assertIn("--spawn", err.getvalue())

    def test_03_find_daemon_requires_the_pid_to_really_be_the_daemon(self):
        # This test process is python but not running cognios_as_daemon.py.
        self.assertFalse(overhead._is_daemon(os.getpid()))
        self.assertFalse(overhead._is_daemon(2**22 + 12345))

    def test_04_percentile_helper(self):
        self.assertEqual(overhead._percentile([], 0.95), 0.0)
        self.assertEqual(overhead._percentile([1, 2, 3, 4, 100], 0.95), 100)


if __name__ == "__main__":
    unittest.main()
