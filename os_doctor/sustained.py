"""Detect sustained upward departures from each feature's recent baseline."""
import math
import os
import time
from collections import defaultdict, deque
from statistics import median


# Minimum increase in each metric's native units when idle MAD is zero.
MIN_RISE = {
    "cpu_usage_percent": 10, "memory_percent": 2, "cpu_iowait_time": 3,
    "cpu_usage_percent_gradient": 1, "memory_percent_gradient": 0.2,
    "cpu_psi_some_avg10": 5, "memory_psi_full_avg10": 2,
    "io_psi_some_avg10": 3, "io_psi_full_avg10": 2,
    "nr_running_per_core": 0.5, "involuntary_context_switch_rate": 50,
    "disk_read_mb_s": 5, "disk_write_mb_s": 5, "swap_out_rate": 5,
    "major_page_fault_rate": 5, "direct_reclaim_rate": 5,
    "open_fds_gradient": 2, "thread_count_gradient": 1,
    "zombie_process_count": 1, "thermal_throttling_events": 1,
    "cpu_frequency_deviation": 0.1, "io_latency": 1,
}


class SustainedDetector:
    def __init__(self, duration=None, cooldown=None):
        self.duration = float(os.getenv("COGNIOS_SUSTAIN_SECONDS", "10") if duration is None else duration)
        self.cooldown = float(os.getenv("COGNIOS_COOLDOWN_SECONDS", "60") if cooldown is None else cooldown)
        if not all(math.isfinite(v) and v >= 0 for v in (self.duration, self.cooldown)):
            raise ValueError("Detector intervals must be finite and nonnegative")
        self.history = defaultdict(lambda: deque(maxlen=60))
        self.pending = {}
        self.next_allowed = {}

    def evaluate(self, values, prediction, now=None):
        """Return both sources together so a sample produces at most one alert."""
        now = time.monotonic() if now is None else now
        triggered = []
        for key in set(self.pending) - values.keys():
            del self.pending[key]
        for key, value in values.items():
            window = self.history[key]
            if not math.isfinite(value):
                self.pending.pop(key, None)
                continue
            if len(window) >= 3:
                center = median(window)
                mad = median(abs(x - center) for x in window)
                limit = center + max(6 * 1.4826 * mad, abs(center) * 0.1, MIN_RISE.get(key, 1))
                if value > limit:
                    start = self.pending.setdefault(key, now)
                    if now - start >= self.duration and start >= self.next_allowed.get(key, 0):
                        triggered.append(key)
                        self.next_allowed[key] = now + self.cooldown
                    # Learn lasting changes after confirmation. The start time
                    # stays fixed, so the same episode cannot alert twice.
                    if now - start >= self.duration:
                        window.append(value)
                    continue
            self.pending.pop(key, None)
            window.append(value)
        sources = ["isolation_forest"] if prediction == -1 else []
        if triggered:
            sources.append("sustained")
        return sources, triggered
