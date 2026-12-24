"""Tests for the Linux-only check that main.py runs at launch."""

import os
import runpy
import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch

import check_requirements as cr
import main as app

MAIN_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")


class TestRequireLinux(unittest.TestCase):
    def test_linux_continues(self):
        with patch.object(app.sys, "platform", "linux"):
            app._require_linux()

    def test_other_systems_exit_with_message(self):
        for platform in ("win32", "darwin"):
            err = StringIO()
            with self.subTest(platform=platform), patch.object(app.sys, "platform", platform), redirect_stderr(err):
                with self.assertRaises(SystemExit) as raised:
                    app._require_linux()
                self.assertEqual(raised.exception.code, 1)
                self.assertIn("Linux only", err.getvalue())
                self.assertIn("WSL2", err.getvalue())

    def test_launch_exits_before_checking_dependencies(self):
        with patch.object(app.sys, "platform", "win32"), \
                patch.object(cr, "ensure_requirements") as ensure, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as raised:
                runpy.run_path(MAIN_PY, run_name="__main__")
        self.assertEqual(raised.exception.code, 1)
        ensure.assert_not_called()

    def test_import_does_not_check_platform(self):
        with patch.object(app.sys, "platform", "win32"):
            runpy.run_path(MAIN_PY, run_name="not_main")


if __name__ == "__main__":
    unittest.main()
