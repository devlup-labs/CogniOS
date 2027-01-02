"""Isolation Forest anomaly prediction for OS Doctor — workload-aware."""
import logging
import os
import sqlite3
import time

import joblib
import pandas as pd
import sklearn

from os_doctor.alerts_db import save_model_status, write_to_alerts_table
from os_doctor.model_versions import training_version
from os_doctor.sustained import SustainedDetector
from os_doctor.featuring import get_inference_payload_predict, ML_FEATURES, scale_features
from os_doctor.habit_profile import HabitRules
from config import DB_PATH, WORKLOADS, OS_DOCTOR_HABIT_AWARE

logger = logging.getLogger(__name__)


class ModelLoadError(RuntimeError):
    """A saved model or scaler could not be deserialized."""


def _load_asset(path, workload):
    try:
        return joblib.load(path)
    except Exception as exc:
        # joblib can raise different exceptions depending on the pickled estimator.
        name = workload["name"]
        version = training_version(workload["model_path"], name)
        raise ModelLoadError(
            f"Could not load {os.path.basename(path)} for {name} "
            f"(trained with scikit-learn {version}, installed {sklearn.__version__}). "
            f"Retrain with python -m os_doctor.i_forest_train --workload {name}"
        ) from exc


def _load_workload_assets(workload_id):
    """
    Load the model and scaler for a given workload.

    Parameters
    ----------
    workload_id : int
        0 = Idle, 1 = Browsing, 2 = Coding, 3 = Gaming

    Returns
    -------
    (model, scaler, workload_name)

    Raises
    ------
    FileNotFoundError
        If the model or scaler has not been trained yet.
    ModelLoadError
        If either file could not be deserialized.
    """
    if workload_id not in WORKLOADS:
        raise ValueError(f"Unknown workload_id {workload_id}. Must be 0-3.")

    workload = WORKLOADS[workload_id]
    model_path = workload["model_path"]
    scaler_path = workload["scaler_path"]
    name = workload["name"]

    if not os.path.exists(model_path):
        raise FileNotFoundError(
            f"No trained model for workload '{name}' at '{model_path}'. "
            "Run training first."
        )
    if not os.path.exists(scaler_path):
        raise FileNotFoundError(
            f"No fitted scaler for workload '{name}' at '{scaler_path}'. "
            "Run training first."
        )

    model = _load_asset(model_path, workload)
    scaler = _load_asset(scaler_path, workload)
    return model, scaler, name


def _get_default_workload_id():
    """Default callback fetching latest workload from workload_events table or fallback."""
    try:
        import sqlite3
        conn = sqlite3.connect(DB_PATH, timeout=2.0)
        cursor = conn.cursor()
        cursor.execute("SELECT workload, ml_confidence FROM workload_events ORDER BY id DESC LIMIT 1")
        row = cursor.fetchone()
        conn.close()
        if row:
            wl_str = (row[0] or "").lower()
            conf = float(row[1] or 0.85)
            wl_map = {
                "idle": 0, "browsing": 1, "coding": 2, "compilation": 2,
                "media_processing": 2, "gaming": 3, "video_call": 1
            }
            return wl_map.get(wl_str, 2), conf
    except Exception:
        pass
    return 2, 0.85


def _load_models():
    # Pre-load all available workload models so switching is instant.
    models = {}
    failures = []
    for wid, workload in WORKLOADS.items():
        try:
            model, scaler, name = _load_workload_assets(wid)
            models[wid] = {"model": model, "scaler": scaler, "name": name}
            print(f"[predict] Loaded model for workload '{name}'")
        except FileNotFoundError as exc:
            # Idle is optional and isn't shipped with the other baselines.
            name = workload["name"]
            if name == "idle" and not any(os.path.exists(workload[k]) for k in ("model_path", "scaler_path")):
                continue
            message = f"{exc} Run python -m os_doctor.i_forest_train --workload {name}"
            failures.append(message)
            logger.warning("%s", message)
        except ModelLoadError as exc:
            failures.append(str(exc))
            logger.exception("%s", exc)

    try:
        save_model_status(len(models), failures)
    except sqlite3.Error:
        logger.exception("Could not save OS Doctor model status")
    return models


