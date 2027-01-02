"""Helpers for grouping processes into applications."""

import os
from collections import defaultdict


_EXITED_STATUSES = {"zombie", "dead", "terminated", "exited"}


def _is_active(process):
    """Return whether a process record represents a live process."""
    if process.get("is_valid") is False:
        return False

    status = str(process.get("status") or "").lower()
    return status not in _EXITED_STATUSES


def _executable_key(process):
    """Build a normalized identity from executable path or process name."""
    executable = process.get("exe")

    if executable:
        normalized = os.path.normcase(os.path.normpath(str(executable)))
        return ("exe", normalized)

    name = str(process.get("name") or "").strip().casefold()
    if name:
        return ("name", name)

    return None


def _number(value):
    """Safely convert process metrics to a number."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def group_processes_by_app(processes):
    """
    Group active processes by executable identity and process-tree lineage.

    Processes with the same executable are grouped only when connected
    through a chain of processes with that executable. Processes without
    an identifiable executable may inherit their nearest identifiable
    ancestor's group.
    """
    active = [
        dict(process)
        for process in processes
        if _is_active(process)
    ]

    by_pid = {}
    for index, process in enumerate(active):
        pid = process.get("pid")
        if pid is not None:
            by_pid[pid] = index

    identity_cache = {}

    def resolve_identity(index):
        if index in identity_cache:
            return identity_cache[index]

        process = active[index]

        # Group all direct children of kthreadd (PID 2) together.
        if process.get("ppid") == 2:
            identity = ("kernel-threads", "", "", 2)
            identity_cache[index] = identity
            return identity

        own_key = _executable_key(process)

        visited = {index}
        parent_pid = process.get("ppid")

        if own_key:
            # Find the highest same-executable ancestor in this branch.
            root_index = index

            while parent_pid is not None:
                parent_index = by_pid.get(parent_pid)

                if parent_index is None or parent_index in visited:
                    break

                visited.add(parent_index)
                parent = active[parent_index]
                parent_key = _executable_key(parent)

                if parent_key is not None and parent_key != own_key:
                    break

                if parent_key == own_key:
                    root_index = parent_index

                parent_pid = parent.get("ppid")

            root_pid = active[root_index].get("pid")
            anchor = root_pid if root_pid is not None else root_index

            identity = ("app", own_key[0], own_key[1], anchor)
            identity_cache[index] = identity
            return identity

        # An unidentified process can inherit its nearest identifiable
        # ancestor's group, but traversal must remain cycle-safe.
        while parent_pid is not None:
            parent_index = by_pid.get(parent_pid)

            if parent_index is None or parent_index in visited:
                break

            visited.add(parent_index)

            if _executable_key(active[parent_index]):
                identity = resolve_identity(parent_index)
                identity_cache[index] = identity
                return identity

            parent_pid = active[parent_index].get("ppid")

        # Never merge unrelated unidentified processes.
        identity = ("unknown", "", "", index)
        identity_cache[index] = identity
        return identity

    grouped = defaultdict(list)

    for index, process in enumerate(active):
        grouped[resolve_identity(index)].append(process)

    result = []

    for key, members in grouped.items():
        members.sort(key=lambda item: _number(item.get("pid")))

        first_named = next(
            (item for item in members if item.get("name")),
            None,
        )

        if key[0] == "kernel-threads":
            app_name = "Kernel threads"
        elif key[0] == "app" and key[1] == "exe":
            app_name = os.path.basename(key[2]) or key[2]
        elif first_named:
            app_name = first_named["name"]
        else:
            app_name = (
                f"Unknown application ({members[0].get('pid', '?')})"
            )

        total_cpu = sum(
            _number(item.get("cpu", item.get("cpu_percent", 0)))
            for item in members
        )

        total_rss = sum(
            int(
                _number(item.get("rss_bytes"))
                or _number(item.get("rss_mb")) * 1024 * 1024
            )
            for item in members
        )

        total_ram = sum(
            _number(item.get("ram", item.get("memory_percent", 0)))
            for item in members
        )

        result.append({
            "app_name": app_name,
            "executable": key[2] if key[0] == "app" else None,
            "cpu": round(total_cpu, 1),
            "ram": round(total_ram, 2),
            "rss_bytes": total_rss,
            "rss_mb": round(total_rss / (1024 * 1024), 2),
            "process_count": len(members),
            "processes": members,
        })

    result.sort(
        key=lambda group: (group["cpu"], group["rss_bytes"]),
        reverse=True,
    )

    return result
