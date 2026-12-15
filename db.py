"""Shared database schema and read/write interface."""
from datetime import datetime, timezone
import sqlite3
import time
import config
from config import DB_PATH, TELEMETRY_PRUNE_INTERVAL_SEC, TELEMETRY_RETENTION_SEC
from utils.helpers import format_utc_iso, to_utc_epoch

_last_layer1_prune_times: dict[int, float] = {}
_last_layer2_prune_times: dict[int, float] = {}


def _record_prune_timestamp(tracker: dict[int, float], conn_id: int, current_time: float) -> None:
    if len(tracker) >= 64 and conn_id not in tracker:
        tracker.pop(next(iter(tracker)))
    tracker[conn_id] = current_time


def _harden_connection(conn):
    """Best-effort per-connection pragmas. journal_mode is a one-time, whole-file
    switch — see ensure_wal_mode() for the race-free way to enable it up front."""
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def ensure_wal_mode(db_path=DB_PATH):
    """Switch the DB file to WAL mode once, via a single connection, before any
    concurrent writers open their own connections. Doing this per-connection from
    multiple threads/processes at once races on the initial (non-WAL -> WAL) file
    header rewrite and can raise 'database is locked' even with busy_timeout set."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(layer1_sys)")
        columns = [row[1] for row in cursor.fetchall()]
        needed = {"num_threads": "INTEGER", "udp_tcp_ratio": "REAL", **LAYER1_NEW_COLUMNS}
        for col, col_type in needed.items():
            if col not in columns:
                cursor.execute(f"ALTER TABLE layer1_sys ADD COLUMN {col} {col_type}")
        if columns:
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_layer1_sys_timestamp ON layer1_sys (timestamp)")
        conn.commit()
    except Exception:
        pass
    conn.close()

# layer 2 db code starts here

def create_layer2_connection(db_path=DB_PATH):
    conn = sqlite3.connect(db_path, check_same_thread=False)
    _harden_connection(conn)
    return conn


def init_layer2_db(conn):
    """Initializes the unified layer2_proc table for Layer 2 telemetry."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS layer2_proc (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp           REAL    NOT NULL,
            cpu_1_pid INTEGER, cpu_1_ppid INTEGER, cpu_1_name TEXT, cpu_1_status TEXT, cpu_1_cpu_peak REAL,
            cpu_2_pid INTEGER, cpu_2_ppid INTEGER, cpu_2_name TEXT, cpu_2_status TEXT, cpu_2_cpu_peak REAL,
            cpu_3_pid INTEGER, cpu_3_ppid INTEGER, cpu_3_name TEXT, cpu_3_status TEXT, cpu_3_cpu_peak REAL,
            cpu_4_pid INTEGER, cpu_4_ppid INTEGER, cpu_4_name TEXT, cpu_4_status TEXT, cpu_4_cpu_peak REAL,
            cpu_5_pid INTEGER, cpu_5_ppid INTEGER, cpu_5_name TEXT, cpu_5_status TEXT, cpu_5_cpu_peak REAL,
            ram_1_pid INTEGER, ram_1_ppid INTEGER, ram_1_name TEXT, ram_1_status TEXT, ram_1_peak REAL, ram_1_open_fds REAL,
            ram_2_pid INTEGER, ram_2_ppid INTEGER, ram_2_name TEXT, ram_2_status TEXT, ram_2_peak REAL, ram_2_open_fds REAL,
            ram_3_pid INTEGER, ram_3_ppid INTEGER, ram_3_name TEXT, ram_3_status TEXT, ram_3_peak REAL, ram_3_open_fds REAL,
            ram_4_pid INTEGER, ram_4_ppid INTEGER, ram_4_name TEXT, ram_4_status TEXT, ram_4_peak REAL, ram_4_open_fds REAL,
            ram_5_pid INTEGER, ram_5_ppid INTEGER, ram_5_name TEXT, ram_5_status TEXT, ram_5_peak REAL, ram_5_open_fds REAL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_layer2_proc_timestamp ON layer2_proc (timestamp)")
    conn.commit()


