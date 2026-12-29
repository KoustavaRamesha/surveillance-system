from __future__ import annotations

import queue
import threading
import time
from typing import Any

from PySide6.QtCore import QThread, Signal

from core.alert_manager import AlertManager
from core.notification_queue import NotificationService
from rules import is_loggable_incident, normalize_class_name


_STOP = object()


class AlertProcessingWorker(QThread):
    """Process incident logging away from the UI thread.

    Every pending event keeps its own immutable frame, capture time and frame ID.
    Work is merged per camera only for scheduling: each event is still sent to the
    manager with its own frame, so evidence always matches its incident.
    """

    alerts_processed = Signal(str, object, object)

    def __init__(self, manager: AlertManager | None = None, parent=None) -> None:
        super().__init__(parent)
        self._manager = (
            manager
            if manager is not None
            else AlertManager(notification_service=NotificationService())
        )
        self._requests: queue.Queue[str | object] = queue.Queue()
        # camera_id -> {"camera_name": str, "events": {(label, zone): event_record}}
        self._pending: dict[str, dict[str, Any]] = {}
        self._queued_cameras: set[str] = set()
        self._lock = threading.Lock()
        self._stopping = False

    def submit(
        self,
        camera_id: str,
        camera_name: str,
        detections: list[dict[str, Any]],
        annotated_frame: Any,
        source_type: str = "live",
    ) -> bool:
        """Queue unique loggable events. Each event keeps its own frame and metadata.

        ``source_type`` records where the frames came from (live, replay or demo)
        so recorded footage can never reach the live notification path.
        """
        with self._lock:
            if self._stopping:
                return False

            existing = self._pending.get(camera_id)
            events = existing["events"] if existing else {}

            for detection in detections:
                label = detection.get("label", "")
                if not isinstance(label, str):
                    continue
                normalized_label = normalize_class_name(label)
                if not is_loggable_incident(normalized_label):
                    continue
                zone = str(detection.get("zone") or "Global")
                event_key = (normalized_label, zone)
                if event_key in events:
                    # Keep the first pending capture for this event so its original
                    # evidence and time are not replaced by a later frame.
                    continue
                captured_at = detection.get("captured_at")
                if captured_at is None:
                    captured_at = time.time()
                events[event_key] = {
                    "detection": dict(detection),
                    "frame": annotated_frame,
                    "captured_at": float(captured_at),
                    "frame_id": detection.get("frame_id"),
                }

            if not events and existing is None:
                return True

            self._pending[camera_id] = {
                "camera_name": camera_name,
                "source_type": str(source_type or "live"),
                "events": events,
            }
            if camera_id not in self._queued_cameras:
                self._queued_cameras.add(camera_id)
                self._requests.put(camera_id)
        return True

    def stop(self) -> None:
        """Finish queued work and stop the worker thread."""
        with self._lock:
            if not self._stopping:
                self._stopping = True
                self._requests.put(_STOP)
        if self.isRunning():
            # Bounded wait so a slow notification request cannot freeze shutdown.
            self.wait(5000)

    def run(self) -> None:
        while True:
            camera_id = self._requests.get()
            if camera_id is _STOP:
                return

            with self._lock:
                self._queued_cameras.discard(camera_id)
                request = self._pending.pop(camera_id, None)

            if request is None:
                continue

            camera_name = request["camera_name"]
            source_type = request.get("source_type") or "live"
            events = list(request["events"].values())
            logged: list[dict[str, Any]] = []
            errors: list[str] = []
            for event in events:
                try:
                    extra = {"source_type": source_type} if source_type != "live" else {}
                    result = self._manager.process_detections(
                        camera_id,
                        camera_name,
                        [event["detection"]],
                        event["frame"],
                        **extra,
                    )
                    if result:
                        logged.extend(result)
                except Exception as exc:
                    errors.append(str(exc))
            self.alerts_processed.emit(camera_id, logged, "; ".join(errors) if errors else None)
