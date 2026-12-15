""" featuring raw data to useful data."""
import atexit
import sqlite3
import json
import math
import os
import sys
import time
import numpy as np
import pandas as pd

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
from config import DB_PATH
from focusos.kernel import get_rust_kernel
from utils.helpers import ReadOnlySqlitePool, contiguous_suffix_start_index, to_utc_epoch

MAX_SYS_GAP_SEC = 5.0
MAX_PROC_GAP_SEC = 15.0
MAX_PROC_LAG_SEC = 15.0
MAX_SESSION_STALE_SEC = 15.0

# The 24 features OS Doctor works on, in a FIXED order shared by the feature
# builder, the rule guardrails and the learned-baseline detector.
ML_FEATURES = [
    # A. scheduler / CPU contention
    "nr_running_per_core",
    "involuntary_context_switch_rate",
    "uninterruptible_d_state_count",
    # B. CPU
    "cpu_usage_percent",
    "cpu_usage_percent_gradient",
    "cpu_iowait_time",              # NOTE: percent of CPU time in iowait, not seconds since boot
    "cpu_psi_some_avg10",
    # C. memory
    "memory_percent",
    "memory_percent_gradient",
    "memory_psi_full_avg10",
    "direct_reclaim_rate",
    "major_page_fault_rate",
    "swap_out_rate",
    # D. storage / I/O
    "disk_read_mb_s",
    "disk_write_mb_s",
    "io_latency",
    "io_psi_some_avg10",
    "io_psi_full_avg10",
    # E. resource leaks
    "open_fds_gradient",
    "thread_count_gradient",
    "zombie_process_count",
    # F. hardware / thermal
    "cpu_frequency_deviation",
    "thermal_throttling_events",
    # G. network
    "tcp_retrans_rate",
]

# Linux /proc-derived ML features that must not be NULL when exporting baselines.
PROC_ML_FEATURES = (
    "nr_running_per_core",
    "involuntary_context_switch_rate",
    "uninterruptible_d_state_count",
    "cpu_iowait_time",
    "cpu_psi_some_avg10",
    "memory_psi_full_avg10",
    "direct_reclaim_rate",
    "major_page_fault_rate",
    "io_psi_some_avg10",
    "io_psi_full_avg10",
    "open_fds_gradient",
    "tcp_retrans_rate",
)

# Fault counters that remain zero at rest on healthy Linux hosts.
ZERO_AT_REST_FEATURES = (
    "uninterruptible_d_state_count",
    "memory_psi_full_avg10",
    "direct_reclaim_rate",
    "swap_out_rate",
    "io_psi_full_avg10",
    "zombie_process_count",
    "thermal_throttling_events",
)

# Continuous Linux features expected to vary across healthy ticks and receive positive tree splits.
CONTINUOUS_LINUX_FEATURES = tuple(
    feat for feat in ML_FEATURES if feat not in ZERO_AT_REST_FEATURES
)

# Host-dependent steady-state resource features calibrated via rolling healthy IQR windows.
HOST_CALIBRATED_FEATURES = (
    "cpu_usage_percent",
    "memory_percent",
    "nr_running_per_core",
    "involuntary_context_switch_rate",
    "disk_read_mb_s",
    "disk_write_mb_s",
    "io_latency",
)

# Deterministic Linux kernel guardrail thresholds: feature -> (comparator, threshold).
# Catches zero-at-rest kernel stalls, pressure stalls, resource leaks, thermal throttling,
# and single-feature faults regardless of any learned baseline.
KERNEL_GUARDRAIL_THRESHOLDS = {
    "uninterruptible_d_state_count":   ("ge", 2.0),
    "memory_percent":                  ("ge", 93.0),
    "memory_psi_full_avg10":           ("ge", 2.0),
    "direct_reclaim_rate":             ("ge", 10.0),
    "swap_out_rate":                   ("ge", 2.0),
    "io_psi_full_avg10":               ("ge", 5.0),
    "zombie_process_count":            ("ge", 5.0),
    "thermal_throttling_events":       ("ge", 1.0),
    "nr_running_per_core":             ("ge", 4.0),
    "involuntary_context_switch_rate": ("ge", 12000.0),
    "cpu_iowait_time":                 ("ge", 20.0),
    "cpu_psi_some_avg10":              ("ge", 25.0),
    "major_page_fault_rate":           ("ge", 25.0),
    "io_psi_some_avg10":               ("ge", 20.0),
    "open_fds_gradient":               ("ge", 25.0),
    "cpu_frequency_deviation":         ("le", -600.0),
    "tcp_retrans_rate":                ("ge", 5.0),
}


def _extract_raw_feature_row_dict(raw_features) -> dict:
    if isinstance(raw_features, pd.DataFrame):
        return raw_features.iloc[0].to_dict() if not raw_features.empty else {}
    if isinstance(raw_features, pd.Series):
        return raw_features.to_dict()
    return dict(raw_features or {})


def _row_dict_to_ml_vector(row: dict) -> list[float]:
    vec: list[float] = []
    for feat in ML_FEATURES:
        raw_val = row.get(feat, 0.0)
        if raw_val is None or isinstance(raw_val, bool):
            vec.append(0.0)
            continue
        try:
            fval = float(raw_val)
        except (TypeError, ValueError):
            vec.append(0.0)
            continue
        vec.append(fval if math.isfinite(fval) else 0.0)
    return vec


