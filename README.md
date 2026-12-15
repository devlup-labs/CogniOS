# CogniOS

CogniOS watches your Linux machine, spots when something is slowing it down, explains why, and nudges the right programs to the front. It reads kernel stats once a second, flags unusual behaviour with models trained per kind of workload, and raises the priority of the programs you're using while you compile or play. A 30-minute recorder can tell you what happened before a crash. It runs in user space, with no kernel patches.

> Non-commercial student project by [DevlUp Labs](https://github.com/devlup-labs), IIT Jodhpur. See the notice at the end.

| | |
|---|---|
| ![System Overview tab: CPU, RAM, disk and network, with a process list](docs/media/system-overview.png) | ![OS Doctor tab: anomaly index and the processes using the most resources](docs/media/os-doctor.png) |
| System Overview | OS Doctor |
| ![FocusOS tab: a compile detected, with the processes it attributed it to](docs/media/focusos.png) | ![BlackBox tab: heartbeat, rolling buffer and a Z-score chart](docs/media/blackbox.png) |
| FocusOS | BlackBox |

*Screenshots from the dashboard on my laptop while about a dozen `gcc` jobs were compiling. One process name is blacked out.*

## Team and my part

CogniOS is a team project at DevlUp Labs; the people who built it are on the [contributors page](https://github.com/devlup-labs/CogniOS/graphs/contributors) of the main repository. This is my fork. I built FocusOS: the workload classifier, the rule engine that decides which processes belong to a workload, the state machine, and the code that changes and restores priorities (`focusos/`). The install commands below point to the team's main repository.

## What it does

The daemon runs four parts, and the dashboard has a tab for each.

- **Collectors** sample the kernel every second: CPU, memory, disk and network, Pressure Stall Information from `/proc/pressure`, page faults from `/proc/vmstat`, TCP retransmissions and temperatures, plus CPU, memory, file descriptors and thread counts for the busiest processes. Everything goes into SQLite databases in WAL mode.
- **FocusOS** works out what you're doing (idle, browsing, coding, compiling, media processing, gaming or a video call) by combining an XGBoost model with rules that match process names. When a workload has held for three cycles and the CPU is busy, it lowers the `nice` value of the programs you're using and raises it for background noise. When the workload ends it puts every priority back, and it records the changed processes on disk so it can restore them even after a crash.
- **OS Doctor** looks for unusual behaviour with an Isolation Forest trained for each kind of workload, so a busy CPU while gaming doesn't count as an anomaly but the same load while idle does. It then explains the worst offender in plain words, using Groq's API when you've set a key and a rule-based fallback when you haven't.
- **BlackBox** keeps the last 30 minutes of telemetry in a rolling buffer, notices when the machine froze, lost power or ran out of memory by checking heartbeat gaps and `journalctl`, and shows a timeline of what moved away from normal before that. You can also ask it questions about an incident.

OS Doctor has four models (idle, browsing, coding and gaming). FocusOS recognises seven workloads, so compiling and media processing use the coding model, and video calls use the browsing model.

## Architecture

```mermaid
graph TD
    subgraph SystemLayer[Linux System Layer]
        PROC["/proc Filesystem & PSI"]
        PS["psutil Metrics"]
    end

    subgraph DaemonLayer[CogniOS Background Daemon]
        COL["Telemetry Collectors (Layer 1 & Layer 2)"]
        DB[("SQLite WAL Databases")]
    end

    subgraph EngineLayer[Engines]
        FO["FocusOS (XGBoost & nice optimizer)"]
        OD["OS Doctor (Isolation Forest detector)"]
        BB["BlackBox (30 min rolling buffer)"]
    end

    subgraph AILayer[Explanations & alerts]
        GROQ["Groq API (root-cause & crash explanations)"]
        NOTIF["Desktop notifications (notify-send)"]
    end

    subgraph UILayer[User Interface]
        DASH["Dashboard (browser & PySide6 desktop)"]
    end

    PROC --> COL
    PS --> COL
    COL --> DB

    DB --> FO
    DB --> OD
    DB --> BB

    FO --> OD
    OD --> GROQ
    BB --> GROQ
    FO --> NOTIF
    OD --> NOTIF

    DB --> DASH
    GROQ --> DASH
```

### How FocusOS decides

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> OBSERVING: a workload shows up
    OBSERVING --> CONFIRMED: same workload for 3 cycles in a row
    CONFIRMED --> OPTIMIZED: priorities changed
    OPTIMIZED --> RESTORING: workload changes or the machine goes idle
    RESTORING --> OBSERVING: a workload is still running
    RESTORING --> IDLE: CPU stays under 10%
```

The thresholds (3 cycles, 10% idle CPU, 35% CPU before it touches priorities, a 45-second gap between policy changes) are in `config.py`.

## Modules

### Collectors (`collectors/`)
- `layer1_system.py` samples CPU usage and frequency, context switches, memory and swap, `/proc/pressure/{cpu,memory,io}`, `/proc/vmstat` (major faults, direct reclaim, swap in and out), disk throughput and latency, TCP retransmissions and thermal zones, plus how fast each is changing.
- `layer2_process.py` tracks per-process CPU and RSS peaks, open file descriptors, thread counts and moving-average baselines.

### OS Doctor (`os_doctor/`)
- `i_forest_predict.py` switches between the four trained Isolation Forest models and their `RobustScaler` baselines, depending on the workload FocusOS reports.
- `llm_layer.py` and `rule_diagnosis.py` take the worst process (by CPU or memory peak) and the metrics that moved furthest from normal, and ask Groq (`llama-3.3-70b-versatile`) for a cause and a fix. With no key, or offline, `rule_diagnosis.py` does the same job with fixed rules.

### FocusOS (`focusos/`)
- `models/classifier.py` and `rules/rule_engine.py` combine the XGBoost model with process-name rules.
- `state_manager.py` and `optimisation.py` run the state machine above, change `nice` values (`-10` to `-5` for the programs you're using, `+5` to `+7` for background ones) and roll them all back when the workload ends or you press Emergency Stop.

### BlackBox (`blackbox/`)
- `recorder.py` is the rolling 30-minute buffer in `blackbox/blackbox.db`; older rows are deleted as it goes.
- `heartbeat.py` and `replay.py` detect an unclean shutdown on the next start.
- `nl_query.py` answers questions about an incident through Groq.

### Dashboard (`dashboard/`)
Four tabs: System Overview (live CPU, memory, disk, network and top processes), OS Doctor (alerts, a process list with risk levels, and the explanation for each), FocusOS (current workload, how sure it is, and the priority changes it made) and BlackBox (a timeline you can scrub back 5, 15 or 30 minutes, the Z-score chart and the questions box).

## Repository Structure

```text
CogniOS/
├── blackbox/                   # 30-minute rolling recorder and crash replay
│   ├── heartbeat.py            # Daemon heartbeat tracking & unclean shutdown detection
│   ├── nl_query.py             # Groq LLM crash narrative & interactive forensic Q&A
│   ├── recorder.py             # Circular SQLite WAL telemetry writer (30-min window)
│   └── replay.py               # Post-crash timeline reconstruction & statistical summary
├── collectors/                 # Multi-layer Linux telemetry collectors
│   ├── layer1_system.py        # 1s system, /proc/pressure (PSI), /proc/vmstat & thermal metrics
│   ├── layer2_process.py       # Per-process CPU/RAM peaks, FD gradients & EMA baselines
│   ├── cpu_topology.py         # CPU core/thread topology inspection
│   ├── process_monitor.py      # Top-process snapshot helper
│   └── system_cpu.py           # Aggregate CPU utilization helper
├── dashboard/                  # Streamlit + Plotly UI and PySide6 desktop shell
│   ├── app.py                  # Main entry point, responsive CSS, sidebar & modal dialogs
│   ├── data_provider.py        # Non-blocking SQLite data layer & Z-score/forensic builders
│   ├── desktop.py              # Native PySide6 (QWebEngineView) desktop application wrapper
│   └── views/                  # Modular dashboard tabs
│       ├── system_overview.py  # System Overview tab
│       ├── os_doctor_view.py   # OS Doctor AI tab
│       ├── focusos_view.py     # FocusOS Engine tab
│       └── blackbox_view.py    # BlackBox Recorder tab
├── focusos/                    # Workload classification & dynamic nice priority optimization
│   ├── models/                 # 7-class XGBoost classifier (classifier.py & models_saved/*.json)
│   ├── rules/                  # Process vocabulary (process_vocab.py) & rule_engine.py
│   ├── attribution.py          # Per-process CPU/RAM workload attribution
│   ├── feature_engineer.py     # 30s rolling window -> 22-feature statistical vector
│   ├── kernel.py               # Required Linux Rust PyO3 runtime bridge
│   ├── llm_explainer.py        # Natural-language workload explanation builder
│   ├── sliding_window.py       # Indexed SQLite WAL window reader
│   ├── state_manager.py        # 4-state workload lifecycle state machine
│   ├── policy.py               # Per-workload nice priority policies
│   ├── optimisation.py         # Safe os.setpriority execution & rollback engine
│   └── process_state.py        # Persistent tracking of modified PIDs for crash-safe rollback
├── os_doctor/                  # Workload-aware anomaly detection & AI root-cause engine
│   ├── models/                 # Trained Isolation Forest & RobustScaler per workload (0..3)
│   ├── alerts_db.py            # SQLite WAL interface for alerts
│   ├── featuring.py            # 24-feature extraction, RobustScaler & session warm-up guards
│   ├── os_doctor_db.py         # sqlite3 training collector & Linux baseline seeder (0..3)
│   ├── i_forest_train.py       # Validated sqlite3 Isolation Forest & RobustScaler trainer
│   ├── i_forest_predict.py     # Continuous workload-adaptive anomaly detection loop
│   ├── llm_layer.py            # LLM root-cause diagnosis & alerts.db diagnoses writer
│   └── rule_diagnosis.py       # Deterministic IQR baseline-deviation fallback engine
├── rust/focusos_kernel/        # Required PyO3 Rust runtime kernel for Linux hot paths
├── utils/                      # Shared process and system helpers
├── tests/                      # Automated unit & code-health test suite
├── cognios_as_daemon.py        # Concurrent background daemon orchestrating worker threads
├── main.py                     # Unified launcher (--ui desktop | --ui browser | --profile-overhead)
├── overhead.py                 # CLI latency & memory overhead profiler for OS Doctor & FocusOS
├── check_requirements.py       # Startup environment & dependency verifier
├── logging_utils.py            # Rotating structured logger setup
├── notifier.py                 # Desktop notification dispatcher (notify-send)
├── config.py                   # Centralized thresholds, paths & runtime overrides
├── db.py                       # Core SQLite WAL schema and telemetry helpers
├── install.sh                  # Automated Linux system installer (/opt/cognios + systemd + cognios CLI)
├── uninstall.sh                # Linux uninstaller with optional backup/purge
└── requirements.txt            # Python package dependencies
```

## Limits

- Linux only. It reads `/proc`, PSI, cgroups and systemd, so it won't run on macOS or Windows.
- Changing a priority takes `CAP_SYS_NICE`, which root has. Without it FocusOS tries a systemd user cgroup and otherwise only advises. When I ran it from source as a normal user, it detected a compile and reached the OPTIMIZED state, but I saw no `nice` values change.
- With a Groq key set, process names and system metrics are sent to Groq to get explanations. Leave the key out and OS Doctor uses its rule-based fallback.
- Tested on Ubuntu 26.04 with kernel 7.0 under Wayland, and nowhere else so far.
- Measured with `main.py --profile-overhead` over 15 seconds on that machine (Ryzen 7 7435HS): the daemon used about 3% of one core and about 230 MB of memory.

## Getting Started

> **Platform support:** CogniOS supports Linux only. macOS and Windows are not supported because live telemetry, scheduling, and diagnostics depend on Linux `/proc`, PSI, cgroups, and systemd interfaces. Python 3.11+ and a Rust toolchain (`cargo` and `rustc`) are required. The launchers build and verify the Rust kernel before starting CogniOS.

### Option 1: One-command install (recommended)

This sets up `/opt/cognios` with its own Python virtual environment, the `cognios` command, a desktop launcher and a `systemd` user service:

```bash
curl -fsSL https://raw.githubusercontent.com/devlup-labs/CogniOS/main/install.sh \
  | sudo env COGNIOS_REPO=devlup-labs/CogniOS bash
```

Or if you have already cloned the repository locally:

```bash
git clone https://github.com/devlup-labs/CogniOS.git
cd CogniOS
sudo bash install.sh
```

> Run the installer with `sudo` from your normal user account (not a root login) so the service and database files are owned by your user.
> The installer installs or verifies the Rust toolchain, builds the required `focusos_kernel` extension with pinned Maturin, and stops with a clear error if the kernel cannot be imported.

#### CLI Commands

```bash
cognios                    # Launch the dashboard in your default browser
cognios --ui browser       # Explicitly open the dashboard in your browser
cognios --ui desktop       # Launch optional PySide6 desktop shell (`pip install ".[desktop]"`)
cognios profile            # Benchmark OS Doctor startup & per-tick latency overhead
cognios start              # Start the background daemon service
cognios stop               # Stop the background daemon service
cognios restart            # Restart the background daemon service
cognios status             # Check daemon service status
cognios logs               # Tail live daemon logs
cognios update             # Pull latest changes and restart daemon
cognios uninstall          # Uninstall CogniOS (backs up databases & .env)
cognios uninstall --purge  # Uninstall and remove all data
```

---

### Option 2: Run from source

#### 1. Clone the Repository

```bash
git clone https://github.com/devlup-labs/CogniOS.git
cd CogniOS
```

#### 2. Configure the environment (optional, for AI explanations)

Create a `.env` file in the project root (or configure it directly from the **Sidebar -> Config -> AI & LLM Settings** dialog inside the dashboard):

```env
GROQ_API_KEY=gsk_your_groq_api_key_here
GROQ_MODEL=llama-3.3-70b-versatile
```

#### 3. Start the daemon and the UI

CogniOS separates the **background telemetry daemon** from the **dashboard UI**:

```bash
# Creates .venv, installs Python dependencies, builds the locked release Rust
# kernel with maturin>=1.7,<2, verifies it, and launches the browser UI.
./start.sh
```

For development with separate daemon and UI terminals, prepare the same verified environment first:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt 'maturin>=1.7,<2'
VIRTUAL_ENV="$PWD/.venv" .venv/bin/maturin develop --locked --release \
  --manifest-path rust/focusos_kernel/Cargo.toml
PYTHONPATH="$PWD" .venv/bin/python -c \
  "import focusos_kernel; from focusos.kernel import is_rust_kernel_active; assert is_rust_kernel_active()"

# Terminal 1: Start the background telemetry, FocusOS, BlackBox & OS Doctor daemon
.venv/bin/python cognios_as_daemon.py

# Terminal 2: Launch the UI (opens in default web browser)
.venv/bin/python main.py --ui browser
# Or launch the optional native Qt desktop shell (requires: pip install ".[desktop]"):
.venv/bin/python main.py --ui desktop
# Or benchmark OS Doctor latency and memory overhead from the CLI:
.venv/bin/python main.py --profile-overhead
```

> **Tip:** You can also start and stop `cognios_as_daemon.py` directly from the **DAEMON RUNNING / SYSTEM IDLE** toggle button at the bottom of the dashboard sidebar, or immediately halt all background workers and roll back process priorities using the **Emergency Stop** button.

---

## Running Tests

```bash
RUSTFLAGS="-D warnings" cargo test --manifest-path rust/focusos_kernel/Cargo.toml
VIRTUAL_ENV="$PWD/.venv" .venv/bin/maturin develop --locked --release \
  --manifest-path rust/focusos_kernel/Cargo.toml
.venv/bin/pytest -q
.venv/bin/python -W error::ResourceWarning -m unittest discover -s tests -q
```

---

## License

This project is released under the **MIT License**.

---
>
> CogniOS is a **non-commercial student educational project** developed within [DevlUp Labs](https://github.com/devlup-labs), an open-source society at IIT Jodhpur, India. This repository is kept as a record of academic work.
>
> This project has **no affiliation with, and is not endorsed by or connected to, [cognios.ai](https://cognios.ai) or its owner**. The name is used here solely to identify this student project and not for any commercial product or service.
