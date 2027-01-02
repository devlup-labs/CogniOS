"""Optional eBPF collector for run-queue latency: the time a task waits for a CPU.

Needs Linux, BCC's Python bindings and root (see collectors/README.md). If any of
these is missing, sample() returns None values and the daemon carries on.
"""

import logging

logger = logging.getLogger(__name__)

PERCENTILES = (50, 95, 99)
COLUMNS = {f"runq_latency_p{p}_us": "REAL" for p in PERCENTILES}

# state & 0xff == 0 means the task was still runnable when switched out
# (preempted tasks are reported with a higher bit set), so it is queued again.
BPF_PROGRAM = r"""
BPF_HASH(start, u32, u64, 65536);
BPF_HISTOGRAM(dist);

static inline void enqueue(u32 tid) {
    if (tid == 0)
        return;
    u64 ts = bpf_ktime_get_ns();
    start.update(&tid, &ts);
}

TRACEPOINT_PROBE(sched, sched_wakeup) {
    enqueue(args->pid);
    return 0;
}

TRACEPOINT_PROBE(sched, sched_wakeup_new) {
    enqueue(args->pid);
    return 0;
}

TRACEPOINT_PROBE(sched, sched_switch) {
    if ((args->prev_state & 0xff) == 0)
        enqueue(args->prev_pid);

    u32 tid = args->next_pid;
    u64 *ts = start.lookup(&tid);
    if (ts == 0)
        return 0;
    u64 delta_us = (bpf_ktime_get_ns() - *ts) / 1000;
    dist.increment(bpf_log2l(delta_us));
    start.delete(&tid);
    return 0;
}
"""


def percentile_from_log2(counts: dict, percentile: float):
    """Estimate a percentile from a BCC log2 histogram.

    Slot 1 holds the values 0-1 and slot n > 1 holds 2**(n-1) to 2**n - 1.
    The result is interpolated linearly inside the slot. None if empty.
    """
    total = sum(counts.values())
    if total <= 0:
        return None
    target = total * percentile / 100
    seen = 0
    for slot in sorted(counts):
        count = counts[slot]
        if count > 0 and seen + count >= target:
            low = 0 if slot <= 1 else 2 ** (slot - 1)
            high = 2 ** max(slot, 1)
            return low + (high - low) * (target - seen) / count
        seen += count
    return None


def _load_bpf():
    from bcc import BPF  # distro package, not on PyPI
    return BPF(text=BPF_PROGRAM)


class RunqLatencyCollector:
    """Reports the percentiles of the latencies seen since the previous sample()."""

    def __init__(self, loader=_load_bpf, log=logger):
        self._log = log
        self._previous = {}
        try:
            self._bpf = loader()
        except Exception as e:  # BCC raises plain Exception for most failures
            self._bpf = None
            self._log.warning(f"Run-queue latency collector disabled: {e}")

    def _read_counts(self) -> dict:
        return {k.value: v.value for k, v in self._bpf["dist"].items()}

    def sample(self) -> dict:
        empty = dict.fromkeys(COLUMNS)
        if self._bpf is None:
            return empty
        try:
            current = self._read_counts()
        except Exception as e:
            self._bpf = None
            self._log.warning(f"Run-queue latency collector stopped: {e}")
            return empty
        # The kernel histogram is cumulative; diffing avoids losing events
        # that would arrive between a read and a clear.
        delta = {slot: n - self._previous.get(slot, 0) for slot, n in current.items()}
        self._previous = current
        return {f"runq_latency_p{p}_us": percentile_from_log2(delta, p) for p in PERCENTILES}
