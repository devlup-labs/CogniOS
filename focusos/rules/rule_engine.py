"""Deterministic rule engine for process-level resource attribution and evaluation."""

import sys
import os
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import psutil

import config
from focusos.rules.process_vocab import (
    match_process_to_bucket,
    WORKLOAD_BUCKETS,
    is_protected_process,
    is_weak_signal,
)
from focusos.attribution import (
    compute_cpu_attribution,
    compute_ram_attribution,
    compute_evidence_score,
    compute_workload_score,
)


# Trailing separator so a sibling folder such as <root>-old does not match
_PROJECT_ROOT = os.path.join(os.path.normcase(os.path.dirname(os.path.abspath(config.__file__))), "").lower()


def _is_cognios_process(proc: dict, cache: dict) -> bool:
    """Returns True if the process is part of CogniOS itself (daemon, launcher or dashboard).

    The launcher and dashboard run as a plain Python interpreter, so the name is not enough;
    they are recognised by pid or command line.
    """
    pid = proc.get("pid")
    if pid is not None and pid == os.getpid():
        return True
    if pid in cache:
        return cache[pid]

    cmdline = proc.get("cmdline")
    # psutil.Process(None) means the current process, so never look up a missing pid
    if cmdline is None and pid is not None:
        try:
            cmdline = psutil.Process(pid).cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            cmdline = None

    text = (cmdline if isinstance(cmdline, str) else " ".join(cmdline or [])).lower()
    is_own = "cognios" in text or _PROJECT_ROOT in text
    if pid is not None:
        cache[pid] = is_own
    return is_own


