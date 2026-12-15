"""Shared read-only SQLite WAL connection and query helpers for the CogniOS dashboard."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time

import pandas as pd

from utils.helpers import to_utc_epoch


@contextlib.contextmanager
def open_ro_sqlite(db_path: str, *, timeout: float = 2.0, row_factory=None):
    """Yield a read-only SQLite connection closed unconditionally on exit."""
    abs_path = os.path.abspath(str(db_path))
    uri = f"{Path(abs_path).as_uri()}?mode=ro"
    conn = None
    try:
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=timeout)
        except sqlite3.OperationalError:
            conn = sqlite3.connect(abs_path, timeout=timeout)
            try:
                conn.execute("PRAGMA query_only = ON")
            except Exception:
                pass
        if row_factory is not None:
            conn.row_factory = row_factory
        yield conn
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def existing_tables(conn: sqlite3.Connection) -> set[str]:
    """Return the set of table names present in an open SQLite connection."""
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return True if *table_name* exists in *conn*."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def probe_blackbox_heartbeat(bb_db_path: str) -> float | None:
    """Return latest BlackBox heartbeat epoch if present and readable."""
    if not bb_db_path or not os.path.exists(bb_db_path):
        return None
    try:
        with open_ro_sqlite(bb_db_path, timeout=0.5) as conn:
            row = conn.execute("SELECT last_beat FROM blackbox_heartbeat WHERE id = 1").fetchone()
        if row and row[0] is not None:
            return float(row[0])
    except Exception:
        pass
    return None


def probe_sqlite_wal_latency(db_path: str) -> tuple[int, str] | None:
    """Measure SQLite query latency (ms) and journal mode cleanly."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        start_t = time.perf_counter()
        with open_ro_sqlite(db_path, timeout=1.0) as conn:
            res = conn.execute("PRAGMA journal_mode;").fetchone()
        latency_ms = max(1, int(round((time.perf_counter() - start_t) * 1000)))
        mode_str = str(res[0]).upper() if res and res[0] else "WAL"
        return latency_ms, mode_str
    except Exception:
        return None


def fetch_latest_layer1_pair(db_path: str) -> tuple[dict, dict | None] | None:
    """Return `(latest_row_dict, prev_row_dict)` from `layer1_sys` or None."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        with open_ro_sqlite(db_path, timeout=2.0, row_factory=sqlite3.Row) as conn:
            if not table_exists(conn, "layer1_sys"):
                return None
            rows = conn.execute("SELECT * FROM layer1_sys ORDER BY id DESC LIMIT 2").fetchall()
            if not rows:
                return None
            latest = dict(rows[0])
            prev = dict(rows[1]) if len(rows) > 1 else None
            return latest, prev
    except Exception:
        return None


def fetch_telemetry_history_df(db_path: str, limit: int) -> pd.DataFrame | None:
    """Return raw `layer1_sys` history DataFrame ordered newest-first, or None."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        with open_ro_sqlite(db_path, timeout=2.0) as conn:
            return pd.read_sql(
                f"""
                SELECT id, timestamp, cpu_usage_percent as cpu, memory_percent as ram,
                       disk_read_mb_s as disk_read, disk_write_mb_s as disk_write
                FROM layer1_sys
                ORDER BY id DESC LIMIT {int(limit)}
                """,
                conn,
            )
    except Exception:
        return None


