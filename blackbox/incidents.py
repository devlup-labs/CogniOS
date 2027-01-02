"""Crash incidents: pre-crash telemetry kept outside the rolling window."""
import json
import sqlite3
import time

import config
from blackbox.recorder import _get_lock, _noop_ctx


def create_incidents_table(conn: sqlite3.Connection) -> None:
    lock = _get_lock(conn)
    with lock if lock else _noop_ctx():
        conn.execute("""
            CREATE TABLE IF NOT EXISTS blackbox_incidents (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                detected_at REAL NOT NULL,
                crash_time  REAL NOT NULL UNIQUE,
                signals     TEXT NOT NULL,
                rows_json   TEXT NOT NULL
            )
        """)
        conn.commit()


def save_incident(conn: sqlite3.Connection, last_beat: float, signals: list[str],
                  keep: int | None = None) -> int | None:
    """Copy the pre-crash window into its own row and drop the oldest beyond `keep`.

    Call this before new telemetry is written, so every buffered row is from
    before the crash. Returns None if there is nothing to save.
    """
    keep = config.BLACKBOX_MAX_INCIDENTS if keep is None else keep
    lock = _get_lock(conn)
    with lock if lock else _noop_ctx():
        cursor = conn.execute(
            "SELECT * FROM blackbox_telemetry WHERE timestamp >= ? ORDER BY timestamp",
            (last_beat - config.BLACKBOX_WINDOW_SEC,),
        )
        columns = [c[0] for c in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        if not rows:
            return None
        crash_time = max(last_beat, rows[-1]["timestamp"])
        inserted = conn.execute(
            "INSERT OR IGNORE INTO blackbox_incidents "
            "(detected_at, crash_time, signals, rows_json) VALUES (?, ?, ?, ?)",
            (time.time(), crash_time, ", ".join(signals), json.dumps(rows)),
        )
        conn.execute(
            "DELETE FROM blackbox_incidents WHERE id NOT IN "
            "(SELECT id FROM blackbox_incidents ORDER BY id DESC LIMIT ?)",
            (max(keep, 1),),
        )
        conn.commit()
        return inserted.lastrowid if inserted.rowcount else None


def list_incidents(conn: sqlite3.Connection) -> list[dict]:
    """Saved incidents, newest first."""
    try:
        found = conn.execute(
            "SELECT id, detected_at, crash_time, signals FROM blackbox_incidents ORDER BY id DESC"
        ).fetchall()
    except sqlite3.OperationalError:  # the daemon has not created the table yet
        return []
    return [dict(zip(("id", "detected_at", "crash_time", "signals"), row)) for row in found]


def open_incident(conn: sqlite3.Connection, incident_id: int) -> tuple[sqlite3.Connection, float]:
    """Load an incident into an in-memory buffer that replay() can read like the live one."""
    found = conn.execute(
        "SELECT crash_time, rows_json FROM blackbox_incidents WHERE id = ?", (incident_id,)
    ).fetchone()
    if found is None:
        raise LookupError(f"No BlackBox incident with id {incident_id}")
    (schema,) = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'blackbox_telemetry'"
    ).fetchone()
    memory = sqlite3.connect(":memory:", check_same_thread=False)
    memory.execute(schema)
    rows = json.loads(found[1])
    # An incident may be older than the schema: load only the columns both have.
    current = {c[1] for c in memory.execute("PRAGMA table_info(blackbox_telemetry)")}
    columns = [c for c in rows[0] if c in current]
    memory.executemany(
        f"INSERT INTO blackbox_telemetry ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})",
        [[row[c] for c in columns] for row in rows],
    )
    return memory, found[0]
