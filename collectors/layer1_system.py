import enum
import glob
import logging
import psutil
import threading
import time
from datetime import datetime,timezone
import sys
import os
#adding path to locate the utils
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import utils
from utils.helpers import format_utc_iso, rate_mb_s
from collectors.system_cpu import sample_system_cpu
from collectors.process_monitor import get_process_publisher
from focusos.kernel import get_rust_kernel, require_rust_kernel

try:
    _CLK_TCK = float(os.sysconf("SC_CLK_TCK"))
except (AttributeError, ValueError, OSError):
    _CLK_TCK = 100.0

try:
    _PAGE_SIZE = max(1, int(os.sysconf("SC_PAGE_SIZE")))
except (AttributeError, ValueError, OSError):
    _PAGE_SIZE = 4096

# ---------------------------------------------------------------------------
# CogniOS internal self-telemetry noise suppression
# Exclude the background daemon and dashboard runner so internal scripts
# do not inflate CPU readings. Real user browsers (Chrome/Chromium/Firefox)
# and development tools are preserved.
# ---------------------------------------------------------------------------
_EXCLUDE_EXACT_NAMES: frozenset = frozenset({
    "chrome_crashpad_handler", "nacl_helper",
    "chrome_sandbox",
})
_EXCLUDE_SUBSTRINGS: tuple = (
    "cognios",          # any cognios_as_daemon / cognios_* variant
    "streamlit",        # dashboard runner itself
)


def _is_excluded_process(name: str) -> bool:
    """Return True if this process should be silently dropped from telemetry."""
    n = (name or "").lower()
    if n in _EXCLUDE_EXACT_NAMES:
        return True
    return any(sub in n for sub in _EXCLUDE_SUBSTRINGS)

logger = logging.getLogger(__name__)

_SNAPSHOT_LOCK = threading.Lock()
_LATEST_SNAPSHOT = None  # tuple[float, dict, dict] | None


def _count_proc_net_sockets(path):
    """Counts active socket entries in a /proc/net/{tcp,tcp6,udp,udp6} table (excluding header)."""
    try:
        with open(path, "rb") as f:
            non_empty = sum(1 for line in f if line.strip())
            return max(0, non_empty - 1)
    except OSError:
        return None


def _read_udp_tcp_ratio(proc_net_dir="/proc/net"):
    """Computes UDP/TCP socket ratio directly from /proc/net/{tcp,tcp6,udp,udp6} line counts."""
    tcp_counts = [
        _count_proc_net_sockets(os.path.join(proc_net_dir, proto))
        for proto in ("tcp", "tcp6")
    ]
    udp_counts = [
        _count_proc_net_sockets(os.path.join(proc_net_dir, proto))
        for proto in ("udp", "udp6")
    ]
    if any(c is not None for c in tcp_counts + udp_counts):
        tcp_count = sum(c for c in tcp_counts if c is not None)
        udp_count = sum(c for c in udp_counts if c is not None)
        return float(round(udp_count / max(1, tcp_count), 4))

    # Fallback for non-Linux platforms without /proc/net
    import socket
    try:
        conns = psutil.net_connections(kind="inet")
        tcp_count = sum(1 for c in conns if c.type == socket.SOCK_STREAM)
        udp_count = sum(1 for c in conns if c.type == socket.SOCK_DGRAM)
        return float(round(udp_count / max(1, tcp_count), 4))
    except (psutil.AccessDenied, PermissionError, OSError):
        return 0.10


def _copy_layer1_metrics(metrics: dict) -> dict:
    snap = dict(metrics)
    if isinstance(snap.get("per_core_percent"), list):
        snap["per_core_percent"] = list(snap["per_core_percent"])
    if isinstance(snap.get("process_data"), list):
        snap["process_data"] = list(snap["process_data"])
    if isinstance(snap.get("num_threads"), list):
        snap["num_threads"] = list(snap["num_threads"])
    return snap


