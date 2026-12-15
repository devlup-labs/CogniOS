"""Unified vectorized NumPy replay, baseline Z-score analysis, and event building for BlackBox."""
import threading
import time
from datetime import datetime
import numpy as np
import config
from blackbox.recorder import get_window_rows
from focusos.kernel import require_rust_kernel

CPU_STD_FLOOR = 0.5
DISK_STD_FLOOR = 0.5
MEM_STD_FLOOR = 0.2
SWAP_STD_FLOOR = 0.2

WARMUP_MIN_SAMPLES = 120

_replay_tls = threading.local()


def _array_trend(raw_arr) -> str:
    arr = np.asarray(raw_arr, dtype=np.float64)
    valid = arr[~np.isnan(arr)]
    if valid.size < 2:
        return "N/A"
    start, end = float(valid[0]), float(valid[-1])
    direction = "↑" if end > start + 2 else "↓" if end < start - 2 else "→ stable"
    return f"{start:.1f}% → {end:.1f}% ({direction})"


def analyze_window_numpy(rows: list[dict], series_limit: int = 60) -> dict:
    """
    Unified vectorized NumPy analysis computing baselines, floored standard deviations,
    Z-score series, sustained anomaly events, deduplicated causal chain, and trend summary.
    """
    n = len(rows)
    if n == 0:
        return {
            "total_rows": 0,
            "cpu_baseline": 0.0,
            "cpu_std": CPU_STD_FLOOR,
            "mem_baseline": 0.0,
            "mem_std": MEM_STD_FLOOR,
            "disk_baseline": 0.0,
            "disk_std": DISK_STD_FLOOR,
            "swap_baseline": 0.0,
            "swap_std": SWAP_STD_FLOOR,
            "series_raw_ts": [],
            "raw_cpu": [],
            "raw_mem": [],
            "z_scores": [],
            "mem_z_scores": [],
            "max_z": 0.0,
            "events": [],
            "chain": [],
            "timeline_text": _format_chain([]),
            "trend_summary": "No data.",
        }

    z_threshold = float(getattr(config, "BLACKBOX_Z_THRESHOLD", 2.8))
    slope_threshold = float(getattr(config, "BLACKBOX_SLOPE_THRESHOLD", 0.003))
    sustained_sec = float(getattr(config, "BLACKBOX_SUSTAINED_SEC", 30))
    sustained_ratio = float(getattr(config, "BLACKBOX_SUSTAINED_RATIO", 0.6))
    trend_window = float(getattr(config, "BLACKBOX_TREND_WINDOW", 600))
    cpu_critical = float(getattr(config, "BLACKBOX_CPU_CRITICAL", 90.0))
    mem_critical = float(getattr(config, "BLACKBOX_MEM_CRITICAL", 90.0))
    zombie_limit = int(getattr(config, "BLACKBOX_ZOMBIE_LIMIT", 10))
    temp_critical = float(getattr(config, "BLACKBOX_TEMP_CRITICAL", 85.0))
    swap_critical = float(getattr(config, "BLACKBOX_SWAP_CRITICAL", 80.0))

    time_str_cache: dict[int, str] = {}

    def _fmt_time(idx: int) -> tuple[float, str]:
        t_raw = rows[idx].get("timestamp", 0) or 0
        if idx not in time_str_cache:
            time_str_cache[idx] = (
                datetime.fromtimestamp(float(t_raw)).strftime("%H:%M:%S")
                if t_raw
                else "??:??"
            )
        return float(t_raw) if t_raw else 0.0, time_str_cache[idx]

    rk = require_rust_kernel()
    # Transpose once in C via float64 array (coerces None -> NaN without 14,400 NumPy __setitem__ calls)
    row_tuples = [
        (
            r.get("timestamp"),
            r.get("cpu_usage_percent"),
            r.get("memory_percent"),
            r.get("disk_read"),
            r.get("swap_percent"),
            r.get("total_processes"),
            r.get("zombie_processes"),
            r.get("avg_temp"),
        )
        for r in rows
    ]
    packed = np.ascontiguousarray(np.asarray(row_tuples, dtype="<f8").T)
    cpu_list = packed[1]
    mem_list = packed[2]
    swap_list = packed[4]

    rs_out = rk.blackbox_analyze_metrics_rs(
        n,
        packed.tobytes(),
        int(series_limit or 0),
        z_threshold,
        slope_threshold,
        sustained_sec,
        sustained_ratio,
        trend_window,
        cpu_critical,
        mem_critical,
        float(zombie_limit),
        temp_critical,
        swap_critical,
    )
    cpu_mean_raw = float(rs_out["cpu_mean_raw"])
    cpu_std = float(rs_out["cpu_std"])
    mem_mean_raw = float(rs_out["mem_mean_raw"])
    disk_mean_raw = float(rs_out["disk_mean_raw"])
    high_cpu_thresh = cpu_mean_raw + (z_threshold + 1.0) * cpu_std
    tail_start = int(rs_out["tail_start"])
    series_raw_ts = (
        [rows[idx].get("timestamp") for idx in range(tail_start, n)]
        if tail_start < n
        else []
    )

    events: list[dict] = []
    for idx, code, c_val, p_val, slope in rs_out["raw_events"]:
        t_val, t_str = _fmt_time(idx)
        if code == 0:
            events.append({
                "time": t_str,
                "timestamp": t_val,
                "type": "cpu_spike",
                "detail": f"CPU spike: {p_val:.0f}% → {c_val:.0f}% (baseline {cpu_mean_raw:.0f}%)",
                "severity": "high" if (c_val >= cpu_critical or c_val > high_cpu_thresh) else "medium",
            })
        elif code == 1:
            events.append({
                "time": t_str,
                "timestamp": t_val,
                "type": "memory_growth",
                "detail": f"Memory spike: {p_val:.0f}% → {c_val:.0f}% (baseline {mem_mean_raw:.0f}%)",
                "severity": "high" if c_val >= mem_critical else "medium",
            })
        elif code == 2:
            events.append({
                "time": t_str,
                "timestamp": t_val,
                "type": "memory_leak",
                "detail": f"Memory slowly climbing at {slope:.4f}%/s over window — possible leak",
                "severity": "high",
            })
        elif code == 3:
            events.append({
                "time": t_str,
                "timestamp": t_val,
                "type": "process_explosion",
                "detail": f"Process count jumped: {int(round(p_val))} → {int(round(c_val))}",
                "severity": "high",
            })
        elif code == 4:
            events.append({
                "time": t_str,
                "timestamp": t_val,
                "type": "zombie_buildup",
                "detail": f"{int(round(c_val))} zombie processes detected",
                "severity": "medium",
            })
        elif code == 5:
            events.append({
                "time": t_str,
                "timestamp": t_val,
                "type": "io_storm",
                "detail": f"Disk read spike: {c_val:.1f} MB/s (baseline {disk_mean_raw:.1f} MB/s)",
                "severity": "high",
            })
        elif code == 6:
            events.append({
                "time": t_str,
                "timestamp": t_val,
                "type": "swap_spike",
                "detail": f"Swap jumped: {p_val:.0f}% → {c_val:.0f}%",
                "severity": "high" if c_val >= swap_critical else "medium",
            })
        elif code == 7:
            events.append({
                "time": t_str,
                "timestamp": t_val,
                "type": "thermal_spike",
                "detail": f"Thermal critical: {c_val:.1f}°C (limit {temp_critical:.0f}°C)",
                "severity": "high",
            })

    if len(events) > 1:
        events.sort(key=lambda e: e.get("timestamp", 0))
    chain = _build_chain(events, min_gap_sec=max(1.0, sustained_sec))
    trend_summary = (
        f"CPU: {_array_trend(cpu_list)} | "
        f"Memory: {_array_trend(mem_list)} | "
        f"Swap: {_array_trend(swap_list)} | "
        f"Load avg: {rows[-1].get('load_avg1', 'N/A')}"
    )
    return {
        "total_rows": n,
        "cpu_baseline": rs_out["cpu_baseline"],
        "cpu_std": rs_out["cpu_std"],
        "mem_baseline": rs_out["mem_baseline"],
        "mem_std": rs_out["mem_std"],
        "disk_baseline": rs_out["disk_baseline"],
        "disk_std": rs_out["disk_std"],
        "swap_baseline": rs_out["swap_baseline"],
        "swap_std": rs_out["swap_std"],
        "series_raw_ts": series_raw_ts,
        "raw_cpu": rs_out["raw_cpu"],
        "raw_mem": rs_out["raw_mem"],
        "z_scores": rs_out["z_scores"],
        "mem_z_scores": rs_out["mem_z_scores"],
        "max_z": rs_out["max_z"],
        "events": events,
        "chain": chain,
        "timeline_text": _format_chain(chain),
        "trend_summary": trend_summary,
    }


