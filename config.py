import os
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "cognios_telemetry.db")
AUTO_REFRESH = 2  # seconds between dashboard refreshes
TELEMETRY_RETENTION_SEC = 86400  # 24-hour rolling retention for layer1_sys and layer2_proc
TELEMETRY_PRUNE_INTERVAL_SEC = 60  # Run telemetry retention cleanup once every 60 seconds


# OS Doctor Config
# All paths are absolute (built from BASE_DIR) so they do not depend on the
# folder you run a script from. Canonical calibration/training DB lives at
# ./os_doctor.db (beside ./cognios_telemetry.db), while LLM alerts live at
# os_doctor/alerts.db.
OS_DOCTOR_DB_PATH = os.path.join(BASE_DIR, "os_doctor.db")
ALERTS_DB_PATH = os.path.join(BASE_DIR, "os_doctor", "alerts.db")
ALERTS_TABLE_NAME = "alerts"
OS_DOCTOR_MODELS_DIR = os.path.join(BASE_DIR, "os_doctor", "models")
OS_DOCTOR_HOST_MODELS_DIR = os.path.join(BASE_DIR, "os_doctor", "host_models")

# Rolling per-workload host IQR calibration settings (bounded healthy window)
OS_DOCTOR_ROLLING_WINDOW = 120
OS_DOCTOR_ROLLING_MIN_TICKS = 5
OS_DOCTOR_ROLLING_WARMUP_TICKS = 20
OS_DOCTOR_ROLLING_MAX_BLEND = 0.80

# Persistent host feature reservoir & rate-limited background refit settings
OS_DOCTOR_RESERVOIR_CAP = 1024
OS_DOCTOR_REFIT_MIN_ROWS = 256
OS_DOCTOR_REFIT_COOLDOWN_SEC = 1800.0
OS_DOCTOR_REFIT_MIN_NEW_ROWS = 64

# Stateful multi-tick kernel guardrail persistence & DVFS thermal cooldown
OS_DOCTOR_GUARDRAIL_PERSISTENCE_TICKS = 3  # consecutive checks (15 s) before a rule alerts
OS_DOCTOR_BASELINE_CAPACITY = 1440         # 2 h of 5 s samples
OS_DOCTOR_BASELINE_MIN_SAMPLES = 720       # 1 h of learning before learned deviations can alert
OS_DOCTOR_Z_THRESHOLD = 6.0
OS_DOCTOR_Z_PERSISTENCE_CHECKS = 3
OS_DOCTOR_BASELINE_PATH = os.path.join(BASE_DIR, "os_doctor", "baseline.json")
OS_DOCTOR_GUARDRAIL_DVFS_THERMAL_COOLDOWN = 3

# Workload-specific baselines.
# Integer ID -> { name, table, model_path, scaler_path }
# 0 = Idle, 1 = Browsing, 2 = Coding, 3 = Gaming
WORKLOADS = {
    0: {
        "name": "idle",
        "table": "os_doctor_train_i",
        "model_path": os.path.join(OS_DOCTOR_MODELS_DIR, "iso_forest_idle.json"),
        "scaler_path": os.path.join(OS_DOCTOR_MODELS_DIR, "scaler_idle.json"),
    },
    1: {
        "name": "browsing",
        "table": "os_doctor_train_b",
        "model_path": os.path.join(OS_DOCTOR_MODELS_DIR, "iso_forest_browsing.json"),
        "scaler_path": os.path.join(OS_DOCTOR_MODELS_DIR, "scaler_browsing.json"),
    },
    2: {
        "name": "coding",
        "table": "os_doctor_train_c",
        "model_path": os.path.join(OS_DOCTOR_MODELS_DIR, "iso_forest_coding.json"),
        "scaler_path": os.path.join(OS_DOCTOR_MODELS_DIR, "scaler_coding.json"),
    },
    3: {
        "name": "gaming",
        "table": "os_doctor_train_g",
        "model_path": os.path.join(OS_DOCTOR_MODELS_DIR, "iso_forest_gaming.json"),
        "scaler_path": os.path.join(OS_DOCTOR_MODELS_DIR, "scaler_gaming.json"),
    },
}

