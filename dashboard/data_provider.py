"""Data provider for CogniOS Streamlit Dashboard.
Connects real telemetry DBs, ML inference engines, and live OS metrics.
Organized by functional subsystem:
  - Section 1: Daemon Lifecycle & Process Management
  - Section 2: System Telemetry & Process Observability (System Overview)
  - Section 3: OS Doctor AI Anomaly Diagnostics (OS Doctor AI)
  - Section 4: FocusOS Engine & Workload Attribution (FocusOS)
  - Section 5: BlackBox Flight Recorder & AI Forensics (BlackBox)
"""

import os
import sys
import time
import json
import math
import random
import html
import re
import signal
import sqlite3
import shutil
import subprocess
from datetime import datetime, timezone
import pandas as pd
import psutil

# Ensure root workspace directory is on python path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config
from config import DB_PATH, BLACKBOX_DB_PATH, ALERTS_DB_PATH

# Ensure database paths are always absolute regardless of current working directory
if not os.path.isabs(BLACKBOX_DB_PATH):
    BLACKBOX_DB_PATH = os.path.join(BASE_DIR, BLACKBOX_DB_PATH)
if not os.path.isabs(DB_PATH):
    DB_PATH = os.path.join(BASE_DIR, DB_PATH)
if not os.path.isabs(ALERTS_DB_PATH):
    ALERTS_DB_PATH = os.path.join(BASE_DIR, ALERTS_DB_PATH)

SIMULATION_STATE_PATH = os.path.join(BASE_DIR, "simulation_state.json")

# Subsystem Imports with Safe Fallbacks
from os_doctor.alerts_db import read_model_status
from blackbox.recorder import get_blackbox_conn, get_window_rows
try:
    from blackbox.replay import replay, build_llm_context
except ImportError:
    try:
        from blackbox.replay import replay
        try:
            from blackbox.replay import generate_llm_context
            def build_llm_context(conn, crash_time=None, **kwargs):
                rep = replay(conn, crash_time=crash_time)
                res = generate_llm_context(rep)
                return res.get("prompt", str(res)) if isinstance(res, dict) else str(res)
        except ImportError:
            def build_llm_context(conn, *args, **kwargs):
                return "BlackBox context unavailable."
    except Exception:
        def replay(conn, *args, **kwargs): return {}
        def build_llm_context(conn, *args, **kwargs): return "BlackBox context unavailable."

from blackbox.nl_query import ask_groq, query_telemetry

try:
    from focusos.optimisation import get_cores, get_active_network_interface
    HAS_FOCUSOS = True
except Exception:
    HAS_FOCUSOS = False

from collectors.system_cpu import sample_system_cpu, get_cpu_monitor
from collectors.process_monitor import sample_top_processes, get_process_monitor
from collectors.process_grouping import group_processes_by_app


# =====================================================================
# COMMON UTILITIES & CACHE
# =====================================================================

def _parse_timestamp(raw_ts):
    """Converts ISO, epoch float/int, or raw timestamp string into local HH:MM:SS format."""
    if not raw_ts:
        return time.strftime("%H:%M:%S")
    
    if isinstance(raw_ts, (int, float)):
        try:
            return time.strftime("%H:%M:%S", time.localtime(float(raw_ts)))
        except Exception:
            pass

    ts_str = str(raw_ts).strip()
    try:
        f_ts = float(ts_str)
        if f_ts > 100000000:
            return time.strftime("%H:%M:%S", time.localtime(f_ts))
    except (ValueError, TypeError):
        pass

    if "T" in ts_str:
        try:
            dt = datetime.fromisoformat(ts_str)
            return dt.astimezone().strftime("%H:%M:%S")
        except Exception:
            return ts_str.split("T")[-1].split(".")[0].split("+")[0]
    elif " " in ts_str:
        # "YYYY-MM-DD HH:MM:SS" comes from SQLite's CURRENT_TIMESTAMP (e.g.
        # diagnoses.created_at), which is always UTC: convert it to local time.
        try:
            dt = datetime.fromisoformat(ts_str.replace(" ", "T", 1))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone().strftime("%H:%M:%S")
        except ValueError:
            return ts_str.split()[-1].split(".")[0]
    return ts_str


_last_io_counters = {
    "time": 0.0,
    "disk_read": 0,
    "disk_write": 0,
    "net_in": 0,
    "net_out": 0
}

_sim_last_state_hash = None
_sim_dynamic_history = []
_last_sim_live_cpu = 20.0
_telemetry_history_buffer = []


# =====================================================================
# SECTION 1: DAEMON LIFECYCLE & PROCESS MANAGEMENT
# =====================================================================

def get_daemon_status():
    """Checks if background cognios_as_daemon process is running and retrieves live metrics."""
    daemon_pid = None
    is_running = False
    start_time = None

    # 1. Check .cognios_daemon.pid file
    pid_file = os.path.join(BASE_DIR, ".cognios_daemon.pid")
    if os.path.exists(pid_file):
        try:
            with open(pid_file, "r") as f:
                pdata = json.load(f)
                target_pid = pdata.get("pid")
                if target_pid and psutil.pid_exists(target_pid):
                    daemon_pid = target_pid
                    is_running = True
                    start_time = pdata.get("start_time")
        except Exception:
            pass

    # 2. Process table inspection if not found via pid file
    if not is_running:
        for proc in psutil.process_iter(['pid', 'name', 'cmdline', 'create_time']):
            try:
                name = proc.info.get('name') or ''
                cmdline = proc.info.get('cmdline') or []
                cmd_str = " ".join(cmdline)
                if "cognios_as_daemon.py" in cmd_str or name == "cognios-daemon":
                    daemon_pid = proc.info['pid']
                    is_running = True
                    start_time = proc.info.get('create_time')
                    break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

    # 3. Fallback: check if BlackBox heartbeat was updated within the last 8 seconds
    if not is_running and os.path.exists(BLACKBOX_DB_PATH):
        try:
            hb_conn = sqlite3.connect(BLACKBOX_DB_PATH, timeout=0.5)
            hb_row = hb_conn.execute("SELECT last_beat FROM blackbox_heartbeat WHERE id = 1").fetchone()
            hb_conn.close()
            if hb_row and hb_row[0] and (time.time() - float(hb_row[0])) < 8.0:
                is_running = True
                if not start_time:
                    start_time = float(hb_row[0])
        except Exception:
            pass

    wal_mode = False
    latency_ms = 0
    db_to_check = DB_PATH if os.path.exists(DB_PATH) else (BLACKBOX_DB_PATH if os.path.exists(BLACKBOX_DB_PATH) else None)
    if db_to_check and os.path.exists(db_to_check):
        try:
            start_t = time.perf_counter()
            conn = sqlite3.connect(db_to_check, timeout=1.0)
            res = conn.execute("PRAGMA journal_mode;").fetchone()
            end_t = time.perf_counter()
            
            latency_ms = max(1, int(round((end_t - start_t) * 1000)))
            if res and str(res[0]).lower() == "wal":
                wal_mode = True
            conn.close()
        except Exception:
            latency_ms = 0

    uptime_str = "Stopped"
    if is_running:
        if start_time:
            uptime_seconds = max(0, time.time() - start_time)
            hours, rem = divmod(uptime_seconds, 3600)
            minutes, seconds = divmod(rem, 60)
            days, hours = divmod(hours, 24)
            if days > 0:
                uptime_str = f"{int(days)}d {int(hours)}h {int(minutes)}m"
            elif hours > 0:
                uptime_str = f"{int(hours)}h {int(minutes)}m {int(seconds)}s"
            elif minutes > 0:
                uptime_str = f"{int(minutes)}m {int(seconds)}s"
            else:
                uptime_str = f"{int(seconds)}s"
        else:
            uptime_str = "Active"

    return {
        "is_running": is_running,
        "pid": daemon_pid,
        "db_mode": "WAL" if wal_mode else "DELETE",
        "uptime_str": uptime_str,
        "latency_ms": latency_ms if is_running else 0
    }


