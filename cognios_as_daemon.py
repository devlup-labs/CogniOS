"""Daemon entry point for CogniOS — runs Layer 1 and Layer 2 collection concurrently."""
import ctypes
import math
import os
import sys
import time
import json
import signal
import threading
from collections import deque

import pandas as pd

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from db import (
    create_connection,
    write_layer1,
    create_layer2_connection,
    init_layer2_db,
    write_layer2,
    ensure_wal_mode,
    LAYER1_NEW_COLUMNS,
)
import db
from collectors.layer1_system import collect_layer1_metrics, get_cached_layer1_snapshot
from collectors.layer2_process import collect_layer2_metrics
from collectors.process_monitor import get_process_monitor, get_process_publisher
from config import DB_PATH
import config
from logging_utils import get_layer_logger
from notifier import run_notifier, update_metrics, get_latest_metrics, notify, notify_critical

from blackbox.recorder import get_blackbox_conn, create_blackbox_table, write_telemetry
from blackbox.heartbeat import (
    create_heartbeat_table,
    update_heartbeat,
    full_crash_check,
    mark_graceful_shutdown,
)
from blackbox.replay import replay

from focusos.rules.rule_engine import evaluate
from focusos.state_manager import WorkloadStateManager, WorkloadState
from focusos.policy import get_policy
from focusos.optimisation import apply_policy, restore_workload_state


