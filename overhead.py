"""Measure what the running CogniOS daemon costs: CPU, RAM, threads, disk writes.

Usage:
    python overhead.py                      # measure the running daemon for 30 s
    python overhead.py --seconds 60 --json  # machine-readable output
    python overhead.py --spawn              # start a temporary daemon, measure it, stop it

Reading /proc/<pid> of your own process needs no privileges.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import statistics
import subprocess
import sys
import time

import psutil

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PID_FILE = os.path.join(BASE_DIR, ".cognios_daemon.pid")
DB_FILES = (
    "cognios_telemetry.db",
    "os_doctor.db",
    os.path.join("os_doctor", "alerts.db"),
    os.path.join("blackbox", "blackbox.db"),
)


def _is_daemon(pid: int) -> bool:
    try:
        proc = psutil.Process(pid)
        argv = proc.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    return (
        bool(argv)
        and "python" in os.path.basename(argv[0])
        and any(os.path.basename(a) == "cognios_as_daemon.py" for a in argv[1:])
    )


def find_daemon_pid() -> int | None:
    """systemd MainPID first, then the daemon's pid file; the pid must really be the daemon."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value", "cognios.service"],
            capture_output=True, text=True, timeout=5,
        )
        pid = int(out.stdout.strip() or 0)
        if pid > 0 and _is_daemon(pid):
            return pid
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        with open(PID_FILE, encoding="utf-8") as handle:
            pid = int(json.load(handle).get("pid") or 0)
        if pid > 0 and _is_daemon(pid):
            return pid
    except (OSError, ValueError, TypeError):
        pass
    return None


def _db_sizes() -> dict[str, int]:
    sizes: dict[str, int] = {}
    for rel in DB_FILES:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(os.path.join(BASE_DIR, rel + suffix))
            except OSError:
                pass
        sizes[rel] = total
    return sizes


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[int(round((len(ordered) - 1) * pct))]


def measure(pid: int, seconds: float, interval: float = 1.0) -> dict:
    """Sample one process (and its children) once per `interval` for `seconds`."""
    proc = psutil.Process(pid)
    cpu_pct: list[float] = []
    rss_mb: list[float] = []
    threads: list[int] = []
    io_start = None
    try:
        io_start = proc.io_counters().write_bytes
    except (psutil.AccessDenied, AttributeError):
        pass
    db_before = _db_sizes()

    def total_cpu() -> float:
        t = proc.cpu_times()
        return t.user + t.system

    prev_cpu, prev_t = total_cpu(), time.monotonic()
    started = prev_t
    while time.monotonic() - started < seconds:
        time.sleep(interval)
        try:
            now_cpu, now_t = total_cpu(), time.monotonic()
            cpu_pct.append(100.0 * (now_cpu - prev_cpu) / max(now_t - prev_t, 1e-6))
            prev_cpu, prev_t = now_cpu, now_t
            rss = proc.memory_info().rss
            thr = proc.num_threads()
            for child in proc.children(recursive=True):
                try:
                    rss += child.memory_info().rss
                    thr += child.num_threads()
                except psutil.NoSuchProcess:
                    pass
            rss_mb.append(rss / (1024 * 1024))
            threads.append(thr)
        except psutil.NoSuchProcess:
            break
    elapsed = max(time.monotonic() - started, 1e-6)

    write_mb_min = None
    if io_start is not None:
        try:
            write_mb_min = (proc.io_counters().write_bytes - io_start) / (1024 * 1024) / elapsed * 60.0
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    db_after = _db_sizes()
    return {
        "pid": pid,
        "seconds": round(elapsed, 1),
        "samples": len(cpu_pct),
        "cpu_pct_of_one_core": {
            "mean": round(statistics.fmean(cpu_pct), 2) if cpu_pct else 0.0,
            "p95": round(_percentile(cpu_pct, 0.95), 2),
        },
        "rss_mb": {
            "mean": round(statistics.fmean(rss_mb), 1) if rss_mb else 0.0,
            "max": round(max(rss_mb), 1) if rss_mb else 0.0,
        },
        "threads_max": max(threads) if threads else 0,
        "disk_write_mb_per_min": None if write_mb_min is None else round(write_mb_min, 2),
        "db_growth_kb": {k: round((db_after[k] - db_before[k]) / 1024, 1) for k in db_after},
    }


def _spawn_daemon():
    log = open(os.path.join(BASE_DIR, "telemetry_daemon.log"), "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(BASE_DIR, "cognios_as_daemon.py")],
        cwd=BASE_DIR, stdout=log, stderr=log, start_new_session=True,
    )
    return proc, log


def format_report(report: dict) -> str:
    cpu, rss = report["cpu_pct_of_one_core"], report["rss_mb"]
    write = report["disk_write_mb_per_min"]
    lines = [
        f"CogniOS daemon (PID {report['pid']}), measured {report['seconds']} s, {report['samples']} samples",
        f"  CPU       mean {cpu['mean']:.2f}%  p95 {cpu['p95']:.2f}%  (of one core)",
        f"  RAM (RSS) mean {rss['mean']:.1f} MB  max {rss['max']:.1f} MB",
        f"  Threads   max {report['threads_max']}",
        "  Disk writes " + ("n/a (no permission)" if write is None else f"{write:.2f} MB/min"),
        "  Database growth during the run:",
    ]
    for name, kb in report["db_growth_kb"].items():
        lines.append(f"    {name:<28} {kb:+.1f} KB")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure the running CogniOS daemon's overhead.")
    parser.add_argument("--seconds", type=float, default=30.0, help="Measurement length (default 30).")
    parser.add_argument("--warmup", type=float, default=15.0, help="With --spawn: seconds to wait before measuring.")
    parser.add_argument("--spawn", action="store_true", help="Start a temporary daemon, measure it, then stop it.")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of a table.")
    args = parser.parse_args(argv)

    spawned = log = None
    try:
        pid = find_daemon_pid()
        if pid is None and args.spawn:
            spawned, log = _spawn_daemon()
            pid = spawned.pid
            time.sleep(args.warmup)
        if pid is None:
            print(
                "No running CogniOS daemon found. Start it (systemctl --user start cognios.service) "
                "or run with --spawn.",
                file=sys.stderr,
            )
            return 2
        report = measure(pid, args.seconds)
    finally:
        if spawned is not None:
            spawned.send_signal(signal.SIGTERM)
            try:
                spawned.wait(timeout=10)
            except subprocess.TimeoutExpired:
                spawned.kill()
                spawned.wait()
        if log is not None:
            log.close()

    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
