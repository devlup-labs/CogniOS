import os
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from focusos import process_state


class TestProcessStatePersistence(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "test.db")
        process_state._registry.clear()

    def tearDown(self):
        process_state._registry.clear()
        self.temp_dir.cleanup()

    def make_data(self, pid):
        return {
            "pid": pid,
            "name": "test-process",
            "create_time": 12345.0,
            "original_nice": 0,
            "original_affinity": [0, 1],
            "original_ionice": [2, 4],
            "policy": "DEFAULT",
            "timestamp": 12345.0,
        }

    def test_saved_entry_survives_reload(self):
        pid = 12345
        data = self.make_data(pid)

        process_state._db_save(pid, data, self.db_path)
        process_state._registry.clear()

        process_state._db_load(self.db_path)

        self.assertIn(pid, process_state._registry)
        self.assertEqual(process_state._registry[pid]["name"], "test-process")
        self.assertEqual(
            process_state._registry[pid]["create_time"], 12345.0
        )

    def test_ionice_round_trip(self):
        pid = 12346
        data = self.make_data(pid)

        process_state._db_save(pid, data, self.db_path)
        process_state._registry.clear()

        process_state._db_load(self.db_path)

        self.assertEqual(
            process_state._registry[pid]["original_ionice"], [2, 4]
        )

    def test_pid_reuse_is_not_restored(self):
        pid = 12347
        data = self.make_data(pid)

        process_state._db_save(pid, data, self.db_path)
        process_state._db_load(self.db_path)

        mock_proc = Mock()
        mock_proc.create_time.return_value = 99999.0

        original_delete = process_state._db_delete

        with patch.object(
            process_state.psutil, "Process", return_value=mock_proc
        ), patch.object(
            process_state,
            "_db_delete",
            side_effect=lambda process_id: original_delete(
                process_id, self.db_path
            ),
        ):
            result = process_state.restore_process(pid)

        self.assertFalse(result)
        self.assertNotIn(pid, process_state._registry)
        mock_proc.nice.assert_not_called()

        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT pid FROM process_state_registry WHERE pid = ?",
                (pid,),
            ).fetchone()

        self.assertIsNone(row)


if __name__ == "__main__":
    unittest.main()
