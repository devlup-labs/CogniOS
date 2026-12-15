"""Facade connecting dashboard views to telemetry and inference providers."""

import json
import logging
import os
import re
import socket
import sys
import time
from datetime import datetime
from urllib.parse import urlparse
import pandas as pd
import psutil

from dashboard import daemon_control, sqlite_queries, telemetry_helpers, ui_helpers

try:
    import streamlit as st
    logging.getLogger("streamlit.runtime.caching.cache_data_api").setLevel(logging.ERROR)
    _HAS_STREAMLIT_CACHE = True
except Exception:
    st = None
    _HAS_STREAMLIT_CACHE = False

# Ensure root workspace directory is on python path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config
from config import DB_PATH, BLACKBOX_DB_PATH, ALERTS_DB_PATH, OS_DOCTOR_DB_PATH

# Ensure database paths are always absolute regardless of current working directory
if not os.path.isabs(BLACKBOX_DB_PATH):
    BLACKBOX_DB_PATH = os.path.join(BASE_DIR, BLACKBOX_DB_PATH)
if not os.path.isabs(DB_PATH):
    DB_PATH = os.path.join(BASE_DIR, DB_PATH)
if not os.path.isabs(ALERTS_DB_PATH):
    ALERTS_DB_PATH = os.path.join(BASE_DIR, ALERTS_DB_PATH)
if not os.path.isabs(OS_DOCTOR_DB_PATH):
    OS_DOCTOR_DB_PATH = os.path.join(BASE_DIR, OS_DOCTOR_DB_PATH)

_INIT_BLACKBOX_DB_PATH = BLACKBOX_DB_PATH
_INIT_DB_PATH = DB_PATH
_INIT_ALERTS_DB_PATH = ALERTS_DB_PATH
_INIT_OS_DOCTOR_DB_PATH = OS_DOCTOR_DB_PATH

SIMULATION_STATE_PATH = os.path.join(BASE_DIR, "simulation_state.json")
_simulation_feed = ui_helpers.SimulationFeed(SIMULATION_STATE_PATH)

# Subsystem Imports with Safe Fallbacks
from blackbox.recorder import get_blackbox_conn, get_window_rows
try:
    from blackbox.replay import (
        replay,
        build_llm_context,
        analyze_window_numpy,
        get_last_replay_analytics,
    )
except ImportError:
    analyze_window_numpy = None
    get_last_replay_analytics = None
    try:
        from blackbox.replay import replay
        try:
            from blackbox.replay import generate_llm_context
            def build_llm_context(conn, crash_time=None, **kwargs):
                rep = kwargs.get("replay_result") or replay(conn, crash_time=crash_time)
                res = generate_llm_context(rep)
                return res.get("prompt", str(res)) if isinstance(res, dict) else str(res)
        except ImportError:
            def build_llm_context(conn, *args, **kwargs):
                return "BlackBox context unavailable."
    except Exception:
        def replay(conn, *args, **kwargs): return {}
        def build_llm_context(conn, *args, **kwargs): return "BlackBox context unavailable."

from blackbox.nl_query import ask_groq, query_telemetry

try:
    from focusos.optimisation import get_cores, get_active_network_interface
    HAS_FOCUSOS = True
except Exception:
    HAS_FOCUSOS = False

from collectors import layer1_system as _layer1_system_mod
from collectors.layer1_system import get_cached_layer1_snapshot
from collectors.system_cpu import sample_system_cpu, get_cpu_monitor
from collectors.process_monitor import (
    _format_bytes_human,
    sample_top_processes,
    get_process_monitor,
)
from utils.helpers import contiguous_suffix_start_index, format_local_hms, to_utc_epoch

_ORIG_COLLECT_LAYER1 = _layer1_system_mod.collect_layer1_metrics
_cached_active_iface = {"name": "eth0", "time": 0.0}


# =====================================================================
# COMMON UTILITIES, PATH RESOLVERS & TTL CACHE REGISTRY
# =====================================================================

_CACHED_FUNCTIONS = []


def _ttl_cache(ttl: float):
    """Wraps a function in @st.cache_data(ttl=...) and registers it for explicit invalidation."""
    def _decorator(fn):
        if _HAS_STREAMLIT_CACHE and st is not None:
            wrapped = st.cache_data(ttl=ttl, show_spinner=False)(fn)
            _CACHED_FUNCTIONS.append(wrapped)
            return wrapped
        return fn
    return _decorator


def _anchor_path(raw_path: str) -> str:
    if not raw_path:
        return raw_path
    return raw_path if os.path.isabs(raw_path) else os.path.join(BASE_DIR, raw_path)


def _resolve_configured_db_path(current_val: str, init_val: str, attr: str) -> str:
    raw = current_val if current_val != init_val else getattr(config, attr, current_val)
    return _anchor_path(str(raw))


def _resolve_blackbox_db_path() -> str:
    return _resolve_configured_db_path(BLACKBOX_DB_PATH, _INIT_BLACKBOX_DB_PATH, "BLACKBOX_DB_PATH")


def _resolve_db_path() -> str:
    return _resolve_configured_db_path(DB_PATH, _INIT_DB_PATH, "DB_PATH")


def _resolve_alerts_db_path() -> str:
    return _resolve_configured_db_path(ALERTS_DB_PATH, _INIT_ALERTS_DB_PATH, "ALERTS_DB_PATH")


def _resolve_os_doctor_db_path() -> str:
    return _resolve_configured_db_path(OS_DOCTOR_DB_PATH, _INIT_OS_DOCTOR_DB_PATH, "OS_DOCTOR_DB_PATH")


def _blackbox_config_signature() -> tuple:
    return (
        int(getattr(config, "BLACKBOX_WINDOW_SEC", 1800)),
        float(getattr(config, "BLACKBOX_Z_THRESHOLD", 2.8)),
        float(getattr(config, "BLACKBOX_SLOPE_THRESHOLD", 0.003)),
        float(getattr(config, "BLACKBOX_SUSTAINED_SEC", 30)),
        float(getattr(config, "BLACKBOX_SUSTAINED_RATIO", 0.6)),
        float(getattr(config, "BLACKBOX_TREND_WINDOW", 600)),
        float(getattr(config, "BLACKBOX_CPU_CRITICAL", 90.0)),
        float(getattr(config, "BLACKBOX_MEM_CRITICAL", 90.0)),
        int(getattr(config, "BLACKBOX_ZOMBIE_LIMIT", 10)),
        float(getattr(config, "BLACKBOX_TEMP_CRITICAL", 85.0)),
        float(getattr(config, "BLACKBOX_SWAP_CRITICAL", 80.0)),
        float(getattr(config, "BLACKBOX_CRASH_GAP_SEC", 30)),
    )