# Untracked runtime host-adapted baselines (written by BackgroundHostRefitter).
HOST_WORKLOADS = {
    wid: {
        "name": cfg["name"],
        "table": cfg["table"],
        "model_path": os.path.join(OS_DOCTOR_HOST_MODELS_DIR, os.path.basename(cfg["model_path"])),
        "scaler_path": os.path.join(OS_DOCTOR_HOST_MODELS_DIR, os.path.basename(cfg["scaler_path"])),
    }
    for wid, cfg in WORKLOADS.items()
}

# FocusOS Rule Engine Config
RULE_CPU_ACTIVE_THRESHOLD = 2.0   # process CPU% to be "relevant"
RULE_RAM_ACTIVE_THRESHOLD = 150.0  # process RAM RSS in MB to be "relevant"
RULE_SYSTEM_CPU_CONTENTION = 35.0  # system CPU% before optimization triggers
RULE_ATTRIBUTION_THRESHOLD = 0.40  # workload must own >=40% of active CPU
RULE_PERSISTENCE_COUNT = 3     # consecutive cycles before CONFIRMED
RULE_COOLDOWN_SEC = 45    # seconds between policy changes
RULE_HISTORY_LEN = 8     # rolling history window size
RULE_MIN_EVIDENCE_SCORE = 1.5   # minimum combined evidence before considering
RULE_IDLE_CPU_THRESHOLD = 10.0  # system CPU% below which = IDLE
RULE_SCORE_WEIGHT_CPU = 0.55  # weight for CPU attribution in final score
RULE_SCORE_WEIGHT_RAM = 0.20  # weight for RAM attribution
RULE_SCORE_WEIGHT_EVIDENCE = 0.15  # weight for process evidence count
RULE_SCORE_WEIGHT_PERSISTENCE = 0.10  # weight for temporal persistence

# Blackbox config

DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
_DEPRECATED_GROQ_MODELS = frozenset({"qwen/qwen3.8-27b"})


def _normalize_groq_model(model_value) -> str:
    cleaned = str(model_value or "").strip()
    if not cleaned or cleaned in _DEPRECATED_GROQ_MODELS:
        return DEFAULT_GROQ_MODEL
    return cleaned


GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = _normalize_groq_model(os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL))
BLACKBOX_DB_PATH = os.path.join(BASE_DIR, "blackbox", "blackbox.db")
BLACKBOX_WINDOW_SEC = 1800  # 30 minutes
BLACKBOX_PRUNE_INTERVAL_SEC = 60 # Run database cleanup once every 60 seconds
BLACKBOX_CRASH_GAP_SEC = 30   # SIGKILL-only fallback, not the primary check

BLACKBOX_Z_THRESHOLD     = 2.8    # std deviations for spike
BLACKBOX_SLOPE_THRESHOLD = 0.003  # %/sec rise = suspicious
BLACKBOX_SUSTAINED_SEC   = 30     # spike must last this long
BLACKBOX_SUSTAINED_RATIO = 0.6    # 60% readings above threshold
BLACKBOX_TREND_WINDOW    = 600    # 10 min for slope calculation

# Alert / Telemetry thresholds
BLACKBOX_CPU_CRITICAL  = 90.0 # critical CPU usage threshold
BLACKBOX_MEM_CRITICAL  = 90.0 # critical memory usage threshold
BLACKBOX_ZOMBIE_LIMIT  = 10   # limit for zombie processes
BLACKBOX_TEMP_CRITICAL = 85.0 # critical temperature threshold
BLACKBOX_SWAP_CRITICAL = 80.0 # critical swap usage threshold

TRAINING_DATA_PATH = os.path.join(BASE_DIR, "blackbox", "training_vectors.jsonl")
ANOMALY_CHECK_INTERVAL_SEC = 5    # OS Doctor check cadence (one baseline sample per check)
ANOMALY_WARMUP_POLL_SEC = 10      # Faster poll cadence while OS Doctor is warming up
OS_DOCTOR_L1_WINDOW = 30          # ~30s contiguous L1 rows required to leave cold start
OS_DOCTOR_L2_WINDOW = 6           # ~30s contiguous L2 (5s) rows required to leave cold start

