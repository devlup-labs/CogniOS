# OSDoctor

**Real-Time Intelligent Operating System Monitoring & Anomaly Detection System**

## Project Documentation

## 1. Introduction

OSDoctor is an intelligent observability system that continuously monitors operating system telemetry, detects abnormal system behavior using machine learning (Isolation Forest), identifies the likely root cause with an LLM (Groq, falling back to Gemini, then a rule-based explanation that needs no LLM), and explains issues in clear natural language. Its objective is to answer the question: *"Why is my laptop slow right now?"*

---

## 2. Objectives

- Monitor real-time system and process telemetry.
- Detect system anomalies automatically using a per-workload Isolation Forest (a sample is anomalous when `predict() == -1`, i.e. it falls in the model's 1% contamination tail).
- Identify root causes of system performance degradation (CPU spikes, memory leaks, high swap, disk I/O bottlenecks).
- Explain technical system faults in simple, human-readable language.
- Provide dynamic AI confidence ratings (50% – 99%) and actionable remediation steps.
- Present live metrics and diagnostic feeds in a Streamlit dashboard.

---

## 3. System Architecture

```text
CogniOS Telemetry Collector
        │
        ▼
OSDoctor Data Extraction (featuring.py)
        │
        ▼
Feature Vector (System + Process Metrics)
        │
        ▼
Isolation Forest Predictor (i_forest_predict.py)
        │
        ├── predict() == 1 (Normal System State)
        │      │
        │      ▼
        │   Continue Monitoring
        │
        └── predict() == -1 (Anomaly Detected)
               │
               ▼
         alerts.db (alerts table)
               │
               ▼
        LLM Explanation Layer (llm_layer.py)
        [Groq → Gemini → rule-based fallback]
               │
               ▼
         alerts.db (diagnoses table)
               │
               ▼
      Streamlit Dashboard (os_doctor_view.py)
```

---

## 4. File Structure

```text
os_doctor/
│── __init__.py           # Marks the directory as a Python package
│── featuring.py          # 24-feature extraction and RobustScaler helpers
│── collect_training.py   # Records training rows for one workload baseline
│── i_forest_train.py     # Trains one Isolation Forest + scaler per workload
│── i_forest_predict.py   # Live anomaly detection loop (run by the daemon)
│── habit_profile.py      # Habit-aware mode: compares load with usage_profile
│── alerts_db.py          # alerts.db storage
│── llm_layer.py          # Diagnosis: LLM explanation, rule-based fallback, severity
│── models/               # Trained iso_forest_<workload>.joblib + scaler_<workload>.joblib
│── README.md             # This file
```

## 5. Training a Workload Baseline

`browsing`, `coding` and `gaming` baselines ship in `models/`; `idle` does not, so
idle periods are currently scored against the `coding` baseline. Baselines are
machine-specific, so retraining on your own hardware also gives better results.

1. Start the daemon (`python cognios_as_daemon.py`) and leave it running for at
   least 2 minutes so there is enough telemetry history.
2. While doing only the named activity, record rows (aim for 30+ minutes):

   ```bash
   python -m os_doctor.collect_training --workload idle      # or browsing / coding / gaming
   ```

3. Train (writes `models/iso_forest_<workload>.joblib` and `models/scaler_<workload>.joblib`):

   ```bash
   python -m os_doctor.i_forest_train --workload idle        # omit --workload to train all
   ```

4. Restart the daemon so it loads the new model.

Training warns if fewer than 256 rows were collected, or if a feature never
changed (the model cannot detect anomalies in a constant feature).

### Upgrading scikit-learn

Each entry in `models/manifest.json` records the scikit-learn version that trained
a workload's model and scaler. If a pair fails to load, check the OS Doctor
dashboard or daemon log for the filename, versions and retraining command.
Other loaded workloads remain available.

1. Install the target scikit-learn version in a separate environment. Keep the
   project pins unchanged until you have verified the new files.
2. Collect training data as described above if needed. Run
   `python -m os_doctor.i_forest_train --workload coding` from the repository
   root, repeating for browsing, gaming and any other baseline you ship.
3. Check each version in the manifest. Run `PYTHONPATH=. python -m unittest discover tests`
   on Linux, restart the daemon and check the dashboard for load failures.
4. Once every pair works, update the pins in `requirements.txt` and
   `pyproject.toml`, refresh `uv.lock` with `uv lock`, and align the CI install
   command. Commit the verified pairs and manifest with the dependency changes.

## 6. Accuracy Benchmark with Controlled Faults

`os_doctor/benchmark.py` measures how many injected problems OS Doctor catches
and how often it raises false alarms. Run it on Linux from the repository root:

```bash
python -m os_doctor.benchmark
```

The command creates isolated Layer 1 and Layer 2 collectors that write to
temporary SQLite databases in a temporary directory. It scores the same
24-feature vector with the saved scaler and Isolation Forest for the selected
workload baseline (`coding` by default; override with `--workload`). It never
writes to `cognios_telemetry.db` or `os_doctor/alerts.db`, and it does not
change process priorities or call an LLM. The temporary directory is deleted at
exit, including on Ctrl+C.

What it does:

1. Warms up the pipeline (about 2 minutes, because the feature extractor needs
   120 Layer 1 rows and 24 Layer 2 rows), then waits through a normal baseline
   period.
2. Injects one fault at a time:
   - `cpu`: one busy-spin worker per CPU core (limit with `--cpu-workers`).
   - `memory`: a child process grows memory at `--memory-rate-mb-s` up to the
     effective cap.
   - `disk_io`: a child process writes and `fsync`s a temporary file inside the
     benchmark temp directory.
   - `processes`: spawns short-lived `python -c pass` child processes.
3. Waits through a grace period and a normal period after each fault, so late
alerts still count as detections and quiet periods can count false alarms.
4. Writes `benchmark_report.json` and `benchmark_report.md` to `--output-dir`
   (default `benchmark_results/`).

Safety limits:

- Memory cap: `--max-memory-mb` (default 256 MB), clamped at run time to 25% of
  currently available RAM. The fault stops if available system memory drops
  below 128 MB.
- Disk cap: `--max-disk-mb` (default 128 MB), clamped to the smaller of 10% of
  free space or free space minus 64 MB. The fault file is created, capped and
  removed inside the temporary directory only.
- Time cap: `--max-total-seconds` (default 900 s), plus per-fault duration
  (`--fault-duration`, default 15 s). If the time cap is reached before the next
  run, the report is written with the completed runs and `stopped_early: true`.
- Child workers are killed as a process group in a `finally` block and on
  SIGINT/SIGTERM.

Useful options: `--faults cpu,memory,disk_io,processes` (or `all`), `--runs 2`,
`--fault-duration 15`, `--clean-duration 20`, `--baseline-clean 20`,
`--grace-seconds 10`, `--output-dir benchmark_results`. Run
`python -m os_doctor.benchmark --help` for the full list.

`--usage-profile PATH` compares the habit-aware mode (section 7) with the forest
alone. `PATH` is a SQLite file with a `usage_profile` table, opened read-only.
Every sample is scored twice. The main results stay forest-only. The report adds
detected faults and false alarms for both. Quiet-hour alerts are raised once per
episode, while forest alerts repeat on every check, so compare the counts with
that in mind.

Report fields:

- Overall and per-fault detection rate: detected fault runs divided by total
  fault runs. A fault is detected when the first alert lands between its start
  and the end of its grace period.
- Time to detect: alert timestamp minus fault start, reported as mean, median
  and per-run values for each fault.
- False alarms per hour: alerts inside normal periods divided by total clean
  observation hours (excluding warm-up, fault windows and grace periods).
- Safety limits, baseline model, machine details, clean intervals, all alert
  timestamps and per-run details.

The scoring logic lives in `os_doctor/benchmark_scoring.py` and is unit-tested
in `tests/test_benchmark.py` with synthetic timelines.

## 7. Habit-Aware Mode

Off by default. It compares CPU, memory and I/O pressure with what this machine
usually does at the same local weekday and hour. Turn it on by setting
`OS_DOCTOR_HABIT_AWARE` to `true` in `config_overrides.json` (the JSON boolean,
not a string) and restart the daemon.

It reads the `usage_profile` table in `cognios_telemetry.db` (`weekday` with
0 = Monday, `hour`, `metric`, `mean`, `std`, `samples`). Issue #131 fills that
table. Until it does, this mode behaves like the plain forest.

Two rules:

- Busy hour: load close to the hour's mean no longer counts against the sample.
  It can only drop a forest alert.
- Quiet hour: load far above the hour's mean raises an alert, even if the forest
  calls it normal. It needs several checks in a row. It is raised once per metric
  until the load is normal again for as many checks, or a new hour starts. Forest
  alerts still repeat on every check.

Settings in `config.py`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `OS_DOCTOR_HABIT_Z_LIMIT` | 4.0 | standard deviations from the mean that count as unusual |
| `OS_DOCTOR_HABIT_MIN_SAMPLES` | 7500 | rows needed for an hour (at least 3 different weeks) |
| `OS_DOCTOR_HABIT_MIN_STD` | 5.0 | smallest spread used, in percentage points |
| `OS_DOCTOR_HABIT_CHECKS` | 3 | checks in a row for a quiet-hour alert |

Limits:

- Only CPU usage, memory usage and I/O pressure are compared. Gradients, disk,
  latency and thread features are scored as before.
- The shipped forests never split on I/O pressure, so for it only the quiet-hour
  rule has an effect.
- With the default limits, load less than 20 points from the hour's mean always
  counts as usual, so a forest alert can also be dropped in a quiet hour if CPU or
  memory is only that far off.
- If the hour's mean plus four times its spread is over 100, no value is high enough
  for a quiet-hour alert.
- Usual CPU load hides a CPU fault of the same size in that hour.
- A metric with too few samples, or with a spread of 25 points or more, is
  ignored for that hour.

# `featuring.py`

This module bridges transactional database storage and in-memory multi-dimensional feature calculations. It queries the running SQLite telemetry database in WAL mode, extracts historical sliding windows, standardizes missing rows, and computes derived statistical features for anomaly detection.

---

### 1. `extract_and_engineer_system`

- **Description:** Queries the SQLite database safely in WAL mode to extract the latest rolling historical sliding window of system telemetry rows.
- **Input:**
  - `DB_PATH` (str): Absolute path to the centralized SQLite database.
  - `window_size` (int): Number of historical rows to fetch (default: 150).
- **Time gaps:** Only rows after the last pause longer than `OS_DOCTOR_MAX_GAP_SEC` (10 s) and from the last `OS_DOCTOR_WINDOW_SEC` (150 s) are used. After a suspend, reboot or daemon restart, inference is skipped until there are `OS_DOCTOR_WARMUP_SEC` (120 s) of new telemetry. The values are in `config.py`.
- **Output:** `sys_vec` (pd.DataFrame): Single-row vector containing rolling averages, gradients, and scaled system telemetry metrics.

---

### 2. `extract_and_engineer_processes`

- **Description:** Queries process telemetry to extract historical sliding windows of top process CPU and RAM metrics. The top-5 slots can hold a different process on every tick, so there are no gradients per slot.
- **Input:**
  - `DB_PATH` (str): Absolute path to centralized SQLite database.
  - `window_size` (int): Number of historical process samples to fetch (default: 24 samples).
- **Output:** `cpu_vec, ram_vec` (pd.DataFrame): Process feature vectors with rolling averages and consumption rates.

---

### 3. `build_unified_vectors`

- **Description:** Combines the three individual vectors recieved above and handles what to feed into the Isolation Forest (`i_forest_predict.py`) and what to pass on to `llm_layer.py`.
- **Input:**
  - `sys_vec, ram_vec, cpu_vec` (pd.DataFrame): Raw process telemetry DataFrame containing compressed or stringified JSON arrays.
- **Output:**
  - `i_forest_features_df` (pd.DataFrame): Formatted DataFrame passed into Isolation Forest predictor.
  - `metadata_payload` (dict): Process metadata (`pid`, `name`, `ppid`, `user`).

---

### 4. `get_inference_payload`

- **Description:** It ties the entire file together, it handles safety buffer checks (ensuring we have enough database entries before calculating metrics) and orchestrates Functions 1, 2, and 3 in sequence.
- **Input:**
  - `DB_PATH` (str): Absolute path to the centralized SQLite database.
- **Output:**
  - `i_forest_features_df, metadata_payload`: smoothly executes featuring.py and outputs same as 'build_unified_vectors'

---


# `i_forest_train.py`

**Description:** Handles offline training of OSDoctor's per-workload anomaly detection models. For each workload it reads that workload's table from `os_doctor.db`, fits a RobustScaler and an Isolation Forest, and saves `scaler_<workload>.joblib` and `iso_forest_<workload>.joblib`. Run it with `python -m os_doctor.i_forest_train [--workload NAME]`.

## 1. `train_isolation_forest_model(workload_id)`
**Description:** Loads the workload's training table, scales the 24 features, fits an Isolation Forest, and persists the model and scaler.

- **Inputs:** `workload_id` (0 = idle, 1 = browsing, 2 = coding, 3 = gaming; see `WORKLOADS` in `config.py`).
- **Outputs:** None (side effect: saves the workload's scaler and model files in `os_doctor/models/`).

**Workflow:**
- Loads the workload's table (e.g. `os_doctor_train_i`) from `os_doctor.db` with sqlalchemy.
- Selects the 24 `ML_FEATURES` by name (dropping `id`, `timestamp`) and fills missing values with 0.0.
- Warns about too few rows (< 256) and about features that never varied.
- Scales with `RobustScaler` (median/IQR), then fits `IsolationForest(n_estimators=100, contamination=0.01, max_samples=min(256, rows), max_features=5)`.
- Saves both artifacts with `joblib.dump()`.

# `i_forest_predict.py`
**Description:** Implements the real-time inference loop for OSDoctor's anomaly detection engine. It continuously pulls engineered telemetry data from the database, applies feature scaling, evaluates system behavior using the pre-trained Isolation Forest model, and records detected performance anomalies for downstream diagnostic analysis.

## 1. `flag_anomaly()`
**Description:** Runs an active monitoring loop (pulling every 5 seconds) that loads the saved Isolation Forest model and feature scaler to evaluate system health.

- **Inputs:** None (fetches incoming inference payloads dynamically from the SQLite database via get_inference_payload_predict(DB_PATH)).

- **Outputs:** None (side-effect function: logs anomaly status to console and appends detected anomaly payloads to the database via write_to_alerts_table()).

**Workflow:**

- Loads every available `iso_forest_<workload>.joblib` / `scaler_<workload>.joblib` pair and, each tick, uses the one matching FocusOS's current workload (falling back to `coding`).

- Fetches incoming raw telemetry feature vectors and process metadata.

- Preprocesses data and scales the feature set while preserving the original raw metrics.

- Computes decision scores and checks for anomaly classification (predict == -1).
  `score_sample()` does this for one sample, for both the daemon and the
  benchmark. In habit-aware mode it also applies the rules in section 7 and
  records `rule` (`forest` or `quiet_hour`) in the alert.

Upon anomaly detection, packages both raw (human-readable) and scaled metric payloads into the alerts table for the LLM explanation layer and dashboard.

# `llm_layer.py`
**Description:** Runs in the daemon and turns each new row in the `alerts` table into a row in the `diagnoses` table.

- Rebuilds the top CPU/RAM process table from the alert's metadata and picks the single worst offender.
- Ranks system metrics by how far they deviate from the baseline (scaled value).
- Computes the issue label, severity and confidence with fixed rules, so they are consistent every time.
  A quiet-hour alert is always Medium with 60% confidence, and names the usual
  value for the hour.
- Asks an LLM for a one-sentence cause and one suggested action: Groq (`GROQ_API_KEY`, `GROQ_MODEL`), then Gemini (`GEMINI_API_KEY`). If neither answers, `build_rule_based_explanation()` writes the cause from the measured values only.
- Caches explanations for 5 minutes per (process, issue) so repeated alerts don't re-call the API, and sends a desktop notification for High/Critical diagnoses (rate-limited).
- Marks malformed alert rows (`skipped = 1` in `alerts`) so they are not re-fetched on every poll cycle.

### Explanation cooldown

OS Doctor caches successful LLM explanations for five minutes per process name
and issue (or per issue when no process is identified). It compares the original
top system metrics by name and the process peak: percentage values allow one
percentage point of change (including PSI averages and `cpu_iowait_time`).
Other values allow 5% of the original magnitude
(exactly zero must remain zero). Changed metric sets and non-finite values are
not reusable. Numbers quoted in the cause or suggested action are checked at
their quoted precision. Changes to unquoted PIDs or scaled scores alone do
not prevent reuse. If a quoted value changes or the metrics drift too far,
the current alert receives a rule-based explanation until the cooldown expires.
Reused answers have ` (cached)` appended to their engine. Failed LLM calls are
not cached, so the next alert can retry.

### Sustained resource alerts

OS Doctor also checks each metric against up to 60 recent samples for the
current workload. After three samples the limit is the median plus the
largest of six scaled median absolute deviations, 10% of the absolute
median or a metric specific minimum rise (see MIN_RISE in sustained.py).
Once a spike lasts long enough, readings enter the rolling baseline again.
Each episode alerts at most once. A new episode must start after cooldown.

Set `COGNIOS_SUSTAIN_SECONDS` (default 10) to adjust how long a metric must
stay high and `COGNIOS_COOLDOWN_SECONDS` (default 60) to space out repeat
alerts per metric. Both accept nonnegative seconds. Isolation Forest can
still alert immediately. When both fire together, one alert records both
sources in `detectors` and the affected metrics in `triggered_features`.
