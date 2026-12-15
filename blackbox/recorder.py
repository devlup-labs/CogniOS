"""BlackBox read side: the last N minutes of ``layer1_sys`` in the telemetry database.

BlackBox keeps no telemetry copy of its own. The daemon already writes one
``layer1_sys`` row per second and prunes it; replay and crash analysis read the
same rows. Only the heartbeat table (see ``heartbeat.py``) is BlackBox-specific.
"""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import config
from utils.helpers import to_utc_epoch

# layer1_sys column -> key the replay analytics expect
_WINDOW_COLUMNS = (
    ("timestamp", "timestamp"),
    ("cpu_usage_percent", "cpu_usage_percent"),
    ("cpu_ctx_switches", "cpu_ctx_switches"),
    ("cpu_busy_time", "cpu_busy_time"),
    ("cpu_iowait_time", "cpu_iowait_time"),
    ("memory_percent", "memory_percent"),
    ("memory_used", "memory_used"),
    ("swap_percent", "swap_percent"),
    ("disk_read_mb_s", "disk_read"),
    ("disk_write_mb_s", "disk_write"),
    ("net_rate_mb_s", "net_rate_mb_s"),
    ("net_bytes_sent", "net_bytes_sent"),
    ("net_bytes_recv", "net_bytes_received"),
    ("total_processes", "total_processes"),
    ("running_processes", "running_processes"),
    ("zombie_processes", "zombie_processes"),
    ("load_avg_1", "load_avg1"),
    ("load_avg_5", "load_avg5"),
    ("avg_temp", "avg_temp"),
)
_WINDOW_SQL = (
    "SELECT " + ", ".join(src for src, _ in _WINDOW_COLUMNS)
    + " FROM layer1_sys WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp ASC"
)


def _resolve_default_db_path() -> Path:
    path = Path(getattr(config, "BLACKBOX_DB_PATH", config.DB_PATH))
    if not path.is_absolute():
        path = Path(config.BASE_DIR) / path
    return path


def get_blackbox_conn(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open the telemetry database (WAL, crash-safe) for BlackBox use."""
    if db_path is not None and str(db_path) == ":memory:":
        conn = sqlite3.connect(":memory:", check_same_thread=False)
    else:
        path = Path(db_path) if db_path is not None else _resolve_default_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except Exception:
        conn.close()
        raise
    return conn


def _iso(epoch: float) -> str:
    clamped = min(max(float(epoch), 0.0), 253402300799.0)  # keep datetime in its valid range
    return datetime.fromtimestamp(clamped, tz=timezone.utc).isoformat(timespec="microseconds")


def get_window_rows(conn: sqlite3.Connection, start_time: float, end_time: float) -> list[dict]:
    """Return ``layer1_sys`` rows in the inclusive epoch range, oldest first, with epoch timestamps."""
    try:
        fetched = conn.execute(_WINDOW_SQL, (_iso(start_time), _iso(end_time))).fetchall()
    except sqlite3.OperationalError:
        return []  # layer1_sys not created yet
    keys = [dst for _, dst in _WINDOW_COLUMNS]
    rows = []
    for values in fetched:
        row = dict(zip(keys, values))
        epoch = to_utc_epoch(row["timestamp"])
        if epoch is None:
            continue
        row["timestamp"] = epoch
        rows.append(row)
    return rows
