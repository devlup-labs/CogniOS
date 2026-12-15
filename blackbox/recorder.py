"""Rolling 30-minute telemetry recorder."""
import os
import sqlite3
import threading
import time
import weakref
from pathlib import Path
import config
from config import BLACKBOX_DB_PATH, BLACKBOX_WINDOW_SEC, BLACKBOX_PRUNE_INTERVAL_SEC

_INIT_BLACKBOX_DB_PATH = BLACKBOX_DB_PATH
_INIT_BLACKBOX_WINDOW_SEC = BLACKBOX_WINDOW_SEC
_INIT_BLACKBOX_PRUNE_INTERVAL_SEC = BLACKBOX_PRUNE_INTERVAL_SEC

_locks_guard = threading.Lock()
_conn_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


class _LockedConnection(sqlite3.Connection):
    """SQLite connection subclass supporting weak references and immediate lock cleanup on close()."""

    def close(self) -> None:
        with _locks_guard:
            _conn_locks.pop(self, None)
        with _prune_times_lock:
            _last_prune_times.pop(id(self), None)
        super().close()


def _get_lock(conn: sqlite3.Connection) -> threading.Lock | None:
    # Return the Lock registered for this connection, or None
    try:
        with _locks_guard:
            return _conn_locks.get(conn)
    except TypeError:
        return None


def _resolve_default_db_path() -> Path:
    raw = (
        BLACKBOX_DB_PATH
        if BLACKBOX_DB_PATH != _INIT_BLACKBOX_DB_PATH
        else getattr(config, "BLACKBOX_DB_PATH", BLACKBOX_DB_PATH)
    )
    path = Path(raw)
    if not path.is_absolute():
        path = Path(config.BASE_DIR) / path
    return path


def _resolve_window_sec() -> float:
    val = (
        BLACKBOX_WINDOW_SEC
        if BLACKBOX_WINDOW_SEC != _INIT_BLACKBOX_WINDOW_SEC
        else getattr(config, "BLACKBOX_WINDOW_SEC", BLACKBOX_WINDOW_SEC)
    )
    return float(val)


def _resolve_prune_interval_sec() -> float:
    val = (
        BLACKBOX_PRUNE_INTERVAL_SEC
        if BLACKBOX_PRUNE_INTERVAL_SEC != _INIT_BLACKBOX_PRUNE_INTERVAL_SEC
        else getattr(config, "BLACKBOX_PRUNE_INTERVAL_SEC", BLACKBOX_PRUNE_INTERVAL_SEC)
    )
    return float(val)


def get_blackbox_conn(db_path: str | Path | None = None) -> sqlite3.Connection:
    # Open a Blackbox database connection
    if db_path is not None and str(db_path) == ":memory:":
        conn = sqlite3.connect(":memory:", check_same_thread=False, factory=_LockedConnection)
    else:
        path = Path(db_path) if db_path is not None else _resolve_default_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False, factory=_LockedConnection)

    try:
        # WAL mode: crash-safe writes — data survive karta hai daemon crash pe bhi
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except Exception:
        conn.close()
        raise

    # Register a dedicated weak-referenced Lock for this connection
    with _locks_guard:
        _conn_locks[conn] = threading.Lock()
    return conn


