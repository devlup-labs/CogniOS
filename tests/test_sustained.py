import unittest

from os_doctor.sustained import SustainedDetector


class SustainedTests(unittest.TestCase):
    def setUp(self):
        self.detector = SustainedDetector(duration=10, cooldown=60)
        for t in range(60):
            self.assertEqual(self.sample(t, 10 + t % 3), ([], []))

    def sample(self, t, cpu, memory=20, prediction=1):
        return self.detector.evaluate({"cpu": cpu, "memory": memory}, prediction, t)

    def test_noise_and_brief_spikes_reset_timer(self):
        for t, value in [(60, 90), (65, 10), (70, 90), (79, 90)]:
            self.assertEqual(self.sample(t, value), ([], []))

    def test_single_overload_and_independent_cooldowns(self):
        self.sample(60, 90)
        self.assertEqual(self.sample(70, 90, 80), (["sustained"], ["cpu"]))
        self.assertEqual(self.sample(80, 90, 80), (["sustained"], ["memory"]))
        self.assertEqual(self.sample(130, 90), ([], []))
        self.sample(131, 10)
        self.sample(132, 90)
        self.assertEqual(self.sample(142, 90), (["sustained"], ["cpu"]))

    def test_idle_noise_and_permanent_change(self):
        for t in range(100):
            value = 0 if t < 10 else 1
            self.assertEqual(self.detector.evaluate(
                {"zombie_process_count": value, "cpu_psi_some_avg10": value,
                 "swap_out_rate": value}, 1, t), ([], []))
        alerts = [self.sample(t, 90) for t in range(100, 300)]
        self.assertEqual(sum(bool(features) for _, features in alerts), 1)
        self.assertEqual(self.detector.history["cpu"][0], 90)

    def test_model_can_fire_alone_or_together(self):
        self.assertEqual(self.sample(60, 90, prediction=-1), (["isolation_forest"], []))
        self.assertEqual(self.sample(70, 90, prediction=-1),
                         (["isolation_forest", "sustained"], ["cpu"]))
