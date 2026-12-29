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
    def test_environment_returns_false_when_requirements_fail(self):
        with (
            patch.object(app, "_get_venv_python", return_value=None),
            patch.object(app, "ensure_requirements", return_value=False) as mock_requirements,
        ):
            result = app._ensure_environment(install_deps=False)

        self.assertFalse(result)
        mock_requirements.assert_called_once_with(auto_install=False, quiet=False)

    def test_main_exits_when_environment_check_fails(self):
        with patch.object(app, "_ensure_environment", return_value=False), patch.object(app.subprocess, "Popen") as mock_popen:
            with self.assertRaises(SystemExit) as exc:
                app.main()

        self.assertEqual(exc.exception.code, 1)
        mock_popen.assert_not_called()


class TestMarkerEvaluationWithPackaging(unittest.TestCase):
    def _linux_env(self, python_version: str = "3.13", python_full_version: str = "3.13.5") -> dict[str, str]:
        return {
            "os_name": "posix",
            "sys_platform": "linux",
            "platform_machine": "x86_64",
            "platform_python_implementation": "CPython",
            "platform_release": "6.8.0",
            "platform_system": "Linux",
            "platform_version": "#1",
            "python_version": python_version,
            "python_full_version": python_full_version,
            "implementation_name": "cpython",
            "implementation_version": python_full_version,
            "extra": "",
        }

    def test_nested_markers_and_or_precedence(self):
        env = self._linux_env("3.13", "3.13.5")
        nested = cr.Requirement(
            "pkg==1.0 ; (sys_platform == 'win32' or sys_platform == 'linux') and python_full_version >= '3.12'"
        )
        self.assertTrue(nested.marker.evaluate(env))

        # 'and' binds tighter than 'or': False or (True and False) -> False;
        # True or (False and False) -> True
        prec_true = cr.Requirement(
            "pkg==1.0 ; sys_platform == 'linux' or sys_platform == 'win32' and python_version == '3.11'"
        )
        prec_false = cr.Requirement(
            "pkg==1.0 ; sys_platform == 'win32' or sys_platform == 'linux' and python_version == '3.11'"
        )
        self.assertTrue(prec_true.marker.evaluate(env))
        self.assertFalse(prec_false.marker.evaluate(env))

    def test_in_and_not_in_operators(self):
        env = self._linux_env()
        self.assertTrue(cr.Requirement("pkg==1.0 ; 'linux' in sys_platform").marker.evaluate(env))
        self.assertTrue(cr.Requirement("pkg==1.0 ; 'win' not in sys_platform").marker.evaluate(env))
        self.assertFalse(cr.Requirement("pkg==1.0 ; 'win' in sys_platform").marker.evaluate(env))

    def test_version_comparisons_and_compatible_release(self):
        env_311 = self._linux_env("3.11", "3.11.0")
        self.assertTrue(cr.Requirement("pkg==1.0 ; python_version >= '3.9'").marker.evaluate(env_311))
        self.assertTrue(cr.Requirement("pkg==1.0 ; python_full_version == '3.11.0'").marker.evaluate(env_311))
        self.assertFalse(cr.Requirement("pkg==1.0 ; python_full_version >= '3.12'").marker.evaluate(env_311))
        self.assertTrue(cr.Requirement("pkg==1.0 ; python_full_version ~= '3.11.0'").marker.evaluate(env_311))
        self.assertFalse(cr.Requirement("pkg==1.0 ; python_full_version ~= '3.12.0'").marker.evaluate(env_311))