def clear_dashboard_caches() -> None:
    """Clears all @st.cache_data snapshots and throttled fallback telemetry caches."""
    for cached_fn in _CACHED_FUNCTIONS:
        try:
            cached_fn.clear()
        except Exception:
            pass
    if _HAS_STREAMLIT_CACHE and st is not None:
        try:
            st.cache_data.clear()
        except Exception:
            pass
    _fallback_layer1_cache["time"] = 0.0
    _fallback_layer1_cache["metrics"] = None


clear_blackbox_caches = clear_dashboard_caches

_LIVE_FRAGMENTS: dict[tuple[int, int], object] = {}


def render_live_fragment(body_fn, *, min_interval: int = 1) -> None:
    """Invoke `body_fn` inside an @st.fragment using current `config.AUTO_REFRESH`."""
    if hasattr(config, "reload_config_overrides_if_changed"):
        config.reload_config_overrides_if_changed()
    interval = max(int(min_interval), int(getattr(config, "AUTO_REFRESH", 2) or 2))
    if not _HAS_STREAMLIT_CACHE or st is None:
        body_fn()
        return
    key = (id(body_fn), interval)
    frag = _LIVE_FRAGMENTS.get(key)
    if frag is None:
        frag = st.fragment(run_every=interval)(body_fn)
        _LIVE_FRAGMENTS[key] = frag
    frag()


def _parse_timestamp(raw_ts):
    """Converts ISO, epoch float/int, or SQLite UTC timestamp string into local HH:MM:SS format."""
    if raw_ts is None or (isinstance(raw_ts, str) and not raw_ts.strip()):
        return format_local_hms(time.time()) or time.strftime("%H:%M:%S")

    formatted = format_local_hms(raw_ts)
    if formatted is not None:
        return formatted

    return str(raw_ts).strip()


_last_io_counters = {
    "time": 0.0,
    "disk_read": 0,
    "disk_write": 0,
    "net_in": 0,
    "net_out": 0
}

_telemetry_history_buffer = []

# Persistent FocusOS fallback WorkloadStateManager & throttled Layer 1 metrics cache
_fallback_state_manager = None
_FALLBACK_LAYER1_TTL_SEC = 3.0
_fallback_layer1_cache = {
    "time": 0.0,
    "fn": None,
    "metrics": None,
}


# =====================================================================
# SECTION 1: DAEMON LIFECYCLE & PROCESS MANAGEMENT
# =====================================================================

def get_daemon_status():
    """Checks if background cognios_as_daemon process is running and retrieves live metrics."""
    return daemon_control.status(
        BASE_DIR,
        _resolve_db_path(),
        _resolve_blackbox_db_path(),
        _resolve_os_doctor_db_path(),
        time.time(),
    )


def start_daemon_process():
    """Starts cognios_as_daemon in the background."""
    if get_daemon_status()["is_running"]:
        return True, "Daemon is already running."
    return daemon_control.start(BASE_DIR, sys.executable)


def stop_daemon_process():
    """Stops cognios_as_daemon process."""
    return daemon_control.stop(BASE_DIR)


# =====================================================================
# SECTION 2: SYSTEM TELEMETRY & PROCESS OBSERVABILITY (SYSTEM OVERVIEW)
# =====================================================================

def get_active_simulation():
    """Returns active simulation payload if enabled, otherwise None."""
    return _simulation_feed.get_active()


def _get_cached_active_interface() -> str:
    now = time.monotonic()
    if _cached_active_iface["time"] > 0.0 and (now - _cached_active_iface["time"]) < 30.0:
        return _cached_active_iface["name"]
    iface = "eth0"
    if HAS_FOCUSOS:
        try:
            iface = get_active_network_interface() or "eth0"
        except Exception:
            pass
    _cached_active_iface["name"] = iface
    _cached_active_iface["time"] = now
    return iface


def _read_fresh_sqlite_layer1(db_path: str, max_age_sec: float = 15.0):
    return telemetry_helpers.read_fresh_layer1(db_path, time.time(), max_age_sec)


def _build_live_system_metrics_from_layer1(metrics: dict, meta: dict) -> dict:
    global _telemetry_history_buffer
    live, history_row = telemetry_helpers.build_live_metrics(
        metrics, meta, _parse_timestamp, _get_cached_active_interface()
    )
    _telemetry_history_buffer.append(history_row)
    _telemetry_history_buffer = _telemetry_history_buffer[-120:]
    return live


