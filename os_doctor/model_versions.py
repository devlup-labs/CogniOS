"""Training versions for the model and scaler saved together per workload."""
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import sklearn


def _read(path):
    if not path.exists():
        return {}
    versions = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(versions, dict):
        raise ValueError("Expected a workload-to-version mapping")
    return versions


def training_version(model_path, name):
    try:
        return _read(Path(model_path).with_name("manifest.json")).get(name, "unknown")
    except (OSError, ValueError):
        # A damaged or legacy manifest must not hide the original load error.
        return "unknown"


def record_version(model_path, name):
    path = Path(model_path).with_name("manifest.json")
    versions = _read(path)
    versions[name] = sklearn.__version__
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp_path = Path(tmp.name)
    try:
        temp_path.write_text(json.dumps(versions, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)