def _evaluate_kernel_guardrails_py(row: dict, *, thermal_context_active: bool = False) -> dict:
    try:
        thermal_events = float(row.get("thermal_throttling_events") or 0.0)
    except (TypeError, ValueError):
        thermal_events = 0.0
    if not math.isfinite(thermal_events):
        thermal_events = 0.0
    try:
        cpu_usage = float(row.get("cpu_usage_percent") or 0.0)
    except (TypeError, ValueError):
        cpu_usage = 0.0
    if not math.isfinite(cpu_usage):
        cpu_usage = 0.0

    violations = []
    for feat, (op, thresh) in KERNEL_GUARDRAIL_THRESHOLDS.items():
        if (
            feat == "cpu_frequency_deviation"
            and thermal_events < 1.0
            and cpu_usage < 50.0
            and not thermal_context_active
        ):
            # Ignore routine DVFS downclocking during low-load idle cooldown when thermal_throttling_events == 0.
            continue
        raw_val = row.get(feat, 0.0)
        try:
            val = float(raw_val) if raw_val is not None else 0.0
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue

        if op == "ge" and val >= thresh:
            ratio = val / max(abs(thresh), 1e-9)
            violations.append({
                "feature": feat,
                "value": round(val, 4),
                "comparator": ">=",
                "threshold": thresh,
                "ratio": round(ratio, 4),
            })
        elif op == "le" and val <= thresh:
            ratio = abs(val) / max(abs(thresh), 1e-9)
            violations.append({
                "feature": feat,
                "value": round(val, 4),
                "comparator": "<=",
                "threshold": thresh,
                "ratio": round(ratio, 4),
            })

    # Combined single D-state task + elevated I/O stall/wait check
    try:
        d_state = float(row.get("uninterruptible_d_state_count") or 0.0)
        io_psi_some = float(row.get("io_psi_some_avg10") or 0.0)
        iowait = float(row.get("cpu_iowait_time") or 0.0)
        if not math.isfinite(d_state):
            d_state = 0.0
        if not math.isfinite(io_psi_some):
            io_psi_some = 0.0
        if not math.isfinite(iowait):
            iowait = 0.0
        if (
            d_state >= 1.0
            and (io_psi_some >= 5.0 or iowait >= 10.0)
            and not any(v["feature"] == "uninterruptible_d_state_count" for v in violations)
        ):
            violations.append({
                "feature": "uninterruptible_d_state_count",
                "value": round(d_state, 4),
                "comparator": ">=",
                "threshold": 1.0,
                "ratio": round(max(io_psi_some / 5.0, iowait / 10.0), 4),
            })
    except (TypeError, ValueError):
        pass

    if not violations:
        return {"triggered": False, "violations": [], "guardrail_score": 0.0}

    violations.sort(key=lambda item: item["ratio"], reverse=True)
    max_ratio = violations[0]["ratio"]
    # Calibrate negative anomaly score in [-0.35, -0.15] matching the scale
    # consumed by llm_layer.py and dashboard/data_provider.py.
    guardrail_score = -min(0.35, max(0.15, 0.08 + 0.07 * max_ratio))
    return {
        "triggered": True,
        "violations": violations,
        "guardrail_score": round(float(guardrail_score), 4),
    }


def evaluate_kernel_guardrails(raw_features):
    """
    Deterministically evaluate Linux kernel stall, pressure, leak, thermal,
    and retransmission thresholds against a single raw feature mapping or Series.

    Dispatches to `focusos_kernel.evaluate_kernel_guardrails_rs` when the Rust
    PyO3 extension is active, with an exact pure-Python fallback.

    Returns
    -------
    dict with keys:
        triggered : bool
        violations : list[dict]  -- [{feature, value, comparator, threshold, ratio}]
        guardrail_score : float  -- negative anomaly_score (<= -0.15) if triggered else 0.0
    """
    row = _extract_raw_feature_row_dict(raw_features)
    rk = get_rust_kernel()
    if rk is not None and hasattr(rk, "evaluate_kernel_guardrails_rs"):
        return dict(rk.evaluate_kernel_guardrails_rs(_row_dict_to_ml_vector(row)))
    return _evaluate_kernel_guardrails_py(row)


_SUSTAINED_FD_GRAD_THRESH = 10.0
_SUSTAINED_SWAP_OUT_THRESH = 0.5
_SUSTAINED_RAM_SWAP_MEM_THRESH = 85.0
_SUSTAINED_RAM_SAT_THRESH = 89.0
_SUSTAINED_D_STATE_THRESH = 1.0