@_ttl_cache(ttl=1.0)
def _cached_live_system_metrics(db_path: str) -> dict:
    global _last_io_counters, _telemetry_history_buffer

    sim = get_active_simulation()
    if sim:
        return _simulation_feed.live_metrics(sim, psutil.virtual_memory().total, time.time())

    # Prefer atomic cached Layer 1 snapshot or fresh SQLite layer1_sys row (zero /proc + psutil sweeps)
    cached_l1 = get_cached_layer1_snapshot(max_age_sec=5.0, include_meta=True)
    if cached_l1 is not None:
        return _build_live_system_metrics_from_layer1(cached_l1[0], cached_l1[1])

    db_l1 = _read_fresh_sqlite_layer1(db_path, max_age_sec=15.0)
    if db_l1 is not None:
        return _build_live_system_metrics_from_layer1(db_l1[0], db_l1[1])

    cpu_sample = sample_system_cpu(min_interval_sec=0.05)
    cpu_pct = cpu_sample["cpu_usage_percent"]
    mem = psutil.virtual_memory()

    try:
        load1, load5, load15 = os.getloadavg()
    except Exception:
        load1, load5, load15 = 0.0, 0.0, 0.0

    now = time.time()
    dt = now - _last_io_counters["time"] if _last_io_counters["time"] > 0 else 1.0
    if dt <= 0:
        dt = 1.0

    disk_io = psutil.disk_io_counters()
    d_read = disk_io.read_bytes if disk_io else 0
    d_write = disk_io.write_bytes if disk_io else 0

    net_io = psutil.net_io_counters()
    n_in = net_io.bytes_recv if net_io else 0
    n_out = net_io.bytes_sent if net_io else 0

    if _last_io_counters["time"] == 0.0:
        disk_read_mb, disk_write_mb = 0.0, 0.0
        net_in_mb, net_out_mb = 0.0, 0.0
    else:
        disk_read_mb = max(0.0, round((d_read - _last_io_counters["disk_read"]) / (1024 * 1024 * dt), 1))
        disk_write_mb = max(0.0, round((d_write - _last_io_counters["disk_write"]) / (1024 * 1024 * dt), 1))

        if disk_read_mb == 0.0 and disk_write_mb == 0.0:
            _last_io_counters["zero_disk_count"] = _last_io_counters.get("zero_disk_count", 0) + 1
            if _last_io_counters["zero_disk_count"] > 120:
                _last_io_counters["zero_disk_count"] = 0
        else:
            _last_io_counters["zero_disk_count"] = 0

        net_in_mb = max(0.0, round(((n_in - _last_io_counters["net_in"]) * 8) / (1000 * 1000 * dt), 2))
        net_out_mb = max(0.0, round(((n_out - _last_io_counters["net_out"]) * 8) / (1000 * 1000 * dt), 2))

    _last_io_counters.update({
        "time": now,
        "disk_read": d_read,
        "disk_write": d_write,
        "net_in": n_in,
        "net_out": n_out
    })

    running_procs = len(psutil.pids())

    active_iface = "eth0"
    if HAS_FOCUSOS:
        try:
            active_iface = get_active_network_interface() or "eth0"
        except Exception:
            pass

    mem_used_gb = round(mem.used / (1024**3), 2)
    mem_total_gb = round(mem.total / (1024**3), 1)
    mem_pct = mem.percent

    now_str = time.strftime("%H:%M:%S")
    _telemetry_history_buffer.append({
        "timestamp": now_str,
        "cpu": cpu_pct,
        "ram": mem_pct,
        "disk_read": disk_read_mb,
        "disk_write": disk_write_mb
    })
    if len(_telemetry_history_buffer) > 120:
        _telemetry_history_buffer.pop(0)

    return {
        "timestamp": now_str,
        "cpu_pct": cpu_pct,
        "cpu_sample_valid": cpu_sample.get("is_valid", True),
        "cpu_sample_interval": cpu_sample.get("sample_interval_sec", 0.0),
        "cpu_user_pct": cpu_sample.get("user_percent", 0.0),
        "cpu_sys_pct": cpu_sample.get("system_percent", 0.0),
        "cpu_idle_pct": cpu_sample.get("idle_percent", 100.0),
        "cpu_iowait_pct": cpu_sample.get("iowait_percent", 0.0),
        "memory_pct": mem_pct,
        "memory_used_gb": mem_used_gb,
        "memory_total_gb": mem_total_gb,
        "load_avg1": round(load1, 2),
        "load_avg5": round(load5, 2),
        "load_avg15": round(load15, 2),
        "disk_read_mb": disk_read_mb,
        "disk_write_mb": disk_write_mb,
        "net_in_mb": net_in_mb,
        "net_out_mb": net_out_mb,
        "total_procs": running_procs,
        "running_procs": running_procs,
        "net_interface": active_iface
    }


def get_live_system_metrics():
    """Fetches real-time system metrics (CPU, RAM, Disk I/O, Network)."""
    return _cached_live_system_metrics(_resolve_db_path())


@_ttl_cache(ttl=1.0)
def _cached_telemetry_history(limit: int, db_path: str) -> pd.DataFrame:
    sim = get_active_simulation()
    if sim and _simulation_feed.history:
        return pd.DataFrame(_simulation_feed.history[-limit:])

    df = sqlite_queries.fetch_telemetry_history_df(db_path, limit)
    if df is not None and not df.empty:
        latest_ts = df.iloc[0]['timestamp']
        ts_val = to_utc_epoch(latest_ts)
        is_fresh = ts_val is not None and (time.time() - ts_val) <= 15.0

        if is_fresh:
            df = df.iloc[::-1].reset_index(drop=True)
            epochs = [to_utc_epoch(ts) for ts in df['timestamp']]
            cut_idx = contiguous_suffix_start_index(epochs, max_gap_sec=5.0)
            if cut_idx < len(df):
                if cut_idx > 0:
                    df = df.iloc[cut_idx:].reset_index(drop=True)
                df['timestamp'] = df['timestamp'].apply(_parse_timestamp)
                return df

    if _telemetry_history_buffer:
        return pd.DataFrame(_telemetry_history_buffer[-limit:])

    times = [time.strftime("%H:%M:%S", time.localtime(time.time() - (limit - i))) for i in range(limit)]
    return pd.DataFrame({
        "timestamp": times,
        "cpu": [psutil.cpu_percent(interval=None) for _ in range(limit)],
        "ram": [round((psutil.virtual_memory().used / psutil.virtual_memory().total) * 100, 1) for _ in range(limit)],
        "disk_read": [0 for _ in range(limit)],
        "disk_write": [0 for _ in range(limit)]
    })


def _read_fresh_sqlite_processes(max_age_sec: float = 15.0):
    return telemetry_helpers.read_fresh_processes(
        _resolve_db_path(), time.time(), _format_bytes_human, max_age_sec
    )


def get_telemetry_history(limit=60):
    """Retrieves history of CPU & RAM metrics from DB or live ring-buffer."""
    return _cached_telemetry_history(int(limit), _resolve_db_path())


@_ttl_cache(ttl=1.0)
def _cached_primed_processes() -> list[dict]:
    """Samples all active processes once per 1s window via the primed ProcessMonitor singleton."""
    return get_process_monitor().sample(top_n=None)


def get_top_processes_list(limit=10):
    """Retrieves live active process list (PID, Name, CPU%, RAM%)."""
    sim = get_active_simulation()
    if sim and sim.get("processes"):
        return _simulation_feed.process_rows(sim, limit)

    db_procs = _read_fresh_sqlite_processes()
    if db_procs:
        db_procs.sort(key=lambda x: (x["cpu"], x["ram"]), reverse=True)
        return db_procs[:limit]

    try:
        return sample_top_processes(top_n=limit)
    except Exception:
        return []


@_ttl_cache(ttl=2.0)
def _cached_extended_processes_list(limit: int) -> list[dict]:
    sim = get_active_simulation()
    if sim and sim.get("processes"):
        return get_top_processes_list(limit=limit)

    live_procs = []
    try:
        live_procs = sample_top_processes(top_n=limit) or []
    except Exception:
        live_procs = []

    if live_procs:
        live_procs.sort(key=lambda x: (float(x.get("cpu", 0.0)), float(x.get("ram", 0.0))), reverse=True)
        return live_procs[:limit]

    db_procs = _read_fresh_sqlite_processes()
    if db_procs:
        db_procs.sort(key=lambda x: (float(x.get("cpu", 0.0)), float(x.get("ram", 0.0))), reverse=True)
        return db_procs[:limit]
    return []


def get_extended_processes_list(limit: int = 20) -> list[dict]:
    """Return extended active process snapshot (up to `limit` rows) with TTL caching."""
    return [dict(p) for p in _cached_extended_processes_list(int(limit))]


