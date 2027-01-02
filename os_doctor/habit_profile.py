"""Habit-aware rules for OS Doctor: compare load with what this machine usually does.

Reads the ``usage_profile`` table (filled by issue #131) and never writes to it.
Columns: weekday (0 = Monday), hour, metric, mean, std, samples.
Weekday and hour are local time.
"""
import math
import sqlite3
from datetime import datetime
from pathlib import Path

from config import (
    OS_DOCTOR_HABIT_CHECKS,
    OS_DOCTOR_HABIT_MIN_SAMPLES,
    OS_DOCTOR_HABIT_MIN_STD,
    OS_DOCTOR_HABIT_Z_LIMIT,
)
from os_doctor.featuring import ML_FEATURES

# ML feature -> names it may have in usage_profile; agree the name with #131.
PROFILE_METRICS = {
    "cpu_usage_percent": ("cpu_usage_percent", "cpu_percent"),
    "memory_percent": ("memory_percent", "mem_percent"),
    "io_psi_some_avg10": ("io_psi_some_avg10", "psi_io"),
}
# A longer hole between samples (suspend, collector restart) ends a streak.
MAX_GAP_SEC = 60


class HabitRules:
    """Busy-hour rescaling and the quiet-hour alert, for one prediction loop."""

    def __init__(self, db_path):
        # Read-only URI: a missing database is an error, never a new empty file.
        self.uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        self._last = None      # time of the previous sample
        self._hour = None      # its (weekday, hour)
        self._run = {}         # feature -> consecutive checks, positive = high, negative = normal
        self._raised = set()   # features already alerted in this episode

    def usual(self, local):
        """{feature: (mean, std)} for the metrics with a usable profile for this local hour."""
        try:
            conn = sqlite3.connect(self.uri, uri=True, timeout=1.0)
            try:
                rows = conn.execute(
                    "SELECT metric, mean, std, samples FROM usage_profile WHERE weekday = ? AND hour = ?",
                    (local.weekday(), local.hour),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return {}

        usable = {}
        for metric, mean, std, samples in rows:
            try:
                mean, std, samples = float(mean), float(std), float(samples)
            except (TypeError, ValueError):
                continue
            # All three metrics are percentages: with a wider spread even 0 -> 100 would
            # stay within the limit, so the hour says nothing about habits.
            if (samples >= OS_DOCTOR_HABIT_MIN_SAMPLES and math.isfinite(mean)
                    and 0 <= std < 100 / OS_DOCTOR_HABIT_Z_LIMIT):
                usable[metric] = (mean, max(std, OS_DOCTOR_HABIT_MIN_STD))

        return {
            feature: next(usable[name] for name in names if name in usable)
            for feature, names in PROFILE_METRICS.items()
            if any(name in usable for name in names)
        }

    def check(self, raw, scaled, timestamp):
        """Compare one sample with its hour.

        Parameters
        ----------
        raw : dict of feature -> value
        scaled : the forest's 1xN array (not modified)
        timestamp : ISO string from the inference metadata (UTC)

        Returns
        -------
        (rescaled, unusual)
            ``rescaled`` is a copy of ``scaled`` with habitual values measured against
            the hour instead. ``unusual`` lists the metrics that just became a
            quiet-hour alert.
        """
        local = datetime.fromisoformat(timestamp).astimezone()
        usual = self.usual(local)
        z_scores = {feature: (raw[feature] - mean) / std for feature, (mean, std) in usual.items()}

        rescaled = scaled.copy()
        for feature, z in z_scores.items():
            # A value beyond the limit keeps its normal scaling: habit does not explain it.
            if abs(z) < OS_DOCTOR_HABIT_Z_LIMIT:
                # 1.349 std = the IQR of a normal distribution, RobustScaler's unit.
                rescaled[0, ML_FEATURES.index(feature)] = z / 1.349

        gap = None if self._last is None else (local - self._last).total_seconds()
        hour = (local.weekday(), local.hour)
        if gap is None or not 0 <= gap <= MAX_GAP_SEC or hour != self._hour:
            self._run.clear()
            self._raised.clear()
        self._last, self._hour = local, hour
        if gap == 0:  # collector stopped: the same row again is not another check
            return rescaled, []

        unusual = []
        for feature in PROFILE_METRICS:
            run = self._run.get(feature, 0)
            if feature not in z_scores:
                run = 0
            elif z_scores[feature] >= OS_DOCTOR_HABIT_Z_LIMIT:
                run = max(run, 0) + 1
            else:
                run = min(run, 0) - 1
            self._run[feature] = run

            if run >= OS_DOCTOR_HABIT_CHECKS and feature not in self._raised:
                self._raised.add(feature)
                unusual.append({
                    "metric": feature,
                    "value": round(float(raw[feature]), 2),
                    "usual": round(usual[feature][0], 2),
                    "z": round(float(z_scores[feature]), 1),
                })
            elif run <= -OS_DOCTOR_HABIT_CHECKS:
                self._raised.discard(feature)
        return rescaled, unusual
