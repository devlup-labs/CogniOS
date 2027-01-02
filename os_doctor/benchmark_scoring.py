"""Scoring and report formatting for the OS Doctor accuracy benchmark.

This module is pure Python: it takes fault windows, alert timestamps and clean
periods, and computes detection rates, time to detect and false alarms. It does
not read databases or run faults, so the scoring rules can be tested with
synthetic timelines.
"""
from __future__ import annotations

import statistics

FAULT_LABELS = {
    "cpu": "CPU overload",
    "memory": "Growing memory use",
    "disk_io": "Heavy disk I/O",
    "processes": "Many short-lived processes",
}


def _latency_stats(latencies):
    """Return mean and median latency (seconds), or None when nothing was detected."""
    if not latencies:
        return {
            "mean_time_to_detect_sec": None,
            "median_time_to_detect_sec": None,
        }
    return {
        "mean_time_to_detect_sec": round(statistics.fmean(latencies), 3),
        "median_time_to_detect_sec": round(statistics.median(latencies), 3),
    }


def _in_interval(value, start, end):
    return start <= value <= end


def score_fault_windows(windows, alert_times, clean_intervals, grace_seconds=10.0):
    """Score OS Doctor alerts against known fault windows.

    Parameters
    ----------
    windows : list of dict
        Fault runs with ``fault``, ``start`` and ``end`` epoch seconds. Extra
        keys (for example ``run`` or ``detail``) are copied to the output.
    alert_times : list of float
        Epoch seconds of every alert raised by the predictor.
    clean_intervals : list of (start, end) pairs
        Normal periods with no injected fault. Alerts in these intervals are
        false alarms, except alerts that fall inside a fault's grace period.
    grace_seconds : float
        Extra time after a fault ends in which a late alert still counts as a
        detection for that fault. Alerts in the grace period are never counted
        as false alarms.

    Returns
    -------
    dict
        Overall stats, per-fault stats, false-alarm rate and per-window results.
        Times are in seconds; ``false_alarms_per_hour`` is ``None`` when there
        is no clean observation time.
    """
    alerts = sorted(float(t) for t in alert_times)
    grace = max(0.0, float(grace_seconds))

    scored_windows = []
    extended_ranges = []
    for window in windows:
        start = float(window["start"])
        end = float(window["end"])
        grace_end = end + grace
        extended_ranges.append((start, grace_end))

        first_alert = None
        alerts_in_window = 0
        for timestamp in alerts:
            if timestamp < start:
                continue
            if timestamp > grace_end:
                break
            alerts_in_window += 1
            if first_alert is None:
                first_alert = timestamp

        detected = first_alert is not None
        scored = dict(window)
        scored["start"] = start
        scored["end"] = end
        scored["detected"] = detected
        scored["time_to_detect_sec"] = (
            round(first_alert - start, 3) if detected else None
        )
        scored["alerts_in_window"] = alerts_in_window
        scored_windows.append(scored)

    # Group runs by fault type, keeping first-seen order.
    grouped = {}
    for window in scored_windows:
        grouped.setdefault(window["fault"], []).append(window)

    per_fault = {}
    for fault, runs in grouped.items():
        detected_latencies = [
            run["time_to_detect_sec"] for run in runs if run["detected"]
        ]
        detected_count = len(detected_latencies)
        entry = {
            "runs": len(runs),
            "detected": detected_count,
            "detection_rate": round(detected_count / len(runs), 4) if runs else 0.0,
            "times_to_detect_sec": detected_latencies,
        }
        entry.update(_latency_stats(detected_latencies))
        per_fault[fault] = entry

    all_latencies = [
        window["time_to_detect_sec"]
        for window in scored_windows
        if window["detected"]
    ]
    total_windows = len(scored_windows)
    overall = {
        "fault_runs": total_windows,
        "detected": len(all_latencies),
        "detection_rate": (
            round(len(all_latencies) / total_windows, 4) if total_windows else 0.0
        ),
    }
    overall.update(_latency_stats(all_latencies))

    clean_ranges = []
    for interval in clean_intervals:
        if len(interval) < 2:
            continue
        start, end = float(interval[0]), float(interval[1])
        if end > start:
            clean_ranges.append((start, end))
    clean_seconds = sum(end - start for start, end in clean_ranges)

    false_alarms = 0
    unclassified_alerts = 0
    for timestamp in alerts:
        if any(_in_interval(timestamp, start, end) for start, end in extended_ranges):
            continue  # Inside a fault window or its grace period.
        if any(_in_interval(timestamp, start, end) for start, end in clean_ranges):
            false_alarms += 1
        else:
            unclassified_alerts += 1

    clean_hours = clean_seconds / 3600.0
    false_alarm_stats = {
        "false_alarms": false_alarms,
        "clean_seconds": round(clean_seconds, 3),
        "clean_hours": round(clean_hours, 6),
        "false_alarms_per_hour": (
            round(false_alarms / clean_hours, 3) if clean_hours > 0 else None
        ),
        "unclassified_alerts": unclassified_alerts,
    }

    return {
        "grace_seconds": grace,
        "overall": overall,
        "per_fault": per_fault,
        "false_alarms": false_alarm_stats,
        "windows": scored_windows,
    }


