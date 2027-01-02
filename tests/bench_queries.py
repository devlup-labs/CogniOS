"""Times the per-tick queries before and after issue #84 on a large temporary database.

Run from the repository root: PYTHONPATH=. python tests/bench_queries.py [rows]
"""

import json
import os
import statistics
import sys
import tempfile
import time

import db
from focusos.sliding_window import WINDOW_QUERY

PROCESS_DATA = json.dumps([[f"process-{i}", 1.5] for i in range(20)])

QUERIES = {
    "FocusOS window": (
        "SELECT * FROM layer1_sys ORDER BY timestamp DESC LIMIT 30",
        WINDOW_QUERY.replace("?", "30"),
    ),
    "layer1_sys warm-up": (
        "SELECT COUNT(*) FROM layer1_sys",
        "SELECT COUNT(*) FROM (SELECT 1 FROM layer1_sys LIMIT 120)",
    ),
    "layer2_proc warm-up": (
        "SELECT COUNT(*) FROM layer2_proc",
        "SELECT COUNT(*) FROM (SELECT 1 FROM layer2_proc LIMIT 24)",
    ),
}


def fill(conn, rows):
    conn.executemany(
        "INSERT INTO layer1_sys (timestamp, cpu_usage_percent, process_data) VALUES (?, ?, ?)",
        ((time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(i)), i % 100, PROCESS_DATA) for i in range(rows)))
    # Layer 2 writes about one row for every five of Layer 1
    conn.executemany(
        "INSERT INTO layer2_proc (timestamp, cpu_1_name) VALUES (?, ?)",
        ((i * 5, "process-1") for i in range(rows // 5)))
    conn.commit()


def milliseconds(conn, query, runs=5):
    times = []
    for _ in range(runs):
        start = time.perf_counter()
        conn.execute(query).fetchall()
        times.append((time.perf_counter() - start) * 1000)
    return statistics.median(times)


def main(rows):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "bench.db")
        conn = db.create_connection(path)
        db.init_layer2_db(conn)
        fill(conn, rows)
        print(f"{rows:,} rows, {os.path.getsize(path) / 1e6:.0f} MB\n")
        print(f"{'':<22}{'before':>12}{'after':>12}")
        for name, (before, after) in QUERIES.items():
            print(f"{name:<22}{milliseconds(conn, before):>9.2f} ms{milliseconds(conn, after):>9.2f} ms")
        for name, queries in QUERIES.items():
            print(f"\n{name}")
            for label, query in zip(("before", "after"), queries):
                plan = ", ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query))
                print(f"  {label:<7}{plan}")
        conn.close()


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000)