def publish_layer1_snapshot(metrics: dict, *, meta: dict | None = None, captured_mono: float | None = None) -> None:
    """Atomically publishes the latest Layer 1 metrics snapshot for lock-free/O(1) consumers."""
    global _LATEST_SNAPSHOT
    ts_mono = time.monotonic() if captured_mono is None else float(captured_mono)
    stored = (_copy_layer1_metrics(metrics), dict(meta) if meta else {})
    with _SNAPSHOT_LOCK:
        _LATEST_SNAPSHOT = (ts_mono, stored[0], stored[1])


def get_cached_layer1_snapshot(max_age_sec: float | None = 5.0, *, include_meta: bool = False):
    """Returns a copy of the latest atomically published Layer 1 snapshot if fresh, else None."""
    with _SNAPSHOT_LOCK:
        entry = _LATEST_SNAPSHOT
    if entry is None:
        return None
    ts_mono, metrics, meta = entry
    if max_age_sec is not None and (time.monotonic() - ts_mono) > max_age_sec:
        return None
    metrics_copy = _copy_layer1_metrics(metrics)
    if include_meta:
        return metrics_copy, dict(meta)
    return metrics_copy


def clear_layer1_snapshot_cache() -> None:
    """Clears the atomic Layer 1 snapshot cache and resets Rust delta state (useful in tests)."""
    global _LATEST_SNAPSHOT
    with _SNAPSHOT_LOCK:
        _LATEST_SNAPSHOT = None
    kernel = get_rust_kernel()
    if kernel is not None and hasattr(kernel, "reset_linux_layer1_state_rs"):
        try:
            kernel.reset_linux_layer1_state_rs()
        except Exception:
            pass


def _extract_process_snapshot_fields(snap):
    if snap is not None:
        return (
            list(snap.get("process_data") or []),
            list(snap.get("num_threads") or []),
            dict(snap.get("invol_by_pid") or {}),
            int(snap.get("total_processes") or 0),
            int(snap.get("running_processes") or 0),
            int(snap.get("sleeping_processes") or 0),
            int(snap.get("zombie_processes") or 0),
            int(snap.get("uninterruptible_d_state_count") or 0),
        )
    return [], [], {}, 0, 0, 0, 0, 0


def _read_non_proc_sensors():
    try:
        disk_usage = psutil.disk_usage('/').percent
    except Exception:
        disk_usage = None

    temp_avg, temp_max = None, None
    try:
        temps = psutil.sensors_temperatures()
        all_temps = [t.current for sensors in temps.values() for t in sensors]
        if all_temps:
            temp_avg = sum(all_temps) / len(all_temps)
            temp_max = max(all_temps)
    except Exception:
        pass

    battery_percent = None
    try:
        battery = psutil.sensors_battery()
        if battery:
            battery_percent = battery.percent
    except Exception:
        pass

    return disk_usage, temp_avg, temp_max, battery_percent