def fetch_latest_layer2_row(db_path: str) -> dict | None:
    """Return the latest `layer2_proc` row dict or None."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        with open_ro_sqlite(db_path, timeout=2.0, row_factory=sqlite3.Row) as conn:
            if not table_exists(conn, "layer2_proc"):
                return None
            row = conn.execute("SELECT * FROM layer2_proc ORDER BY id DESC LIMIT 1").fetchone()
            return dict(row) if row else None
    except Exception:
        return None


def fetch_os_doctor_anomaly_inputs(alerts_db_path: str, telem_db_path: str) -> tuple[int, bool, int, int]:
    """Return `(score, has_alert, l1_rows, l2_rows)` from alerts and telemetry DBs."""
    score = 0
    has_alert = False
    l1_rows = 0
    l2_rows = 0
    try:
        if alerts_db_path and os.path.exists(alerts_db_path):
            with open_ro_sqlite(alerts_db_path, timeout=2.0) as conn:
                if table_exists(conn, "alerts"):
                    row = conn.execute("SELECT data FROM alerts ORDER BY id DESC LIMIT 1").fetchone()
                    if row and row[0]:
                        data_obj = json.loads(row[0])
                        anom_score = data_obj.get("anomaly_score") if isinstance(data_obj, dict) else None
                        if anom_score is not None:
                            score = min(99, max(15, int(abs(float(anom_score)) * 450)))
                            has_alert = True

        if telem_db_path and os.path.exists(telem_db_path):
            with open_ro_sqlite(telem_db_path, timeout=2.0) as conn:
                tables = existing_tables(conn)
                if "layer1_sys" in tables:
                    r1 = conn.execute("SELECT COUNT(*) FROM layer1_sys").fetchone()
                    l1_rows = int(r1[0] or 0) if r1 else 0
                if "layer2_proc" in tables:
                    r2 = conn.execute("SELECT COUNT(*) FROM layer2_proc").fetchone()
                    l2_rows = int(r2[0] or 0) if r2 else 0
    except Exception:
        pass
    return score, has_alert, l1_rows, l2_rows


def fetch_os_doctor_diagnoses_rows(
    alerts_db_path: str,
    limit: int,
    severity_filter: str | None,
    search_query: str | None,
    format_ts,
) -> list[dict]:
    """Fetch joined `diagnoses` + `alerts` records filtered and formatted for display."""
    diagnoses: list[dict] = []
    try:
        if not alerts_db_path or not os.path.exists(alerts_db_path):
            return diagnoses
        with open_ro_sqlite(alerts_db_path, timeout=2.0, row_factory=sqlite3.Row) as conn:
            if not table_exists(conn, "diagnoses"):
                return diagnoses
            query = """
                SELECT d.id, d.alert_id, d.issue, d.cause, d.severity,
                       d.suggested_action, d.confidence, d.created_at,
                       a.metadata, a.data
                FROM diagnoses d
                JOIN alerts a ON d.alert_id = a.id
                ORDER BY d.id DESC
                LIMIT ?
            """
            rows = conn.execute(query, (limit * 2,)).fetchall()
            for r in rows:
                row_dict = dict(r)
                sev = row_dict.get("severity") or "Low"
                if severity_filter and severity_filter != "All" and sev.lower() != severity_filter.lower():
                    continue
                cause = row_dict.get("cause") or ""
                issue = row_dict.get("issue") or ""
                action = row_dict.get("suggested_action") or ""
                if search_query:
                    sq = search_query.lower()
                    if sq not in cause.lower() and sq not in issue.lower() and sq not in action.lower():
                        continue
                try:
                    meta_obj = json.loads(row_dict.get("metadata") or "{}")
                except Exception:
                    meta_obj = {}
                try:
                    data_obj = json.loads(row_dict.get("data") or "{}")
                except Exception:
                    data_obj = {}
                diagnoses.append({
                    "id": row_dict.get("id"),
                    "alert_id": row_dict.get("alert_id"),
                    "issue": issue,
                    "cause": cause,
                    "severity": sev,
                    "suggested_action": action,
                    "confidence": float(row_dict.get("confidence") or 60.0),
                    "created_at": format_ts(row_dict.get("created_at")),
                    "metadata": meta_obj,
                    "raw_metrics": data_obj.get("raw", {}),
                    "scaled_metrics": data_obj.get("scaled", {}),
                })
                if len(diagnoses) >= limit:
                    break
    except Exception as e:
        print(f"[dashboard] Error fetching OS Doctor diagnoses: {e}")
    return diagnoses


def fetch_os_doctor_summary_stats(alerts_db_path: str) -> dict:
    """Return aggregate count, critical/high count, confidence, and latest issue from `diagnoses`."""
    stats = {
        "total_diagnoses": 0,
        "critical_high_count": 0,
        "avg_confidence": 0.0,
        "latest_issue": "None",
        "provider": "",
    }
    try:
        if not alerts_db_path or not os.path.exists(alerts_db_path):
            return stats
        with open_ro_sqlite(alerts_db_path, timeout=2.0) as conn:
            if table_exists(conn, "diagnoses"):
                row = conn.execute("""
                    SELECT COUNT(*),
                           SUM(CASE WHEN LOWER(severity) IN ('high', 'critical') THEN 1 ELSE 0 END),
                           AVG(confidence)
                    FROM diagnoses
                """).fetchone()
                if row and row[0]:
                    stats["total_diagnoses"] = row[0]
                    stats["critical_high_count"] = row[1] or 0
                    stats["avg_confidence"] = round(row[2] or 60.0, 1)
                latest_row = conn.execute("SELECT issue FROM diagnoses ORDER BY id DESC LIMIT 1").fetchone()
                if latest_row and latest_row[0]:
                    stats["latest_issue"] = latest_row[0]
    except Exception:
        pass
    return stats


def fetch_os_doctor_calibration_status(os_doctor_db_path: str) -> dict:
    """Inspect canonical `os_doctor.db` for persisted host reservoir and calibrator ticks."""
    info = {
        "os_doctor_db_path": os_doctor_db_path,
        "exists": False,
        "reservoir_rows": 0,
        "calibrated_ticks": 0,
        "workloads": {},
    }
    try:
        from os_doctor.detector import read_baseline_progress
        info["baseline"] = read_baseline_progress()
        info["calibrated_ticks"] = info["baseline"]["samples"]
    except Exception:
        pass
    try:
        if not os_doctor_db_path or not os.path.exists(os_doctor_db_path):
            return info
        info["exists"] = True
        with open_ro_sqlite(os_doctor_db_path, timeout=2.0) as conn:
            tables = existing_tables(conn)
            if "os_doctor_host_reservoir" in tables:
                row = conn.execute("SELECT COUNT(*) FROM os_doctor_host_reservoir").fetchone()
                info["reservoir_rows"] = int(row[0] or 0) if row else 0
            if "os_doctor_calibrator_state" in tables:
                rows = conn.execute(
                    "SELECT workload_id, sample_count, total_confirmed_ticks FROM os_doctor_calibrator_state"
                ).fetchall()
                wl_map = {}
                total_ticks = 0
                for wid, scount, ticks in rows:
                    t_int = int(ticks or 0)
                    total_ticks += t_int
                    wl_map[int(wid)] = {
                        "sample_count": int(scount or 0),
                        "total_confirmed_ticks": t_int,
                    }
                info["workloads"] = wl_map
                info["calibrated_ticks"] = max(info["calibrated_ticks"], total_ticks)
    except Exception:
        pass
    return info


def fetch_latest_workload_event_row(telem_db_path: str) -> dict | None:
    """Return latest `workload_events` row dict from telemetry DB, or None."""
    if not telem_db_path or not os.path.exists(telem_db_path):
        return None
    try:
        with open_ro_sqlite(telem_db_path, timeout=2.0, row_factory=sqlite3.Row) as conn:
            row = conn.execute("SELECT * FROM workload_events ORDER BY rowid DESC LIMIT 1").fetchone()
            return dict(row) if row else None
    except Exception as e:
        print(f"[get_latest_focusos_state] error: {e}")
        return None


def fetch_focusos_events_df(db_path: str) -> pd.DataFrame | None:
    """Return latest 20 `optimization_events` rows as DataFrame, or None."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        with open_ro_sqlite(db_path, timeout=2.0) as conn:
            return pd.read_sql(
                "SELECT timestamp, pid, process_name, workload, action, old_value, new_value, reason, success "
                "FROM optimization_events ORDER BY rowid DESC LIMIT 20",
                conn,
            )
    except Exception:
        return None


