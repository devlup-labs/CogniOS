import os
import sys
import sqlite3
import pandas as pd
from collections import deque
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import DB_PATH
from config import SLIDING_WIND_N
#commenting some part of the sliding window file
#other modules will suffer because as buffer implementation will cause other modules to work on the stale 
# class SlidingWindowBuffer:
#     def __init__(self, maxlen: int = SLIDING_WIND_N):
#        # it initialises the deque with a maxlen=SLIDING_WIND_N
#         self.buffer = deque(maxlen=maxlen)

#     def add(self, snapshot: dict) -> None:
#         # this checks the deque  if full then drops the oldest adds newest
#         self.buffer.append(snapshot)

#     def is_ready(self) -> bool:
#         # keeps check if maxlen is achieved or not
#         return len(self.buffer) == self.buffer.maxlen

#     def get_window(self) -> list[dict]:
#         # Returns a copy of the current buffer as a standard Python list.
#         return list(self.buffer)

# The columns extract_features() reads
WINDOW_COLUMNS = (
    "timestamp", "cpu_usage_percent", "memory_percent", "swap_percent",
    "net_bytes_sent", "net_bytes_recv", "net_rate_mb_s", "udp_tcp_ratio",
    "disk_read_mb_s", "disk_write_mb_s", "total_processes", "load_avg_1",
    "cpu_ctx_switches", "cpu_user_time", "cpu_system_time", "process_data",
)
# id is the primary key, so SQLite stops after LIMIT rows. timestamp has no index.
WINDOW_QUERY = f"SELECT {', '.join(WINDOW_COLUMNS)} FROM layer1_sys ORDER BY id DESC LIMIT ?"


def get_window_from_db(db_path=DB_PATH, limit=SLIDING_WIND_N):
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=10.0)
        # it will fetch last nth rows n=limit from the db
        df = pd.read_sql(WINDOW_QUERY, conn, params=(limit,))
        if df.empty:
            return None
        
        # Reverses the dataframe so the oldest data is first, newest is last
        df = df[::-1].reset_index(drop=True)
        return df
    except Exception as e:
        print(f"Window Extraction Error: {e}")
        return None
    finally:
        if conn is not None:
            conn.close()
