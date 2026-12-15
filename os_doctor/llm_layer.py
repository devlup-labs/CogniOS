import os
import json
import math
import time
import hashlib
import sqlite3
import threading
from typing import Any, Dict, Optional

from os_doctor.alerts_db import create_connection, ensure_wal_mode, init_alerts_db
from os_doctor.featuring import ML_FEATURES
from os_doctor.rule_diagnosis import (
    diagnose as rule_diagnose,
    select_best_baseline,
)
import config
from config import ALERTS_DB_PATH, ALERTS_TABLE_NAME
from utils.llm_client import LLMConfig, generate_text

from dotenv import load_dotenv
load_dotenv()

try:
    from notifier import notify, notify_critical
except ImportError:
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from notifier import notify, notify_critical

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

POLL_INTERVAL_S = 10
TOP_N_METRICS = 4                  # extra deviant metrics given to the optional polisher
COOLDOWN_SECONDS = 300             # skip re-calling the API for a near-identical anomaly

DIAGNOSES_TABLE_NAME = "diagnoses"

SYSTEM_PROMPT = """You are OSDoctor's wording assistant. A deterministic \
diagnosis has already selected the issue, cause, action, severity, and \
confidence. Improve only the wording of the supplied cause and suggested \
action without changing their meaning.

Respond with ONLY a JSON object, no markdown fences, no commentary, in \
exactly this shape:
{
  "cause": "<one sentence stating what happened, using the EXACT numbers given to you>",
  "suggested_action": "<one concrete, actionable step>"
}

Do NOT invent numbers or diagnoses. Do NOT include or change issue, severity, \
or confidence. If the supplied diagnosis is already clear, return it unchanged.
"""


# ---------------------------------------------------------------------------
# Process <-> metric correlation (unchanged from the Ollama version)
# ---------------------------------------------------------------------------

MIN_ACTIVE_CPU_PCT = 5.0
MIN_ACTIVE_RAM_MB = 256.0
SLEEPING_IDLE_RAM_MB = 512.0
RAM_MB_PER_100_CPU_PCT = 4096.0


def _pick_proc_field(metadata_row: dict, raw_row: dict, key: str):
    if metadata_row and metadata_row.get(key) is not None:
        return metadata_row.get(key)
    if raw_row:
        return raw_row.get(key)
    return None


def build_process_table(metadata_row: dict, raw_row: dict) -> list:
    """
    metadata_row: {"cpu_1_pid": ..., "cpu_1_name": ..., "cpu_1_cpu_peak": 91.2, ...}
    raw_row:      legacy fallback {"cpu_1_cpu_peak": 91.2, "ram_2_peak": 512.0, ...}

    Both are flat dicts keyed by the same slot prefix (cpu_1..5, ram_1..5).
    Reads process peaks, gradients, and open_fds from metadata_row first with
    a fallback to raw_row for historical alerts.db rows.
    """
    metadata_row = metadata_row or {}
    raw_row = raw_row or {}
    slots = {}

    for source in (metadata_row, raw_row):
        for key, value in source.items():
            parts = key.split("_")
            if len(parts) < 3:
                continue
            prefix, idx, field = parts[0], parts[1], "_".join(parts[2:])
            if prefix not in ("cpu", "ram") or not idx.isdigit():
                continue
            slot_key = f"{prefix}_{idx}"
            slot = slots.setdefault(slot_key, {"slot": slot_key, "kind": prefix})
            if field not in slot or slot[field] is None:
                slot[field] = value

    for slot_key, fields in slots.items():
        prefix, idx = slot_key.split("_")
        if prefix == "cpu":
            fields["metric_label"] = "CPU peak %"
            fields["metric_value"] = _pick_proc_field(metadata_row, raw_row, f"cpu_{idx}_cpu_peak")
            fields["metric_gradient"] = _pick_proc_field(metadata_row, raw_row, f"cpu_{idx}_cpu_peak_gradient")
        elif prefix == "ram":
            fields["metric_label"] = "RAM peak (MB)"
            fields["metric_value"] = _pick_proc_field(metadata_row, raw_row, f"ram_{idx}_peak")
            fields["metric_gradient"] = _pick_proc_field(metadata_row, raw_row, f"ram_{idx}_peak_gradient")
            fields["open_fds"] = _pick_proc_field(metadata_row, raw_row, f"ram_{idx}_open_fds")

    return list(slots.values())


