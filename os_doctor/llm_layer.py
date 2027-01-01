import os
import json
import time
import math
import re
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from typing import Any, Dict, Optional

try:
    from groq import Groq
except ImportError:
    Groq = None

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None

from os_doctor.alerts_db import create_connection, ensure_wal_mode, init_alerts_db
import config
from config import ALERTS_DB_PATH, ALERTS_TABLE_NAME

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

GROQ_API_KEY = (
    os.environ.get("GROQ_API_KEY")
    or getattr(config, "GROQ_API_KEY", "")
)
GROQ_MODEL = (
    os.environ.get("GROQ_MODEL")
    or getattr(config, "GROQ_MODEL", "llama-3.3-70b-versatile")
)

GEMMA_API_KEY = (
    os.environ.get("GEMMA_API_KEY")
    or os.environ.get("GEMINI_API_KEY")
    or os.environ.get("gem_api_key")
)
GEMMA_MODEL = os.environ.get("GEMMA_MODEL", "gemma-4-26b-a4b-it")

REQUEST_TIMEOUT_MS = 15_000        # fail fast rather than block the daemon loop
POLL_INTERVAL_S = 10
TOP_N_METRICS = 4                  # extra deviant metrics given to Groq for context
COOLDOWN_SECONDS = 300             # skip re-calling the API for a near-identical anomaly

DIAGNOSES_TABLE_NAME = "diagnoses"

SYSTEM_PROMPT = """You are OSDoctor, a systems reliability assistant. You \
will be given the single worst-offending process (name, pid, the metric \
that flagged it, and its exact value), plus a few other deviant system \
metrics for context.

Respond with ONLY a JSON object, no markdown fences, no commentary, in \
exactly this shape:
{
  "cause": "<one sentence stating what happened, using the EXACT numbers given to you>",
  "suggested_action": "<one concrete, actionable step>"
}

Do NOT invent numbers not given to you. Do NOT include severity or \
confidence — those are computed separately. If no single process stands \
out, base "cause" on the system-level metrics instead and say so plainly.
"""


# ---------------------------------------------------------------------------
# Process <-> metric correlation
# ---------------------------------------------------------------------------

def build_process_table(metadata_row: dict, raw_row: dict) -> list:
    """
    metadata_row: {"cpu_1_pid": ..., "cpu_1_name": ..., "ram_2_status": ..., ...}
    raw_row:      {"cpu_1_cpu_peak": 91.2, "ram_2_peak": 512.0, ...}

    Both are flat dicts keyed by the same slot prefix (cpu_1, cpu_2, ...,
    ram_1, ram_2, ...). This re-groups them per slot AND attaches the real
    metric value for that slot, so each process record is self-contained:
    name + pid + the number that made it stand out.
    """
    slots = {}
    for key, value in metadata_row.items():
        parts = key.split("_")
        if len(parts) < 3:
            continue
        prefix, idx, field = parts[0], parts[1], "_".join(parts[2:])
        slot_key = f"{prefix}_{idx}"
        slots.setdefault(slot_key, {"slot": slot_key, "kind": prefix})[field] = value

    for slot_key, fields in slots.items():
        prefix, idx = slot_key.split("_")
        if prefix == "cpu":
            fields["metric_label"] = "CPU peak %"
            fields["metric_value"] = raw_row.get(f"cpu_{idx}_cpu_peak")
        elif prefix == "ram":
            fields["metric_label"] = "RAM peak (MB)"
            fields["metric_value"] = raw_row.get(f"ram_{idx}_peak")
            fields["open_fds"] = raw_row.get(f"ram_{idx}_open_fds")

    return list(slots.values())