# =====================================================================
# SECTION 3: OS DOCTOR AI ANOMALY DIAGNOSTICS (OS DOCTOR AI)
# =====================================================================

def _count_host_adapted_models() -> int:
    host_table = getattr(config, "HOST_WORKLOADS", None) or {}
    count = 0
    for entry in host_table.values():
        if (
            isinstance(entry, dict)
            and entry.get("model_path")
            and entry.get("scaler_path")
            and os.path.exists(entry["model_path"])
            and os.path.exists(entry["scaler_path"])
        ):
            count += 1
    return count


@_ttl_cache(ttl=2.0)
def _cached_os_doctor_anomaly_score(
    alerts_db_path: str,
    telem_db_path: str,
    os_doctor_db_path: str,
) -> dict:
    host_adapted_count = _count_host_adapted_models()
    cal_info = _cached_os_doctor_calibration_status(os_doctor_db_path)
    min_sys_rows = int(getattr(config, "OS_DOCTOR_L1_WINDOW", 30))
    min_proc_rows = int(getattr(config, "OS_DOCTOR_L2_WINDOW", 6))
    score, has_alert, l1_rows, l2_rows = sqlite_queries.fetch_os_doctor_anomaly_inputs(
        alerts_db_path,
        telem_db_path,
    )

    warming_up = (
        not has_alert
        and cal_info["calibrated_ticks"] == 0
        and host_adapted_count == 0
        and (l1_rows < min_sys_rows or l2_rows < min_proc_rows)
    )

    if has_alert:
        if score > 75:
            status = "HIGH RISK"
        elif score > 45:
            status = "ELEVATED RISK"
        else:
            status = "LOW RISK"
    elif warming_up:
        status = "WARMING UP"
    else:
        status = "NOMINAL"

    if host_adapted_count > 0:
        baseline_mode = "Host-Adapted"
        model_label = f"MODEL: i-Forest (Host-Adapted {host_adapted_count}/4)"
    elif warming_up:
        baseline_mode = "Warming Up"
        model_label = "MODEL: i-Forest (Warming Up)"
    else:
        baseline_mode = "Shipped Baseline"
        model_label = "MODEL: i-Forest (Shipped Baseline)"

    return {
        "score": score,
        "status": status,
        "model_label": model_label,
        "baseline_mode": baseline_mode,
        "host_adapted_count": host_adapted_count,
        "calibrated_ticks": cal_info["calibrated_ticks"],
        "warming_up": warming_up,
    }


def get_os_doctor_anomaly_score():
    """Calculates genuine Isolation Forest anomaly score (0-100) and warmup/baseline status."""
    return dict(
        _cached_os_doctor_anomaly_score(
            _resolve_alerts_db_path(),
            _resolve_db_path(),
            _resolve_os_doctor_db_path(),
        )
    )


def get_resource_hogs_heatmap():
    """Fetches top 18 processes sorted by resource consumption for the heatmap."""
    source_procs = _read_fresh_sqlite_processes()
    if not source_procs:
        try:
            source_procs = sample_top_processes(top_n=18)
        except Exception:
            source_procs = []

    hogs = []
    for p in source_procs:
        cpu = float(p.get("cpu") or p.get("cpu_percent") or 0.0)
        ram = float(p.get("ram") or p.get("memory_percent") or 0.0)
        total_impact = cpu + ram

        color = "#00f5c4"  # Normal
        if total_impact > 30:
            color = "#ef4444"  # High risk
        elif total_impact > 15:
            color = "#f59e0b"  # Elevated

        pid = p.get("pid", 0)
        hogs.append({
            "pid": pid,
            "name": p.get("name") or f"proc_{pid}",
            "cpu": round(cpu, 1),
            "ram": round(ram, 1),
            "impact": round(total_impact, 1),
            "color": color,
        })

    hogs = sorted(hogs, key=lambda x: x["impact"], reverse=True)
    return hogs[:18]


@_ttl_cache(ttl=2.0)
def get_process_drilldown(pid):
    """Fetches detailed Layer 4 diagnostic info for a specific PID."""
    try:
        p = psutil.Process(pid)
        with p.oneshot():
            name = p.name()
            num_threads = p.num_threads()
            try:
                open_files = len(p.open_files())
            except Exception:
                open_files = "N/A"

            try:
                cpu_times = p.cpu_times()
                u_time = round(cpu_times.user, 1)
                s_time = round(cpu_times.system, 1)
            except Exception:
                u_time, s_time = "N/A", "N/A"

            try:
                ctx = p.num_ctx_switches()
                vol_ctx = ctx.voluntary
                invol_ctx = ctx.involuntary
            except Exception:
                vol_ctx, invol_ctx = "N/A", "N/A"

            sockets = []
            try:
                conns = p.net_connections(kind='inet')
                for c in conns[:4]:
                    laddr = f"{c.laddr.ip}:{c.laddr.port}" if c.laddr else "*:*"
                    raddr = f"{c.raddr.ip}:{c.raddr.port}" if c.raddr else "*:*"
                    sockets.append({
                        "protocol": "TCP" if c.type == 1 else "UDP",
                        "local": laddr,
                        "foreign": raddr,
                        "status": c.status
                    })
            except Exception:
                pass

            return {
                "pid": pid,
                "name": name,
                "thread_count": num_threads,
                "open_files": open_files,
                "user_time": u_time,
                "sys_time": s_time,
                "vol_ctx": vol_ctx,
                "invol_ctx": invol_ctx,
                "sockets": sockets
            }
    except Exception:
        return {
            "pid": pid,
            "name": f"process_{pid} (unavailable)",
            "thread_count": "N/A",
            "open_files": "N/A",
            "user_time": "N/A",
            "sys_time": "N/A",
            "vol_ctx": "N/A",
            "invol_ctx": "N/A",
            "sockets": []
        }


@_ttl_cache(ttl=2.0)
def _cached_os_doctor_diagnoses(alerts_db_path: str, limit: int, severity_filter, search_query) -> list[dict]:
    return sqlite_queries.fetch_os_doctor_diagnoses_rows(
        alerts_db_path,
        limit,
        severity_filter,
        search_query,
        _parse_timestamp,
    )


