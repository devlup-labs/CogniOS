"""Process State Registry for tracking original process scheduling parameters and performing rollbacks."""

import json
import os
import sqlite3
import sys
import time
import psutil

try:
    import config
    from config import DB_PATH
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import config
    from config import DB_PATH

from focusos.kernel import get_rust_kernel

try:
    _CLK_TCK = float(os.sysconf("SC_CLK_TCK"))
except (AttributeError, ValueError, OSError):
    _CLK_TCK = 100.0

# Global in-memory cache: pid -> original state dict
_registry = {}
_loaded_db_path: str | None = None


def _resolve_db_path(db_path: str | None = None) -> str:
    target = db_path if db_path is not None else getattr(config, "DB_PATH", DB_PATH)
    return os.path.abspath(str(target))


def _serialize_ionice(io) -> str:
    if io is None:
        return ""
    if hasattr(io, "ioclass"):
        return json.dumps([int(io.ioclass), int(getattr(io, "value", 0))])
    if isinstance(io, (list, tuple)) and len(io) >= 1:
        val = int(io[1]) if len(io) > 1 and io[1] is not None else 0
        return json.dumps([int(io[0]), val])
    return str(io)


def _deserialize_ionice(raw):
    if raw is None or raw == "":
        return None
    if hasattr(raw, "ioclass"):
        return [int(raw.ioclass), int(getattr(raw, "value", 0))]
    if isinstance(raw, (list, tuple)) and len(raw) >= 1:
        val = int(raw[1]) if len(raw) > 1 and raw[1] is not None else 0
        return [int(raw[0]), val]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and len(parsed) >= 1:
                val = int(parsed[1]) if len(parsed) > 1 and parsed[1] is not None else 0
                return [int(parsed[0]), val]
        except Exception:
            pass
    return raw


def _ensure_registry_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS process_state_registry (
            pid INTEGER PRIMARY KEY,
            name TEXT,
            create_time REAL,
            original_nice INTEGER,
            original_affinity TEXT,
            original_ionice TEXT,
            policy TEXT,
            timestamp REAL
        )
    """)



def save_originals_batch(entries: list[dict], db_path: str | None = None) -> None:
    """Persist multiple process_state_registry entries in a single SQLite connection and commit."""
    if not entries:
        return
    target_db = _resolve_db_path(db_path)
    try:
        parent = os.path.dirname(target_db)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(target_db, timeout=5.0)
        try:
            _ensure_registry_table(conn)
            now_ts = time.time()
            conn.executemany(
                """
                INSERT OR REPLACE INTO process_state_registry
                (pid, name, create_time, original_nice, original_affinity, original_ionice, policy, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        int(d["pid"]),
                        d.get("name", ""),
                        float(d.get("create_time", 0.0)),
                        int(d.get("original_nice", 0)),
                        json.dumps(d.get("original_affinity") or []),
                        _serialize_ionice(d.get("original_ionice")),
                        d.get("policy", "DEFAULT"),
                        float(d.get("timestamp", now_ts)),
                    )
                    for d in entries
                ],
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _db_save(pid: int, data: dict, db_path: str | None = None):
    save_originals_batch([{"pid": pid, **data}], db_path=db_path)


def _db_delete_batch(pids: list[int], db_path: str | None = None):
    if not pids:
        return
    target_db = _resolve_db_path(db_path)
    if not os.path.exists(target_db):
        return
    try:
        conn = sqlite3.connect(target_db, timeout=5.0)
        try:
            conn.executemany(
                "DELETE FROM process_state_registry WHERE pid = ?",
                [(int(p),) for p in pids],
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _db_delete(pid: int, db_path: str | None = None):
    _db_delete_batch([pid], db_path=db_path)


def _db_clear(db_path: str | None = None):
    target_db = _resolve_db_path(db_path)
    if not os.path.exists(target_db):
        return
    try:
        conn = sqlite3.connect(target_db, timeout=5.0)
        try:
            conn.execute("DELETE FROM process_state_registry")
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _db_load(db_path: str | None = None):
    """Loads surviving tracked processes from SQLite into in-memory registry without mutating the DB."""
    global _registry, _loaded_db_path
    target_db = _resolve_db_path(db_path)
    _loaded_db_path = target_db
    if not os.path.exists(target_db):
        return
    try:
        conn = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True, timeout=5.0)
        try:
            rows = conn.execute(
                "SELECT pid, name, create_time, original_nice, original_affinity, "
                "original_ionice, policy, timestamp FROM process_state_registry"
            ).fetchall()
        finally:
            conn.close()
        for r in rows:
            pid = r[0]
            if pid not in _registry:
                try:
                    aff = json.loads(r[4]) if r[4] else []
                except Exception:
                    aff = []
                _registry[pid] = {
                    "pid": pid,
                    "name": r[1],
                    "create_time": r[2],
                    "original_nice": r[3],
                    "original_affinity": aff,
                    "original_ionice": _deserialize_ionice(r[5]),
                    "policy": r[6],
                    "timestamp": r[7],
                }
    except Exception:
        pass