def _prune_layer2_records(
    conn: sqlite3.Connection,
    *,
    latest_timestamp: float | None = None,
    now: float | None = None,
) -> None:
    current_time = time.time() if now is None else float(now)
    prune_interval = float(getattr(config, "TELEMETRY_PRUNE_INTERVAL_SEC", TELEMETRY_PRUNE_INTERVAL_SEC))
    conn_id = id(conn)

    if current_time - _last_layer2_prune_times.get(conn_id, 0.0) < prune_interval:
        return

    _record_prune_timestamp(_last_layer2_prune_times, conn_id, current_time)

    if latest_timestamp is None:
        row = conn.execute("SELECT timestamp FROM layer2_proc ORDER BY id DESC LIMIT 1").fetchone()
        latest_timestamp = float(row[0]) if row and row[0] is not None else current_time

    base_time = min(current_time, float(latest_timestamp))
    retention_sec = float(getattr(config, "TELEMETRY_RETENTION_SEC", TELEMETRY_RETENTION_SEC))
    cutoff = base_time - retention_sec
    conn.execute("DELETE FROM layer2_proc WHERE timestamp < ?", (cutoff,))


def prune_layer2_records(conn: sqlite3.Connection, now: float | None = None) -> None:
    """Explicitly run throttled retention pruning on layer2_proc and commit."""
    _prune_layer2_records(conn, now=now)
    conn.commit()


def write_layer2(conn, top_cpu, top_mem):
    """Store one fixed-width Layer 2 snapshot, padding short process lists."""
    now_ts = time.time()
    values = [now_ts]
    for processes, fields in (
        (top_cpu, ("pid", "ppid", "name", "status", "cpu_peak")),
        (top_mem, ("pid", "ppid", "name", "status", "ram_peak", "open_fds")),
    ):
        for index in range(5):
            process = processes[index] if index < len(processes) else {}
            values.extend(
                process.get(field, "") if field in {"name", "status"} else process.get(field)
                for field in fields
            )

    placeholders = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO layer2_proc VALUES (NULL, {placeholders})", values)
    _prune_layer2_records(conn, latest_timestamp=now_ts, now=now_ts)
    conn.commit()

# layer 2 db code ends here

# layer 1 db code starts here

db_path = DB_PATH

# New raw columns for the OS Doctor 24-feature vector.
# The names here are ALSO the keys in collect_layer1_metrics()'s dict and the
# keyword names accepted by write_layer1(), so one list controls all three.
LAYER1_NEW_COLUMNS = {
    "nr_running_per_core":             "REAL",     # /proc/stat procs_running / cores
    "involuntary_context_switch_rate": "REAL",     # switches per second
    "uninterruptible_d_state_count":   "INTEGER",  # processes in D state
    "cpu_iowait_percent":              "REAL",     # % of CPU time in iowait
    "cpu_psi_some_avg10":              "REAL",     # /proc/pressure/cpu
    "memory_psi_some_avg10":           "REAL",     # /proc/pressure/memory (some)
    "memory_psi_full_avg10":           "REAL",     # /proc/pressure/memory (full)
    "io_psi_some_avg10":               "REAL",     # /proc/pressure/io
    "io_psi_full_avg10":               "REAL",     # /proc/pressure/io
    "direct_reclaim_rate":             "REAL",     # allocstall_* per second
    "major_page_fault_rate":           "REAL",     # pgmajfault per second
    "swap_out_rate":                   "REAL",     # MB/s swapped out
    "io_latency":                      "REAL",     # ms per disk operation
    "system_open_fds":                 "INTEGER",  # /proc/sys/fs/file-nr
    "thermal_throttling_events":       "REAL",     # throttle events per second
    "tcp_retrans_rate":                "REAL",     # TCP retransmits per second
}

def create_connection(db_path):
    conn = sqlite3.connect(db_path, check_same_thread=False)
    _harden_connection(conn)
    cursor = conn.cursor()
    cursor.execute('''CREATE TABLE IF NOT EXISTS layer1_sys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,

            cpu_usage_percent REAL,
            cpu_freq REAL,
            cpu_user_time REAL,
            cpu_system_time REAL,
            cpu_idle_time REAL,
            cpu_iowait_time REAL,
            cpu_busy_time REAL,
            cpu_ctx_switches REAL,

            memory_percent REAL,
            memory_used INTEGER,
            memory_available INTEGER,
            memory_cached INTEGER,
            memory_buffers INTEGER,
            swap_percent REAL,
            swap_sin INTEGER,
            swap_sout INTEGER,

            disk_usage_percent REAL,
            disk_read_mb_s REAL,
            disk_write_mb_s REAL,
            disk_read_time INTEGER,
            disk_write_time INTEGER,

            net_rate_mb_s REAL,
            net_bytes_sent INTEGER,
            net_bytes_recv INTEGER,
            net_packets_sent INTEGER,
            net_packets_recv INTEGER,
            net_errs INTEGER,
            net_drops INTEGER,

            load_avg_1 REAL,
            load_avg_5 REAL,
            load_avg_15 REAL,
            total_processes INTEGER,
            running_processes INTEGER,
            sleeping_processes INTEGER,
            zombie_processes INTEGER,

            avg_temp REAL,
            max_temp REAL,
            battery_percent REAL,
            process_data TEXT,
            num_threads INTEGER
        )
    ''')

    # CREATE TABLE IF NOT EXISTS does nothing on an existing DB, so add any
    # missing columns here (num_threads + the OS Doctor columns + udp_tcp_ratio).
    cursor.execute("PRAGMA table_info(layer1_sys)")
    columns = [row[1] for row in cursor.fetchall()]
    needed = {"num_threads": "INTEGER", "udp_tcp_ratio": "REAL", **LAYER1_NEW_COLUMNS}
    for col, col_type in needed.items():
        if col not in columns:
            try:
                cursor.execute(f"ALTER TABLE layer1_sys ADD COLUMN {col} {col_type}")
            except sqlite3.OperationalError:
                pass

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_layer1_sys_timestamp ON layer1_sys (timestamp)")
    conn.commit()
    return conn

