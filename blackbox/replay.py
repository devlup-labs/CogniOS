"""Unified replay and event building for BlackBox post-crash analysis."""
import time
import numpy as np
from datetime import datetime
import config
from blackbox.recorder import get_window_rows
from blackbox.process_attribution import (
    DEFAULT_BASELINE_SECONDS,
    attribute_incident_processes,
    load_layer2_rows,
)

# Samples above the limit that are closer together than this belong to one incident.
MERGE_GAP_SEC = 15.0

# (column, event type, label, unit, smallest rise that matters, rise that counts
#  even when it is brief, level that makes it high severity)
# A level of None means the event is always high severity.
_METRICS = (
    ("cpu_usage_percent", "cpu_spike", "CPU", "%", 15.0, 40.0, 90.0),
    ("memory_percent", "memory_growth", "Memory", "%", 5.0, 10.0, 85.0),
    ("disk_read", "io_storm", "Disk read", " MB/s", 10.0, 50.0, None),
    ("swap_percent", "swap_spike", "Swap", "%", 5.0, 10.0, 80.0),
)


def _baseline(values: list[float]) -> tuple[float, float]:
    """Estimate the normal (mean, std) of a metric from its quietest quarter.

    Load only pushes these metrics up, so the low percentiles describe the
    machine at rest wherever in the window the busy periods are. The constants
    are the 25th and 5th percentiles of a standard normal distribution. Load
    that fills more than about three quarters of the window counts as normal.
    """
    p5, p25 = np.percentile(values, [5, 25])
    std = float(p25 - p5) / (1.645 - 0.674)
    return float(p25) + 0.674 * std, std


def _group(samples: list[tuple[float, float]]) -> list[list[tuple[float, float]]]:
    """Split (timestamp, value) samples wherever the gap exceeds MERGE_GAP_SEC."""
    groups = []
    for sample in samples:
        if groups and sample[0] - groups[-1][-1][0] <= MERGE_GAP_SEC:
            groups[-1].append(sample)
        else:
            groups.append([sample])
    return groups


def _format_duration(seconds: float) -> str:
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m {seconds % 60}s"


def _event(kind: str, start: float, end: float, peak: float, detail: str, severity: str) -> dict:
    return {
        'time': datetime.fromtimestamp(start).strftime('%H:%M:%S') if start else '??:??',
        'timestamp': start, 'end_timestamp': end, 'duration_sec': end - start,
        'peak': peak, 'type': kind, 'detail': detail, 'severity': severity,
    }


def _metric_incidents(rows, key, kind, label, unit, min_rise, brief_rise, high_level) -> list[dict]:
    # Historical rows may not contain every metric. Treat an omitted value as
    # unavailable instead of raising while replaying the incident.
    samples = [(r.get('timestamp') or 0, r.get(key)) for r in rows if r.get(key) is not None]
    if len(samples) < 10:
        return []

    normal, std = _baseline([v for _, v in samples])
    limit = normal + max(config.BLACKBOX_Z_THRESHOLD * std, min_rise)

    incidents = []
    for group in _group([s for s in samples if s[1] > limit]):
        start, end = group[0][0], group[-1][0]
        peak = max(v for _, v in group)
        total = sum(1 for ts, _ in samples if start <= ts <= end)
        sustained = (end - start >= config.BLACKBOX_SUSTAINED_SEC
                     and len(group) / total >= config.BLACKBOX_SUSTAINED_RATIO)
        if not sustained and peak - normal < brief_rise:
            continue
        lasted = f" for {_format_duration(end - start)}" if end > start else ""
        incidents.append(_event(
            kind, start, end, peak,
            f"{label} high{lasted}: peak {peak:.0f}{unit} (normal {normal:.0f}{unit})",
            'high' if high_level is None or peak > high_level else 'medium',
        ))
    return incidents


def _build_events(rows: list[dict]) -> list[dict]:
    """Detect incidents. Each one covers a whole period, not a single sample."""
    if len(rows) < 10:
        return []

    events = []
    for metric in _METRICS:
        events.extend(_metric_incidents(rows, *metric))

    # Memory leak: slow sustained climb over the entire window
    mem_vals = [r.get('memory_percent') for r in rows if r.get('memory_percent')]
    if mem_vals:
        slope = float(np.polyfit(range(len(mem_vals)), mem_vals, 1)[0])
        if slope > 0.01:  # climbing more than 0.01% per second
            ts = rows[-1].get('timestamp') or 0
            events.append(_event(
                'memory_leak', ts, ts, max(mem_vals),
                f'Memory slowly climbing at {slope:.4f}%/s over window — possible leak', 'high'))

    # Process explosion
    for prev, curr in zip(rows, rows[1:]):
        before, after = prev.get('total_processes'), curr.get('total_processes')
        if before and after and after - before > 30:
            ts = curr.get('timestamp') or 0
            events.append(_event('process_explosion', ts, ts, after,
                                 f'Process count jumped: {before} → {after}', 'high'))

    # Zombie buildup
    zombies = [(r.get('timestamp') or 0, r['zombie_processes'])
               for r in rows if (r.get('zombie_processes') or 0) > 5]
    for group in _group(zombies):
        peak = max(v for _, v in group)
        events.append(_event('zombie_buildup', group[0][0], group[-1][0], peak,
                             f'{peak} zombie processes detected', 'medium'))

    return sorted(events, key=lambda e: e['timestamp'])


