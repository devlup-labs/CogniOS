
import tempfile
import unittest
from pathlib import Path

import numpy as np

from os_doctor.rrcf_detector import RRCFDetector


class TestRRCFDetector(unittest.TestCase):

    def trained_detector(self):
        rng = np.random.default_rng(42)
        detector = RRCFDetector()

        for sample in rng.normal(size=(200, 12)):
            self.assertFalse(detector.is_anomaly(sample))

        return detector

    def test_no_flags_during_warmup(self):
        detector = RRCFDetector(warmup=10, threshold=0)
        rng = np.random.default_rng(42)

        for sample in rng.normal(size=(10, 12)):
            self.assertFalse(detector.is_anomaly(sample))

    def test_clear_spike_is_flagged(self):
        detector = self.trained_detector()
        before = detector._samples_seen

        self.assertTrue(detector.is_anomaly(np.full(12, 100.0)))
        self.assertEqual(detector._samples_seen, before)

    def test_normal_data_mostly_not_flagged(self):
        detector = self.trained_detector()
        rng = np.random.default_rng(123)

        flags = [
            detector.is_anomaly(sample)
            for sample in rng.normal(size=(100, 12))
        ]

        self.assertLessEqual(sum(flags), 10)

    def test_save_load_preserves_scores(self):
        detector = self.trained_detector()
        sample = np.full(12, 2.0)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "detector.pkl"
            detector.save(str(path))
            restored = RRCFDetector.load(str(path))

        self.assertEqual(detector.score(sample), restored.score(sample))
        self.assertEqual(detector.threshold, restored.threshold)
        self.assertEqual(detector._samples_seen, restored._samples_seen)

    def test_sliding_window(self):
        detector = RRCFDetector(
            num_trees=5, tree_size=10, warmup=30
        )
        rng = np.random.default_rng(42)

        for sample in rng.normal(size=(30, 12)):
            detector.update(sample)

        self.assertEqual(list(detector._indices), list(range(20, 30)))

        for tree in detector._forest:
            self.assertEqual(len(tree.leaves), 10)

    def test_scoring_does_not_learn(self):
        detector = self.trained_detector()
        before = list(detector._indices)
        sample = np.full(12, 10.0)

        first = detector.score(sample)
        second = detector.score(sample)

        self.assertEqual(first, second)
        self.assertEqual(list(detector._indices), before)

        for tree in detector._forest:
            self.assertEqual(set(tree.leaves), set(before))

    def test_supports_current_feature_count(self):
        detector = RRCFDetector(num_trees=5, warmup=10)
        rng = np.random.default_rng(42)

        for sample in rng.normal(size=(10, 24)):
            self.assertFalse(detector.is_anomaly(sample))

        self.assertTrue(np.isfinite(detector.score(np.ones(24))))

    def test_direct_update_calibrates_threshold(self):
        detector = RRCFDetector(num_trees=5, warmup=20)
        rng = np.random.default_rng(42)

        for sample in rng.normal(size=(20, 12)):
            detector.update(sample)

        self.assertIsNotNone(detector.threshold)
        self.assertTrue(np.isfinite(detector.threshold))
        self.assertGreater(detector.threshold, 0)

    def test_duplicate_samples(self):
        detector = RRCFDetector(
            num_trees=5, tree_size=10, warmup=20
        )
        sample = np.ones(12)

        for _ in range(30):
            self.assertFalse(detector.is_anomaly(sample))

        self.assertEqual(len(detector._indices), 10)
        self.assertEqual(detector.score(sample), 0.0)

        for tree in detector._forest:
            self.assertEqual(len(tree.leaves), 10)
            self.assertEqual(tree.root.n, 10)

        self.assertTrue(detector.is_anomaly(np.full(12, 100.0)))

    def test_invalid_inputs(self):
        detector = RRCFDetector(num_trees=5)
        detector.update(np.ones(12))

        for sample in (
            np.array([]),
            np.ones((2, 12)),
            np.ones(11),
            np.full(12, np.nan),
            np.full(12, np.inf),
        ):
            with self.assertRaises(ValueError):
                detector.update(sample)

            with self.assertRaises(ValueError):
                detector.score(sample)

            with self.assertRaises(ValueError):
                detector.is_anomaly(sample)

        self.assertEqual(detector._samples_seen, 1)

    def test_invalid_configuration(self):
        for kwargs in (
            {"num_trees": 0},
            {"tree_size": 0},
            {"warmup": -1},
        ):
            with self.assertRaises(ValueError):
                RRCFDetector(**kwargs)

    def test_persistence_continued_learning(self):
        detector = RRCFDetector(num_trees=5, warmup=20)
        rng = np.random.default_rng(42)

        for sample in rng.normal(size=(10, 12)):
            detector.update(sample)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "detector.pkl"
            detector.save(str(path))
            restored = RRCFDetector.load(str(path))

        for sample in rng.normal(size=(30, 12)):
            self.assertEqual(detector.score(sample), restored.score(sample))
            self.assertEqual(
                detector.is_anomaly(sample),
                restored.is_anomaly(sample),
            )

        self.assertEqual(detector.threshold, restored.threshold)
        self.assertEqual(detector._samples_seen, restored._samples_seen)
        self.assertEqual(
            list(detector._indices), list(restored._indices)
        )

    def test_rejected_anomaly_preserves_state(self):
        detector = self.trained_detector()
        rng = np.random.default_rng(42)

        probes = rng.normal(size=(10, 12))
        before_scores = [detector.score(x) for x in probes]
        before_indices = list(detector._indices)
        before_count = detector._samples_seen
        before_next = detector._next_index

        for _ in range(5):
            self.assertTrue(detector.is_anomaly(np.full(12, 100.0)))

        self.assertEqual(detector._samples_seen, before_count)
        self.assertEqual(detector._next_index, before_next)
        self.assertEqual(list(detector._indices), before_indices)
        self.assertEqual(
            [detector.score(x) for x in probes], before_scores
        )


if __name__ == "__main__":
    unittest.main()

