"""
FocusOS Process Telemetry Collection Module
Provides genuine, continuous per-process resource telemetry directly from Linux kernel
(/proc, via the Rust scanner), calculating real deltas across sampling intervals, validating PID
lifecycle to prevent reuse corruption, and reporting complete process governance metrics.
"""

import multiprocessing
import os
import time
import threading
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from focusos.kernel import require_rust_kernel

try:
    _CLK_TCK = float(os.sysconf("SC_CLK_TCK"))
except (AttributeError, ValueError, OSError):
    _CLK_TCK = 100.0

try:
    _PAGE_SIZE = max(1, int(os.sysconf("SC_PAGE_SIZE")))
except (AttributeError, ValueError, OSError):
    _PAGE_SIZE = 4096


def _format_bytes_human(num_bytes: int) -> str:
    """Formats bytes into human readable string (B, KB, MB, GB)."""
    val = float(num_bytes)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if abs(val) < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


class ProcessMonitor:
    """
    Thread-safe continuous process telemetry engine.
    Ensures accurate multicore process CPU reporting, memory RSS attribution,
    and kernel scheduling governance metadata using (pid, create_time) tracking.
    """

    def __init__(self, total_cores: Optional[int] = None):
        self._lock = threading.Lock()
        self.total_cores = total_cores or multiprocessing.cpu_count() or 1
        self._last_sample_time: float = 0.0
        self._last_results: List[dict] = []
        self._last_all_candidates: List[dict] = []
        self._last_results_complete: bool = False
        self._total_system_ram: int = 1
        self._rust_scanner = None
        self._rust_primed: bool = False

        try:
            import psutil
            self._total_system_ram = psutil.virtual_memory().total or 1
        except Exception:
            pass

    def _get_rust_scanner(self):
        if self._rust_scanner is None:
            self._rust_scanner = require_rust_kernel().RustProcScanner(
                proc_root="/proc",
                window_ticks=5,
                total_cores=self.total_cores,
                total_system_ram=max(0, int(self._total_system_ram)),
                clk_tck=_CLK_TCK,
                page_size=_PAGE_SIZE,
            )
        return self._rust_scanner

    def sample(self, top_n: int = 25, min_interval_sec: float = 0.1) -> List[dict]:
        """
        Samples all active running processes in a single /proc pass, computing real
        CPU% deltas from cpu_times() keyed by (pid, create_time).
        """

        with self._lock:
            mono_now = time.monotonic()
            iso_now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            dt_since_last = mono_now - self._last_sample_time

            scanner = self._get_rust_scanner()
            if not self._rust_primed or dt_since_last > 10.0:
                scanner.prime(now=mono_now)
                self._rust_primed = True
                if min_interval_sec > 0:
                    time.sleep(min_interval_sec)
                mono_now = time.monotonic()
                iso_now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            elif 0.0 <= dt_since_last < min_interval_sec and self._last_results:
                if top_n is not None and len(self._last_results) >= top_n:
                    return list(self._last_results[:top_n])
                if top_n is None:
                    if self._last_results_complete:
                        return list(self._last_results)
                    if self._last_all_candidates:
                        by_pid = {item["pid"]: item for item in self._last_results}
                        merged = []
                        default_aff = list(range(self.total_cores))
                        for cand in self._last_all_candidates:
                            enriched = by_pid.get(cand["pid"])
                            if enriched is not None:
                                merged.append(enriched)
                            else:
                                item = dict(cand)
                                item.setdefault("nice", 0)
                                item.setdefault("affinity", list(default_aff))
                                item.setdefault("num_threads", 1)
                                merged.append(item)
                        return merged

            self._last_sample_time = mono_now
            selected, all_candidates = scanner.sample_monitor(
                top_n=top_n,
                now=mono_now,
                iso_timestamp=iso_now,
            )
            default_affinity = list(range(self.total_cores))
            has_sched_getaffinity = hasattr(os, "sched_getaffinity")
            for entry in selected:
                if has_sched_getaffinity:
                    try:
                        entry["affinity"] = sorted(os.sched_getaffinity(int(entry["pid"])))
                    except (OSError, PermissionError, ValueError):
                        entry["affinity"] = list(default_affinity)
                else:
                    entry["affinity"] = list(default_affinity)

            self._last_all_candidates = all_candidates
            self._last_results = selected
            self._last_results_complete = (
                top_n is None or len(all_candidates) <= len(selected)
            )
            return list(selected)