class StatefulKernelGuardrails:
    """
    Multi-tick stateful Linux kernel guardrail evaluator tracking:
      - Thermal/load DVFS context (post-throttle thermal cooldown window + active-load DVFS)
      - Consecutive persistence counters for creeping FD leaks, swap thrashing,
        sustained RAM saturation, and persistent D-state stalls.

    Offloads evaluation to `focusos_kernel.RustKernelGuardrailEvaluator` when active,
    with a bit-for-bit parity pure-Python fallback matching within 1e-6.
    """

    def __init__(
        self,
        persistence_ticks: int = 3,
        dvfs_thermal_cooldown: int = 3,
    ):
        self.persistence_ticks = max(1, int(persistence_ticks))
        self.dvfs_thermal_cooldown = max(0, int(dvfs_thermal_cooldown))
        self._thermal_cooldown_remaining = 0
        self._dvfs_load_streak = 0
        self._fd_leak_streak = 0
        self._swap_thrash_streak = 0
        self._ram_swap_streak = 0
        self._ram_saturation_streak = 0
        self._d_state_streak = 0

        self._rust_eval = None
        rk = get_rust_kernel()
        if rk is not None and hasattr(rk, "RustKernelGuardrailEvaluator"):
            try:
                self._rust_eval = rk.RustKernelGuardrailEvaluator(
                    self.persistence_ticks,
                    self.dvfs_thermal_cooldown,
                )
            except Exception:
                self._rust_eval = None

    def reset(self) -> None:
        self._thermal_cooldown_remaining = 0
        self._dvfs_load_streak = 0
        self._fd_leak_streak = 0
        self._swap_thrash_streak = 0
        self._ram_swap_streak = 0
        self._ram_saturation_streak = 0
        self._d_state_streak = 0
        if self._rust_eval is not None:
            self._rust_eval.reset()

    def get_persistence_counts(self) -> dict[str, int]:
        if self._rust_eval is not None and get_rust_kernel() is not None:
            return dict(self._rust_eval.get_persistence_counts())
        return {
            "thermal_cooldown_remaining": self._thermal_cooldown_remaining,
            "dvfs_load_streak": self._dvfs_load_streak,
            "fd_leak_streak": self._fd_leak_streak,
            "swap_thrash_streak": self._swap_thrash_streak,
            "ram_saturation_streak": self._ram_saturation_streak,
            "d_state_streak": self._d_state_streak,
        }

    def _evaluate_py(self, vec24: list[float], row: dict) -> dict:
        thermal_events = vec24[22]
        cpu_usage = vec24[3]
        cpu_psi = vec24[6]
        freq_dev = vec24[21]
        fd_grad = vec24[18]
        swap_out = vec24[12]
        mem_pct = vec24[7]
        d_state = vec24[2]

        thermal_context_active = thermal_events >= 1.0 or self._thermal_cooldown_remaining > 0
        base = _evaluate_kernel_guardrails_py(row, thermal_context_active=thermal_context_active)
        violations = list(base["violations"])

        if thermal_events >= 1.0:
            self._thermal_cooldown_remaining = self.dvfs_thermal_cooldown
        elif self._thermal_cooldown_remaining > 0:
            self._thermal_cooldown_remaining -= 1

        if freq_dev <= -600.0 and (cpu_usage >= 50.0 or cpu_psi >= 10.0 or thermal_context_active):
            self._dvfs_load_streak += 1
        else:
            self._dvfs_load_streak = 0

        if fd_grad >= _SUSTAINED_FD_GRAD_THRESH:
            self._fd_leak_streak += 1
        else:
            self._fd_leak_streak = 0
        if self._fd_leak_streak >= self.persistence_ticks and not any(
            v["feature"] == "open_fds_gradient" for v in violations
        ):
            ratio = (fd_grad / _SUSTAINED_FD_GRAD_THRESH) * (
                1.0 + 0.15 * float(self._fd_leak_streak - self.persistence_ticks)
            )
            violations.append({
                "feature": "open_fds_gradient",
                "value": round(fd_grad, 4),
                "comparator": ">=",
                "threshold": _SUSTAINED_FD_GRAD_THRESH,
                "ratio": round(ratio, 4),
                "persistence_ticks": self._fd_leak_streak,
            })

        if swap_out >= _SUSTAINED_SWAP_OUT_THRESH:
            self._swap_thrash_streak += 1
        else:
            self._swap_thrash_streak = 0
        if mem_pct >= _SUSTAINED_RAM_SWAP_MEM_THRESH and swap_out >= _SUSTAINED_SWAP_OUT_THRESH:
            self._ram_swap_streak += 1
        else:
            self._ram_swap_streak = 0
        ram_swap_min = min(2, self.persistence_ticks)
        if (
            self._swap_thrash_streak >= self.persistence_ticks
            or self._ram_swap_streak >= ram_swap_min
        ) and not any(v["feature"] == "swap_out_rate" for v in violations):
            streak = max(self._swap_thrash_streak, self._ram_swap_streak)
            ratio = max(swap_out / _SUSTAINED_SWAP_OUT_THRESH, 1.0)
            violations.append({
                "feature": "swap_out_rate",
                "value": round(swap_out, 4),
                "comparator": ">=",
                "threshold": _SUSTAINED_SWAP_OUT_THRESH,
                "ratio": round(ratio, 4),
                "persistence_ticks": streak,
            })

        if mem_pct >= _SUSTAINED_RAM_SAT_THRESH:
            self._ram_saturation_streak += 1
        else:
            self._ram_saturation_streak = 0
        if self._ram_saturation_streak >= self.persistence_ticks and not any(
            v["feature"] == "memory_percent" for v in violations
        ):
            ratio = (mem_pct / _SUSTAINED_RAM_SAT_THRESH) * (
                1.0 + 0.1 * float(self._ram_saturation_streak - self.persistence_ticks)
            )
            violations.append({
                "feature": "memory_percent",
                "value": round(mem_pct, 4),
                "comparator": ">=",
                "threshold": _SUSTAINED_RAM_SAT_THRESH,
                "ratio": round(ratio, 4),
                "persistence_ticks": self._ram_saturation_streak,
            })

        if d_state >= _SUSTAINED_D_STATE_THRESH:
            self._d_state_streak += 1
        else:
            self._d_state_streak = 0
        if self._d_state_streak >= self.persistence_ticks and not any(
            v["feature"] == "uninterruptible_d_state_count" for v in violations
        ):
            ratio = (d_state / _SUSTAINED_D_STATE_THRESH) * (
                1.0 + 0.15 * float(self._d_state_streak - self.persistence_ticks)
            )
            violations.append({
                "feature": "uninterruptible_d_state_count",
                "value": round(d_state, 4),
                "comparator": ">=",
                "threshold": _SUSTAINED_D_STATE_THRESH,
                "ratio": round(ratio, 4),
                "persistence_ticks": self._d_state_streak,
            })

        counts = {
            "thermal_cooldown_remaining": self._thermal_cooldown_remaining,
            "dvfs_load_streak": self._dvfs_load_streak,
            "fd_leak_streak": self._fd_leak_streak,
            "swap_thrash_streak": self._swap_thrash_streak,
            "ram_saturation_streak": self._ram_saturation_streak,
            "d_state_streak": self._d_state_streak,
        }
        if not violations:
            return {
                "triggered": False,
                "violations": [],
                "guardrail_score": 0.0,
                "persistence_counts": counts,
            }

        violations.sort(key=lambda item: item["ratio"], reverse=True)
        max_ratio = violations[0]["ratio"]
        guardrail_score = -min(0.35, max(0.15, 0.08 + 0.07 * max_ratio))
        return {
            "triggered": True,
            "violations": violations,
            "guardrail_score": round(float(guardrail_score), 4),
            "persistence_counts": counts,
        }

    def evaluate(self, raw_features) -> dict:
        row = _extract_raw_feature_row_dict(raw_features)
        vec24 = _row_dict_to_ml_vector(row)
        if self._rust_eval is not None and get_rust_kernel() is not None:
            return dict(self._rust_eval.evaluate(vec24))
        return self._evaluate_py(vec24, row)

# layer1_sys column -> ML feature, taken as the latest value
_LATEST_VALUE_FEATURES = {
    "nr_running_per_core": "nr_running_per_core",
    "involuntary_context_switch_rate": "involuntary_context_switch_rate",
    "uninterruptible_d_state_count": "uninterruptible_d_state_count",
    "cpu_usage_percent": "cpu_usage_percent",
    "cpu_iowait_percent": "cpu_iowait_time",
    "cpu_psi_some_avg10": "cpu_psi_some_avg10",
    "memory_percent": "memory_percent",
    "memory_psi_full_avg10": "memory_psi_full_avg10",
    "direct_reclaim_rate": "direct_reclaim_rate",
    "major_page_fault_rate": "major_page_fault_rate",
    "swap_out_rate": "swap_out_rate",
    "disk_read_mb_s": "disk_read_mb_s",
    "disk_write_mb_s": "disk_write_mb_s",
    "io_latency": "io_latency",
    "io_psi_some_avg10": "io_psi_some_avg10",
    "io_psi_full_avg10": "io_psi_full_avg10",
    "zombie_processes": "zombie_process_count",
    "thermal_throttling_events": "thermal_throttling_events",
    "tcp_retrans_rate": "tcp_retrans_rate",
}

