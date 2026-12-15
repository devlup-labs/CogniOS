"""PSI/kernel rules plus a baseline learned on this host (no Isolation Forest)."""

import os
import tempfile
import unittest

import numpy as np
import pandas as pd

from os_doctor.detector import Detector, HostBaseline, flag_anomaly, read_baseline_progress
from os_doctor.featuring import ML_FEATURES

IDX = {name: i for i, name in enumerate(ML_FEATURES)}


def _vec(rng, **overrides):
    v = np.zeros(len(ML_FEATURES))
    v[IDX["cpu_usage_percent"]] = 20.0 + rng.normal(0, 1.0)
    v[IDX["memory_percent"]] = 40.0 + rng.normal(0, 0.5)
    v[IDX["disk_write_mb_s"]] = 1.0 + abs(rng.normal(0, 0.1))
    for name, val in overrides.items():
        v[IDX[name]] = val
    return v


def _trained_detector(samples=60):
    rng = np.random.default_rng(1)
    det = Detector(baseline=HostBaseline(capacity=200, min_samples=samples))
    for _ in range(samples):
        assert det.check(_vec(rng)) is None
    return det, rng


class DetectorTests(unittest.TestCase):
    def test_01_hard_rule_fires_from_the_first_tick(self):
        det = Detector(baseline=HostBaseline(capacity=50, min_samples=40))
        alert = det.check(_vec(np.random.default_rng(0), memory_psi_full_avg10=10.0))
        self.assertIsNotNone(alert)
        self.assertEqual(alert["trigger"], "rule")
        self.assertEqual(alert["guardrails"][0]["feature"], "memory_psi_full_avg10")
        self.assertLess(alert["anomaly_score"], 0)

    def test_02_no_learned_alert_before_the_learning_period_ends(self):
        det = Detector(baseline=HostBaseline(capacity=200, min_samples=60))
        rng = np.random.default_rng(2)
        for _ in range(30):
            det.check(_vec(rng))
        for _ in range(5):
            self.assertIsNone(det.check(_vec(rng, disk_write_mb_s=500.0, cpu_psi_some_avg10=5.0)))
        self.assertFalse(det.baseline.ready)
        self.assertAlmostEqual(det.baseline.progress, len(det.baseline) / 60.0)

    def test_03_big_deviation_without_pressure_never_alerts(self):
        det, rng = _trained_detector()
        for _ in range(10):
            self.assertIsNone(det.check(_vec(rng, disk_write_mb_s=500.0)))

    def test_04_sustained_deviation_with_pressure_alerts_after_three_checks(self):
        det, rng = _trained_detector()
        results = [det.check(_vec(rng, disk_write_mb_s=500.0, cpu_psi_some_avg10=5.0)) for _ in range(3)]
        self.assertIsNone(results[0])
        self.assertIsNone(results[1])
        alert = results[2]
        self.assertIsNotNone(alert)
        self.assertEqual(alert["trigger"], "learned_deviation")
        top = alert["learned_deviations"][0]
        self.assertEqual(top["feature"], "disk_write_mb_s")
        self.assertGreaterEqual(abs(top["z"]), 6.0)

    def test_05_a_single_spike_resets_the_streak(self):
        det, rng = _trained_detector()
        spike = dict(disk_write_mb_s=500.0, cpu_psi_some_avg10=5.0)
        self.assertIsNone(det.check(_vec(rng, **spike)))
        self.assertIsNone(det.check(_vec(rng, **spike)))
        self.assertIsNone(det.check(_vec(rng)))
        self.assertIsNone(det.check(_vec(rng, **spike)))

    def test_06_baseline_survives_a_restart(self):
        det, _ = _trained_detector()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "baseline.json")
            det.baseline.save(path)
            fresh = HostBaseline(capacity=200, min_samples=60)
            self.assertTrue(fresh.load(path))
            self.assertTrue(fresh.ready)
            self.assertEqual(read_baseline_progress(path)["percent"], 100)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("not json")
            self.assertFalse(HostBaseline().load(path))

    def test_07_flag_anomaly_writes_alerts_and_skips_repeated_rows(self):
        rng = np.random.default_rng(3)
        written = []
        frame = pd.DataFrame([_vec(rng, memory_psi_full_avg10=10.0)], columns=ML_FEATURES)
        meta = {"sys_id": 1, "timestamp": "2026-12-15T10:00:00+00:00"}
        out = flag_anomaly(
            payload_provider=lambda: (frame, None, meta),
            max_ticks=3,
            poll_interval=0,
            alert_writer=lambda payload, metadata: written.append(payload),
            detector=Detector(baseline=HostBaseline(capacity=50, min_samples=40)),
            state_path="",
        )
        self.assertEqual(len(written), 1)  # the same row is scored once
        self.assertEqual(len(out), 1)


if __name__ == "__main__":
    unittest.main()
