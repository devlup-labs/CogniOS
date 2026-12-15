"""Emergency/stop path must only ever signal the real CogniOS daemon."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from dashboard import daemon_control


def _write_pid(base: str, pid: int) -> str:
    path = os.path.join(base, ".cognios_daemon.pid")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"pid": pid, "start_time": time.time()}, handle)
    return path


class DaemonStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.procs = []
        self.addCleanup(self._reap)

    def _reap(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def _spawn(self, script_name: str, body: str) -> subprocess.Popen:
        script = os.path.join(self.tmp.name, script_name)
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(body)
        proc = subprocess.Popen([sys.executable, script], start_new_session=True)
        self.procs.append(proc)
        time.sleep(0.3)
        return proc

    def _no_systemd(self):
        return mock.patch.object(
            daemon_control.subprocess, "run", side_effect=OSError("no systemctl")
        )

    def test_01_unrelated_test_py_survives(self):
        bystander = self._spawn("test.py", "import time; time.sleep(60)")
        _write_pid(self.tmp.name, bystander.pid)  # even a pid file pointing at it
        with self._no_systemd():
            ok, msg = daemon_control.stop(self.tmp.name)
        self.assertFalse(ok)
        self.assertIsNone(bystander.poll(), msg)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, ".cognios_daemon.pid")))

    def test_02_real_daemon_gets_sigterm_and_can_exit_cleanly(self):
        daemon = self._spawn(
            "cognios_as_daemon.py",
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
            "time.sleep(60)\n",
        )
        _write_pid(self.tmp.name, daemon.pid)
        with self._no_systemd():
            ok, msg = daemon_control.stop(self.tmp.name, timeout=5.0)
        self.assertTrue(ok, msg)
        self.assertEqual(daemon.wait(timeout=5), 0)
        self.assertIn("cleanly", msg)

    def test_03_daemon_that_ignores_sigterm_is_force_killed_after_timeout(self):
        daemon = self._spawn(
            "cognios_as_daemon.py",
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(60)\n",
        )
        _write_pid(self.tmp.name, daemon.pid)
        with self._no_systemd():
            ok, msg = daemon_control.stop(self.tmp.name, timeout=0.5)
        self.assertTrue(ok, msg)
        self.assertEqual(daemon.wait(timeout=5), -signal.SIGKILL)
        self.assertIn("force-killed", msg)

    def test_04_stale_pid_file_kills_nothing(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        _write_pid(self.tmp.name, gone.pid)
        with self._no_systemd(), mock.patch.object(daemon_control.os, "kill") as kill:
            ok, msg = daemon_control.stop(self.tmp.name)
        self.assertFalse(ok)
        kill.assert_not_called()

    def test_05_no_pid_file_reports_not_running(self):
        with self._no_systemd():
            ok, msg = daemon_control.stop(self.tmp.name)
        self.assertFalse(ok)
        self.assertIn("No running", msg)

    def test_06_active_systemd_unit_is_stopped_via_systemctl(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(daemon_control.subprocess, "run", side_effect=fake_run):
            ok, msg = daemon_control.stop(self.tmp.name)
        self.assertTrue(ok, msg)
        self.assertEqual(calls[-1], ["systemctl", "--user", "stop", "cognios.service"])

    def test_07_editor_with_daemon_filename_in_argv_is_not_the_daemon(self):
        # A non-python process that merely has the daemon file name in argv must not match.
        proc = subprocess.Popen(["bash", "-c", "sleep 30", "cognios_as_daemon.py"])
        time.sleep(0.2)
        self.procs.append(proc)
        self.assertFalse(daemon_control._is_daemon_pid(proc.pid))


if __name__ == "__main__":
    unittest.main()