def fetch_blackbox_buffer_stats(bb_db_path: str, window_sec: float = 1800.0) -> tuple[int, float | None, float | None] | None:
    """Return `(row_count, oldest_epoch, newest_epoch)` of the BlackBox replay window in `layer1_sys`."""
    if not bb_db_path or not os.path.exists(bb_db_path):
        return None
    try:
        with open_ro_sqlite(bb_db_path, timeout=1.0) as conn:
            cutoff = datetime.fromtimestamp(time.time() - float(window_sec), tz=timezone.utc).isoformat(timespec="microseconds")
            row_count = int(conn.execute("SELECT count(*) FROM layer1_sys WHERE timestamp >= ?", (cutoff,)).fetchone()[0])
            oldest_row = conn.execute(
                "SELECT min(timestamp), max(timestamp) FROM layer1_sys WHERE timestamp >= ?", (cutoff,)
            ).fetchone()
        oldest_ts, newest_ts = oldest_row if oldest_row else (None, None)
        return row_count, to_utc_epoch(oldest_ts), to_utc_epoch(newest_ts)
    except Exception:
        return None


def fetch_blackbox_heartbeat_row(bb_db_path: str, telem_db_path: str) -> tuple[float, int] | None:
    """Return `(last_beat, graceful_shutdown)` from BlackBox or fallback telemetry DB."""
    db_path = bb_db_path if (bb_db_path and os.path.exists(bb_db_path)) else telem_db_path
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        with open_ro_sqlite(db_path, timeout=1.0) as conn:
            row = conn.execute("SELECT last_beat, graceful_shutdown FROM blackbox_heartbeat WHERE id = 1").fetchone()
        return (float(row[0]), int(row[1])) if row and row[0] is not None else None
    except Exception:
        return None


def fetch_fallback_layer1_rows(telem_db_path: str, limit: int = 1800) -> list[dict]:
    """Return ascending-time `layer1_sys` metric dicts when `blackbox.db` does not exist."""
    if not telem_db_path or not os.path.exists(telem_db_path):
        return []
    try:
        with open_ro_sqlite(telem_db_path, timeout=2.0) as conn:
            cur = conn.execute(
                "SELECT timestamp, cpu_usage_percent, memory_percent, swap_percent "
                "FROM layer1_sys ORDER BY id DESC LIMIT ?",
                (int(limit),),
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()][::-1]
    except Exception:
        return []