def _prune_layer1_records(
    conn: sqlite3.Connection,
    *,
    latest_timestamp=None,
    now: float | None = None,
) -> None:
    current_time = time.time() if now is None else float(now)
    prune_interval = float(getattr(config, "TELEMETRY_PRUNE_INTERVAL_SEC", TELEMETRY_PRUNE_INTERVAL_SEC))
    conn_id = id(conn)

    if current_time - _last_layer1_prune_times.get(conn_id, 0.0) < prune_interval:
        return

    _record_prune_timestamp(_last_layer1_prune_times, conn_id, current_time)

    if latest_timestamp is None:
        row = conn.execute("SELECT timestamp FROM layer1_sys ORDER BY id DESC LIMIT 1").fetchone()
        latest_timestamp = row[0] if row else None

    row_epoch = to_utc_epoch(latest_timestamp) if latest_timestamp is not None else None
    base_time = min(current_time, row_epoch) if row_epoch is not None else current_time
    retention_sec = float(getattr(config, "TELEMETRY_RETENTION_SEC", TELEMETRY_RETENTION_SEC))
    cutoff_epoch = base_time - retention_sec
    cutoff_iso = format_utc_iso(datetime.fromtimestamp(cutoff_epoch, tz=timezone.utc))

    conn.execute(
        "DELETE FROM layer1_sys WHERE timestamp >= '1970-01-01' AND timestamp < ?",
        (cutoff_iso,),
    )


def prune_layer1_records(conn: sqlite3.Connection, now: float | None = None) -> None:
    """Explicitly run throttled retention pruning on layer1_sys and commit."""
    _prune_layer1_records(conn, now=now)
    conn.commit()

def write_layer1(conn, timestamp, cpu_usage_percent, cpu_freq, cpu_user_time, cpu_system_time, cpu_idle_time, cpu_iowait_time, cpu_busy_time, cpu_ctx_switches, memory_percent, memory_used, memory_available, memory_cached, memory_buffers, swap_percent, swap_sin, swap_sout, disk_usage_percent, disk_read_mb_s, disk_write_mb_s, disk_read_time, disk_write_time, load_avg_1, load_avg_5, load_avg_15, total_processes, running_processes, sleeping_processes, zombie_processes, avg_temp, max_temp, battery_percent, net_rate_mb_s, net_bytes_sent, net_bytes_recv, net_packets_sent, net_packets_recv, net_errs, net_drops, process_data, num_threads, **new_columns):
    # new_columns: the OS Doctor values + udp_tcp_ratio, passed by name.
    # Missing ones are stored as NULL. An unknown name is a typo, so fail loudly.
    _all_extra_columns = {**LAYER1_NEW_COLUMNS, "udp_tcp_ratio": "REAL"}
    unknown = set(new_columns) - set(_all_extra_columns)
    if unknown:
        raise ValueError(f"write_layer1: unknown column(s) {sorted(unknown)}")

    column_names = [
        "timestamp", "cpu_usage_percent", "cpu_freq", "cpu_user_time", "cpu_system_time",
        "cpu_idle_time", "cpu_iowait_time", "cpu_busy_time", "cpu_ctx_switches", "memory_percent",
        "memory_used", "memory_available", "memory_cached", "memory_buffers", "swap_percent",
        "swap_sin", "swap_sout", "disk_usage_percent", "disk_read_mb_s", "disk_write_mb_s",
        "disk_read_time", "disk_write_time", "load_avg_1", "load_avg_5", "load_avg_15",
        "total_processes", "running_processes", "sleeping_processes", "zombie_processes", "avg_temp",
        "max_temp", "battery_percent", "net_rate_mb_s", "net_bytes_sent", "net_bytes_recv",
        "net_packets_sent", "net_packets_recv", "net_errs", "net_drops", "process_data",
        "num_threads",
    ] + list(_all_extra_columns)

    values = (timestamp,
          cpu_usage_percent, 
          cpu_freq, cpu_user_time, 
          cpu_system_time, 
          cpu_idle_time, 
          cpu_iowait_time,
          cpu_busy_time, 
          cpu_ctx_switches, 
          memory_percent, 
          memory_used, 
          memory_available, 
          memory_cached, 
          memory_buffers, 
          swap_percent, 
          swap_sin, 
          swap_sout,
          disk_usage_percent,
          disk_read_mb_s,
          disk_write_mb_s,
          disk_read_time,
          disk_write_time,
          load_avg_1,
          load_avg_5,
          load_avg_15,
          total_processes,
          running_processes,
          sleeping_processes,
          zombie_processes,
          avg_temp,
          max_temp,
          battery_percent,
          net_rate_mb_s,
          net_bytes_sent,
          net_bytes_recv,
          net_packets_sent,
          net_packets_recv,
          net_errs,
          net_drops,
          process_data,
          num_threads) + tuple(new_columns.get(col) for col in _all_extra_columns)

    placeholders = ", ".join("?" for _ in column_names)
    cursor = conn.cursor()
    cursor.execute(
        f"INSERT INTO layer1_sys ({', '.join(column_names)}) VALUES ({placeholders})",
        values,
    )
    _prune_layer1_records(conn, latest_timestamp=timestamp)
    conn.commit()