class FocusWindowRingBuffer:
    """Thread-safe daemon-owned telemetry windows for live inference.

    Rows use the persisted SQLite schema so FocusOS and OS Doctor can consume
    the same frames without coupling inference to disk reads. SQLite remains
    the durable history and the fallback for offline tools and cold starts.
    """

    def __init__(self, max_layer1: int = 168, max_layer2: int = 24):
        self.max_layer1 = max(2, int(max_layer1))
        self.max_layer2 = max(1, int(max_layer2))
        self._layer1 = deque(maxlen=self.max_layer1)
        self._layer2 = deque(maxlen=self.max_layer2)
        self._layer1_id = 0
        self._layer2_id = 0
        self._lock = threading.RLock()
        self._layer1_frame = pd.DataFrame()
        self._layer2_frame = pd.DataFrame()

    @staticmethod
    def _layer1_row(metrics: dict, row_id: int) -> dict:
        threads = metrics.get("num_threads")
        thread_count = sum(threads) if isinstance(threads, list) else int(threads or 0)
        process_data = metrics.get("process_data", "[]")
        if not isinstance(process_data, str):
            process_data = json.dumps(_sanitize_json_payload(process_data), allow_nan=False)
        row = {
            "id": row_id,
            "timestamp": metrics.get("timestamp"),
            "cpu_usage_percent": metrics.get("cpu_usage_percent"),
            "cpu_freq": metrics.get("cpu_current_freq", metrics.get("cpu_freq")),
            "cpu_user_time": metrics.get("cpu_user_time"),
            "cpu_system_time": metrics.get("cpu_system_time"),
            "cpu_idle_time": metrics.get("cpu_idle_time"),
            "cpu_iowait_time": metrics.get("cpu_iowait_time"),
            "cpu_busy_time": metrics.get("cpu_busy_time"),
            "cpu_ctx_switches": metrics.get("cpu_ctx_switches"),
            "memory_percent": metrics.get("memory_percent"),
            "memory_used": metrics.get("memory_used"),
            "memory_available": metrics.get("memory_available"),
            "memory_cached": metrics.get("memory_cached"),
            "memory_buffers": metrics.get("memory_buffers"),
            "swap_percent": metrics.get("swap_percent"),
            "swap_sin": metrics.get("swap_sin"),
            "swap_sout": metrics.get("swap_sout"),
            "disk_usage_percent": metrics.get("disk_usage_percent"),
            "disk_read_mb_s": metrics.get("disk_read", metrics.get("disk_read_mb_s")),
            "disk_write_mb_s": metrics.get("disk_write", metrics.get("disk_write_mb_s")),
            "disk_read_time": metrics.get("disk_read_time"),
            "disk_write_time": metrics.get("disk_write_time"),
            "net_rate_mb_s": metrics.get("net_rate_mb_s"),
            "net_bytes_sent": metrics.get("net_bytes_sent"),
            "net_bytes_recv": metrics.get("net_bytes_received", metrics.get("net_bytes_recv")),
            "net_packets_sent": metrics.get("net_packets_sent"),
            "net_packets_recv": metrics.get("net_packets_received", metrics.get("net_packets_recv")),
            "net_errs": metrics.get("net_errs"),
            "net_drops": metrics.get("net_drops"),
            "load_avg_1": metrics.get("load_avg1", metrics.get("load_avg_1")),
            "load_avg_5": metrics.get("load_avg5", metrics.get("load_avg_5")),
            "load_avg_15": metrics.get("load_avg15", metrics.get("load_avg_15")),
            "total_processes": metrics.get("total_processes"),
            "running_processes": metrics.get("running_processes"),
            "sleeping_processes": metrics.get("sleeping_processes"),
            "zombie_processes": metrics.get("zombie_processes"),
            "avg_temp": metrics.get("avg_temp"),
            "max_temp": metrics.get("max_temp"),
            "battery_percent": metrics.get("battery_percent"),
            "process_data": process_data,
            "num_threads": thread_count,
            "udp_tcp_ratio": metrics.get("udp_tcp_ratio"),
        }
        row.update({column: metrics.get(column) for column in LAYER1_NEW_COLUMNS})
        return row

    @staticmethod
    def _layer2_row(top_cpu: list, top_mem: list, row_id: int, timestamp: float) -> dict:
        row = {"id": row_id, "timestamp": float(timestamp)}
        for prefix, processes, fields in (
            ("cpu", top_cpu, ("pid", "ppid", "name", "status", "cpu_peak")),
            ("ram", top_mem, ("pid", "ppid", "name", "status", "ram_peak", "open_fds")),
        ):
            for index in range(1, 6):
                process = processes[index - 1] if index <= len(processes) else {}
                for field in fields:
                    row[f"{prefix}_{index}_{field}"] = process.get(field)
        return row

    def append_layer1(self, metrics: dict) -> None:
        with self._lock:
            self._layer1_id += 1
            self._layer1.append(self._layer1_row(metrics, self._layer1_id))
            self._layer1_frame = pd.DataFrame.from_records(tuple(self._layer1))

    def append_layer2(self, top_cpu: list, top_mem: list, timestamp: float | None = None) -> None:
        with self._lock:
            self._layer2_id += 1
            self._layer2.append(
                self._layer2_row(top_cpu, top_mem, self._layer2_id, time.time() if timestamp is None else timestamp)
            )
            self._layer2_frame = pd.DataFrame.from_records(tuple(self._layer2))

    def layer1_frame(self, limit: int = 30, min_rows: int = 1):
        with self._lock:
            if len(self._layer1_frame) < int(min_rows):
                return None
            return self._layer1_frame.tail(max(1, int(limit))).copy(deep=True)

    def layer2_frame(self, limit: int = 24, min_rows: int = 1):
        with self._lock:
            if len(self._layer2_frame) < int(min_rows):
                return None
            return self._layer2_frame.tail(max(1, int(limit))).copy(deep=True)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"layer1_rows": len(self._layer1), "layer2_rows": len(self._layer2)}

    def clear(self) -> None:
        with self._lock:
            self._layer1.clear()
            self._layer2.clear()
            self._layer1_frame = pd.DataFrame()
            self._layer2_frame = pd.DataFrame()


_focus_window_ring = FocusWindowRingBuffer()

_doctor_workload_lock = threading.Lock()
_current_doctor_workload = {"id": 0, "confidence": 0.0}
_DOCTOR_WL_MAP = {
    "IDLE": 0,
    "BROWSING": 1,
    "CODING": 2,
    "COMPILATION": 2,
    "MEDIA_PROCESSING": 2,
    "GAMING": 3,
    "VIDEO_CALL": 1,
}