def _fmt_rate(rate):
    if rate is None:
        return "n/a"
    return f"{rate * 100:.1f}%"


def _fmt_seconds(value):
    if value is None:
        return "n/a"
    return f"{value:.2f} s"


def _fmt_number(value, digits=1):
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _markdown_table(headers, rows):
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def _habit_comparison(forest, habit):
    def detected(stats, total):
        return f"{stats['detected']}/{stats[total]} ({_fmt_rate(stats['detection_rate'])})"

    rows = [["Detected faults", detected(forest["overall"], "fault_runs"),
             detected(habit["overall"], "fault_runs")]]
    for fault, stats in forest["per_fault"].items():
        rows.append([f"Detected: {FAULT_LABELS.get(fault, fault)}", detected(stats, "runs"),
                     detected(habit["per_fault"][fault], "runs")])
    rows.append(["False alarms", forest["false_alarms"]["false_alarms"],
                 habit["false_alarms"]["false_alarms"]])
    rows.append(["False alarms per hour",
                 _fmt_number(forest["false_alarms"]["false_alarms_per_hour"], 2),
                 _fmt_number(habit["false_alarms"]["false_alarms_per_hour"], 2)])
    return ["## Habit-aware comparison (same samples)", "",
            _markdown_table(["Metric", "Forest only", "Habit-aware"], rows), ""]


