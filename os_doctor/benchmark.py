"""Accuracy benchmark for OS Doctor using controlled faults.

Run on Linux::

    python -m os_doctor.benchmark

The command runs isolated Layer 1 and Layer 2 collectors against temporary
SQLite databases, injects known faults one at a time, waits through normal
periods, scores the alerts and writes a JSON and a Markdown report. It never
writes to the user's telemetry/alerts databases and never changes process
priorities.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil

import db
from collectors.layer1_system import collect_layer1_metrics
from collectors.layer2_process import collect_layer2_metrics
from config import (
    BASE_DIR,
    OS_DOCTOR_HABIT_CHECKS,
    OS_DOCTOR_HABIT_MIN_SAMPLES,
    OS_DOCTOR_HABIT_MIN_STD,
    OS_DOCTOR_HABIT_Z_LIMIT,
    WORKLOADS,
)
from os_doctor import alerts_db
from os_doctor.benchmark_scoring import (
    FAULT_LABELS,
    render_markdown_report,
    score_fault_windows,
)
from os_doctor.sustained import SustainedDetector
from os_doctor.featuring import get_inference_payload_predict
from os_doctor.habit_profile import PROFILE_METRICS, HabitRules
from os_doctor.i_forest_predict import _load_workload_assets, score_sample

MB = 1024 * 1024
FAULT_ORDER = ("cpu", "memory", "disk_io", "processes")
WORKLOAD_IDS = {workload["name"]: wid for wid, workload in WORKLOADS.items()}


_CPU_WORKER = """
import sys, time
duration = float(sys.argv[1])
end = time.monotonic() + duration
while time.monotonic() < end:
    pass
"""

_MEMORY_WORKER = """
import sys, time
duration = float(sys.argv[1])
rate = max(float(sys.argv[2]), 1.0)
cap = int(sys.argv[3])
chunk_size = 1024 * 1024
chunks = []
allocated = 0
start = time.monotonic()
try:
    while time.monotonic() < start + duration and allocated < cap:
        size = min(chunk_size, cap - allocated)
        block = bytearray(size)
        for offset in range(0, size, 4096):
            block[offset] = 1
        chunks.append(block)
        allocated += size
        expected = start + allocated / rate
        delay = expected - time.monotonic()
        if delay > 0:
            time.sleep(min(delay, 0.25))
    while time.monotonic() < start + duration:
        time.sleep(0.05)
finally:
    chunks.clear()
"""

_DISK_WORKER = """
import os, sys, time
duration = float(sys.argv[1])
path = sys.argv[2]
max_bytes = max(int(sys.argv[3]), 4096)
rate = max(float(sys.argv[4]), 1.0)
chunk_size = min(1024 * 1024, max_bytes)
chunk = b"x" * chunk_size
start = time.monotonic()
end = start + duration
written = 0
offset = 0
fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    while time.monotonic() < end:
        os.pwrite(fd, chunk, offset)
        os.fsync(fd)
        written += len(chunk)
        offset += len(chunk)
        if offset + len(chunk) > max_bytes:
            offset = 0
        expected = start + written / rate
        delay = expected - time.monotonic()
        if delay > 0:
            time.sleep(min(delay, 0.2))
finally:
    try:
        os.close(fd)
    except OSError:
        pass
    try:
        os.unlink(path)
    except OSError:
        pass