def get_top_process(process_table: list) -> Optional[dict]:
    """
    Picks the single worst offender by metric_value, skipping empty slots
    (name is blank/0 when fewer than 5 processes were captured that tick).
    Returns None if nothing usable was found — caller falls back to
    system-level metrics only.
    """
    candidates = []
    for record in process_table:
        name = record.get("name")
        if name in (None, "", 0, 0.0):
            continue
        try:
            value = float(record.get("metric_value"))
        except (TypeError, ValueError):
            continue
        candidates.append((value, record))

    if not candidates:
        return None

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def get_top_system_metrics(raw_row: dict, scaled_row: dict, top_n: int = TOP_N_METRICS) -> list:
    """
    Ranks by |scaled value| (comparable across differently-scaled metrics),
    returns the RAW value for readability.
    """
    numeric_items = []
    for name, scaled_value in scaled_row.items():
        try:
            scaled_f = float(scaled_value)
            raw_f = float(raw_row.get(name))
        except (TypeError, ValueError):
            continue
        numeric_items.append((name, raw_f, scaled_f))

    numeric_items.sort(key=lambda triple: abs(triple[2]), reverse=True)
    return numeric_items[:top_n]


# ---------------------------------------------------------------------------
# Deterministic severity / confidence (unchanged — not left to the LLM)
# ---------------------------------------------------------------------------

def determine_issue_label(top_process: Optional[dict], top_metrics: list) -> str:
    """
    Short human-readable label for what KIND of anomaly this is — the
    "Detected Issue" line on the report card. Derived from whichever
    signal is strongest, same rule-based reasoning as severity: this
    needs to be consistent every time, not left to the LLM to phrase
    differently on each call.
    """
    if top_process and top_process.get("kind") == "cpu":
        return "High CPU utilization"
    if top_process and top_process.get("kind") == "ram":
        return "High memory utilization"

    # No single process stood out — fall back to whichever system metric
    # deviated most (top_metrics is already sorted by |deviation|).
    if top_metrics:
        worst_name = top_metrics[0][0]
        if "swap" in worst_name:
            return "Memory pressure (high swap usage)"
        if "disk" in worst_name:
            return "High disk I/O"
        if "net" in worst_name:
            return "Network anomaly"
        if "cpu_frequency" in worst_name:
            # A clock-speed change, not load: calling it "High CPU" is wrong
            # when CPU usage itself is low.
            return "CPU frequency change"
        if "context_switch" in worst_name or "nr_running" in worst_name:
            return "Scheduler congestion"
        if "cpu" in worst_name:
            return "High CPU utilization"
        if "memory" in worst_name:
            return "High memory utilization"
        if "load_avg" in worst_name or "ctx_switches" in worst_name:
            return "Scheduler congestion"

    return "Unclassified anomaly"


def compute_severity_and_confidence(anomaly_score: Optional[float], top_process: Optional[dict]) -> tuple:
    """
    Rule-based on purpose: thresholds should fire the same way every time,
    which an LLM can't reliably guarantee. Tune these to your environment.
    """
    cpu_value = None
    if top_process and top_process.get("kind") == "cpu":
        try:
            cpu_value = float(top_process.get("metric_value"))
        except (TypeError, ValueError):
            cpu_value = None

    if cpu_value is not None and cpu_value >= 85:
        severity = "High"
    elif cpu_value is not None and cpu_value >= 60:
        severity = "Medium"
    elif anomaly_score is not None and anomaly_score <= -0.15:
        severity = "High"
    elif anomaly_score is not None and anomaly_score <= -0.05:
        severity = "Medium"
    else:
        severity = "Low"

    if anomaly_score is not None:
        confidence = round(min(99.0, max(50.0, abs(anomaly_score) * 400)), 1)
    else:
        confidence = 60.0

    return severity, confidence


# ---------------------------------------------------------------------------
# Cooldown / deduplication cache
# ---------------------------------------------------------------------------
_recent_calls: Dict[tuple, tuple] = {}


def _metric_snapshot(top_process, top_metrics):
    """Match raw values by name, independently of the ranking order."""
    values = {("system", name): raw for name, raw, _ in top_metrics}
    if top_process:
        values[("process", top_process.get("metric_label", ""))] = top_process.get("metric_value")
    return values


def _display_values(process, metrics):
    """Keep the numeric inputs as shown to the model, keyed independently of rank."""
    values = {}
    for name, raw, scaled in metrics:
        values["raw", name] = f"{raw:.2f}"
        values["score", name] = f"{scaled:+.2f}"
    if process:
        values["peak"] = f"{float(process['metric_value']):.2f}"
        for key in ("pid", "ppid"):
            if process.get(key) is not None:
                values[key] = str(process[key])
    return values