def score_sample(raw_df, model, scaler, workload_id, workload_name, focusos_confidence,
                 habit=None, timestamp=None, detector=None):
    """
    Score one sample. Returns (anomaly_score, data); data is the alert to store, or None.

    habit is a HabitRules for the habit-aware mode, timestamp the sample's time.
    detector is the workload's SustainedDetector; None scores with the forest only.
    """
    raw_df = raw_df[ML_FEATURES].apply(pd.to_numeric, errors="coerce").fillna(0.0)

    # Scale with the workload-specific scaler
    scaled_array = scaler.transform(raw_df.values)
    scaled_df = pd.DataFrame(scaled_array, columns=ML_FEATURES, index=raw_df.index)

    anomaly_score = model.decision_function(scaled_array)[0]
    flagged = model.predict(scaled_array)[0] == -1
    unusual = []

    if habit is not None:
        try:
            rescaled, unusual = habit.check(
                raw_df.to_dict(orient="records")[0], scaled_array, timestamp
            )
            if flagged:
                flagged = model.predict(rescaled)[0] == -1
        except Exception as e:
            print(f"[predict] Habit-aware check failed, using the forest only: {e}")

    raw = raw_df.to_dict(orient="records")[0]
    if detector is None:
        sources, triggered = (["isolation_forest"] if flagged else []), []
    else:
        sources, triggered = detector.evaluate(raw, -1 if flagged else 1)

    if not sources and not unusual:
        return anomaly_score, None

    data = {
        "raw": raw,
        "detectors": sources,
        "triggered_features": triggered,
        "scaled": scaled_df.to_dict(orient="records")[0],
        "workload_id": workload_id,
        "workload_name": workload_name,
        "focusos_confidence": focusos_confidence,
        "anomaly_score": round(anomaly_score, 4),
    }
    if habit is not None:
        data["rule"] = "forest" if sources else "quiet_hour"
        if unusual:
            data["unusual_for_hour"] = unusual
    return anomaly_score, data


def flag_anomaly(get_workload_id=None):
    """
    Continuously predict anomalies using the workload-specific baseline.

    Parameters
    ----------
    get_workload_id : callable, optional
        A function that returns the current workload integer (0-3).
        Called every tick so the baseline can switch dynamically when
        FocusOS detects a workload change. If None, reads from workload_events.
    """
    if get_workload_id is None:
        get_workload_id = _get_default_workload_id

    models = _load_models()
    if not models:
        logger.error("No models loaded. Anomaly detection is unavailable.")
        return

    print(f"[predict] Anomaly detection started. {len(models)} workload model(s) loaded.")
    warned_missing = set()
    previous = object()
    # "is True": an override of "false" must not switch it on.
    habit = HabitRules(DB_PATH) if OS_DOCTOR_HABIT_AWARE is True else None
    if habit is not None:
        print("[predict] Habit-aware mode on: load is compared with usage_profile.")

    try:
        while True:
            try:
                workload_input = get_workload_id()
                if isinstance(workload_input, (tuple, list)):
                    workload_id = workload_input[0]
                    focusos_confidence = float(workload_input[1]) if len(workload_input) > 1 and workload_input[1] is not None else 0.85
                elif isinstance(workload_input, dict):
                    workload_id = workload_input.get("workload_id")
                    focusos_confidence = float(workload_input.get("confidence", 0.85))
                else:
                    workload_id = workload_input
                    focusos_confidence = 0.85

                if workload_id not in models:
                    # Fallback to an available model (e.g. coding or first loaded)
                    fallback_id = 2 if 2 in models else next(iter(models.keys()))
                    if workload_id not in warned_missing:
                        warned_missing.add(workload_id)
                        missing = WORKLOADS.get(workload_id, {}).get("name", workload_id)
                        print(f"[predict] No '{missing}' model; using the "
                              f"'{models[fallback_id]['name']}' baseline instead. Train one with: "
                              f"python -m os_doctor.collect_training --workload {missing} && "
                              f"python -m os_doctor.i_forest_train --workload {missing}")
                    workload_id = fallback_id

                if workload_id != previous:
                    detector = SustainedDetector()
                    previous = workload_id
                assets = models[workload_id]
                model = assets["model"]
                scaler = assets["scaler"]
                name = assets["name"]

                # Get raw features (unscaled) — we scale with the workload-specific scaler.
                raw_df, _, metadata = get_inference_payload_predict(DB_PATH)

                if raw_df is None:
                    time.sleep(5)
                    continue

                anomaly_score, data = score_sample(
                    raw_df, model, scaler, workload_id, name, focusos_confidence,
                    habit, (metadata or {}).get("timestamp"), detector,
                )

                print(f"[{name}] Anomaly score: {round(anomaly_score, 4)} (FocusOS conf: {focusos_confidence})")

                if data is not None:
                    if data.get("rule") == "quiet_hour":
                        loads = ", ".join(f"{u['metric']} {u['value']} (usually {u['usual']})"
                                          for u in data["unusual_for_hour"])
                        print(f"[{name}] ⚠ Unusual load for this hour: {loads}")
                    else:
                        print(f"[{name}] ⚠ ANOMALY detected! Score: {round(anomaly_score, 4)}")
                    write_to_alerts_table(data, metadata)

            except Exception as e:
                print(f"[predict] Error in flag_anomaly: {e}")

            time.sleep(5)

    except KeyboardInterrupt:
        print("\n[predict] Anomaly detection stopped.")
