# Security Policy

CogniOS runs as a background service on people's machines, reads system and
process information, can change process priorities, and stores an optional LLM
API key. We take security reports seriously.

## Reporting a vulnerability

**Please do not open a public issue, discussion or pull request for a security
problem.**

Report it privately through GitHub:
**[Report a vulnerability](https://github.com/devlup-labs/CogniOS/security/advisories/new)**
(Security tab → "Report a vulnerability").

Please include:

- what an attacker can do, and what they need first (e.g. a local unprivileged
  user, a malicious process name, network access);
- steps to reproduce or a proof of concept;
- the CogniOS commit and your distribution/kernel;
- any fix you suggest.

## What to expect

This is a volunteer, student-run project, so these are targets, not guarantees:

| Step | Target |
| :--- | :--- |
| Acknowledge your report | within 3 days |
| Confirm or decline the issue | within 7 days |
| Fix or mitigation for confirmed high/critical issues | within 30 days |

The project has a single maintainer, so these are best-effort. We will keep you updated, credit you in the advisory unless you prefer
otherwise, and agree on a disclosure date with you.

## Supported versions

CogniOS has no versioned releases yet. Security fixes are made on the `main`
branch only; update with `cognios update` (installed) or `git pull` (source).

## Scope

In scope, for example:

- privilege escalation through the daemon, the installer (`install.sh`, which
  runs with `sudo`) or the `cognios` CLI;
- one local user affecting another user's processes or reading their data;
- code or HTML injection into the dashboard through process names, telemetry
  or LLM output;
- leaking the stored API key (`.env`, `config_overrides.json`);
- the daemon changing process priorities in a way it cannot undo.

Out of scope:

- vulnerabilities in third-party dependencies with no CogniOS-specific impact
  (Dependabot tracks these; a PR bumping the version is welcome);
- attacks that already require root on the machine;
- the content of LLM answers (they are advisory only).

## Secrets

Never commit API keys. `.env` and `config_overrides.json` are git-ignored; use
`.env.example` as the template. If you accidentally push a key, revoke it at the
provider immediately (removing the commit is not enough: it stays in git history
and forks) and tell a maintainer.
