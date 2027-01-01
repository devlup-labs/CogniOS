"""Daemon entry point for CogniOS — runs Layer 1 and Layer 2 collection concurrently."""
import ctypes
import os
import sys
import time
import json
import signal
import threading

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
from collectors.layer1_system import collect_layer1_metrics
from collectors.layer2_process import collect_layer2_metrics
from config import DB_PATH
import config
from logging_utils import get_layer_logger
from notifier import run_notifier, update_metrics, notify, notify_critical

from blackbox.recorder import get_blackbox_conn, create_blackbox_table, write_telemetry
from blackbox.heartbeat import (
    create_heartbeat_table,
    update_heartbeat,
    full_crash_check,
    mark_graceful_shutdown,
)
from blackbox.replay import replay
from blackbox.incidents import create_incidents_table, save_incident

from focusos.rules.rule_engine import evaluate
from focusos.state_manager import WorkloadStateManager, WorkloadState
from focusos.policy import get_policy
from focusos.optimisation import apply_policy, restore_workload_state, describe_privileges
from focusos.models.classifier import predict_live_workload

_current_doctor_workload = {"id": 2, "confidence": 0.85}


class _Snapshot:
    """Latest value published by one collector thread and read by others.

    Layer 1 and Layer 2 sampling is expensive (Layer 2 alone spends ~5s
    polling every process), and collect_layer1_metrics() keeps rate state in
    module globals, so calling the collectors from a second thread both
    doubles the overhead and corrupts the rate calculations. Each collector
    runs in exactly one thread and publishes its result here instead.
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._value = None
        self._seq = 0

    def publish(self, value):
        with self._cond:
            self._value = value
            self._seq += 1
            self._cond.notify_all()

    def get(self):
        with self._cond:
            return self._value

    def wait_newer(self, seen_seq, timeout):
        """Block until a value newer than seen_seq is published; returns (seq, value)."""
        with self._cond:
            self._cond.wait_for(lambda: self._seq > seen_seq, timeout=timeout)
            return self._seq, self._value


_layer1_snapshot = _Snapshot()
_layer2_snapshot = _Snapshot()

# FocusOS considers up to this many processes from each of the CPU and RAM
# rankings; the layer2_proc table still stores only the top 5 of each.
FOCUSOS_TOP_N = 20

def _get_workload_for_doctor():
    return _current_doctor_workload["id"], _current_doctor_workload["confidence"]


def _humanize_duration(seconds):
    parts = []
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        value, seconds = divmod(int(round(seconds)), size)
        if value:
            parts.append(f"{value} {unit}{'' if value == 1 else 's'}")
    if len(parts) > 1:
        return ", ".join(parts[:-1]) + " and " + parts[-1]
    return parts[0] if parts else "0 seconds"


def run_layer1_loop(stop_event):
    logger = get_layer_logger("layer1")
    logger.info(f"Starting Layer 1 collection. Saving metrics to '{DB_PATH}' every 1 second.")

    conn = create_connection(DB_PATH)
    bb_conn = get_blackbox_conn()
    create_blackbox_table(bb_conn)
    create_heartbeat_table(bb_conn)
    create_incidents_table(bb_conn)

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
        # Save the window before this session writes and prunes anything.
        save_incident(bb_conn, crash_info["last_beat"], signals)
        result = replay(bb_conn, crash_time=crash_info["last_beat"])
        logger.warning("BlackBox pre-crash timeline:\n" + result['timeline_text'])
    else:
        logger.info(
            "Previous session ended cleanly "
            f"(heartbeat gap = {crash_info['heartbeat_gap']:.1f}s)"
        )

    tick = 0
    # Sample once per second: sleep only for what's left of the second, so the
    # time spent collecting and writing (~0.3 s) doesn't stretch it to ~1.3 s.
    next_tick = time.monotonic()

    try:
        while not stop_event.is_set():
            tick += 1
            next_tick += 1.0
            try:
                metrics = collect_layer1_metrics()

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
                    json.dumps(metrics['process_data']),
                    sum(metrics['num_threads']) if isinstance(metrics.get('num_threads'), list) else int(metrics.get('num_threads') or 0),
                    # OS Doctor columns + udp_tcp_ratio, passed by name
                    **{col: metrics.get(col) for col in list(LAYER1_NEW_COLUMNS) + ['udp_tcp_ratio']}
                )

                # --- Write to BlackBox rolling-window DB ---
                write_telemetry(bb_conn, metrics)
                update_heartbeat(bb_conn)
                update_metrics(metrics)
                _layer1_snapshot.publish(metrics)

                logger.info(f"Successfully saved metrics for timestamp: {metrics['timestamp']}")

            except Exception as e:
                logger.error(f"Error collecting or writing metrics: {e}")

            remaining = next_tick - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            else:
                # A slow tick (e.g. a stalled disk): start a fresh schedule
                # instead of firing back-to-back samples to catch up.
                next_tick = time.monotonic()

    finally:
        logger.info("Stopping Layer 1 collection. Shutting down gracefully...")
        mark_graceful_shutdown(bb_conn)
        conn.close()
        bb_conn.close()

def run_layer2_loop(stop_event):
    logger = get_layer_logger("layer2")
    conn = None
    try:
        conn = create_layer2_connection()
        init_layer2_db(conn)
    except Exception as e:
        # FocusOS still needs the samples, so keep collecting without the DB.
        logger.warning(f"Layer 2 DB unavailable, collecting without persisting ({e})")
        conn = None

    baselines = {}
    logger.info("Starting Layer 2 collection.")
    try:
        while not stop_event.is_set():
            try:
                top_cpu, top_mem, baselines = collect_layer2_metrics(baselines, top_n=FOCUSOS_TOP_N)
                _layer2_snapshot.publish((top_cpu, top_mem))
                if conn is not None:
                    write_layer2(conn, top_cpu, top_mem)
                if top_cpu and top_mem:
                    logger.info(
                        f"Snapshot committed at t={time.time():.0f} | "
                        f"top_cpu={top_cpu[0]['name']} score={top_cpu[0]['cpu_score']} | "
                        f"top_ram={top_mem[0]['name']} score={top_mem[0]['ram_score']}"
                    )
            except Exception as e:
                logger.warning(f"Layer 2 cycle failed: {e}")
                stop_event.wait(timeout=5)
    finally:
        if conn is not None:
            conn.close()
        logger.info("Layer 2 thread exited.")


def run_rule_engine_loop(stop_event):
    logger = get_layer_logger("focusos")
    logger.info("Starting FocusOS Deterministic Rule Engine loop.")
    
    logger.info(f"FocusOS privileges: {describe_privileges()}")

    state_manager = WorkloadStateManager()
    conn = None
    seen_layer2 = 0

    try:
        conn = db.create_connection(DB_PATH)
        db.init_workload_events_table(conn)
        db.init_optimization_events_table(conn)

        contention_threshold = getattr(config, "RULE_SYSTEM_CPU_CONTENTION", 35.0)

        while not stop_event.is_set():
            try:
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

                # Evaluate once per fresh Layer 2 snapshot (published every ~5s).
                # Short timeout so a stop request is noticed promptly.
                seq, layer2 = _layer2_snapshot.wait_newer(seen_layer2, timeout=2)
                sys_metrics = _layer1_snapshot.get()
                if seq == seen_layer2 or layer2 is None or sys_metrics is None:
                    continue
                seen_layer2 = seq
                top_cpu, top_mem = layer2
                # Normalize field names and deduplicate processes appearing in both top_cpu and top_mem
                seen_pids = set()
                active_processes = []
                for p in (top_cpu + top_mem):
                    pid = p.get("pid")
                    if pid is not None and pid in seen_pids:
                        continue
                    if pid is not None:
                        seen_pids.add(pid)
                    active_processes.append({
                        "pid": pid,
                        "name": p.get("name", ""),
                        "cpu_percent": float(p.get("cpu_peak") or p.get("cpu_percent") or 0.0),
                        "memory_rss_mb": float(p.get("ram_peak") or p.get("memory_rss_mb") or 0.0),
                    })

                now = time.time()

                # memory_used comes in bytes from layer1 — convert to MB for attribution math
                sys_metrics_norm = dict(sys_metrics)
                mem_bytes = sys_metrics_norm.get("memory_used", 0)
                sys_metrics_norm["memory_used"] = float(mem_bytes) / (1024 * 1024) if mem_bytes > 1024 else float(mem_bytes)

                # Get ML Inference for current window
                ml_result = predict_live_workload()

                # Evaluate against deterministic workload rules
                scores = evaluate(active_processes, sys_metrics_norm)
                state = state_manager.update(scores, sys_metrics_norm, ml_inference=ml_result)

                # Dynamically sync FocusOS detected workload to OS Doctor anomaly baseline
                wl_map = {
                    "IDLE": 0, "BROWSING": 1, "CODING": 2, "COMPILATION": 2,
                    "MEDIA_PROCESSING": 2, "GAMING": 3, "VIDEO_CALL": 1,
                }
                _current_doctor_workload["id"] = wl_map.get(state.get("workload", "").upper(), 2)
                _current_doctor_workload["confidence"] = float(state.get("ml_confidence", 0.85) or 0.85)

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
                    state.get("ml_confidence", 0.0),
                    state.get("ml_workload", "IDLE"),
                    json.dumps(state.get("ml_probabilities", {}))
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

    except Exception as e:
        logger.error(f"Fatal error initializing Rule Engine loop: {e}")
    finally:
        # Never leave processes re-prioritised after the daemon stops.
        try:
            restored = restore_workload_state(conn)
            if restored:
                logger.info(f"Restored {restored} processes to original priorities on shutdown.")
        except Exception as e:
            logger.error(f"Priority restore on shutdown failed: {e}")
        if conn:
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

    def _request_shutdown(signum, frame):
        stop_event.set()
    signal.signal(signal.SIGINT, _request_shutdown)
    signal.signal(signal.SIGTERM, _request_shutdown)

    # Import OS Doctor modules
    from os_doctor.i_forest_predict import flag_anomaly
    from os_doctor.llm_layer import run_llm_daemon

    notify("CogniOS", "CogniOS started")

    t1 = threading.Thread(target=run_layer1_loop, args=(stop_event,), daemon=True)
    t2 = threading.Thread(target=run_layer2_loop, args=(stop_event,), daemon=True)
    t3 = threading.Thread(target=run_rule_engine_loop, args=(stop_event,), daemon=True)
    t4 = threading.Thread(target=flag_anomaly, args=(_get_workload_for_doctor,), daemon=True)
    t5 = threading.Thread(target=run_llm_daemon, daemon=True)
    t6 = threading.Thread(target=run_notifier, args=(stop_event,), daemon=True)
    
    t1.start()
    t2.start()
    t3.start()
    t4.start()
    t5.start()
    t6.start()

    try:
        while t1.is_alive() or t2.is_alive() or t3.is_alive():
            time.sleep(1)
    except KeyboardInterrupt:
        stop_event.set()
        t1.join(timeout=2)
        t2.join(timeout=2)
        t3.join(timeout=2)
    finally:
        if os.path.exists(pid_file):
            try:
                os.remove(pid_file)
            except Exception:
                pass


if __name__ == "__main__":
    run_daemon()