class TestCheckMissingPackages(unittest.TestCase):
    def _write_reqs(self, tmpdir: str, content: str) -> str:
        path = os.path.join(tmpdir, "requirements.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def test_detects_installed_and_missing_distributions(self):
        with tempfile.TemporaryDirectory() as tmp:
            req_path = self._write_reqs(tmp, "requests==2.34.2\nmissing-pkg==1.0.0\n")

            def fake_dist(name: str):
                if name == "requests":
                    return object()
                raise cr.importlib.metadata.PackageNotFoundError(name)

            with patch.object(cr.importlib.metadata, "distribution", side_effect=fake_dist):
                missing = cr.check_missing_packages(req_path)

        self.assertEqual(missing, [("missing-pkg==1.0.0", "missing-pkg")])

    def test_handles_distribution_names_differing_from_import_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            req_path = self._write_reqs(
                tmp,
                "python-dateutil==2.9.0.post0\ngoogle-auth==2.56.3\npyside6-essentials==6.12.1\n",
            )
            installed = {"python-dateutil", "google-auth", "pyside6-essentials"}

            def fake_dist(name: str):
                if name in installed:
                    return object()
                raise cr.importlib.metadata.PackageNotFoundError(name)

            with patch.object(cr.importlib.metadata, "distribution", side_effect=fake_dist):
                missing = cr.check_missing_packages(req_path)

        self.assertEqual(missing, [])
        self.assertEqual(cr.get_module_name("scikit-learn>=1.9,<1.10"), "sklearn")
        self.assertEqual(cr.get_module_name("google-genai>=2.16.0"), "google.genai")

    def test_module_import_false_positive_does_not_hide_missing_distribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            req_path = self._write_reqs(tmp, "missing-dist==1.0.0\n")

            with (
                patch.object(
                    cr.importlib.metadata,
                    "distribution",
                    side_effect=cr.importlib.metadata.PackageNotFoundError("missing-dist"),
                ),
                patch.object(cr, "is_module_installed", return_value=True),
            ):
                missing = cr.check_missing_packages(req_path)

        self.assertEqual(missing, [("missing-dist==1.0.0", "missing-dist")])

    def test_skips_platform_inapplicable_and_extra_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            req_path = self._write_reqs(
                tmp,
                "\n".join(
                    [
                        "colorama==0.4.6 ; sys_platform == 'win32'",
                        "numpy==2.4.6 ; python_full_version < '3.12'",
                        "numpy==2.5.1 ; python_full_version >= '3.12'",
                        "umap-learn==0.6.1 ; extra == 'research'",
                    ]
                ),
            )
            linux_env = {
                "sys_platform": "linux",
                "python_full_version": "3.13.5",
                "python_version": "3.13",
                "implementation_version": "3.13.5",
                "extra": "",
            }

            with (
                patch.object(cr, "_get_marker_environment", return_value=linux_env),
                patch.object(cr, "is_distribution_installed", return_value=False),
            ):
                missing = cr.check_missing_packages(req_path)

        self.assertEqual(missing, [("numpy==2.5.1", "numpy")])

    def test_emits_diagnostic_for_malformed_requirements_and_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            req_path = self._write_reqs(
                tmp,
                "\n".join(
                    [
                        "# comment line",
                        "",
                        "-r other.txt",
                        "--hash=sha256:deadbeef",
                        ">=1.0.0",
                        "broken-marker==1.0.0 ; invalid_syntax ===",
                        "real-missing==1.2.3",
                    ]
                ),
            )
            stderr_buf = StringIO()

            with (
                patch.object(cr, "is_distribution_installed", return_value=False),
                redirect_stderr(stderr_buf),
            ):
                missing = cr.check_missing_packages(req_path)

        self.assertEqual(missing, [("real-missing==1.2.3", "real-missing")])
        diagnostics = stderr_buf.getvalue()
        self.assertIn("Ignoring malformed requirement", diagnostics)
        self.assertIn(">=1.0.0", diagnostics)
        self.assertIn("broken-marker==1.0.0 ; invalid_syntax ===", diagnostics)

    def test_preserves_direct_urls_extras_and_specifiers(self):
        with tempfile.TemporaryDirectory() as tmp:
            req_path = self._write_reqs(
                tmp,
                "\n".join(
                    [
                        "demo-url @ https://example.com/demo-1.0.0-py3-none-any.whl",
                        "demo-url-extras[foo,bar] @ https://example.com/demo-1.0.0-py3-none-any.whl ; sys_platform != 'invalid'",
                        "uvicorn[standard]>=0.30.0",
                        "requests==2.34.2",
                    ]
                ),
            )

            with patch.object(cr, "is_distribution_installed", return_value=False):
                missing = cr.check_missing_packages(req_path)

        self.assertEqual(
            missing,
            [
                ("demo-url @ https://example.com/demo-1.0.0-py3-none-any.whl", "demo-url"),
                ("demo-url-extras[bar,foo] @ https://example.com/demo-1.0.0-py3-none-any.whl", "demo-url-extras"),
                ("uvicorn[standard]>=0.30.0", "uvicorn"),
                ("requests==2.34.2", "requests"),
            ],
        )
