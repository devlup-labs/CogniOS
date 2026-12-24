# CogniOS Roadmap and Project Ideas

## Where CogniOS is heading

**Goal:** a Linux assistant that learns how *you* use your machine and
tells you, in plain words, when something is wrong and why.

The focus right now is two modules:

- **OS Doctor:** catch unusual behaviour (CPU, memory, disk, I/O pressure)
  against *your* normal, not a fixed threshold.
- **BlackBox:** record the last 30 minutes so you can replay and ask what
  happened before a slowdown or crash.

### Done

- Telemetry collection (system + per-process) with SQLite storage
- FocusOS workload detection and priority tuning
- OS Doctor benchmark with real fault injection (#103)
- BlackBox incident merging (#107) and chat history (#59)

### Now

- A detector that keeps learning instead of a fixed model (RRCF):
  #125, #126, #127
- Per-metric detection so a single bad metric is caught (#116)

### Next

- Baselines that follow your daily habits (work hours vs. night):
  #131, #132
- Feedback on alerts ("this was normal") so OS Doctor learns from you:
  #129, #130
- BlackBox finding the process that caused each incident, and exporting
  incident reports: #133, #134

### Later

- The larger project ideas below

---

## Larger project ideas

Small, well-scoped work lives in [GitHub Issues](https://github.com/devlup-labs/CogniOS/issues).
This page lists **larger projects**, the kind suitable for longer programs
(GSoC-style summer projects, final-year projects, or a sustained SWoC streak).
Each one should be split into several issues and pull requests once someone
takes it on.

**Before starting one:** open a thread in
[Discussions](https://github.com/devlup-labs/CogniOS/discussions) with your
plan, get the maintainer to agree on scope, and land at least one small PR first so
you know the codebase and the review process.

Sizes are rough effort estimates: **S** ≈ 40–90 h, **M** ≈ 175 h, **L** ≈ 350 h.
Mentor: the [maintainer](../MAINTAINERS.md).

---

## 1. Telemetry retention and storage

- **Problem:** `layer1_sys` stores one row per second including a JSON list of
  every process, and nothing is ever pruned (`layer2_proc`, `workload_events`
  and `optimization_events` grow forever too). The database grows by hundreds
  of MB per day.
- **Expected outcomes:** configurable retention per table; downsampled
  long-term history (e.g. 1-minute rollups kept for 30 days); a periodic
  `VACUUM`/WAL checkpoint; database size shown in the dashboard; tests.
- **Skills:** Python, SQLite, basic data modelling.
- **Difficulty / size:** medium / S–M.

## 2. Safe privileged helper for FocusOS

- **Problem:** FocusOS can only change priorities it can undo. As a normal
  user it runs observe-only, because lowering a `nice` value needs root or
  `CAP_SYS_NICE`. Granting the whole daemon that privilege is too broad.
- **Expected outcomes:** a minimal privileged helper (systemd service with
  `CAP_SYS_NICE` only, or a polkit-authorised D-Bus method) that accepts only
  "set nice / ionice / affinity of a process owned by the calling user, within
  policy limits", with an audit log, a threat model document, and tests.
- **Skills:** Linux process model, capabilities, systemd, D-Bus or IPC, security mindset.
- **Difficulty / size:** hard / M.

## 3. cgroup v2 based resource control

- **Problem:** `nice` is coarse and per-process. Modern desktops run apps in
  systemd user slices, where `cpu.weight` / `io.weight` give better, reversible
  control without root.
- **Expected outcomes:** an optimisation backend that moves workloads into
  dedicated user slices or adjusts their weights via systemd's D-Bus API,
  selectable in config, with rollback and a comparison against `nice`.
- **Skills:** cgroups v2, systemd, Python.
- **Difficulty / size:** hard / M–L.

## 4. Real-world workload dataset and classifier retraining

- **Problem:** the shipped XGBoost model was trained on a dataset that is not
  in the repo, the in-repo CSV is synthetic, and live features don't fully
  match training features (e.g. PSI columns are always 0).
- **Expected outcomes:** a privacy-respecting collection tool with consent and
  anonymisation, a labelled dataset contributed by several machines, a
  reproducible training script with evaluation (per-class precision/recall,
  confusion matrix, per-hardware breakdown), a model card, and a CI check that
  live feature extraction matches the training schema.
- **Skills:** Python, pandas, scikit-learn/XGBoost, ML evaluation.
- **Difficulty / size:** medium–hard / M.

## 5. Self-calibrating OS Doctor baselines

- **Problem:** Isolation Forest baselines are hardware-specific, `idle` has no
  shipped model, and users must collect and train manually.
- **Expected outcomes:** automatic baseline learning during the first days of
  use (with outlier rejection), periodic re-training, model versioning and
  rollback, and drift detection that tells the user when a baseline is stale.
- **Skills:** anomaly detection, scikit-learn, Python.
- **Difficulty / size:** medium / M.
- **Started in:** #125, #126, #127 (continuously learning RRCF detector).

## 6. eBPF telemetry layer

- **Problem:** `/proc` sampling misses short-lived processes and cannot see
  scheduler latency or off-CPU time, which are the real causes of "my laptop
  feels slow".
- **Expected outcomes:** an optional collector (BCC or libbpf + Python
  bindings) for run-queue latency, off-CPU time and process exec/exit events,
  fed into OS Doctor features, with graceful fallback when eBPF is unavailable.
- **Skills:** eBPF, Linux kernel internals, C basics, Python.
- **Difficulty / size:** hard / L.

## 7. Dashboard hardening, performance and tests

- **Problem:** the Streamlit views insert process names and LLM output into raw
  HTML (`unsafe_allow_html`) mostly without escaping, refresh by re-querying
  everything, and have no tests.
- **Expected outcomes:** consistent escaping helpers used by every view, cached
  and incremental data loading, a test suite for `data_provider.py` and smoke
  tests for each view (e.g. Streamlit's `AppTest`).
- **Skills:** Python, Streamlit, web security basics.
- **Difficulty / size:** medium / S–M.

## 8. Packaging and releases

- **Problem:** installation is a `curl | sudo bash` script that tracks `main`;
  there are no versioned releases or changelog.
- **Expected outcomes:** semantic versioning, a `CHANGELOG.md`, a release
  workflow, and at least one native package (`.deb` or Flatpak) with a
  documented upgrade/uninstall path.
- **Skills:** Linux packaging, GitHub Actions, shell.
- **Difficulty / size:** medium / M.

## 9. Integration test harness

- **Problem:** unit tests cover logic, but nothing tests the daemon end to end
  (threads, databases, shutdown, restore) on real kernels.
- **Expected outcomes:** CI jobs that start the daemon under synthetic load
  (e.g. `stress-ng`), assert on database contents, FocusOS decisions and clean
  shutdown/restore, across at least two distributions.
- **Skills:** Python testing, GitHub Actions, Linux.
- **Difficulty / size:** medium / S–M.
