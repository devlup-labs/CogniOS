"""Unit tests for requirements checking and installation."""

import os
import tempfile
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO

import check_requirements as cr
import main as app


class TestProjectVenvDetection(unittest.TestCase):
    def test_returns_true_inside_project_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_venv = os.path.join(tmp, ".venv")

            with (
                patch.object(cr, "get_base_dir", return_value=tmp),
                patch.object(cr.sys, "prefix", project_venv),
                patch.object(cr.sys, "base_prefix", "/usr"),
            ):
                self.assertTrue(cr.is_project_venv())

    def test_returns_false_outside_project_venv(self):
        with patch.object(cr.sys, "prefix", "/usr"), patch.object(cr.sys, "base_prefix", "/usr"):
            self.assertFalse(cr.is_project_venv())

    def test_returns_false_inside_unrelated_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            unrelated_venv = os.path.join(tmp, "other-venv")

            with (
                patch.object(cr, "get_base_dir", return_value=tmp),
                patch.object(cr.sys, "prefix", unrelated_venv),
                patch.object(cr.sys, "base_prefix", "/usr"),
            ):
                self.assertFalse(cr.is_project_venv())


class TestEnsureRequirements(unittest.TestCase):
    def test_returns_true_when_no_packages_are_missing(self):
        with (
            patch.object(cr, "check_missing_packages", return_value=[]),
            patch.object(cr, "is_project_venv") as mock_venv,
            patch.object(cr, "install_packages") as mock_install,
        ):
            result = cr.ensure_requirements(auto_install=False, quiet=True)

        self.assertTrue(result)
        mock_venv.assert_not_called()
        mock_install.assert_not_called()

    def test_refuses_installation_outside_project_venv(self):
        output = StringIO()

        with (
            patch.object(cr, "check_missing_packages", return_value=[("numpy>=1.26.0", "numpy")]),
            patch.object(cr, "is_project_venv", return_value=False),
            patch.object(cr, "install_packages") as mock_install,
        ):
            with redirect_stdout(output):
                result = cr.ensure_requirements(auto_install=True, quiet=False)

        self.assertFalse(result)
        mock_install.assert_not_called()

        self.assertIn("python -m venv .venv", output.getvalue())
        self.assertIn("python -m pip install -r requirements.txt", output.getvalue())

    def test_requires_explicit_install_flag_inside_project_venv(self):
        output = StringIO()

        with (
            patch.object(cr, "check_missing_packages", return_value=[("numpy>=1.26.0", "numpy")]),
            patch.object(cr, "is_project_venv", return_value=True),
            patch.object(cr, "install_packages") as mock_install,
        ):
            with redirect_stdout(output):
                result = cr.ensure_requirements(auto_install=False, quiet=False)

        self.assertFalse(result)
        mock_install.assert_not_called()
        self.assertIn("--install-deps", output.getvalue())

    def test_installs_missing_packages_when_explicityly_requested(self):
        with (
            patch.object(cr, "check_missing_packages", return_value=[("numpy>=1.26.0", "numpy")]),
            patch.object(cr, "is_project_venv", return_value=True),
            patch.object(cr, "install_packages", return_value=True) as mock_install,
        ):
            result = cr.ensure_requirements(auto_install=True, quiet=False)

        self.assertTrue(result)
        mock_install.assert_called_once_with(["numpy>=1.26.0"])

    def test_returns_false_when_installation_fails(self):
        with (
            patch.object(cr, "check_missing_packages", return_value=[("numpy>=1.26.0", "numpy")]),
            patch.object(cr, "is_project_venv", return_value=True),
            patch.object(cr, "install_packages", return_value=False) as mock_install,
        ):
            result = cr.ensure_requirements(auto_install=True, quiet=False)

        self.assertFalse(result)
        mock_install.assert_called_once_with(["numpy>=1.26.0"])


