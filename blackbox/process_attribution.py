"""Deterministic process attribution for BlackBox incidents.

Layer 2 intentionally stores only the top five CPU and RAM processes for each
snapshot.  This module treats those rows as a sampled view of the process
table: a process which is absent from the pre-incident samples can still be a
new contributor, while a process which was already high gets little or no
credit for the incident.  No process I/O counters are collected here.  If a
future/other producer already puts I/O values in a row, they are used as an
optional third signal.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from statistics import median
from typing import Any, Iterable, Mapping


DEFAULT_BASELINE_SECONDS = 5 * 60
DEFAULT_TOP_N = 3

_CPU_FIELDS = (
    "cpu_peak", "cpu_score", "cpu_percent", "cpu", "cpu_usage_percent",
)
_RAM_FIELDS = (
    "ram_peak", "ram_score", "memory_rss_mb", "rss_mb", "ram_mb",
    "memory", "ram", "memory_percent",
)
_IO_FIELDS = (
    "io", "io_total", "io_rate", "io_mb_s", "io_read", "io_write",
    "io_read_mb_s", "io_write_mb_s", "read_mb_s", "write_mb_s",
    "disk_read", "disk_write",
)


def _number(value: Any) -> float | None:
    """Return a finite float, or ``None`` for unavailable telemetry."""

    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _timestamp(value: Any) -> float | None:
    """Convert the epoch timestamp formats used by telemetry rows."""

    result = _number(value)
    if result is not None:
        return result
    if isinstance(value, str):
        # ``datetime.fromisoformat`` handles the ISO strings used by older
        # telemetry without making the hot attribution path depend on pandas.
        try:
            from datetime import datetime

            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def _metric(entry: Mapping[str, Any], fields: Iterable[str]) -> float | None:
    """Read the first available metric field and clamp invalid negatives."""

    for field in fields:
        value = _number(entry.get(field))
        if value is not None:
            return max(0.0, value)
    return None


def _clean_name(value: Any) -> str:
    if value is None:
        return "unknown"
    value = str(value).strip()
    return value or "unknown"


def _app_name(name: str) -> str:
    """Map common worker/renderers to the application they belong to.

    Parent/child information is preferred by :func:`_group_snapshot`; this
    normalization is the deterministic fallback when the parent is outside
    the top-five sample.
    """

    base = os.path.basename(name).strip().lower()
    base = re.sub(r"\.(exe|bin)$", "", base)
    base = re.sub(r"\s+\(.*\)$", "", base)
    # Chrome-family process names are commonly suffixed with a role in
    # ``psutil``/proc snapshots (for example chrome_crashpad_handler).
    for prefix in ("chrome", "chromium", "firefox", "msedge", "brave"):
        if base.startswith(prefix + "-") or base.startswith(prefix + "_"):
            return prefix
    return base or "unknown"


def _pid(value: Any) -> int | None:
    result = _number(value)
    if result is None:
        return None
    try:
        return int(result)
    except (TypeError, ValueError, OverflowError):
        return None


def _entry_identity(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    """Identify one process without carrying metrics across PID reuse.

    ``layer2_proc`` predates process start times.  PID + executable name is
    therefore the strongest identity available.  A changed name creates a new
    identity, so a reused PID cannot inherit the old process's baseline.
    """

    pid = _pid(entry.get("pid"))
    name = _clean_name(entry.get("name")).casefold()
    start = entry.get("start_time", entry.get("create_time"))
    start_value = _number(start)
    if pid is not None:
        return ("pid", pid, start_value if start_value is not None else name)
    return ("name", name, _pid(entry.get("ppid")))


def _decode_process_list(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    if isinstance(value, Mapping):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def _prefixed_processes(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Decode the fixed-width columns written by ``db.write_layer2``."""

    result: dict[tuple[Any, ...], dict[str, Any]] = {}
    # Accept more than five slots so synthetic tests and future schema changes
    # remain compatible while the current database still reads exactly the
    # existing top-five columns.
    for prefix, metric_fields in (("cpu", _CPU_FIELDS), ("ram", _RAM_FIELDS)):
        indexes = set()
        for key in row:
            match = re.match(rf"{prefix}_(\d+)_pid$", str(key))
            if match:
                indexes.add(int(match.group(1)))
        for index in sorted(indexes):
            entry: dict[str, Any] = {
                "pid": row.get(f"{prefix}_{index}_pid"),
                "ppid": row.get(f"{prefix}_{index}_ppid"),
                "name": row.get(f"{prefix}_{index}_name"),
                "status": row.get(f"{prefix}_{index}_status"),
            }
            for identity_field in ("start_time", "create_time"):
                identity_value = row.get(f"{prefix}_{index}_{identity_field}")
                if identity_value not in (None, ""):
                    entry[identity_field] = identity_value
                    break
            value = None
            for field in metric_fields:
                # ``db.init_layer2_db`` names the RAM value ``ram_N_peak``;
                # CPU keeps the longer ``cpu_N_cpu_peak`` spelling. Accept
                # both the real schema and compact/synthetic row spellings.
                field_names = [field]
                if prefix == "ram" and field == "ram_peak":
                    field_names.insert(0, "peak")
                for field_name in field_names:
                    candidate = row.get(f"{prefix}_{index}_{field_name}")
                    if _number(candidate) is not None:
                        value = candidate
                        break
                if value is not None:
                    break
            if value is not None:
                entry["cpu_peak" if prefix == "cpu" else "ram_peak"] = value
            # Preserve optional I/O columns if a producer already supplies
            # them.  This is deliberately passive: no collector is changed.
            for field in _IO_FIELDS:
                candidate = row.get(f"{prefix}_{index}_{field}")
                if _number(candidate) is not None:
                    entry[field] = candidate
            key = _entry_identity(entry)
            current = result.setdefault(key, entry)
            for field, candidate in entry.items():
                if field not in current or current[field] in (None, ""):
                    current[field] = candidate
    return list(result.values())


