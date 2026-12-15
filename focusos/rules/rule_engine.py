"""Deterministic rule engine for process-level resource attribution and evaluation."""

from __future__ import annotations

import math
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import config
from focusos.attribution import (
    compute_cpu_attribution,
    compute_evidence_score,
    compute_ram_attribution,
    compute_workload_score,
)
from focusos.kernel import get_rust_kernel
from focusos.rules.process_vocab import (
    WORKLOAD_BUCKETS,
    is_protected_process,
    match_process_to_bucket,
)


def _finite_float(val, default: float = 0.0) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _extract_proc_ram_mb(proc: dict) -> float:
    ram_mb = _finite_float(
        proc.get("memory_rss_mb")
        if proc.get("memory_rss_mb") is not None
        else (proc.get("rss_mb") or 0.0),
        0.0,
    )
    if ram_mb <= 0.0:
        mem_info = proc.get("memory_info")
        if isinstance(mem_info, dict):
            ram_mb = _finite_float(mem_info.get("rss", 0.0), 0.0) / (1024 * 1024)
        elif hasattr(mem_info, "rss"):
            ram_mb = _finite_float(mem_info.rss, 0.0) / (1024 * 1024)
    return max(0.0, ram_mb)


def evaluate(
    processes: list[dict],
    system_metrics: dict,
    persistence_ratios: dict[str, float] | None = None,
) -> dict:
    """Evaluates process snapshot and system metrics against deterministic rules across all buckets.

    Args:
        processes: List of process dicts containing 'name', 'pid', 'cpu_percent', 'memory_rss_mb'.
        system_metrics: Dict with system-level metrics like 'cpu_usage_percent', 'memory_used', 'core_count'.
        persistence_ratios: Optional per-bucket 8-cycle temporal persistence ratios in [0.0, 1.0].

    Returns:
        Dict mapping workload bucket names to evaluation results.
    """
    system_cpu = max(0.1, _finite_float(system_metrics.get("cpu_usage_percent", 0.0), 0.0))
    try:
        import psutil
        total_cores = int(system_metrics.get("core_count") or psutil.cpu_count() or 1)
    except Exception:
        total_cores = int(system_metrics.get("core_count") or 1)

    system_ram_mb = _finite_float(system_metrics.get("memory_used", 0.0), 0.0)
    if system_ram_mb <= 0.0 and "memory_percent" in system_metrics:
        system_ram_mb = _finite_float(system_metrics.get("memory_percent", 0.0), 0.0) * 100.0
    system_ram_mb = max(1.0, system_ram_mb)

    buckets = {
        b: {"cpu_sum": 0.0, "ram_sum": 0.0, "active_cpu_count": 0, "procs": []}
        for b in WORKLOAD_BUCKETS.keys()
    }
    unknown_procs = []

    cpu_threshold = max(0.0, _finite_float(getattr(config, "RULE_CPU_ACTIVE_THRESHOLD", 2.0), 2.0))
    ram_threshold = max(0.0, _finite_float(getattr(config, "RULE_RAM_ACTIVE_THRESHOLD", 150.0), 150.0))
    if ram_threshold <= 1.0 and system_ram_mb > 1.0:
        ram_threshold = (
            (ram_threshold / 100.0) * system_ram_mb
            if ram_threshold > 0.05
            else ram_threshold * system_ram_mb
        )

    attribution_threshold = _finite_float(getattr(config, "RULE_ATTRIBUTION_THRESHOLD", 0.40), 0.40)
    min_evidence_score = _finite_float(getattr(config, "RULE_MIN_EVIDENCE_SCORE", 1.5), 1.5)
    history_len = max(1, int(getattr(config, "RULE_HISTORY_LEN", 8)))

    valid_procs = [p for p in processes if isinstance(p, dict)]
    rk = get_rust_kernel()

    if rk is not None and valid_procs:
        names = [str(p.get("name") or "") for p in valid_procs]
        cpus = [
            max(0.0, _finite_float(p.get("cpu_percent") if p.get("cpu_percent") is not None else (p.get("cpu") or 0.0), 0.0))
            for p in valid_procs
        ]
        rams = [_extract_proc_ram_mb(p) for p in valid_procs]
        classifications = rk.classify_process_snapshot_rs(
            names, cpus, rams, cpu_threshold, ram_threshold
        )
        for proc, name, cpu, ram_mb, (is_prot, matched_bucket, is_rel) in zip(
            valid_procs, names, cpus, rams, classifications
        ):
            if is_prot or not is_rel:
                continue
            entry = {
                "pid": proc.get("pid"),
                "name": name,
                "cpu_percent": cpu,
                "memory_rss_mb": ram_mb,
            }
            if matched_bucket:
                buckets[matched_bucket]["cpu_sum"] += cpu
                buckets[matched_bucket]["ram_sum"] += ram_mb
                if cpu >= cpu_threshold:
                    buckets[matched_bucket]["active_cpu_count"] += 1
                buckets[matched_bucket]["procs"].append(entry)
            elif cpu >= cpu_threshold:
                unknown_procs.append(entry)
    else:
        for proc in valid_procs:
            name = str(proc.get("name") or "")
            if is_protected_process(name):
                continue

            cpu = max(
                0.0,
                _finite_float(
                    proc.get("cpu_percent")
                    if proc.get("cpu_percent") is not None
                    else (proc.get("cpu") or 0.0),
                    0.0,
                ),
            )
            ram_mb = _extract_proc_ram_mb(proc)
            matched_bucket = match_process_to_bucket(name)

            if cpu >= cpu_threshold or ram_mb >= ram_threshold:
                entry = {
                    "pid": proc.get("pid"),
                    "name": name,
                    "cpu_percent": cpu,
                    "memory_rss_mb": ram_mb,
                }
                if matched_bucket:
                    buckets[matched_bucket]["cpu_sum"] += cpu
                    buckets[matched_bucket]["ram_sum"] += ram_mb
                    if cpu >= cpu_threshold:
                        buckets[matched_bucket]["active_cpu_count"] += 1
                    buckets[matched_bucket]["procs"].append(entry)
                elif cpu >= cpu_threshold:
                    unknown_procs.append(entry)

    w_cpu = _finite_float(getattr(config, "RULE_SCORE_WEIGHT_CPU", 0.55), 0.55)
    w_ram = _finite_float(getattr(config, "RULE_SCORE_WEIGHT_RAM", 0.20), 0.20)
    w_ev = _finite_float(getattr(config, "RULE_SCORE_WEIGHT_EVIDENCE", 0.15), 0.15)
    w_pers = _finite_float(getattr(config, "RULE_SCORE_WEIGHT_PERSISTENCE", 0.10), 0.10)
    weights = {"cpu": w_cpu, "ram": w_ram, "evidence": w_ev, "persistence": w_pers}

    results = {}

    def _resolve_persistence(bucket_name: str, proc_count: int) -> float:
        if persistence_ratios is not None:
            return min(1.0, max(0.0, _finite_float(persistence_ratios.get(bucket_name, 0.0), 0.0)))
        return (1.0 / history_len) if proc_count > 0 else 0.0

    for bucket, data in buckets.items():
        count = len(data["procs"])
        active_count = data["active_cpu_count"]
        p_ratio = _resolve_persistence(bucket, active_count)
        if rk is not None:
            metrics = rk.evaluate_bucket_metrics_rs(
                bucket,
                float(data["cpu_sum"]),
                float(data["ram_sum"]),
                int(count),
                system_cpu,
                system_ram_mb,
                int(total_cores),
                p_ratio,
                w_cpu,
                w_ram,
                w_ev,
                w_pers,
                attribution_threshold,
                min_evidence_score,
                active_proc_count=int(active_count),
            )
            metrics["matched_processes"] = data["procs"]
            results[bucket] = metrics
        else:
            cpu_attr = compute_cpu_attribution(data["cpu_sum"], system_cpu, total_cores=total_cores)
            ram_attr = compute_ram_attribution(data["ram_sum"], system_ram_mb)
            evidence = compute_evidence_score(active_count, bucket)
            score = compute_workload_score(cpu_attr, ram_attr, evidence, persistence_ratio=p_ratio, weights=weights)
            results[bucket] = {
                "cpu_attribution": cpu_attr,
                "ram_attribution": ram_attr,
                "evidence_score": evidence,
                "persistence_ratio": round(p_ratio, 4),
                "score": score,
                "qualified": bool(cpu_attr >= attribution_threshold or evidence >= min_evidence_score),
                "process_count": count,
                "matched_processes": data["procs"],
            }

    if unknown_procs:
        unk_count = len(unknown_procs)
        unk_cpu_sum = sum(p["cpu_percent"] for p in unknown_procs)
        unk_ram_sum = sum(p["memory_rss_mb"] for p in unknown_procs)
        p_ratio = _resolve_persistence("UNKNOWN", unk_count)
        cpu_attr = compute_cpu_attribution(unk_cpu_sum, system_cpu, total_cores=total_cores)
        ram_attr = compute_ram_attribution(unk_ram_sum, system_ram_mb)
        evidence = compute_evidence_score(unk_count, "UNKNOWN")
        score = compute_workload_score(cpu_attr, ram_attr, evidence, persistence_ratio=p_ratio, weights=weights)

        results["UNKNOWN"] = {
            "cpu_attribution": cpu_attr,
            "ram_attribution": ram_attr,
            "evidence_score": evidence,
            "persistence_ratio": round(p_ratio, 4),
            "score": score,
            "qualified": bool(cpu_attr >= attribution_threshold or evidence >= min_evidence_score),
            "process_count": unk_count,
            "matched_processes": unknown_procs,
        }

    return results
