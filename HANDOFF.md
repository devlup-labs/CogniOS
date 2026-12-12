# Project Handoff & Context

> **Handoff Rule:** Read this file **first** at the start of every run on `CogniOS-revamped`, verify live state (`git status --short`, `gh pr list`, `jules tasks list`), and update every section below before finishing the run. Only record directly observed commits, file paths, PR/task states, and post-edit test/benchmark results.
>
> **Last Updated:** `2026-12-10 11:22 IST` (completed **`TD5` Required Linux Rust Runtime & Advisory Classifier**; ordered recovery queue complete)

## 1. Project Overview
* **Goal:** Stabilize, simplify, and maintain **CogniOS** (`NikhByte/CogniOS-revamped`) following [RECOVERY_PLAN.md](RECOVERY_PLAN.md) cleanly across **Codex** and **Antigravity** sessions, keeping PR #1–#15 Rust migrations (`rust/focusos_kernel`) green while fixing host safety, calibration, and UI truthfulness before picking up parked ambitious items.
* **Tech Stack:** Python `>=3.11` (runtime venv `.venv` on Python 3.14), Rust + PyO3 (`maturin`, `abi3-py310` crate `rust/focusos_kernel`), SQLite (WAL mode), NumPy, Pandas, `scikit-learn==1.9.1`, `xgboost==3.4.1`, Streamlit, Plotly, optional `PySide6` (`desktop` extra), Groq (`groq`) & Gemini (`google-genai`), `/proc` + `/sys` + PSI Linux telemetry.
* **Current Phase:** [RECOVERY_PLAN.md](RECOVERY_PLAN.md) **`Phase R0`–`Phase R4` and `TD1`–`TD5` DONE**; all ordered stabilization and tech-debt work is complete.

## 2. Completed Work (Done)
* **PRs #1, #3–#11 & Direct Rust Migrations (`d8500c3`..`8c08d4d`, `aabe057`):**
  * Unified `process_vocab.json`, added GIL release + zero-copy packed buffers in `rust/focusos_kernel/src/lib.rs`, migrated OS Doctor feature engineering (`engineer_os_doctor_sys_rs`) & Isolation Forest traversal (`RustIsolationForest::from_json_file` with `iso_forest_{idle,browsing,coding,gaming}.json` + `manifest.json` JSON SHA-256 verification), migrated BlackBox replay analysis (`blackbox_analyze_metrics_rs`), eliminated runtime `joblib.load()` on startup, wired `maturin develop --release` into `install.sh`, and unified unittest discovery across `tests/test_focusos_7class_rust.py`.
* **Live Device Verification (verified on `main` @ `aabe057`):**
  * Verified `cognios_as_daemon.py` + `streamlit run dashboard/app.py` (`http://127.0.0.1:8501`) end-to-end across all 6 dashboard pages (`System Overview`, `OS Doctor AI`, `FocusOS Engine`, `BlackBox Recorder`, `Config`, `Help`) with SQLite WAL telemetry collection, FocusOS warmup, and OS Doctor anomaly scoring with zero tracebacks or daemon log errors.
