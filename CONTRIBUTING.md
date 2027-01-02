# Contributing to CogniOS

First off, thank you for taking the time to contribute to **CogniOS**! 🎉

Whether you're fixing a bug, implementing a new feature, improving documentation, or optimizing existing code, your contributions are appreciated.

Please read this guide before making your first contribution.

---

# Development Setup

CogniOS reads Linux kernel interfaces (`/proc`, `/proc/pressure/*`, `/sys`), so the
daemon needs **Linux**. A full desktop is not required to contribute.

## Minimal setup (enough for most issues)

**Star and fork the repository on GitHub first** (both are required, see
[Before You Start](#before-you-start-claiming-an-issue)), then clone **your fork**:

```bash
git clone https://github.com/<you>/CogniOS.git
cd CogniOS
python3 -m venv .venv && source .venv/bin/activate   # Python 3.11+ required

# Core packages: enough to run the daemon and the tests
pip install psutil numpy pandas "scikit-learn>=1.9,<1.10" joblib sqlalchemy python-dotenv requests xgboost

PYTHONPATH=. python -m unittest discover tests      # must pass before you open a PR
```

Add the UI packages only if you work on the dashboard:

```bash
pip install -r requirements.txt                     # Streamlit, Plotly, PySide6, LLM SDKs, ...
python cognios_as_daemon.py                         # terminal 1
python main.py --ui browser                         # terminal 2 (no Qt needed)
```

## No Linux? Use GitHub Codespaces

On **your fork**, click **Code → Codespaces → Create codespace**. It opens an editor
in your browser and installs the packages for you. Then:

```bash
python -m unittest discover tests                   # run the tests
python cognios_as_daemon.py                         # terminal 1
python -m streamlit run dashboard/app.py --server.headless true \
  --server.enableCORS false --server.enableXsrfProtection false   # terminal 2
```

Good for docs, tests, the dashboard and detection logic. A codespace is a container,
so issues about process priorities, PSI, sensors or `install.sh` still need a real
Linux machine. Codespaces has a monthly free limit, so stop yours when you finish.

## Things that are optional

| Missing | What happens |
| :--- | :--- |
| `GROQ_API_KEY` | OS Doctor writes rule-based explanations instead of LLM ones; BlackBox Q&A is unavailable. Nothing else needs a key. |
| PSI (`/proc/pressure/*`), thermal counters | Those features are recorded as 0. Common in VMs, containers and WSL. |
| `notify-send` / a desktop session | Notifications are skipped with a warning in the log. |
| systemd | Run `python cognios_as_daemon.py` directly instead of `cognios start`. |
| root / `CAP_SYS_NICE` | FocusOS runs observe-only and changes no process priorities (see README, "Privileges for FocusOS"). This is the normal state for development. |

**WSL2** works for the collectors, OS Doctor, BlackBox and tests (PSI depends on the
WSL kernel). **macOS / Windows** are not supported for the daemon; you can still
work on pure-Python logic (rule engine, attribution, diagnosis helpers) and its tests.

## Dashboard without real load

To work on the UI without generating real load, create `simulation_state.json`
in the repo root (it is git-ignored). While it is active the dashboard shows
simulated metrics and the daemon does not overwrite the simulated FocusOS state:

```json
{"active": true, "workload": "CODING", "cpu_pct": 45, "memory_pct": 35}
```

Set `"active": false` or delete the file to return to live data.

## Where things are

- `cognios_as_daemon.py`: starts all worker threads; good place to start reading.
- `collectors/`: telemetry; `focusos/`: workload detection + priorities;
  `os_doctor/`: anomaly detection + diagnosis; `blackbox/`: flight recorder;
  `dashboard/`: UI.
- Databases (`*.db`) and logs are created at runtime and are git-ignored; delete
  them to start fresh.

---

# Development Workflow

All development follows the GitHub Issue → Branch → Pull Request workflow.

```
Star ⭐ & Fork the Repo
   ↓
Find or Open an Issue
   ↓
Comment & Get Assigned by the Maintainer
   ↓
Create a Branch in Your Fork
   ↓
Implement Changes
   ↓
Commit & Push
   ↓
Open Pull Request
   ↓
Code Review
   ↓
Merge
```

Direct pushes to the `main` branch are **not allowed**.

---

# Before You Start: Claiming an Issue

Contributors cannot assign themselves on GitHub, so assignment works through comments:

1. **Star ⭐ and fork the repository.** Both are required before you contribute
   or open a pull request. Use the **Star** and **Fork** buttons at the top of the
   [repository page](https://github.com/devlup-labs/CogniOS), and do all your work in your fork.
2. **Find an issue.** New here? Start with
   [`good first issue`](https://github.com/devlup-labs/CogniOS/labels/good%20first%20issue).
   Anything labelled `help wanted` is open for anyone.
3. **Ask to be assigned.** Comment on the issue with a short plan (2–3 lines on
   how you would fix it). The maintainer assigns it, usually first come, first served,
   but a clear plan wins over "can I work on this?".
4. **Wait for the assignment before opening a PR.** Pull requests for issues
   assigned to someone else, or with no issue at all, may be closed. Typos and
   one-line doc fixes are the exception.
5. **Up to 3 issues at a time.** You may hold at most **3 open assigned issues**
   (only one of them `level: hard`). Once the PR for one of them is merged or
   approved, or you release it, you can ask for another.
6. **Keep it moving.** If there is no PR or update within **7 days** of
   assignment, the maintainer may unassign the issue and give it to someone else.
   Busy? Just comment and say so; that's fine.
7. **Something missing?** Open an issue using a template (bug, feature, docs)
   and wait for a maintainer to label it `status: approved` before starting
   work on new features. Good ideas can earn more points, see below.
8. **SWoC timing.** You can start working and open your PR as soon as you're
   assigned. PRs are reviewed as they come in, but merged only on or after
   **1 January 2027**, so they count for SWoC.
9. **Rules are enforced strictly.** Not following this guide (for example
   opening a PR before being assigned, skipping the star/fork, deleting parts
   of the PR template, ticking checklist items you didn't do, not linking the
   issue with `Closes #N`, or not disclosing AI use), or undoing a requirement
   later, means the PR will not be merged, or its `SWoC27` and level labels
   are removed so it doesn't count for points. Repeated violations can also
   lead to being unassigned from your issues.

## Earn more points with your own ideas

You don't have to pick from the existing issues. **Proposing your own feature or
reporting a problem you found can earn you more points:** if it is a good,
substantial issue, the maintainer labels it `level: hard`, the level that gives
the most points.

- **What counts:** a useful new feature, a serious bug with steps to reproduce,
  or a real performance or security improvement.
- **What doesn't:** typos, formatting, renames, duplicates, or one task split
  into several small issues. These get a lower level or are closed.
- **How:** open an issue with a template, explain the problem and your proposed
  solution, and say that you want to work on it. Wait for `status: approved` and
  the assignment before you start.
- **Security holes:** never in a public issue; report them as described in
  [SECURITY.md](SECURITY.md).

`level: hard` is only for work that really needs design, research or deep system
knowledge. The maintainer makes the final decision on the level.

## Labels

| Label | Meaning |
| :--- | :--- |
| `good first issue` | Small, well-defined, good for your first PR |
| `level: easy` / `level: medium` / `level: hard` | Expected difficulty (programs like SWoC use this for points) |
| `help wanted` | Open for anyone to claim |
| `module: collectors` / `focusos` / `os-doctor` / `blackbox` / `dashboard` / `installer` / `ci-docs` | Area of the code |
| `type: bug` / `type: feature` / `type: docs` / `type: test` / `type: refactor` / `type: security` | Kind of change |
| `status: needs triage` / `status: approved` / `status: in progress` / `status: blocked` | Where the issue stands |
| `SWoC27` | Counts for Social Winter of Code 2027; the maintainer adds it (and the level) before merge |

Program points, if any, follow the program's own rules; the maintainer applies the
labels, so please don't ask for label changes on your own PR.

---

# Branch Naming Convention

Star and fork the repository (if you haven't already), then create a new branch in your fork from the latest `main`:

```bash
git clone https://github.com/<you>/CogniOS.git && cd CogniOS
git remote add upstream https://github.com/devlup-labs/CogniOS.git
git fetch upstream && git switch -c fix/<short-description> upstream/main
```

Before pushing, rebase on the latest `main` (`git fetch upstream && git rebase upstream/main`).

Use the following naming convention:

```
feature/<short-description>
fix/<short-description>
docs/<short-description>
refactor/<short-description>
test/<short-description>
```

Examples:

```
feature/process-monitor
feature/anomaly-detector
fix/cpu-parser
docs/backend-api
refactor/cache-layer
```

---

# Coding Standards

Please ensure your code follows these guidelines:

* Write clean and readable code.
* Use meaningful variable and function names.
* Follow the coding style used within the module.
* Keep functions small and focused.
* Avoid unnecessary complexity.
* Remove unused code before submitting a Pull Request.
* Add comments only where they improve understanding.

---

# Documentation

Every contribution should include documentation updates whenever applicable.

Documentation may include:

* Function descriptions
* API endpoint updates
* Architecture changes
* README updates
* Module documentation

If your implementation changes the behavior of a module, its documentation should also be updated.

---

# Commit Message Guidelines

Write clear and descriptive commit messages.

Recommended format:

```
feat: implement process telemetry collector
fix: resolve memory parsing issue
docs: update backend documentation
refactor: simplify scheduler logic
test: add telemetry unit tests
```

Avoid vague commit messages such as:

```
update
changes
fixed stuff
final
temp
```

---

# Pull Request Guidelines

Before opening a Pull Request:

* You have **starred and forked** the repository, and the PR comes from your fork.
* The issue is **assigned to you**, and the PR description says `Closes #<issue>`.
* Your branch is up to date with `main` and has no merge conflicts.
* `PYTHONPATH=. python -m unittest discover tests` passes, and new behaviour has a test.
* You updated the relevant docs (README, module README, CONTRIBUTING).
* You filled in the PR template, including how you tested it.

An automatic comment on your PR lists what is missing, and it is updated when you
edit the description or push commits. Keep every checkbox line of the PR template,
unticked if it does not apply. After you star the repository or get the issue
assigned, edit the description to run the check again. The comment does not block
merging or replace review.

Keep pull requests **small and focused**: one issue per PR, no unrelated
reformatting or renames, no new dependencies without discussing them in the
issue first. Large changes are easier to review as a series of small PRs.

Changes to what the daemon does to the user's system (process priorities,
`install.sh`, `uninstall.sh`, systemd unit, anything run with `sudo`) need
extra care: describe the impact on users' systems in the PR, and expect the
maintainer to test it on a real machine before merging; see [MAINTAINERS.md](MAINTAINERS.md).

## Using AI tools

AI assistants are fine, but you are responsible for every line you submit:
understand it, test it, and be able to explain it in review. Say in the PR
description if a significant part was generated. PRs that are clearly
unreviewed generated code (invented APIs, unrelated changes, failing tests)
will be closed.

---

# Code Review

Every Pull Request is reviewed by the maintainer. There is one reviewer, so
please be patient: we aim for a first review within 3–5 days during SWoC.
Small, focused PRs get reviewed fastest.

Reviewers may request improvements, refactoring, tests, or documentation.
Push new commits to the same branch to address comments (don't open a new PR),
reply to each comment or resolve it, then re-request review. PRs with no
response to review comments for **14 days** may be closed; you can reopen when
you are back.

---

# Testing

Before submitting a Pull Request, verify that:

* `PYTHONPATH=. python -m unittest discover tests` passes (CI runs it on every PR).
* Existing functionality remains unaffected.
* New functionality works as intended.
* Any applicable tests pass successfully.

Do not submit code that does not compile.

## When CI fails

Open the failed check and see **which step** failed:

* **`Run unit tests`, `Ruff (errors only)`, `Shell scripts parse` or
  `Check syntax of every module`:** your change broke something. Fix it and push again.
* **`Run actions/checkout`, `Set up Python` or `Install core dependencies`,
  with `503`, `500`, `timed out` or `Could not connect to server` in the
  log:** GitHub (or PyPI) is having an outage, not your code. Check <https://www.githubstatus.com>, wait, then
  re-run: **Checks → Re-run failed jobs** (or push an empty commit if you
  can't re-run). Don't change your code to "fix" it.

---

# Reporting Bugs

When reporting a bug, include:

* Description of the issue
* Steps to reproduce
* Expected behavior
* Actual behavior
* Relevant logs or screenshots (if available)

---

# Feature Requests

Good feature ideas can be labelled `level: hard` and earn more points; see
[Earn more points with your own ideas](#earn-more-points-with-your-own-ideas).

When proposing a new feature, include:

* Problem being solved
* Proposed solution
* Module(s) affected
* Expected outcome

Discuss major architectural changes before beginning implementation.

---

# Code of Conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md). Please be respectful and collaborative.

---

# Getting Help

* **Quick questions and setup help:** our [Discord server](https://discord.gg/Y26FAsynyB). Post in the `#help` forum with a tag. Claim issues on GitHub, not on Discord.
* **Questions about the code or an idea:** [GitHub Discussions](https://github.com/devlup-labs/CogniOS/discussions).
* **Stuck on your assigned issue:** comment on the issue and mention @coderTanisha22.
* **Security problems:** never in public; see [SECURITY.md](SECURITY.md).
* **Bigger project ideas** (for longer programs such as GSoC-style projects):
  see [docs/ROADMAP.md](docs/ROADMAP.md) and open a discussion before you start.

Everyone taking part is expected to follow our [Code of Conduct](CODE_OF_CONDUCT.md).

Happy coding! 🚀