def _quotes_match(fields, previous, current):
    """A quoted number must still match at the precision used in the answer."""
    text = f"{fields.get('cause')} {fields.get('suggested_action')}"
    with localcontext() as ctx:
        number_pattern = r"[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
        units = r"(?:[KMGT]?i?B(?:/s|ps)?|bytes?|ms|s|[KMGT]?Hz)"
        pattern = rf"(?<![\w.])({number_pattern})(?:(%)(?!\w)|(?={units}(?!\w))|(?!\w))(?!\.\d)"
        for number, percent in re.findall(pattern, text, flags=re.IGNORECASE):
            quoted = Decimal(number.replace(",", ""))
            digits = min(len(number.partition(".")[2]), 2)

            def matches(value, require_all=False):
                # Models can use either conventional or half-even rounding.
                results = []
                for rounding in (ROUND_HALF_UP, ROUND_HALF_EVEN):
                    ctx.rounding = rounding
                    results.append(Decimal(format(Decimal(value), f".{digits}f")) == quoted)
                return all(results) if require_all else any(results)

            # Ambiguous quotes must still agree with every matching input.
            for key, old in previous.items():
                if key in ("pid", "ppid"):
                    try:
                        if not percent and Decimal(old) == quoted and current.get(key) != old:
                            return False
                    except InvalidOperation:
                        if current.get(key) != old:
                            return False
                elif old != current.get(key) and not (percent and key[0] == "score"):
                    value = Decimal(old)
                    if not value.is_finite():
                        return False
                    if not matches(value):
                        continue
                    if key not in current or not matches(current[key], require_all=True):
                        return False
    return True


def _metrics_close(previous, current):
    """Allow one percentage point or 5% of the original magnitude (zero stays zero)."""
    if previous.keys() != current.keys():
        return False
    for key, old in previous.items():
        _, name = key
        try:
            old, new = float(old), float(current[key])
        except (TypeError, ValueError, OverflowError):
            return False
        if not (math.isfinite(old) and math.isfinite(new)):
            return False
        name = name.lower()
        percentage = ("percent" in name or "%" in name or "_psi_" in name
                      or name == "cpu_iowait_time")
        tolerance = 1.0 if percentage else abs(old) * 0.05
        if abs(new - old) > tolerance:
            return False

    return True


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
        f"  - {name}: {raw_value:.2f} (robust anomaly score: {scaled_value:+.2f}; 0 is typical)"
        for name, raw_value, scaled_value in top_metrics
    ) or "  (no additional metrics available)"

    return f"""ANOMALY DETECTED

Worst-offending process:
{process_block}

Other deviant system metrics:
{metric_lines}

Respond with the JSON object described in your instructions."""


# ---------------------------------------------------------------------------
# LLM Diagnosis: Groq API (Primary) with multi-model fallback & optional Gemini
# ---------------------------------------------------------------------------

# Which engine produced the last call_llm() answer, e.g. "Groq (llama-3.3-70b)";
# None when nothing answered. Read by process_alert() so the dashboard can say
# where a diagnosis came from. The LLM daemon runs in a single thread.
last_llm_source: Optional[str] = None

# Stored as the engine of diagnoses written without any LLM.
RULE_BASED_ENGINE = "Rule-based (no LLM reachable)"