def _ensure_loaded(db_path: str | None = None) -> str:
    global _loaded_db_path
    target_db = _resolve_db_path(db_path)
    if _loaded_db_path != target_db:
        _registry.clear()
        _db_load(target_db)
    return target_db


def save_original(
    proc_or_pid: int | psutil.Process,
    policy_name: str = "DEFAULT",
    db_path: str | None = None,
    *,
    persist: bool = True,
) -> bool:
    """Saves original process scheduling parameters before optimization.

    Prevents duplicate overwrites (preserves initial state before ANY optimization).
    Uses create_time to protect against PID reuse.
    """
    target_db = _ensure_loaded(db_path)
    try:
        proc = psutil.Process(proc_or_pid) if isinstance(proc_or_pid, int) else proc_or_pid
        pid = proc.pid

        # If already tracked, preserve original initial parameters
        if pid in _registry:
            return True

        create_time = proc.create_time()
        name = (
            proc.name()
            if callable(getattr(proc, "name", None))
            else str((getattr(proc, "info", None) or {}).get("name", ""))
        )

        # Capture original parameters safely
        nice = proc.nice()
        try:
            affinity = proc.cpu_affinity()
        except (psutil.AccessDenied, AttributeError):
            affinity = []

        try:
            ionice = proc.ionice()
            ionice = _deserialize_ionice(ionice)
        except (psutil.AccessDenied, AttributeError):
            ionice = None

        state_entry = {
            "pid": pid,
            "name": name,
            "create_time": create_time,
            "original_nice": nice,
            "original_affinity": affinity,
            "original_ionice": ionice,
            "policy": policy_name,
            "timestamp": time.time(),
        }
        _registry[pid] = state_entry
        if persist:
            _db_save(pid, state_entry, db_path=target_db)
        return True

    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


def _restore_process_impl(pid: int, db_path: str | None = None, *, persist: bool = True) -> tuple[bool, bool]:
    """Internal rollback returning `(restored_ok, should_delete_from_db)`."""
    target_db = _ensure_loaded(db_path)
    if pid not in _registry:
        return False, False

    data = _registry[pid]
    try:
        proc = psutil.Process(pid)

        # Anti-PID reuse check: verify create_time matches
        if abs(proc.create_time() - data["create_time"]) > 1.0:
            del _registry[pid]
            if persist:
                _db_delete(pid, db_path=target_db)
            return False, True

        nice_restored = True
        try:
            if proc.nice() != data["original_nice"]:
                proc.nice(data["original_nice"])
        except psutil.AccessDenied:
            nice_restored = False
        except psutil.NoSuchProcess:
            del _registry[pid]
            if persist:
                _db_delete(pid, db_path=target_db)
            return False, True

        if data.get("original_affinity"):
            try:
                proc.cpu_affinity(data["original_affinity"])
            except (psutil.AccessDenied, psutil.NoSuchProcess, ValueError):
                pass

        io = _deserialize_ionice(data.get("original_ionice"))
        if io is not None and hasattr(proc, "ionice"):
            try:
                if isinstance(io, list) and len(io) >= 1:
                    ioclass = int(io[0])
                    ioval = int(io[1]) if len(io) > 1 else 0
                    none_cls = getattr(psutil, "IOPRIO_CLASS_NONE", 0)
                    idle_cls = getattr(psutil, "IOPRIO_CLASS_IDLE", 3)
                    if ioclass in (none_cls, idle_cls):
                        proc.ionice(ioclass)
                    else:
                        proc.ionice(ioclass, ioval)
                else:
                    proc.ionice(io)
            except Exception:
                pass

        if nice_restored:
            del _registry[pid]
            if persist:
                _db_delete(pid, db_path=target_db)
            return True, True

        return False, False

    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        del _registry[pid]
        if persist:
            _db_delete(pid, db_path=target_db)
        return False, True


