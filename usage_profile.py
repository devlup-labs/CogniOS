"""Incremental local-hour profiles for layer 1 telemetry."""
import logging
import math
import sqlite3
from contextlib import closing
from datetime import datetime

import db


BATCH_SIZE = 1000
# At one sample per second, four full visits to the same weekday/hour.
# Keep the lifetime sample count for consumers, but bound its statistical weight.
MAX_WEIGHT = 4 * 3600


def update_batch(conn, limit=BATCH_SIZE):
    """Commit a bounded batch and its cursor together. Return the number read."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""
            SELECT id, timestamp, cpu_usage_percent, memory_percent, io_psi_some_avg10
            FROM layer1_sys
            WHERE id > COALESCE((SELECT last_id FROM usage_checkpoint WHERE id = 1), 0)
            ORDER BY id LIMIT ?
        """, (limit,)).fetchall()
        if not rows:
            return 0

        stats = {}
        for _, timestamp, *values in rows:
            try:
                local = datetime.fromisoformat(timestamp).astimezone()
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            for metric, value in zip(("cpu_percent", "mem_percent", "psi_io"), values):
                if not isinstance(value, (float, int)) or not math.isfinite(value):
                    continue
                key = (local.weekday(), local.hour, metric)
                if key not in stats:
                    previous = conn.execute("""
                        SELECT mean, std, samples FROM usage_profile
                        WHERE weekday = ? AND hour = ? AND metric = ?
                    """, key).fetchone()
                    mean, std, count = previous or (0, 0, 0)
                    stats[key] = mean, std ** 2, count

                # Weighted Welford. Once saturated, both moments decay at
                # the same rate, even across checkpoints and daemon restarts.
                mean, variance, count = stats[key]
                alpha = 1.0 / min(count + 1, MAX_WEIGHT)
                delta = value - mean
                mean += alpha * delta
                variance = (1 - alpha) * (variance + alpha * delta * delta)
                stats[key] = mean, variance, count + 1

        conn.executemany("""
            INSERT INTO usage_profile (weekday, hour, metric, mean, std, samples)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(weekday, hour, metric) DO UPDATE SET
                mean = excluded.mean, std = excluded.std, samples = excluded.samples
        """, [(*key, mean, math.sqrt(variance), count)
              for key, (mean, variance, count) in stats.items()])
        conn.execute("INSERT OR REPLACE INTO usage_checkpoint VALUES (1, ?)", (rows[-1][0],))
        return len(rows)


def run_profile_worker(path, stop_event):
    """Catch up at startup, then hourly. Yield between batches to telemetry writers."""
    while not stop_event.is_set():
        try:
            with closing(db.create_connection(path)) as conn:
                while not stop_event.is_set() and update_batch(conn) == BATCH_SIZE:
                    stop_event.wait(0.05)
        except sqlite3.Error:
            logging.exception("Could not update weekly usage profile")
            stop_event.wait(60)
        else:
            stop_event.wait(3600)