def call_llm(user_prompt: str, retries: int = 2) -> Optional[str]:
    """
    Calls Groq API as primary engine, with fallback models and optional Gemini.
    Sets last_llm_source to the engine that answered.
    """
    global last_llm_source
    last_llm_source = None
    # 1. Primary: Groq API
    effective_groq_key = (
        os.environ.get("GROQ_API_KEY")
        or getattr(config, "GROQ_API_KEY", "")
    )
    if effective_groq_key and effective_groq_key != "your_groq_api_key_here" and Groq is not None:
        configured_model = (
            os.environ.get("GROQ_MODEL")
            or getattr(config, "GROQ_MODEL", "llama-3.3-70b-versatile")
        )
        models_to_try = [configured_model]
        for fallback in ("llama-3.3-70b-versatile", "llama-3.1-8b-instant"):
            if fallback not in models_to_try:
                models_to_try.append(fallback)

        try:
            client = Groq(api_key=effective_groq_key, timeout=15.0)
            for m in models_to_try:
                try:
                    completion = client.chat.completions.create(
                        model=m,
                        messages=[
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user_prompt},
                        ],
                        temperature=0.2,
                        max_tokens=300,
                        response_format={"type": "json_object"},
                    )
                    text = completion.choices[0].message.content
                    if text and text.strip():
                        last_llm_source = f"Groq ({m})"
                        return text.strip()
                except Exception as exc:
                    err_s = str(exc).lower()
                    if "response_format" in err_s or "json_object" in err_s:
                        try:
                            completion = client.chat.completions.create(
                                model=m,
                                messages=[
                                    {"role": "system", "content": SYSTEM_PROMPT},
                                    {"role": "user", "content": user_prompt},
                                ],
                                temperature=0.2,
                                max_tokens=300,
                            )
                            text = completion.choices[0].message.content
                            if text and text.strip():
                                last_llm_source = f"Groq ({m})"
                                return text.strip()
                        except Exception:
                            pass
                    print(f"[llm_layer] Groq attempt with '{m}' failed: {exc}")
                    continue
        except Exception as exc:
            print(f"[llm_layer] Groq initialization error: {exc}")

    # 2. Secondary fallback: Gemini API if GEMMA_API_KEY is configured
    if GEMMA_API_KEY and genai is not None:
        last_error = None
        for attempt in range(retries + 1):
            try:
                client = genai.Client(
                    api_key=GEMMA_API_KEY,
                    http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
                )
                response = client.models.generate_content(
                    model=GEMMA_MODEL,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        response_mime_type="application/json",
                        temperature=0.2,
                        max_output_tokens=200,
                    ),
                )
                text = getattr(response, "text", None)
                if text:
                    last_llm_source = f"Gemini ({GEMMA_MODEL})"
                return text
            except Exception as e:
                last_error = e
                time.sleep(1.5 * (attempt + 1))
        print(f"[llm_layer] Gemini fallback failed: {last_error}")

    return None

# Alias for backward compatibility
call_gemma = call_llm

def validate_groq_model() -> Optional[str]:
    """Check whether the configured Groq model is available.

    Returns a warning message when validation fails, otherwise None.
    Saves the result for the dashboard to display.
    """
    def save_status(valid, warning=None):
        status = {
            "model": configured_model,
            "valid": valid,
            "warning": warning,
        }
        try:
            with open(config.GROQ_MODEL_STATUS_PATH, "w") as status_file:
                json.dump(status, status_file)
        except OSError as exc:
            print(f"[llm_layer] Could not save Groq validation status: {exc}")

    effective_groq_key = (
        os.environ.get("GROQ_API_KEY")
        or getattr(config, "GROQ_API_KEY", "")
    )

    configured_model = (
        os.environ.get("GROQ_MODEL")
        or getattr(config, "GROQ_MODEL", "llama-3.3-70b-versatile")
    )

    # Skip validation when no API key is configured.
    if (
        not effective_groq_key
        or effective_groq_key == "your_groq_api_key_here"
    ):
        save_status(None)
        return None

    if Groq is None:
        warning = "Groq SDK is not installed. Install it to validate the configured model."
        print(f"[llm_layer] WARNING: {warning}")
        save_status(False, warning)
        return warning

    try:
        client = Groq(api_key=effective_groq_key, timeout=15.0)
        available_models = client.models.list()
        model_ids = {model.id for model in available_models.data}

        if configured_model not in model_ids:
            warning = (
                f"Configured Groq model '{configured_model}' "
                "is not available for this account. "
                "Please check the model name in AI settings."
            )
            print(f"[llm_layer] WARNING: {warning}")
            save_status(False, warning)
            return warning

        print(
            f"[llm_layer] Groq model '{configured_model}' "
            "validated successfully."
        )
        save_status(True)
        return None

    except Exception as exc:
        warning = (
            f"Could not validate Groq model '{configured_model}': {exc}"
        )
        print(f"[llm_layer] WARNING: {warning}")
        save_status(False, warning)
        return warning