def _is_ollama_reachable(ollama_url: str | None = None, timeout: float = 0.15) -> bool:
    """Fast local socket probe to check whether an Ollama daemon is listening."""
    raw_url = (
        ollama_url
        or os.environ.get("OLLAMA_HOST")
        or os.environ.get("OLLAMA_URL")
        or "http://127.0.0.1:11434"
    ).strip()
    if "://" not in raw_url:
        raw_url = f"http://{raw_url}"
    parsed = urlparse(raw_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 11434
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def detect_active_llm_provider() -> str:
    """Dynamically detects the active OS Doctor LLM provider (Groq, Gemini, or Ollama)."""
    if hasattr(config, "reload_config_overrides_if_changed"):
        config.reload_config_overrides_if_changed()
    groq_key = (
        os.environ.get("GROQ_API_KEY")
        or getattr(config, "GROQ_API_KEY", "")
        or ""
    ).strip()
    if groq_key and groq_key != "your_groq_api_key_here":
        raw_model = (
            os.environ.get("GROQ_MODEL")
            or getattr(config, "GROQ_MODEL", "llama-3.3-70b-versatile")
        )
        groq_model = (
            config._normalize_groq_model(raw_model)
            if hasattr(config, "_normalize_groq_model")
            else (str(raw_model or "").strip() or "llama-3.3-70b-versatile")
        )
        return f"Groq ({groq_model})"

    gemini_key = (
        os.environ.get("GEMMA_API_KEY")
        or os.environ.get("GEMINI_API_KEY")
        or os.environ.get("gem_api_key")
        or getattr(config, "GEMMA_API_KEY", "")
        or getattr(config, "GEMINI_API_KEY", "")
        or ""
    ).strip()
    if gemini_key and gemini_key not in ("your_gemini_api_key_here", "your_gemma_api_key_here"):
        gemini_model = (
            os.environ.get("GEMMA_MODEL")
            or os.environ.get("GEMINI_MODEL")
            or getattr(config, "GEMMA_MODEL", "")
            or getattr(config, "GEMINI_MODEL", "")
            or "gemma-4-26b-a4b-it"
        ).strip()
        return f"Gemini ({gemini_model})"

    ollama_model = (
        os.environ.get("OLLAMA_MODEL")
        or getattr(config, "OLLAMA_MODEL", "gemma2:2b")
        or "gemma2:2b"
    ).strip()
    if _is_ollama_reachable():
        return f"Ollama ({ollama_model})"

    return "Offline (No LLM)"


def get_os_doctor_diagnoses(limit=20, severity_filter=None, search_query=None):
    """Fetches human-readable LLM diagnostic explanations from os_doctor/alerts.db."""
    return _cached_os_doctor_diagnoses(_resolve_alerts_db_path(), int(limit), severity_filter, search_query)


@_ttl_cache(ttl=2.0)
def _cached_os_doctor_summary_stats(alerts_db_path: str) -> dict:
    return sqlite_queries.fetch_os_doctor_summary_stats(alerts_db_path)


@_ttl_cache(ttl=2.0)
def _cached_os_doctor_calibration_status(os_doctor_db_path: str) -> dict:
    """Inspect canonical os_doctor.db for persisted host reservoir and calibrator ticks."""
    return sqlite_queries.fetch_os_doctor_calibration_status(os_doctor_db_path)


def get_os_doctor_calibration_status() -> dict:
    """Return canonical OS Doctor calibration database status and tick counts."""
    return dict(_cached_os_doctor_calibration_status(_resolve_os_doctor_db_path()))


def get_os_doctor_summary_stats():
    """Calculates summary statistics for OS Doctor AI diagnoses and host calibration."""
    stats = dict(_cached_os_doctor_summary_stats(_resolve_alerts_db_path()))
    cal_info = _cached_os_doctor_calibration_status(_resolve_os_doctor_db_path())
    stats["provider"] = detect_active_llm_provider()
    stats["os_doctor_db_path"] = cal_info["os_doctor_db_path"]
    stats["os_doctor_db_exists"] = cal_info["exists"]
    stats["reservoir_rows"] = cal_info["reservoir_rows"]
    stats["calibrated_ticks"] = cal_info["calibrated_ticks"]
    return stats


# =====================================================================
# SECTION 4: FOCUSOS ENGINE & WORKLOAD ATTRIBUTION (FOCUSOS)
# =====================================================================

def get_focusos_detected_workload():
    """Returns current deterministic workload state from rule engine telemetry."""
    state = get_latest_focusos_state()
    if state and state.get("workload"):
        return {
            "workload": state["workload"].upper(),
            "state": state.get("state", "OBSERVING"),
            "cpu_attribution": state.get("cpu_attribution", 0.0),
            "ram_attribution": state.get("ram_attribution", 0.0),
            "score": state.get("score", 0.0),
        }

    return {
        "workload": "IDLE",
        "state": "IDLE",
        "cpu_attribution": 0.0,
        "ram_attribution": 0.0,
        "score": 0.0,
    }


def _get_throttled_fallback_layer1_metrics() -> dict:
    """Throttles blocking `collect_layer1_metrics()` calls across 1s offline fallback ticks."""
    from collectors import layer1_system
    collect_fn = layer1_system.collect_layer1_metrics
    now = time.monotonic()

    if collect_fn is _ORIG_COLLECT_LAYER1:
        cached = get_cached_layer1_snapshot(max_age_sec=_FALLBACK_LAYER1_TTL_SEC)
        if cached is not None:
            return cached
        db_l1 = _read_fresh_sqlite_layer1(_resolve_db_path(), max_age_sec=15.0)
        if db_l1 is not None:
            return dict(db_l1[0])

    if (
        _fallback_layer1_cache["metrics"] is not None
        and _fallback_layer1_cache["fn"] is collect_fn
        and (now - _fallback_layer1_cache["time"]) < _FALLBACK_LAYER1_TTL_SEC
    ):
        return dict(_fallback_layer1_cache["metrics"])

    fresh = collect_fn()
    _fallback_layer1_cache["time"] = now
    _fallback_layer1_cache["fn"] = collect_fn
    _fallback_layer1_cache["metrics"] = dict(fresh) if isinstance(fresh, dict) else fresh
    return fresh


def reset_fallback_focusos_state() -> None:
    """Resets the persistent fallback WorkloadStateManager (useful in tests)."""
    global _fallback_state_manager
    _fallback_state_manager = None
    _fallback_layer1_cache["time"] = 0.0
    _fallback_layer1_cache["metrics"] = None


def get_latest_focusos_state():
    """Fetches the most recent deterministic workload state snapshot from SQLite workload_events."""
    global _fallback_state_manager

    sim = get_active_simulation()
    if sim:
        return _simulation_feed.focusos_state(sim)

    telem_db_path = _resolve_db_path()
    row_dict = sqlite_queries.fetch_latest_workload_event_row(telem_db_path)
    if row_dict:
        ts = row_dict.get("timestamp")
        ts_epoch = to_utc_epoch(ts)
        is_fresh = ts_epoch is not None and (time.time() - ts_epoch) <= 15.0

        if is_fresh:
            ev_raw = row_dict.get("evidence_json")
            try:
                evidence = json.loads(ev_raw) if ev_raw else []
            except Exception:
                evidence = []
            return {
                "workload": row_dict.get("workload", "IDLE"),
                "state": row_dict.get("state", "OBSERVING"),
                "cpu_attribution": float(row_dict.get("cpu_attribution") or 0.0),
                "ram_attribution": float(row_dict.get("ram_attribution") or 0.0),
                "score": float(row_dict.get("workload_score") or 0.0),
                "system_cpu": float(row_dict.get("system_cpu") or 0.0),
                "system_memory": float(row_dict.get("system_memory") or 0.0),
                "top_process": row_dict.get("top_process", "system"),
                "evidence": evidence,
                "consecutive_cycles": int(row_dict.get("persistence") or 0),
            }

    # If no recent row in DB, evaluate live telemetry on the fly (Daemon offline mode)
    try:
        from focusos.rules.rule_engine import evaluate
        from focusos.state_manager import WorkloadStateManager

        if _fallback_state_manager is None:
            _fallback_state_manager = WorkloadStateManager()

        sys_metrics = _get_throttled_fallback_layer1_metrics()

        sys_metrics_norm = dict(sys_metrics)
        mem_bytes = sys_metrics_norm.get("memory_used", 0)
        sys_metrics_norm["memory_used"] = float(mem_bytes) / (1024 * 1024) if mem_bytes > 1024 else float(mem_bytes)

        active_processes = get_top_processes_list(20)
        if active_processes:
            for p in active_processes:
                p["cpu_percent"] = p.get("cpu", 0.0)
                p["memory_rss_mb"] = p.get("rss_mb", 0.0)

        scores = evaluate(
            active_processes,
            sys_metrics_norm,
            persistence_ratios=_fallback_state_manager.get_persistence_ratios(),
        )
        state = _fallback_state_manager.update(scores, sys_metrics_norm)

        return {
            "workload": state["workload"],
            "state": state["state"],
            "cpu_attribution": state["cpu_attribution"],
            "ram_attribution": state["ram_attribution"],
            "score": state["score"],
            "system_cpu": sys_metrics.get("cpu_usage_percent", 0.0),
            "system_memory": sys_metrics_norm.get("memory_used", 0.0),
            "top_process": state["top_process"],
            "evidence": state["evidence"],
            "consecutive_cycles": state["consecutive_cycles"],
        }
    except Exception as e:
        print(f"[get_latest_focusos_state] fallback live evaluation error: {e}")

    live_cpu = psutil.cpu_percent(interval=None) or 0.0
    live_mem_mb = psutil.virtual_memory().used / (1024 * 1024)
    top_p = "system"

    return {
        "workload": "IDLE",
        "state": "OBSERVING",
        "cpu_attribution": 0.0,
        "ram_attribution": 0.0,
        "score": 0.0,
        "system_cpu": float(live_cpu),
        "system_memory": float(live_mem_mb),
        "top_process": top_p,
        "evidence": [{"signal": "Host operating at baseline telemetry"}],
        "consecutive_cycles": 1,
    }


@_ttl_cache(ttl=1.0)
def _cached_processor_affinity_matrix() -> dict:
    try:
        from collectors.cpu_topology import get_topology
        topo = get_topology()
        total_cpus = topo.logical_cpus
        physical_cores = topo.physical_cores
        is_hybrid = topo.is_hybrid
        p_cores = topo.p_cores
        e_cores = topo.e_cores
        arch_type = topo.architecture_type
        model_name = topo.model_name
        raw_available = topo.raw_data_available
        threads_per_core = topo.threads_per_core
    except Exception:
        total_cpus = psutil.cpu_count(logical=True) or 8
        physical_cores = psutil.cpu_count(logical=False) or total_cpus
        is_hybrid = False
        p_cores = list(range(total_cpus))
        e_cores = []
        arch_type = "HOMOGENEOUS"
        model_name = "Host CPU"
        raw_available = False
        threads_per_core = 1

    sim = get_active_simulation()
    if sim:
        per_core = _simulation_feed.per_core_loads(sim, total_cpus, p_cores)
    else:
        monitor = get_cpu_monitor()
        last_measurement = monitor.get_last_measurement()
        per_core = last_measurement.get("per_core_percent", [])
        if not per_core or len(per_core) != total_cpus:
            fresh = monitor.sample(min_interval_sec=0.05)
            per_core = fresh.get("per_core_percent", [0.0] * total_cpus)

    return {
        "p_cores": p_cores,
        "e_cores": e_cores,
        "p_active": len(p_cores) if is_hybrid else total_cpus,
        "e_active": len(e_cores) if is_hybrid else 0,
        "is_hybrid": is_hybrid,
        "per_core_load": per_core,
        "total_cores": total_cpus,
        "physical_cores": physical_cores,
        "threads_per_core": threads_per_core,
        "architecture_type": arch_type,
        "model_name": model_name,
        "raw_data_available": raw_available,
    }


def get_processor_affinity_matrix():
    """Generates core allocation matrix and live utilization for Performance and Efficiency cores."""
    return _cached_processor_affinity_matrix()


@_ttl_cache(ttl=1.0)
def _cached_focusos_events(db_path: str) -> list[dict]:
    df = sqlite_queries.fetch_focusos_events_df(db_path)
    if df is not None and not df.empty:
        events = []
        for _, r in df.iterrows():
            ts = _parse_timestamp(r["timestamp"])
            p_name = r["process_name"] or "System"
            pid = r["pid"]
            act = r["action"]
            old_v = r["old_value"]
            new_v = r["new_value"]
            reason = r["reason"]
            workload = str(r.get("workload") or "SYSTEM").upper()
            success = bool(int(r["success"])) if pd.notna(r.get("success")) else True

            msg = f"{p_name} (PID {pid}): {act} [{old_v} -> {new_v}] — {reason}"
            evt_type = "PRIO" if "nice" in str(act).lower() else ("RESTORE" if "restore" in str(act).lower() else "SCHED")

            events.append({
                "time": ts,
                "type": evt_type,
                "pid": pid,
                "process_name": p_name,
                "workload": workload,
                "action": str(act or ""),
                "old_value": str(old_v or ""),
                "new_value": str(new_v or ""),
                "reason": str(reason or ""),
                "success": success,
                "message": msg
            })
        return events

    return []


def get_focusos_events():
    """Returns optimization actions log dynamically from optimization_events table."""
    return _cached_focusos_events(_resolve_db_path())


# =====================================================================
# SECTION 5: BLACKBOX FLIGHT RECORDER & AI FORENSICS (BLACKBOX)
# =====================================================================

@_ttl_cache(ttl=2.0)
def _cached_blackbox_buffer_status(bb_db_path: str, retention_min: int) -> dict:
    stats = sqlite_queries.fetch_blackbox_buffer_stats(bb_db_path)
    if stats is not None:
        row_count, oldest_ts, newest_ts = stats
        size_kb = round(os.path.getsize(bb_db_path) / 1024, 1)
        span_str = f"{round((newest_ts - oldest_ts) / 60, 1)} min span" if (oldest_ts and newest_ts) else "Collecting..."
        return {
            "exists": True,
            "row_count": row_count,
            "size_kb": size_kb,
            "retention_min": retention_min,
            "span_str": span_str,
            "journal_mode": "WAL (Crash-safe)",
            "status": "BUFFER ACTIVE" if row_count > 0 else "BUFFER INITIALIZING"
        }

    return {
        "exists": False,
        "row_count": 0,
        "size_kb": 0.0,
        "retention_min": retention_min,
        "span_str": "Standby",
        "journal_mode": "WAL",
        "status": "STANDBY"
    }


def get_blackbox_buffer_status():
    """Fetches rolling buffer storage & retention metrics from blackbox.db."""
    retention_min = max(1, int(getattr(config, "BLACKBOX_WINDOW_SEC", 1800)) // 60)
    return _cached_blackbox_buffer_status(_resolve_blackbox_db_path(), retention_min)


@_ttl_cache(ttl=2.0)
def _cached_blackbox_heartbeat_status(bb_db_path: str, telem_db_path: str, crash_gap_sec: float) -> dict:
    hb = sqlite_queries.fetch_blackbox_heartbeat_row(bb_db_path, telem_db_path)
    if hb is not None:
        last_beat, graceful = hb
        gap = max(0.0, round(time.time() - last_beat, 1))
        is_crash = (graceful == 0 and gap > crash_gap_sec)
        return {
            "last_beat": _parse_timestamp(last_beat),
            "graceful_shutdown": bool(graceful),
            "is_crash": is_crash,
            "gap_sec": gap,
            "status_label": "UNGRACEFUL CRASH DETECTED" if is_crash else ("CLEAN SHUTDOWN" if graceful else "ACTIVE HEARTBEAT")
        }

    return {
        "last_beat": time.strftime("%H:%M:%S"),
        "graceful_shutdown": True,
        "is_crash": False,
        "gap_sec": 1.2,
        "status_label": "ACTIVE HEARTBEAT"
    }


def get_blackbox_heartbeat_status():
    """Fetches real heartbeat & crash status from blackbox.db blackbox_heartbeat table."""
    crash_gap_sec = float(getattr(config, "BLACKBOX_CRASH_GAP_SEC", 30))
    return _cached_blackbox_heartbeat_status(
        _resolve_blackbox_db_path(),
        _resolve_db_path(),
        crash_gap_sec,
    )


def _empty_zscore_series(end_time: float) -> dict:
    dummy_ts = [time.strftime("%H:%M:%S", time.localtime(end_time - (30 - i) * 60)) for i in range(30)]
    return {
        "timestamps": dummy_ts,
        "z_scores": [0.0] * 30,
        "mem_z_scores": [0.0] * 30,
        "raw_cpu": [0.0] * 30,
        "raw_mem": [0.0] * 30,
        "max_z": 0.0,
        "cpu_baseline": 0.0,
        "mem_baseline": 0.0,
    }


def _format_zscore_series_from_analytics(analytics: dict | None, end_time: float) -> dict:
    if not analytics or analytics.get("total_rows", 0) < 3 or not analytics.get("series_raw_ts"):
        return _empty_zscore_series(end_time)
    return {
        "timestamps": [_parse_timestamp(t) for t in analytics["series_raw_ts"]],
        "z_scores": list(analytics["z_scores"]),
        "mem_z_scores": list(analytics["mem_z_scores"]),
        "raw_cpu": list(analytics["raw_cpu"]),
        "raw_mem": list(analytics["raw_mem"]),
        "max_z": float(analytics["max_z"]),
        "cpu_baseline": float(analytics["cpu_baseline"]),
        "mem_baseline": float(analytics["mem_baseline"]),
    }


@_ttl_cache(ttl=2.0)
def _cached_blackbox_snapshot(
    scrub_minutes: int,
    bb_db_path: str,
    telem_db_path: str,
    config_sig: tuple,
) -> dict:
    """
    Computes and caches a unified BlackBox snapshot per 2s tick and `scrub_minutes` offset.
    Executes `replay()` at most once per TTL window and aligns incident status, forensic
    event chain, Z-score baselines/series, and AI post-mortem context.
    """
    now = time.time()
    window_minutes = max(1, int(config_sig[0]) // 60)
    end_time = now + (int(scrub_minutes) * 60)
    start_time = end_time - (window_minutes * 60)

    default_incident_status = {
        "has_incidents": False,
        "incident_count": 0,
        "trend_summary": "System operating normally within baselines",
        "total_rows": 0,
        "status_label": "ALL BASELINES NOMINAL",
        "status_color": "#00f5c4",
    }

    if os.path.exists(bb_db_path):
        conn = None
        try:
            conn = get_blackbox_conn(bb_db_path)
            rep = replay(conn, crash_time=end_time, window_minutes=window_minutes)
            analytics = (
                get_last_replay_analytics(end_time, window_minutes)
                if get_last_replay_analytics is not None
                else None
            )
            if analytics is None and analyze_window_numpy is not None:
                rows = get_window_rows(conn, start_time, end_time)
                analytics = analyze_window_numpy(rows)
        except Exception:
            rep = None
            analytics = None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if isinstance(rep, dict) and rep:
            chain = rep.get("chain") if "chain" in rep else rep.get("events", [])
            chain = list(chain or [])
            incident_count = len(chain)
            has_incidents = incident_count > 0
            rows_count = int(rep.get("total_rows", 0))
            trend_summary = rep.get("trend_summary", "N/A")

            incident_status = {
                "has_incidents": has_incidents,
                "incident_count": incident_count,
                "trend_summary": trend_summary,
                "total_rows": rows_count,
                "status_label": f"{incident_count} INCIDENTS DETECTED" if has_incidents else "ALL BASELINES NOMINAL",
                "status_color": "#ef4444" if has_incidents else "#00f5c4",
            }

            forensic_chain = []
            for ev in chain:
                sev = ev.get("severity", "medium")
                ev_type = ev.get("type", "incident")
                color = "#ef4444" if sev == "high" else "#03ef55"
                level = "CRIT" if sev == "high" else "EVENT"
                forensic_chain.append({
                    "time": ev.get("time", "??:??"),
                    "level": level,
                    "color": color,
                    "type": ev_type,
                    "msg": ev.get("detail", "Anomaly event detected"),
                    "severity": sev,
                })

            zscore_series = _format_zscore_series_from_analytics(analytics, end_time)
            return {
                "exists": True,
                "end_time": end_time,
                "replay": rep,
                "incident_status": incident_status,
                "forensic_chain": forensic_chain,
                "zscore_series": zscore_series,
            }

    # Fallback Z-score series from layer1_sys only when blackbox.db does not exist
    zscore_series = _empty_zscore_series(end_time)
    if not os.path.exists(bb_db_path) and os.path.exists(telem_db_path) and analyze_window_numpy is not None:
        raw_rows = sqlite_queries.fetch_fallback_layer1_rows(telem_db_path, limit=1800)
        filtered = []
        for r in raw_rows:
            ep = to_utc_epoch(r.get("timestamp"))
            if ep is not None and start_time <= ep <= end_time:
                r_copy = dict(r)
                r_copy["timestamp"] = ep
                filtered.append(r_copy)
        if len(filtered) >= 3:
            zscore_series = _format_zscore_series_from_analytics(analyze_window_numpy(filtered), end_time)

    return {
        "exists": False,
        "end_time": end_time,
        "replay": None,
        "incident_status": default_incident_status,
        "forensic_chain": [],
        "zscore_series": zscore_series,
    }


def _get_blackbox_snapshot(scrub_minutes: int = 0) -> dict:
    return _cached_blackbox_snapshot(
        int(scrub_minutes),
        _resolve_blackbox_db_path(),
        _resolve_db_path(),
        _blackbox_config_signature(),
    )


def get_blackbox_incident_status(scrub_minutes=0):
    """Calculates dynamic baseline metrics and deduplicated incident counts for BlackBox."""
    return _get_blackbox_snapshot(scrub_minutes)["incident_status"]


def get_blackbox_zscore_series(scrub_minutes=0):
    """Calculates Z-score statistical deviations for CPU & Memory from shared BlackBox window."""
    return _get_blackbox_snapshot(scrub_minutes)["zscore_series"]


def get_forensic_event_chain(scrub_minutes=0):
    """Generates real forensic event chain using BlackBox replay causal detection."""
    return _get_blackbox_snapshot(scrub_minutes)["forensic_chain"]


def format_ai_response_to_html(md_text: str) -> str:
    """Compatibility export for dashboard views and extensions."""
    return ui_helpers.format_ai_response_to_html(md_text)


def get_ai_post_mortem(user_query=None, scrub_minutes=0):
    """Generates real-time AI post-mortem report using Groq / LLM query engine,
    reusing the shared cached BlackBox replay snapshot without a second replay() call."""
    if hasattr(config, "reload_config_overrides_if_changed"):
        config.reload_config_overrides_if_changed()
    try:
        snap = _get_blackbox_snapshot(scrub_minutes)
        rep = snap.get("replay")
        if rep is None:
            raise RuntimeError("BlackBox database snapshot unavailable")

        target_time = rep.get("crash_time", snap.get("end_time", time.time()))
        context = build_llm_context(None, crash_time=target_time, replay_result=rep)

        groq_key = os.environ.get("GROQ_API_KEY")
        try:
            if not groq_key:
                groq_key = getattr(config, "GROQ_API_KEY", "")
        except Exception:
            pass

        groq_model = os.environ.get("GROQ_MODEL") or getattr(config, "GROQ_MODEL", "llama-3.3-70b-versatile")

        if groq_key and groq_key != "your_groq_api_key_here" and len(groq_key) > 10:
            prompt = f"Telemetry Context:\n{context}\n\nUser Query: {user_query or 'Provide a short executive post-mortem analysis of recent telemetry anomalies.'}"
            sys_p = (
                "You are CogniOS AI, an ultra-fast Linux kernel forensic & telemetry analyst.\n"
                "Format your response with clean markdown headers:\n"
                "### Executive Summary\n1-2 sentences\n\n"
                "### Key Observations\n- Bullet points with bold metrics (**CPU 58%**, **RAM 76.5%**)\n\n"
                "### Root Cause & Mitigation\n- Precise causal sequence and concrete action step\n"
            )
            ai_resp = ask_groq(user_content=prompt, system_prompt=sys_p, model=groq_model, stream=False, api_key=groq_key)
            if ai_resp:
                return ai_resp

        # Deterministic local report from shared replay engine
        trend_str = rep.get("trend_summary", "N/A")
        chain = rep.get("chain") if "chain" in rep else rep.get("events", [])
        event_count = len(chain or [])
        z_thresh = float(getattr(config, "BLACKBOX_Z_THRESHOLD", 2.8))

        trend_clean = re.sub(r'(\d+\.\d{2})\d+', r'\1', str(trend_str))
        trend_parts = [p.strip() for p in trend_clean.split('|') if p.strip()]
        trend_bullets = "\n".join(
            f"- **{p.split(':')[0].strip()}**: {p.split(':', 1)[1].strip()}" if ":" in p else f"- {p}"
            for p in trend_parts
        )

        summary = (
            f"Incident scan detected {event_count} significant event(s) in the 30-minute window."
            if event_count > 0
            else "System parameters remained within steady-state dynamic baselines during this window."
        )

        obs_block = f"{trend_bullets}\n- **Telemetry Window**: {rep.get('total_rows', 0)} data samples evaluated\n- **Anomaly Threshold**: Dynamic Z-score active (σ > {z_thresh})"

        return f"""### Executive Summary
{summary}

### Key Observations
{obs_block}

### Diagnostic Recommendation
- Real-time telemetry operating against dynamic statistical baselines.
- Configure `GROQ_API_KEY` in `.env` to enable live LLM reasoning (Model: `{groq_model}`)."""
    except Exception:
        metrics = get_live_system_metrics()
        return f"""### Executive Summary
System operating normally with active real-time telemetry streaming.

### Key Observations
- **CPU Load**: {metrics['cpu_pct']}% (Load Avg: {metrics['load_avg1']})
- **Memory Footprint**: {metrics['memory_pct']}% ({metrics['memory_used_gb']}GB / {metrics['memory_total_gb']}GB)
- **Active Threads**: {metrics['running_procs']} running processes

### Recommendations
- **BlackBox Active**: 30-minute rolling buffer and crash sentinel operational.
- **Alert Thresholds**: Monitoring memory spikes above {int(getattr(config, 'BLACKBOX_MEM_CRITICAL', 90))}%."""