* **PR #2 Closed & PR #12 Hardened/Merged (`76d3022`, CI run `48039956480` `success`):**
  * Closed obsolete PR #2 cleanly (`gh pr close 2`).
  * Merged Jules task `397fea52-c980-4f10-ab05-3550921a0dba` / [PR #12](https://github.com/NikhByte/CogniOS-revamped/pull/12) (*Rust `/proc`+`/sys` Layer 1 telemetry collector, Mutex deltas, and atomic snapshot cache* in `rust/focusos_kernel/src/telemetry.rs`, `collectors/layer1_system.py`, `cognios_as_daemon.py`, `dashboard/data_provider.py`, `tests/test_layer1_rust_snapshot_cache.py`), hardened with `os.sysconf("SC_PAGE_SIZE")` swap scaling, `_SNAPSHOT_LOCK`, and `#[cfg(test)]` `SWAP_PAGE_BYTES`.
* **PR #13 (`61dde21`) Merged & Hardened on `main` (`4111979`, Jules task `c236565e-e23c-46d3-a668-cde454924f0a`):**
  * Merged [PR #13](https://github.com/NikhByte/CogniOS-revamped/pull/13) (`state: MERGED`, `0` open PRs): added `RustRollingIQRCalibrator`, `evaluate_kernel_guardrails_rs`, and `RustKernelGuardrailEvaluator` in `rust/focusos_kernel/src/os_doctor_core.rs`, WAL-hardened `os_doctor_host_reservoir` (`<= 1024`/workload) & `os_doctor_calibrator_state` tables, `BackgroundHostRefitter` (256-tick background refit & atomic swap), atomic model/manifest export in `os_doctor/i_forest_train.py`, coupled CPU+NVMe cold-start synthesis in `os_doctor/os_doctor_db.py`, and `tests/test_rust_calibrator_and_persistence.py`.
  * Applied 3 hardening fixes in commit `4111979`:
    1. Added `OS_DOCTOR_HOST_MODELS_DIR` / `HOST_WORKLOADS` (`os_doctor/host_models/`, gitignored in `.gitignore`) in `config.py` and `os_doctor/i_forest_predict.py` so default runtime refits never overwrite shipped git-tracked `os_doctor/models/*` files, while `load_available_models()` prefers valid host-adapted models and falls back cleanly.
    2. Added `persist_host_tick_and_calibrator_state(...)` in `os_doctor/os_doctor_db.py` + `_persist_lock` / `_snapshot_calibrator_payload` in `RollingIQRCalibrator` so reservoir append + calibrator upsert commit in one serialized WAL transaction.
    3. Wrapped `flag_anomaly()` polling loop in `finally: refitter.wait_for_pending(timeout=10.0)` and added `test_06_host_models_dir_override_and_serialized_tick_persistence`.
* **PR #14 Merged & Hardened on `main` (`d4260b8`, Jules task `246134e6-28ef-4de8-a298-2aa79d7b9300`):**
  * Merged [PR #14](https://github.com/NikhByte/CogniOS-revamped/pull/14) (`state: MERGED`; CI runs `48146822579` & `48146811516` `SUCCESS`): added `RustProcScanner` in `rust/focusos_kernel/src/proc_scanner.rs`, wired `ProcessSnapshotPublisher`/`ProcessMonitor`, and hardened `f039971` down to **`5.507 ms`** median on 649 live PIDs (`13.60x` speedup).
* **SQLite Connection Leak Fixes on `main` (`c1cd95f`):**
  * Wrapped all unguarded `sqlite3.connect` calls in `dashboard/data_provider.py` and `dashboard/views/focusos_view.py` with `contextlib.closing(...)`, eliminating all 40 `cProfile`/`data_provider` `ResourceWarning`s during test discovery.
* **Live Browser + Multi-Agent Verification on `main` (`c1cd95f`):**
  * Verified `cognios_as_daemon.py` + `streamlit run dashboard/app.py` (`http://127.0.0.1:8501`) end-to-end across all 4 pages and both modals via browser & verification subagents (zero UI exceptions/console errors, WAL active across telemetry DBs; noted unprivileged `BROWSING` `nice 0 -> +2` non-restorability, `FocusOS conf: 0.0` calibration starvation, and `ai_postmortem` fragment caching bugs for follow-up).
* **Merged PR #15 (`445c73c`, Jules task `86534f1d-da84-49f1-be1b-3c29f8b2bd9b`, `state: MERGED`):**
  * Merged Rust batch actuation/rollback (`rust/focusos_kernel/src/actuation.rs`, `0.937 ms` actuation / `0.115 ms` rollback) into `main` (`445c73c`) and deleted remote/local Stitch branch.
* **Completed Stabilization Phase `R0` (`R0.1`–`R0.5` on `main`):**
  * Audited `jules insights list` (paused net-new Jules tasks and added `R1.5`–`R1.7` recursively to `RECOVERY_PLAN.md`), added `[tool.pytest.ini_options] pythonpath = ["."]` to `pyproject.toml`, expanded `.github/workflows/code-health.yml` to run `RUSTFLAGS="-D warnings" cargo test` + full `.venv/bin/pytest -v`, and added Rust freshness build check to `start.sh`.
* **Completed `R1.1` (`allow_bg_depress` Unprivileged Gate on `main`):**
  * Fixed `rust/focusos_kernel/src/actuation.rs` and `focusos/optimisation.py` so `allow_bg_depress` requires `has_cap_sys_nice` OR (`target_nice < 0` with non-empty `target_candidates`), preventing unprivileged `BROWSING` (`target_nice=0, bg_nice=2`) from depressing non-restorable host processes; added parity tests in `tests/test_rust_actuation_rollback.py`.
* **Completed `R1.2` (`FocusOS conf` Sync & `HOST_WORKLOADS` Reload on `main`):**
  * Added `sync_doctor_workload_from_state()` (`_doctor_workload_lock`) in `cognios_as_daemon.py` (`max(score, ml_confidence)` when `CONFIRMED`/`OPTIMIZED`, `>= 0.70` when `IDLE`), fixed `flag_anomaly()` in `os_doctor/i_forest_predict.py` to pass `workloads_cfg` to `load_available_models()`, updated `os_doctor/rule_diagnosis.py` and `os_doctor/llm_layer.py` to prefer/hot-reload verified `HOST_WORKLOADS` scalers, and added `test_07` in `tests/test_rust_calibrator_and_persistence.py`.
* **Completed `R1.3` (`OS_DOCTOR_DB_PATH` Canonicalization & Calibration Health on `main`):**
  * Confirmed single canonical root `./os_doctor.db` (`config.OS_DOCTOR_DB_PATH`, separate from `os_doctor/alerts.db`), added `resolve_os_doctor_db_path()` in `os_doctor/os_doctor_db.py`, added `_resolve_os_doctor_db_path()` + `get_os_doctor_calibration_status()` in `dashboard/data_provider.py` (exposed via `get_daemon_status()` & `get_os_doctor_summary_stats()`), and added `test_08` in `tests/test_rust_calibrator_and_persistence.py`.
* **Completed `R1.4` (`WorkloadStateManager` ML Override Gates on `main`):**
  * Added `_is_ml_promotion_grounded()` in `focusos/state_manager.py` blocking ungrounded XGBoost `GAMING` / `VIDEO_CALL` overrides over idle, coding, compiler, and low-activity browser ticks while preserving WebRTC carrier promotion and XGBoost feature parity (`test_10` in `tests/test_rule_engine.py`).
* **Completed `R1.5` (`e2b3a434` Shutdown, Crash Check & Prune Lock on `main`):**
  * Passed `stop_event` to `run_llm_daemon()` + joined `t5`/`t6` in `cognios_as_daemon.py` (`run_layer1_loop` closes both DB handles in `finally`), updated `blackbox/heartbeat.py` so missing/empty `journalctl` never triggers false crash alerts, isolated per-DB prune locks in `blackbox/recorder.py`, and added `test_11` in `tests/test_time_parser_and_session_guards.py`.
* **Completed `R1.6` (`9a116314` Runtime Config Overrides on `main`):**
  * Shared `_apply_override_mapping()` in `config.py` syncing `os.environ` & clearing dashboard caches on reload, wired dynamic `BLACKBOX_*_CRITICAL` thresholds into `notifier.py`, unfroze default `GROQ_MODEL` parameters in `blackbox/nl_query.py` + `os_doctor/llm_layer.py`, and replaced static `@st.fragment(run_every=1|2)` across all 4 `dashboard/views/*.py` with `dp.render_live_fragment()` honoring `AUTO_REFRESH` (`test_09` in `tests/test_os_doctor_llm_layer.py`).
* **Completed `R1.7` (`ff0c7d25` NL Query & LLM Payload Guards — Phase `R1` Complete):**
  * Fixed `blackbox/nl_query.py` (`_compile_on_topic_regex`, expanded domain terms, unified `_GENERAL_QUESTION_RE`, thread-safe concise `_chat_history`), added expiry-pruned cooldown cache & strict dict/float validation across `os_doctor/llm_layer.py`, and added `test_10` in `tests/test_os_doctor_llm_layer.py`.
* **Completed `R2.1` (BlackBox `ai_postmortem` Live Sync on `main`):**
  * Added `sync_ai_postmortem_state()` in `dashboard/views/blackbox_view.py` + `reload_config_overrides_if_changed()` in `get_ai_post_mortem()`, keeping executive summary counts synced with `Replay & Baselines` and resetting custom Q&A when scrub changes (`test_10` in `tests/test_blackbox_numpy_ttl_unification.py`).
* **Completed `R2.2` (BlackBox Cold-Start `46.5σ` Smoothing on `main`):**
  * Synchronized `n < 120` warmup std smoothing across `blackbox/replay.py` and `rust/focusos_kernel/src/lib.rs` (`bb_compute_baseline`), preventing false `memory_growth` cliffs while retaining exact `1e-6` steady-state parity for `n >= 120` (`test_blackbox_parity.py:test_04` + Cargo `test_blackbox_warmup_baseline_smoothing`).
* **Completed `R2.3` (Extended Process Table Alignment on `main`):**
  * Added `dp.get_extended_processes_list(20)` + `system_overview.format_extended_process_label()` so live Top-20 processes display accurately and expander count always equals rendered row count (`test_08` in `tests/test_unified_process_publisher.py`).
* **Completed `R2.4` (Genuine UI Status States — Phase `R2` Complete):**
  * Bound sidebar `DAEMON ONLINE` / `DAEMON IDLE` pill to `daemon_status["is_running"]`, removed synthetic CPU+RAM anomaly fallback and hardcoded `"MODEL: i-Forest (L4)"` in favor of live `WARMING UP` / `NOMINAL` / `Host-Adapted` state (`dashboard/data_provider.py`, `dashboard/views/os_doctor_view.py`), made `User / Sys` CPU bars proportional (`compute_cpu_time_split()`), and added `test_13` in `tests/test_os_doctor_baselines.py`.
* **Completed `R3.1` (JSON-Only IsolationForest Baselines):**
  * Removed 4 legacy `.joblib` binaries (`os_doctor/models/iso_forest_*.joblib`, reducing `os_doctor/models/` from `7.3M` to `2.0M`) and `joblib` runtime dependency (`requirements.txt`, `pyproject.toml`, `uv.lock`), updated `config.py`, `os_doctor/i_forest_train.py`, `os_doctor/i_forest_predict.py` (`JsonIsolationForest.from_json_file()` only), `os_doctor/models/manifest.json`, docs & tests (`patch.dict(sys.modules, {"joblib": None})`).
* **Completed `R3.2` (Optional `PySide6` Desktop Extra):**
  * Moved `PySide6>=6.7.0` to `[project.optional-dependencies] desktop` (`pyproject.toml`, `uv.lock`, `requirements.txt`), defaulted `main.py --ui` to `"browser"`, updated `install.sh` + `README.md` + `dashboard/app.py`, guarded missing `PySide6` cleanly in `dashboard/desktop.py` & `main.py`, and added `test_07` in `tests/test_code_health.py`.
* **Completed `R3.3` (Test Speedups & Zero `ResourceWarning`s):**
  * Fixed unclosed SQLite handle on `OperationalError` in `focusos/process_state.py:_db_clear`, added optional `poll_interval` to `cognios_as_daemon.py:run_layer1_loop`, and replaced `5.35s`/`4.35s` blind sleeps in `tests/test_unified_process_publisher.py` with `Event` barriers & faster intervals.
* **Completed `R3.4` (Read-Only Dashboard SQLite Queries):**
  * Extracted `open_ro_sqlite()` and 14 query helpers into `dashboard/sqlite_queries.py`, removed all 15 ad-hoc `sqlite3.connect(...)` blocks and consolidated `_resolve_configured_db_path()` in `dashboard/data_provider.py` (`2,346 -> 2,048` LOC), and added `test_08` in `tests/test_code_health.py`.
* **Completed `R3.5` (30s Cold-Start Warmup — Phase `R3` Complete):**
  * Lowered OS Doctor cold-start gate from 120s to ~30s (`OS_DOCTOR_L1_WINDOW = 30`, `OS_DOCTOR_L2_WINDOW = 6`, `ANOMALY_WARMUP_POLL_SEC = 10`) in `config.py`, `os_doctor/featuring.py`, `os_doctor/i_forest_predict.py`, and `dashboard/data_provider.py` while keeping `ANOMALY_CHECK_INTERVAL_SEC = 120`, and added `test_14` in `tests/test_os_doctor_baselines.py`.
* **Completed `TD1` + recursive `TD1a` (Dashboard Glue Split):**
  * Extracted dashboard-only simulation state and AI HTML rendering to `dashboard/ui_helpers.py`, telemetry conversions to `dashboard/telemetry_helpers.py`, and daemon lifecycle controls to `dashboard/daemon_control.py`; reduced `dashboard/data_provider.py` from `2,048` to exactly `1,400` LOC and removed `_get_sim_cache_key()` from real telemetry cache signatures.
  * Added `tests/test_code_health.py:test_09` to enforce the module boundary and line budget. After reproducing the live Rust actuation test failure only on this unusually busy 595-process host, changed its fixed `1.5 ms` SLA to retain `1.5 ms` through 256 processes and allow `0.002 ms` per additional process.
* **Completed `TD2` (In-Memory Daemon Inference Windows):**
  * Added `FocusWindowRingBuffer` to `cognios_as_daemon.py`, feeding bounded Layer 1/Layer 2 snapshots directly to FocusOS and OS Doctor while retaining SQLite for persistence, history, and cold/offline fallback.
  * Added frame-native OS Doctor feature construction with exact SQLite feature/metadata parity, provider injection in `flag_anomaly()`, and seven tests covering bounds, ordering, copy isolation, concurrency, warm-path disk avoidance, fallback behavior, and the `<0.05 ms` snapshot SLA.
* **Completed `TD3` (Truthful Linux Actuation Modes):**
  * Added explicit `CAP_SYS_NICE`, user-cgroup-v2, and `ADVISORY_ONLY` detection. Unprivileged live sessions no longer make irreversible positive-nice changes; they return non-success advisory records instead.
  * Rust actuation and restoration now expose `applied`, `verified`, and `status`, with readback checks for nice, CPU affinity, and I/O priority. Python persists only fully applied + verified kernel changes and keeps partial/no-op/dry-run/advisory outcomes out of `optimization_events`.
  * Added neutral systemd user slices for future transient scopes, `NoNewPrivileges=true`, no ambient capability grants, install/uninstall lifecycle coverage, and focused truth/installer tests.
* **Completed `TD4` (Deterministic-First Optional LLM Client):**
  * Added import-safe `utils/llm_client.py` as the single owner of lazy Groq/Gemini/opt-in Ollama selection, runtime settings, timeouts, retries, and deterministic fallback behavior.
  * OS Doctor now builds a complete rule diagnosis first and allows an optional provider to polish only cause/action wording; issue, severity, confidence, and offline output remain deterministic.
  * BlackBox now answers offline from replay evidence, optionally summarizes that evidence, preserves topic/security guards and bounded history, and keeps the public `ask_groq()` wrapper for compatibility without duplicated provider setup.
* **Completed `TD5` (Required Linux Rust Runtime & Advisory Classifier):**
  * Removed every XGBoost decision path from workload persistence, state transitions, score fusion, target PID selection, scheduling, idle detection, and OS Doctor confidence. The dashboard and database retain model output as explicitly labeled advisory telemetry only.
  * Did not retrain or replace `xgboost_model.json`: its 4,200-row training CSV is seeded synthetic data, so its validation scores cannot honestly establish live multi-host accuracy. Real multi-host trace collection remains a prerequisite for any future model promotion.
  * Made Linux fail fast without a compatible Rust kernel across `focusos/kernel.py`, `install.sh`, `start.sh`, the generated wrapper/service, and CI. PyO3 now exports API version 1; the loader also validates mandatory cross-subsystem symbols. Explicit Python fallback remains available for parity tests and non-Linux development only.
* **Audited Remaining `P2 | impact=MEDIUM` Candidates on `main`:**
  * `9636c8c5` (BlackBox Rust/TTL caching) and `443e6326` (JSON vocab/Rust scoring/`inplace_predict`) are largely already implemented.
  * `e064841f` / `32e73be3` (in-memory daemon inference windows) were completed in `TD2`; live FocusOS and OS Doctor ticks no longer require steady-state SQLite window reads.
* **Key Decisions Made:**
  * Always extend the single required Linux `rust/focusos_kernel` crate (never create duplicate crates) with `py.allow_threads`; keep pure-Python `1e-6` mirrors only as explicit parity/non-Linux hooks until ABI wheel distribution permits safe removal.
  * Always use Jules v2 CLI (`/home/nikhil/.local/bin/jules`, `-w fd003580-c895-41e9-82af-e5f111ff8959` for `Cognios_revamped`), NEVER legacy v1 `create_session`, and NEVER overwrite BeamShare's default workspace (`8fdf6848-6cd4-4aa1-9182-58024e5d82e4`).
  * Prior to merging any Stitch PR, review full diff + test locally; comment in natural language as `@NikhByte` if ambiguous, fix minor issues directly, and always explain changes to the user before merging.

## 3. Current State & Blockers
* **Working (`main` @ `ac7434f` + `TD5`, `.venv` rebuilt):**
  * `RUSTFLAGS="-D warnings" cargo test --manifest-path rust/focusos_kernel/Cargo.toml`: **`18 passed; 0 failed`** (`0` warnings).
  * `maturin develop --locked --release`: **clean** (`focusos-kernel-0.1.0`, API v1 active).
  * `.venv/bin/pytest -q`: **`168 passed, 14 subtests passed in 20.63s`**.
  * `.venv/bin/python -W error::ResourceWarning -m unittest discover -s tests -q`: **`Ran 168 tests in 19.389s`, `OK`** (`0` ResourceWarnings).
  * `bash -n install.sh uninstall.sh` + `systemd-analyze verify packaging/systemd/user/*.slice`: **clean**.
  * `.venv/bin/python overhead.py --ticks 40 --hotspots`: OS Doctor `0.46 ms`, FocusOS tick mean `0.94 ms`, in-memory ring snapshot `0.0266 ms`; Rust combined `0.092 ms`, `0.192 ms` 50k-SQLite.
  * GitHub Actions CI: `48483075554` (`refactor(td5): require rust and make ml advisory`) **`SUCCESS`** in `1m16s`.
  * Live daemon (`cognios_as_daemon.py`) + Streamlit (`http://127.0.0.1:8501`): verified across all 4 views + Config/Help dialogs (`0` UI exceptions, `0` log errors, clean `SIGTERM` shutdown `exit 0`, `graceful_shutdown=1`, `process_state_registry=0`, `os_doctor.db` `6` calibration ticks).
* **Active / In-Progress:**
  * `0` open GitHub PRs; **`R0`–`R4` and `TD1`–`TD5` complete**. There is no active ordered recovery item. A post-TD5 docs-only CI rerun exposed a shared-runner timing edge (`0.0558 ms` vs the `0.050 ms` ring assertion); the regression ceiling is now `0.075 ms` while the measured target remains `<0.05 ms` (`0.0266 ms` locally).
* **Constraints / Gotchas:**
  * `tests/test_code_health.py` forbids SQLite connections, network calls, and `sklearn.fit()` at module import time in non-test `.py` files, and requires all non-test `.py` modules to remain reachable from the 6 `ENTRYPOINTS` (`main.py`, `cognios_as_daemon.py`, `dashboard/app.py`, `os_doctor/os_doctor_db.py`, `os_doctor/i_forest_train.py`, `focusos/models/classifier.py`).
  * Pruned heavy packages (`sqlalchemy`, `matplotlib`, `seaborn`, `umap`) must remain absent (enforced in `.github/workflows/code-health.yml`).
  * Do **not** implement parked `A1`–`A5` items from `RECOVERY_PLAN.md` Section 5 without an explicit product decision.

## 4. Next Steps (Immediate TODOs)
1. **Do not start Section 5 (`A1`–`A5`) implicitly:** those ambitious rewrites remain parked and require an explicit new product decision.
2. **Before promoting XGBoost beyond advisory telemetry:** collect and label real multi-host Linux traces, then retrain and calibrate against held-out hosts.
3. **Before removing Python parity mirrors:** publish and exercise compatible ABI wheels so Linux install/update paths no longer depend on local compilation.

## 5. File Map (Important Files Only)
* `HANDOFF.md` - Live project handoff, status, blockers, verified test metrics, and next TODOs (check first & update every run).
* `AGENTS.md` - Workspace rules enforcing checking/maintaining `HANDOFF.md`, Jules v2 workspace ID, code-health invariants, and pre-merge workflow.
* `main.py` - CLI entry point (`--ui browser|desktop`, `--profile-overhead`) launching daemon/dashboard/profiler cleanly (`--ui browser` default; `--ui desktop` uses optional `PySide6` extra).
* `cognios_as_daemon.py` - Multi-threaded background telemetry/ML daemon (`t1..t6`: Layer 1, Layer 2, FocusOS rule engine, OS Doctor `flag_anomaly`, LLM daemon, notifier).
* `config.py` - Central absolute paths (`BASE_DIR`, `DB_PATH`, `OS_DOCTOR_DB_PATH` canonical root `./os_doctor.db`, `ALERTS_DB_PATH` `os_doctor/alerts.db`, `OS_DOCTOR_MODELS_DIR`, `OS_DOCTOR_HOST_MODELS_DIR`), `WORKLOADS`, `HOST_WORKLOADS`, thresholds, and hot-reload overrides.
* `db.py` - Core SQLite WAL schema & helpers for `cognios_telemetry.db` (`layer1_sys`, `layer2_proc`, `workload_events`, `optimization_events`).
* `rust/focusos_kernel/Cargo.toml` & `rust/focusos_kernel/src/lib.rs` - Unified PyO3 Rust kernel entry point exporting FocusOS, OS Doctor, BlackBox, and Layer 1 symbols.
* `rust/focusos_kernel/src/telemetry.rs` - Pure-Rust Linux `/proc` & `/sys` parser, `Mutex` monotonic deltas, and atomic Layer 1 snapshot cache.
* `rust/focusos_kernel/src/proc_scanner.rs` - Single-pass GIL-released `RustProcScanner` (`/proc/<pid>/stat`, `/proc/<pid>/status`, `(pid, starttime)` peaks, top-5 RAM FD count, chunked worker scan).
* `rust/focusos_kernel/src/actuation.rs` - GIL-released Linux `/proc` batch process candidate discovery (`discover_policy_candidates_rs`, `RealProcPool`, `RwLock` metadata cache), batch actuation (`apply_policy_batch_rs`), and `starttime_ticks`/create_time-guarded rollback (`restore_batch_rs`).
* `rust/focusos_kernel/src/os_doctor_core.rs` - Rust `RustRollingIQRCalibrator`, `evaluate_kernel_guardrails_rs`, and `RustKernelGuardrailEvaluator` with PyO3 bindings and unit tests.
* `collectors/layer1_system.py`, `collectors/layer2_process.py`, `collectors/process_monitor.py` - System & process collectors, shared `UnifiedProcessPublisher`/`ProcessMonitor`, and Python fallback paths.
* `focusos/kernel.py`, `focusos/feature_engineer.py`, `focusos/models/classifier.py`, `focusos/rules/rule_engine.py`, `focusos/rules/process_vocab.json`, `focusos/optimisation.py` - FocusOS Rust bridge (`force_python_fallback()`), 7-class XGBoost + rule attribution, shared vocabulary, and priority scheduling.
* `os_doctor/featuring.py`, `os_doctor/os_doctor_db.py`, `os_doctor/i_forest_train.py`, `os_doctor/i_forest_predict.py`, `os_doctor/alerts_db.py`, `os_doctor/llm_layer.py`, `os_doctor/rule_diagnosis.py` - OS Doctor 24-feature pipeline, host reservoir & calibrator SQLite persistence, `BackgroundHostRefitter`, `JsonIsolationForest`, stateful/stateless kernel guardrails, and Groq/rule alerts.
* `os_doctor/models/manifest.json` - Pinned sklearn version & SHA-256 integrity manifest for shipped `iso_forest_*.json` models and `scaler_*.json` baselines (`os_doctor/host_models/` stores gitignored runtime host refits).
* `blackbox/recorder.py`, `blackbox/replay.py`, `blackbox/heartbeat.py`, `blackbox/nl_query.py` - 30-minute circular flight recorder, Z-score/event-chain replay, heartbeat, and forensic queries.
* `dashboard/app.py`, `dashboard/data_provider.py` & `dashboard/sqlite_queries.py` - Unified Streamlit dashboard, TTL-cached DB/snapshot data provider (`dashboard/views/*.py`), and shared read-only SQLite WAL query helpers.
* `overhead.py` - Unified latency & `cProfile` benchmark harness (`os_doctor`, `focusos`, `blackbox`, `[focusos-overhead]`).
* `tests/test_rust_proc_scanner.py`, `tests/test_rust_actuation_rollback.py`, `tests/test_rust_calibrator_and_persistence.py` & `tests/test_code_health.py` - Rust `/proc` scanner, batch actuation/rollback, calibrator/persistence, and import/reachability code-health suites.
* `install.sh` & `.github/workflows/code-health.yml` - Setup script (builds `rust/focusos_kernel` via `maturin`) and CI test/health gate.
* `.env.example` & `pyproject.toml` & `requirements.txt` - Environment configuration template (`GROQ_API_KEY`, etc.) and Python dependency definitions.
