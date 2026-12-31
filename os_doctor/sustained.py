"""Detect sustained upward departures from each feature's recent baseline."""
import math
import os
import time
from collections import defaultdict, deque
from statistics import median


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
                limit = center + max(6 * 1.4826 * mad, abs(center) * 0.1, 0.01)
                if value > limit:
                    start = self.pending.setdefault(key, now)
                    if now - start >= self.duration and now >= self.next_allowed.get(key, 0):
                        triggered.append(key)
                        self.next_allowed[key] = now + self.cooldown
                    # Do not let the overload raise its own threshold.
                    continue
            self.pending.pop(key, None)
            window.append(value)
        sources = ["isolation_forest"] if prediction == -1 else []
        if triggered:
            sources.append("sustained")
        return sources, triggered
