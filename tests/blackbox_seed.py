"""Test helper: seed ``layer1_sys`` with rows described in BlackBox metric names."""
import sqlite3
from datetime import datetime, timezone

import db

BLACKBOX_METRICS_KEYS = [
    "timestamp",
    "cpu_usage_percent", "cpu_ctx_switches", "cpu_busy_time", "cpu_iowait_time",
    "memory_percent", "memory_used", "swap_percent",
    "disk_read", "disk_write",
    "net_rate_mb_s", "net_bytes_sent", "net_bytes_received",
    "total_processes", "running_processes", "zombie_processes",
    "load_avg1", "load_avg5",
    "avg_temp",
]
_RENAME = {
    "disk_read": "disk_read_mb_s",
    "disk_write": "disk_write_mb_s",
    "net_bytes_received": "net_bytes_recv",
    "load_avg1": "load_avg_1",
    "load_avg5": "load_avg_5",
}


def create_blackbox_table(conn: sqlite3.Connection) -> None:
    db.init_layer1_db(conn)


def write_telemetry(conn: sqlite3.Connection, metrics: dict) -> None:
    data = {}
    for key in BLACKBOX_METRICS_KEYS:
        value = metrics.get(key)
        if key == "timestamp":
            value = datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat(timespec="microseconds")
        data[_RENAME.get(key, key)] = value
    cols = ", ".join(data)
    marks = ", ".join("?" for _ in data)
    conn.execute(f"INSERT INTO layer1_sys ({cols}) VALUES ({marks})", list(data.values()))
    conn.commit()
