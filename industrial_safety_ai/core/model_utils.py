from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from rules import normalize_class_name

PRIMARY_MODEL_FILENAMES = (
    "yolo11m.pt",
    "yolo11s.pt",
    "yolo11n.pt",
    "yolov8s.pt",
    "yolov8n.pt",
)
FIRE_SMOKE_MODEL_FILENAMES = ("fire_smoke_yolo26.pt", "fire_smoke.pt")
FIRE_SMOKE_NAME_MARKERS = ("fire_smoke", "fire-smoke", "firesmoke")

# Feature -> normalized labels that must be available to detect it.
FEATURE_REQUIRED_LABELS: dict[str, tuple[str, ...]] = {
    "person_detection": ("person",),
    "restricted_area_intrusion": ("person",),
    "helmet_detection": ("helmet",),
    "missing_helmet": ("no_helmet",),
    "safety_vest": ("safety_vest",),
    "missing_vest": ("no_vest",),
    "knife": ("knife",),
    "fire": ("fire",),
    "smoke": ("smoke",),
}

FEATURE_DISPLAY_NAMES: dict[str, str] = {
    "person_detection": "Person detection",
    "restricted_area_intrusion": "Restricted area intrusion",
    "helmet_detection": "Helmet detection",
    "missing_helmet": "Missing helmet detection",
    "safety_vest": "Safety vest detection",
    "missing_vest": "Missing vest detection",
    "knife": "Knife detection",
    "fire": "Fire detection",
    "smoke": "Smoke detection",
}


def _existing_dirs(base_dir: Path | None, models_dir: Path | None) -> list[Path]:
    dirs: list[Path] = []
    for directory in (models_dir, base_dir):
        if directory is not None and directory.exists() and directory not in dirs:
            dirs.append(directory)
    return dirs


def _find_named(directories: list[Path], filenames: Iterable[str]) -> str | None:
    for filename in filenames:
        for directory in directories:
            candidate = directory / filename
            if candidate.is_file():
                return str(candidate)
    return None


def _is_fire_smoke_filename(path: Path) -> bool:
    lowered = path.name.lower()
    return any(marker in lowered for marker in FIRE_SMOKE_NAME_MARKERS)


def resolve_model_path(
    base_dir: Path | None = None,
    models_dir: Path | None = None,
) -> str | None:
    """Find the primary (general-purpose) detection model.

    Selection is by role, not alphabetically:
    1. A preferred general-purpose checkpoint name in models_dir, then base_dir.
    2. Any other .pt checkpoint that is not a fire/smoke checkpoint.

    Fire/smoke checkpoints are never returned as the primary model.
    """
    directories = _existing_dirs(base_dir, models_dir)

    preferred = _find_named(directories, PRIMARY_MODEL_FILENAMES)
    if preferred:
        return preferred

    for directory in directories:
        candidates = sorted(
            path
            for path in directory.glob("*.pt")
            if path.is_file() and not _is_fire_smoke_filename(path)
        )
        if candidates:
            return str(candidates[0])

    return None


def resolve_fire_smoke_model_path(
    base_dir: Path | None = None,
    models_dir: Path | None = None,
) -> str | None:
    """Find the supplementary fire/smoke checkpoint, or None if not installed."""
    directories = _existing_dirs(base_dir, models_dir)

    explicit = _find_named(directories, FIRE_SMOKE_MODEL_FILENAMES)
    if explicit:
        return explicit

    for directory in directories:
        candidates = sorted(
            path
            for path in directory.glob("*.pt")
            if path.is_file() and _is_fire_smoke_filename(path)
        )
        if candidates:
            return str(candidates[0])

    return None


def normalize_model_labels(names: Any) -> set[str]:
    """Return the normalized class labels of a YOLO ``names`` mapping or iterable."""
    if names is None:
        return set()
    values = names.values() if isinstance(names, dict) else names
    labels: set[str] = set()
    for value in values:
        text = str(value).strip()
        if text:
            labels.add(normalize_class_name(text))
    return labels


def model_capabilities(labels: Any) -> dict[str, bool]:
    """Map each supported feature to True when all required labels are present."""
    normalized = normalize_model_labels(labels)
    return {
        feature: all(required in normalized for required in required_labels)
        for feature, required_labels in FEATURE_REQUIRED_LABELS.items()
    }


def missing_capabilities(capabilities: dict[str, bool]) -> list[str]:
    """Return feature names that are not available."""
    return [feature for feature, available in capabilities.items() if not available]


def format_missing_capabilities(capabilities: dict[str, bool]) -> str:
    """Human-readable list of features that cannot work with the loaded models."""
    missing = missing_capabilities(capabilities)
    if not missing:
        return "All detection features available"
    names = [FEATURE_DISPLAY_NAMES.get(feature, feature) for feature in missing]
    return "Unavailable: " + ", ".join(names)
