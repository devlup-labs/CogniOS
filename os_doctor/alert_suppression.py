"""Skip a new alert when the user already marked a similar one as normal."""
import json
import math
import pathlib
import sqlite3
import time

from config import (
    ALERTS_DB_PATH,
    ALERTS_TABLE_NAME,
    OS_DOCTOR_FEEDBACK_EXPIRY_DAYS,
    OS_DOCTOR_SIMILARITY_THRESHOLD,
    RULE_CPU_ACTIVE_THRESHOLD,
)
from os_doctor.featuring import ML_FEATURES

# Change in raw units that still counts as noise near zero. Other features use 1.0.
_FEATURE_UNITS = {
    "nr_running_per_core": 1,
    "involuntary_context_switch_rate": 500,
    "uninterruptible_d_state_count": 2,
    "cpu_usage_percent": 10,
    "cpu_usage_percent_gradient": 20,
    "cpu_iowait_time": 5,
    "cpu_psi_some_avg10": 5,
    "memory_percent": 5,
    "memory_percent_gradient": 1,
    "memory_psi_full_avg10": 2,
    "direct_reclaim_rate": 100,
    "major_page_fault_rate": 50,
    "swap_out_rate": 1,
    "disk_read_mb_s": 10,
    "disk_write_mb_s": 10,
    "io_latency": 5,
    "io_psi_some_avg10": 5,
    "io_psi_full_avg10": 5,
    "open_fds_gradient": 50,
    "thread_count_gradient": 20,
    "zombie_process_count": 5,
    "cpu_frequency_deviation": 1000,
    "thermal_throttling_events": 0.5,
    "tcp_retrans_rate": 5,
}

# Features with a ceiling of 100.
_PERCENT_FEATURES = {
    "cpu_usage_percent", "cpu_iowait_time", "cpu_psi_some_avg10", "memory_percent",
    "memory_psi_full_avg10", "io_psi_some_avg10", "io_psi_full_avg10",
}

# Features that change sign from tick to tick.
_SIGNED_FEATURES = {
    "cpu_usage_percent_gradient", "memory_percent_gradient", "open_fds_gradient",
    "thread_count_gradient", "cpu_frequency_deviation",
}


def _log_ratio(new, old, unit):
    return abs(math.log((unit + new) / (unit + old)))


def _feature_distance(feature, new, old):
    unit = _FEATURE_UNITS.get(feature, 1.0)
    if feature in _SIGNED_FEATURES:
        # Only moving further from zero counts; the other side of zero starts from 0.
        old_same = abs(old) if new * old > 0 else 0.0
        return max(0.0, math.log((unit + abs(new)) / (unit + old_same)))
    if feature in _PERCENT_FEATURES:
        # The free part counts too, or memory 60% -> 95% would look close.
        return max(_log_ratio(new, old, unit), _log_ratio(100 - new, 100 - old, unit))
    return _log_ratio(new, old, unit)


def _leaders(metadata):
    """(CPU leader, RAM leader) by name, as PIDs change on restart. None if unknown."""
    cpu, ram = metadata.get("cpu_1_name"), metadata.get("ram_1_name")
    if not all(isinstance(name, str) and name.strip() for name in (cpu, ram)):
        return None
    # On an idle CPU the leader is arbitrary. False can never equal a name.
    if metadata["cpu_1_cpu_peak"] < RULE_CPU_ACTIVE_THRESHOLD:
        cpu = False
    return cpu, ram


def _distance(data, metadata, old_data, old_metadata):
    """Largest single feature distance, or None if the alerts cannot be compared."""
    leaders = _leaders(metadata)
    if data["workload_id"] != old_data["workload_id"] or leaders is None or leaders != _leaders(old_metadata):
        return None
    # A quiet-hour alert (#132) is about the time of day, so a daytime answer does not cover it.
    if data.get("rule", "forest") != old_data.get("rule", "forest"):
        return None
    # The marked alert must cover every detector: "forest is normal" says nothing about a sustained spike.
    forest = ["isolation_forest"]  # alerts stored before "detectors" existed
    if not set(data.get("detectors", forest)) <= set(old_data.get("detectors", forest)):
        return None
    largest = 0.0
    for feature in ML_FEATURES:
        new, old = data["raw"][feature], old_data["raw"][feature]
        if not (math.isfinite(new) and math.isfinite(old)):
            return None
        largest = max(largest, _feature_distance(feature, new, old))
    return largest


def find_normal_match(data, metadata, db_path=None):
    """
    Return (alert_id, distance) of a similar alert the user marked normal, or
    None if the new alert must be stored. The newest answer on a similar alert
    decides. Never raises: any problem reading feedback stores the alert.
    """
    if db_path is None:
        db_path = ALERTS_DB_PATH
    try:
        now = time.time()
        # Read-only, so this can never create the database or the feedback table.
        uri = pathlib.Path(db_path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            # A "normal" dated in the future (clock changed) could outlive its expiry.
            rows = conn.execute(
                f"SELECT a.id, f.label, a.data, a.metadata FROM alert_feedback f "
                f"JOIN {ALERTS_TABLE_NAME} a ON a.id = f.alert_id "
                "WHERE f.ts > ? AND (f.label = 'real' OR f.ts <= ?) "
                "ORDER BY f.ts DESC, f.rowid DESC",
                (now - OS_DOCTOR_FEEDBACK_EXPIRY_DAYS * 86400, now),
            ).fetchall()
        finally:
            conn.close()

        for alert_id, label, old_data, old_metadata in rows:
            try:
                distance = _distance(data, metadata, json.loads(old_data), json.loads(old_metadata))
            except Exception:
                continue  # one broken row must not disable the others
            if distance is not None and distance <= OS_DOCTOR_SIMILARITY_THRESHOLD:
                return (alert_id, distance) if label == "normal" else None
    except Exception as e:
        # No feedback table is the normal state until the user can answer alerts.
        if "no such table" not in str(e):
            print(f"[predict] Could not read alert feedback, storing the alert: {e}")
    return None