def _can_use_rust_rollback() -> bool:
    """Return True when the Linux Rust batch rollback fast path should be used."""
    if sys.platform != "linux":
        return False
    kernel = get_rust_kernel()
    if kernel is None or not hasattr(kernel, "restore_batch_rs"):
        return False
    pcls = getattr(psutil, "Process", None)
    if (
        getattr(pcls, "__module__", None) != "psutil"
        or getattr(pcls, "__name__", None) != "Process"
    ):
        return False
    return True


def _build_rust_restore_entry(pid: int, data: dict):
    io = _deserialize_ionice(data.get("original_ionice"))
    io_tuple = None
    if isinstance(io, list) and len(io) >= 1:
        io_tuple = (int(io[0]), int(io[1]) if len(io) > 1 and io[1] is not None else 0)
    raw_st = data.get("starttime_ticks")
    st_ticks = int(raw_st) if raw_st is not None else None
    aff = [int(c) for c in (data.get("original_affinity") or [])]
    return (
        int(pid),
        float(data.get("create_time", 0.0)),
        st_ticks,
        int(data.get("original_nice", 0)),
        aff,
        io_tuple,
    )


def restore_process(pid: int, db_path: str | None = None) -> bool:
    """Restores saved scheduling parameters to a specific process."""
    if _can_use_rust_rollback():
        target_db = _ensure_loaded(db_path)
        if pid not in _registry:
            return False
        kernel = get_rust_kernel()
        results = kernel.restore_batch_rs(
            [_build_rust_restore_entry(pid, _registry[pid])],
            _CLK_TCK,
        )
        if not results:
            return False
        _, ok, remove_db = results[0]
        if remove_db:
            _registry.pop(pid, None)
            _db_delete_batch([pid], db_path=target_db)
        return bool(ok)
    restored, _ = _restore_process_impl(pid, db_path=db_path, persist=True)
    return restored


def restore_all(db_path: str | None = None) -> int:
    """Restores all tracked processes to their original scheduling parameters in a single DB batch."""
    target_db = _ensure_loaded(db_path)
    pids = list(_registry.keys())
    if not pids:
        return 0

    if _can_use_rust_rollback():
        kernel = get_rust_kernel()
        entries = [_build_rust_restore_entry(pid, _registry[pid]) for pid in pids]
        results = kernel.restore_batch_rs(entries, _CLK_TCK)
        restored_count = 0
        to_delete: list[int] = []
        for pid, ok, remove_db in results:
            if ok:
                restored_count += 1
            if remove_db:
                _registry.pop(pid, None)
                to_delete.append(pid)
        if to_delete:
            _db_delete_batch(to_delete, db_path=target_db)
        return restored_count

    restored_count = 0
    to_delete = []

    for pid in pids:
        ok, remove_db = _restore_process_impl(pid, db_path=target_db, persist=False)
        if ok:
            restored_count += 1
        if remove_db:
            to_delete.append(pid)

    if to_delete:
        _db_delete_batch(to_delete, db_path=target_db)

    return restored_count


def is_tracked(pid: int, db_path: str | None = None) -> bool:
    """Returns True if the PID is currently tracked in the state registry."""
    _ensure_loaded(db_path)
    return pid in _registry



def clear_registry(db_path: str | None = None):
    """Wipes the state registry (primarily for testing)."""
    global _loaded_db_path
    target_db = _resolve_db_path(db_path)
    _registry.clear()
    _loaded_db_path = target_db
    _db_clear(target_db)


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as _tmpdir:
        _test_db = os.path.join(_tmpdir, "process_state_self_test.db")
        current_proc = psutil.Process()
        saved = save_original(current_proc, "TEST", db_path=_test_db)
        assert saved is True
        assert is_tracked(current_proc.pid, db_path=_test_db) is True
        restored = restore_process(current_proc.pid, db_path=_test_db)
        assert restored is True
        assert is_tracked(current_proc.pid, db_path=_test_db) is False
        clear_registry(db_path=_test_db)
    print("[✔] process_state registry and rollback tests passed successfully.")
