"""One place that turns an OS Doctor alert into a title, a plain cause and an action.

The text depends on the rule or feature AND the direction it moved, and the culprit is
chosen from the resource that is actually under stress (never "top CPU process" for a
disk stall). Optional LLM polishing may only rephrase `cause` and `suggested_action`.
"""

from __future__ import annotations

# (feature, direction) -> (title, cause, suggested action)
EXPLANATIONS: dict[tuple[str, str], tuple[str, str, str]] = {
    ("nr_running_per_core", "high"): (
        "CPU run queue saturated",
        "More tasks are ready to run than the CPU cores can serve, so everything waits its turn.",
        "Find the busiest processes with `htop` (sort by CPU) and pause or lower the priority of the heaviest one.",
    ),
    ("involuntary_context_switch_rate", "high"): (
        "Context switch storm",
        "The scheduler is preempting tasks very often, which wastes CPU time on switching instead of work.",
        "Close or restart the busiest application; check `pidstat -w 1` for the process switching most.",
    ),
    ("uninterruptible_d_state_count", "high"): (
        "Tasks blocked on disk I/O",
        "Several processes are stuck in uninterruptible sleep, usually waiting for a slow or failing disk or network mount.",
        "Check `iostat -x 1` and `dmesg | tail` for disk errors, and unmount any hung network share.",
    ),
    ("cpu_usage_percent", "high"): (
        "High CPU utilization",
        "The CPU is busy far above what is normal for this machine.",
        "Open `htop`, sort by CPU, and stop or restart the process using the most.",
    ),
    ("cpu_usage_percent_gradient", "high"): (
        "CPU usage jumped",
        "CPU usage rose very quickly compared with a moment ago.",
        "Check which process started recently with `htop` (sort by CPU).",
    ),
    ("cpu_iowait_time", "high"): (
        "CPU waiting on disk",
        "The CPU is idle because it is waiting for disk reads or writes to finish.",
        "Check `iotop -o` to see which process is reading or writing the most.",
    ),
    ("cpu_psi_some_avg10", "high"): (
        "CPU pressure",
        "Tasks are spending a noticeable share of time waiting for a free CPU (kernel pressure stall information).",
        "Reduce parallel jobs (for example lower `make -j`) or close heavy applications.",
    ),
    ("memory_percent", "high"): (
        "Memory almost full",
        "Used memory is far above what is normal for this machine, leaving little room for caches.",
        "Close the largest applications (`htop`, sort by memory) before the system starts swapping.",
    ),
    ("memory_percent_gradient", "high"): (
        "Memory usage growing fast",
        "Memory use is climbing quickly, which can be a leak or a large job starting.",
        "Check which process is growing with `htop` (sort by memory) and restart it if it keeps growing.",
    ),
    ("memory_psi_full_avg10", "high"): (
        "Memory pressure stall",
        "All tasks were stalled at times waiting for memory to be freed. The machine feels frozen in these moments.",
        "Close large applications now; if it repeats, add swap or RAM.",
    ),
    ("direct_reclaim_rate", "high"): (
        "Memory reclaimed under pressure",
        "Programs are being forced to wait while the kernel frees memory for them.",
        "Close large applications and check `free -h` for available memory.",
    ),
    ("major_page_fault_rate", "high"): (
        "Heavy paging from disk",
        "Programs keep reading memory pages back from disk, which is very slow.",
        "Close large applications; check `free -h` and `vmstat 1` for swap activity.",
    ),
    ("swap_out_rate", "high"): (
        "Swapping to disk",
        "The system is moving memory pages out to disk because RAM is full.",
        "Close large applications; check `free -h` and consider more RAM.",
    ),
    ("disk_read_mb_s", "high"): (
        "Heavy disk reads",
        "Disk read throughput is far above normal.",
        "Check `iotop -o` to see which process is reading so much.",
    ),
    ("disk_write_mb_s", "high"): (
        "Heavy disk writes",
        "Disk write throughput is far above normal.",
        "Check `iotop -o` to see which process is writing so much.",
    ),
    ("io_latency", "high"): (
        "Slow disk responses",
        "Each disk request is taking much longer than usual to complete.",
        "Check `iostat -x 1` for a saturated disk and `dmesg | tail` for disk errors.",
    ),
    ("io_psi_some_avg10", "high"): (
        "Disk I/O pressure",
        "Tasks are waiting for the disk (kernel pressure stall information).",
        "Check `iotop -o` and pause the process doing the heaviest disk work.",
    ),
    ("io_psi_full_avg10", "high"): (
        "Severe disk I/O stall",
        "At times every task was waiting for the disk, so the machine felt frozen.",
        "Check `iotop -o` and `dmesg | tail`; stop the process doing the heaviest disk work.",
    ),
    ("open_fds_gradient", "high"): (
        "Open file handles growing",
        "A process is opening files or sockets faster than it closes them, which can end in a crash.",
        "Restart the process shown; watch `ls /proc/<pid>/fd | wc -l` to confirm it keeps growing.",
    ),
    ("thread_count_gradient", "high"): (
        "Thread count growing",
        "A process keeps creating threads without ending them.",
        "Restart the process shown and report the leak to its developers.",
    ),
    ("zombie_process_count", "high"): (
        "Zombie processes piling up",
        "Finished child processes are not being cleaned up by their parent.",
        "Restart the parent process (see `ps -eo stat,ppid,pid,comm | grep Z`).",
    ),
    ("cpu_frequency_deviation", "low"): (
        "CPU slowed down",
        "The CPU is running well below its normal clock speed, usually because of heat or a power limit.",
        "Check `sensors` for temperatures, clean fans and vents, and make sure the laptop is plugged in.",
    ),
    ("cpu_frequency_deviation", "high"): (
        "CPU boosting above its usual speed",
        "The CPU is running faster than usual. This is normal turbo behaviour and not a problem.",
        "No action needed.",
    ),
    ("thermal_throttling_events", "high"): (
        "CPU overheating",
        "The CPU lowered its speed to protect itself from heat.",
        "Check `sensors`, clean fans and vents, and reduce heavy work until it cools down.",
    ),
    ("tcp_retrans_rate", "high"): (
        "Network packet loss",
        "Many network packets have to be sent again, which points to a poor connection.",
        "Move closer to the router or use a cable, and check the VPN or Wi-Fi signal.",
    ),
}

