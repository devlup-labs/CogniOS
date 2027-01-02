"""Plain Markdown report export for BlackBox incidents."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any


_METRIC_UNITS = {
    "cpu_spike": ("CPU", "%"),
    "memory_growth": ("Memory", "%"),
    "memory_leak": ("Memory", "%"),
    "io_storm": ("Disk read", " MB/s"),
    "swap_spike": ("Swap", "%"),
    "process_explosion": ("Total processes", ""),
    "zombie_buildup": ("Zombie processes", ""),
}


def _format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    return f"{total // 60}m {total % 60}s"


def _format_time(incident: dict[str, Any]) -> str:
    ts = incident.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    return str(incident.get("time") or "unknown")


def _format_peak_value(incident: dict[str, Any]) -> list[str]:
    peak_metrics = incident.get("peak_metrics")
    if isinstance(peak_metrics, dict) and peak_metrics:
        return [f"- **{label}:** {value}" for label, value in peak_metrics.items()]

    peak = incident.get("peak")
    if peak is not None:
        kind = str(incident.get("type") or "")
        label, unit = _METRIC_UNITS.get(kind, ("Peak value", ""))
        formatted = f"{peak:.0f}{unit}" if isinstance(peak, (int, float)) else str(peak)
        return [f"- **{label}:** {formatted}"]

    return []


def format_incident_markdown(
    incident: dict[str, Any],
    ai_summary: str | None = None,
    top_processes: list[Any] | None = None,
) -> str:
    """Build a standalone Markdown report for a BlackBox incident.

    Optional sections (top processes from #133 and AI summary) are omitted when
    unavailable so reports remain readable even without an API key or ranking data.
    """
    kind = str(incident.get("type") or "incident")
    severity = str(incident.get("severity") or "unknown").upper()
    duration_raw = incident.get("duration_sec")
    duration = _format_duration(float(duration_raw)) if isinstance(duration_raw, (int, float)) else "unknown"
    detail = str(incident.get("detail") or incident.get("msg") or "").strip()

    lines = [
        "# CogniOS BlackBox Incident Report",
        "",
        "## Summary",
        f"- **Incident Type:** `{kind}`",
        f"- **Severity:** {severity}",
        f"- **Time:** {_format_time(incident)}",
        f"- **Duration:** {duration}",
    ]
    if detail:
        lines.append(f"- **Details:** {detail}")

    peak_lines = _format_peak_value(incident)
    if peak_lines:
        lines.extend(["", "## Peak Metrics", *peak_lines])

    procs = top_processes if top_processes is not None else incident.get("top_processes")
    if procs:
        lines.extend(["", "## Top Processes"])
        for proc in procs:
            if isinstance(proc, dict):
                name = proc.get("name") or proc.get("cmd") or "unknown"
                pid = proc.get("pid")
                pid_part = f" (PID {pid})" if pid is not None else ""
                extras = []
                if proc.get("cpu_pct") is not None:
                    extras.append(f"CPU {proc['cpu_pct']:.1f}%" if isinstance(proc["cpu_pct"], (int, float)) else f"CPU {proc['cpu_pct']}")
                if proc.get("memory_pct") is not None:
                    extras.append(f"MEM {proc['memory_pct']:.1f}%" if isinstance(proc["memory_pct"], (int, float)) else f"MEM {proc['memory_pct']}")
                suffix = f" — {', '.join(extras)}" if extras else ""
                lines.append(f"- **{name}**{pid_part}{suffix}")
            else:
                lines.append(f"- {proc}")

    summary_text = ai_summary if ai_summary is not None else incident.get("ai_summary")
    if isinstance(summary_text, str) and summary_text.strip():
        lines.extend(["", "## AI Summary", summary_text.strip()])

    lines.append("")
    return "\n".join(lines)


def report_filename(incident: dict[str, Any]) -> str:
    """Return a filesystem-safe Markdown filename for an incident report."""
    raw_kind = str(incident.get("type") or "incident")
    safe_kind = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_kind).strip("_") or "incident"
    ts = incident.get("timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        safe_time = datetime.fromtimestamp(ts).strftime("%Y-%m-%d-%H%M%S")
    else:
        raw_time = str(incident.get("time") or "unknown")
        safe_time = re.sub(r"[^a-zA-Z0-9_-]+", "", raw_time) or "unknown"
    return f"cognios-blackbox-{safe_kind}-{safe_time}.md"