def evaluate(processes: list[dict], system_metrics: dict) -> dict:
    """Evaluates process snapshot and system metrics against deterministic rules.
    
    CogniOS's own processes are ignored. Weak CODING signals (shells, interpreters,
    terminals) count only at or above RULE_WEAK_SIGNAL_CPU_THRESHOLD, whatever their RAM.

    Args:
        processes: List of process dicts containing 'name', 'pid', 'cpu_percent', 'memory_rss_mb' (or 'memory_info').
            An optional 'cmdline' avoids a psutil lookup when checking for CogniOS's own processes.
        system_metrics: Dict with system-level metrics like 'cpu_usage_percent', 'memory_used'.
        
    Returns:
        Dict mapping workload bucket names to evaluation results:
        {
            "COMPILATION": {
                "cpu_attribution": float,
                "ram_attribution": float,
                "evidence_score": float,
                "score": float,
                "process_count": int,
                "matched_processes": list[dict]
            }, ...
        }
    """
    system_cpu = max(0.1, float(system_metrics.get("cpu_usage_percent", 0.0)))
    try:
        total_cores = int(system_metrics.get("core_count") or psutil.cpu_count() or 1)
    except Exception:
        total_cores = int(system_metrics.get("core_count") or 1)
    
    # System RAM used in MB
    system_ram_mb = float(system_metrics.get("memory_used", 0.0))
    if system_ram_mb <= 0.0 and "memory_percent" in system_metrics:
        # Fallback approximation if MB not present
        system_ram_mb = float(system_metrics.get("memory_percent", 0.0)) * 100.0

    system_ram_mb = max(1.0, system_ram_mb)

    # Initialize bucket metrics accumulator
    buckets = {
        b: {"cpu_sum": 0.0, "ram_sum": 0.0, "procs": []}
        for b in WORKLOAD_BUCKETS.keys()
    }
    
    unknown_procs = []

    cpu_threshold = getattr(config, "RULE_CPU_ACTIVE_THRESHOLD", 2.0)
    ram_threshold = getattr(config, "RULE_RAM_ACTIVE_THRESHOLD", 150.0)
    if ram_threshold <= 1.0 and system_ram_mb > 1.0:
        # Backward-compatibility: if configured as percentage/ratio <= 1.0, scale to system MB
        ram_threshold = (ram_threshold / 100.0) * system_ram_mb if ram_threshold > 0.05 else ram_threshold * system_ram_mb

    weak_cpu_threshold = getattr(config, "RULE_WEAK_SIGNAL_CPU_THRESHOLD", 10.0)
    own_process_cache = {}

    for proc in processes:
        if not isinstance(proc, dict):
            continue

        name = proc.get("name", "")
        if is_protected_process(name):
            continue

        matched_bucket = match_process_to_bucket(name)
        weak_signal = matched_bucket == "CODING" and is_weak_signal(name)

        # Known apps (an editor or compiler) are the user's work even on a CogniOS folder
        if (matched_bucket is None or weak_signal) and _is_cognios_process(proc, own_process_cache):
            continue

        cpu = float(proc.get("cpu_percent") if proc.get("cpu_percent") is not None else (proc.get("cpu") or 0.0))
        
        # Handle RAM info formats (MB float, rss_mb, or psutil struct/dict)
        ram_mb = float(proc.get("memory_rss_mb") if proc.get("memory_rss_mb") is not None else (proc.get("rss_mb") or 0.0))
        if ram_mb <= 0.0:
            mem_info = proc.get("memory_info")
            if isinstance(mem_info, dict):
                ram_mb = float(mem_info.get("rss", 0.0)) / (1024 * 1024)
            elif hasattr(mem_info, "rss"):
                ram_mb = float(mem_info.rss) / (1024 * 1024)
        
        # Idle shell/interpreter: no CODING evidence, and not UNKNOWN either (that would block IDLE)
        if weak_signal and cpu < weak_cpu_threshold:
            continue

        # Relevance filter: process must meet CPU/RAM threshold or be an explicit vocab match
        if cpu >= cpu_threshold or ram_mb >= ram_threshold or matched_bucket is not None:
            if matched_bucket:
                buckets[matched_bucket]["cpu_sum"] += cpu
                buckets[matched_bucket]["ram_sum"] += ram_mb
                buckets[matched_bucket]["procs"].append({
                    "pid": proc.get("pid"),
                    "name": name,
                    "cpu_percent": cpu,
                    "memory_rss_mb": ram_mb,
                })
            elif cpu >= cpu_threshold:
                unknown_procs.append({
                    "pid": proc.get("pid"),
                    "name": name,
                    "cpu_percent": cpu,
                    "memory_rss_mb": ram_mb,
                })

    results = {}

    for bucket, data in buckets.items():
        count = len(data["procs"])
        cpu_attr = compute_cpu_attribution(data["cpu_sum"], system_cpu, total_cores=total_cores)
        ram_attr = compute_ram_attribution(data["ram_sum"], system_ram_mb)
        evidence = compute_evidence_score(count, bucket)
        score = compute_workload_score(cpu_attr, ram_attr, evidence)

        results[bucket] = {
            "cpu_attribution": cpu_attr,
            "ram_attribution": ram_attr,
            "evidence_score": evidence,
            "score": score,
            "process_count": count,
            "matched_processes": data["procs"],
        }

    # Handle UNKNOWN workload category if unknown active processes exist
    if unknown_procs:
        unk_cpu_sum = sum(p["cpu_percent"] for p in unknown_procs)
        unk_ram_sum = sum(p["memory_rss_mb"] for p in unknown_procs)
        cpu_attr = compute_cpu_attribution(unk_cpu_sum, system_cpu, total_cores=total_cores)
        ram_attr = compute_ram_attribution(unk_ram_sum, system_ram_mb)
        evidence = compute_evidence_score(len(unknown_procs), "UNKNOWN")
        score = compute_workload_score(cpu_attr, ram_attr, evidence)

        results["UNKNOWN"] = {
            "cpu_attribution": cpu_attr,
            "ram_attribution": ram_attr,
            "evidence_score": evidence,
            "score": score,
            "process_count": len(unknown_procs),
            "matched_processes": unknown_procs,
        }

    return results


if __name__ == "__main__":
    sample_procs = [
        {"pid": 101, "name": "gcc", "cpu_percent": 45.0, "memory_rss_mb": 200.0},
        {"pid": 102, "name": "cc1plus", "cpu_percent": 30.0, "memory_rss_mb": 150.0},
        {"pid": 103, "name": "chrome", "cpu_percent": 5.0, "memory_rss_mb": 800.0},
    ]
    sample_sys_1 = {"cpu_usage_percent": 85.0, "memory_used": 4000.0, "core_count": 1}
    eval_res_1 = evaluate(sample_procs, sample_sys_1)
    assert "COMPILATION" in eval_res_1
    comp_1 = eval_res_1["COMPILATION"]
    assert comp_1["process_count"] == 2
    assert comp_1["cpu_attribution"] == round(75.0 / 85.0, 4)

    sample_sys_16 = {"cpu_usage_percent": 85.0, "memory_used": 4000.0, "core_count": 16}
    eval_res_16 = evaluate(sample_procs, sample_sys_16)
    comp_16 = eval_res_16["COMPILATION"]
    assert comp_16["cpu_attribution"] == round((75.0 / 16.0) / 85.0, 4)

    print(f"[✔] rule_engine evaluation passed successfully. COMPILATION score: {comp_1['score']}")