# layer1_sys column -> ML feature, as change per second between the last two rows
_GRADIENT_FEATURES = {
    "cpu_usage_percent": "cpu_usage_percent_gradient",
    "memory_percent": "memory_percent_gradient",
    "system_open_fds": "open_fds_gradient",
    "num_threads": "thread_count_gradient",
}

# layer1_sys column -> ML feature, as (latest value - 120-row rolling mean)
_DEVIATION_FEATURES = {
    "cpu_freq": "cpu_frequency_deviation",
}

# NOTE: On macOS many Linux-only columns (nr_running_per_core, PSI, vmstat,
# etc.) are always NULL.  We no longer filter rows by a "ready marker"
# column because that would exclude every row on non-Linux platforms.
# NULLs are safely coerced to 0.0 via pd.to_numeric + fillna downstream.


def _to_epoch_seconds(ts_value):
    epoch = to_utc_epoch(ts_value)
    return epoch if epoch is not None else float("nan")


_OSD_READ_POOL = ReadOnlySqlitePool(max_handles_per_thread=4)


def close_cached_os_doctor_connections() -> None:
    """Close all cached thread-local OS Doctor SQLite read connections cleanly."""
    _OSD_READ_POOL.close_all()


atexit.register(close_cached_os_doctor_connections)


def get_cached_os_doctor_connection(db_path: str) -> sqlite3.Connection:
    """Return a thread-local read-only SQLite connection keyed by (abs_path, st_dev, st_ino)."""
    return _OSD_READ_POOL.get(db_path)


_SYS_SOURCE_COLS: tuple[str, ...] = tuple(
    sorted(set(_LATEST_VALUE_FEATURES) | set(_GRADIENT_FEATURES) | set(_DEVIATION_FEATURES))
)
_SYS_COL_OFFSET: dict[str, int] = {col: idx + 2 for idx, col in enumerate(_SYS_SOURCE_COLS)}
_SYS_SELECT_QUERY = f"""
    SELECT id, timestamp, {', '.join(_SYS_SOURCE_COLS)}
    FROM layer1_sys
    ORDER BY id DESC
    LIMIT ?
"""
_PROC_COLS: tuple[str, ...] = (
    'cpu_1_pid', 'cpu_1_ppid', 'cpu_1_name', 'cpu_1_status', 'cpu_1_cpu_peak',
    'cpu_2_pid', 'cpu_2_ppid', 'cpu_2_name', 'cpu_2_status', 'cpu_2_cpu_peak',
    'cpu_3_pid', 'cpu_3_ppid', 'cpu_3_name', 'cpu_3_status', 'cpu_3_cpu_peak',
    'cpu_4_pid', 'cpu_4_ppid', 'cpu_4_name', 'cpu_4_status', 'cpu_4_cpu_peak',
    'cpu_5_pid', 'cpu_5_ppid', 'cpu_5_name', 'cpu_5_status', 'cpu_5_cpu_peak',
    'ram_1_pid', 'ram_1_ppid', 'ram_1_name', 'ram_1_status', 'ram_1_peak', 'ram_1_open_fds',
    'ram_2_pid', 'ram_2_ppid', 'ram_2_name', 'ram_2_status', 'ram_2_peak', 'ram_2_open_fds',
    'ram_3_pid', 'ram_3_ppid', 'ram_3_name', 'ram_3_status', 'ram_3_peak', 'ram_3_open_fds',
    'ram_4_pid', 'ram_4_ppid', 'ram_4_name', 'ram_4_status', 'ram_4_peak', 'ram_4_open_fds',
    'ram_5_pid', 'ram_5_ppid', 'ram_5_name', 'ram_5_status', 'ram_5_peak', 'ram_5_open_fds',
)
_PROC_TEXT_COLS_SET: frozenset[str] = frozenset(
    col for col in _PROC_COLS if col.endswith('_name') or col.endswith('_status')
)
_PROC_SELECT_LIMIT_1_QUERY = f"""
    SELECT timestamp, {', '.join(_PROC_COLS)}
    FROM layer2_proc
    ORDER BY id DESC
    LIMIT 1
"""
_ML_FEATURES_INDEX = pd.Index(ML_FEATURES)
_PROC_ML_FEATURES_SET = frozenset(PROC_ML_FEATURES)


def _to_float_or_nan(val) -> float:
    if val is None or isinstance(val, bool):
        return float("nan")
    if isinstance(val, (int, float)):
        return float(val)
    try:
        return float(val)
    except (TypeError, ValueError):
        return float("nan")


try:
    from pandas._libs.internals import BlockPlacement as _BlockPlacement
    from pandas.core.internals.blocks import new_block_2d as _new_block_2d
    from pandas.core.internals.managers import BlockManager as _BlockManager

    _ML_BLOCK_PLACEMENT = _BlockPlacement(slice(0, len(ML_FEATURES)))
    _ML_AXES = [_ML_FEATURES_INDEX, pd.RangeIndex(0, 1)]
    _FAST_ML_DF_AVAILABLE = True
except Exception:  # pragma: no cover
    _FAST_ML_DF_AVAILABLE = False


def _build_ml_features_df(row_values: list[float]) -> pd.DataFrame:
    arr = np.ascontiguousarray([row_values], dtype=np.float64)
    if _FAST_ML_DF_AVAILABLE:
        try:
            blk = _new_block_2d(arr.T, placement=_ML_BLOCK_PLACEMENT)
            df = pd.DataFrame._from_mgr(_BlockManager((blk,), _ML_AXES), axes=_ML_AXES)
            df.attrs["_raw_row"] = arr
            return df
        except Exception:
            pass
    df = pd.DataFrame(arr, columns=_ML_FEATURES_INDEX, copy=False)
    df.attrs["_raw_row"] = arr
    return df


_LATEST_COL_INDICES = tuple(_SYS_COL_OFFSET[src] for src in _LATEST_VALUE_FEATURES)
_GRADIENT_COL_INDICES = tuple(_SYS_COL_OFFSET[src] for src in _GRADIENT_FEATURES)
_CPU_FREQ_COL_OFFSET = _SYS_COL_OFFSET["cpu_freq"]


