"""Streaming anomaly detection using Robust Random Cut Forest."""

import pickle
from collections import deque

import numpy as np
import rrcf


class RRCFDetector:
    """Online anomaly detector with a bounded sliding window."""

    def __init__(
        self, num_trees=40, tree_size=256, warmup=200, threshold=None
    ):
        if num_trees < 1 or tree_size < 1 or warmup < 0:
            raise ValueError("Invalid forest configuration")

        self.num_trees = num_trees
        self.tree_size = tree_size
        self.warmup = warmup
        self.threshold = threshold

        self._forest = [
            rrcf.RCTree(random_state=i)
            for i in range(num_trees)
        ]
        self._indices = deque()
        self._next_index = 0
        self._samples_seen = 0
        self._warmup_scores = []
        self._dimension = None

    def _validate(self, x):
        x = np.asarray(x, dtype=float)

        if x.ndim != 1 or x.size == 0:
            raise ValueError("Expected a one-dimensional sample")

        if not np.all(np.isfinite(x)):
            raise ValueError("Sample must contain finite values")

        if self._dimension is not None and x.size != self._dimension:
            raise ValueError("Inconsistent sample dimensions")

        return x

    def score(self, x: np.ndarray) -> float:
        """Score a sample without permanently changing the forest."""
        x = self._validate(x)

        if not self._indices:
            return 0.0

        scores = []

        for tree in self._forest:
            random_state = tree.rng.get_state()
            try:
                tree.insert_point(x, index=self._next_index)
                try:
                    scores.append(tree.codisp(self._next_index))
                finally:
                    tree.forget_point(self._next_index)
            finally:
                tree.rng.set_state(random_state)

        return float(np.mean(scores))

    def update(self, x: np.ndarray) -> None:
        """Learn a sample and calibrate the threshold during warmup."""
        x = self._validate(x)
        self._learn(x, self.score(x))

    def _learn(self, x, score):
        """Insert a sample using its previously calculated score."""
        if self._dimension is None:
            self._dimension = x.size

        if len(self._indices) >= self.tree_size:
            oldest = self._indices.popleft()
            for tree in self._forest:
                tree.forget_point(oldest)

        for tree in self._forest:
            tree.insert_point(x.copy(), index=self._next_index)

        self._indices.append(self._next_index)
        self._next_index += 1
        self._samples_seen += 1

        if self._samples_seen <= self.warmup and self.threshold is None:
            self._warmup_scores.append(score)

            if self._samples_seen == self.warmup:
                self.threshold = max(
                    1.0,
                    float(np.percentile(self._warmup_scores, 99)) * 1.5,
                )

    def is_anomaly(self, x: np.ndarray) -> bool:
        """Score first and learn only non-anomalous samples."""
        x = self._validate(x)
        score = self.score(x)

        if self._samples_seen < self.warmup:
            self._learn(x, score)
            return False

        threshold = self.threshold if self.threshold is not None else 10.0

        if score > threshold:
            return True

        self._learn(x, score)
        return False

    def save(self, path: str) -> None:
        """Persist detector state to disk."""
        with open(path, "wb") as file:
            pickle.dump(self, file, protocol=pickle.HIGHEST_PROTOCOL)

    @classmethod
    def load(cls, path: str) -> "RRCFDetector":
        """Restore detector state from a trusted local file."""
        with open(path, "rb") as file:
            detector = pickle.load(file)

        if not isinstance(detector, cls):
            raise TypeError("Invalid detector state")

        return detector
