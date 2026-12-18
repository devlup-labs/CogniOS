"""Layer 2 process telemetry collection."""
import time
import psutil 


def collect_layer2_metrics(prev_states=None, top_n=15):
    if prev_states is None:
        prev_states = {}

    # CPU prime pass (t=0)
    # First cpu_percent call per Process object always returns 0.0 or a stale
    # cumulative rate. Discarding it gives the 5 sampling passes a clean 1-second
    # baseline each.
    for proc in psutil.process_iter(['pid']):
        try:
            proc.cpu_percent(interval=None)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    # 5 × 1-second CPU + RAM sampling
    cpu_samples = {}  # pid -> [cpu_percent, ...]
    ram_samples = {}  # pid -> [rss_mb, ...]
    for _ in range(5):
        time.sleep(1.0)
        for proc in psutil.process_iter(['pid']):
            try:
                pid = proc.pid
                cpu_samples.setdefault(pid, []).append(proc.cpu_percent(interval=None))
                try:
                    ram_samples.setdefault(pid, []).append(
                        round(proc.memory_info().rss / (1024 * 1024), 3)
                    )
                except (psutil.AccessDenied, AttributeError):
                    pass
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

    # Phase 2: Full metadata pass + aggregation
    current_time = time.time()
    current_states = {}
    processed_snapshots = []

    for proc in psutil.process_iter(['pid', 'ppid', 'name', 'status']):
        try:
            info = proc.info
            pid = info['pid']

            if pid not in cpu_samples:
                continue

            mem_info = proc.memory_info()

            try:
                open_fds = proc.num_fds()
            except (psutil.AccessDenied, AttributeError):
                open_fds = 0

            current_states[pid] = {'timestamp': current_time}

            cpu_s = cpu_samples[pid]
            cpu_avg = round(sum(cpu_s) / len(cpu_s), 2)
            cpu_peak = round(max(cpu_s), 2)
            cpu_score = round(0.6 * cpu_peak + 0.4 * cpu_avg, 2)

            ram_s = ram_samples.get(pid, [])
            if ram_s:
                ram_avg = round(sum(ram_s) / len(ram_s), 3)
                ram_peak = round(max(ram_s), 3)
                ram_score = round(0.6 * ram_peak + 0.4 * ram_avg, 3)
                rss_mb_now = ram_s[-1]
            else:
                rss_mb_now = round(mem_info.rss / (1024 * 1024), 3)
                ram_avg = ram_peak = ram_score = rss_mb_now

            processed_snapshots.append({
                'pid': pid,
                'ppid': info['ppid'],
                'name': info['name'] or 'Unknown',
                'status': info['status'] or 'unknown',
                'cpu_peak': cpu_peak,
                'ram_peak': ram_peak,
                'open_fds': open_fds,
                'cpu_score': cpu_score,
                'ram_score': ram_score,
            })

        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    top_cpu = sorted(processed_snapshots, key=lambda x: x['cpu_score'], reverse=True)[:top_n]
    top_mem = sorted(processed_snapshots, key=lambda x: x['ram_score'], reverse=True)[:top_n]

    return top_cpu, top_mem, current_states