def parse_llm_response(raw_text: Optional[str]) -> dict:
    if not raw_text or not raw_text.strip():
        return {
            "cause": "Anomaly detected, but the explanation model returned no output.",
            "suggested_action": "Check your GROQ_API_KEY and network connection.",
        }

    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned.replace("json\n", "", 1).replace("json", "", 1)

    try:
        parsed = json.loads(cleaned)
        parsed.setdefault("cause", "unknown")
        parsed.setdefault("suggested_action", "")
        return parsed
    except json.JSONDecodeError:
        return {"cause": cleaned[:500], "suggested_action": ""}


_ACTION_BY_ISSUE = {
    "High CPU utilization": "Check whether that process is expected to be busy; lower its priority (renice) or stop it if it is runaway.",
    "High memory utilization": "Watch that process's memory for steady growth (a leak); restart or close it if it keeps climbing.",
    "Memory pressure (high swap usage)": "Close memory-heavy applications or add swap/RAM; the system is paging to disk.",
    "High disk I/O": "Find the process doing heavy reads/writes (e.g. iotop) and pause it if it is not urgent.",
    "Network anomaly": "Check connectivity and which process is using the network; retransmits point to a poor link.",
    "Scheduler congestion": "Too many runnable tasks for the cores; reduce parallel jobs or deprioritise background work.",
    "CPU frequency change": "Usually power management (battery saver, thermal limits); check the power profile and temperatures if the system feels slow.",
}

# Used instead of _ACTION_BY_ISSUE when no single process stood out, so the
# action never points at "that process" when there isn't one.
_SYSTEM_WIDE_ACTION_BY_ISSUE = {
    "High CPU utilization": "No single process is responsible: check overall load with top or htop and any background jobs (updates, indexing, builds).",
    "High memory utilization": "No single process is responsible: check total memory use with free -h and close applications you don't need.",
}


