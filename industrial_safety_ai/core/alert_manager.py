from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any, Dict, List

from rules import is_loggable_incident, normalize_class_name, recommendation_for_event, severity_for_event
from evidence import save_incident_frame
from database import add_incident
from core.sms_notifier import send_sms_alert


class AlertManager:
    def __init__(self, cooldown_seconds: int = 10, notification_service=None, metrics=None):
        self.cooldown_seconds = cooldown_seconds
        self.notification_service = notification_service
        self.metrics = metrics
        self._last_logged: Dict[str, datetime] = {}

    def _event_key(self, camera_id: str, zone_name: str, event_type: str) -> str:
        return f"{camera_id}:{zone_name}:{normalize_class_name(event_type)}"

    def process_detections(
        self,
        camera_id: str,
        camera_name: str,
        detections: List[Dict[str, Any]],
        annotated_frame,
        source_type: str = "live",
        session_id: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Process detections for a camera, log incidents if rules matched, and return list of logged incidents."""
        logged: List[Dict[str, Any]] = []
        now = datetime.now()
        for det in detections:
            label = normalize_class_name(det.get("label", ""))
            if not is_loggable_incident(label):
                continue

            zone_name = det.get("zone", "") or "Global"
            key = self._event_key(camera_id, zone_name, label)
            last = self._last_logged.get(key)
            if last is not None:
                elapsed = (now - last).total_seconds()
                if elapsed < self.cooldown_seconds:
                    continue

            # Use the original capture time when the frame carried it.
            captured_at = det.get("captured_at")
            try:
                event_time = datetime.fromtimestamp(float(captured_at)) if captured_at is not None else now
            except (TypeError, ValueError, OSError):
                event_time = now
            timestamp = event_time.strftime("%Y-%m-%d %H:%M:%S")

            # Save the evidence image. A storage failure must not block the
            # incident record or its notification.
            incident_id_tag = uuid.uuid4().hex[:8]
            filename_tag = f"{camera_id}_{label}_{incident_id_tag}"
            evidence_path = None
            evidence_error = None
            try:
                evidence_path = save_incident_frame(annotated_frame, label, filename_tag)
            except Exception as exc:
                evidence_error = str(exc)

            severity = severity_for_event(label)
            recommendation = recommendation_for_event(label)

            db_id = add_incident(
                event_type=label,
                severity=severity,
                zone=zone_name,
                confidence=float(det.get("confidence", 0.0)),
                recommendation=recommendation,
                evidence_image_path=str(evidence_path) if evidence_path is not None else "",
                status="Open",
                timestamp=timestamp,
                camera_id=camera_id,
                camera_name=camera_name,
                source_type=source_type,
                session_id=session_id,
            )

            # Active Alert: Send SMS for critical/high live incidents only.
            notification_status = None
            if source_type == "live" and severity.lower() in {"critical", "high"}:
                message = (
                    f"ALERT: {label.replace('_', ' ').title()} detected on "
                    f"{camera_name} ({camera_id}) in zone '{zone_name}'."
                )
                if self.notification_service is not None:
                    result = self.notification_service.notify(
                        incident_id=db_id,
                        message=message,
                        camera_id=camera_id,
                        event_type=label,
                        source_type=source_type,
                    )
                    notification_status = result.get("status")
                else:
                    sent = send_sms_alert(message, source=source_type)
                    notification_status = "queued" if sent else "failed"

            if self.metrics is not None and captured_at is not None:
                try:
                    self.metrics.record_alert(camera_id, time.time() - float(captured_at))
                except (TypeError, ValueError):
                    pass

            self._last_logged[key] = now
            logged.append({
                "db_id": db_id,
                "camera_id": camera_id,
                "camera_name": camera_name,
                "event_type": label,
                "severity": severity,
                "confidence": float(det.get("confidence", 0.0)),
                "zone": zone_name,
                "recommendation": recommendation,
                "evidence": str(evidence_path) if evidence_path is not None else "",
                "evidence_error": evidence_error,
                "timestamp": timestamp,
                "status": "Open",
                "source_type": source_type,
                "frame_id": det.get("frame_id"),
                "notification_status": notification_status,
            })

        return logged