class ProcessSnapshotPublisher:
    """
    Thread-safe 1 Hz process snapshot publisher shared across Layer 1, Layer 2,
    and FocusOS daemon loops.

    Executes a single psutil.process_iter() sweep per 1 Hz tick, tracking per-PID
    CPU deltas from cpu_times() keyed by (pid, create_time) and maintaining an
    in-memory rolling 5-tick window for Layer 2 peak/average scoring.
    """

    def __init__(
        self,
        interval_sec: float = 1.0,
        window_ticks: int = 5,
        total_cores: Optional[int] = None,
    ):
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.interval_sec = float(interval_sec)
        self.window_ticks = max(1, int(window_ticks))
        self.total_cores = total_cores or multiprocessing.cpu_count() or 1
        self._latest_snapshot: Optional[dict] = None
        self._latest_mono: float = 0.0
        self._tick_seq: int = 0
        self._delta_tick_count: int = 0
        self._has_primed: bool = False
        self._thread: Optional[threading.Thread] = None
        self._stop_event: Optional[threading.Event] = None
        self._total_system_ram: int = 1
        self._rust_scanner = None
        self._using_rust_backend: bool = False

        try:
            import psutil
            self._total_system_ram = psutil.virtual_memory().total or 1
        except Exception:
            pass

    def _get_rust_scanner(self):
        if self._rust_scanner is None:
            self._rust_scanner = require_rust_kernel().RustProcScanner(
                proc_root="/proc",
                window_ticks=self.window_ticks,
                total_cores=self.total_cores,
                total_system_ram=max(0, int(self._total_system_ram)),
                clk_tck=_CLK_TCK,
                page_size=_PAGE_SIZE,
            )
        return self._rust_scanner

    def reset(self) -> None:
        """Clears cached baselines and rolling windows (primarily for isolated tests)."""
        with self._cond:
            if self._rust_scanner is not None:
                self._rust_scanner.reset()
            self._using_rust_backend = False
            self._latest_snapshot = None
            self._latest_mono = 0.0
            self._tick_seq = 0
            self._delta_tick_count = 0
            self._has_primed = False

    def is_running(self) -> bool:
        with self._lock:
            return bool(
                self._thread is not None
                and self._thread.is_alive()
                and (self._stop_event is None or not self._stop_event.is_set())
            )

    @property
    def tick_count(self) -> int:
        with self._lock:
            return self._tick_seq

    @property
    def delta_tick_count(self) -> int:
        with self._lock:
            return self._delta_tick_count

    def has_snapshot(self, max_age_sec: float = 5.0) -> bool:
        with self._lock:
            if self._latest_snapshot is None:
                return False
            return (time.monotonic() - self._latest_mono) <= max_age_sec

    def start(self, stop_event: Optional[threading.Event] = None) -> threading.Thread:
        """
        Primes the initial snapshot synchronously and starts the 1 Hz background
        publisher thread if not already running.
        """
        old_thread = None
        with self._lock:
            if self.is_running():
                return self._thread  # type: ignore[return-value]
            if self._thread is not None and not self._thread.is_alive():
                old_thread = self._thread
                self._thread = None

        if old_thread is not None:
            old_thread.join(timeout=0.5)

        with self._cond:
            if self.is_running():
                return self._thread  # type: ignore[return-value]
            self._stop_event = stop_event if stop_event is not None else threading.Event()
            if self._latest_mono == 0.0 or (time.monotonic() - self._latest_mono) > 5.0:
                if self._rust_scanner is not None:
                    self._rust_scanner.reset()
                self._using_rust_backend = False
                self._latest_snapshot = None
                self._tick_seq = 0
                self._delta_tick_count = 0
                self._has_primed = False

            # Synchronous baseline tick at t=0 so consumers have immediate Layer 1 counts
            start_mono = time.monotonic()
            self.tick(collect_layer1_status=True)

            thread = threading.Thread(
                target=self._run_loop,
                args=(self._stop_event, start_mono),
                name="cognios-proc-publisher",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return thread

    def stop(self, timeout: float = 2.0) -> None:
        thread = None
        with self._lock:
            if self._stop_event is not None:
                self._stop_event.set()
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _run_loop(self, stop_event: threading.Event, anchor_mono: float) -> None:
        next_deadline = anchor_mono + self.interval_sec
        while not stop_event.is_set():
            wait_sec = max(0.0, next_deadline - time.monotonic())
            if stop_event.wait(timeout=wait_sec):
                break
            try:
                self.tick(collect_layer1_status=True)
            except Exception:
                pass
            next_deadline += self.interval_sec
            now_mono = time.monotonic()
            if next_deadline < now_mono - self.interval_sec:
                next_deadline = now_mono + self.interval_sec

    def wait_for_delta_tick(self, stop_event: Optional[threading.Event] = None, timeout: float = 1.5) -> bool:
        """Waits until at least one CPU delta tick has been recorded or timeout expires."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._delta_tick_count < 1:
                if stop_event is not None and stop_event.is_set():
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=min(remaining, 0.1))
            return True

    def tick(self, *, now: Optional[float] = None, collect_layer1_status: bool = True) -> dict:
        """
        Executes a single /proc sweep updating (pid, create_time) CPU deltas,
        rolling 5-tick CPU/RAM windows, and Layer 1 process aggregates.
        """
        import psutil

        wall_now = time.time()

        with self._cond:
            if self._total_system_ram <= 1:
                try:
                    self._total_system_ram = psutil.virtual_memory().total or 1
                except Exception:
                    self._total_system_ram = 1

            scanner = self._get_rust_scanner()
            call_mono = float(now) if now is not None else time.monotonic()
            snapshot = scanner.tick(
                now=call_mono,
                collect_layer1_status=collect_layer1_status,
            )
            self._using_rust_backend = True
            self._tick_seq = int(snapshot["tick_seq"])
            self._delta_tick_count = int(snapshot["delta_tick_count"])
            self._has_primed = True
            self._latest_snapshot = snapshot
            self._latest_mono = float(snapshot["monotonic"])
            self._cond.notify_all()
            return dict(snapshot)

    def get_latest_snapshot(self, max_age_sec: Optional[float] = 5.0) -> Optional[dict]:
        """Returns a shallow copy of the latest snapshot if fresh, else None."""
        with self._lock:
            if self._latest_snapshot is None:
                return None
            if max_age_sec is not None and (time.monotonic() - self._latest_mono) > max_age_sec:
                return None
            snap = dict(self._latest_snapshot)
            snap["process_data"] = list(snap["process_data"])
            snap["num_threads"] = list(snap["num_threads"])
            snap["invol_by_pid"] = dict(snap["invol_by_pid"])
            return snap

    def get_layer2_snapshot(
        self,
        top_n: int = 15,
        include_top_ram_fds: bool = True,
    ) -> Tuple[List[dict], List[dict], dict]:
        """
        Builds Layer 2 top-CPU and top-RAM process lists from the rolling 5-tick
        in-memory window, reading num_fds() ONLY for the top-5 RAM processes.
        """
        with self._lock:
            rust_scanner = self._rust_scanner if self._using_rust_backend else None

        if rust_scanner is None:
            return [], [], {}  # no tick has run yet
        return rust_scanner.get_layer2_snapshot(
            top_n=top_n,
            include_top_ram_fds=include_top_ram_fds,
        )

    def get_focusos_processes(self, top_n: int = 20) -> List[dict]:
        """
        Returns deduplicated active processes with 2-second window cpu_percent and
        memory_rss_mb for FocusOS deterministic workload attribution (zero syscalls).
        """
        with self._lock:
            rust_scanner = self._rust_scanner if self._using_rust_backend else None

        if rust_scanner is None:
            return []  # no tick has run yet
        return rust_scanner.get_focusos_processes(top_n=top_n)


# Module singletons
_GLOBAL_PROCESS_MONITOR = ProcessMonitor()
_GLOBAL_PROCESS_PUBLISHER = ProcessSnapshotPublisher()


def get_process_monitor() -> ProcessMonitor:
    """Returns the singleton ProcessMonitor instance."""
    return _GLOBAL_PROCESS_MONITOR


def get_process_publisher() -> ProcessSnapshotPublisher:
    """Returns the singleton 1 Hz ProcessSnapshotPublisher instance."""
    return _GLOBAL_PROCESS_PUBLISHER


def sample_top_processes(top_n: int = 15) -> List[dict]:
    """Convenience helper to sample the top active system processes."""
    return _GLOBAL_PROCESS_MONITOR.sample(top_n=top_n)
