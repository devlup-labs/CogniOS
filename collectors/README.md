# Collectors

## Run-queue latency (`ebpf_runqlat.py`, optional)

Records how long tasks wait for a CPU and stores the p50, p95 and p99 of each
one-second sample, in microseconds, in `layer1_sys` (`runq_latency_p50_us`,
`runq_latency_p95_us`, `runq_latency_p99_us`). The values are estimates,
interpolated from a power-of-two histogram.

Requirements:

- Linux 4.9 or newer with eBPF and tracepoints enabled.
- Root. A normal user cannot load the program.
- BCC Python bindings and kernel headers from your distribution
  (`pip install bcc` is not the same package):
  - Ubuntu / Debian: `sudo apt install python3-bpfcc linux-headers-$(uname -r)`
  - Fedora: `sudo dnf install python3-bcc kernel-devel`
  - Arch: `sudo pacman -S python-bcc linux-headers`
- A virtual environment must be able to see the system package:
  `python3 -m venv --system-site-packages .venv`

If any requirement is missing, the daemon logs one warning and the three columns
stay empty (NULL). Everything else keeps working.

The service set up by `install.sh` runs as a normal user and its virtual
environment does not include system packages, so the columns stay empty there.
To collect them, run the daemon from source as root:
`sudo .venv/bin/python cognios_as_daemon.py`. Files created by that run, such as
the databases, belong to root.