def _build_events(rows: list[dict]) -> list[dict]:
    """Vectorized anomaly detection over `rows` using dynamic config thresholds and variance floors."""
    if len(rows) < 10:
        return []
    return analyze_window_numpy(rows)["events"]


def _build_chain(events: list[dict], min_gap_sec: float = 30.0) -> list[dict]:
    # Deduplicate events — same type can't repeat within min_gap_sec
    if not events:
        return []
    chain = []
    last_seen = {}
    for e in sorted(events, key=lambda x: x.get("timestamp", 0)):
        key = e["type"]
        ts = e.get("timestamp", 0)
        if key not in last_seen or ts - last_seen[key] >= min_gap_sec:
            chain.append(e)
            last_seen[key] = ts
    return chain


def _format_chain(chain: list[dict], max_events: int = 25) -> str:
    if not chain:
        return "No significant events detected in this window."
    # prioritize by severity, then keep chronological order among kept ones
    if len(chain) > max_events:
        high = [e for e in chain if e.get("severity") == "high"]
        rest = [e for e in chain if e.get("severity") != "high"]
        kept = (high + rest)[:max_events]
        chain = sorted(kept, key=lambda x: x.get("timestamp", 0))
    lines = []
    for i, e in enumerate(chain):
        arrow = "\n      ↓\n" if i < len(chain) - 1 else ""
        lines.append(f"[{e['time']}] {e['detail']}{arrow}")
    if len(chain) == max_events:
        lines.append(f"\n...(chain truncated to {max_events} most significant events)")
    return "\n".join(lines)