def _collect_layer1_rust(snap):
    kernel = require_rust_kernel()
    (
        process_data,
        num_threads,
        invol_by_pid,
        total_processes,
        running_processes,
        sleeping_processes,
        zombie_processes,
        uninterruptible_d_state_count,
    ) = _extract_process_snapshot_fields(snap)

    invol_list = [
        (int(k[0]), float(k[1]), int(v))
        for k, v in invol_by_pid.items()
        if isinstance(k, tuple) and len(k) == 2
    ]

    rs = kernel.sample_linux_layer1_rs(
        invol_by_pid=invol_list,
        prime_interval_sec=0.05,
        cores=os.cpu_count() or 1,
        clk_tck=_CLK_TCK,
        swap_page_bytes=_PAGE_SIZE,
    )
    timestamp = format_utc_iso(datetime.now(timezone.utc))
    disk_usage, temp_avg, temp_max, battery_percent = _read_non_proc_sensors()

    udp_tcp_ratio = rs.get("udp_tcp_ratio")
    if udp_tcp_ratio is None:
        udp_tcp_ratio = _read_udp_tcp_ratio()

    net_bytes_sent = rs.get("net_bytes_sent")
    net_bytes_received = rs.get("net_bytes_received")
    net_packets_sent = rs.get("net_packets_sent")
    net_packets_received = rs.get("net_packets_received")
    net_errs = rs.get("net_errs")
    net_drops = rs.get("net_drops")

    result = {
        "timestamp": timestamp,
        "cpu_usage_percent": rs["cpu_usage_percent"],
        "cpu_sample_valid": rs["cpu_sample_valid"],
        "cpu_sample_interval": rs["cpu_sample_interval"],
        "per_core_percent": rs["per_core_percent"],
        "cpu_current_freq": rs.get("cpu_current_freq"),
        "cpu_user_time": rs.get("cpu_user_time"),
        "cpu_system_time": rs.get("cpu_system_time"),
        "cpu_idle_time": rs.get("cpu_idle_time"),
        "cpu_iowait_time": rs.get("cpu_iowait_time"),
        "cpu_busy_time": rs.get("cpu_busy_time"),
        "cpu_ctx_switches": rs.get("cpu_ctx_switches"),

        "memory_percent": rs.get("memory_percent"),
        "memory_used": rs.get("memory_used"),
        "memory_available": rs.get("memory_available"),
        "memory_cached": rs.get("memory_cached"),
        "memory_buffers": rs.get("memory_buffers"),
        "swap_percent": rs.get("swap_percent"),
        "swap_sin": rs.get("swap_sin") if rs.get("swap_sin") is not None else 0,
        "swap_sout": rs.get("swap_sout") if rs.get("swap_sout") is not None else 0,

        "disk_usage_percent": disk_usage,
        "disk_read": rs.get("disk_read"),
        "disk_write": rs.get("disk_write"),
        "disk_read_time": rs.get("disk_read_time"),
        "disk_write_time": rs.get("disk_write_time"),

        "net_rate_mb_s": rs.get("net_rate_mb_s"),
        "net_bytes_sent": net_bytes_sent if net_bytes_sent is not None else 0,
        "net_bytes_received": net_bytes_received if net_bytes_received is not None else 0,
        "net_packets_sent": net_packets_sent if net_packets_sent is not None else 0,
        "net_packets_received": net_packets_received if net_packets_received is not None else 0,
        "net_errs": net_errs if net_errs is not None else 0,
        "net_drops": net_drops if net_drops is not None else 0,

        "load_avg1": rs.get("load_avg1"),
        "load_avg5": rs.get("load_avg5"),
        "load_avg15": rs.get("load_avg15"),
        "total_processes": total_processes,
        "running_processes": running_processes,
        "sleeping_processes": sleeping_processes,
        "zombie_processes": zombie_processes,
        "avg_temp": temp_avg,
        "max_temp": temp_max,
        "battery_percent": battery_percent,
        "process_data": process_data,
        "num_threads": num_threads,

        # OS Doctor inputs. Keys match db.LAYER1_NEW_COLUMNS exactly.
        "nr_running_per_core": rs.get("nr_running_per_core"),
        "involuntary_context_switch_rate": rs.get("involuntary_context_switch_rate"),
        "uninterruptible_d_state_count": uninterruptible_d_state_count,
        "cpu_iowait_percent": rs.get("cpu_iowait_percent"),
        "cpu_psi_some_avg10": rs.get("cpu_psi_some_avg10"),
        "memory_psi_some_avg10": rs.get("memory_psi_some_avg10"),
        "memory_psi_full_avg10": rs.get("memory_psi_full_avg10"),
        "io_psi_some_avg10": rs.get("io_psi_some_avg10"),
        "io_psi_full_avg10": rs.get("io_psi_full_avg10"),
        "direct_reclaim_rate": rs.get("direct_reclaim_rate"),
        "major_page_fault_rate": rs.get("major_page_fault_rate"),
        "swap_out_rate": rs.get("swap_out_rate"),
        "io_latency": rs.get("io_latency"),
        "system_open_fds": rs.get("system_open_fds"),
        "thermal_throttling_events": rs.get("thermal_throttling_events"),
        "tcp_retrans_rate": rs.get("tcp_retrans_rate"),
        "udp_tcp_ratio": udp_tcp_ratio,
    }
    meta = {
        "memory_total": rs.get("memory_total"),
        "user_percent": rs.get("user_percent", 0.0),
        "system_percent": rs.get("system_percent", 0.0),
        "idle_percent": rs.get("idle_percent", 100.0),
        "net_in_mbps": rs.get("net_in_mbps"),
        "net_out_mbps": rs.get("net_out_mbps"),
        "seq": rs.get("seq"),
    }
    publish_layer1_snapshot(result, meta=meta)
    return result