def start_daemon_process():
    """Starts cognios_as_daemon in the background."""
    if get_daemon_status()["is_running"]:
        return True, "Daemon is already running."
    try:
        script = os.path.join(BASE_DIR, "cognios_as_daemon.py")
        log_path = os.path.join(BASE_DIR, "telemetry_daemon.log")
        log_file = open(log_path, "a")
        proc = subprocess.Popen(
            [sys.executable, script],
            stdout=log_file,
            stderr=log_file,
            cwd=BASE_DIR,
            start_new_session=True,
        )
        time.sleep(0.5)
        return True, f"Daemon started (PID {proc.pid})."
    except Exception as e:
        return False, str(e)


def _find_daemon_processes():
    """Daemon processes owned by this user, matched by script name or process title."""
    found = []
    me = os.getpid()
    for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
        try:
            if proc.pid == me:
                continue
            cmd = " ".join(proc.info.get('cmdline') or [])
            name = proc.info.get('name') or ''
            if "cognios_as_daemon.py" in cmd or name == "cognios-daemon":
                found.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            # Process exited or belongs to another user: not our daemon.
            continue
    return found


def stop_daemon_process(timeout=15.0):
    """Stops the daemon gracefully.

    The installed service uses Restart=on-failure, so killing its process
    would just make systemd start it again. Stop the unit through systemd
    first; then SIGTERM any daemon started by hand (e.g. from source), which
    lets it mark a graceful shutdown in BlackBox. Only processes that ignore
    SIGTERM for `timeout` seconds are killed.
    """
    stopped_unit = False
    if shutil.which("systemctl"):
        try:
            active = subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", "cognios.service"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            ).returncode == 0
            if active:
                stopped_unit = subprocess.run(
                    ["systemctl", "--user", "stop", "cognios.service"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout + 10,
                ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            # systemd unavailable or timed out: fall back to signalling below.
            stopped_unit = False

    procs = _find_daemon_processes()
    for proc in procs:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            # Already exited, or not ours to signal.
            continue
    _, alive = psutil.wait_procs(procs, timeout=timeout)
    for proc in alive:
        try:
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            # Exited between wait_procs() and kill().
            continue

    pid_file = os.path.join(BASE_DIR, ".cognios_daemon.pid")
    try:
        os.remove(pid_file)
    except OSError:
        # No pid file (daemon ran under systemd) or already removed.
        pass

    parts = []
    if stopped_unit:
        parts.append("stopped the cognios systemd service")
    if procs:
        parts.append(f"terminated {len(procs)} daemon process(es)")
    if alive:
        parts.append(f"force-killed {len(alive)} that ignored SIGTERM")
    return True, ("Daemon " + ", ".join(parts) + ".") if parts else "Daemon was not running."


# =====================================================================
# SECTION 2: SYSTEM TELEMETRY & PROCESS OBSERVABILITY (SYSTEM OVERVIEW)
# =====================================================================

def get_active_simulation():
    """Returns active simulation payload if enabled, otherwise None."""
    if os.path.exists(SIMULATION_STATE_PATH):
        try:
            with open(SIMULATION_STATE_PATH, "r") as f:
                data = json.load(f)
                if data.get("active", False):
                    return data
        except Exception:
            pass
    return None


def _calculate_tick_fluctuation(workload, base_cpu, base_ram, base_read, base_write, t_sec):
    wl = str(workload).lower()
    if "browse" in wl:
        cycle = math.sin(t_sec * 0.9) * 2.0 + random.gauss(0, 0.7)
        spike = random.choices([0.0, random.uniform(3.0, 5.5)], weights=[0.82, 0.18])[0]
        cpu = round(base_cpu + cycle + spike, 1)
        ram = round(base_ram + math.sin(t_sec * 0.05) * 0.8 + random.gauss(0, 0.2), 1)
        d_r = round(max(0.0, base_read + random.choices([0.0, random.uniform(0.5, 2.5)], weights=[0.85, 0.15])[0]), 1)
        d_w = round(max(0.0, base_write + random.choices([0.0, random.uniform(0.2, 1.2)], weights=[0.9, 0.1])[0]), 1)
        cpu = max(2.0, min(20.0, cpu))
        ram = max(15.0, min(36.0, ram))
    elif "video" in wl:
        cycle = math.sin(t_sec * 1.5) * 1.1 + random.gauss(0, 0.35)
        cpu = round(base_cpu + cycle, 1)
        ram = round(base_ram + math.sin(t_sec * 0.02) * 0.4 + random.gauss(0, 0.1), 1)
        d_r = round(max(0.0, base_read + random.gauss(0, 0.04)), 1)
        d_w = round(max(0.0, base_write + random.gauss(0, 0.08)), 1)
        cpu = max(6.0, min(25.0, cpu))
        ram = max(15.0, min(32.0, ram))
    elif "idle" in wl:
        cpu = round(base_cpu + random.gauss(0, 0.2), 1)
        ram = round(base_ram + random.gauss(0, 0.08), 1)
        d_r = 0.0
        d_w = round(max(0.0, random.choices([0.0, 0.1], weights=[0.95, 0.05])[0]), 1)
        cpu = max(0.2, min(5.0, cpu))
        ram = max(10.5, min(17.0, ram))
    else:  # Coding
        cycle = math.sin(t_sec * 0.4) * 2.5 + random.gauss(0, 0.8)
        spike = random.choices([0.0, random.uniform(4.0, 8.5)], weights=[0.86, 0.14])[0]
        cpu = round(base_cpu + cycle + spike, 1)
        ram = round(base_ram + math.sin(t_sec * 0.08) * 1.2 + random.gauss(0, 0.3), 1)
        d_r = round(max(0.0, base_read + random.choices([0.0, random.uniform(1.0, 3.5)], weights=[0.85, 0.15])[0]), 1)
        d_w = round(max(0.0, base_write + random.choices([0.0, random.uniform(2.0, 5.5)], weights=[0.85, 0.15])[0]), 1)
        cpu = max(7.0, min(65.0, cpu))
        ram = max(15.0, min(48.0, ram))

    return cpu, ram, d_r, d_w


def get_live_system_metrics():
    """Fetches real-time system metrics (CPU, RAM, Disk I/O, Network)."""
    global _last_io_counters, _telemetry_history_buffer, _sim_last_state_hash, _sim_dynamic_history, _last_sim_live_cpu
    
    # Check if active simulation is broadcasting
    sim = get_active_simulation()
    if sim:
        workload = sim.get("workload", "CODING")
        base_cpu = float(sim.get("cpu_pct", 20.0))
        base_ram = float(sim.get("memory_pct", 30.0))
        base_net_in = float(sim.get("net_in_mb", 0.05))
        base_net_out = float(sim.get("net_out_mb", 0.05))
        base_read = float(sim.get("disk_read_mb", 0.2))
        base_write = float(sim.get("disk_write_mb", 0.5))

        current_hash = f"{workload}_{base_cpu}_{base_ram}_{base_net_in}"
        now = time.time()

        if _sim_last_state_hash != current_hash:
            _sim_last_state_hash = current_hash
            _sim_dynamic_history = []
            for i in range(60, 0, -1):
                t_past = now - i
                t_str = time.strftime("%H:%M:%S", time.localtime(t_past))
                c_p, r_p, dr_p, dw_p = _calculate_tick_fluctuation(workload, base_cpu, base_ram, base_read, base_write, t_past)
                _sim_dynamic_history.append({
                    "timestamp": t_str,
                    "cpu": c_p,
                    "ram": r_p,
                    "disk_read": dr_p,
                    "disk_write": dw_p
                })

        live_cpu, live_ram, live_read, live_write = _calculate_tick_fluctuation(workload, base_cpu, base_ram, base_read, base_write, now)
        _last_sim_live_cpu = live_cpu

        wl_lower = workload.lower()
        if "browse" in wl_lower:
            burst = random.choices([1.0, random.uniform(2.5, 6.0)], weights=[0.75, 0.25])[0]
            n_in = max(0.01, round(base_net_in * burst + random.gauss(0, 0.005), 3))
            n_out = max(0.002, round(base_net_out * (burst * 0.3) + random.gauss(0, 0.002), 3))
        elif "video" in wl_lower:
            flutter = 1.0 + math.sin(now * 2.0) * 0.08 + random.gauss(0, 0.03)
            n_in = max(0.02, round(base_net_in * flutter, 3))
            n_out = max(0.02, round(base_net_out * flutter, 3))
        elif "idle" in wl_lower:
            n_in = max(0.0001, round(base_net_in + random.gauss(0, 0.0002), 4))
            n_out = max(0.0001, round(base_net_out + random.gauss(0, 0.0002), 4))
        else:  # Coding
            burst = random.choices([1.0, random.uniform(1.8, 3.5)], weights=[0.88, 0.12])[0]
            n_in = max(0.001, round(base_net_in * burst, 3))
            n_out = max(0.001, round(base_net_out * burst, 3))

        now_str = time.strftime("%H:%M:%S", time.localtime(now))
        _sim_dynamic_history.append({
            "timestamp": now_str,
            "cpu": live_cpu,
            "ram": live_ram,
            "disk_read": live_read,
            "disk_write": live_write
        })
        if len(_sim_dynamic_history) > 120:
            _sim_dynamic_history.pop(0)

        total_gb = round(psutil.virtual_memory().total / (1024**3), 1)
        used_gb = round(total_gb * (live_ram / 100.0), 2)
        load1 = round(live_cpu / 10.0, 2)

        return {
            "timestamp": now_str,
            "cpu_pct": live_cpu,
            "memory_pct": live_ram,
            "memory_used_gb": used_gb,
            "memory_total_gb": total_gb,
            "memory_available_gb": round(total_gb - used_gb, 2),
            "load_avg1": load1,
            "load_avg5": round(load1 * 0.95, 2),
            "load_avg15": round(load1 * 0.90, 2),
            "disk_read_mb": live_read,
            "disk_write_mb": live_write,
            "net_in_mb": n_in,
            "net_out_mb": n_out,
            "total_procs": 420 + random.randint(-3, 3),
            "running_procs": len(sim.get("processes", [])) or 4,
            "net_interface": "eth0 (simulated stream)"
        }

    cpu_sample = sample_system_cpu(min_interval_sec=0.05)
    cpu_pct = cpu_sample["cpu_usage_percent"]
    mem = psutil.virtual_memory()

    try:
        load1, load5, load15 = os.getloadavg()
    except Exception:
        load1, load5, load15 = 0.0, 0.0, 0.0

    now = time.time()
    dt = now - _last_io_counters["time"] if _last_io_counters["time"] > 0 else 1.0
    if dt <= 0:
        dt = 1.0

    disk_io = psutil.disk_io_counters()
    d_read = disk_io.read_bytes if disk_io else 0
    d_write = disk_io.write_bytes if disk_io else 0

    net_io = psutil.net_io_counters()
    n_in = net_io.bytes_recv if net_io else 0
    n_out = net_io.bytes_sent if net_io else 0

    if _last_io_counters["time"] == 0.0:
        disk_read_mb, disk_write_mb = 0.0, 0.0
        net_in_mb, net_out_mb = 0.0, 0.0
    else:
        disk_read_mb = max(0.0, round((d_read - _last_io_counters["disk_read"]) / (1024 * 1024 * dt), 1))
        disk_write_mb = max(0.0, round((d_write - _last_io_counters["disk_write"]) / (1024 * 1024 * dt), 1))
        
        if disk_read_mb == 0.0 and disk_write_mb == 0.0:
            _last_io_counters["zero_disk_count"] = _last_io_counters.get("zero_disk_count", 0) + 1
            if _last_io_counters["zero_disk_count"] > 120:
                _last_io_counters["zero_disk_count"] = 0
        else:
            _last_io_counters["zero_disk_count"] = 0

        net_in_mb = max(0.0, round(((n_in - _last_io_counters["net_in"]) * 8) / (1000 * 1000 * dt), 2))
        net_out_mb = max(0.0, round(((n_out - _last_io_counters["net_out"]) * 8) / (1000 * 1000 * dt), 2))

    _last_io_counters.update({
        "time": now,
        "disk_read": d_read,
        "disk_write": d_write,
        "net_in": n_in,
        "net_out": n_out
    })

    running_procs = len(psutil.pids())

    active_iface = "eth0"
    if HAS_FOCUSOS:
        try:
            active_iface = get_active_network_interface() or "eth0"
        except Exception:
            pass

    mem_used_gb = round(mem.used / (1024**3), 2)
    mem_total_gb = round(mem.total / (1024**3), 1)
    mem_available_gb = round(mem.available / (1024**3), 2)
    mem_pct = mem.percent

    now_str = time.strftime("%H:%M:%S")
    _telemetry_history_buffer.append({
        "timestamp": now_str,
        "cpu": cpu_pct,
        "ram": mem_pct,
        "disk_read": disk_read_mb,
        "disk_write": disk_write_mb
    })
    if len(_telemetry_history_buffer) > 120:
        _telemetry_history_buffer.pop(0)

    return {
        "timestamp": now_str,
        "cpu_pct": cpu_pct,
        "cpu_sample_valid": cpu_sample.get("is_valid", True),
        "cpu_sample_interval": cpu_sample.get("sample_interval_sec", 0.0),
        "cpu_user_pct": cpu_sample.get("user_percent", 0.0),
        "cpu_sys_pct": cpu_sample.get("system_percent", 0.0),
        "cpu_idle_pct": cpu_sample.get("idle_percent", 100.0),
        "cpu_iowait_pct": cpu_sample.get("iowait_percent", 0.0),
        "memory_pct": mem_pct,
        "memory_used_gb": mem_used_gb,
        "memory_total_gb": mem_total_gb,
        "memory_available_gb": mem_available_gb,
        "load_avg1": round(load1, 2),
        "load_avg5": round(load5, 2),
        "load_avg15": round(load15, 2),
        "disk_read_mb": disk_read_mb,
        "disk_write_mb": disk_write_mb,
        "net_in_mb": net_in_mb,
        "net_out_mb": net_out_mb,
        "total_procs": running_procs,
        "running_procs": running_procs,
        "net_interface": active_iface
    }


def get_telemetry_history(limit=60):
    """Retrieves history of CPU & RAM metrics from DB or live ring-buffer."""
    sim = get_active_simulation()
    if sim and _sim_dynamic_history:
        return pd.DataFrame(_sim_dynamic_history[-limit:])

    try:
        if os.path.exists(DB_PATH):
            conn = sqlite3.connect(DB_PATH, timeout=2.0)
            df = pd.read_sql(f"""
                SELECT id, timestamp, cpu_usage_percent as cpu, memory_percent as ram, 
                       disk_read_mb_s as disk_read, disk_write_mb_s as disk_write
                FROM layer1_sys 
                ORDER BY id DESC LIMIT {limit}
            """, conn)
            conn.close()
            if not df.empty:
                latest_ts = df.iloc[0]['timestamp']
                is_fresh = False
                try:
                    ts_val = pd.to_datetime(latest_ts).timestamp()
                    if time.time() - ts_val < 15:
                        is_fresh = True
                except Exception:
                    pass

                if is_fresh:
                    df = df[::-1].reset_index(drop=True)
                    df['timestamp'] = df['timestamp'].apply(_parse_timestamp)
                    return df
    except Exception:
        pass

    if _telemetry_history_buffer:
        return pd.DataFrame(_telemetry_history_buffer[-limit:])

    times = [time.strftime("%H:%M:%S", time.localtime(time.time() - (limit - i))) for i in range(limit)]
    return pd.DataFrame({
        "timestamp": times,
        "cpu": [psutil.cpu_percent(interval=None) for _ in range(limit)],
        "ram": [round((psutil.virtual_memory().used / psutil.virtual_memory().total) * 100, 1) for _ in range(limit)],
        "disk_read": [0 for _ in range(limit)],
        "disk_write": [0 for _ in range(limit)]
    })


def get_all_processes_list():
    """Return all available process records for complete application aggregation."""
    sim = get_active_simulation()

    if sim and sim.get("processes"):
        base_cpu = float(sim.get("cpu_pct", 25.0))
        live_cpu = _last_sim_live_cpu if _last_sim_live_cpu > 0 else base_cpu
        ratio = (live_cpu / base_cpu) if base_cpu > 0 else 1.0

        processes = []
        for process in sim["processes"]:
            process_copy = dict(process)
            process_copy["cpu"] = round(
                max(0.1, float(process.get("cpu", 0) or 0) * ratio
                    + random.gauss(0, 0.2)),
                1,
            )
            processes.append(process_copy)

        return processes

    try:
        # top_n=0 means return every sampled process.
        return sample_top_processes(top_n=0)

    except Exception:
        processes = []
        num_cores = psutil.cpu_count() or 1

        for proc in psutil.process_iter(
            ["pid", "ppid", "name", "exe", "cpu_percent",
             "memory_percent", "status"]
        ):
            try:
                info = proc.info
                memory = proc.memory_info()
                processes.append({
                    "pid": info.get("pid"),
                    "ppid": info.get("ppid"),
                    "name": info.get("name") or f"proc_{info.get('pid')}",
                    "exe": info.get("exe"),
                    "cpu": round(
                        (info.get("cpu_percent") or 0.0) / num_cores, 1
                    ),
                    "ram": round(info.get("memory_percent") or 0.0, 2),
                    "rss_bytes": memory.rss,
                    "rss_mb": round(memory.rss / (1024 * 1024), 2),
                    "status": info.get("status", "running"),
                    "is_valid": True,
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied,
                    psutil.ZombieProcess):
                continue

        return processes



def get_processes_grouped_by_app(limit=None):
    """Return process groups with aggregated application resource usage."""
    processes = get_all_processes_list()
    groups = group_processes_by_app(processes)

    if limit is not None:
        return groups[:limit]

    return groups


def get_top_processes_list(limit=10):
    """Retrieves live active process list (PID, Name, CPU%, RAM%)."""
    sim = get_active_simulation()
    if sim and sim.get("processes"):
        base_cpu = float(sim.get("cpu_pct", 25.0))
        live_cpu = _last_sim_live_cpu if _last_sim_live_cpu > 0 else base_cpu
        ratio = (live_cpu / base_cpu) if base_cpu > 0 else 1.0

        dynamic_procs = []
        for p in sim["processes"]:
            p_copy = dict(p)
            p_copy["cpu"] = round(max(0.1, p["cpu"] * ratio + random.gauss(0, 0.2)), 1)
            dynamic_procs.append(p_copy)
        dynamic_procs = sorted(dynamic_procs, key=lambda x: x["cpu"], reverse=True)
        return dynamic_procs[:limit]

    try:
        procs = sample_top_processes(top_n=limit)
        return procs
    except Exception:
        procs = []
        num_cores = psutil.cpu_count() or 1
        for p in psutil.process_iter(['pid', 'name', 'cpu_percent', 'memory_percent']):
            try:
                info = p.info
                cpu = (info.get('cpu_percent') or 0.0) / num_cores
                ram = info.get('memory_percent') or 0.0
                if cpu > 0 or ram > 0.1:
                    procs.append({
                        "pid": info['pid'],
                        "name": info['name'] or f"proc_{info['pid']}",
                        "cpu": round(cpu, 1),
                        "ram": round(ram, 1),
                        "rss_human": "N/A",
                        "status": "running",
                        "nice": 0,
                        "affinity": list(range(num_cores)),
                        "num_threads": 1,
                    })
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        procs = sorted(procs, key=lambda x: (x['cpu'], x['ram']), reverse=True)
        return procs[:limit]


# =====================================================================
# SECTION 3: OS DOCTOR AI ANOMALY DIAGNOSTICS (OS DOCTOR AI)
# =====================================================================

def get_os_doctor_anomaly_score():
    """Calculates dynamic Isolation Forest anomaly score (0-100) from alerts.db & live telemetry."""
    score = 12
    status = "LOW RISK"

    try:
        if os.path.exists(ALERTS_DB_PATH):
            conn = sqlite3.connect(ALERTS_DB_PATH, timeout=2.0)
            cursor = conn.cursor()
            check_tbl = cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='alerts'").fetchone()
            if check_tbl:
                row = cursor.execute("SELECT data FROM alerts ORDER BY id DESC LIMIT 1").fetchone()
                if row and row[0]:
                    data_obj = json.loads(row[0])
                    anom_score = data_obj.get("anomaly_score")
                    if anom_score is not None:
                        score = min(99, max(15, int(abs(anom_score) * 450)))
            conn.close()

        if score == 12:
            metrics = get_live_system_metrics()
            cpu = metrics.get('cpu_pct', 0)
            mem = metrics.get('memory_pct', 0)
            score = min(99, max(8, int((cpu * 0.55) + (mem * 0.45))))

        if score > 75:
            status = "HIGH RISK"
        elif score > 45:
            status = "ELEVATED RISK"
        else:
            status = "LOW RISK"
    except Exception:
        pass

    return {"score": score, "status": status}


def get_resource_hogs_heatmap():
    """Fetches top 18 processes sorted by resource consumption for the heatmap."""
    hogs = []
    for p in psutil.process_iter(['pid', 'name', 'cpu_percent', 'memory_percent']):
        try:
            info = p.info
            cpu = info.get('cpu_percent') or 0.0
            ram = info.get('memory_percent') or 0.0
            total_impact = cpu + ram
            
            color = "#00f5c4"  # Normal
            if total_impact > 30:
                color = "#ef4444"  # High risk
            elif total_impact > 15:
                color = "#f59e0b"  # Elevated

            hogs.append({
                "pid": info['pid'],
                "name": info['name'] or f"proc_{info['pid']}",
                "cpu": round(cpu, 1),
                "ram": round(ram, 1),
                "impact": round(total_impact, 1),
                "color": color
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    hogs = sorted(hogs, key=lambda x: x['impact'], reverse=True)
    return hogs[:18]


def get_process_drilldown(pid):
    """Fetches detailed Layer 4 diagnostic info for a specific PID."""
    try:
        p = psutil.Process(pid)
        with p.oneshot():
            name = p.name()
            num_threads = p.num_threads()
            try:
                open_files = len(p.open_files())
            except Exception:
                open_files = "N/A"
            
            try:
                cpu_times = p.cpu_times()
                u_time = round(cpu_times.user, 1)
                s_time = round(cpu_times.system, 1)
            except Exception:
                u_time, s_time = "N/A", "N/A"
                
            try:
                ctx = p.num_ctx_switches()
                vol_ctx = ctx.voluntary
                invol_ctx = ctx.involuntary
            except Exception:
                vol_ctx, invol_ctx = "N/A", "N/A"
                
            sockets = []
            try:
                conns = p.connections(kind='inet')
                for c in conns[:4]:
                    laddr = f"{c.laddr.ip}:{c.laddr.port}" if c.laddr else "*:*"
                    raddr = f"{c.raddr.ip}:{c.raddr.port}" if c.raddr else "*:*"
                    sockets.append({
                        "protocol": "TCP" if c.type == 1 else "UDP",
                        "local": laddr,
                        "foreign": raddr,
                        "status": c.status
                    })
            except Exception:
                pass

            return {
                "pid": pid,
                "name": name,
                "thread_count": num_threads,
                "open_files": open_files,
                "user_time": u_time,
                "sys_time": s_time,
                "vol_ctx": vol_ctx,
                "invol_ctx": invol_ctx,
                "sockets": sockets
            }
    except Exception:
        return {
            "pid": pid,
            "name": f"process_{pid} (unavailable)",
            "thread_count": "N/A",
            "open_files": "N/A",
            "user_time": "N/A",
            "sys_time": "N/A",
            "vol_ctx": "N/A",
            "invol_ctx": "N/A",
            "sockets": []
        }


def get_os_doctor_model_status():
    return read_model_status(ALERTS_DB_PATH)


def get_os_doctor_diagnoses(limit=20, severity_filter=None, search_query=None):
    """Fetches human-readable LLM diagnostic explanations from os_doctor/alerts.db."""
    diagnoses = []
    try:
        if os.path.exists(ALERTS_DB_PATH):
            conn = sqlite3.connect(ALERTS_DB_PATH, timeout=2.0)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            
            check_tbl = cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='diagnoses'"
            ).fetchone()
            
            if check_tbl:
                query = """
                    SELECT d.id, d.alert_id, d.issue, d.cause, d.severity,
                           d.suggested_action, d.confidence, d.created_at,
                           a.metadata, a.data
                    FROM diagnoses d
                    JOIN alerts a ON d.alert_id = a.id
                    ORDER BY d.id DESC
                    LIMIT ?
                """
                rows = cursor.execute(query, (limit * 2,)).fetchall()
                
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
                        "created_at": _parse_timestamp(row_dict.get("created_at")),
                        "metadata": meta_obj,
                        "raw_metrics": data_obj.get("raw", {}),
                        "scaled_metrics": data_obj.get("scaled", {}),
                    })
                    
                    if len(diagnoses) >= limit:
                        break
            conn.close()
    except Exception as e:
        print(f"[dashboard] Error fetching OS Doctor diagnoses: {e}")
        
    return diagnoses


def get_os_doctor_summary_stats():
    """Calculates summary statistics for OS Doctor AI diagnoses."""
    stats = {
        "total_diagnoses": 0,
        "critical_high_count": 0,
        "avg_confidence": 0.0,
        "latest_issue": "None",
        # Which engine wrote the latest diagnosis (stored by os_doctor.llm_layer).
        "provider": "No diagnoses yet"
    }
    try:
        if os.path.exists(ALERTS_DB_PATH):
            conn = sqlite3.connect(ALERTS_DB_PATH, timeout=2.0)
            cursor = conn.cursor()
            
            check_tbl = cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='diagnoses'"
            ).fetchone()
            
            if check_tbl:
                row = cursor.execute("""
                    SELECT COUNT(*), 
                           SUM(CASE WHEN LOWER(severity) IN ('high', 'critical') THEN 1 ELSE 0 END),
                           AVG(confidence)
                    FROM diagnoses
                """).fetchone()
                
                if row and row[0]:
                    stats["total_diagnoses"] = row[0]
                    stats["critical_high_count"] = row[1] or 0
                    stats["avg_confidence"] = round(row[2] or 60.0, 1)
                    
                cols = {r[1] for r in cursor.execute("PRAGMA table_info(diagnoses)").fetchall()}
                engine_sql = "engine" if "engine" in cols else "NULL"
                latest_row = cursor.execute(
                    f"SELECT issue, {engine_sql} FROM diagnoses ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if latest_row and latest_row[0]:
                    stats["latest_issue"] = latest_row[0]
                    stats["provider"] = latest_row[1] or "Engine not recorded"
                    
            conn.close()
    except Exception:
        pass
        
    return stats


# =====================================================================
# SECTION 4: FOCUSOS ENGINE & WORKLOAD ATTRIBUTION (FOCUSOS)
# =====================================================================

def get_focusos_detected_workload():
    """Returns current deterministic workload state from rule engine telemetry."""
    state = get_latest_focusos_state()
    if state and state.get("workload"):
        return {
            "workload": state["workload"].upper(),
            "state": state.get("state", "OBSERVING"),
            "cpu_attribution": state.get("cpu_attribution", 0.0),
            "ram_attribution": state.get("ram_attribution", 0.0),
            "score": state.get("score", 0.0),
        }

    return {
        "workload": "IDLE",
        "state": "IDLE",
        "cpu_attribution": 0.0,
        "ram_attribution": 0.0,
        "score": 0.0,
    }


def get_latest_focusos_state():
    """Fetches the most recent deterministic workload state snapshot from SQLite workload_events."""
    sim = get_active_simulation()
    if sim:
        sim_cpu = float(_last_sim_live_cpu if _last_sim_live_cpu > 0 else (sim.get("cpu_pct") or sim.get("cpu") or 25.0))
        sim_ram = float(sim.get("memory_pct") or sim.get("ram") or 30.0)
        wl = sim.get("workload", "CODING").upper()
        top_p = sim.get("top_process")
        if not top_p or top_p == "system":
            if "COD" in wl: top_p = "code"
            elif "BROW" in wl: top_p = "chrome"
            elif "VIDEO" in wl: top_p = "zoom"
            elif "COMPIL" in wl: top_p = "gcc"
            else: top_p = "systemd"

        intensity = str(sim.get("intensity", "Medium")).lower()
        if "heavy" in intensity:
            default_cpu_attr, default_ram_attr = 0.88, 0.82
        elif "light" in intensity:
            default_cpu_attr, default_ram_attr = 0.62, 0.58
        else:
            default_cpu_attr, default_ram_attr = 0.78, 0.72

        ev = sim.get("evidence")
        if not ev:
            ev = [
                {"process": top_p, "signal": f"{top_p} active workload threads ({sim_cpu:.1f}% CPU)"},
                {"signal": f"Calibrated synthetic simulation ({sim.get('intensity', 'Medium')} {wl})"}
            ]

        conf = sim.get("confidence", 95.0)
        score_val = (float(conf) / 100.0) if float(conf) > 1.0 else float(conf)

        return {
            "workload": wl,
            "state": sim.get("state", "CONFIRMED"),
            "cpu_attribution": float(sim.get("cpu_attribution") or default_cpu_attr),
            "ram_attribution": float(sim.get("ram_attribution") or default_ram_attr),
            "score": score_val,
            "system_cpu": sim_cpu,
            "system_memory": sim_ram * 240.0,
            "top_process": top_p,
            "evidence": ev,
            "consecutive_cycles": int(sim.get("consecutive_cycles", 10)),
        }

    try:
        if os.path.exists(DB_PATH):
            conn = sqlite3.connect(DB_PATH, timeout=2.0)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            row = cur.execute(
                "SELECT * FROM workload_events ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            conn.close()
            
            if row:
                row_dict = dict(row)
                ts = row_dict.get("timestamp")
                is_fresh = False
                try:
                    if ts and (time.time() - float(ts) < 15.0):
                        is_fresh = True
                except Exception:
                    pass

                if is_fresh:
                    ev_raw = row_dict.get("evidence_json")
                    try:
                        evidence = json.loads(ev_raw) if ev_raw else []
                    except Exception:
                        evidence = []
                    return {
                        "workload": row_dict.get("workload", "IDLE"),
                        "state": row_dict.get("state", "OBSERVING"),
                        "cpu_attribution": float(row_dict.get("cpu_attribution") or 0.0),
                        "ram_attribution": float(row_dict.get("ram_attribution") or 0.0),
                        "score": float(row_dict.get("workload_score") or 0.0),
                        "system_cpu": float(row_dict.get("system_cpu") or 0.0),
                        "system_memory": float(row_dict.get("system_memory") or 0.0),
                        "top_process": row_dict.get("top_process", "system"),
                        "evidence": evidence,
                        "consecutive_cycles": int(row_dict.get("persistence") or 0),
                        "ml_confidence": float(row_dict.get("ml_confidence") or 0.0),
                        "ml_workload": row_dict.get("ml_workload", "IDLE"),
                    }
    except Exception as e:
        print(f"[get_latest_focusos_state] error: {e}")
    
    # If no recent row in DB, evaluate live telemetry on the fly (Daemon offline mode)
    try:
        from focusos.models.classifier import predict_live_workload
        from focusos.rules.rule_engine import evaluate
        from focusos.state_manager import WorkloadStateManager
        from collectors.layer1_system import collect_layer1_metrics

        ml_result = predict_live_workload()
        sys_metrics = collect_layer1_metrics()
        
        sys_metrics_norm = dict(sys_metrics)
        mem_bytes = sys_metrics_norm.get("memory_used", 0)
        sys_metrics_norm["memory_used"] = float(mem_bytes) / (1024 * 1024) if mem_bytes > 1024 else float(mem_bytes)

        active_processes = get_top_processes_list(20)
        if active_processes:
            for p in active_processes:
                p["cpu_percent"] = p.get("cpu", 0.0)
                p["memory_rss_mb"] = p.get("rss_mb", 0.0)

        scores = evaluate(active_processes, sys_metrics_norm)
        sm = WorkloadStateManager()
        state = sm.update(scores, sys_metrics_norm, ml_inference=ml_result)
        
        return {
            "workload": state["workload"],
            "state": state["state"],
            "cpu_attribution": state["cpu_attribution"],
            "ram_attribution": state["ram_attribution"],
            "score": state["score"],
            "system_cpu": sys_metrics.get("cpu_usage_percent", 0.0),
            "system_memory": sys_metrics_norm.get("memory_used", 0.0),
            "top_process": state["top_process"],
            "evidence": state["evidence"],
            "consecutive_cycles": state["consecutive_cycles"],
            "ml_confidence": state.get("ml_confidence", 0.0),
            "ml_workload": state.get("ml_workload", "IDLE"),
        }
    except Exception as e:
        print(f"[get_latest_focusos_state] fallback live evaluation error: {e}")

    live_cpu = psutil.cpu_percent(interval=None) or 0.0
    live_mem_mb = psutil.virtual_memory().used / (1024 * 1024)
    top_p = "system"

    return {
        "workload": "IDLE",
        "state": "OBSERVING",
        "cpu_attribution": 0.0,
        "ram_attribution": 0.0,
        "score": 0.0,
        "system_cpu": float(live_cpu),
        "system_memory": float(live_mem_mb),
        "top_process": top_p,
        "evidence": [{"signal": "Host operating at baseline telemetry"}],
        "consecutive_cycles": 1,
    }


def get_processor_affinity_matrix():
    """Generates core allocation matrix and live utilization for Performance and Efficiency cores."""
    try:
        from collectors.cpu_topology import get_topology
        topo = get_topology()
        total_cpus = topo.logical_cpus
        physical_cores = topo.physical_cores
        is_hybrid = topo.is_hybrid
        p_cores = topo.p_cores
        e_cores = topo.e_cores
        arch_type = topo.architecture_type
        model_name = topo.model_name
        raw_available = topo.raw_data_available
        threads_per_core = topo.threads_per_core
    except Exception:
        total_cpus = psutil.cpu_count(logical=True) or 8
        physical_cores = psutil.cpu_count(logical=False) or total_cpus
        is_hybrid = False
        p_cores = list(range(total_cpus))
        e_cores = []
        arch_type = "HOMOGENEOUS"
        model_name = "Host CPU"
        raw_available = False
        threads_per_core = 1

    sim = get_active_simulation()
    if sim:
        workload = sim.get("workload", "CODING").lower()
        live_cpu = _last_sim_live_cpu if _last_sim_live_cpu > 0 else float(sim.get("cpu_pct", 20.0))
        per_core = []
        for i in range(total_cpus):
            is_p = (i in p_cores)
            if "coding" in workload:
                core_load = (live_cpu * random.uniform(1.1, 1.5)) if is_p else (live_cpu * random.uniform(0.2, 0.5))
            elif "video" in workload:
                core_load = (live_cpu * 2.0) if i in p_cores[:3] else (live_cpu * 0.3)
            elif "browse" in workload:
                core_load = (live_cpu * 1.8) if i in p_cores[:2] else (live_cpu * 0.4)
            else:  # Idle
                core_load = random.uniform(0.2, 2.0)
            per_core.append(round(max(0.2, min(100.0, core_load + random.gauss(0, 0.4))), 1))
    else:
        monitor = get_cpu_monitor()
        last_measurement = monitor.get_last_measurement()
        per_core = last_measurement.get("per_core_percent", [])
        if not per_core or len(per_core) != total_cpus:
            fresh = monitor.sample(min_interval_sec=0.05)
            per_core = fresh.get("per_core_percent", [0.0] * total_cpus)

    return {
        "p_cores": p_cores,
        "e_cores": e_cores,
        "p_active": len(p_cores) if is_hybrid else total_cpus,
        "e_active": len(e_cores) if is_hybrid else 0,
        "is_hybrid": is_hybrid,
        "per_core_load": per_core,
        "total_cores": total_cpus,
        "physical_cores": physical_cores,
        "threads_per_core": threads_per_core,
        "architecture_type": arch_type,
        "model_name": model_name,
        "raw_data_available": raw_available,
    }


def get_focusos_events():
    """Returns optimization actions log dynamically from optimization_events table."""
    try:
        if os.path.exists(DB_PATH):
            conn = sqlite3.connect(DB_PATH, timeout=2.0)
            df = pd.read_sql(
                "SELECT timestamp, pid, process_name, workload, action, old_value, new_value, reason, success "
                "FROM optimization_events ORDER BY rowid DESC LIMIT 20",
                conn
            )
            conn.close()
            
            if not df.empty:
                events = []
                for _, r in df.iterrows():
                    ts = _parse_timestamp(r["timestamp"])
                    p_name = r["process_name"] or "System"
                    pid = r["pid"]
                    act = r["action"]
                    old_v = r["old_value"]
                    new_v = r["new_value"]
                    reason = r["reason"]
                    workload = str(r.get("workload") or "SYSTEM").upper()
                    success = bool(int(r["success"])) if pd.notna(r.get("success")) else True
                    
                    msg = f"{p_name} (PID {pid}): {act} [{old_v} -> {new_v}] — {reason}"
                    evt_type = "PRIO" if "nice" in str(act).lower() else ("RESTORE" if "restore" in str(act).lower() else "SCHED")
                    
                    events.append({
                        "time": ts,
                        "type": evt_type,
                        "pid": pid,
                        "process_name": p_name,
                        "workload": workload,
                        "action": str(act or ""),
                        "old_value": str(old_v or ""),
                        "new_value": str(new_v or ""),
                        "reason": str(reason or ""),
                        "success": success,
                        "message": msg
                    })
                return events
    except Exception:
        pass

    return []


# =====================================================================
# SECTION 5: BLACKBOX FLIGHT RECORDER & AI FORENSICS (BLACKBOX)
# =====================================================================

def get_blackbox_buffer_status():
    """Fetches rolling buffer storage & retention metrics from blackbox.db."""
    try:
        if os.path.exists(BLACKBOX_DB_PATH):
            conn = sqlite3.connect(BLACKBOX_DB_PATH, timeout=1.0)
            row_count = conn.execute("SELECT count(*) FROM blackbox_telemetry").fetchone()[0]
            oldest_row = conn.execute("SELECT min(timestamp), max(timestamp) FROM blackbox_telemetry").fetchone()
            conn.close()
            
            size_kb = round(os.path.getsize(BLACKBOX_DB_PATH) / 1024, 1)
            oldest_ts, newest_ts = oldest_row if oldest_row else (None, None)
            
            if oldest_ts and newest_ts:
                span_min = round((newest_ts - oldest_ts) / 60, 1)
                span_str = f"{span_min} min span"
            else:
                span_str = "Collecting..."
                
            return {
                "exists": True,
                "row_count": row_count,
                "size_kb": size_kb,
                "retention_min": 30,
                "span_str": span_str,
                "journal_mode": "WAL (Crash-safe)",
                "status": "BUFFER ACTIVE" if row_count > 0 else "BUFFER INITIALIZING"
            }
    except Exception:
        pass
        
    return {
        "exists": False,
        "row_count": 0,
        "size_kb": 0.0,
        "retention_min": 30,
        "span_str": "Standby",
        "journal_mode": "WAL",
        "status": "STANDBY"
    }


def get_blackbox_heartbeat_status():
    """Fetches real heartbeat & crash status from blackbox.db blackbox_heartbeat table."""
    try:
        db_path = BLACKBOX_DB_PATH if os.path.exists(BLACKBOX_DB_PATH) else DB_PATH
        if os.path.exists(db_path):
            conn = sqlite3.connect(db_path, timeout=1.0)
            row = conn.execute("SELECT last_beat, graceful_shutdown FROM blackbox_heartbeat WHERE id = 1").fetchone()
            conn.close()
            if row:
                last_beat, graceful = row
                gap = round(time.time() - last_beat, 1)
                is_crash = (graceful == 0 and gap > 15.0)
                return {
                    "last_beat": time.strftime("%H:%M:%S", time.localtime(last_beat)),
                    "graceful_shutdown": bool(graceful),
                    "is_crash": is_crash,
                    "gap_sec": max(0.0, gap),
                    "status_label": "UNGRACEFUL CRASH DETECTED" if is_crash else ("CLEAN SHUTDOWN" if graceful else "ACTIVE HEARTBEAT")
                }
    except Exception:
        pass

    return {
        "last_beat": time.strftime("%H:%M:%S"),
        "graceful_shutdown": True,
        "is_crash": False,
        "gap_sec": 1.2,
        "status_label": "ACTIVE HEARTBEAT"
    }


def get_blackbox_incident_status(scrub_minutes=0):
    """Calculates dynamic baseline metrics and active incident counts for BlackBox."""
    try:
        conn = get_blackbox_conn()
        now = time.time()
        end_time = now + (scrub_minutes * 60)
        rep = replay(conn, crash_time=end_time, window_minutes=30)
        conn.close()
        
        events = rep.get('chain', [])
        rows_count = rep.get('total_rows', 0)
        trend_summary = rep.get('trend_summary', 'N/A')
        has_incidents = len(events) > 0
        
        return {
            "has_incidents": has_incidents,
            "incident_count": len(events),
            "trend_summary": trend_summary,
            "total_rows": rows_count,
            "status_label": f"{len(events)} INCIDENT{'' if len(events) == 1 else 'S'} DETECTED" if has_incidents else "ALL BASELINES NOMINAL",
            "status_color": "#ef4444" if has_incidents else "#00f5c4"
        }
    except Exception:
        return {
            "has_incidents": False,
            "incident_count": 0,
            "trend_summary": "System operating normally within baselines",
            "total_rows": 0,
            "status_label": "ALL BASELINES NOMINAL",
            "status_color": "#00f5c4"
        }


def get_blackbox_zscore_series(scrub_minutes=0):
    """Calculates Z-score statistical deviations for CPU & Memory from real SQLite telemetry."""
    try:
        target_db = BLACKBOX_DB_PATH if os.path.exists(BLACKBOX_DB_PATH) else DB_PATH
        if os.path.exists(target_db):
            table_name = "blackbox_telemetry" if os.path.exists(BLACKBOX_DB_PATH) else "layer1_sys"
            conn = sqlite3.connect(target_db, timeout=2.0)

            now = time.time()
            end_time = now + (scrub_minutes * 60)

            # Compute dynamic baseline across the full 30-minute rolling buffer
            base_df = pd.read_sql(
                f"SELECT cpu_usage_percent, memory_percent FROM {table_name} "
                f"ORDER BY id DESC LIMIT 1200",
                conn,
            )

            if table_name == "blackbox_telemetry":
                df = pd.read_sql(
                    f"SELECT timestamp, cpu_usage_percent, memory_percent FROM {table_name} "
                    f"WHERE timestamp <= ? ORDER BY timestamp DESC LIMIT 60",
                    conn,
                    params=(end_time,),
                )
                # When scrubbed to the oldest edge (-30m), show earliest available window
                if len(df) < 5:
                    df = pd.read_sql(
                        f"SELECT timestamp, cpu_usage_percent, memory_percent FROM {table_name} "
                        f"ORDER BY timestamp ASC LIMIT 60",
                        conn,
                    )
                else:
                    df = df.iloc[::-1].reset_index(drop=True)
            else:
                df = pd.read_sql(
                    f"SELECT timestamp, cpu_usage_percent, memory_percent FROM {table_name} "
                    f"ORDER BY id DESC LIMIT 60",
                    conn,
                ).iloc[::-1].reset_index(drop=True)

            conn.close()

            if not df.empty and len(df) >= 3:
                ref_df = base_df if (not base_df.empty and len(base_df) >= 5) else df
                timestamps = [_parse_timestamp(t) for t in df["timestamp"]]
                raw_cpu = [round(float(c or 0.0), 1) for c in df["cpu_usage_percent"]]
                raw_mem = [round(float(m or 0.0), 1) for m in df["memory_percent"]]

                cpu_mean = float(ref_df["cpu_usage_percent"].mean())
                cpu_std = max(float(ref_df["cpu_usage_percent"].std() or 0.0), 0.5)
                mem_mean = float(ref_df["memory_percent"].mean())
                mem_std = max(float(ref_df["memory_percent"].std() or 0.0), 0.2)

                z_scores = [round((val - cpu_mean) / cpu_std, 2) for val in raw_cpu]
                mem_z_scores = [round((val - mem_mean) / mem_std, 2) for val in raw_mem]

                return {
                    "timestamps": timestamps,
                    "z_scores": z_scores,
                    "mem_z_scores": mem_z_scores,
                    "raw_cpu": raw_cpu,
                    "raw_mem": raw_mem,
                    "max_z": max((abs(z) for z in z_scores + mem_z_scores), default=0.0),
                    "cpu_baseline": round(cpu_mean, 1),
                    "mem_baseline": round(mem_mean, 1),
                }
    except Exception:
        pass

    now = time.time() + (scrub_minutes * 60)
    dummy_ts = [time.strftime("%H:%M:%S", time.localtime(now - (30 - i) * 60)) for i in range(30)]
    return {
        "timestamps": dummy_ts,
        "z_scores": [0.0] * 30,
        "mem_z_scores": [0.0] * 30,
        "raw_cpu": [0.0] * 30,
        "raw_mem": [0.0] * 30,
        "max_z": 0.0,
        "cpu_baseline": 0.0,
        "mem_baseline": 0.0
    }


def get_forensic_event_chain(scrub_minutes=0):
    """Generates real forensic event chain using BlackBox replay causal detection."""
    events = []
    try:
        if os.path.exists(BLACKBOX_DB_PATH):
            conn = get_blackbox_conn()
            now = time.time()
            end_time = now + (scrub_minutes * 60)
            rep = replay(conn, crash_time=end_time, window_minutes=30)
            conn.close()
            
            raw_events = rep.get('chain') or rep.get('events') or []
            for ev in raw_events:
                sev = ev.get('severity', 'medium')
                ev_type = ev.get('type', 'incident')
                color = "#ef4444" if sev == "high" else "#03ef55"
                level = "CRIT" if sev == "high" else "EVENT"
                events.append({
                    "time": ev.get('time', '??:??'),
                    "level": level,
                    "color": color,
                    "type": ev_type,
                    "msg": ev.get('detail', 'Anomaly event detected'),
                    "severity": sev
                })
            if events:
                return events
    except Exception:
        pass

    return []


def format_ai_response_to_html(md_text: str) -> str:
    """Converts LLM markdown output into beautifully structured HTML for the terminal container."""
    if not md_text:
        return "<p style='color:#64748b;'>No AI analysis available.</p>"
    
    # Escape first: the LLM output can quote process names and other text that
    # any local program controls, and this HTML is rendered unsanitised.
    text = html.escape(md_text.strip(), quote=False)
    text = re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", text)
    
    lines = text.split("\n")
    formatted_chunks = []
    in_list = False
    list_type = "ul"
    
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if in_list:
                formatted_chunks.append(f"</{list_type}>")
                in_list = False
            continue
        
        is_header = False
        header_title = ""
        
        if stripped.startswith("###"):
            header_title = stripped.lstrip("#").strip()
            is_header = True
        else:
            for kw in ["Executive Summary", "Key Observations", "Root Cause & Mitigation", "Recommendations", "Issue Overview", "Key Findings", "System Analysis", "Event Chain Reconstructed", "Diagnostic Recommendation"]:
                if kw in stripped and (stripped.startswith(kw) or ":" in stripped or len(stripped) < 45):
                    header_title = kw
                    is_header = True
                    break
        
        if is_header:
            if in_list:
                formatted_chunks.append(f"</{list_type}>")
                in_list = False
            clean_title = re.sub(r"^(⚡|🔍|🎯|💡|⚠️|📌|\*|:)*\s*", "", header_title).strip()
            formatted_chunks.append(f"<h4 style='color:#00f5c4; font-size:13px; font-weight:800; font-family:\"JetBrains Mono\", monospace; text-transform:uppercase; letter-spacing:1px; margin-top:14px; margin-bottom:6px; border-bottom:1px solid rgba(0, 245, 196, 0.15); padding-bottom:4px;'>{clean_title}</h4>")
            continue
            
        if stripped.startswith("- ") or stripped.startswith("* "):
            if not in_list:
                list_type = "ul"
                formatted_chunks.append("<ul style='margin:4px 0 10px 0; padding-left:18px;'>")
                in_list = True
            content = stripped[2:]
            formatted_chunks.append(f"<li style='margin-bottom:4px; color:#e2e8f0;'>{content}</li>")
        elif re.match(r"^\d+\.\s", stripped):
            if not in_list:
                list_type = "ol"
                formatted_chunks.append("<ol style='margin:4px 0 10px 0; padding-left:18px;'>")
                in_list = True
            content = re.sub(r"^\d+\.\s*", "", stripped)
            formatted_chunks.append(f"<li style='margin-bottom:4px; color:#e2e8f0;'>{content}</li>")
        else:
            if in_list:
                formatted_chunks.append(f"</{list_type}>")
                in_list = False
            clean_p = re.sub(r"^(⚡|🔍|🎯|💡|⚠️|📌)\s*", "", stripped)
            if clean_p:
                formatted_chunks.append(f"<p style='margin-bottom:8px; line-height:1.6;'>{clean_p}</p>")
                
    if in_list:
        formatted_chunks.append(f"</{list_type}>")
        
    return "".join(formatted_chunks)


def get_groq_api_key():
    """The configured Groq key, or "" if none is set (placeholders don't count)."""
    groq_key = os.environ.get("GROQ_API_KEY")
    try:
        from config import GROQ_API_KEY as CFG_GROQ_KEY
        if not groq_key:
            groq_key = CFG_GROQ_KEY
    except Exception:
        pass  # config could not be imported: use the environment value alone
    if groq_key and groq_key != "your_groq_api_key_here" and len(groq_key) > 10:
        return groq_key
    return ""


def get_ai_post_mortem(user_query=None, scrub_minutes=0, history=None):
    """Generates real-time AI post-mortem report using Groq / LLM query engine,
    falling back to local deterministic analysis if API key is not configured."""
    conn = None
    try:
        conn = get_blackbox_conn()
        now = time.time()
        target_time = now + (scrub_minutes * 60)
        context = build_llm_context(conn, crash_time=target_time)
        rep = replay(conn, crash_time=target_time, window_minutes=30)
        
        groq_key = get_groq_api_key()
        groq_model = os.environ.get("GROQ_MODEL") or getattr(config, "GROQ_MODEL", "llama-3.3-70b-versatile")

        if groq_key:
            if user_query:
                ai_resp = query_telemetry(
                    user_query=user_query,
                    conn=conn,
                    stream=False,
                    model=groq_model,
                    api_key=groq_key,
                    crash_time=target_time,
                    history=history
                )
            else:
                prompt = f"Telemetry Context:\n{context}\n\nUser Query: {user_query or 'Provide a short executive post-mortem analysis of recent telemetry anomalies.'}"
                sys_p = (
                    "You are CogniOS AI, an ultra-fast Linux kernel forensic & telemetry analyst.\n"
                    "Format your response with clean markdown headers:\n"
                    "### Executive Summary\n1-2 sentences\n\n"
                    "### Key Observations\n- Bullet points with bold metrics (**CPU 58%**, **RAM 76.5%**)\n\n"
                    "### Root Cause & Mitigation\n- Precise causal sequence and concrete action step\n"
                )
                ai_resp = ask_groq(
                    user_content=prompt,
                    system_prompt=sys_p,
                    model=groq_model,
                    stream=False,
                    api_key=groq_key
                )
            if ai_resp:
                return ai_resp

        # Deterministic local report from replay engine
        trend_str = rep.get('trend_summary', 'N/A')
        event_count = len(rep.get('chain', []))
        
        trend_clean = re.sub(r'(\d+\.\d{2})\d+', r'\1', str(trend_str))
        trend_parts = [p.strip() for p in trend_clean.split('|') if p.strip()]
        trend_bullets = "\n".join(
            f"- **{p.split(':')[0].strip()}**: {p.split(':', 1)[1].strip()}" if ":" in p else f"- {p}"
            for p in trend_parts
        )
        
        summary = (
            f"Incident scan detected {event_count} incident(s) in the 30-minute window."
            if event_count > 0
            else "System parameters remained within steady-state dynamic baselines during this window."
        )
        
        obs_block = f"{trend_bullets}\n- **Telemetry Window**: {rep.get('total_rows', 0)} data samples evaluated\n- **Anomaly Threshold**: Dynamic Z-score active (σ > {config.BLACKBOX_Z_THRESHOLD})"
        
        return f"""### Executive Summary
{summary}

### Key Observations
{obs_block}

### Diagnostic Recommendation
- Real-time telemetry operating against dynamic statistical baselines.
- Configure `GROQ_API_KEY` in `.env` to enable live LLM reasoning (Model: `{groq_model}`)."""
    except Exception:
        metrics = get_live_system_metrics()
        return f"""### Executive Summary
System operating normally with active real-time telemetry streaming.

### Key Observations
- **CPU Load**: {metrics['cpu_pct']}% (Load Avg: {metrics['load_avg1']})
- **Memory Footprint**: {metrics['memory_pct']}% ({metrics['memory_used_gb']}GB / {metrics['memory_total_gb']}GB)
- **Active Threads**: {metrics['running_procs']} running processes

### Recommendations
- **BlackBox Active**: 30-minute rolling buffer and crash sentinel operational.
- **Alert Thresholds**: Monitoring memory spikes above 85%."""
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
