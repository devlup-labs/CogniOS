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

from check_requirements import ensure_requirements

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


def _reexec_in_venv_if_needed() -> None:
    """Re-exec into the project .venv if running outside it."""
    venv_py = _get_venv_python()
    if not venv_py or os.environ.get("COGNI_VENV_ACTIVE") == "1":
        return

    abs_venv_py = os.path.abspath(venv_py)
    venv_root = os.path.abspath(os.path.dirname(os.path.dirname(abs_venv_py)))
    current_prefix = os.path.abspath(sys.prefix)
    current_py = os.path.abspath(sys.executable)

    if current_prefix != venv_root and current_py != abs_venv_py:
        os.environ["COGNI_VENV_ACTIVE"] = "1"
        os.environ["VIRTUAL_ENV"] = venv_root
        venv_bin = os.path.dirname(abs_venv_py)
        os.environ["PATH"] = venv_bin + os.pathsep + os.environ.get("PATH", "")
        try:
            os.execv(abs_venv_py, [abs_venv_py] + sys.argv)
        except Exception as e:
            print(f"[!] Failed to auto-switch to .venv python: {e}")


def _ensure_environment():
    """
    Ensures CogniOS runs in the dedicated virtual environment (.venv)
    with all required dependencies installed.
    """
    _reexec_in_venv_if_needed()

    # Report missing packages and stop; installing is start.sh / install.sh's job.
    if not ensure_requirements(quiet=False):
        raise SystemExit(1)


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


def main(ui_mode="browser"):
    _ensure_environment()

    if ui_mode == "desktop":
        from dashboard.desktop import desktop_ui_missing_message, is_desktop_ui_available

        if not is_desktop_ui_available():
            raise SystemExit(f"[!] {desktop_ui_missing_message()}")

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
        [
            sys.executable, "-m", "streamlit", "run", dashboard_script,
            "--server.headless=true",
            "--server.address=127.0.0.1",
            "--browser.gatherUsageStats=false",
        ],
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

            try:
                run_dashboard()
            except RuntimeError as exc:
                print(f"[!] {exc}", file=sys.stderr)
                raise SystemExit(1) from exc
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


def run_profile_overhead(num_ticks: int = 40) -> dict:
    """Benchmark OS Doctor startup warnings, per-tick latency, and RAM usage without launching the UI."""
    _reexec_in_venv_if_needed()

    try:
        from overhead import ResourceProfiler, calculate_overhead
    except ImportError:
        _ensure_environment()
        from overhead import ResourceProfiler, calculate_overhead

    profiler = ResourceProfiler()
    report = profiler.run_profile(calculate_overhead, num_ticks=num_ticks)
    return report["result"]


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for CogniOS launcher entry points."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--ui", choices=("browser", "desktop"), default="browser")
    parser.add_argument(
        "--profile-overhead",
        action="store_true",
        help="Run OS Doctor latency and memory overhead profiler and exit.",
    )
    return parser


if __name__ == "__main__":
    args = build_arg_parser().parse_args()
    if args.profile_overhead:
        run_profile_overhead()
    else:
        main(args.ui)
