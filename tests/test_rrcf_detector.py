import numpy as np

from os_doctor.rrcf_detector import RRCFDetector


def trained_detector():
    rng = np.random.default_rng(42)
    detector = RRCFDetector()

    for sample in rng.normal(size=(200, 12)):
        assert not detector.is_anomaly(sample)

    return detector


def test_no_flags_during_warmup():
    detector = RRCFDetector(warmup=10, threshold=0)

    rng = np.random.default_rng(42)

    for sample in rng.normal(size=(10, 12)):
        assert not detector.is_anomaly(sample)


def test_clear_spike_is_flagged():
    detector = trained_detector()
    before = detector._samples_seen

    assert detector.is_anomaly(np.full(12, 100.0))
    assert detector._samples_seen == before


def test_normal_data_mostly_not_flagged():
    detector = trained_detector()
    rng = np.random.default_rng(123)

    flags = [
        detector.is_anomaly(sample)
        for sample in rng.normal(size=(100, 12))
    ]

    assert sum(flags) <= 10


def test_save_load_preserves_scores(tmp_path):
    detector = trained_detector()
    sample = np.full(12, 2.0)

    path = tmp_path / "detector.pkl"
    detector.save(str(path))

    restored = RRCFDetector.load(str(path))

    assert detector.score(sample) == restored.score(sample)
    assert detector.threshold == restored.threshold
    assert detector._samples_seen == restored._samples_seen


def test_sliding_window():
    detector = RRCFDetector(
        num_trees=5, tree_size=10, warmup=30
    )
    rng = np.random.default_rng(42)

    for sample in rng.normal(size=(30, 12)):
        detector.update(sample)

    assert list(detector._indices) == list(range(20, 30))

    for tree in detector._forest:
        assert len(tree.leaves) == 10


def test_scoring_does_not_learn():
    detector = trained_detector()
    before = list(detector._indices)
    sample = np.full(12, 10.0)

    first = detector.score(sample)
    second = detector.score(sample)

    assert first == second
    assert list(detector._indices) == before

    for tree in detector._forest:
        assert set(tree.leaves) == set(before)


def test_supports_current_feature_count():
    detector = RRCFDetector(num_trees=5, warmup=10)
    rng = np.random.default_rng(42)

    for sample in rng.normal(size=(10, 24)):
        assert not detector.is_anomaly(sample)

    assert np.isfinite(detector.score(np.ones(24)))


def test_direct_update_calibrates_threshold():
    detector = RRCFDetector(num_trees=5, warmup=20)
    rng = np.random.default_rng(42)

    for sample in rng.normal(size=(20, 12)):
        detector.update(sample)

    assert detector.threshold is not None
    assert np.isfinite(detector.threshold)
    assert detector.threshold > 0


def test_duplicate_samples():
    detector = RRCFDetector(
        num_trees=5, tree_size=10, warmup=20
    )
    sample = np.ones(12)

    for _ in range(30):
        assert not detector.is_anomaly(sample)

    assert len(detector._indices) == 10
    assert detector.score(sample) == 0.0

    for tree in detector._forest:
        assert len(tree.leaves) == 10
        assert tree.root.n == 10

    assert detector.is_anomaly(np.full(12, 100.0))


def test_invalid_inputs():
    import pytest

    detector = RRCFDetector(num_trees=5)
    detector.update(np.ones(12))

    for sample in (
        np.array([]),
        np.ones((2, 12)),
        np.ones(11),
        np.full(12, np.nan),
        np.full(12, np.inf),
    ):
        with pytest.raises(ValueError):
            detector.update(sample)

        with pytest.raises(ValueError):
            detector.score(sample)

        with pytest.raises(ValueError):
            detector.is_anomaly(sample)

    assert detector._samples_seen == 1


def test_invalid_configuration():
    import pytest

    for kwargs in (
        {"num_trees": 0},
        {"tree_size": 0},
        {"warmup": -1},
    ):
        with pytest.raises(ValueError):
            RRCFDetector(**kwargs)


def test_persistence_continued_learning(tmp_path):
    detector = RRCFDetector(num_trees=5, warmup=20)
    rng = np.random.default_rng(42)

    for sample in rng.normal(size=(10, 12)):
        detector.update(sample)

    path = tmp_path / "detector.pkl"
    detector.save(str(path))
    restored = RRCFDetector.load(str(path))

    for sample in rng.normal(size=(30, 12)):
        assert detector.score(sample) == restored.score(sample)
        assert detector.is_anomaly(sample) == restored.is_anomaly(sample)

    assert detector.threshold == restored.threshold
    assert detector._samples_seen == restored._samples_seen
    assert list(detector._indices) == list(restored._indices)


def test_rejected_anomaly_preserves_state():
    detector = trained_detector()
    rng = np.random.default_rng(42)
    probes = rng.normal(size=(10, 12))

    before_scores = [detector.score(x) for x in probes]
    before_indices = list(detector._indices)
    before_count = detector._samples_seen
    before_next = detector._next_index

    for _ in range(5):
        assert detector.is_anomaly(np.full(12, 100.0))

    assert detector._samples_seen == before_count
    assert detector._next_index == before_next
    assert list(detector._indices) == before_indices
    assert [detector.score(x) for x in probes] == before_scores