def _row_entries(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return process entries from compact JSON, synthetic rows, or SQL rows."""

    for field in ("processes", "process_data", "top_processes", "top_cpu_processes"):
        entries = _decode_process_list(row.get(field))
        if entries:
            # A row with a separate RAM list can contain data absent from the
            # CPU list. Merge both lists by process identity below.
            if field == "top_cpu_processes":
                entries += _decode_process_list(row.get("top_ram_processes"))
            return entries
    # Some synthetic callers use separate ``cpu``/``ram`` lists.
    entries = _decode_process_list(row.get("cpu")) + _decode_process_list(row.get("ram"))
    return entries or _prefixed_processes(row)


def _merge_entries(entries: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for raw in entries:
        entry = dict(raw)
        key = _entry_identity(entry)
        current = merged.setdefault(key, {})
        for field, value in entry.items():
            if field in _CPU_FIELDS:
                if _metric(current, _CPU_FIELDS) is None and _number(value) is not None:
                    current[field] = value
            elif field in _RAM_FIELDS:
                if _metric(current, _RAM_FIELDS) is None and _number(value) is not None:
                    current[field] = value
            elif field in _IO_FIELDS:
                # I/O can be split into read/write fields. Keep each field so
                # the total remains available to the caller.
                if _number(value) is not None:
                    current[field] = value
            elif field not in current or current[field] in (None, ""):
                current[field] = value
    return list(merged.values())


def _group_snapshot(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group children under their observed app parent for one snapshot."""

    entries = _merge_entries(entries)
    by_pid = {_pid(entry.get("pid")): entry for entry in entries if _pid(entry.get("pid")) is not None}

    def root_for(entry: dict[str, Any]) -> str:
        seen: set[int] = set()
        current = entry
        while True:
            current_pid = _pid(current.get("pid"))
            parent_pid = _pid(current.get("ppid"))
            if parent_pid is None or parent_pid not in by_pid or parent_pid in seen:
                return _app_name(_clean_name(current.get("name")))
            seen.add(current_pid) if current_pid is not None else None
            parent = by_pid[parent_pid]
            # A parent with a different name is the app root. Same-name child
            # chains still naturally collapse to that executable's app name.
            current = parent

    grouped: dict[str, dict[str, Any]] = {}
    for entry in entries:
        app = root_for(entry)
        group = grouped.setdefault(
            app,
            {
                "app": app,
                "name": app,
                "pids": set(),
                "ppids": set(),
                "names": set(),
                "identity_by_pid": {},
                "cpu": 0.0,
                "ram": 0.0,
                "io": 0.0,
                "has_cpu": False,
                "has_ram": False,
                "has_io": False,
            },
        )
        process_pid = _pid(entry.get("pid"))
        parent_pid = _pid(entry.get("ppid"))
        if process_pid is not None:
            group["pids"].add(process_pid)
            group["identity_by_pid"][process_pid] = _entry_identity(entry)
        if parent_pid is not None:
            group["ppids"].add(parent_pid)
        process_name = _clean_name(entry.get("name"))
        group["names"].add(process_name)
        cpu = _metric(entry, _CPU_FIELDS)
        ram = _metric(entry, _RAM_FIELDS)
        if cpu is not None:
            group["cpu"] += cpu
            group["has_cpu"] = True
        if ram is not None:
            group["ram"] += ram
            group["has_ram"] = True
        io_parts = [_number(entry.get(field)) for field in _IO_FIELDS]
        io_values = [value for value in io_parts if value is not None]
        if io_values:
            # If a single field already represents total I/O, using all fields
            # would double count. Prefer explicit total/rate fields; otherwise
            # sum read and write counters.
            total = next(
                (_number(entry.get(field)) for field in ("io", "io_total", "io_rate", "io_mb_s")
                 if _number(entry.get(field)) is not None),
                None,
            )
            if total is None:
                total = sum(
                    _number(entry.get(field)) or 0.0
                    for field in ("io_read", "io_write", "io_read_mb_s", "io_write_mb_s", "read_mb_s", "write_mb_s", "disk_read", "disk_write")
                )
            group["io"] += max(0.0, total)
            group["has_io"] = True
    return list(grouped.values())


def _snapshot_rows(rows: Iterable[Mapping[str, Any]]) -> list[tuple[float, list[dict[str, Any]]]]:
    snapshots = []
    for row in rows or []:
        ts = _timestamp(row.get("timestamp"))
        if ts is None:
            continue
        snapshots.append((ts, _group_snapshot(_row_entries(row))))
    snapshots.sort(key=lambda item: item[0])
    return snapshots


def _median_or_zero(values: list[float]) -> float:
    return float(median(values)) if values else 0.0


def attribute_processes(
    rows: Iterable[Mapping[str, Any]],
    incident_start: float,
    incident_end: float | None = None,
    *,
    baseline_seconds: float = DEFAULT_BASELINE_SECONDS,
    top_n: int = DEFAULT_TOP_N,
) -> list[dict[str, Any]]:
    """Rank likely process/app contributors for one incident.

    ``rows`` are the ``layer2_proc`` snapshots.  The return value is stable
    for the same input: ties are resolved by score, earliest onset, app name,
    and PID.  Each item includes CPU/RAM rises and optional I/O rise, making it
    suitable for both the dashboard and the BlackBox LLM context.
    """

    start = _timestamp(incident_start)
    end = _timestamp(incident_end if incident_end is not None else incident_start)
    if start is None or end is None:
        return []
    if end < start:
        start, end = end, start
    snapshots = _snapshot_rows(rows)
    if not snapshots:
        return []

    before_start = start - max(0.0, float(baseline_seconds))
    baseline = [item for ts, item in snapshots if before_start <= ts < start]
    during = [item for ts, item in snapshots if start <= ts <= end]
    # A one-sample event may sit between layer2 ticks. Include the nearest
    # snapshot at/after the event if the exact interval had no layer2 row.
    if not during:
        after = [(ts, item) for ts, item in snapshots if ts >= start]
        if after:
            during = [after[0][1]]
    if not during:
        return []

    def flatten(samples: list[list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for snapshot in samples:
            for item in snapshot:
                key = str(item["app"])
                current = result.setdefault(
                    key,
                    {
                        "cpu": [], "ram": [], "io": [], "pids": set(), "ppids": set(),
                        "names": set(), "identity_by_pid": {},
                    },
                )
                if item["has_cpu"]:
                    current["cpu"].append(float(item["cpu"]))
                if item["has_ram"]:
                    current["ram"].append(float(item["ram"]))
                if item["has_io"]:
                    current["io"].append(float(item["io"]))
                current["pids"].update(item["pids"])
                current["ppids"].update(item["ppids"])
                current["names"].update(item["names"])
                current["identity_by_pid"].update(item["identity_by_pid"])
        return result

    base_by_app = flatten(baseline)
    incident_by_app = flatten(during)
    apps = sorted(incident_by_app)

    # Dimensions with no values anywhere are unavailable. I/O consequently
    # contributes nothing unless rows already contain an I/O metric.
    has_cpu = any(incident_by_app[app]["cpu"] or base_by_app.get(app, {}).get("cpu") for app in apps)
    has_ram = any(incident_by_app[app]["ram"] or base_by_app.get(app, {}).get("ram") for app in apps)
    has_io = any(incident_by_app[app]["io"] or base_by_app.get(app, {}).get("io") for app in apps)
    available = [name for name, enabled in (("cpu", has_cpu), ("ram", has_ram), ("io", has_io)) if enabled]
    if not available:
        return []
    dimension_weight = {name: 1.0 / len(available) for name in available}

    raw = []
    for app in apps:
        current = incident_by_app[app]
        previous = base_by_app.get(app, {})
        # A process with the same PID but a different start identity is a new
        # process, not a continuation of the baseline process. layer2_proc did
        # not historically store start times, so this guard is opportunistic
        # and the PID+name fallback remains the compatibility path.
        if previous and current.get("identity_by_pid"):
            reused = any(
                pid in previous.get("identity_by_pid", {})
                and previous["identity_by_pid"][pid] != identity
                for pid, identity in current["identity_by_pid"].items()
            )
            if reused:
                previous = {}
        metrics = {}
        for name in ("cpu", "ram", "io"):
            before = _median_or_zero(previous.get(name, []))
            peak = max(current.get(name, []) or [0.0])
            metrics[name] = {
                "baseline": before,
                "incident": peak,
                "rise": max(0.0, peak - before),
            }

        # Find the first incident tick where this app exceeds its own quiet
        # baseline. This rewards a process that starts the rise earlier.
        onset = None
        for ts, snapshot in snapshots:
            if ts < start or ts > end:
                continue
            match = next((item for item in snapshot if item["app"] == app), None)
            if match is None:
                continue
            exceeded = any(
                match[name] > metrics[name]["baseline"]
                for name in available
                if match.get(f"has_{name}")
            )
            if exceeded:
                onset = ts
                break
        if onset is None:
            onset = end
        raw.append({"app": app, "metrics": metrics, "onset": onset, "data": current})

    maxima = {
        name: max((item["metrics"][name]["rise"] for item in raw), default=0.0)
        for name in available
    }
    incident_span = max(0.0, end - start)
    for item in raw:
        magnitude = 0.0
        for name in available:
            rise = item["metrics"][name]["rise"]
            normalized = rise / maxima[name] if maxima[name] > 0 else 0.0
            magnitude += dimension_weight[name] * normalized
        earliness = 1.0 if incident_span == 0 else max(
            0.0, min(1.0, 1.0 - ((item["onset"] - start) / incident_span))
        )
        # Magnitude is the principal signal; onset is a deterministic tie
        # breaker with meaningful influence when two processes rise together.
        item["magnitude"] = magnitude
        item["earliness"] = earliness
        item["score"] = round(0.75 * magnitude + 0.25 * earliness, 6)

    # Do not blame a process whose sampled values never rose over its own
    # baseline. It can still be included when every process is flat? No: an
    # empty result is safer and accurately reports unavailable attribution.
    raw = [item for item in raw if item["magnitude"] > 0.0]
    raw.sort(key=lambda item: (
        -item["score"],
        item["onset"],
        item["app"],
        min(item["data"]["pids"] or {2**63 - 1}),
    ))

    result = []
    for rank, item in enumerate(raw[: max(0, int(top_n))], start=1):
        data = item["data"]
        cpu = item["metrics"]["cpu"]
        ram = item["metrics"]["ram"]
        io = item["metrics"].get("io", {"baseline": 0.0, "incident": 0.0, "rise": 0.0})
        pids = sorted(data["pids"])
        ppids = sorted(data["ppids"])
        representative_pid = pids[0] if pids else None
        representative_ppid = ppids[0] if ppids else None
        result.append({
            "rank": rank,
            "app": item["app"],
            "name": item["app"],
            "process": item["app"],
            "pids": pids,
            "pid": representative_pid,
            "ppid": representative_ppid,
            "names": sorted(data["names"]),
            "cpu_baseline": round(cpu["baseline"], 4),
            "cpu_incident": round(cpu["incident"], 4),
            "cpu_rise": round(cpu["rise"], 4),
            "cpu_increase": round(cpu["rise"], 4),
            "ram_baseline": round(ram["baseline"], 4),
            "ram_incident": round(ram["incident"], 4),
            "ram_rise": round(ram["rise"], 4),
            "ram_increase": round(ram["rise"], 4),
            "io_baseline": round(io["baseline"], 4) if has_io else None,
            "io_incident": round(io["incident"], 4) if has_io else None,
            "io_rise": round(io["rise"], 4) if has_io else None,
            "io_increase": round(io["rise"], 4) if has_io else None,
            "first_rise": item["onset"],
            "onset": item["onset"],
            "earliness": round(item["earliness"], 6),
            "score": item["score"],
            "io_available": has_io,
        })
    return result


def rank_processes(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """Compatibility alias for callers that describe this as ranking."""

    return attribute_processes(*args, **kwargs)


def attribute_incident_processes(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """Explicit alias used by replay/dashboard integrations."""

    return attribute_processes(*args, **kwargs)


def load_layer2_rows(
    source: Any,
    start_time: float,
    end_time: float,
) -> list[dict[str, Any]]:
    """Read ``layer2_proc`` rows from a connection or SQLite database path."""

    close = False
    conn = source
    if isinstance(source, (str, os.PathLike)):
        if not os.path.exists(source):
            return []
        try:
            conn = sqlite3.connect(source)
            close = True
        except sqlite3.Error:
            return []
    try:
        cursor = conn.execute(
            "SELECT * FROM layer2_proc WHERE timestamp BETWEEN ? AND ? ORDER BY timestamp ASC",
            (start_time, end_time),
        )
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
    except (AttributeError, sqlite3.Error):
        return []
    finally:
        if close:
            conn.close()


__all__ = [
    "DEFAULT_BASELINE_SECONDS",
    "attribute_processes",
    "attribute_incident_processes",
    "rank_processes",
    "load_layer2_rows",
]
