"This file contains the code related to appending to 'Alerts' Database, if Anomaly is detected"
import sqlite3
import json 
import time

from config import ALERTS_DB_PATH, ALERTS_TABLE_NAME

def _harden_connection(conn):
    """Best-effort per-connection pragmas. journal_mode is a one-time, whole-file
    switch — see ensure_wal_mode() for the race-free way to enable it up front."""
    """Best-effort per-connection pragmas. journal_mode is a one-time, whole-file
    switch — see ensure_wal_mode() for the race-free way to enable it up front."""
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def ensure_wal_mode(db_path=ALERTS_DB_PATH):
    """Switch the DB file to WAL mode once, via a single connection, before any
    concurrent writers open their own connections. Doing this per-connection from
    multiple threads/processes at once races on the initial (non-WAL -> WAL) file
    header rewrite and can raise 'database is locked' even with busy_timeout set."""
    """Switch the DB file to WAL mode once, via a single connection, before any
    concurrent writers open their own connections. Doing this per-connection from
    multiple threads/processes at once races on the initial (non-WAL -> WAL) file
    header rewrite and can raise 'database is locked' even with busy_timeout set."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.close()

def create_connection(db_path=ALERTS_DB_PATH):
    conn = sqlite3.connect(db_path, check_same_thread=False)
    _harden_connection(conn)
    return conn

def init_alerts_db(conn=None):
    """
    Initializes alerts table matching OS Doctor specifications.
    A supplied connection stays open. Otherwise this function opens its own
    connection and closes it even if initialization fails.
    """
    should_close = conn is None
    if should_close:
        conn = create_connection(ALERTS_DB_PATH)

    try:
        conn.execute(f'''
            CREATE TABLE IF NOT EXISTS {ALERTS_TABLE_NAME} (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                metadata  TEXT NOT NULL,
                data      TEXT NOT NULL
            )
        ''')
        conn.commit()
    finally:
        if should_close:
            conn.close()


def write_to_alerts_table(data, metadata, db_path=None):
    """
    Stores detected anomaly payload (raw + scaled) alongside metadata.
    data: Dictionary containing "raw" and "scaled" metrics
    metadata: Dictionary containing process/system metadata
    db_path: Optional database path. Defaults to ALERTS_DB_PATH; the benchmark
             passes a temporary path so it never touches the user's alerts DB.
    """
    if db_path is None:
        db_path = ALERTS_DB_PATH
    conn = create_connection(db_path)
    init_alerts_db(conn)
    conn.execute(
        f"INSERT INTO {ALERTS_TABLE_NAME} (timestamp, metadata, data) VALUES (?, ?, ?)",
        (
            time.time(),
            json.dumps(metadata, separators=(',', ':')),
            json.dumps(data, separators=(',', ':'))
        )
    )
    conn.commit()
    conn.close()