# Rule Engine database functions

def init_workload_events_table(conn):
    """Initializes the workload_events table for deterministic rule engine telemetry."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS workload_events (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp        REAL    NOT NULL,
            workload         TEXT    NOT NULL,
            state            TEXT    NOT NULL,
            cpu_attribution  REAL,
            ram_attribution  REAL,
            workload_score   REAL,
            system_cpu       REAL,
            system_memory    REAL,
            top_process      TEXT,
            evidence_json    TEXT,
            persistence      INTEGER,
            ml_confidence    REAL,
            ml_workload      TEXT,
            ml_probabilities TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_workload_events_ts ON workload_events (timestamp)")

    # Ensure backwards compatibility for existing databases by safely adding new columns
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(workload_events)")
    existing_cols = {c[1] for c in cursor.fetchall()}
    for col, col_type in [("ml_confidence", "REAL"), ("ml_workload", "TEXT"), ("ml_probabilities", "TEXT")]:
        if col not in existing_cols:
            try:
                conn.execute(f"ALTER TABLE workload_events ADD COLUMN {col} {col_type}")
            except Exception:
                pass
    conn.commit()


def write_workload_event(conn, timestamp, workload, state, cpu_attribution, ram_attribution, workload_score, system_cpu, system_memory, top_process, evidence_json, persistence):
    """Writes a workload evaluation snapshot to workload_events.

    The legacy ml_* columns stay in the schema (NULL) so existing databases keep opening.
    """
    conn.execute("""
        INSERT INTO workload_events (
            timestamp, workload, state, cpu_attribution, ram_attribution,
            workload_score, system_cpu, system_memory, top_process, evidence_json, persistence
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (timestamp, workload, state, cpu_attribution, ram_attribution, workload_score, system_cpu, system_memory, top_process, evidence_json, persistence))
    conn.commit()


def init_optimization_events_table(conn):
    """Initializes the optimization_events table for safe resource attribution actions."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS optimization_events (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp        REAL    NOT NULL,
            pid              INTEGER,
            process_name     TEXT,
            workload         TEXT,
            action           TEXT,
            old_value        TEXT,
            new_value        TEXT,
            reason           TEXT,
            success          INTEGER
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_opt_events_ts ON optimization_events (timestamp)")
    conn.commit()


def write_optimization_event(conn, timestamp, pid, process_name, workload, action, old_value, new_value, reason, success):
    """Writes an optimization action log to optimization_events."""
    conn.execute("""
        INSERT INTO optimization_events (
            timestamp, pid, process_name, workload, action, old_value, new_value, reason, success
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (timestamp, pid, process_name, workload, action, old_value, new_value, reason, int(success)))
    conn.commit()


def write_optimization_events_batch(conn, rows):
    """Writes multiple optimization action logs to optimization_events in a single SQLite commit."""
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO optimization_events (
            timestamp, pid, process_name, workload, action, old_value, new_value, reason, success
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (ts, pid, pname, wl, act, old_v, new_v, reason, int(succ))
            for ts, pid, pname, wl, act, old_v, new_v, reason, succ in rows
        ],
    )
    conn.commit()

