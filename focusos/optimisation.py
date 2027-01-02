"""Resource Optimization Engine for applying process scheduling policies based on deterministic workload attribution."""

import os
import sqlite3
import time
import sys
import json
import resource
import psutil

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from config import DB_PATH, RULE_SYSTEM_CPU_CONTENTION
from focusos.rules.process_vocab import is_protected_process, match_process_to_bucket
from focusos.process_state import save_original, restore_all, restore_process, is_tracked, discard_entry
import db


def is_protected(proc: psutil.Process) -> bool:
    """Returns True if process should never be modified (root, systemd, kernel threads, etc.)."""
    try:
        if proc.pid < 10:
            return True
        
        name = proc.name()
        if is_protected_process(name):
            return True

        # Protect processes owned by root unless explicitly configured otherwise
        try:
            if proc.username() == "root":
                return True
        except (psutil.AccessDenied, KeyError):
            pass

        return False
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return True


def get_cores():
    """Returns lists of P-cores and E-cores for hybrid architectures, or empty lists if non-hybrid."""
    try:
        from collectors.cpu_topology import get_topology
        topo = get_topology()
        if topo.is_hybrid:
            return topo.p_cores, topo.e_cores
        return [], []
    except Exception:
        return [], []


def get_pin_cores(affinity_pin: bool = False) -> tuple[list[int], list[int]]:
    """Returns (foreground, background) CPU lists; empty lists mean "do not pin".

    Hybrid CPUs use P-cores and E-cores. Other CPUs are pinned only if
    FOCUSOS_PIN_NON_HYBRID is set and the policy asks for it. The split is by
    whole physical cores, so SMT siblings always stay on the same side.
    """
    try:
        from collectors.cpu_topology import get_topology
        topo = get_topology()
        if topo.is_hybrid:
            return topo.p_cores, topo.e_cores
        groups = topo.smt_groups
    except Exception:
        return [], []

    if not (affinity_pin and getattr(config, "FOCUSOS_PIN_NON_HYBRID", False)):
        return [], []
    if len(groups) < 2:
        return [], []

    # Background gets a quarter of the physical cores (at least one).
    bg_count = max(1, len(groups) // 4)
    fg = sorted(cpu for group in groups[:-bg_count] for cpu in group)
    bg = sorted(cpu for group in groups[-bg_count:] for cpu in group)
    return fg, bg


_CAP_SYS_NICE_BIT = 23


def _has_cap_sys_nice() -> bool:
    """True if this process holds CAP_SYS_NICE in its effective capability set."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("CapEff:"):
                    return bool(int(line.split()[1], 16) & (1 << _CAP_SYS_NICE_BIT))
    except (OSError, ValueError, IndexError):
        # /proc unreadable or unexpected format: assume no capability.
        return False
    return False


def get_min_settable_nice() -> int:
    """Lowest nice value this process may set on processes it owns.

    Any user may *raise* a process's nice value, but only root, CAP_SYS_NICE,
    or a non-zero RLIMIT_NICE allows *lowering* it again. With RLIMIT_NICE = n
    the floor is 20 - n; the default on most distros is n = 0, i.e. floor 20,
    which means an unprivileged daemon can never lower a nice value at all.
    """
    if os.geteuid() == 0 or _has_cap_sys_nice():
        return -20
    try:
        soft, _ = resource.getrlimit(resource.RLIMIT_NICE)
        if soft == resource.RLIM_INFINITY:
            return -20
        return 20 - int(soft)
    except (ValueError, OSError, AttributeError):
        return 20


def describe_privileges() -> str:
    """One-line summary of what FocusOS is allowed to do, for logs and the UI."""
    floor = get_min_settable_nice()
    if floor <= -10:
        return "full: can boost foreground and restore background priorities"
    if floor <= 0:
        return f"partial: can lower nice only down to {floor}; boosts below that are skipped"
    return ("observe-only: no CAP_SYS_NICE / RLIMIT_NICE, so changed priorities could not be "
            "restored; FocusOS will not modify any process")


def apply_policy(policy_dict: dict, state: dict, conn=None) -> list[dict]:
    """Applies optimization policy based on rule engine evidence and process state registry.
    
    Args:
        policy_dict: Dict containing policy parameters (target_bucket_nice, background_nice, etc.)
        state: Dict containing current workload state and evidence
        conn: Optional SQLite connection for writing optimization_events
    """
    workload = policy_dict.get("workload", "UNKNOWN")
    if workload in ("IDLE", "UNKNOWN"):
        if workload == "IDLE":
            restore_workload_state(conn)
        return []

    target_nice = policy_dict.get("target_bucket_nice", 0)
    bg_nice = policy_dict.get("background_nice", 0)

    # Only make changes we are allowed to undo. Raising nice is always
    # permitted, but lowering it (boosting, or restoring a depressed process
    # back to its original value) needs privilege. Without that check the
    # background depression would stick after the workload ends.
    min_nice = get_min_settable_nice()
    
    actions_log = []
    now = time.time()

    # Hardware core assignment
    fg_cores, bg_cores = get_pin_cores(bool(policy_dict.get("affinity_pin")))

    # Iterate active processes
    for proc in psutil.process_iter(attrs=['pid', 'name']):
        try:
            pid = proc.info['pid']
            p_name = proc.info['name'] or ""

            if is_protected(proc):
                continue

            old_nice = proc.nice()
            new_nice = old_nice

            # Check if this process belongs to the active workload evidence
            target_pids = set(state.get("target_pids", []))
            is_target = (
                pid in target_pids
                or match_process_to_bucket(p_name) == workload
            )

            if is_target and target_nice != 0 and target_nice >= min_nice and old_nice >= min_nice:
                new_nice = target_nice
                # Save initial scheduling state before modification
                was_tracked = is_tracked(pid)
                saved = save_original(proc, workload)
                nice_changed = False
                try:
                    proc.nice(target_nice)
                    nice_changed = True
                    if policy_dict.get("affinity_pin") and fg_cores:
                        proc.cpu_affinity(fg_cores)
                    
                    if policy_dict.get("io_priority") == "high":
                        if hasattr(proc, "ionice"):
                            proc.ionice(psutil.IOPRIO_CLASS_BE, 0)
                    
                    action_record = {
                        "pid": pid,
                        "process_name": p_name,
                        "workload": workload,
                        "action": f"nice -> {target_nice}",
                        "old_value": str(old_nice),
                        "new_value": str(target_nice),
                        "reason": f"Target process for {workload}",
                        "success": True,
                    }
                    actions_log.append(action_record)
                    if conn:
                        db.write_optimization_event(
                            conn, now, pid, p_name, workload,
                            "nice", str(old_nice), str(target_nice),
                            action_record["reason"], 1
                        )
                except (psutil.AccessDenied, psutil.NoSuchProcess) as e:
                    if not nice_changed and saved and not was_tracked:
                        discard_entry(pid)
                    actions_log.append({
                        "pid": pid, "process_name": p_name, "workload": workload,
                        "action": "nice_failed", "old_value": str(old_nice), "new_value": str(target_nice),
                        "reason": str(e), "success": False
                    })

            elif not is_target and bg_nice != 0 and old_nice < bg_nice and old_nice >= min_nice:
                new_nice = bg_nice
                # Save initial scheduling state before modification
                was_tracked = is_tracked(pid)
                saved = save_original(proc, workload)
                nice_changed = False
                try:
                    proc.nice(bg_nice)
                    nice_changed = True
                    if bg_cores:
                        proc.cpu_affinity(bg_cores)
                    
                    if policy_dict.get("io_priority") == "high":
                        if hasattr(proc, "ionice"):
                            proc.ionice(psutil.IOPRIO_CLASS_IDLE)
                    
                    action_record = {
                        "pid": pid,
                        "process_name": p_name,
                        "workload": workload,
                        "action": f"depress_nice -> {bg_nice}",
                        "old_value": str(old_nice),
                        "new_value": str(bg_nice),
                        "reason": f"Background process during {workload}",
                        "success": True,
                    }
                    actions_log.append(action_record)
                    if conn:
                        db.write_optimization_event(
                            conn, now, pid, p_name, workload,
                            "nice", str(old_nice), str(bg_nice),
                            action_record["reason"], 1
                        )
                except (psutil.AccessDenied, psutil.NoSuchProcess):
                    if not nice_changed and saved and not was_tracked:
                        discard_entry(pid)

        except (psutil.NoSuchProcess, psutil.ZombieProcess, psutil.AccessDenied):
            continue

    return actions_log


def restore_workload_state(conn=None) -> int:
    """Restores all tracked processes to original scheduling state and logs restoration."""
    now = time.time()
    restored_count = restore_all()
    
    if conn and restored_count > 0:
        db.write_optimization_event(
            conn,
            now,
            0,
            "SYSTEM",
            "RESTORE_ALL",
            "restore",
            "MODIFIED",
            "ORIGINAL",
            f"Restored {restored_count} process priorities to initial values",
            1,
        )
    return restored_count


if __name__ == "__main__":
    current = psutil.Process()
    assert is_protected(current) is False or current.pid < 10 or current.username() == "root"
    print("[✔] optimisation module basic checks passed.")