# Which resource a feature belongs to decides where the culprit comes from.
FEATURE_DOMAIN: dict[str, str] = {
    "nr_running_per_core": "cpu", "involuntary_context_switch_rate": "cpu",
    "cpu_usage_percent": "cpu", "cpu_usage_percent_gradient": "cpu", "cpu_psi_some_avg10": "cpu",
    "memory_percent": "memory", "memory_percent_gradient": "memory", "memory_psi_full_avg10": "memory",
    "direct_reclaim_rate": "memory", "major_page_fault_rate": "memory", "swap_out_rate": "memory",
    "uninterruptible_d_state_count": "io", "cpu_iowait_time": "io", "disk_read_mb_s": "io",
    "disk_write_mb_s": "io", "io_latency": "io", "io_psi_some_avg10": "io", "io_psi_full_avg10": "io",
    "open_fds_gradient": "leak", "thread_count_gradient": "leak", "zombie_process_count": "leak",
    "cpu_frequency_deviation": "thermal", "thermal_throttling_events": "thermal",
    "tcp_retrans_rate": "network",
}

NOT_AN_ALERT = {("cpu_frequency_deviation", "high")}


def primary_trigger(payload: dict) -> tuple[str, str] | None:
    """Return (feature, direction) of the most important trigger in an alert payload."""
    for item in payload.get("guardrails") or []:
        feature = item.get("feature")
        if feature:
            return feature, "low" if item.get("comparator") == "<=" else "high"
    for item in payload.get("learned_deviations") or []:
        feature = item.get("feature")
        if feature:
            return feature, "low" if float(item.get("z", 1.0)) < 0 else "high"
    # Older alerts: the feature with the largest scaled deviation.
    scaled = payload.get("scaled") or {}
    best = None
    for name, value in scaled.items():
        try:
            v = float(value)
        except (TypeError, ValueError):
            continue
        if name in FEATURE_DOMAIN and (best is None or abs(v) > abs(best[1])):
            best = (name, v)
    if best:
        return best[0], "low" if best[1] < 0 else "high"
    return None


def select_culprit(feature: str, payload: dict, metadata: dict) -> dict | None:
    """Pick the process that matches the stressed resource, or None when none applies."""
    domain = FEATURE_DOMAIN.get(feature)
    if domain == "io":
        return payload.get("culprit") or None
    if domain == "cpu":
        prefix, peak = "cpu_1", "cpu_1_cpu_peak"
    elif domain in ("memory", "leak"):
        prefix, peak = "ram_1", "ram_1_peak"
    else:
        return None
    name = metadata.get(f"{prefix}_name")
    if not name or str(name).strip().lower() in ("", "0", "none", "idle", "nan"):
        return None
    return {"name": str(name), "pid": metadata.get(f"{prefix}_pid"), "value": metadata.get(peak)}


def explain(payload: dict, metadata: dict) -> dict:
    """Return {issue, cause, suggested_action, culprit, feature, direction}."""
    trigger = primary_trigger(payload)
    if trigger is None or (trigger[0], trigger[1]) not in EXPLANATIONS:
        return {
            "issue": "Unclassified anomaly",
            "cause": "OS Doctor saw unusual system behaviour but could not match it to a known cause.",
            "suggested_action": "Check `htop` and `dmesg | tail`.",
            "culprit": None, "feature": trigger[0] if trigger else None,
            "direction": trigger[1] if trigger else None,
        }
    feature, direction = trigger
    title, cause, action = EXPLANATIONS[trigger]
    culprit = select_culprit(feature, payload, metadata or {})
    if culprit:
        pid = f" (PID {culprit['pid']})" if culprit.get("pid") not in (None, "") else ""
        cause = f"{cause} Most likely process: {culprit['name']}{pid}."
    return {"issue": title, "cause": cause, "suggested_action": action,
            "culprit": culprit, "feature": feature, "direction": direction}
