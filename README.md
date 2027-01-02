# CogniOS

[![tests](https://github.com/devlup-labs/CogniOS/actions/workflows/tests.yml/badge.svg)](https://github.com/devlup-labs/CogniOS/actions/workflows/tests.yml)
[![CodeQL](https://github.com/devlup-labs/CogniOS/actions/workflows/codeql.yml/badge.svg)](https://github.com/devlup-labs/CogniOS/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
[![Discord](https://img.shields.io/badge/chat-Discord-5865F2?logo=discord&logoColor=white)](https://discord.gg/Y26FAsynyB)
[![good first issues](https://img.shields.io/github/issues/devlup-labs/CogniOS/good%20first%20issue?label=good%20first%20issues)](https://github.com/devlup-labs/CogniOS/labels/good%20first%20issue)

**Your laptop is slow. CogniOS tells you why, and fixes what it can.**

It watches your Linux machine every second, works out what you are doing, spots what is going wrong, and keeps a 30-minute recording so you can look back after a crash.

![CogniOS dashboard showing live CPU, memory, disk and network use during a C build](docs/images/overview.png)

| OS Doctor: what is wrong? | FocusOS: what are you working on? | BlackBox: what just happened? |
| :---: | :---: | :---: |
| [![OS Doctor view with the anomaly index and top resource users](docs/images/os-doctor.png)](docs/images/os-doctor.png) | [![FocusOS view detecting a compilation workload](docs/images/focusos.png)](docs/images/focusos.png) | [![BlackBox view with the 30-minute recording timeline](docs/images/blackbox.png)](docs/images/blackbox.png) |

**[Install it](#getting-started)** · **[Roadmap](docs/ROADMAP.md)** · **[Contribute](#contributing)** · **[Easy first issues](https://github.com/devlup-labs/CogniOS/labels/good%20first%20issue)** · **[Chat on Discord](https://discord.gg/Y26FAsynyB)**

### Intelligent OS Observability, Anomaly Diagnosis, Dynamic Workload Prioritization & Crash Forensics Platform

> **CogniOS** is an AI-assisted Linux system observability and adaptive workload optimization platform that operates entirely in user space without kernel patches. It combines 1-second `/proc` + Pressure Stall Information (PSI) telemetry, workload-aware **Isolation Forest** anomaly detection, **XGBoost + Deterministic Rule Engine** process prioritization (`nice` scheduling with automatic state rollback), a 30-minute **BlackBox** flight recorder with Z-score causal chains, and **Groq LLM** natural-language root-cause synthesis.

---

## Overview

Modern operating systems expose vast amounts of telemetry (`/proc/stat`, `/proc/vmstat`, `/proc/pressure/*`, `/proc/[pid]/*`), yet traditional monitoring tools only display raw counters—leaving users to correlate spikes, diagnose slowdowns, and manually adjust process priorities.

**CogniOS** closes this loop through a unified, modular daemon and interactive dashboard:

1. **Collects** multi-layer system and per-process telemetry every second into concurrent SQLite WAL databases.
2. **Classifies** the active user workload (`IDLE`, `BROWSING`, `CODING`, `COMPILATION`, `MEDIA_PROCESSING`, `GAMING`, `VIDEO_CALL`) using a Deterministic Rule Engine, assisted by an **XGBoost** classifier for `idle`, `browsing`, `coding` and `video_call`.
3. **Optimizes** scheduling responsiveness under CPU contention by dynamically adjusting Linux `nice` values (`-10` to `+7`) for foreground vs. background processes and automatically restoring original priorities when the workload finishes. It only makes changes it is allowed to undo (see [Privileges](#privileges-for-focusos)).
4. **Diagnoses** abnormal system behavior using workload-specific **Isolation Forest** models (`RobustScaler` IQR baselines across 24 kernel & PSI features) paired with **Groq LLM** root-cause analysis and rate-limited desktop notifications.
5. **Records** a rolling 30-minute **BlackBox** flight recorder with heartbeat crash detection, Z-score anomaly timelines, causal forensic chains, and interactive AI post-mortem synthesis.

---

## Key Features

- **Dual-Layer Linux Telemetry Collector**: 1-second system-wide metrics (`layer1_system.py`) including Linux Pressure Stall Information (`/proc/pressure/cpu`, `memory`, `io`), `/proc/vmstat` page faults & direct reclaim, TCP retransmissions, thermal sensors, and top process peak/gradient tracking (`layer2_process.py`).
- **OS Doctor (Workload-Aware Anomaly Detection & AI Triage)**: Per-workload **Isolation Forest** baselines (`browsing`, `coding`, `gaming` ship pre-trained; `idle` is trained locally) over 24 engineered features, with **Groq API** root-cause explanations and a deterministic fallback when no LLM is configured.
- **FocusOS (Adaptive Workload Classification & Scheduling Engine)**: Hybrid **XGBoost** + deterministic attribution engine with a state machine (`IDLE -> OBSERVING -> CONFIRMED -> OPTIMIZED -> RESTORING`), safety-gated Linux `nice` priority boosting/throttling, and crash-safe priority rollback (`process_state_registry` table).
- **BlackBox Recorder (30-Minute Flight Recorder & Crash Forensics)**: Circular SQLite WAL buffer (`blackbox.db`) with daemon heartbeat tracking, systemd journal crash correlation, Z-score (`σ`) anomaly detection, causal event chain reconstruction, and interactive **Groq AI Synthesis**.
- **Responsive Unified Dashboard (Browser & Native Desktop Shell)**: Cyberpunk dark UI built with **Streamlit** + **Plotly** and wrapped in a native **PySide6 (`QWebEngineView`)** desktop application (`main.py --ui desktop` or `--ui browser`), fully responsive across full-screen and tiled Wayland/X11 window managers.
- **Smart Desktop Notifications**: Rate-limited `notify-send` alerts for critical resource thresholds, FocusOS priority adjustments, unexpected crash recoveries, and OS Doctor anomaly diagnoses.

---

## Architecture

```text
+-----------------------------------------------------------------------+
|                          LINUX SYSTEM LAYER                           |
|            /proc Filesystem (stat, vmstat, PSI)  |  psutil            |
+------------------------------------+----------------------------------+
                                     | 1s Telemetry Stream
                                     v
+-----------------------------------------------------------------------+
|                       COGNIOS BACKGROUND DAEMON                       |
|             Layer 1 System Collector  &  Layer 2 Process Collector    |
|                                    |                                  |
|                                    v                                  |
|      SQLite WAL Databases (cognios_telemetry | alerts | blackbox)     |
+-----------+------------------------+------------------------+---------+
            |                        |                        |
            v                        v                        v
+-----------------------+  +-----------------------+  +-----------------+
|    FocusOS Engine     |  |     OS Doctor AI      |  | BlackBox Engine |
|  XGBoost + Rule Attr  |->|   Workload-Specific   |  |  30m Circular   |
|  Linux Nice Priority  |  |   Isolation Forests   |  |  Flight Buffer  |
+-----------+-----------+  +-----------+-----------+  +--------+--------+
            |                          |                       |
            |                          +-----------+-----------+
            |                                      |
            v                                      v
+-----------------------+              +--------------------------------+
| Desktop Notifications |              |         Groq Cloud LLM         |
|     (notify-send)     |              |  Root-Cause & Crash Synthesis  |
+-----------------------+              +---------------+----------------+
                                                       |
                                                       v
+-----------------------------------------------------------------------+
|                       UNIFIED COGNIOS DASHBOARD                       |
|          Streamlit Browser UI  &  Native PySide6 Desktop Shell        |
+-----------------------------------------------------------------------+
```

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

    subgraph EngineLayer[Intelligent Engines]
        FO["FocusOS Engine (XGBoost & Nice Optimizer)"]
        OD["OS Doctor AI (Isolation Forest Detector)"]
        BB["BlackBox Recorder (30m Rolling Buffer)"]
    end

    subgraph AILayer[AI & Alerting]
        GROQ["Groq LLM API (Root-Cause & Forensic Synthesis)"]
        NOTIF["Desktop Notifications (notify-send)"]
    end

    subgraph UILayer[User Interface]
        DASH["Unified Dashboard (Browser & PySide6 Desktop)"]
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

---

## Core Modules

### 1. Collectors (`collectors/`)
Gathers low-overhead telemetry directly from the Linux kernel and `psutil`:
- **Layer 1 (`collectors/layer1_system.py`)**: Samples CPU usage, frequency deviation, context switches, memory/swap usage, `/proc/pressure/{cpu,memory,io}` (`avg10`/`avg60`), `/proc/vmstat` (`pgmajfault`, direct reclaim, swap in/out), disk throughput & I/O latency, TCP retransmission rate, thermal zones, and first-order temporal gradients.
- **Layer 2 (`collectors/layer2_process.py`)**: Tracks per-process CPU peaks, RSS memory peaks, open file descriptor counts, thread counts, and exponential moving average (EMA) baselines.

### 2. OS Doctor (`os_doctor/`)
Detects and explains performance anomalies relative to the user's current activity:
- **Workload-Specific Isolation Forests (`i_forest_predict.py`)**: Dynamically switches between Isolation Forest models and `RobustScaler` baselines (`idle`, `browsing`, `coding`, `gaming`) based on FocusOS's live workload classification. `browsing`, `coding` and `gaming` are committed; train `idle` (or retrain any baseline on your own machine) with `collect_training.py` and `i_forest_train.py` — see [`os_doctor/README.md`](os_doctor/README.md). A missing baseline falls back to `coding`.
- **LLM Diagnosis with Rule-Based Fallback (`llm_layer.py`)**: Correlates the worst-offending process (`CPU peak %` or `RAM peak MB`) with the most deviant system metrics (in IQR units) and asks **Groq** (then Gemini) for a root cause and remediation. Severity and confidence are computed deterministically; if no LLM is reachable, the explanation is built from the measured values alone.

### 3. FocusOS (`focusos/`)
Classifies active workloads and adapts Linux process scheduling priorities:
- **Hybrid Classification (`models/classifier.py`, `rules/rule_engine.py`)**: Deterministic process-signature attribution covers all seven workloads (`COMPILATION`, `CODING`, `GAMING`, `MEDIA_PROCESSING`, `VIDEO_CALL`, `BROWSING`, `IDLE`). An **XGBoost** model over 22 telemetry features (classes: `idle`, `browsing`, `coding`, `video_call`) adds evidence and takes over only when no process signature is strong.
- **Safety-Gated State Machine (`state_manager.py`, `optimisation.py`)**: Requires consecutive persistence cycles (`OBSERVING -> CONFIRMED`) and CPU contention (≥35%) before adjusting process `nice` values (`-10` to `-5` for foreground toolchains; `+3` to `+7` for background noise). Automatically rolls back all modified PIDs on workload exit, daemon shutdown or Emergency Stop.

### 4. BlackBox Recorder (`blackbox/`)
Acts as the system's flight recorder for crash recovery and post-mortem forensics:
- **Rolling 30-Minute Telemetry Buffer (`recorder.py`)**: Maintains a high-speed circular buffer in `blackbox/blackbox.db` (SQLite WAL mode), automatically pruning records older than 30 minutes.
- **Heartbeat & Crash Detector (`heartbeat.py`, `replay.py`)**: Detects unexpected system freezes, power loss, or OOM kills on startup by checking heartbeat gaps and `journalctl` kernel/system logs.
- **Forensic Causal Chain & Groq Synthesis**: Computes live Z-score (`σ`) anomaly series against rolling CPU/RAM baselines, reconstructs chronological T-minus event chains, and answers natural-language forensic queries via Groq AI.

### 5. Unified Dashboard (`dashboard/`)
Interactive cyber-observability interface with 4 specialized views:
- **`system_overview.py`**: Real-time CPU, RAM, Disk I/O, Network throughput, thermal gauges, and top resource-consuming processes.
- **`os_doctor_view.py`**: Live anomaly alert stream, severity filtering, interactive PID heatmap tiles, and AI root-cause inspector.
- **`focusos_view.py`**: Active workload state banner, ML confidence radar, CPU/RAM attribution gauges, and live `nice` scheduling adjustment logs.
- **`blackbox_view.py`**: Interactive 30-minute timeline scrubber (`Live`, `-5m`, `-15m`, `-30m`), Z-Score (`σ`) anomaly chart, forensic causal chain, and Groq AI Synthesis terminal.

---

## Repository Structure

```text
CogniOS/
├── blackbox/                   # 30-minute rolling flight recorder & crash replay engine
│   ├── heartbeat.py            # Daemon heartbeat tracking & unclean shutdown detection
│   ├── nl_query.py             # Groq natural-language forensic Q&A over recorded telemetry
│   ├── recorder.py             # Circular SQLite WAL telemetry writer (30-min window)
│   └── replay.py               # Post-crash timeline reconstruction & statistical summary
├── collectors/                 # Multi-layer Linux telemetry collectors
│   ├── layer1_system.py        # 1s system, /proc/pressure (PSI), /proc/vmstat & thermal metrics
│   └── layer2_process.py       # Per-process CPU/RAM peaks, FD gradients & EMA baselines
├── dashboard/                  # Unified Streamlit + Plotly UI & PySide6 desktop shell
│   ├── app.py                  # Main entry point, responsive CSS, sidebar & modal dialogs
│   ├── data_provider.py        # Non-blocking SQLite data layer & Z-score/forensic builders
│   ├── desktop.py              # Native PySide6 (QWebEngineView) desktop application wrapper
│   └── views/                  # Modular dashboard tabs
│       ├── system_overview.py  # System Overview tab
│       ├── os_doctor_view.py   # OS Doctor AI tab
│       ├── focusos_view.py     # FocusOS Engine tab
│       └── blackbox_view.py    # BlackBox Recorder tab
├── focusos/                    # Workload classification & dynamic nice priority optimization
│   ├── models/                 # Trained XGBoost workload classifier & feature encoders
│   ├── rules/                  # Deterministic process-signature attribution rules
│   ├── state_manager.py        # Workload lifecycle state machine (persistence, cooldown)
│   ├── policy.py               # Per-workload nice priority policies
│   ├── optimisation.py         # Privilege-aware nice/affinity/ionice changes
│   └── process_state.py        # Persistent tracking of modified PIDs for crash-safe rollback
├── os_doctor/                  # Workload-aware anomaly detection & AI root-cause engine
│   ├── models/                 # Trained Isolation Forest & RobustScaler per workload
│   ├── featuring.py            # 24-feature extraction & scaling pipeline
│   ├── i_forest_predict.py     # Continuous workload-adaptive anomaly detection loop
│   ├── llm_layer.py            # LLM root-cause diagnosis, rule-based fallback & cooldown cache
│   ├── collect_training.py     # Record training rows for one workload baseline
│   ├── i_forest_train.py       # Train Isolation Forest baselines
│   └── alerts_db.py            # SQLite WAL interface for alerts and diagnoses
├── docs/                       # Roadmap / project ideas and reports
├── tests/                      # Unit test suite (run in CI on every PR)
├── cognios_as_daemon.py        # Concurrent background daemon orchestrating all 6 worker threads
├── main.py                     # Unified launcher (--ui desktop | --ui browser)
├── notifier.py                 # Desktop notification dispatcher (notify-send)
├── config.py                   # Centralized thresholds, paths & runtime overrides
├── db.py                       # Core SQLite WAL schema and telemetry helpers
├── install.sh                  # Automated Linux system installer (/opt/cognios + systemd)
├── uninstall.sh                # Linux uninstaller with optional backup/purge
└── requirements.txt            # Python package dependencies
```

---

## Technology Stack

| Layer | Technology |
| :--- | :--- |
| **Core Language** | Python 3.11+ |
| **OS & Kernel Telemetry** | Linux `/proc` (`stat`, `vmstat`, `pressure/*`, `net/snmp`), `psutil` |
| **Storage Engine** | SQLite 3 in Write-Ahead Logging (`WAL`) mode |
| **Workload Classification** | XGBoost, scikit-learn, Deterministic Rule Attribution |
| **Anomaly Detection** | Workload-Specific Isolation Forests & `RobustScaler` (scikit-learn, joblib) |
| **AI Explainability & Synthesis** | Groq Cloud API (model set by `GROQ_MODEL`) with Gemini fallback and a no-LLM rule-based fallback |
| **Frontend & Desktop UI** | Streamlit, Plotly, PySide6 (`QtWebEngineWidgets`) |
| **System Integration** | `systemd` user service, `os.setpriority`, `libnotify` (`notify-send`) |

---

## Getting Started

> **Platform support:** CogniOS is **Linux-only** because it reads Linux kernel interfaces
> (`/proc`, `/proc/pressure/*`, `/sys`). On Windows, run it inside **WSL2** (Ubuntu
> recommended). Native Windows and macOS are not supported; `main.py` exits with a clear
> message on those platforms.

### Option 1: One-Command Linux Installation (Recommended)

Install the complete CogniOS project (`/opt/cognios`, isolated Python virtual environment, `cognios` CLI, desktop launcher, and `systemd` user daemon service) with a single `curl` command:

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

For unattended installs, set `COGNIOS_START_DAEMON=1` to start the daemon without asking or `COGNIOS_START_DAEMON=0` to skip it (e.g. `sudo COGNIOS_START_DAEMON=0 bash install.sh`). Without a terminal to ask on, the installer leaves the daemon stopped; start it later with `cognios start`.

#### CLI Commands

```bash
cognios                    # Launch the native desktop UI (default)
cognios --ui browser       # Launch the dashboard in your browser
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

### Option 2: Run from Source (Development Mode)

#### 1. Clone the Repository

```bash
git clone https://github.com/devlup-labs/CogniOS.git
cd CogniOS
```

#### 2. Configure Environment (Optional for AI Synthesis)

Create a `.env` file in the project root (or configure it directly from the **Sidebar -> Config -> AI & LLM Settings** dialog inside the dashboard):

```env
GROQ_API_KEY=gsk_your_groq_api_key_here
# Optional: any chat model available on your Groq account (default is set in config.py)
GROQ_MODEL=llama-3.3-70b-versatile
```

Everything works without a key: OS Doctor then explains anomalies from the measured values, and only the BlackBox natural-language Q&A is unavailable.

#### 3. Start the Daemon and UI

CogniOS separates the **background telemetry daemon** from the **dashboard UI**:

```bash
python3 -m venv .venv          # needs Python 3.11+ (on Ubuntu 22.04: sudo apt install python3.11 python3.11-venv, then python3.11 -m venv .venv)
source .venv/bin/activate
pip install -r requirements.txt

# Terminal 1: Start the background telemetry, FocusOS, BlackBox & OS Doctor daemon
python cognios_as_daemon.py

# Terminal 2: Launch the UI (native Qt desktop window by default, or browser)
python main.py --ui desktop
# Or open in your default web browser:
python main.py --ui browser

# If dependencies are missing later, explicitly install them:
python main.py --install-deps
# Or launch in browser mode while installing missing dependencies:
python main.py --ui browser --install-deps
```

> **Tip:** You can also start and stop `cognios_as_daemon.py` directly from the **DAEMON RUNNING / SYSTEM IDLE** toggle button at the bottom of the dashboard sidebar, or immediately halt all background workers and roll back process priorities using the **Emergency Stop** button.

---

### Privileges for FocusOS

Any user can *raise* a process's `nice` value, but *lowering* it — boosting the foreground workload, or restoring a background process afterwards — needs root, `CAP_SYS_NICE`, or a raised `RLIMIT_NICE`. FocusOS checks this at startup (logged as `FocusOS privileges: ...`) and only makes changes it can undo:

| Daemon runs with | What FocusOS does |
| :--- | :--- |
| Normal user (default install, `ulimit -e` = 0) | Observe-only: classifies and logs, changes no priorities |
| `RLIMIT_NICE` = n ≥ 20 (`ulimit -e`) | Deprioritises background work and restores it; applies a boost only if its value is ≥ `20 - n` (e.g. n = 30 allows `-10`) |
| root or `CAP_SYS_NICE` | Full policy: boosts foreground (`-10`/`-5`) and deprioritises background |

---

## Data sent to AI providers

OS Doctor can send a process name, PID, parent PID, status and system metrics to
Groq or Gemini. BlackBox sends Groq a telemetry
summary, event timeline and crash signals. Chat also includes your question and
recent conversation. A failed request may still have reached the provider.

Set `LLM_PRIVACY_MODE=redact` in `.env` and restart the daemon and dashboard to
replace process names with aliases such as `proc_1`. The default is `off`.
OS Doctor uses the process in the alert. BlackBox recognizes running process
names and names it previously matched in this conversation. It can miss names
you type for programs that have already exited. PIDs, metrics and other free
text remain visible to providers. Avoid entering secrets.

Open **What was sent?** to inspect the outgoing messages. OS Doctor stores
the request with the diagnosis in the local alerts database. BlackBox keeps
the latest request in the dashboard session. Answers show the original names
locally, even in redact mode.

## Running Tests

```bash
PYTHONPATH=. python -m unittest discover tests
```

The tests need only the core packages (`psutil numpy pandas scikit-learn joblib sqlalchemy python-dotenv requests`) and run on every pull request via GitHub Actions.

---

## Contributing

Contributions are welcome, including during Social Winter of Code.

**Steps to contribute:**

1. Star ⭐ and fork this repository.
2. Find an issue, or open your own.
3. Comment with a short plan and wait to be assigned.
4. Create a branch in your fork, make your changes and run the tests.
5. Open a pull request from your fork.

**Want more points?** Propose your own feature or report a problem you found. If it's a good, substantial issue, it gets labelled `level: hard`, which gives the most points. See [how it works](CONTRIBUTING.md#earn-more-points-with-your-own-ideas).

- Read [CONTRIBUTING.md](CONTRIBUTING.md) for setup, how to get an issue assigned, and the PR process.
- Look for [`good first issue`](https://github.com/devlup-labs/CogniOS/labels/good%20first%20issue) and [`help wanted`](https://github.com/devlup-labs/CogniOS/labels/help%20wanted).
- Larger project ideas are in [docs/ROADMAP.md](docs/ROADMAP.md).
- Chat with the community on [Discord](https://discord.gg/Y26FAsynyB): ask in `#help`, follow `#announcements`. Issues are still claimed on GitHub.
- Questions go to [Discussions](https://github.com/devlup-labs/CogniOS/discussions); see [SUPPORT.md](SUPPORT.md).
- Please follow our [Code of Conduct](CODE_OF_CONDUCT.md). Report security issues privately as described in [SECURITY.md](SECURITY.md).
- The maintainer and the review policy are listed in [MAINTAINERS.md](MAINTAINERS.md).
- No Linux machine? Start in your browser with [GitHub Codespaces](CONTRIBUTING.md#no-linux-use-github-codespaces).

### Contributors

Thank you to everyone who has contributed to CogniOS. Your photo appears here after your first merged pull request.

[![CogniOS contributors](https://contrib.rocks/image?repo=devlup-labs/CogniOS)](https://github.com/devlup-labs/CogniOS/graphs/contributors)

---

## License

This project is released under the [MIT License](LICENSE).

---
>
> This project has **no affiliation with, and is not endorsed by or connected to, [cognios.ai](https://cognios.ai) or its owner**. The name is used here solely to identify this student project and not for any commercial product or service.
