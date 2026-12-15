# CogniOS-revamped Agent Workspace Rules

1. **Handoff & Recovery Loop (Codex + Antigravity Shared Protocol):**
   - **Check `RECOVERY_PLAN.md` and `HANDOFF.md` FIRST** at the start of every task/session in `CogniOS-revamped` before inspecting code, opening PRs, or planning work.
   - Follow `RECOVERY_PLAN.md` top-to-bottom (`R0` -> `R1` -> `R2` -> `R3` -> `R4`), executing **one unchecked `[ ]` (or paused `[~]`) item at a time**, recursively appending sub-items (`R#.#a`) for any newly uncovered bugs, and avoiding **Section 5 (Deferred / Ambitious Park)** unless explicitly asked.
   - Verify live state (`git status --short`, `gh pr list`, `jules tasks list`) and **update `RECOVERY_PLAN.md` (Section 1 Active Checkpoint, checkboxes, Section 6 Log) and `HANDOFF.md` before pausing, switching between Codex and Antigravity, or finishing a run** so `Current State & Blockers`, `Completed Work`, `Next Steps`, commits, PR/Jules IDs, and verified test/benchmark numbers stay accurate.
2. **Jules v2 (Jitro) & Stitch Loop Workflow:**
   - Use ONLY Jules v2 CLI (`/home/nikhil/.local/bin/jules`) with `--workspace fd003580-c895-41e9-82af-e5f111ff8959` (`Cognios_revamped`, Goal `CaI3DGnZRLs`); never call legacy v1 `create_session`, and never alter BeamShare's default workspace config.
   - Prioritize `impact=HIGH` and `P1`/`P2` (`MEDIUM`/`HIGH`) items first.
   - When reviewing Stitch PRs (`google-labs-stitch[bot]`): if something is unclear, comment on the PR posing as `@NikhByte` in natural language so the bot updates it; if issues are minor, fix them directly; **always explain changes to the user before merging a PR and ping immediately**.
3. **Architecture & Test Invariants:**
   - Extend the existing PyO3 crate `rust/focusos_kernel` (do not create duplicate crates), keeping `cargo build`/`cargo test` at `0` warnings. The Rust kernel is the only implementation of its functions; do not add pure-Python twins.
   - Preserve `tests/test_code_health.py` invariants: zero SQLite connections, network requests, or `sklearn.fit()` calls at module import time in non-test `.py` files, and keep all non-test `.py` modules reachable from `ENTRYPOINTS`.
   - Never report test/benchmark results unless re-run after your final edit (`cargo test`, `maturin develop --release`, `pytest -q`, `python -m unittest discover -s tests -q`, and `overhead.py`).
