"""The daemon must not load the XGBoost classifier (removed from the runtime path)."""

import os
import subprocess
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DaemonImportTests(unittest.TestCase):
    def test_01_importing_daemon_does_not_load_xgboost(self):
        code = (
            "import sys, cognios_as_daemon;"
            "bad = [m for m in ('xgboost',) if m in sys.modules];"
            "print(','.join(bad))"
        )
        out = subprocess.run(
            [sys.executable, "-c", code], cwd=REPO_ROOT, capture_output=True, text=True, timeout=120,
            env={**os.environ, "PYTHONPATH": REPO_ROOT},
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "", f"Daemon import pulled in: {out.stdout.strip()}")


if __name__ == "__main__":
    unittest.main()
