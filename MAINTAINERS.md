# Maintainers and Governance

## Maintainer

| GitHub | Role |
| :--- | :--- |
| [@coderTanisha22](https://github.com/coderTanisha22) (Tanisha Ray) | Maintainer and reviewer |

The maintainer is the code owner for the whole repository (`.github/CODEOWNERS`),
so every pull request requests her review automatically. She triages issues,
assigns them, reviews and merges pull requests, applies program labels (e.g. for
SWoC), and handles security reports and the roadmap.

## Roles

- **Contributors**: anyone who opens an issue, discussion or pull request.
- **Maintainer**: has write access and the final say on what is merged.

Regular contributors with several good merged pull requests may be invited to
help triage or review. New maintainers will be added to this file and to
`.github/CODEOWNERS`.

## How decisions are made

- Day-to-day changes are decided in the pull request review.
- Larger changes (new module, new dependency, database schema, anything that
  changes what the daemon does to the user's system) need an issue or
  discussion first, and the maintainer's agreement before work starts.

## Review and merge policy

- `main` is protected: no direct pushes; every change goes through a pull
  request with **CI passing**.
- Contributor pull requests need an **approving review from the maintainer**.
- Changes to `install.sh`, `uninstall.sh`, `focusos/optimisation.py`,
  `focusos/process_state.py` or `.github/workflows/` run with elevated
  privileges or affect every user's system: the PR must describe the impact,
  and the maintainer tests them on a real machine before merging.
- The maintainer's own changes also go through pull requests and CI; since
  there is no second reviewer, she may merge them once CI passes.
- Pull requests are **squash-merged** with a Conventional-Commit style title
  (`fix: ...`, `feat: ...`, `docs: ...`).
- With a single reviewer, the target is a first review within **3–5 days**
  during active programs (SWoC) and within a week otherwise. Small, focused PRs
  are reviewed fastest.

## Security

Security reports go to the maintainer privately; see [SECURITY.md](SECURITY.md).