def _trend_summary(rows: list[dict]) -> str:
    # Summarize metric trends over the window for LLM context
    if not rows:
        return "No data."
    return analyze_window_numpy(rows)["trend_summary"]


def get_last_replay_analytics(crash_time: float, window_minutes: int) -> dict | None:
    """Returns cached NumPy analytics from the most recent `replay()` call on this thread if matching."""
    cached = getattr(_replay_tls, "last_analytics", None)
    if cached is not None:
        c_time, c_win, analytics = cached
        if c_win == window_minutes and abs(c_time - crash_time) < 1e-6:
            return analytics
    return None


def replay(conn, crash_time: float = None, window_minutes: int = 30) -> dict:
    if crash_time is None:
        crash_time = time.time()
    start_time = crash_time - (window_minutes * 60)
    rows = get_window_rows(conn, start_time, crash_time)

    analytics = analyze_window_numpy(rows)
    _replay_tls.last_analytics = (crash_time, window_minutes, analytics)

    return {
        "crash_time": crash_time,
        "window_start": start_time,
        "total_rows": analytics["total_rows"],
        "events": analytics["events"],
        "chain": analytics["chain"],
        "timeline_text": analytics["timeline_text"],
        "trend_summary": analytics["trend_summary"],
    }


def build_llm_context(
    conn,
    crash_time: float = None,
    heartbeat_gap: float = None,
    systemd_crash: bool = None,
    replay_result: dict = None,
) -> str:
    # Builds rich context string to feed to LLaMA. Includes trend, event chain, crash signal info
    result = replay_result if replay_result is not None else replay(conn, crash_time=crash_time)

    # crash signal section
    crash_signal = ""
    if heartbeat_gap is not None:
        crash_signal += f"Heartbeat gap: {heartbeat_gap:.1f}s (daemon stopped unexpectedly). "
    if systemd_crash is not None:
        crash_signal += f"Systemd journal: {'crash detected' if systemd_crash else 'clean shutdown'}."

    window_min = 30
    if "crash_time" in result and "window_start" in result:
        try:
            window_min = max(1, int(round((float(result["crash_time"]) - float(result["window_start"])) / 60.0)))
        except Exception:
            window_min = 30

    context = f"""=== CogniOS BlackBox Crash Report ===

Window: last {window_min} minutes | Total telemetry rows: {result['total_rows']}

--- Metric Trends ---
{result['trend_summary']}

--- Event Chain (what happened, in order) ---
{result['timeline_text']}

--- Crash Signal ---
{crash_signal if crash_signal else 'No crash signal info available.'}
"""
    return context