def _compute_sys_vector_from_rows_py(
    last_row: tuple,
    prev_row: tuple,
    tail_rows: list[tuple],
    gap: float,
    coerce_nulls: bool,
) -> list[float]:
    features: dict[str, float] = {}
    for src, name in _LATEST_VALUE_FEATURES.items():
        features[name] = _to_float_or_nan(last_row[_SYS_COL_OFFSET[src]])

    valid_gap = math.isfinite(gap) and gap > 0.0
    for src, name in _GRADIENT_FEATURES.items():
        idx = _SYS_COL_OFFSET[src]
        change = _to_float_or_nan(last_row[idx]) - _to_float_or_nan(prev_row[idx])
        features[name] = (change / gap) if valid_gap else float("nan")

    for src, name in _DEVIATION_FEATURES.items():
        idx = _SYS_COL_OFFSET[src]
        valid_vals = [
            fv for r in tail_rows if math.isfinite(fv := _to_float_or_nan(r[idx]))
        ]
        last_val = _to_float_or_nan(last_row[idx])
        mean_val = (sum(valid_vals) / len(valid_vals)) if valid_vals else float("nan")
        features[name] = last_val - mean_val

    row_values: list[float] = []
    for name in ML_FEATURES:
        val = features[name]
        if math.isfinite(val):
            row_values.append(round(val, 4))
        elif coerce_nulls or name not in _PROC_ML_FEATURES_SET:
            row_values.append(0.0)
        else:
            row_values.append(float("nan"))
    return row_values


def _compute_sys_vector_from_rows(
    rows_chronological: list[tuple],
    epochs_chronological: list[float | None] | None,
    *,
    coerce_nulls: bool = True,
    max_gap_sec: float = MAX_SYS_GAP_SEC,
) -> tuple[list[float], object, int] | None:
    if len(rows_chronological) < 2:
        return None

    rows = rows_chronological
    epochs = (
        epochs_chronological
        if epochs_chronological is not None
        else [to_utc_epoch(r[1]) for r in rows]
    )
    start_idx = contiguous_suffix_start_index(epochs, max_gap_sec=max_gap_sec)
    if start_idx > 0:
        rows = rows[start_idx:]
        epochs = epochs[start_idx:]

    if len(rows) < 2:
        return None

    last_row = rows[-1]
    prev_row = rows[-2]
    gap = (
        float(epochs[-1] - epochs[-2])
        if (epochs[-1] is not None and epochs[-2] is not None)
        else float("nan")
    )
    tail_rows = rows[-120:] if len(rows) > 120 else rows

    rk = get_rust_kernel()
    if rk is not None and hasattr(rk, "engineer_os_doctor_sys_rs"):
        latest_19 = [_to_float_or_nan(last_row[i]) for i in _LATEST_COL_INDICES]
        latest_grad_4 = [_to_float_or_nan(last_row[i]) for i in _GRADIENT_COL_INDICES]
        prev_grad_4 = [_to_float_or_nan(prev_row[i]) for i in _GRADIENT_COL_INDICES]
        freq_tail = [_to_float_or_nan(r[_CPU_FREQ_COL_OFFSET]) for r in tail_rows]
        row_values = list(
            rk.engineer_os_doctor_sys_rs(
                latest_19, latest_grad_4, prev_grad_4, gap, freq_tail, bool(coerce_nulls)
            )
        )
    else:
        row_values = _compute_sys_vector_from_rows_py(
            last_row, prev_row, tail_rows, gap, coerce_nulls
        )

    return row_values, last_row[1], int(last_row[0])


def _extract_latest_process_dict(
    active_conn: sqlite3.Connection,
) -> tuple[dict, object] | None:
    row = active_conn.execute(_PROC_SELECT_LIMIT_1_QUERY).fetchone()
    if row is None:
        return None

    latest_proc_ts = row[0]
    flat_proc_dict: dict = {}
    for idx, col in enumerate(_PROC_COLS, start=1):
        raw_val = row[idx]
        if col in _PROC_TEXT_COLS_SET:
            flat_proc_dict[col] = raw_val
        else:
            fval = _to_float_or_nan(raw_val)
            flat_proc_dict[col] = round(fval, 2) if math.isfinite(fval) else 0.0
    return flat_proc_dict, latest_proc_ts


def extract_and_engineer_sys(
    db_path,
    window_size=120,
    coerce_nulls=True,
    max_gap_sec=MAX_SYS_GAP_SEC,
    conn: sqlite3.Connection | None = None,
):
    active_conn = conn if conn is not None else get_cached_os_doctor_connection(db_path)
    rows = active_conn.execute(_SYS_SELECT_QUERY, (int(window_size),)).fetchall()
    if len(rows) < 2:
        return pd.DataFrame()

    # Data comes back newest-first (DESC); flip to chronological order so
    # gradients/rolling mean see the correct time direction and rows[-1] is "now".
    rows.reverse()
    computed = _compute_sys_vector_from_rows(
        rows,
        None,
        coerce_nulls=coerce_nulls,
        max_gap_sec=max_gap_sec,
    )
    if computed is None:
        return pd.DataFrame()

    row_values, latest_ts, sys_id = computed
    ml_df = _build_ml_features_df(row_values)
    sys_vec = pd.DataFrame(
        np.asarray([row_values], dtype=np.float64),
        columns=_ML_FEATURES_INDEX,
        copy=True,
    )
    sys_vec["timestamp"] = latest_ts
    sys_vec.attrs["sys_id"] = sys_id
    sys_vec.attrs["_ml_df"] = ml_df
    return sys_vec


def extract_and_engineer_processes(
    db_path,
    window_size=1,
    max_gap_sec=MAX_PROC_GAP_SEC,
    conn: sqlite3.Connection | None = None,
):
    del window_size, max_gap_sec  # Retained for caller backwards compatibility
    active_conn = conn if conn is not None else get_cached_os_doctor_connection(db_path)
    extracted = _extract_latest_process_dict(active_conn)
    if extracted is None:
        return pd.DataFrame()

    flat_proc_dict, latest_proc_ts = extracted
    proc_vec = pd.DataFrame([flat_proc_dict])
    proc_vec.attrs["has_timestamp"] = True
    proc_vec.attrs["timestamp"] = latest_proc_ts
    proc_vec.attrs["_flat_dict"] = flat_proc_dict
    return proc_vec

#   Separates the detector input (the 24 ML_FEATURES) from
#   human-readable metadata. Process data is NOT an ML feature any more;
#   it is kept in the metadata for diagnosis after an anomaly is found.
    