def render_markdown_report(report):
    """Render the benchmark report dictionary as a Markdown summary."""
    score = report["score"]
    overall = score["overall"]
    false_alarms = score["false_alarms"]
    machine = report.get("machine", {})
    baseline = report.get("baseline", {})
    config = report.get("config", {})
    timing = report.get("timing", {})

    lines = ["# OS Doctor Accuracy Benchmark Report", ""]
    lines.append(f"- Generated: {report.get('generated_at', '')}")
    lines.append(
        "- Machine: {system} {release} ({machine}), {cpus} CPUs, {memory} MB RAM".format(
            system=machine.get("system", "unknown"),
            release=machine.get("release", ""),
            machine=machine.get("machine", ""),
            cpus=machine.get("cpu_count", "?"),
            memory=machine.get("total_memory_mb", "?"),
        )
    )
    lines.append(
        "- Baseline model: {name} (workload id {wid})".format(
            name=baseline.get("workload", "unknown"),
            wid=baseline.get("workload_id", "?"),
        )
    )
    lines.append(
        "- Timing: {total} s total, {warmup} s warm-up, stopped early: {early}".format(
            total=_fmt_number(timing.get("total_sec")),
            warmup=_fmt_number(timing.get("warmup_sec")),
            early="yes" if timing.get("stopped_early") else "no",
        )
    )
    if timing.get("stop_reason"):
        lines.append(f"- Stop reason: {timing['stop_reason']}")
    lines.append("")

    lines.append("## Summary")
    lines.append("")
    lines.append(
        _markdown_table(
            ["Metric", "Value"],
            [
                ["Fault runs", overall["fault_runs"]],
                ["Detected faults", overall["detected"]],
                ["Detection rate", _fmt_rate(overall["detection_rate"])],
                ["Mean time to detect", _fmt_seconds(overall["mean_time_to_detect_sec"])],
                ["Median time to detect", _fmt_seconds(overall["median_time_to_detect_sec"])],
                ["False alarms", false_alarms["false_alarms"]],
                ["Clean observation time", f"{false_alarms['clean_seconds']:.1f} s"],
                ["False alarms per hour", _fmt_number(false_alarms["false_alarms_per_hour"], 2)],
            ],
        )
    )
    lines.append("")

    lines.append("## Results by fault")
    lines.append("")
    fault_rows = []
    for fault, stats in score["per_fault"].items():
        fault_rows.append(
            [
                FAULT_LABELS.get(fault, fault),
                stats["runs"],
                stats["detected"],
                _fmt_rate(stats["detection_rate"]),
                _fmt_seconds(stats["mean_time_to_detect_sec"]),
                _fmt_seconds(stats["median_time_to_detect_sec"]),
            ]
        )
    lines.append(
        _markdown_table(
            [
                "Fault",
                "Runs",
                "Detected",
                "Detection rate",
                "Mean time to detect",
                "Median time to detect",
            ],
            fault_rows,
        )
    )
    lines.append("")

    lines.append("## Fault runs")
    lines.append("")
    run_rows = []
    for window in score["windows"]:
        run_rows.append(
            [
                FAULT_LABELS.get(window["fault"], window["fault"]),
                window.get("run", ""),
                _fmt_seconds(window["time_to_detect_sec"]) if window["detected"] else "missed",
                window["alerts_in_window"],
                f"{window['start']:.2f} - {window['end']:.2f}",
            ]
        )
    lines.append(
        _markdown_table(
            ["Fault", "Run", "Time to detect", "Alerts in window", "Fault window (epoch s)"],
            run_rows,
        )
    )
    lines.append("")

    if "habit_aware" in report:
        lines.extend(_habit_comparison(score, report["habit_aware"]["score"]))

    lines.append("## Safety limits and configuration")
    lines.append("")
    limits_rows = [
        ["Faults", ", ".join(config.get("faults", []))],
        ["Runs per fault", config.get("runs", "")],
        ["Fault duration", f"{config.get('fault_duration_sec', '')} s"],
        ["Clean period after each fault", f"{config.get('clean_duration_sec', '')} s"],
        ["Baseline clean period", f"{config.get('baseline_clean_sec', '')} s"],
        ["Detection grace period", f"{score.get('grace_seconds', '')} s"],
        ["Predictor interval", f"{config.get('predict_interval_sec', '')} s"],
        ["CPU workers", config.get("cpu_workers", "")],
        [
            "Memory cap (requested / effective)",
            f"{config.get('max_memory_mb', '')} / {config.get('effective_max_memory_mb', '')} MB",
        ],
        ["Memory growth rate", f"{config.get('memory_rate_mb_s', '')} MB/s"],
        [
            "Disk file cap (requested / effective)",
            f"{config.get('max_disk_mb', '')} / {config.get('effective_max_disk_mb', '')} MB",
        ],
        ["Disk write rate", f"{config.get('disk_rate_mb_s', '')} MB/s"],
        ["Total time limit", f"{config.get('max_total_seconds', '')} s"],
    ]
    lines.append(_markdown_table(["Setting", "Value"], limits_rows))
    lines.append("")

    lines.append("## Method")
    lines.append("")
    lines.append(
        "- The benchmark runs its own Layer 1 and Layer 2 collectors and scores "
        "them with the same feature extractor, scaler and Isolation Forest as "
        "the daemon."
    )
    lines.append(
        "- Telemetry and alerts are written to temporary SQLite databases in a "
        "temporary directory. The user's databases and process priorities are "
        "not touched."
    )
    lines.append(
        "- A fault counts as detected when the first alert falls between the "
        "fault start and the end of its grace period. Time to detect is that "
        "alert's timestamp minus the fault start."
    )
    lines.append(
        "- Alerts outside every fault window and grace period, but inside a "
        "clean period, are false alarms."
    )
    lines.append("")
    return "\n".join(lines)
