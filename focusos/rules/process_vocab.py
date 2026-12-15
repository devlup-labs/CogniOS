"""Semantic workload bucket definitions and process matching rules (Rust PyO3 RegexSet + pure-Python fallback)."""

from __future__ import annotations

import json
import os
import re

from focusos.kernel import require_rust_kernel

_VOCAB_JSON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "process_vocab.json")
with open(_VOCAB_JSON_PATH, "r", encoding="utf-8") as _vf:
    _VOCAB_DATA = json.load(_vf)

ALL_WORKLOAD_CLASSES = tuple(_VOCAB_DATA["all_workload_classes"])

WORKLOAD_BUCKETS = {
    bucket: set(tokens)
    for bucket, tokens in _VOCAB_DATA["buckets"].items()
}

# Critical system/session processes that must NEVER be modified by optimization
PROTECTED_NAMES = set(_VOCAB_DATA["protected"])
PROTECTED_PREFIXES = tuple(_VOCAB_DATA["protected_prefixes"])
NON_BUCKET_BINARIES = tuple(_VOCAB_DATA["non_bucket_binaries"])
FEATURE_TOKENS = _VOCAB_DATA["feature_tokens"]


def match_process_to_bucket(proc_name: str) -> str | None:
    """Matches a process name to a workload bucket using the Rust RegexSet."""
    if not proc_name or not isinstance(proc_name, str):
        return None
    return require_rust_kernel().match_process_to_bucket_rs(proc_name)


def match_processes_batch(proc_names: list[str]) -> list[str | None]:
    """Batch-matches process names using Rust RegexSet in a single FFI call."""
    cleaned = [n if isinstance(n, str) else "" for n in proc_names]
    return list(require_rust_kernel().match_processes_batch_rs(cleaned))


def is_protected_process(proc_name: str) -> bool:
    """Returns True if the process name belongs to the protected system process list."""
    if not proc_name or not isinstance(proc_name, str):
        return True
    return bool(require_rust_kernel().is_protected_process_rs(proc_name))


if __name__ == "__main__":
    assert match_process_to_bucket("gcc") == "COMPILATION"
    assert match_process_to_bucket("cc1plus") == "COMPILATION"
    assert match_process_to_bucket("chrome") == "BROWSING"
    assert match_process_to_bucket("google-chrome") == "BROWSING"
    assert match_process_to_bucket("code") == "CODING"
    assert match_process_to_bucket("bash") == "CODING"
    assert match_process_to_bucket("ffmpeg") == "MEDIA_PROCESSING"
    assert match_process_to_bucket("random_proc") is None
    assert is_protected_process("systemd") is True
    assert is_protected_process("gcc") is False
    assert is_protected_process("uninitialized") is False
    print("[✔] process_vocab tests passed successfully.")
