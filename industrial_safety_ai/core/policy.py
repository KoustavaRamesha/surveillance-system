"""Shared detection and safety policy used by the desktop and web interfaces.

Both interfaces use the same per-label confidence thresholds, the same
supplementary fire/smoke model rules and the same fire confirmation. This keeps
the same footage from producing different results in different applications.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from config import (
    DEFAULT_CONFIDENCE,
    DEFAULT_FIRE_CONFIDENCE,
    DEFAULT_KNIFE_CONFIDENCE,
    DEFAULT_SMOKE_CONFIDENCE,
)
from rules import normalize_class_name


@dataclass(frozen=True)
class DetectionPolicy:
    confidence: float = DEFAULT_CONFIDENCE
    knife_confidence: float = DEFAULT_KNIFE_CONFIDENCE
    fire_confidence: float = DEFAULT_FIRE_CONFIDENCE
    smoke_confidence: float = DEFAULT_SMOKE_CONFIDENCE
    # Labels the supplementary fire/smoke model is responsible for.
    fire_smoke_labels: tuple[str, ...] = ("fire", "smoke")

    def inference_confidence(self) -> float:
        """Lowest threshold that still lets every enabled label pass the filter."""
        return min(
            self.confidence,
            self.knife_confidence,
            self.fire_confidence,
            self.smoke_confidence,
        )

    def supplemental_inference_confidence(self) -> float:
        return min(self.fire_confidence, self.smoke_confidence)

    def threshold_for(self, label: str) -> float:
        normalized = normalize_class_name(label)
        if normalized == "knife":
            return self.knife_confidence
        if normalized == "fire":
            return self.fire_confidence
        if normalized == "smoke":
            return self.smoke_confidence
        return self.confidence

    def passes(self, detection: dict[str, Any]) -> bool:
        threshold = self.threshold_for(str(detection.get("label", "")))
        return float(detection.get("confidence", 0.0)) >= threshold

    def filter_detections(self, detections: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """Apply per-label thresholds to detections from the primary model."""
        return [detection for detection in detections if self.passes(detection)]

    def supplemental_labels(self, available_labels: Iterable[str]) -> set[str]:
        """Fire/smoke labels that the primary model cannot detect."""
        normalized = {normalize_class_name(str(label)) for label in available_labels}
        return set(self.fire_smoke_labels) - normalized

    def filter_supplemental(
        self,
        detections: Iterable[dict[str, Any]],
        missing_labels: set[str],
    ) -> list[dict[str, Any]]:
        """Keep only missing fire/smoke labels that pass their own threshold."""
        result: list[dict[str, Any]] = []
        for detection in detections:
            label = normalize_class_name(str(detection.get("label", "")))
            if label in missing_labels and self.passes(detection):
                result.append(detection)
        return result
