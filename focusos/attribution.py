"""Resource attribution and workload scoring math (implemented in the Rust kernel)."""

from __future__ import annotations

import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from focusos.kernel import require_rust_kernel


def compute_cpu_attribution(
    bucket_cpu_sum: float,
    system_cpu_used: float,
    total_cores: int = 1,
    denominator: str = "active_load",
) -> float:
    """Calculates CPU Resource Attribution Score via the Rust kernel."""
    rk = require_rust_kernel()
    return float(
        rk.compute_cpu_attribution_rs(
            float(bucket_cpu_sum),
            float(system_cpu_used),
            int(total_cores),
            str(denominator),
        )
    )


def compute_ram_attribution(
    bucket_rss_mb: float,
    system_rss_used_mb: float,
    denominator: str = "used_memory",
) -> float:
    """Calculates RAM Resource Attribution Score via the Rust kernel."""
    rk = require_rust_kernel()
    return float(
        rk.compute_ram_attribution_rs(
            float(bucket_rss_mb),
            float(system_rss_used_mb),
            str(denominator),
        )
    )


def compute_evidence_score(matched_proc_count: int, bucket: str) -> float:
    """Calculates process identity evidence score via the Rust kernel."""
    return float(require_rust_kernel().compute_evidence_score_rs(int(matched_proc_count), str(bucket)))


def compute_persistence_ratio(
    active_cycles: int,
    window_size: int = getattr(config, "PERSISTENCE_WINDOW", 8),
) -> float:
    """Calculates rolling persistence ratio via the Rust kernel."""
    return float(
        require_rust_kernel().compute_persistence_ratio_rs(int(active_cycles), int(window_size))
    )


def compute_workload_score(
    cpu_attr: float,
    ram_attr: float,
    evidence_score: float,
    persistence_ratio: float = 1.0,
    weights: dict | None = None,
) -> float:
    """Calculates multi-dimensional Workload Dominance Score via the Rust kernel."""
    if weights is None:
        w_cpu = float(getattr(config, "RULE_SCORE_WEIGHT_CPU", 0.55))
        w_ram = float(getattr(config, "RULE_SCORE_WEIGHT_RAM", 0.20))
        w_ev = float(getattr(config, "RULE_SCORE_WEIGHT_EVIDENCE", 0.15))
        w_pers = float(getattr(config, "RULE_SCORE_WEIGHT_PERSISTENCE", 0.10))
    else:
        w_cpu = float(weights["cpu"])
        w_ram = float(weights["ram"])
        w_ev = float(weights["evidence"])
        w_pers = float(weights["persistence"])

    rk = require_rust_kernel()
    return float(
        rk.compute_workload_score_rs(
            float(cpu_attr),
            float(ram_attr),
            float(evidence_score),
            float(persistence_ratio),
            w_cpu,
            w_ram,
            w_ev,
            w_pers,
        )
    )


if __name__ == "__main__":
    assert compute_cpu_attribution(60.0, 80.0, total_cores=1) == 0.75
    assert compute_cpu_attribution(60.0, 80.0, total_cores=16) == round((60.0 / 16.0) / 80.0, 4)
    assert compute_cpu_attribution(0.0, 0.0) == 0.0
    assert compute_cpu_attribution(100.0, 80.0, total_cores=1) == 1.0
    assert compute_ram_attribution(2000.0, 8000.0) == 0.25
    assert compute_evidence_score(3, "COMPILATION") == 3.0
    assert compute_workload_score(0.0, 0.0, 0.0, 1.0) == 0.0
    score = compute_workload_score(0.75, 0.25, 3.0, 1.0)
    assert 0.0 <= score <= 1.0
    print(f"[✔] attribution math tests passed successfully (sample score: {score}).")