def create_blackbox_table(conn: sqlite3.Connection) -> None:
    lock = _get_lock(conn)
    with lock if lock else _noop_ctx():
        conn.execute("""
            CREATE TABLE IF NOT EXISTS blackbox_telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,

                -- CPU Metrics
                cpu_usage_percent   REAL,
                cpu_ctx_switches    REAL,
                cpu_busy_time       REAL,
                cpu_iowait_time     REAL,

                -- Memory Metrics
                memory_percent      REAL,
                memory_used         INTEGER,
                swap_percent        REAL,

                -- Disk Metrics
                disk_read           REAL,
                disk_write          REAL,

                -- Network Metrics
                net_rate_mb_s       REAL,
                net_bytes_sent      INTEGER,
                net_bytes_received  INTEGER,

                -- Process Metrics
                total_processes     INTEGER,
                running_processes   INTEGER,
                zombie_processes    INTEGER,

                -- System load
                load_avg1           REAL,
                load_avg5           REAL,

                -- Hardware
                avg_temp            REAL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_blackbox_telemetry_timestamp "
            "ON blackbox_telemetry (timestamp)"
        )
        _prune_old_records(conn)
        conn.commit()

BLACKBOX_METRICS_KEYS: list[str] = [
    'timestamp',
    'cpu_usage_percent', 'cpu_ctx_switches', 'cpu_busy_time', 'cpu_iowait_time',
    'memory_percent', 'memory_used', 'swap_percent',
    'disk_read', 'disk_write',
    'net_rate_mb_s', 'net_bytes_sent', 'net_bytes_received',
    'total_processes', 'running_processes', 'zombie_processes',
    'load_avg1', 'load_avg5',
    'avg_temp',
]

class _noop_ctx:
    """Fallback context manager for connections created without a lock."""
    def __enter__(self): return self
    def __exit__(self, *_): pass


def write_telemetry(conn: sqlite3.Connection, metrics: dict) -> None:
    data: dict = {k: metrics.get(k) for k in BLACKBOX_METRICS_KEYS}
    # Always store a float timestamp for time-range queries
    if data.get('timestamp') is None or not isinstance(data['timestamp'], (int, float)):
        data['timestamp'] = time.time()

    cols         = ", ".join(data.keys())
    placeholders = ", ".join("?" for _ in data)

    # acquire lock before writing (shared connection across threads)
    lock = _get_lock(conn)
    with lock if lock else _noop_ctx():
        conn.execute(
            f"INSERT INTO blackbox_telemetry ({cols}) VALUES ({placeholders})",
            list(data.values())
        )
        _prune_old_records(conn)
        conn.commit()


        
_prune_times_lock = threading.Lock()
_last_prune_times: dict[int, float] = {}
_last_prune_time = 0.0
_last_prune_sentinel = 0.0


def _prune_old_records(conn: sqlite3.Connection, now: float | None = None) -> None:
    global _last_prune_time, _last_prune_sentinel
    current_time = time.time() if now is None else now
    prune_interval = _resolve_prune_interval_sec()
    conn_key = id(conn)

    # Per-connection/database locked prune timer with legacy `_last_prune_time` override compatibility
    with _prune_times_lock:
        if _last_prune_time != _last_prune_sentinel:
            if _last_prune_time == 0.0:
                _last_prune_times.clear()
            else:
                _last_prune_times[conn_key] = _last_prune_time
            _last_prune_sentinel = _last_prune_time
        last_ts = _last_prune_times.get(conn_key, 0.0)
        if current_time - last_ts < prune_interval:
            return
        _last_prune_times[conn_key] = current_time

    # Fetch the persistent last_beat from the heartbeat table to survive shutdowns
    try:
        cursor = conn.execute("SELECT last_beat FROM blackbox_heartbeat WHERE id = 1")
        row = cursor.fetchone()
        latest_timestamp = row[0] if row and row[0] is not None else current_time
    except sqlite3.OperationalError:
        # Fallback if the heartbeat table hasn't been initialized yet
        latest_timestamp = current_time

    # Use min() so that during an offline gap, we anchor to the shutdown time 
    # rather than jumping forward to the current live clock and deleting history.
    base_time = min(current_time, latest_timestamp)
    cutoff = base_time - _resolve_window_sec()

    conn.execute("DELETE FROM blackbox_telemetry WHERE timestamp < ?", (cutoff,))


def get_window_rows(conn: sqlite3.Connection,
                    start_time: float,
                    end_time: float) -> list[dict]:
    # Fetch telemetry in the requested inclusive time range
    lock = _get_lock(conn)
    with lock if lock else _noop_ctx():
        cursor = conn.execute("""
            SELECT * FROM blackbox_telemetry
            WHERE timestamp BETWEEN ? AND ?
            ORDER BY timestamp ASC
        """, (start_time, end_time))
        cols = [d[0] for d in cursor.description]
        return [dict(zip(cols, row)) for row in cursor.fetchall()]


