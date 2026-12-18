"""Collect OS Doctor training rows for one workload baseline.

Run this while the daemon is running and you are doing the named activity
(e.g. leave the machine idle, or browse, code, game). Every 5 seconds it
turns the latest telemetry into the 24-feature vector and appends it to that
workload's table in os_doctor.db. Train afterwards with
``python -m os_doctor.i_forest_train --workload <name>``.

    python -m os_doctor.collect_training --workload idle
"""
import argparse
import sqlite3
import time

from sqlalchemy import create_engine

from config import DB_PATH, OS_DOCTOR_DB_PATH, WORKLOADS
from os_doctor.featuring import get_inference_payload_train, ML_FEATURES

WORKLOAD_IDS = {w["name"]: wid for wid, w in WORKLOADS.items()}


def create_training_table(table_name, os_doctor_db_path=OS_DOCTOR_DB_PATH):
    """Create the workload's training table; columns come from ML_FEATURES so
    the table always matches what featuring.py produces."""
    feature_columns = ",\n            ".join(f"{name} REAL" for name in ML_FEATURES)
    conn = sqlite3.connect(os_doctor_db_path)
    conn.execute(f'''CREATE TABLE IF NOT EXISTS {table_name} (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            {feature_columns}
            )
        ''')
    conn.commit()
    return conn


def write_training_row(ml_features_df, timestamp, table_name, os_doctor_db_path=OS_DOCTOR_DB_PATH):
    engine = create_engine(f"sqlite:///{os_doctor_db_path}")
    ml_features_df = ml_features_df[ML_FEATURES].copy()
    ml_features_df.insert(0, "timestamp", timestamp)
    ml_features_df.to_sql(name=table_name, con=engine, if_exists="append", index=False)


def collect(workload_name, interval=5.0):
    table_name = WORKLOADS[WORKLOAD_IDS[workload_name]]["table"]
    conn = create_training_table(table_name)
    # Track the last written timestamp to avoid duplicate rows when the
    # daemon isn't producing new telemetry.
    row = conn.execute(f"SELECT timestamp FROM {table_name} ORDER BY id DESC LIMIT 1").fetchone()
    last_written = row[0] if row else None
    written = 0

    print(f"[{workload_name}] Appending to {table_name} every {interval:g}s. Press Ctrl+C to stop.")
    try:
        while True:
            try:
                ml_features_df, metadata = get_inference_payload_train(DB_PATH)
                if ml_features_df is not None:
                    timestamp = metadata["timestamp"]
                    if timestamp == last_written:
                        print(f"[{workload_name}] No new telemetry since the last row (is the daemon running?).")
                    else:
                        write_training_row(ml_features_df, timestamp, table_name)
                        last_written = timestamp
                        written += 1
                        print(f"[{workload_name}] Row {written} appended.")
            except Exception as e:
                print(f"[{workload_name}] {e}")
            time.sleep(interval)
    except KeyboardInterrupt:
        print(f"\n[{workload_name}] Stopped after {written} new row(s).")
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workload", required=True, choices=sorted(WORKLOAD_IDS))
    parser.add_argument("--interval", type=float, default=5.0, help="seconds between rows")
    args = parser.parse_args()
    collect(args.workload, args.interval)


if __name__ == "__main__":
    main()