# collects metriics 
def _collect_layer1_unlocked(process_snapshot=None):
    snap = process_snapshot
    if snap is None:
        publisher = get_process_publisher()
        if publisher.is_running():
            snap = publisher.get_latest_snapshot(max_age_sec=5.0)
        if snap is None:
            try:
                snap = publisher.tick(collect_layer1_status=True)
            except Exception:
                snap = None

    return _collect_layer1_rust(snap)


def collect_layer1_metrics(process_snapshot=None):
    return _collect_layer1_unlocked(process_snapshot=process_snapshot)


if __name__ == "__main__":
    import json
    from db import create_connection, write_layer1, LAYER1_NEW_COLUMNS
    from config import DB_PATH

    metrics = collect_layer1_metrics()
    print("Gathered metrics:")
    print(json.dumps(metrics, indent=4))

    print("\nSaving metrics to database...")
    try:
        conn = create_connection(DB_PATH)
        write_layer1(
            conn, 
            metrics['timestamp'], 
            metrics['cpu_usage_percent'], 
            metrics['cpu_current_freq'], 
            metrics['cpu_user_time'], 
            metrics['cpu_system_time'], 
            metrics['cpu_idle_time'], 
            metrics['cpu_iowait_time'], 
            metrics['cpu_busy_time'], 
            metrics['cpu_ctx_switches'], 
            metrics['memory_percent'], 
            metrics['memory_used'], 
            metrics['memory_available'], 
            metrics['memory_cached'], 
            metrics['memory_buffers'], 
            metrics['swap_percent'], 
            metrics['swap_sin'], 
            metrics['swap_sout'], 
            metrics['disk_usage_percent'], 
            metrics['disk_read'], 
            metrics['disk_write'], 
            metrics['disk_read_time'], 
            metrics['disk_write_time'], 
            metrics['load_avg1'], 
            metrics['load_avg5'], 
            metrics['load_avg15'], 
            metrics['total_processes'], 
            metrics['running_processes'], 
            metrics['sleeping_processes'], 
            metrics['zombie_processes'], 
            metrics['avg_temp'], 
            metrics['max_temp'], 
            metrics['battery_percent'],
            metrics['net_rate_mb_s'],
            metrics['net_bytes_sent'],
            metrics['net_bytes_received'],
            metrics['net_packets_sent'],
            metrics['net_packets_received'],
            metrics['net_errs'],
            metrics['net_drops'],
            json.dumps(metrics['process_data']),
            sum(metrics["num_threads"]),   # was json.dumps(list) -> text in an INTEGER column
            **{col: metrics.get(col) for col in list(LAYER1_NEW_COLUMNS) + ["udp_tcp_ratio"]}
        )
        print(f"Successfully saved Layer 1 metrics to database table 'layer1_sys' in {DB_PATH}!")
    except Exception as e:
        print(f"Error saving to database: {e}")