class TestInstallPackages(unittest.TestCase):
    def test_refuses_installation_outside_project_venv(self):
        with patch.object(cr, "is_project_venv", return_value=False), patch.object(cr.subprocess, "run") as mock_run:
            result = cr.install_packages(["numpy>=1.26.0"])

        self.assertFalse(result)
        mock_run.assert_not_called()

    def test_installs_using_current_project_venv_interpreter(self):
        expected_command = [cr.sys.executable, "-m", "pip", "install", "numpy>=1.26.0"]

        mock_result = cr.subprocess.CompletedProcess(args=expected_command, returncode=0, stdout="", stderr="")

        with patch.object(cr, "is_project_venv", return_value=True), patch.object(cr.subprocess, "run", return_value=mock_result) as mock_run:
            result = cr.install_packages(["numpy>=1.26.0"])

        self.assertTrue(result)
        mock_run.assert_called_once_with(expected_command, stdout=cr.subprocess.PIPE, stderr=cr.subprocess.PIPE, text=True)

    def test_does_not_retry_with_break_system_packages(self):
        mock_result = cr.subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="",
            stderr="externally-managed-environment",
        )

        with patch.object(cr, "is_project_venv", return_value=True), patch.object(cr.subprocess, "run", return_value=mock_result) as mock_run:
            result = cr.install_packages(["numpy>=1.26.0"])

        self.assertFalse(result)
        mock_run.assert_called_once()
        actual_command = mock_run.call_args.args[0]
        self.assertNotIn("--break-system-packages", actual_command)

    def test_returns_true_when_package_list_is_empty(self):
        with patch.object(cr, "is_project_venv") as mock_venv, patch.object(cr.subprocess, "run") as mock_run:
            result = cr.install_packages([])

        self.assertTrue(result)
        mock_venv.assert_not_called()
        mock_run.assert_not_called()

    def test_returns_false_when_subprocess_raises_exception(self):
        with (
            patch.object(cr, "is_project_venv", return_value=True),
            patch.object(cr.subprocess, "run", side_effect=OSError("pip executable failed")) as mock_run,
        ):
            result = cr.install_packages(["numpy>=1.26.0"])

        self.assertFalse(result)
        mock_run.assert_called_once()


class TestMainStartup(unittest.TestCase):
    def test_check_supported_platform_accepts_linux(self):
        self.assertTrue(app._check_supported_platform("linux"))

    def test_check_supported_platform_rejects_non_linux(self):
        stderr = StringIO()

        with redirect_stderr(stderr):
            for platform in ("darwin", "win32", "freebsd"):
                self.assertFalse(app._check_supported_platform(platform))

        message = stderr.getvalue()
        self.assertIn("requires Linux", message)
        self.assertIn("WSL2", message)
        self.assertIn("macOS", message)

    def test_environment_returns_false_when_requirements_fail(self):
        with (
            patch.object(app, "_get_venv_python", return_value=None),
            patch.object(app, "ensure_requirements", return_value=False) as mock_requirements,
        ):
            result = app._ensure_environment(install_deps=False)

        self.assertFalse(result)
        mock_requirements.assert_called_once_with(auto_install=False, quiet=False)

    def test_main_exits_early_on_unsupported_platform(self):
        stderr = StringIO()

        with (
            patch.object(app.sys, "platform", "darwin"),
            patch.object(app, "_ensure_environment") as mock_environment,
            redirect_stderr(stderr),
        ):
            with self.assertRaises(SystemExit) as exc:
                app.main()

        self.assertEqual(exc.exception.code, 1)
        mock_environment.assert_not_called()
        self.assertIn("requires Linux", stderr.getvalue())

    def test_main_exits_when_environment_check_fails(self):
        with (
            patch.object(app.sys, "platform", "linux"),
            patch.object(app, "_ensure_environment", return_value=False),
            patch.object(app.subprocess, "Popen") as mock_popen,
        ):
            with self.assertRaises(SystemExit) as exc:
                app.main()

        self.assertEqual(exc.exception.code, 1)
        mock_popen.assert_not_called()