# User-editable configuration overrides from dashboard UI
CONFIG_OVERRIDES_PATH = os.path.join(BASE_DIR, "config_overrides.json")

_ANCHORED_PATH_KEYS = ("BLACKBOX_DB_PATH", "TRAINING_DATA_PATH", "DB_PATH", "OS_DOCTOR_DB_PATH", "ALERTS_DB_PATH")

def _normalize_override_value(key: str, val):
    if key in _ANCHORED_PATH_KEYS and isinstance(val, str) and val and not os.path.isabs(val):
        return os.path.join(BASE_DIR, val)
    return val

_LAST_OVERRIDES_MTIME: float | None = None


def _invalidate_dashboard_caches() -> None:
    import sys

    dp_mod = sys.modules.get("dashboard.data_provider")
    if dp_mod is not None and hasattr(dp_mod, "clear_dashboard_caches"):
        try:
            dp_mod.clear_dashboard_caches()
        except Exception:
            pass


def _apply_override_mapping(overrides: dict) -> dict:
    """Normalize override entries, update module globals, sync env vars, and clear caches."""
    import sys

    cfg_mod = sys.modules.get(__name__)
    normalized = {}
    for k, v in overrides.items():
        if k == "GROQ_MODEL":
            v = _normalize_groq_model(v)
        norm_val = _normalize_override_value(k, v)
        normalized[k] = norm_val
        globals()[k] = norm_val
        if cfg_mod is not None and k != "__name__":
            setattr(cfg_mod, k, norm_val)

    if "GROQ_MODEL" in normalized:
        model_val = str(normalized["GROQ_MODEL"]).strip()
        if model_val:
            os.environ["GROQ_MODEL"] = model_val
    if "GROQ_API_KEY" in normalized:
        key_val = str(normalized["GROQ_API_KEY"]).strip()
        if key_val:
            os.environ["GROQ_API_KEY"] = key_val

    _invalidate_dashboard_caches()
    return normalized


def load_config_overrides():
    global _LAST_OVERRIDES_MTIME
    if os.path.exists(CONFIG_OVERRIDES_PATH):
        try:
            _LAST_OVERRIDES_MTIME = os.path.getmtime(CONFIG_OVERRIDES_PATH)
            import json
            with open(CONFIG_OVERRIDES_PATH, "r") as f:
                overrides = json.load(f)
            if isinstance(overrides, dict):
                _apply_override_mapping(overrides)
        except Exception:
            pass


def reload_config_overrides_if_changed() -> bool:
    """Reload config_overrides.json if modified since last load."""
    try:
        if not os.path.exists(CONFIG_OVERRIDES_PATH):
            return False
        mtime = os.path.getmtime(CONFIG_OVERRIDES_PATH)
        if _LAST_OVERRIDES_MTIME is None or mtime > _LAST_OVERRIDES_MTIME:
            load_config_overrides()
            return True
    except Exception:
        pass
    return False


def save_config_overrides(updates: dict):
    """Saves user config changes from UI to config_overrides.json and updates current module globals."""
    global _LAST_OVERRIDES_MTIME
    import json

    updates = dict(updates)
    if "GROQ_MODEL" in updates:
        updates["GROQ_MODEL"] = _normalize_groq_model(updates["GROQ_MODEL"])
    existing = {}
    if os.path.exists(CONFIG_OVERRIDES_PATH):
        try:
            with open(CONFIG_OVERRIDES_PATH, "r") as f:
                existing = json.load(f)
        except Exception:
            pass
    normalized_updates = {k: _normalize_override_value(k, v) for k, v in updates.items()}
    existing.update(normalized_updates)
    with open(CONFIG_OVERRIDES_PATH, "w") as f:
        json.dump(existing, f, indent=2)

    try:
        _LAST_OVERRIDES_MTIME = os.path.getmtime(CONFIG_OVERRIDES_PATH)
    except OSError:
        pass
    _apply_override_mapping(normalized_updates)

# Load overrides on initial module import
load_config_overrides()


