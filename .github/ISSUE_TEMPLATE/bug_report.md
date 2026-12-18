---

name: Bug Report
about: Report an issue or unexpected behavior in the project.
title: "[Bug]: "
labels: bug
assignees: ""
---

# Bug Report

## Summary

Provide a brief description of the bug.

---

## Module

Specify the module where the issue occurs.

Example:

* Telemetry
* OSDoctor
* FocusOS
* Blackbox
* Installer / CLI (`install.sh`, `cognios`)
* Tests / CI / Docs
* Dashboard

---

## Steps to Reproduce

Describe the steps required to reproduce the issue.

1.
2.
3.

---

## Expected Behavior

Describe what should happen.

---

## Actual Behavior

Describe what actually happens.

---

## Logs / Error Messages

Paste any relevant logs, stack traces, or terminal output. Useful sources:
`cognios logs` (installed service), the files in `logs/` (running from source),
and `dashboard.log`. Remove API keys and anything personal before pasting.

```text
```

---

## Screenshots

If applicable, attach screenshots or screen recordings.

---

## Environment

Please provide the following information:

* Distribution and version (e.g. Ubuntu 24.04):
* Kernel (`uname -r`):
* Python version (`python3 --version`, 3.11+ required):
* How CogniOS runs: installed service (`install.sh`) / from source / WSL / VM / container
* PSI available? (`cat /proc/pressure/cpu` works: yes / no)
* CogniOS commit (`git rev-parse --short HEAD`, if from source):
* UI: desktop window / browser (which one):

---

## Possible Solution (Optional)

If you have an idea of what might be causing the issue or how it could be fixed, describe it here.

---

## Additional Notes

Add any other information that may help reproduce or resolve the issue.