def build_unified_vector(sys_vec, proc_vec, max_proc_lag_sec=MAX_PROC_LAG_SEC):
    cached_ml_df = sys_vec.attrs.get("_ml_df")
    if cached_ml_df is not None:
        ml_features_df = cached_ml_df
    else:
        ml_features_df = sys_vec[ML_FEATURES].astype(float)

    sys_ts = sys_vec['timestamp'].iloc[0]
    metadata_payload = {"timestamp": sys_ts}
    if "sys_id" in sys_vec.attrs:
        metadata_payload["sys_id"] = int(sys_vec.attrs["sys_id"])

    if proc_vec is None or proc_vec.empty:
        return ml_features_df, metadata_payload

    has_proc_ts = bool(proc_vec.attrs.get("has_timestamp")) or ("timestamp" in proc_vec.columns)
    if has_proc_ts:
        proc_ts = (
            proc_vec.attrs.get("timestamp")
            if proc_vec.attrs.get("has_timestamp")
            else proc_vec["timestamp"].iloc[0]
        )
        sys_epoch = to_utc_epoch(sys_ts)
        proc_epoch = to_utc_epoch(proc_ts)
        # Omit stale process metadata when layer2_proc timestamp is invalid or lags layer1_sys by >15s
        if proc_epoch is None or (sys_epoch is not None and (sys_epoch - proc_epoch) > max_proc_lag_sec):
            return ml_features_df, metadata_payload

    source_dict = proc_vec.attrs.get("_flat_dict")
    if source_dict is None:
        source_dict = proc_vec.iloc[0].to_dict()
    for col, value in source_dict.items():
        # a PID "gradient" has no meaning, skip it; never overwrite sys_vec timestamp
        if col == "timestamp" or col.endswith('_pid_gradient') or col.endswith('_ppid_gradient'):
            continue
        metadata_payload[col] = value

    return ml_features_df, metadata_payload



# NEW: FEATURE SCALING LAYER

# Placement in the pipeline (see docstrings below):

#   raw telemetry -> extract features -> gradients -> rolling averages ->
#   build_unified_vector() [concatenation + metadata removal] -> os_doctor.detector
#
# Metadata (PID, PPID, process name) is never part of the feature vector.


def _has_bounded_offset_row(cursor: sqlite3.Cursor, table: str, min_rows: int) -> bool:
    """Bounded primary-key offset check avoiding full-table row count scans."""
    if min_rows <= 0:
        return True
    row = cursor.execute(
        f"SELECT 1 FROM {table} ORDER BY id DESC LIMIT 1 OFFSET ?",
        (int(min_rows) - 1,),
    ).fetchone()
    return row is not None