"""


class _Interrupted(Exception):
    """Raised when Ctrl+C or SIGTERM stops the benchmark."""


def parse_faults(value):
    """Parse a comma-separated fault list and reject unknown names."""
    if isinstance(value, (list, tuple)):
        raw = [str(part).strip().lower() for part in value if str(part).strip()]
    else:
        raw = [part.strip().lower() for part in str(value).split(",") if part.strip()]
    if not raw:
        raise ValueError("At least one fault is required.")
    if "all" in raw:
        raw = list(FAULT_ORDER)
    unknown = [fault for fault in raw if fault not in FAULT_ORDER]
    if unknown:
        raise ValueError(
            f"Unknown fault(s): {', '.join(unknown)}. "
            f"Choose from: {', '.join(FAULT_ORDER)} (or 'all')."
        )
    faults = []
    for fault in raw:
        if fault not in faults:
            faults.append(fault)
    return faults


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m os_doctor.benchmark",
        description=(
            "Measure OS Doctor detection accuracy with controlled faults. "
            "Uses temporary SQLite databases and never touches the user's data."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--faults",
        default="cpu,memory,disk_io,processes",
        help="comma-separated faults: cpu, memory, disk_io, processes (or all)",
    )
    parser.add_argument("--runs", type=int, default=2, help="runs per fault")
    parser.add_argument("--fault-duration", type=float, default=15.0,
                        help="seconds each fault stays active")
    parser.add_argument("--clean-duration", type=float, default=20.0,
                        help="normal seconds after each fault (after the grace period)")
    parser.add_argument("--baseline-clean", type=float, default=20.0,
                        help="normal seconds before the first fault")
    parser.add_argument("--grace-seconds", type=float, default=10.0,
                        help="late-alert window after each fault ends")
    parser.add_argument("--predict-interval", type=float, default=5.0,
                        help="seconds between predictor checks")
    parser.add_argument(
        "--workload",
        default="auto",
        choices=["auto"] + sorted(WORKLOAD_IDS),
        help="baseline model to score against; auto prefers coding",
    )
    parser.add_argument("--cpu-workers", type=int, default=None,
                        help="spinning CPU workers (default: one per CPU core)")
    parser.add_argument("--max-memory-mb", type=float, default=256.0,
                        help="hard cap for the growing-memory fault")
    parser.add_argument("--memory-rate-mb-s", type=float, default=16.0,
                        help="memory growth rate for the memory fault")
    parser.add_argument("--max-disk-mb", type=float, default=128.0,
                        help="hard cap for the temporary disk I/O file")
    parser.add_argument("--disk-rate-mb-s", type=float, default=64.0,
                        help="write rate for the disk I/O fault")
    parser.add_argument("--max-total-seconds", type=float, default=900.0,
                        help="hard time limit for the whole benchmark")
    parser.add_argument("--output-dir", default="benchmark_results",
                        help="directory for benchmark_report.json and .md")
    parser.add_argument("--usage-profile", default=None,
                        help="SQLite file with a usage_profile table; also scores the same "
                             "samples with the habit-aware rules and adds a comparison to "
                             "the report (opened read-only)")
    return parser


def _check_range(parser, name, value, low, high):
    if not (low <= value <= high):
        parser.error(f"{name} must be between {low:g} and {high:g} (got {value:g}).")


def _validate_args(parser, args):
    if sys.platform != "linux":
        parser.error("This benchmark runs only on Linux (CogniOS needs /proc and /sys).")
    try:
        args.fault_list = parse_faults(args.faults)
    except ValueError as exc:
        parser.error(str(exc))
    _check_range(parser, "--runs", args.runs, 1, 10)
    _check_range(parser, "--fault-duration", args.fault_duration, 5, 120)
    _check_range(parser, "--clean-duration", args.clean_duration, 5, 300)
    _check_range(parser, "--baseline-clean", args.baseline_clean, 0, 600)
    _check_range(parser, "--grace-seconds", args.grace_seconds, 0, 60)
    _check_range(parser, "--predict-interval", args.predict_interval, 1, 60)
    _check_range(parser, "--max-memory-mb", args.max_memory_mb, 16, 4096)
    _check_range(parser, "--memory-rate-mb-s", args.memory_rate_mb_s, 1, 256)
    _check_range(parser, "--max-disk-mb", args.max_disk_mb, 16, 4096)
    _check_range(parser, "--disk-rate-mb-s", args.disk_rate_mb_s, 1, 512)
    _check_range(parser, "--max-total-seconds", args.max_total_seconds, 60, 7200)
    cpu_count = os.cpu_count() or 1
    if args.cpu_workers is not None:
        _check_range(parser, "--cpu-workers", args.cpu_workers, 1, cpu_count)
    if not str(args.output_dir).strip():
        parser.error("--output-dir must not be empty.")
    if args.usage_profile is not None and not os.path.isfile(args.usage_profile):
        parser.error(f"--usage-profile is not a file: {args.usage_profile}")


def _iso(epoch_seconds):
    return datetime.fromtimestamp(epoch_seconds, timezone.utc).isoformat(timespec="seconds")


def _add_error(errors, message):
    errors.append(message)
    if len(errors) > 50:
        del errors[:-20]


def _resolve_baseline(requested):
    if requested == "auto":
        for wid in (2, 1, 3, 0):
            if wid not in WORKLOADS:
                continue
            workload = WORKLOADS[wid]
            if os.path.exists(workload["model_path"]) and os.path.exists(workload["scaler_path"]):
                model, scaler, name = _load_workload_assets(wid)
                return wid, model, scaler, name
        raise FileNotFoundError(
            "No trained OS Doctor model found in os_doctor/models. "
            "Train one with: python -m os_doctor.i_forest_train"
        )
    wid = WORKLOAD_IDS[requested]
    model, scaler, name = _load_workload_assets(wid)
    return wid, model, scaler, name


def _create_temp_paths():
    root = tempfile.mkdtemp(prefix="cognios-doctor-benchmark-")
    paths = {
        "root": root,
        "telemetry_db": os.path.join(root, "telemetry.db"),
        "alerts_db": os.path.join(root, "alerts.db"),
        "disk_file": os.path.join(root, "disk_io_fault.bin"),
    }
    conn = db.create_connection(paths["telemetry_db"])
    conn.close()
    conn = db.create_layer2_connection(paths["telemetry_db"])
    db.init_layer2_db(conn)
    conn.close()
    conn = alerts_db.create_connection(paths["alerts_db"])
    alerts_db.init_alerts_db(conn)
    conn.close()
    return paths


def _remove_temp_paths(paths):
    root = paths.get("root") if paths else None
    if not root:
        return
    try:
        shutil.rmtree(root)
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"[benchmark] warning: could not remove temp dir {root}: {exc}", file=sys.stderr)


def _compute_limits(args, temp_root):
    cpu_count = os.cpu_count() or 1
    cpu_workers = args.cpu_workers if args.cpu_workers is not None else cpu_count
    vm = psutil.virtual_memory()
    available_mb = vm.available / MB
    memory_cap_mb = max(0.0, available_mb * 0.25)
    effective_memory_mb = round(min(args.max_memory_mb, memory_cap_mb), 1)
    if "memory" in args.fault_list:
        if effective_memory_mb < 16.0:
            raise ValueError(
                f"Not enough available memory to run the memory fault safely "
                f"(available {available_mb:.0f} MB)."
            )
        if available_mb - effective_memory_mb < 128.0:
            raise ValueError(
                "The memory fault cap would leave less than 128 MB of available memory."
            )

    free_mb = shutil.disk_usage(temp_root).free / MB
    disk_cap_mb = max(0.0, min(free_mb - 64.0, free_mb * 0.10))
    effective_disk_mb = round(min(args.max_disk_mb, disk_cap_mb), 1)
    if "disk_io" in args.fault_list and effective_disk_mb < 16.0:
        raise ValueError(
            f"Not enough free disk space in the temporary directory for the disk I/O fault "
            f"(free {free_mb:.0f} MB)."
        )

    return {
        "cpu_workers": cpu_workers,
        "effective_max_memory_mb": effective_memory_mb,
        "effective_max_disk_mb": effective_disk_mb,
    }


def _write_layer1_row(conn, metrics):
    db.write_layer1(
        conn,
        metrics["timestamp"],
        metrics["cpu_usage_percent"],
        metrics["cpu_current_freq"],
        metrics["cpu_user_time"],
        metrics["cpu_system_time"],
        metrics["cpu_idle_time"],
        metrics["cpu_iowait_time"],
        metrics["cpu_busy_time"],
        metrics["cpu_ctx_switches"],
        metrics["memory_percent"],
        metrics["memory_used"],
        metrics["memory_available"],
        metrics["memory_cached"],
        metrics["memory_buffers"],
        metrics["swap_percent"],
        metrics["swap_sin"],
        metrics["swap_sout"],
        metrics["disk_usage_percent"],
        metrics["disk_read"],
        metrics["disk_write"],
        metrics["disk_read_time"],
        metrics["disk_write_time"],
        metrics["load_avg1"],
        metrics["load_avg5"],
        metrics["load_avg15"],
        metrics["total_processes"],
        metrics["running_processes"],
        metrics["sleeping_processes"],
        metrics["zombie_processes"],
        metrics["avg_temp"],
        metrics["max_temp"],
        metrics["battery_percent"],
        metrics["net_rate_mb_s"],
        metrics["net_bytes_sent"],
        metrics["net_bytes_received"],
        metrics["net_packets_sent"],
        metrics["net_packets_received"],
        metrics["net_errs"],
        metrics["net_drops"],
        json.dumps(metrics["process_data"]),
        (
            sum(metrics["num_threads"])
            if isinstance(metrics.get("num_threads"), list)
            else int(metrics.get("num_threads") or 0)
        ),
        **{
            col: metrics.get(col)
            for col in list(db.LAYER1_NEW_COLUMNS) + ["udp_tcp_ratio"]
        },
    )


def _layer1_loop(db_path, stop_event, errors):
    conn = None
    try:
        conn = db.create_connection(db_path)
        while not stop_event.is_set():
            try:
                metrics = collect_layer1_metrics()
                _write_layer1_row(conn, metrics)
            except Exception as exc:
                _add_error(errors, f"layer1: {exc}")
            stop_event.wait(1.0)
    except Exception as exc:
        _add_error(errors, f"layer1 init: {exc}")
    finally:
        if conn is not None:
            conn.close()


def _layer2_loop(db_path, stop_event, errors):
    conn = None
    try:
        conn = db.create_layer2_connection(db_path)
        db.init_layer2_db(conn)
        baselines = {}
        while not stop_event.is_set():
            try:
                top_cpu, top_mem, baselines = collect_layer2_metrics(baselines, top_n=5)
                db.write_layer2(conn, top_cpu, top_mem)
            except Exception as exc:
                _add_error(errors, f"layer2: {exc}")
            stop_event.wait(0.5)
    except Exception as exc:
        _add_error(errors, f"layer2 init: {exc}")
    finally:
        if conn is not None:
            conn.close()


def _alert_entry(now, data):
    return {
        "timestamp": now,
        "detectors": data["detectors"],
        "triggered_features": data["triggered_features"],
        "iso": _iso(now),
        "anomaly_score": float(data["anomaly_score"]),
        "workload": data["workload_name"],
    }


def _predictor_loop(
    db_path,
    alerts_db_path,
    workload_id,
    workload_name,
    model,
    scaler,
    predict_interval,
    stop_event,
    ready_event,
    alerts,
    alerts_lock,
    errors,
    habit=None,
    habit_alerts=None,
):
    """Score like the daemon. With habit, score each sample a second time into habit_alerts."""
    # One detector per stream: each keeps its own history and cooldown.
    detector, habit_detector = SustainedDetector(), SustainedDetector()
    while not stop_event.is_set():
        started = time.monotonic()
        try:
            raw_df, _, metadata = get_inference_payload_predict(db_path)
            if raw_df is not None:
                sample = (raw_df, model, scaler, workload_id, workload_name, 0.85)
                anomaly_score, data = score_sample(*sample, detector=detector)
                anomaly_score = float(anomaly_score)
                ready_event.set()
                if data is not None:
                    now = time.time()
                    alerts_db.write_to_alerts_table(data, metadata, db_path=alerts_db_path)
                    with alerts_lock:
                        alerts.append(_alert_entry(now, data))
                    print(
                        f"[benchmark] alert at {_iso(now)} "
                        f"(score {anomaly_score:.4f}, baseline {workload_name})"
                    )
                if habit is not None:
                    _, data = score_sample(*sample, habit=habit, timestamp=metadata.get("timestamp"),
                                           detector=habit_detector)
                    if data is not None:
                        with alerts_lock:
                            habit_alerts.append(dict(
                                _alert_entry(time.time(), data), rule=data["rule"],
                                unusual_for_hour=data.get("unusual_for_hour", []),
                            ))
        except Exception as exc:
            _add_error(errors, f"predictor: {exc}")
        elapsed = time.monotonic() - started
        stop_event.wait(max(0.1, predict_interval - elapsed))


def _spawn_worker(command):
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _terminate_process_group(proc):
    if proc.poll() is not None:
        return
    try:
        if hasattr(os, "killpg"):
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            if hasattr(os, "killpg"):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2)
        except (subprocess.TimeoutExpired, OSError):
            pass


def _wait_until(deadline_monotonic, stop_event):
    remaining = deadline_monotonic - time.monotonic()
    if remaining > 0:
        stop_event.wait(remaining)


def _process_rss_mb(proc):
    try:
        return psutil.Process(proc.pid).memory_info().rss / MB
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return 0.0


def _run_short_lived_processes(deadline_monotonic, stop_event, max_concurrent=8):
    live = []
    spawned = 0
    peak_live = 0
    try:
        while not stop_event.is_set() and time.monotonic() < deadline_monotonic:
            while len(live) < max_concurrent and time.monotonic() < deadline_monotonic:
                proc = subprocess.Popen(
                    [sys.executable, "-c", "pass"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                live.append(proc)
                spawned += 1
                peak_live = max(peak_live, len(live))
            still_running = []
            for proc in live:
                if proc.poll() is None:
                    still_running.append(proc)
            live = still_running
            time.sleep(0.005 if live else 0.01)
    finally:
        for proc in live:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        for proc in live:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    pass
    return spawned, peak_live


def _run_fault(fault, duration, paths, limits, stop_event):
    """Inject one fault for ``duration`` seconds and clean up in all cases."""
    start_epoch = time.time()
    deadline = time.monotonic() + duration
    detail = {}
    procs = []
    disk_path = paths["disk_file"]
    try:
        if fault == "cpu":
            workers = int(limits["cpu_workers"])
            for _ in range(workers):
                remaining = max(0.1, deadline - time.monotonic())
                procs.append(
                    _spawn_worker(
                        [sys.executable, "-c", _CPU_WORKER, f"{remaining:.3f}"]
                    )
                )
            detail["workers"] = workers
            _wait_until(deadline, stop_event)

        elif fault == "memory":
            cap_mb = float(limits["effective_max_memory_mb"])
            cap_bytes = int(cap_mb * MB)
            rate_bps = int(limits["memory_rate_mb_s"] * MB)
            remaining = max(0.1, deadline - time.monotonic())
            proc = _spawn_worker(
                [
                    sys.executable,
                    "-c",
                    _MEMORY_WORKER,
                    f"{remaining:.3f}",
                    str(rate_bps),
                    str(cap_bytes),
                ]
            )
            procs.append(proc)
            peak_rss_mb = 0.0
            while time.monotonic() < deadline and not stop_event.is_set():
                rss_mb = _process_rss_mb(proc)
                peak_rss_mb = max(peak_rss_mb, rss_mb)
                if proc.poll() is not None:
                    detail["worker_exit_code"] = proc.returncode
                    break
                if rss_mb > cap_mb + 64.0:
                    detail["safety_abort"] = (
                        f"memory worker RSS {rss_mb:.1f} MB exceeded cap"
                    )
                    break
                if psutil.virtual_memory().available < 128 * MB:
                    detail["safety_abort"] = (
                        "available system memory dropped below 128 MB"
                    )
                    break
                stop_event.wait(0.1)
            detail["peak_rss_mb"] = round(peak_rss_mb, 1)
            detail["memory_cap_mb"] = round(cap_mb, 1)

        elif fault == "disk_io":
            cap_mb = float(limits["effective_max_disk_mb"])
            cap_bytes = int(cap_mb * MB)
            rate_bps = int(limits["disk_rate_mb_s"] * MB)
            remaining = max(0.1, deadline - time.monotonic())
            proc = _spawn_worker(
                [
                    sys.executable,
                    "-c",
                    _DISK_WORKER,
                    f"{remaining:.3f}",
                    disk_path,
                    str(cap_bytes),
                    str(rate_bps),
                ]
            )
            procs.append(proc)
            peak_file_mb = 0.0
            while time.monotonic() < deadline and not stop_event.is_set():
                if proc.poll() is not None:
                    detail["worker_exit_code"] = proc.returncode
                    break
                try:
                    file_mb = os.path.getsize(disk_path) / MB
                    peak_file_mb = max(peak_file_mb, file_mb)
                except OSError:
                    pass
                if peak_file_mb > cap_mb + 1.0:
                    detail["safety_abort"] = (
                        f"disk fault file {peak_file_mb:.1f} MB exceeded cap"
                    )
                    break
                stop_event.wait(0.1)
            detail["peak_file_mb"] = round(peak_file_mb, 1)
            detail["disk_cap_mb"] = round(cap_mb, 1)

        elif fault == "processes":
            spawned, peak_live = _run_short_lived_processes(deadline, stop_event)
            detail["spawned_processes"] = spawned
            detail["peak_concurrent_processes"] = peak_live

        else:
            raise ValueError(f"Unknown fault: {fault}")
    finally:
        end_epoch = time.time()
        for proc in procs:
            _terminate_process_group(proc)
        try:
            if os.path.exists(disk_path):
                os.remove(disk_path)
        except OSError:
            pass
    return start_epoch, end_epoch, detail


def _machine_info():
    vm = psutil.virtual_memory()
    return {
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": os.cpu_count() or 1,
        "total_memory_mb": round(vm.total / MB, 1),
    }


def _write_reports(report, output_dir):
    out_dir = Path(output_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "benchmark_report.json"
    md_path = out_dir / "benchmark_report.md"
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
        handle.write("\n")
    md_path.write_text(render_markdown_report(report), encoding="utf-8")
    return json_path, md_path


def run_benchmark(args, stop_event=None):
    """Run the benchmark and write reports. Returns a process exit code."""
    if stop_event is None:
        stop_event = threading.Event()
    if sys.platform != "linux":
        print("[benchmark] error: this benchmark runs only on Linux.", file=sys.stderr)
        return 2

    start_monotonic = time.monotonic()
    deadline_monotonic = start_monotonic + args.max_total_seconds
    started_at = _iso(time.time())
    alerts = []
    habit_alerts = []
    alerts_lock = threading.Lock()
    errors = []
    clean_intervals = []
    windows = []
    threads = []
    shutdown_event = threading.Event()
    paths = None
    stopped_early = False
    stop_reason = None
    warmup_sec = 0.0

    try:
        workload_id, model, scaler, workload_name = _resolve_baseline(args.workload)
        paths = _create_temp_paths()
        limits = _compute_limits(args, paths["root"])
        limits["memory_rate_mb_s"] = args.memory_rate_mb_s
        limits["disk_rate_mb_s"] = args.disk_rate_mb_s

        habit = None
        if args.usage_profile:
            habit = HabitRules(args.usage_profile)
            usable = len(habit.usual(datetime.now().astimezone()))
            print(
                f"[benchmark] usage profile: {usable} of {len(PROFILE_METRICS)} metrics "
                "usable for the current hour"
            )
            if not usable:
                print(
                    "[benchmark] warning: without a usable profile the habit-aware "
                    "results match the forest-only ones.",
                    file=sys.stderr,
                )

        ready_event = threading.Event()
        threads = [
            threading.Thread(
                target=_layer1_loop,
                args=(paths["telemetry_db"], shutdown_event, errors),
                name="benchmark-layer1",
                daemon=True,
            ),
            threading.Thread(
                target=_layer2_loop,
                args=(paths["telemetry_db"], shutdown_event, errors),
                name="benchmark-layer2",
                daemon=True,
            ),
            threading.Thread(
                target=_predictor_loop,
                args=(
                    paths["telemetry_db"],
                    paths["alerts_db"],
                    workload_id,
                    workload_name,
                    model,
                    scaler,
                    args.predict_interval,
                    shutdown_event,
                    ready_event,
                    alerts,
                    alerts_lock,
                    errors,
                    habit,
                    habit_alerts,
                ),
                name="benchmark-predictor",
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()

        print(
            f"[benchmark] collecting isolated telemetry in {paths['root']} "
            f"(baseline: {workload_name})"
        )
        warmup_start = time.monotonic()
        while not ready_event.is_set():
            if stop_event.is_set():
                raise _Interrupted()
            if time.monotonic() >= deadline_monotonic:
                raise RuntimeError(
                    "Time limit reached during warm-up before the predictor was ready. "
                    "Increase --max-total-seconds."
                )
            if not all(thread.is_alive() for thread in threads):
                raise RuntimeError(
                    "A collector or predictor thread stopped unexpectedly: "
                    + "; ".join(errors[-3:])
                )
            ready_event.wait(0.5)
        warmup_sec = time.monotonic() - warmup_start
        print(f"[benchmark] predictor ready after {warmup_sec:.1f} s warm-up")

        # Initial normal period.
        if args.baseline_clean > 0:
            if time.monotonic() + args.baseline_clean > deadline_monotonic:
                stopped_early = True
                stop_reason = "max_total_seconds limit reached before the baseline period"
            else:
                clean_start = time.time()
                stop_event.wait(args.baseline_clean)
                if stop_event.is_set():
                    raise _Interrupted()
                clean_intervals.append((clean_start, time.time()))

        for fault in args.fault_list:
            if stopped_early or stop_event.is_set():
                break
            for run_index in range(1, args.runs + 1):
                if stop_event.is_set():
                    raise _Interrupted()
                needed = (
                    args.fault_duration + args.grace_seconds + args.clean_duration
                )
                if time.monotonic() + needed > deadline_monotonic:
                    stopped_early = True
                    stop_reason = (
                        "max_total_seconds limit reached before the next fault run"
                    )
                    break
                print(
                    f"[benchmark] {FAULT_LABELS.get(fault, fault)} "
                    f"run {run_index}/{args.runs} for {args.fault_duration:g} s"
                )
                fault_start, fault_end, detail = _run_fault(
                    fault, args.fault_duration, paths, limits, stop_event
                )
                if stop_event.is_set():
                    raise _Interrupted()
                windows.append(
                    {
                        "fault": fault,
                        "run": run_index,
                        "start": fault_start,
                        "end": fault_end,
                        "detail": detail,
                    }
                )

                # Grace period: alerts here belong to the fault, not to clean time.
                if args.grace_seconds > 0:
                    stop_event.wait(args.grace_seconds)
                    if stop_event.is_set():
                        raise _Interrupted()

                # Normal period after the fault.
                clean_start = time.time()
                stop_event.wait(args.clean_duration)
                if stop_event.is_set():
                    raise _Interrupted()
                clean_intervals.append((clean_start, time.time()))

            if stopped_early:
                break

        # Stop the isolated pipeline before scoring so no late alerts arrive.
        shutdown_event.set()
        for thread in threads:
            thread.join(timeout=7.0)
        if stop_event.is_set():
            raise _Interrupted()

        total_sec = time.monotonic() - start_monotonic
        score = score_fault_windows(
            windows,
            [alert["timestamp"] for alert in alerts],
            clean_intervals,
            grace_seconds=args.grace_seconds,
        )
        config = {
            "faults": args.fault_list,
            "runs": args.runs,
            "fault_duration_sec": args.fault_duration,
            "clean_duration_sec": args.clean_duration,
            "baseline_clean_sec": args.baseline_clean,
            "grace_seconds": args.grace_seconds,
            "predict_interval_sec": args.predict_interval,
            "cpu_workers": limits["cpu_workers"],
            "max_memory_mb": args.max_memory_mb,
            "effective_max_memory_mb": limits["effective_max_memory_mb"],
            "memory_rate_mb_s": args.memory_rate_mb_s,
            "max_disk_mb": args.max_disk_mb,
            "effective_max_disk_mb": limits["effective_max_disk_mb"],
            "disk_rate_mb_s": args.disk_rate_mb_s,
            "max_total_seconds": args.max_total_seconds,
            "workload": args.workload,
            "output_dir": str(args.output_dir),
        }
        baseline = {
            "workload": workload_name,
            "workload_id": workload_id,
            "model_path": os.path.relpath(
                WORKLOADS[workload_id]["model_path"], BASE_DIR
            ),
            "scaler_path": os.path.relpath(
                WORKLOADS[workload_id]["scaler_path"], BASE_DIR
            ),
        }
        report = {
            "schema_version": 1,
            "generated_at": _iso(time.time()),
            "started_at": started_at,
            "machine": _machine_info(),
            "baseline": baseline,
            "config": config,
            "timing": {
                "warmup_sec": round(warmup_sec, 3),
                "total_sec": round(total_sec, 3),
                "stopped_early": stopped_early,
                "stop_reason": stop_reason,
            },
            "clean_intervals": [
                [round(start, 3), round(end, 3)] for start, end in clean_intervals
            ],
            "alerts": alerts,
            "score": score,
            "thread_errors": errors[-10:],
            "notes": [
                "Telemetry, alerts and temporary fault files stayed inside a temporary directory that was removed at exit.",
                "No LLM calls were made; this measures Isolation Forest and sustained alerts.",
            ],
        }
        if habit is not None:
            config["usage_profile"] = args.usage_profile
            report["habit_aware"] = {
                "settings": {
                    "z_limit": OS_DOCTOR_HABIT_Z_LIMIT,
                    "min_samples": OS_DOCTOR_HABIT_MIN_SAMPLES,
                    "min_std": OS_DOCTOR_HABIT_MIN_STD,
                    "checks": OS_DOCTOR_HABIT_CHECKS,
                },
                "alerts": habit_alerts,
                "score": score_fault_windows(
                    windows,
                    [alert["timestamp"] for alert in habit_alerts],
                    clean_intervals,
                    grace_seconds=args.grace_seconds,
                ),
            }
            report["notes"][1] = (
                "No LLM calls were made; the main results measure the Isolation Forest "
                "detector only, habit_aware adds the habit-aware rules to it."
            )
        json_path, md_path = _write_reports(report, args.output_dir)
        overall = score["overall"]
        false_alarms = score["false_alarms"]
        print(
            f"[benchmark] detection rate: {overall['detection_rate'] * 100:.1f}% "
            f"({overall['detected']}/{overall['fault_runs']})"
        )
        print(
            f"[benchmark] false alarms: {false_alarms['false_alarms']} in "
            f"{false_alarms['clean_seconds']:.1f} s clean time "
            f"({false_alarms['false_alarms_per_hour']} per hour)"
        )
        if habit is not None:
            habit_score = report["habit_aware"]["score"]
            print(
                "[benchmark] habit-aware: detected "
                f"{habit_score['overall']['detected']}/{habit_score['overall']['fault_runs']}, "
                f"{habit_score['false_alarms']['false_alarms']} false alarms "
                f"({habit_score['false_alarms']['false_alarms_per_hour']} per hour)"
            )
        print(f"[benchmark] reports: {json_path} and {md_path}")
        return 0

    except _Interrupted:
        print("[benchmark] interrupted; cleaning up temporary files.", file=sys.stderr)
        return 130
    except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
        print(f"[benchmark] error: {exc}", file=sys.stderr)
        return 2
    finally:
        shutdown_event.set()
        for thread in threads:
            thread.join(timeout=7.0)
        if paths is not None:
            _remove_temp_paths(paths)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)
    stop_event = threading.Event()
    previous_handlers = {}

    def _handle_signal(signum, frame):
        stop_event.set()
        print("\n[benchmark] stop requested; cleaning up...", file=sys.stderr)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous_handlers[sig] = signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass
    try:
        return run_benchmark(args, stop_event)
    finally:
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    sys.exit(main())
