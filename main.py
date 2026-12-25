from check_requirements import ensure_requirements
import argparse
import os
import sys
import subprocess
import shutil
import time
import webbrowser

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


def _get_venv_python():
    """Returns the path to the virtual environment python executable if it exists."""
    candidates = [
        os.path.join(BASE_DIR, ".venv", "bin", "python"),
        os.path.expanduser("~/venv/bin/python"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def _check_supported_platform(platform=None):
    """CogniOS reads Linux kernel interfaces, so unsupported systems fail fast."""
    if platform is None:
        platform = sys.platform
    if platform.startswith("linux"):
        return True
    print(
        "[!] CogniOS requires Linux (it reads /proc and /sys). "
        "On Windows, run it inside WSL2. macOS is not supported.",
        file=sys.stderr,
    )
    return False


def _ensure_environment(install_deps=False):
    """
    Ensures CogniOS runs in the dedicated virtual environment (.venv)
    with all required dependencies installed.
    """
    venv_py = _get_venv_python()
    current_py = os.path.abspath(sys.executable)

    # 1. If .venv exists and we are not currently running in it, re-exec into .venv
    if venv_py:
        abs_venv_py = os.path.abspath(venv_py)
        if current_py != abs_venv_py and os.environ.get("COGNI_VENV_ACTIVE") != "1":
            os.environ["COGNI_VENV_ACTIVE"] = "1"
            os.environ["VIRTUAL_ENV"] = os.path.join(BASE_DIR, ".venv")
            venv_bin = os.path.dirname(abs_venv_py)
            os.environ["PATH"] = venv_bin + os.pathsep + os.environ.get("PATH", "")
            try:
                os.execv(abs_venv_py, [abs_venv_py] + sys.argv)
            except Exception as e:
                print(f"[!] Failed to auto-switch to .venv python: {e}")

    # 2. Check & auto-install missing requirements gracefully
    return ensure_requirements(auto_install=install_deps, quiet=False)


def _daemon_running():
    if shutil.which("systemctl"):
        try:
            if subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", "cognios"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        if subprocess.run(
            ["pgrep", "-f", "cognios_as_daemon.py"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0:
            return True
    except OSError:
        pass

    # Fallback: check if BlackBox heartbeat is actively updating (< 8s old)
    try:
        from config import BLACKBOX_DB_PATH
        if os.path.exists(BLACKBOX_DB_PATH):
            import sqlite3
            hb_conn = sqlite3.connect(BLACKBOX_DB_PATH, timeout=0.5)
            hb_row = hb_conn.execute("SELECT last_beat FROM blackbox_heartbeat WHERE id = 1").fetchone()
            hb_conn.close()
            if hb_row and hb_row[0] and (time.time() - float(hb_row[0])) < 8.0:
                return True
    except Exception:
        pass

    return False


def main(ui_mode="desktop", install_deps=False):
    if not _check_supported_platform():
        raise SystemExit(1)

    if not _ensure_environment(install_deps):
        # SystemExit instead of return false to ensure proper exit code for CI/CD pipelines and scripts.
        raise SystemExit(1)

    print("\n=======================================================")
    print(" Starting CogniOS System...")
    print(f" Python Environment: {sys.executable}")
    print("=======================================================")

    dashboard_log_path = os.path.join(BASE_DIR, 'dashboard.log')
    dashboard_script = os.path.join(BASE_DIR, "dashboard", "app.py")

    if _daemon_running():
        print("CogniOS daemon is running.")
    else:
        print("CogniOS daemon is not running. Start it with: systemctl --user start cognios")

    # 2. Start the existing dashboard so localhost and launcher use one UI.
    dashboard_log = open(dashboard_log_path, 'w')
    dashboard_process = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", dashboard_script, "--server.headless=true"],
        stdout=dashboard_log,
        stderr=dashboard_log,
    )
    print(f"[✔] CogniOS Dashboard started (PID: {dashboard_process.pid})")

    print("\n=======================================================")
    print("All systems are running!")
    print(f"Opening dashboard in {ui_mode} mode...")
    print(f" Dashboard logs : tail -f '{dashboard_log_path}'")
    print("=======================================================\n")
    print("Press Ctrl+C to stop all services.")

    try:
        if ui_mode == "browser":
            if not webbrowser.open("http://127.0.0.1:8501", new=2):
                raise RuntimeError("Could not open the dashboard in a browser.")
            while True:
                time.sleep(1)
        else:
            from dashboard.desktop import run_dashboard
            run_dashboard()
    except KeyboardInterrupt:
        print("\nStopping CogniOS System...")
    finally:
        if dashboard_process.poll() is None:
            dashboard_process.terminate()
            try:
                dashboard_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                dashboard_process.kill()

        dashboard_log.close()
        print("Shutdown complete. Goodbye!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ui", choices=("browser", "desktop"), default="desktop")
    parser.add_argument("--install-deps", action="store_true")
    args = parser.parse_args()
    main(args.ui, args.install_deps)