def _count_active_session_rows(
    db_path,
    *,
    min_sys_rows: int = 30,
    min_proc_rows: int = 6,
    max_stale_sec: float = MAX_SESSION_STALE_SEC,
    max_sys_gap_sec: float = MAX_SYS_GAP_SEC,
    max_proc_gap_sec: float = MAX_PROC_GAP_SEC,
    now=None,
    conn: sqlite3.Connection | None = None,
) -> tuple[int, int]:
    """
    Count fresh contiguous active-session rows in layer1_sys and layer2_proc
    using a single reusable SQLite connection and bounded primary-key scans.
    Rejects stale sessions (>max_stale_sec old) and slices across stop/suspend gaps.
    """
    ref_now = time.time() if now is None else to_utc_epoch(now)
    if ref_now is None:
        return 0, 0

    active_conn = conn if conn is not None else get_cached_os_doctor_connection(db_path)
    cursor = active_conn.cursor()

    # Fast 1-row staleness guard before reading any window suffix
    head_row = cursor.execute(
        "SELECT timestamp FROM layer1_sys ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if head_row is None:
        return 0, 0
    latest_sys_epoch = to_utc_epoch(head_row[0])
    if latest_sys_epoch is None or (ref_now - latest_sys_epoch) > max_stale_sec:
        return 0, 0

    # Bounded offset check + contiguous suffix scan over primary key
    has_sys_offset = _has_bounded_offset_row(cursor, "layer1_sys", min_sys_rows)
    sys_scan_limit = max(min_sys_rows, min_proc_rows * 7) if has_sys_offset else min_sys_rows
    sys_rows = cursor.execute(
        "SELECT timestamp FROM layer1_sys ORDER BY id DESC LIMIT ?",
        (int(sys_scan_limit),),
    ).fetchall()

    # Walk newest-to-oldest and stop immediately at the first session gap
    contiguous_sys_desc: list[float] = []
    next_ep: float | None = None
    for (ts_raw,) in sys_rows:
        ep = to_utc_epoch(ts_raw)
        if ep is None or not math.isfinite(ep):
            break
        if next_ep is not None:
            gap = next_ep - ep
            if gap < 0.0 or gap > max_sys_gap_sec:
                break
        contiguous_sys_desc.append(ep)
        next_ep = ep

    if not contiguous_sys_desc:
        return 0, 0

    fresh_sys_count = min(len(contiguous_sys_desc), min_sys_rows)
    session_start_epoch = contiguous_sys_desc[-1]

    # 2. layer2_proc active session count (bounded primary-key scan)
    _has_bounded_offset_row(cursor, "layer2_proc", min_proc_rows)
    proc_rows = cursor.execute(
        "SELECT timestamp FROM layer2_proc ORDER BY id DESC LIMIT ?",
        (int(min_proc_rows),),
    ).fetchall()

    fresh_proc_count = 0
    if proc_rows:
        proc_epochs = [to_utc_epoch(r[0]) for r in reversed(proc_rows)]
        proc_cut = contiguous_suffix_start_index(proc_epochs, max_gap_sec=max_proc_gap_sec)
        if proc_cut < len(proc_epochs):
            active_proc = [
                ep for ep in proc_epochs[proc_cut:]
                if ep is not None and ep >= (session_start_epoch - 5.0)
            ]
            if active_proc:
                fresh_proc_count = len(active_proc)

    return fresh_sys_count, fresh_proc_count


_SYS_WINDOW_LITE_QUERY = """
    SELECT id, timestamp, cpu_freq
    FROM layer1_sys
    ORDER BY id DESC
    LIMIT ?
"""


def _extract_active_payload(
    db_path,
    *,
    coerce_nulls: bool,
    now=None,
) -> tuple[pd.DataFrame | None, dict | None, tuple[int, int] | None]:
    ref_now = time.time() if now is None else to_utc_epoch(now)
    if ref_now is None:
        return None, None, (0, 0)

    conn = get_cached_os_doctor_connection(db_path)
    cursor = conn.cursor()

    # Bounded primary-key scans without full-table row counts
    lite_rows_desc = cursor.execute(_SYS_WINDOW_LITE_QUERY, (168,)).fetchall()
    if not lite_rows_desc:
        return None, None, (0, 0)

    latest_sys_epoch = to_utc_epoch(lite_rows_desc[0][1])
    if latest_sys_epoch is None or (ref_now - latest_sys_epoch) > MAX_SESSION_STALE_SEC:
        return None, None, (0, 0)

    contiguous_lite_desc: list[tuple] = []
    contiguous_epochs_desc: list[float] = []
    next_ep: float | None = None
    for row in lite_rows_desc:
        ep = to_utc_epoch(row[1])
        if ep is None or not math.isfinite(ep):
            break
        if next_ep is not None:
            gap = next_ep - ep
            if gap < 0.0 or gap > MAX_SYS_GAP_SEC:
                break
        contiguous_lite_desc.append(row)
        contiguous_epochs_desc.append(ep)
        next_ep = ep

    if not contiguous_lite_desc:
        return None, None, (0, 0)

    min_sys_required = int(getattr(config, "OS_DOCTOR_L1_WINDOW", 30))
    min_proc_required = int(getattr(config, "OS_DOCTOR_L2_WINDOW", 6))

    row_count_layer1 = min(len(contiguous_lite_desc), 120)
    session_start_epoch = contiguous_epochs_desc[-1]

    proc_ts_rows = cursor.execute(
        "SELECT timestamp FROM layer2_proc ORDER BY id DESC LIMIT 24"
    ).fetchall()

    row_count_layer2 = 0
    if proc_ts_rows:
        proc_epochs = [
            float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else to_utc_epoch(ts)
            for (ts,) in reversed(proc_ts_rows)
        ]
        proc_cut = contiguous_suffix_start_index(proc_epochs, max_gap_sec=MAX_PROC_GAP_SEC)
        if proc_cut < len(proc_epochs):
            active_proc = [
                ep for ep in proc_epochs[proc_cut:]
                if ep is not None and ep >= (session_start_epoch - 5.0)
            ]
            if active_proc:
                row_count_layer2 = len(active_proc)

    if row_count_layer1 < min_sys_required or row_count_layer2 < min_proc_required:
        return None, None, (row_count_layer1, row_count_layer2)

    # Fetch full 24-feature columns ONLY for the latest 2 rows (for latest values + 2-row gradients)
    top2_desc = cursor.execute(_SYS_SELECT_QUERY, (2,)).fetchall()
    if len(top2_desc) < 2:
        return None, None, None

    last_row = top2_desc[0]
    prev_row = top2_desc[1]
    ep_last = contiguous_epochs_desc[0] if last_row[0] == contiguous_lite_desc[0][0] else to_utc_epoch(last_row[1])
    ep_prev = contiguous_epochs_desc[1] if prev_row[0] == contiguous_lite_desc[1][0] else to_utc_epoch(prev_row[1])
    if ep_last is None or ep_prev is None or (ep_last - ep_prev) < 0.0 or (ep_last - ep_prev) > MAX_SYS_GAP_SEC:
        return None, None, None

    features: dict[str, float] = {}
    for src, name in _LATEST_VALUE_FEATURES.items():
        features[name] = _to_float_or_nan(last_row[_SYS_COL_OFFSET[src]])

    gap = ep_last - ep_prev
    valid_gap = math.isfinite(gap) and gap > 0.0
    for src, name in _GRADIENT_FEATURES.items():
        idx = _SYS_COL_OFFSET[src]
        change = _to_float_or_nan(last_row[idx]) - _to_float_or_nan(prev_row[idx])
        features[name] = (change / gap) if valid_gap else float("nan")

    tail_lite = contiguous_lite_desc[:120]
    valid_freqs = [
        fv for r in tail_lite if math.isfinite(fv := _to_float_or_nan(r[2]))
    ]
    last_freq = _to_float_or_nan(last_row[_SYS_COL_OFFSET["cpu_freq"]])
    mean_freq = (sum(valid_freqs) / len(valid_freqs)) if valid_freqs else float("nan")
    features["cpu_frequency_deviation"] = last_freq - mean_freq

    row_values: list[float] = []
    for name in ML_FEATURES:
        val = features[name]
        if math.isfinite(val):
            row_values.append(round(val, 4))
        elif coerce_nulls or name not in _PROC_ML_FEATURES_SET:
            row_values.append(0.0)
        else:
            row_values.append(float("nan"))

    sys_ts = last_row[1]
    sys_id = int(last_row[0])
    ml_features_df = _build_ml_features_df(row_values)
    metadata: dict = {"timestamp": sys_ts, "sys_id": sys_id}

    proc_extracted = _extract_latest_process_dict(conn)
    if proc_extracted is not None:
        flat_proc_dict, proc_ts = proc_extracted
        proc_epoch = (
            float(proc_ts)
            if isinstance(proc_ts, (int, float)) and not isinstance(proc_ts, bool)
            else to_utc_epoch(proc_ts)
        )
        if proc_epoch is not None and (ep_last - proc_epoch) <= MAX_PROC_LAG_SEC:
            metadata.update(flat_proc_dict)

    return ml_features_df, metadata, None


def _has_warmed_up_session(
    db_path,
    *,
    min_sys_rows: int | None = None,
    min_proc_rows: int | None = None,
    now=None,
) -> bool:
    """Return True when the active telemetry session satisfies Layer 1 and Layer 2 warm-up counts."""
    req_sys = int(getattr(config, "OS_DOCTOR_L1_WINDOW", 30)) if min_sys_rows is None else int(min_sys_rows)
    req_proc = int(getattr(config, "OS_DOCTOR_L2_WINDOW", 6)) if min_proc_rows is None else int(min_proc_rows)
    try:
        row_count_layer1, row_count_layer2 = _count_active_session_rows(
            db_path,
            min_sys_rows=req_sys,
            min_proc_rows=req_proc,
            now=now,
        )
        if row_count_layer1 < req_sys or row_count_layer2 < req_proc:
            print(f"Pipeline Warm-up Phase: {row_count_layer1}/{req_sys} records collected. Skipping tick.")
            print(f"Pipeline Warm-up Phase: {row_count_layer2}/{req_proc} records collected. Skipping tick.")
            return False
        return True
    except sqlite3.Error as e:
        print(f"Database error during warm-up check: {e}")
        return False


def get_inference_payload_predict(db_path, now=None):
    """
    Centralized orchestration function called by the main daemon loop.
    Reuses a single cached SQLite connection across warm-up, system, and process queries.

    Returns
    -------
    (ml_features_raw_df, ml_features_scaled_df, metadata)
        ml_features_scaled_df is None if no scaler was provided.
    """
    req_sys = int(getattr(config, "OS_DOCTOR_L1_WINDOW", 30))
    req_proc = int(getattr(config, "OS_DOCTOR_L2_WINDOW", 6))
    try:
        ml_features_raw_df, metadata, warmup_counts = _extract_active_payload(
            db_path, coerce_nulls=True, now=now
        )
        if warmup_counts is not None:
            row_count_layer1, row_count_layer2 = warmup_counts
            print(f"Pipeline Warm-up Phase: {row_count_layer1}/{req_sys} records collected. Skipping tick.")
            print(f"Pipeline Warm-up Phase: {row_count_layer2}/{req_proc} records collected. Skipping tick.")
            return None, None, None
    except sqlite3.Error as e:
        print(f"Database error during warm-up check: {e}")
        return None, None, None

    try:
        if ml_features_raw_df is None or ml_features_raw_df.empty:
            print("Warning: System feature vector returned an empty frame. Skipping inference.")
            return None, None, None

        return ml_features_raw_df, None, metadata
    except Exception as e:
        print(f"Critical error during feature engineering pipeline orchestration: {e}")
        return None, None, None


def get_inference_payload_from_frames(layer1_df, layer2_df, now=None):
    """Build the live OS Doctor payload directly from daemon-owned telemetry frames.

    ``layer1_df`` and ``layer2_df`` use the corresponding SQLite table schemas and
    are expected in chronological order, as returned by ``FocusWindowRingBuffer``.
    The same active-session freshness, continuity, warm-up, and process-lag rules
    as :func:`get_inference_payload_predict` are applied.  This keeps SQLite as a
    persistence/offline fallback without making it part of live inference.
    """
    req_sys = int(getattr(config, "OS_DOCTOR_L1_WINDOW", 30))
    req_proc = int(getattr(config, "OS_DOCTOR_L2_WINDOW", 6))
    ref_now = time.time() if now is None else to_utc_epoch(now)

    try:
        if ref_now is None or layer1_df is None or layer1_df.empty:
            sys_count = 0
            proc_count = 0
        else:
            required_sys_cols = {"id", "timestamp", *_SYS_SOURCE_COLS}
            missing_sys_cols = required_sys_cols.difference(layer1_df.columns)
            if missing_sys_cols:
                raise ValueError(
                    "Layer 1 frame is missing required columns: "
                    + ", ".join(sorted(missing_sys_cols))
                )

            sys_tail = layer1_df.tail(168)
            sys_epochs = [to_utc_epoch(value) for value in sys_tail["timestamp"].tolist()]
            latest_sys_epoch = sys_epochs[-1] if sys_epochs else None
            if (
                latest_sys_epoch is None
                or (ref_now - latest_sys_epoch) > MAX_SESSION_STALE_SEC
            ):
                sys_count = 0
                proc_count = 0
            else:
                sys_cut = contiguous_suffix_start_index(
                    sys_epochs, max_gap_sec=MAX_SYS_GAP_SEC
                )
                active_sys = sys_tail.iloc[sys_cut:]
                active_sys_epochs = sys_epochs[sys_cut:]
                sys_count = min(len(active_sys), 120)
                session_start_epoch = active_sys_epochs[0]

                active_proc = None
                proc_count = 0
                if layer2_df is not None and not layer2_df.empty:
                    if "timestamp" not in layer2_df.columns:
                        raise ValueError("Layer 2 frame is missing required column: timestamp")
                    proc_tail = layer2_df.tail(24)
                    proc_epochs = [
                        to_utc_epoch(value) for value in proc_tail["timestamp"].tolist()
                    ]
                    proc_cut = contiguous_suffix_start_index(
                        proc_epochs, max_gap_sec=MAX_PROC_GAP_SEC
                    )
                    active_proc = proc_tail.iloc[proc_cut:].copy()
                    active_proc["_osd_epoch"] = proc_epochs[proc_cut:]
                    active_proc = active_proc[
                        active_proc["_osd_epoch"].map(
                            lambda epoch: epoch is not None
                            and epoch >= (session_start_epoch - 5.0)
                        )
                    ]
                    proc_count = len(active_proc)

        if sys_count < req_sys or proc_count < req_proc:
            print(f"Pipeline Warm-up Phase: {sys_count}/{req_sys} records collected. Skipping tick.")
            print(f"Pipeline Warm-up Phase: {proc_count}/{req_proc} records collected. Skipping tick.")
            return None, None, None

        rows = list(
            active_sys.loc[:, ["id", "timestamp", *_SYS_SOURCE_COLS]]
            .itertuples(index=False, name=None)
        )
        computed = _compute_sys_vector_from_rows(
            rows,
            active_sys_epochs,
            coerce_nulls=True,
            max_gap_sec=MAX_SYS_GAP_SEC,
        )
        if computed is None:
            print("Warning: System feature vector returned an empty frame. Skipping inference.")
            return None, None, None

        row_values, latest_ts, sys_id = computed
        raw_df = _build_ml_features_df(row_values)
        metadata = {"timestamp": latest_ts, "sys_id": sys_id}

        if active_proc is not None and not active_proc.empty:
            proc_row = active_proc.iloc[-1]
            proc_epoch = proc_row["_osd_epoch"]
            if proc_epoch is not None and (latest_sys_epoch - proc_epoch) <= MAX_PROC_LAG_SEC:
                for col in _PROC_COLS:
                    raw_val = proc_row[col] if col in active_proc.columns else None
                    if col in _PROC_TEXT_COLS_SET:
                        metadata[col] = raw_val
                    else:
                        fval = _to_float_or_nan(raw_val)
                        metadata[col] = round(fval, 2) if math.isfinite(fval) else 0.0

        return raw_df, None, metadata
    except Exception as e:
        print(f"Critical error during in-memory feature engineering: {e}")
        return None, None, None