def build_rule_based_explanation(issue: str, top_process: Optional[dict], top_metrics: list) -> dict:
    """Plain-language cause/action built only from measured values.

    Used when no LLM (Groq or Gemini) is reachable, so OS Doctor
    stays useful without an API key and never invents numbers.
    """
    if top_process:
        try:
            value = f"{float(top_process.get('metric_value')):.1f}"
        except (TypeError, ValueError):
            value = "an unusual value"
        cause = (f"{top_process.get('name')} (PID {top_process.get('pid')}) reached "
                 f"{top_process.get('metric_label')} = {value}")
    else:
        cause = "No single process stood out; the anomaly is system-wide"

    if top_metrics:
        # `scaled` is the RobustScaler output, (value - median) / IQR, not a
        # difference from the baseline; where training data had no spread the
        # IQR is 1, so the score would just repeat the raw value as a "delta".
        details = ", ".join(
            f"{name} = {raw:.2f} (anomaly score {scaled:+.1f}, typical is 0)"
            for name, raw, scaled in top_metrics[:3]
        )
        cause += f". Most unusual system metrics: {details}."
    else:
        cause += "."

    default_action = "Review the processes and metrics above; no LLM was available for a detailed explanation."
    if top_process:
        action = _ACTION_BY_ISSUE.get(issue, default_action)
    else:
        action = _SYSTEM_WIDE_ACTION_BY_ISSUE.get(issue) or _ACTION_BY_ISSUE.get(issue, default_action)
    return {"cause": cause, "suggested_action": action}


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
            engine            TEXT,
            FOREIGN KEY (alert_id) REFERENCES {ALERTS_TABLE_NAME}(id)
        )
    ''')
    cursor = conn.cursor()
    cursor.execute(f"PRAGMA table_info({DIAGNOSES_TABLE_NAME})")
    cols = {row[1] for row in cursor.fetchall()}
    for col, col_type in [("issue", "TEXT"), ("cause", "TEXT"), ("severity", "TEXT"),
                          ("suggested_action", "TEXT"), ("confidence", "REAL"),
                          ("created_at", "TEXT DEFAULT CURRENT_TIMESTAMP"), ("engine", "TEXT")]:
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
            (alert_id, issue, cause, severity, suggested_action, confidence, engine)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            alert_id,
            diagnosis.get("issue"),
            diagnosis.get("cause"),
            diagnosis.get("severity"),
            diagnosis.get("suggested_action"),
            diagnosis.get("confidence"),
            diagnosis.get("engine"),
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
        WHERE d.id IS NULL AND a.skipped = 0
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
        raw_row = data_payload["raw"]
        scaled_row = data_payload["scaled"]
        if not all(isinstance(v, dict) for v in (metadata_row, raw_row, scaled_row)):
            raise TypeError("alert metadata, raw, and scaled must be JSON objects")
        anomaly_score = data_payload.get("anomaly_score")
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        print(f"[llm_layer] alert {alert_id}: malformed row, skipping ({e})")
        conn.execute(f"UPDATE {ALERTS_TABLE_NAME} SET skipped = 1 WHERE id = ?", (alert_id,))
        conn.commit()
        return

    process_table = build_process_table(metadata_row, raw_row)
    top_process = get_top_process(process_table)
    top_metrics = get_top_system_metrics(raw_row, scaled_row)

    severity, confidence = compute_severity_and_confidence(anomaly_score, top_process)
    issue = determine_issue_label(top_process, top_metrics)

    key = (top_process.get("name") if top_process else None, issue)
    metrics = _metric_snapshot(top_process, top_metrics)
    snapshot = _display_values(top_process, top_metrics)
    now = time.time()
    for expired_key, cached in list(_recent_calls.items()):
        if now - cached[0] >= COOLDOWN_SECONDS:
            del _recent_calls[expired_key]
    entry = _recent_calls.get(key)
    llm_fields = None
    if entry:
        _, previous, old_snapshot, fields = entry
        finite_scores = all(math.isfinite(scaled) for _, _, scaled in top_metrics)
        if (fields and finite_scores and _metrics_close(previous, metrics)
                and _quotes_match(fields, old_snapshot, snapshot)):
            engine = fields.get("engine") or "LLM"
            if not engine.endswith(" (cached)"):
                engine += " (cached)"
            llm_fields = {**fields, "engine": engine}
            print(f"[llm_layer] alert {alert_id}: reusing recent explanation (cooldown active)")
        else:
            print(f"[llm_layer] alert {alert_id}: using current rule-based explanation (cooldown active)")
    else:
        raw_response = call_gemma(build_prompt(top_process, top_metrics))
        if raw_response is not None:
            llm_fields = parse_llm_response(raw_response)
            llm_fields["engine"] = last_llm_source or "LLM"
            # Failed calls remain retryable on the next alert.
            _recent_calls[key] = (time.time(), metrics, snapshot, llm_fields.copy())

    if llm_fields is None:
        llm_fields = build_rule_based_explanation(issue, top_process, top_metrics)
        llm_fields["engine"] = RULE_BASED_ENGINE

    diagnosis = {
        "issue": issue,
        "cause": llm_fields.get("cause"),
        "severity": severity,
        "suggested_action": llm_fields.get("suggested_action"),
        "confidence": confidence,
        "engine": llm_fields.get("engine"),
    }

    write_diagnosis(conn, alert_id, diagnosis)
    print(f"[llm_layer] alert {alert_id} -> {issue} | {severity} ({confidence}%): {diagnosis['cause']}")


def run_llm_daemon(poll_interval=POLL_INTERVAL_S):
    ensure_wal_mode(ALERTS_DB_PATH)
    conn = create_connection(ALERTS_DB_PATH)
    init_alerts_db(conn)
    init_diagnoses_table(conn)

    validate_groq_model()

    print("[llm_layer] Listening for new alerts...")
    try:
        while True:
            try:
                for alert_id, metadata_json, data_json in fetch_undiagnosed_alerts(conn):
                    process_alert(conn, alert_id, metadata_json, data_json)
            except sqlite3.Error as e:
                print(f"[llm_layer] DB error: {e}")
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\n[llm_layer] Stopped.")
    finally:
        conn.close()


if __name__ == "__main__":
    run_llm_daemon()
