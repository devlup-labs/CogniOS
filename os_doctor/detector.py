"""OS Doctor anomaly detector: PSI/kernel hard rules plus a baseline learned on this host.

Two independent signals, both deterministic and cheap (no pandas, no scikit-learn):

1. Hard rules: the multi-tick ``StatefulKernelGuardrails`` (PSI, D-state, swap, leaks,
   thermal). They work from the first tick and need no learning.
2. Learned deviations: a rolling window of this host's own healthy samples gives a
   per-feature median and IQR. A feature is flagged only when its robust z-score stays
   high for several consecutive checks AND a related pressure (PSI) signal is above its
   own 75th percentile, so a harmless spike that causes no stall never alerts. Nothing is
   flagged until the baseline holds ``OS_DOCTOR_BASELINE_MIN_SAMPLES`` samples.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time

import numpy as np

import config
from os_doctor.alerts_db import write_to_alerts_table
from os_doctor.culprit import sample_top_io_process
from os_doctor.explain import FEATURE_DOMAIN, primary_trigger
from os_doctor.featuring import (
    CONTINUOUS_LINUX_FEATURES,
    ML_FEATURES,
    StatefulKernelGuardrails,
)

logger = logging.getLogger(__name__)

# Features that describe stalls. A learned deviation needs one of these to be elevated.
PRESSURE_FEATURES = ("cpu_psi_some_avg10", "memory_psi_full_avg10", "io_psi_some_avg10")
LEARNED_FEATURES = tuple(CONTINUOUS_LINUX_FEATURES)
_FEATURE_INDEX = {name: i for i, name in enumerate(ML_FEATURES)}
_MAD_TO_SIGMA_IQR = 1.349  # IQR of a normal distribution is 1.349 sigma
_MIN_PRESSURE = 1.0  # percent; below this a PSI value is noise even if it beats its p75
_STATE_VERSION = 1


class HostBaseline:
    """Ring buffer of healthy samples with a cached robust median / spread."""

    def __init__(self, capacity: int | None = None, min_samples: int | None = None):
        self.capacity = int(capacity or getattr(config, "OS_DOCTOR_BASELINE_CAPACITY", 1440))
        self.min_samples = int(min_samples or getattr(config, "OS_DOCTOR_BASELINE_MIN_SAMPLES", 720))
        self._buf = np.zeros((self.capacity, len(ML_FEATURES)), dtype=np.float64)
        self._count = 0
        self._head = 0
        self._stats_at = 0
        self._median = np.zeros(len(ML_FEATURES))
        self._scale = np.ones(len(ML_FEATURES))
        self._p75 = np.zeros(len(ML_FEATURES))

    def __len__(self) -> int:
        return min(self._count, self.capacity)

    @property
    def progress(self) -> float:
        return min(1.0, len(self) / float(self.min_samples))

    @property
    def ready(self) -> bool:
        return len(self) >= self.min_samples

    def add(self, vec) -> None:
        arr = np.nan_to_num(np.asarray(vec, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
        self._buf[self._head] = arr
        self._head = (self._head + 1) % self.capacity
        self._count += 1

    def _refresh(self, every: int = 12) -> None:
        n = len(self)
        if n == 0 or (self._stats_at and self._count - self._stats_at < every):
            return
        data = self._buf[:n] if self._count < self.capacity else self._buf
        q25, med, q75 = np.percentile(data, [25, 50, 75], axis=0)
        med_abs = np.abs(med)
        # Floor the spread so a feature that is almost constant cannot yield huge z-scores.
        self._scale = np.maximum.reduce(
            [(q75 - q25) / _MAD_TO_SIGMA_IQR, 0.05 * med_abs, np.full_like(med, 1e-3)]
        )
        self._median = med
        self._p75 = q75
        self._stats_at = self._count

    def z_scores(self, vec) -> np.ndarray:
        self._refresh()
        arr = np.nan_to_num(np.asarray(vec, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
        return (arr - self._median) / self._scale

    def describe(self, idx: int) -> dict:
        return {
            "median": round(float(self._median[idx]), 4),
            "spread": round(float(self._scale[idx]), 4),
            "p75": round(float(self._p75[idx]), 4),
        }

    def pressure_elevated(self, vec) -> bool:
        self._refresh()
        for name in PRESSURE_FEATURES:
            i = _FEATURE_INDEX[name]
            if vec[i] >= _MIN_PRESSURE and vec[i] > self._p75[i]:
                return True
        return False

    # -- persistence (so a restart does not restart the 1 h learning period) --
    def save(self, path: str) -> None:
        n = len(self)
        data = self._buf[:n] if self._count < self.capacity else np.roll(self._buf, -self._head, axis=0)
        payload = {
            "version": _STATE_VERSION,
            "features": list(ML_FEATURES),
            "saved_at": time.time(),
            "min_samples": self.min_samples,
            "rows": np.round(data, 5).tolist(),
        }
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp, path)

    def load(self, path: str) -> bool:
        try:
            with open(path, encoding="utf-8") as fh:
                payload = json.load(fh)
            if payload.get("version") != _STATE_VERSION or payload.get("features") != list(ML_FEATURES):
                return False
            rows = np.asarray(payload["rows"], dtype=np.float64)
            if rows.ndim != 2 or rows.shape[1] != len(ML_FEATURES):
                return False
        except (OSError, ValueError, KeyError, TypeError):
            return False
        for row in rows[-self.capacity:]:
            self.add(row)
        return True


def baseline_progress_path() -> str:
    return getattr(config, "OS_DOCTOR_BASELINE_PATH", os.path.join(config.BASE_DIR, "os_doctor", "baseline.json"))


def read_baseline_progress(path: str | None = None) -> dict:
    """Return {'samples', 'min_samples', 'percent'} for the dashboard without loading the buffer."""
    try:
        with open(path or baseline_progress_path(), encoding="utf-8") as fh:
            payload = json.load(fh)
        samples = len(payload.get("rows") or [])
        needed = int(payload.get("min_samples") or 1)
    except (OSError, ValueError, TypeError):
        return {"samples": 0, "min_samples": int(getattr(config, "OS_DOCTOR_BASELINE_MIN_SAMPLES", 720)), "percent": 0}
    return {"samples": samples, "min_samples": needed, "percent": int(min(100, 100 * samples / needed))}


def _vector_from_frame(raw_df) -> np.ndarray | None:
    try:
        row = raw_df[ML_FEATURES].iloc[0]
        return np.nan_to_num(row.to_numpy(dtype=np.float64), nan=0.0)
    except Exception:
        return None


class Detector:
    """Stateful per-tick evaluation. ``check`` returns an alert payload dict or None."""

    def __init__(self, baseline: HostBaseline | None = None, guardrails: StatefulKernelGuardrails | None = None,
                 z_threshold: float | None = None, persistence_checks: int | None = None):
        self.baseline = baseline if baseline is not None else HostBaseline()
        self.guardrails = guardrails if guardrails is not None else StatefulKernelGuardrails(
            persistence_ticks=int(getattr(config, "OS_DOCTOR_GUARDRAIL_PERSISTENCE_TICKS", 3)),
            dvfs_thermal_cooldown=int(getattr(config, "OS_DOCTOR_GUARDRAIL_DVFS_THERMAL_COOLDOWN", 3)),
        )
        self.z_threshold = float(z_threshold or getattr(config, "OS_DOCTOR_Z_THRESHOLD", 6.0))
        self.persistence_checks = int(persistence_checks or getattr(config, "OS_DOCTOR_Z_PERSISTENCE_CHECKS", 3))
        self._streak: dict[str, int] = {}

    def check(self, vec: np.ndarray) -> dict | None:
        raw = {name: float(vec[i]) for i, name in enumerate(ML_FEATURES)}
        rules = self.guardrails.evaluate(raw)
        if rules["triggered"]:
            self._streak.clear()
            return self._payload(raw, vec, rules["guardrail_score"], rules["violations"], [])

        # Only healthy ticks teach the baseline, so an incident never becomes "normal".
        learned: list[dict] = []
        if self.baseline.ready:
            z = self.baseline.z_scores(vec)
            high = {
                name for name in LEARNED_FEATURES
                if math.isfinite(z[_FEATURE_INDEX[name]]) and abs(z[_FEATURE_INDEX[name]]) >= self.z_threshold
                # A CPU running faster than usual (turbo) is never a problem.
                and not (name == "cpu_frequency_deviation" and z[_FEATURE_INDEX[name]] > 0)
            }
            for name in list(self._streak):
                if name not in high:
                    del self._streak[name]
            stressed = bool(high) and self.baseline.pressure_elevated(vec)
            for name in high:
                self._streak[name] = self._streak.get(name, 0) + 1
                if stressed and self._streak[name] >= self.persistence_checks:
                    idx = _FEATURE_INDEX[name]
                    learned.append({"feature": name, "value": round(float(vec[idx]), 4),
                                    "z": round(float(z[idx]), 2), **self.baseline.describe(idx)})
        else:
            self._streak.clear()
        self.baseline.add(vec)

        if not learned:
            return None
        learned.sort(key=lambda item: abs(item["z"]), reverse=True)
        ratio = abs(learned[0]["z"]) / self.z_threshold
        score = -round(min(0.35, max(0.15, 0.08 + 0.07 * ratio)), 4)
        return self._payload(raw, vec, score, [], learned)

    def _payload(self, raw: dict, vec: np.ndarray, score: float, violations: list, learned: list) -> dict:
        z = self.baseline.z_scores(vec) if self.baseline.ready else np.zeros(len(ML_FEATURES))
        payload = {
            "raw": raw,
            "scaled": {name: round(float(z[i]), 4) for i, name in enumerate(ML_FEATURES)},
            "workload_id": 0,
            "workload_name": "host",
            "focusos_confidence": 100.0,
            "anomaly_score": score,
            "trigger": "rule" if violations else "learned_deviation",
        }
        if violations:
            payload["guardrails"] = violations
        if learned:
            payload["learned_deviations"] = learned
        return payload


def flag_anomaly(
    *,
    payload_provider,
    stop_event: threading.Event | None = None,
    max_ticks: int | None = None,
    poll_interval: float | None = None,
    alert_writer=write_to_alerts_table,
    detector: Detector | None = None,
    state_path: str | None = None,
):
    """Poll ``payload_provider() -> (raw_df, _, metadata)`` and write alerts. Returns tick results
    when ``max_ticks`` is given (tests), otherwise runs until ``stop_event`` is set."""
    interval = float(poll_interval if poll_interval is not None else getattr(config, "ANOMALY_CHECK_INTERVAL_SEC", 5))
    path = state_path if state_path is not None else baseline_progress_path()
    det = detector or Detector()
    if path and len(det.baseline) == 0:
        det.baseline.load(path)
    last_save = time.monotonic()
    last_marker = None
    results: list[dict] = []
    ticks = 0
    while stop_event is None or not stop_event.is_set():
        try:
            raw_df, _, metadata = payload_provider()
            vec = None if raw_df is None or metadata is None else _vector_from_frame(raw_df)
            marker = None if metadata is None else (metadata.get("sys_id"), metadata.get("timestamp"))
            if vec is not None and marker != last_marker:
                last_marker = marker
                alert = det.check(vec)
                if alert is not None:
                    _attach_io_culprit(alert)
                if alert is not None and alert_writer is not None:
                    alert_writer(alert, metadata)
                if max_ticks is not None:
                    results.append({"alert": alert, "baseline_ready": det.baseline.ready})
        except Exception as exc:  # keep the thread alive on a single bad tick
            logger.warning("OS Doctor tick failed: %s", exc)
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            break
        if path and time.monotonic() - last_save >= 300:
            _safe_save(det.baseline, path)
            last_save = time.monotonic()
        if stop_event is not None:
            if stop_event.wait(interval):
                break
        elif interval > 0:
            time.sleep(interval)
    if path:
        _safe_save(det.baseline, path)
    return results


def _attach_io_culprit(alert: dict) -> None:
    """For disk-related alerts, name the process that is doing the I/O right now."""
    trigger = primary_trigger(alert)
    if trigger and FEATURE_DOMAIN.get(trigger[0]) == "io":
        try:
            culprit = sample_top_io_process(window_sec=1.0)
        except OSError:
            culprit = None
        if culprit:
            alert["culprit"] = culprit


def _safe_save(baseline: HostBaseline, path: str) -> None:
    try:
        baseline.save(path)
    except OSError as exc:
        logger.warning("Could not save OS Doctor baseline: %s", exc)
