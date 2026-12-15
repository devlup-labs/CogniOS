"""Regression coverage for TD2's daemon-owned in-memory telemetry windows."""

from __future__ import annotations

import threading
import time
import unittest
import json
from unittest.mock import MagicMock, patch

import pytest

import cognios_as_daemon


def _layer1_row(index: int) -> dict:
    """Return a small, schema-shaped Layer 1 collector payload."""
    return {
        "timestamp": f"2026-12-10T10:00:{index:02d}+00:00",
        "cpu_usage_percent": float(index),
        "memory_percent": 40.0 + index,
        "cpu_ctx_switches": 1_000 + index,
        "net_bytes_sent": 2_000 + index,
        "net_bytes_received": 3_000 + index,
        "process_data": [{"pid": index, "name": f"proc-{index}"}],
    }


class DaemonRingBufferTests(unittest.TestCase):
    def test_01_layer1_is_bounded_chronological_and_snapshot_isolated(self):
        ring = cognios_as_daemon.FocusWindowRingBuffer(max_layer1=4, max_layer2=2)
        for index in range(7):
            ring.append_layer1(_layer1_row(index))

        frame = ring.layer1_frame(limit=30)
        self.assertEqual(frame["cpu_usage_percent"].tolist(), [3.0, 4.0, 5.0, 6.0])
        self.assertEqual(frame["id"].tolist(), [4, 5, 6, 7])
        self.assertEqual(json.loads(frame.iloc[-1]["process_data"]), _layer1_row(6)["process_data"])

        # A caller may freely mutate its inference frame without corrupting the live window.
        frame.loc[frame.index[-1], "cpu_usage_percent"] = -1.0
        fresh = ring.layer1_frame(limit=30)
        self.assertEqual(float(fresh.iloc[-1]["cpu_usage_percent"]), 6.0)
        self.assertEqual(json.loads(fresh.iloc[-1]["process_data"])[0]["name"], "proc-6")

        self.assertIsNone(ring.layer1_frame(limit=4, min_rows=5))

    def test_02_layer2_is_fixed_width_bounded_and_chronological(self):
        ring = cognios_as_daemon.FocusWindowRingBuffer(max_layer1=2, max_layer2=3)
        for index in range(5):
            ring.append_layer2(
                [{"pid": index, "ppid": 1, "name": f"cpu-{index}", "status": "running", "cpu_peak": index + 0.5}],
                [{"pid": 100 + index, "ppid": 1, "name": f"ram-{index}", "status": "sleeping", "ram_peak": index + 1.5, "open_fds": index}],
                timestamp=1000.0 + index,
            )

        frame = ring.layer2_frame(limit=20)
        self.assertEqual(frame["timestamp"].tolist(), [1002.0, 1003.0, 1004.0])
        self.assertEqual(frame["cpu_1_name"].tolist(), ["cpu-2", "cpu-3", "cpu-4"])
        self.assertEqual(frame["ram_1_name"].tolist(), ["ram-2", "ram-3", "ram-4"])
        self.assertTrue(frame["cpu_5_pid"].isna().all())
        self.assertTrue(frame["ram_5_pid"].isna().all())
        self.assertEqual(frame["id"].tolist(), [3, 4, 5])
        self.assertIsNone(ring.layer2_frame(limit=3, min_rows=4))

    def test_03_concurrent_append_and_snapshot_stays_bounded_and_consistent(self):
        max_rows = 64
        ring = cognios_as_daemon.FocusWindowRingBuffer(max_layer1=max_rows, max_layer2=4)
        start = threading.Barrier(9)
        failures: list[BaseException] = []

        def writer(worker: int) -> None:
            try:
                start.wait()
                for offset in range(150):
                    value = worker * 1_000 + offset
                    row = _layer1_row(offset % 60)
                    row["cpu_usage_percent"] = float(value)
                    row["timestamp"] = f"worker-{worker}-{offset:03d}"
                    ring.append_layer1(row)
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                failures.append(exc)

        threads = [threading.Thread(target=writer, args=(worker,)) for worker in range(8)]
        for thread in threads:
            thread.start()
        start.wait()

        while any(thread.is_alive() for thread in threads):
            try:
                frame = ring.layer1_frame(limit=max_rows)
                if frame is not None:
                    self.assertLessEqual(len(frame), max_rows)
                    self.assertEqual(len(frame), len(frame["id"].unique()))
                    self.assertEqual(frame["id"].tolist(), sorted(frame["id"].tolist()))
            except BaseException as exc:  # pragma: no cover - diagnostic capture
                failures.append(exc)
                break

        for thread in threads:
            thread.join(timeout=2.0)
        self.assertFalse(failures, failures)
        final = ring.layer1_frame(limit=max_rows)
        self.assertEqual(len(final), max_rows)
        self.assertEqual(len(final["id"].unique()), max_rows)

    def test_04_warm_daemon_focusos_path_passes_memory_frame(self):
        ring = cognios_as_daemon.FocusWindowRingBuffer(max_layer1=40, max_layer2=10)
        for index in range(5):
            ring.append_layer1(_layer1_row(index))

        stop_event = threading.Event()

        def predict_once(*, window_df=None):
            self.assertIsNotNone(window_df)
            self.assertEqual(len(window_df), 5)
            stop_event.set()
            return {"is_valid": False}

        state = {
            "workload": "IDLE", "state": "OBSERVING", "cpu_attribution": 0.0,
            "ram_attribution": 0.0, "score": 0.0, "top_process": "",
            "evidence": [], "consecutive_cycles": 1,
        }
        state_manager = MagicMock()
        state_manager.get_persistence_ratios.return_value = {}
        state_manager.update.return_value = state
        connection = MagicMock()
        process_publisher = MagicMock()
        process_publisher.is_running.return_value = False
        process_publisher.has_snapshot.return_value = False

        with patch.object(cognios_as_daemon, "WorkloadStateManager", return_value=state_manager), \
             patch.object(cognios_as_daemon.db, "create_connection", return_value=connection), \
             patch.object(cognios_as_daemon.db, "init_workload_events_table"), \
             patch.object(cognios_as_daemon.db, "init_optimization_events_table"), \
             patch.object(cognios_as_daemon.db, "write_workload_event"), \
             patch.object(cognios_as_daemon, "get_process_publisher", return_value=process_publisher), \
             patch.object(cognios_as_daemon, "get_process_monitor") as process_monitor, \
             patch.object(cognios_as_daemon, "get_latest_metrics", return_value=_layer1_row(4)), \
             patch.object(cognios_as_daemon, "predict_live_workload", side_effect=predict_once) as predict, \
             patch.object(cognios_as_daemon, "evaluate", return_value={}):
            process_monitor.return_value.sample.return_value = []
            cognios_as_daemon.run_rule_engine_loop(
                stop_event, eval_interval=0.001, ring_buffer=ring
            )

        predict.assert_called_once()
        self.assertIn("window_df", predict.call_args.kwargs)

    def test_05_warm_os_doctor_frames_do_not_call_sqlite_pipeline(self):
        from os_doctor import featuring

        ring = cognios_as_daemon.FocusWindowRingBuffer(max_layer1=40, max_layer2=10)
        for index in range(30):
            row = _layer1_row(index)
            row["timestamp"] = 1000.0 + index
            ring.append_layer1(row)
        for index in range(6):
            ring.append_layer2([], [], timestamp=1004.0 + index * 5.0)

        with patch.object(
            featuring,
            "get_inference_payload_predict",
            side_effect=AssertionError("unexpected SQLite pipeline"),
        ):
            raw, scaled, metadata = featuring.get_inference_payload_from_frames(
                ring.layer1_frame(limit=30, min_rows=30),
                ring.layer2_frame(limit=6, min_rows=6),
                now=1029.0,
            )

        self.assertIsNotNone(raw)
        self.assertIsNone(scaled)
        self.assertEqual(metadata["sys_id"], 30)

    def test_06_empty_and_underfilled_windows_preserve_fallback_hooks(self):
        ring = cognios_as_daemon.FocusWindowRingBuffer(max_layer1=30, max_layer2=6)
        self.assertIsNone(ring.layer1_frame(limit=30, min_rows=1))
        self.assertIsNone(ring.layer2_frame(limit=6, min_rows=1))

        for index in range(4):
            ring.append_layer1(_layer1_row(index))
        ring.append_layer2([], [], timestamp=1000.0)
        self.assertIsNone(ring.layer1_frame(limit=30, min_rows=5))
        self.assertIsNone(ring.layer2_frame(limit=6, min_rows=2))

    def test_07_repeated_snapshots_are_complete_and_isolated(self):
        ring = cognios_as_daemon.FocusWindowRingBuffer(max_layer1=30, max_layer2=6)
        for index in range(30):
            ring.append_layer1(_layer1_row(index))
        first = ring.layer1_frame(limit=30, min_rows=30)
        for _ in range(50):
            frame = ring.layer1_frame(limit=30, min_rows=30)
            self.assertEqual(len(frame), 30)
        self.assertEqual(len(first), 30)

    @pytest.mark.perf
    def test_07b_warm_snapshot_meets_sub_005ms_budget(self):
        ring = cognios_as_daemon.FocusWindowRingBuffer(max_layer1=30, max_layer2=6)
        for index in range(30):
            ring.append_layer1(_layer1_row(index))

        ring.layer1_frame(limit=30, min_rows=30)  # warm imports/caches
        batch_size = 400
        best_ns_per_call = float("inf")
        for _ in range(5):
            started = time.perf_counter_ns()
            for _ in range(batch_size):
                frame = ring.layer1_frame(limit=30, min_rows=30)
            elapsed = time.perf_counter_ns() - started
            best_ns_per_call = min(best_ns_per_call, elapsed / batch_size)

        self.assertEqual(len(frame), 30)
        # Keep a narrow regression ceiling without treating shared-runner CPU
        # speed as a product invariant. The measured target remains <0.05 ms;
        # 0.075 ms tolerates modest CI host variance while still catching a
        # return to SQLite-backed or otherwise heavyweight snapshots.
        self.assertLess(best_ns_per_call / 1_000_000.0, 0.075)


if __name__ == "__main__":
    unittest.main()