def _build_chain(events: list[dict], min_gap_sec: float = 30.0) -> list[dict]:
    # Deduplicate events — same type can't repeat within min_gap_sec
    if not events:
        return []
    chain = []
    last_seen = {}
    for e in sorted(events, key=lambda x: x.get('timestamp', 0)):
        key = e['type']
        ts  = e.get('timestamp', 0)
        if key not in last_seen or ts - last_seen[key] >= min_gap_sec:
            chain.append(e)
            last_seen[key] = ts
    return chain


def _format_chain(chain: list[dict], max_events: int = 25) -> str:
    if not chain:
        return "No significant events detected in this window."
    # prioritize by severity, then keep chronological order among kept ones
    if len(chain) > max_events:
        high = [e for e in chain if e.get('severity') == 'high']
        rest = [e for e in chain if e.get('severity') != 'high']
        kept = (high + rest)[:max_events]
        chain = sorted(kept, key=lambda x: x.get('timestamp', 0))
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

    def trend(key):
        vals = [r[key] for r in rows if r.get(key) is not None]
        if len(vals) < 2:
            return "N/A"
        start, end = vals[0], vals[-1]
        direction = "↑" if end > start + 2 else "↓" if end < start - 2 else "→ stable"
        return f"{start:.1f}% → {end:.1f}% ({direction})"

    return (
        f"CPU: {trend('cpu_usage_percent')} | "
        f"Memory: {trend('memory_percent')} | "
        f"Swap: {trend('swap_percent')} | "
        f"Load avg: {rows[-1].get('load_avg1', 'N/A')}"
    )

def _layer2_rows_for_replay(
    conn,
    start_time: float,
    crash_time: float,
    process_rows=None,
    process_conn=None,
    process_db_path=None,
):
    """Resolve process snapshots from an injected source or telemetry DB."""

    if process_rows is not None:
        return list(process_rows)
    # Events at the beginning of the replay still need their full preceding
    # baseline. Attribution itself limits each event's incident and baseline
    # timestamps independently.
    baseline_start = start_time - DEFAULT_BASELINE_SECONDS
    if process_conn is not None:
        return load_layer2_rows(process_conn, baseline_start, crash_time)
    # A unified SQLite fixture is convenient for tests and deployments that
    # put both tables in one file. Preserve its existing priority only when it
    # has rows in the replay window; baseline-only rows must not hide the
    # separate process database.
    same_db = load_layer2_rows(conn, baseline_start, crash_time)
    if any(row["timestamp"] >= start_time for row in same_db):
        return same_db
    path = process_db_path or getattr(config, "DB_PATH", None)
    return load_layer2_rows(path, baseline_start, crash_time) if path else []


def replay(
    conn,
    crash_time: float = None,
    window_minutes: int = 30,
    *,
    process_rows=None,
    process_conn=None,
    process_db_path=None,
) -> dict:
    if crash_time is None:
        crash_time = time.time()
    start_time = crash_time - (window_minutes * 60)
    rows = get_window_rows(conn, start_time, crash_time)

    events = _build_events(rows)
    layer2_rows = _layer2_rows_for_replay(
        conn,
        start_time,
        crash_time,
        process_rows=process_rows,
        process_conn=process_conn,
        process_db_path=process_db_path,
    )
    for event in events:
        event['top_processes'] = attribute_incident_processes(
            layer2_rows,
            event.get('timestamp', start_time),
            event.get('end_timestamp', event.get('timestamp', start_time)),
        )
    chain  = _build_chain(events)

    return {
        'crash_time':    crash_time,
        'window_start':  start_time,
        'total_rows':    len(rows),
        'events':        events,
        'chain':         chain,
        'timeline_text': _format_chain(chain),
        'trend_summary': _trend_summary(rows),
    }

def build_llm_context(conn, crash_time: float = None,
                      heartbeat_gap: float = None,
                      systemd_crash: bool = None,
                      **replay_options) -> str:
    
    # Builds rich context string to feed to LLaMA. Includes trend, event chain, crash signal info
    result = replay(conn, crash_time=crash_time, **replay_options)

    # crash signal section
    crash_signal = ""
    if heartbeat_gap is not None:
        crash_signal += f"Heartbeat gap: {heartbeat_gap:.1f}s (daemon stopped unexpectedly). "
    if systemd_crash is not None:
        crash_signal += f"Systemd journal: {'crash detected' if systemd_crash else 'clean shutdown'}."

    process_lines = []
    for event in result.get('chain', []):
        top_processes = event.get('top_processes') or []
        if not top_processes:
            continue
        process_lines.append(f"[{event.get('time', '??:??')}] {event.get('type', 'incident')}:")
        for process in top_processes[:3]:
            cpu_rise = process.get('cpu_rise', 0.0)
            ram_rise = process.get('ram_rise', 0.0)
            process_lines.append(
                f"  {process.get('rank', '?')}. {process.get('name', 'unknown')} "
                f"(score {process.get('score', 0.0):.3f}; CPU +{cpu_rise:.2f}, "
                f"RAM +{ram_rise:.2f}; first rise {process.get('first_rise', 'N/A')})"
            )
    process_context = "\n".join(process_lines) if process_lines else "No process contributors identified for these incidents."

    context = f"""=== CogniOS BlackBox Crash Report ===

Window: last {30} minutes | Total telemetry rows: {result['total_rows']}

--- Metric Trends ---
{result['trend_summary']}

--- Event Chain (what happened, in order) ---
{result['timeline_text']}

--- Top Process Contributors (incident rise vs pre-incident baseline) ---
{process_context}

--- Crash Signal ---
{crash_signal if crash_signal else 'No crash signal info available.'}
"""
    return context