def get_top_process(process_table: list) -> Optional[dict]:
    """
    Picks the single worst offender across active CPU and RAM process slots,
    ignoring empty/idle entries and normalizing CPU% against RAM (MB) so
    dormant resident memory cannot drown out active CPU hogs or system stalls.
    """
    candidates = []
    for record in process_table or []:
        name = record.get("name")
        if name in (None, "", 0, 0.0):
            continue
        name_clean = str(name).strip().lower()
        if name_clean in ("", "0", "0.0", "nan", "none", "idle", "system idle process", "swapper") or name_clean.startswith("swapper/"):
            continue

        status_clean = str(record.get("status") or "").strip().lower()
        if status_clean == "idle":
            continue

        try:
            value = float(record.get("metric_value"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value <= 0.0:
            continue

        grad_raw = record.get("metric_gradient")
        try:
            gradient = float(grad_raw) if grad_raw is not None else None
            if gradient is not None and not math.isfinite(gradient):
                gradient = None
        except (TypeError, ValueError):
            gradient = None

        kind = record.get("kind")
        if kind == "cpu":
            if value < MIN_ACTIVE_CPU_PCT:
                continue
            normalized_score = value / 100.0
        elif kind == "ram":
            actively_growing = gradient is not None and gradient >= 10.0
            if value < MIN_ACTIVE_RAM_MB and not actively_growing:
                continue
            if status_clean == "sleeping" and gradient is not None and gradient <= 0.0 and value < SLEEPING_IDLE_RAM_MB:
                continue
            normalized_score = value / RAM_MB_PER_100_CPU_PCT
        else:
            continue

        candidates.append((normalized_score, value, record))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def get_top_system_metrics(raw_row: dict, scaled_row: dict, top_n: int = TOP_N_METRICS) -> list:
    """
    Ranks by |scaled value| (comparable across differently-scaled metrics),
    returns the RAW value for readability.
    """
    if not isinstance(raw_row, dict) or not isinstance(scaled_row, dict):
        return []
    numeric_items = []
    for name, scaled_value in scaled_row.items():
        try:
            scaled_f = float(scaled_value)
            raw_f = float(raw_row.get(name))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(scaled_f) and math.isfinite(raw_f)):
            continue
        numeric_items.append((name, raw_f, scaled_f))

    numeric_items.sort(key=lambda triple: abs(triple[2]), reverse=True)
    return numeric_items[:top_n]


# ---------------------------------------------------------------------------
# Deterministic severity / confidence (unchanged — not left to the LLM)
# ---------------------------------------------------------------------------

ISSUE_LABELS_BY_FEATURE: Dict[str, str] = {
    # A. Scheduler / CPU contention
    "nr_running_per_core": "Scheduler congestion (run queue saturation)",
    "involuntary_context_switch_rate": "Scheduler congestion (context switch storm)",
    "uninterruptible_d_state_count": "Disk I/O stall (blocked D-state tasks)",
    # B. CPU
    "cpu_usage_percent": "High CPU utilization",
    "cpu_usage_percent_gradient": "CPU usage spike",
    "cpu_iowait_time": "High disk I/O (CPU I/O wait)",
    "cpu_psi_some_avg10": "CPU pressure stall",
    # C. Memory
    "memory_percent": "High memory utilization",
    "memory_percent_gradient": "Memory usage spike",
    "memory_psi_full_avg10": "Memory pressure stall",
    "direct_reclaim_rate": "Memory pressure (direct page reclaim)",
    "major_page_fault_rate": "Memory pressure (major page faults)",
    "swap_out_rate": "Memory pressure (high swap usage)",
    # D. Storage / I/O
    "disk_read_mb_s": "High disk read I/O",
    "disk_write_mb_s": "High disk write I/O",
    "io_latency": "High disk I/O latency",
    "io_psi_some_avg10": "Disk I/O pressure stall",
    "io_psi_full_avg10": "Severe disk I/O pressure stall",
    # E. Resource leaks
    "open_fds_gradient": "Resource leak (open file descriptors)",
    "thread_count_gradient": "Resource leak (rapid thread growth)",
    "zombie_process_count": "Resource leak (zombie process accumulation)",
    # F. Hardware / thermal
    "cpu_frequency_deviation": "Thermal throttling (CPU frequency drop)",
    "thermal_throttling_events": "Thermal throttling",
    # G. Network
    "tcp_retrans_rate": "Network anomaly (TCP retransmissions)",
}

# Non-CPU/non-memory domains (disk I/O, scheduler, leak, thermal, network)
# take precedence over resident CPU/RAM processes so system-level stalls are never masked.
PRIORITY_METRIC_FEATURES = frozenset({
    "nr_running_per_core",
    "involuntary_context_switch_rate",
    "uninterruptible_d_state_count",
    "cpu_iowait_time",
    "disk_read_mb_s",
    "disk_write_mb_s",
    "io_latency",
    "io_psi_some_avg10",
    "io_psi_full_avg10",
    "open_fds_gradient",
    "thread_count_gradient",
    "zombie_process_count",
    "cpu_frequency_deviation",
    "thermal_throttling_events",
    "tcp_retrans_rate",
})


def determine_issue_label(top_process: Optional[dict], top_metrics: list) -> str:
    """
    Deterministic human-readable label for all 24 ML_FEATURES.
    Prioritizes the top deviating metric when it signals disk I/O, scheduler,
    resource leak, thermal, or network anomalies (or strong baseline deviation),
    falling back to the top active CPU/RAM process when appropriate.
    """
    if top_metrics:
        top_entry = top_metrics[0]
        worst_name = top_entry[0] if isinstance(top_entry, (tuple, list)) and top_entry else str(top_entry)
        try:
            worst_dev = abs(float(top_entry[2])) if isinstance(top_entry, (tuple, list)) and len(top_entry) >= 3 else float("inf")
        except (TypeError, ValueError):
            worst_dev = float("inf")

        if worst_name in PRIORITY_METRIC_FEATURES:
            return ISSUE_LABELS_BY_FEATURE[worst_name]

        if worst_name in ISSUE_LABELS_BY_FEATURE and (top_process is None or worst_dev >= 1.0):
            return ISSUE_LABELS_BY_FEATURE[worst_name]

    if top_process and top_process.get("kind") == "cpu":
        return "High CPU utilization"
    if top_process and top_process.get("kind") == "ram":
        return "High memory utilization"

    if top_metrics:
        top_entry = top_metrics[0]
        worst_name = top_entry[0] if isinstance(top_entry, (tuple, list)) and top_entry else str(top_entry)
        if worst_name in ISSUE_LABELS_BY_FEATURE:
            return ISSUE_LABELS_BY_FEATURE[worst_name]

    return "Unclassified anomaly"


def compute_severity_and_confidence(anomaly_score: Optional[float], top_process: Optional[dict]) -> tuple:
    """
    Rule-based on purpose: thresholds should fire the same way every time,
    which an LLM can't reliably guarantee. Tune these to your environment.
    """
    cpu_value = None
    if isinstance(top_process, dict) and top_process.get("kind") == "cpu":
        try:
            cand = float(top_process.get("metric_value"))
            if math.isfinite(cand):
                cpu_value = cand
        except (TypeError, ValueError):
            cpu_value = None

    score_val: Optional[float] = None
    if anomaly_score is not None:
        try:
            cand_score = float(anomaly_score)
            if math.isfinite(cand_score):
                score_val = cand_score
        except (TypeError, ValueError):
            score_val = None

    if cpu_value is not None and cpu_value >= 85:
        severity = "High"
    elif cpu_value is not None and cpu_value >= 60:
        severity = "Medium"
    elif score_val is not None and score_val <= -0.15:
        severity = "High"
    elif score_val is not None and score_val <= -0.05:
        severity = "Medium"
    else:
        severity = "Low"

    if score_val is not None:
        confidence = round(min(99.0, max(50.0, abs(score_val) * 400)), 1)
    else:
        confidence = 60.0

    return severity, confidence


# ---------------------------------------------------------------------------
# Cooldown / deduplication cache
# ---------------------------------------------------------------------------
# In-memory only — {fingerprint: (timestamp, llm_fields)}. Caches the actual
# explanation text too, not just the timestamp, so a cooldown "skip" reuses
# the real cause/suggested_action from the last live call instead of
# printing a misleading "no output" placeholder.
_recent_calls: Dict[str, tuple] = {}
_recent_calls_lock = threading.Lock()
_MAX_RECENT_CALLS = 256


def _fingerprint(top_process: Optional[dict], anomaly_score: Optional[float]) -> str:
    """Groups anomalies by offending process name + rounded score, so minor
    noise between ticks doesn't count as a brand-new anomaly."""
    name = top_process.get("name") if isinstance(top_process, dict) else "system"
    try:
        score_f = float(anomaly_score) if anomaly_score is not None else 0.0
        if not math.isfinite(score_f):
            score_f = 0.0
    except (TypeError, ValueError):
        score_f = 0.0
    rounded_score = round(score_f, 1)
    raw = f"{name}:{rounded_score}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _prune_expired_recent_calls_locked(now: float) -> None:
    expired = [k for k, (ts, _fields) in _recent_calls.items() if now - ts > COOLDOWN_SECONDS]
    for k in expired:
        _recent_calls.pop(k, None)


def _get_cached_explanation(fingerprint: str) -> Optional[dict]:
    """Returns the cached llm_fields dict if still within cooldown, else prunes and returns None."""
    now = time.time()
    with _recent_calls_lock:
        entry = _recent_calls.get(fingerprint)
        if entry is None:
            return None
        cached_at, llm_fields = entry
        if now - cached_at > COOLDOWN_SECONDS:
            _recent_calls.pop(fingerprint, None)
            _prune_expired_recent_calls_locked(now)
            return None
        return llm_fields


def _store_explanation(fingerprint: str, llm_fields: dict) -> None:
    now = time.time()
    with _recent_calls_lock:
        _prune_expired_recent_calls_locked(now)
        if fingerprint not in _recent_calls and len(_recent_calls) >= _MAX_RECENT_CALLS:
            oldest_key = min(_recent_calls, key=lambda k: _recent_calls[k][0])
            _recent_calls.pop(oldest_key, None)
        _recent_calls[fingerprint] = (now, llm_fields)


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------

def build_prompt(top_process: Optional[dict], top_metrics: list) -> str:
    if top_process:
        process_block = (
            f"  name={top_process.get('name')} pid={top_process.get('pid')} "
            f"ppid={top_process.get('ppid')} status={top_process.get('status')}\n"
            f"  {top_process.get('metric_label')}: {float(top_process.get('metric_value')):.2f}"
        )
    else:
        process_block = "  (no single process stood out this tick)"

    metric_lines = "\n".join(
        f"  - {name}: {raw_value:.2f} (deviation from baseline: {scaled_value:+.2f})"
        for name, raw_value, scaled_value in top_metrics
    ) or "  (no additional metrics available)"

    return f"""ANOMALY DETECTED

Worst-offending process:
{process_block}

Other deviant system metrics:
{metric_lines}

Respond with the JSON object described in your instructions."""


def build_polish_prompt(diagnosis: dict, top_process: Optional[dict], top_metrics: list) -> str:
    """Give the polisher deterministic text plus bounded evidence for number checks."""
    evidence = build_prompt(top_process, top_metrics)
    deterministic = json.dumps(
        {
            "cause": diagnosis.get("cause") or "",
            "suggested_action": diagnosis.get("suggested_action") or "",
        },
        ensure_ascii=True,
    )
    return (
        "Polish the wording in this deterministic diagnosis while preserving its facts:\n"
        f"{deterministic}\n\nEvidence (do not add facts beyond this):\n{evidence}"
    )


# ---------------------------------------------------------------------------
# Optional wording polish through the shared provider client
# ---------------------------------------------------------------------------

def call_llm(user_prompt: str, retries: int = 2) -> Optional[str]:
    """Return optional wording polish without owning provider/network setup."""
    return generate_text(
        user_prompt,
        system_prompt=SYSTEM_PROMPT,
        config=LLMConfig.from_environment(config_module=config),
        response_json=True,
        temperature=0.2,
        max_tokens=300,
        retries=retries,
        offline_fallback=None,
    )

# Alias for backward compatibility (delegates dynamically so patching either works)
def call_gemma(user_prompt: str, retries: int = 2) -> Optional[str]:
    return call_llm(user_prompt, retries=retries)


def _get_rule_baselines() -> Dict[int, dict]:
    """No per-workload baselines exist any more; diagnosis falls back to the generic rules."""
    return {}


def _build_rule_fallback_diagnosis(
    raw_row: dict,
    metadata_row: dict,
    data_payload: dict,
    *,
    fallback_issue: str,
    fallback_confidence: float,
) -> dict:
    """Populate issue, cause, suggested_action, and confidence via rule_diagnosis.diagnose."""
    baselines = _get_rule_baselines()
    wid = data_payload.get("workload_id")
    workload_name = str(data_payload.get("workload_name") or "unknown")

    if wid in baselines:
        baseline = baselines[wid]
        workload_name = baseline.get("name", workload_name)
    elif baselines:
        _, baseline, _ = select_best_baseline(raw_row, baselines)
        workload_name = baseline.get("name", workload_name)
    else:
        baseline = {"name": workload_name, "center": {}, "scale": {}, "threshold": 0.0}

    raw_fc = data_payload.get("focusos_confidence")
    if raw_fc is None:
        focusos_conf = 80.0
    else:
        try:
            fc_val = float(raw_fc)
            focusos_conf = fc_val * 100.0 if 0.0 < fc_val <= 1.0 else fc_val
        except (TypeError, ValueError):
            focusos_conf = 80.0

    merged_metadata = {**raw_row, **metadata_row}
    rule_diag = rule_diagnose(
        raw=raw_row,
        baseline=baseline,
        metadata=merged_metadata,
        workload_name=workload_name,
        focusos_confidence=focusos_conf,
    )

    root_cause = str(rule_diag.get("root_cause") or "").strip()
    explanation = str(rule_diag.get("explanation") or "").strip()
    recommendations = rule_diag.get("recommendations") or []

    issue_label = root_cause.split(" — ")[0].strip() if root_cause else fallback_issue
    cause_parts = [part for part in (root_cause, explanation) if part]
    cause_text = ". ".join(
        p[:-1] if p.endswith(".") else p for p in cause_parts
    )
    if cause_text and not cause_text.endswith("."):
        cause_text += "."

    conf_obj = rule_diag.get("confidence")
    if isinstance(conf_obj, dict) and conf_obj.get("combined") is not None:
        rule_confidence = float(conf_obj["combined"])
    else:
        rule_confidence = float(fallback_confidence)

    return {
        "issue": issue_label or fallback_issue,
        "cause": cause_text or fallback_issue,
        "suggested_action": " ".join(str(r) for r in recommendations if r),
        "confidence": rule_confidence,
    }


def parse_llm_response(raw_text: Optional[str]) -> dict:
    if not raw_text or not raw_text.strip():
        return {"cause": "", "suggested_action": ""}

    cleaned = raw_text.strip()
    try:
        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            return {"cause": "", "suggested_action": ""}
        cause_val = parsed.get("cause")
        action_val = parsed.get("suggested_action")
        cause = str(cause_val).strip() if cause_val is not None else ""
        action = str(action_val).strip() if action_val is not None else ""
        return {"cause": cause[:1000], "suggested_action": action[:1000]}
    except json.JSONDecodeError:
        return {"cause": "", "suggested_action": ""}


# ---------------------------------------------------------------------------
# Storage (unchanged)
# ---------------------------------------------------------------------------

def init_diagnoses_table(conn):
    conn.execute(f'''
        CREATE TABLE IF NOT EXISTS {DIAGNOSES_TABLE_NAME} (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            alert_id          INTEGER NOT NULL,
            issue             TEXT,
            cause             TEXT,
            severity          TEXT,
            suggested_action  TEXT,
            confidence        REAL,
            created_at        TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (alert_id) REFERENCES {ALERTS_TABLE_NAME}(id)
        )
    ''')
    cursor = conn.cursor()
    cursor.execute(f"PRAGMA table_info({DIAGNOSES_TABLE_NAME})")
    cols = {row[1] for row in cursor.fetchall()}
    for col, col_type in [("issue", "TEXT"), ("cause", "TEXT"), ("severity", "TEXT"),
                          ("suggested_action", "TEXT"), ("confidence", "REAL"),
                          ("created_at", "TEXT DEFAULT CURRENT_TIMESTAMP")]:
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE {DIAGNOSES_TABLE_NAME} ADD COLUMN {col} {col_type}")
            except Exception:
                pass
    conn.commit()


_last_doctor_alert_time = 0.0


def write_diagnosis(conn, alert_id, diagnosis):
    conn.execute(
        f"""INSERT INTO {DIAGNOSES_TABLE_NAME}
            (alert_id, issue, cause, severity, suggested_action, confidence)
            VALUES (?, ?, ?, ?, ?, ?)""",
        (
            alert_id,
            diagnosis.get("issue"),
            diagnosis.get("cause"),
            diagnosis.get("severity"),
            diagnosis.get("suggested_action"),
            diagnosis.get("confidence"),
        ),
    )
    conn.commit()

    try:
        global _last_doctor_alert_time
        sev = str(diagnosis.get("severity") or "Normal").capitalize()
        # Only notify desktop for Critical and High severity anomalies to prevent alert spam
        if sev not in ("Critical", "High"):
            return

        now = time.monotonic()
        cooldown = 60 if sev == "Critical" else 300
        if now - _last_doctor_alert_time < cooldown:
            return

        _last_doctor_alert_time = now
        issue = diagnosis.get("issue") or "Anomaly Diagnosed"
        cause = diagnosis.get("cause") or ""
        msg = f"{issue}: {cause}" if cause else issue
        action = diagnosis.get("suggested_action")
        if action:
            msg += f" (Action: {action})"

        notify_critical(f"OS Doctor [{sev}] {msg}")
    except Exception:
        pass


def fetch_undiagnosed_alerts(conn):
    cursor = conn.execute(f"""
        SELECT a.id, a.metadata, a.data
        FROM {ALERTS_TABLE_NAME} a
        LEFT JOIN {DIAGNOSES_TABLE_NAME} d ON d.alert_id = a.id
        WHERE d.id IS NULL
        ORDER BY a.id ASC
    """)
    return cursor.fetchall()


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def process_alert(conn, alert_id, metadata_json, data_json):
    try:
        metadata_row = json.loads(metadata_json)
        data_payload = json.loads(data_json)
        if not isinstance(data_payload, dict):
            raise TypeError(f"Expected JSON object for alert data, got {type(data_payload).__name__}")
        raw_row = data_payload["raw"]
        scaled_row = data_payload["scaled"]
        if not isinstance(raw_row, dict) or not isinstance(scaled_row, dict):
            raise TypeError("Expected JSON objects for alert 'raw' and 'scaled' fields")
        if not isinstance(metadata_row, dict):
            metadata_row = {}
        raw_anom = data_payload.get("anomaly_score")
        try:
            anomaly_score = float(raw_anom) if raw_anom is not None else None
            if anomaly_score is not None and not math.isfinite(anomaly_score):
                anomaly_score = None
        except (TypeError, ValueError):
            anomaly_score = None
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        print(f"[llm_layer] alert {alert_id}: malformed row, skipping ({e})")
        return

    process_table = build_process_table(metadata_row, raw_row)
    top_process = get_top_process(process_table)
    top_metrics = get_top_system_metrics(raw_row, scaled_row)

    severity, confidence = compute_severity_and_confidence(anomaly_score, top_process)
    issue = determine_issue_label(top_process, top_metrics)

    # Diagnosis is always complete offline. The optional model is only allowed
    # to improve the wording of these deterministic cause/action fields.
    deterministic = _build_rule_fallback_diagnosis(
        raw_row,
        metadata_row,
        data_payload,
        fallback_issue=issue,
        fallback_confidence=confidence,
    )
    issue = deterministic["issue"]
    confidence = deterministic["confidence"]
    explanation_fields = {
        "cause": deterministic["cause"],
        "suggested_action": deterministic["suggested_action"],
    }

    fingerprint = _fingerprint(top_process, anomaly_score)
    cached_fields = _get_cached_explanation(fingerprint)

    if cached_fields is not None:
        print(f"[llm_layer] alert {alert_id}: reusing recent explanation (cooldown active)")
        explanation_fields.update({
            key: value
            for key, value in cached_fields.items()
            if key in explanation_fields and isinstance(value, str) and value.strip()
        })
    else:
        prompt = build_polish_prompt(explanation_fields, top_process, top_metrics)
        raw_response = call_gemma(prompt)
        if raw_response is not None and raw_response.strip():
            polished = parse_llm_response(raw_response)
            valid_polish = {
                key: value
                for key, value in polished.items()
                if key in explanation_fields and isinstance(value, str) and value.strip()
            }
            if valid_polish:
                explanation_fields.update(valid_polish)
                _store_explanation(fingerprint, dict(explanation_fields))

    diagnosis = {
        "issue": issue,
        "cause": explanation_fields["cause"],
        "severity": severity,
        "suggested_action": explanation_fields["suggested_action"],
        "confidence": confidence,
    }

    write_diagnosis(conn, alert_id, diagnosis)
    print(f"[llm_layer] alert {alert_id} -> {issue} | {severity} ({confidence}%): {diagnosis['cause']}")


def run_llm_daemon(poll_interval=POLL_INTERVAL_S, stop_event=None):
    conn = None
    print("[llm_layer] Listening for new alerts...")
    try:
        ensure_wal_mode(ALERTS_DB_PATH)
        conn = create_connection(ALERTS_DB_PATH)
        init_alerts_db(conn)
        init_diagnoses_table(conn)

        while not (stop_event is not None and stop_event.is_set()):
            try:
                for alert_id, metadata_json, data_json in fetch_undiagnosed_alerts(conn):
                    if stop_event is not None and stop_event.is_set():
                        break
                    process_alert(conn, alert_id, metadata_json, data_json)
            except sqlite3.Error as e:
                print(f"[llm_layer] DB error: {e}")
            if stop_event is not None:
                if stop_event.wait(timeout=poll_interval):
                    break
            else:
                time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\n[llm_layer] Stopped.")
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    run_llm_daemon()