def sync_doctor_workload_from_state(state: dict) -> tuple[int, float]:
    """Update and return OS Doctor's synced (workload_id, confidence) from FocusOS state."""
    cur_state = state.get("state")
    raw_score = state.get("score", 0.0)
    score_val = float(raw_score) if raw_score is not None else 0.0

    with _doctor_workload_lock:
        if cur_state in (WorkloadState.CONFIRMED, WorkloadState.OPTIMIZED):
            next_id = _DOCTOR_WL_MAP.get(str(state.get("workload", "")).upper(), 0)
            next_conf = max(0.0, min(1.0, score_val))
            _current_doctor_workload["id"] = next_id
            _current_doctor_workload["confidence"] = next_conf
        elif cur_state == WorkloadState.IDLE:
            next_conf = max(0.0, min(1.0, max(score_val, 0.70)))
            _current_doctor_workload["id"] = 0
            _current_doctor_workload["confidence"] = next_conf
        else:
            _current_doctor_workload["confidence"] = 0.0
        return _current_doctor_workload["id"], _current_doctor_workload["confidence"]


def _get_workload_for_doctor():
    with _doctor_workload_lock:
        return _current_doctor_workload["id"], _current_doctor_workload["confidence"]


def _sanitize_json_payload(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, list):
        return [_sanitize_json_payload(v) for v in obj]
    if isinstance(obj, tuple):
        return [_sanitize_json_payload(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_json_payload(v) for k, v in obj.items()}
    return obj


def _humanize_duration(seconds):
    parts = []
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        value, seconds = divmod(int(round(seconds)), size)
        if value:
            parts.append(f"{value} {unit}{'' if value == 1 else 's'}")
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    return parts[0] if parts else "0 seconds"


def run_layer1_loop(stop_event, publisher=None, poll_interval: float = 1.0, ring_buffer=None):
    logger = get_layer_logger("layer1")
    logger.info(f"Starting Layer 1 collection. Saving metrics to '{DB_PATH}' every {poll_interval:g} second(s).")

    conn = None
    bb_conn = None
    tick = 0

    try:
        conn = create_connection(DB_PATH)
        bb_conn = get_blackbox_conn()
        create_blackbox_table(bb_conn)
        create_heartbeat_table(bb_conn)

        crash_info = full_crash_check(bb_conn)
        if crash_info["any_crash"]:
            signals = []
            if crash_info["heartbeat_crash"]:
                signals.append("stale heartbeat")
            if crash_info["systemd_crash"]:
                signals.append("system journal")
            logger.warning(
                "Previous session may have crashed! "
                f"Gap = {crash_info['heartbeat_gap']}s; "
                f"signals = {', '.join(signals)}"
            )
            duration = _humanize_duration(crash_info["heartbeat_gap"])
            notify_critical(
                f"CogniOS detected that the previous session may have stopped unexpectedly. "
                f"It was last heard from {duration} ago."
            )
            result = replay(bb_conn)
            logger.warning("BlackBox pre-crash timeline:\n" + result['timeline_text'])
        else:
            logger.info(
                "Previous session ended cleanly "
                f"(heartbeat gap = {crash_info['heartbeat_gap']:.1f}s)"
            )
        while not stop_event.is_set():
            cycle_start = time.monotonic()
            tick += 1
            try:
                if publisher is not None:
                    snap = publisher.get_latest_snapshot(max_age_sec=5.0)
                    metrics = collect_layer1_metrics(process_snapshot=snap)
                else:
                    metrics = collect_layer1_metrics()

                if ring_buffer is not None:
                    ring_buffer.append_layer1(metrics)

                # --- Write to permanent DB (cognios_telemetry.db) ---
                write_layer1(
                    conn,
                    metrics['timestamp'],
                    metrics['cpu_usage_percent'],
                    metrics['cpu_current_freq'],
                    metrics['cpu_user_time'],
                    metrics['cpu_system_time'],
                    metrics['cpu_idle_time'],
                    metrics['cpu_iowait_time'],
                    metrics['cpu_busy_time'],
                    metrics['cpu_ctx_switches'],
                    metrics['memory_percent'],
                    metrics['memory_used'],
                    metrics['memory_available'],
                    metrics['memory_cached'],
                    metrics['memory_buffers'],
                    metrics['swap_percent'],
                    metrics['swap_sin'],
                    metrics['swap_sout'],
                    metrics['disk_usage_percent'],
                    metrics['disk_read'],
                    metrics['disk_write'],
                    metrics['disk_read_time'],
                    metrics['disk_write_time'],
                    metrics['load_avg1'],
                    metrics['load_avg5'],
                    metrics['load_avg15'],
                    metrics['total_processes'],
                    metrics['running_processes'],
                    metrics['sleeping_processes'],
                    metrics['zombie_processes'],
                    metrics['avg_temp'],
                    metrics['max_temp'],
                    metrics['battery_percent'],
                    metrics['net_rate_mb_s'],
                    metrics['net_bytes_sent'],
                    metrics['net_bytes_received'],
                    metrics['net_packets_sent'],
                    metrics['net_packets_received'],
                    metrics['net_errs'],
                    metrics['net_drops'],
                    json.dumps(_sanitize_json_payload(metrics['process_data']), allow_nan=False),
                    sum(metrics['num_threads']) if isinstance(metrics.get('num_threads'), list) else int(metrics.get('num_threads') or 0),
                    # OS Doctor columns + udp_tcp_ratio, passed by name
                    **{col: metrics.get(col) for col in list(LAYER1_NEW_COLUMNS) + ['udp_tcp_ratio']}
                )

                # --- Write to BlackBox rolling-window DB ---
                write_telemetry(bb_conn, metrics)
                update_heartbeat(bb_conn)
                update_metrics(metrics)

                logger.info(f"Successfully saved metrics for timestamp: {metrics['timestamp']}")

            except Exception as e:
                logger.error(f"Error collecting or writing metrics: {e}")

            elapsed = time.monotonic() - cycle_start
            stop_event.wait(timeout=max(0.0, poll_interval - elapsed))

    finally:
        logger.info("Stopping Layer 1 collection. Shutting down gracefully...")
        if bb_conn is not None:
            try:
                mark_graceful_shutdown(bb_conn)
            finally:
                bb_conn.close()
        if conn is not None:
            conn.close()

def run_layer2_loop(
    stop_event,
    retry_delay: float = 5.0,
    publisher=None,
    poll_interval: float = 5.0,
    ring_buffer=None,
):
    logger = get_layer_logger("layer2")
    conn = None
    baselines = {}
    logger.info("Starting Layer 2 collection.")
    try:
        while not stop_event.is_set():
            active_pub = publisher
            if active_pub is None:
                global_pub = get_process_publisher()
                if global_pub.is_running():
                    active_pub = global_pub

            if active_pub is not None:
                if stop_event.wait(timeout=poll_interval):
                    break

            try:
                if conn is None:
                    conn = create_layer2_connection()
                    init_layer2_db(conn)

                if publisher is not None:
                    top_cpu, top_mem, baselines = collect_layer2_metrics(
                        baselines,
                        publisher=publisher,
                    )
                else:
                    top_cpu, top_mem, baselines = collect_layer2_metrics(baselines)
                if ring_buffer is not None:
                    ring_buffer.append_layer2(top_cpu, top_mem)
                write_layer2(conn, top_cpu, top_mem)
                top_cpu_desc = (
                    f"{top_cpu[0]['name']} score={top_cpu[0]['cpu_score']}"
                    if top_cpu
                    else "none"
                )
                top_ram_desc = (
                    f"{top_mem[0]['name']} score={top_mem[0]['ram_score']}"
                    if top_mem
                    else "none"
                )
                logger.info(
                    f"Snapshot committed at t={time.time():.0f} | "
                    f"top_cpu={top_cpu_desc} | "
                    f"top_ram={top_ram_desc}"
                )
            except Exception as e:
                logger.warning(f"Layer 2 cycle error (retrying in {retry_delay}s): {e}")
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                stop_event.wait(timeout=retry_delay)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        logger.info("Layer 2 thread exited.")


def run_rule_engine_loop(stop_event, publisher=None, eval_interval: float = 2.0):
    logger = get_layer_logger("focusos")
    logger.info("Starting FocusOS Deterministic Rule Engine loop.")
    
    state_manager = WorkloadStateManager()
    conn = None

    try:
        conn = db.create_connection(DB_PATH)
        db.init_workload_events_table(conn)
        db.init_optimization_events_table(conn)

        while not stop_event.is_set():
            active_pub = publisher
            if active_pub is None:
                global_pub = get_process_publisher()
                if global_pub.is_running() or global_pub.has_snapshot(max_age_sec=5.0):
                    active_pub = global_pub

            if active_pub is not None and active_pub.is_running() and active_pub.delta_tick_count == 0:
                active_pub.wait_for_delta_tick(stop_event, timeout=1.5)
                if stop_event.is_set():
                    break

            cycle_start = time.monotonic()
            try:
                config.reload_config_overrides_if_changed()
                contention_threshold = float(getattr(config, "RULE_SYSTEM_CPU_CONTENTION", 35.0))
                # If synthetic simulation mode is active, do not overwrite simulated workload state
                sim_file = os.path.join(BASE_DIR, "simulation_state.json")
                if os.path.exists(sim_file):
                    try:
                        with open(sim_file, "r") as f:
                            if json.load(f).get("active"):
                                stop_event.wait(timeout=1.5)
                                continue
                    except Exception:
                        pass

                # Read active processes from shared 1 Hz publisher snapshot (or non-blocking ProcessMonitor fallback)
                if active_pub is not None:
                    active_processes = active_pub.get_focusos_processes(top_n=20)
                else:
                    sampled = get_process_monitor().sample(top_n=20, min_interval_sec=0.1)
                    active_processes = [
                        {
                            "pid": p.get("pid"),
                            "name": p.get("name", ""),
                            "cpu_percent": float(p.get("cpu_percent") or p.get("cpu") or 0.0),
                            "memory_rss_mb": float(p.get("memory_rss_mb") or p.get("rss_mb") or 0.0),
                        }
                        for p in sampled
                    ]

                # Read fresh shared Layer 1 system metrics (notifier or atomic Layer 1 snapshot cache) before sampling
                sys_metrics = get_latest_metrics(max_age_sec=5.0)
                if sys_metrics is None:
                    sys_metrics = get_cached_layer1_snapshot(max_age_sec=5.0)
                if sys_metrics is None:
                    if active_pub is not None:
                        sys_metrics = collect_layer1_metrics(
                            process_snapshot=active_pub.get_latest_snapshot(max_age_sec=5.0)
                        )
                    else:
                        sys_metrics = collect_layer1_metrics()
                now = time.time()

                # memory_used comes in bytes from layer1 — convert to MB for attribution math
                sys_metrics_norm = dict(sys_metrics)
                mem_bytes = sys_metrics_norm.get("memory_used", 0)
                sys_metrics_norm["memory_used"] = float(mem_bytes) / (1024 * 1024) if mem_bytes > 1024 else float(mem_bytes)

                # Evaluate against deterministic workload rules with 8-cycle persistence ratios
                scores = evaluate(
                    active_processes,
                    sys_metrics_norm,
                    persistence_ratios=state_manager.get_persistence_ratios(),
                )
                state = state_manager.update(scores, sys_metrics_norm)

                # Dynamically sync confirmed FocusOS workload to OS Doctor anomaly baseline
                sync_doctor_workload_from_state(state)

                # Persist telemetry event snapshot
                db.write_workload_event(
                    conn,
                    now,
                    state["workload"],
                    state["state"],
                    state["cpu_attribution"],
                    state["ram_attribution"],
                    state["score"],
                    sys_metrics.get("cpu_usage_percent", 0.0),
                    sys_metrics_norm.get("memory_used", 0.0),
                    state["top_process"],
                    json.dumps(state["evidence"]),
                    state["consecutive_cycles"],
                )

                logger.info(
                    f"FocusOS State: {state['state']} | Workload: {state['workload']} | "
                    f"CPU Attr: {state['cpu_attribution']:.0%} | RAM Attr: {state['ram_attribution']:.0%} | "
                    f"Score: {state['score']:.2f} ({state.get('score_source', 'Rule Engine')}) | "
                    f"Procs: {sum(len(s['matched_processes']) for s in scores.values())}"
                )

                # Trigger safety-gated policy optimization on confirmed workload under CPU contention
                if state["state"] == WorkloadState.CONFIRMED:
                    sys_cpu = sys_metrics.get("cpu_usage_percent", 0.0)
                    if sys_cpu >= contention_threshold:
                        policy = get_policy(state["workload"])
                        actions = apply_policy(policy, state, conn)
                        state_manager.mark_optimized()
                        if actions:
                            logger.info(f"Applied optimization policy for {state['workload']}: {len(actions)} actions executed.")
                            notify("FocusOS Optimized", f"Prioritized {state['workload']} ({len(actions)} process adjustments applied).")
                    else:
                        logger.info(f"Workload CONFIRMED ({state['workload']}) but CPU contention below threshold ({sys_cpu:.1f}% < {contention_threshold}%), skipping optimization.")

                elif state["state"] == WorkloadState.RESTORING:
                    restored = restore_workload_state(conn)
                    if restored > 0:
                        logger.info(f"Restored {restored} processes to original scheduling priorities.")
                        notify("FocusOS Restored", f"Restored {restored} processes to default priorities.", urgency="low")

            except Exception as e:
                logger.error(f"Error in Rule Engine loop: {e}")

            elapsed = time.monotonic() - cycle_start
            stop_event.wait(timeout=max(0.0, eval_interval - elapsed))

    except Exception as e:
        logger.error(f"Fatal error initializing Rule Engine loop: {e}")
    finally:
        if conn:
            try:
                restore_workload_state(conn)
            except Exception as e:
                logger.warning(f"Error restoring workload state during shutdown: {e}")
            conn.close()
        logger.info("Stopping FocusOS Rule Engine loop.")


def run_daemon():
    if sys.platform == "linux":
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        prctl.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)
        if prctl(15, b"cognios-daemon", 0, 0, 0) != 0:
            get_layer_logger("daemon").warning("Could not set process name to cognios-daemon.")

    ensure_wal_mode(DB_PATH)

    pid_file = os.path.join(BASE_DIR, ".cognios_daemon.pid")
    try:
        with open(pid_file, "w") as f:
            json.dump({"pid": os.getpid(), "start_time": time.time()}, f)
    except Exception:
        pass

    stop_event = threading.Event()

    def _request_shutdown(_signum, _frame):
        stop_event.set()
    signal.signal(signal.SIGINT, _request_shutdown)
    signal.signal(signal.SIGTERM, _request_shutdown)

    # Import OS Doctor modules
    from os_doctor.i_forest_predict import flag_anomaly
    from os_doctor.featuring import (
        get_inference_payload_from_frames,
        get_inference_payload_predict,
    )
    from os_doctor.llm_layer import run_llm_daemon

    notify("CogniOS", "CogniOS started")

    publisher = get_process_publisher()
    publisher.start(stop_event)

    ring_buffer = _focus_window_ring
    ring_buffer.clear()

    def _doctor_payload_provider():
        layer1_frame = ring_buffer.layer1_frame(limit=168, min_rows=2)
        layer2_frame = ring_buffer.layer2_frame(limit=24, min_rows=1)
        if layer1_frame is None or layer2_frame is None:
            return get_inference_payload_predict(DB_PATH)
        return get_inference_payload_from_frames(
            layer1_frame,
            layer2_frame,
            now=time.time(),
        )

    t1 = threading.Thread(
        target=run_layer1_loop,
        args=(stop_event, publisher),
        kwargs={"ring_buffer": ring_buffer},
        daemon=True,
    )
    t2 = threading.Thread(
        target=run_layer2_loop,
        args=(stop_event, 5.0, publisher),
        kwargs={"ring_buffer": ring_buffer},
        daemon=True,
    )
    t3 = threading.Thread(
        target=run_rule_engine_loop,
        args=(stop_event, publisher),
        daemon=True,
    )
    t4 = threading.Thread(
        target=flag_anomaly,
        args=(_get_workload_for_doctor,),
        kwargs={
            "stop_event": stop_event,
            "poll_interval": getattr(config, "ANOMALY_CHECK_INTERVAL_SEC", 120),
            "payload_provider": _doctor_payload_provider,
        },
        daemon=True,
    )
    t5 = threading.Thread(
        target=run_llm_daemon,
        kwargs={"stop_event": stop_event},
        daemon=True,
    )
    t6 = threading.Thread(target=run_notifier, args=(stop_event,), daemon=True)
    
    t1.start()
    t2.start()
    t3.start()
    t4.start()
    t5.start()
    t6.start()

    try:
        while not stop_event.is_set() and (t1.is_alive() or t2.is_alive() or t3.is_alive()):
            stop_event.wait(timeout=1.0)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        publisher.stop(timeout=2)
        t1.join(timeout=2)
        t2.join(timeout=2)
        t3.join(timeout=2)
        t4.join(timeout=2)
        t5.join(timeout=2)
        t6.join(timeout=2)
        if os.path.exists(pid_file):
            try:
                os.remove(pid_file)
            except Exception:
                pass


if __name__ == "__main__":
    run_daemon()
