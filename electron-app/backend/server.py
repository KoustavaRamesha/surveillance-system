"""Local HTTP backend for the Electron dashboard.

Reuses the existing Python detection pipeline (camera workers, inference
manager, alert manager, notification queue, database and model utilities) and
exposes it as a small JSON + MJPEG API on localhost. Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4

BACKEND_DIR = Path(__file__).resolve().parent
ELECTRON_APP_DIR = BACKEND_DIR.parent
PROJECT_DIR = (ELECTRON_APP_DIR.parent / "industrial_safety_ai").resolve()
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import cv2  # noqa: E402
from PySide6.QtCore import QCoreApplication, Qt  # noqa: E402

import config as config_module  # noqa: E402
from config import (  # noqa: E402
    BASE_DIR,
    DEFAULT_AI_FPS,
    DEFAULT_MODEL_PATH,
    EVIDENCE_DIR,
    FIRE_SMOKE_MODEL_PATH,
    INCIDENT_STATUSES,
    MODELS_DIR,
)
from core.alert_manager import AlertManager  # noqa: E402
from core.alert_worker import AlertProcessingWorker  # noqa: E402
from core import camera_db  # noqa: E402
from core.camera_worker import CameraWorker, is_replay_source  # noqa: E402
from core.inference_manager import InferenceManager  # noqa: E402
from core.model_utils import (  # noqa: E402
    FEATURE_DISPLAY_NAMES,
    format_missing_capabilities,
    missing_capabilities,
    resolve_fire_smoke_model_path,
    resolve_model_path,
)
from core.notification_queue import NotificationService  # noqa: E402
from core.performance import PerformanceMonitor  # noqa: E402
from database import (  # noqa: E402
    create_incidents_table,
    get_connection,
    read_incidents,
    read_recent_incidents,
    read_unresolved_incidents,
    update_incident_status,
)

OFFLINE_STATUSES = {"disconnected", "stopped", "reconnecting", "no frame", "finished"}
DIRECT = Qt.ConnectionType.DirectConnection

# A camera is only reported as AI active when its own frames were analyzed
# recently and the required detectors are loaded.
AI_STALE_SECONDS = 8.0
REQUIRED_AI_CAPABILITIES = (
    "person_detection",
    "restricted_area_intrusion",
    "knife",
    "fire",
    "smoke",
)
CONNECTION_LABELS = {
    "disconnected": "Offline",
    "connecting": "Connecting",
    "online": "Online",
    "retrying": "Retrying",
    "failed": "Failed",
    "finished": "Replay finished",
}
AI_LABELS = {
    "idle": "AI idle",
    "loading": "Loading models",
    "warming_up": "Warming up",
    "active": "AI active",
    "degraded": "AI degraded",
    "stale": "AI stale",
    "unavailable": "AI unavailable",
}
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
STREAM_IDLE_CHECKS = 150  # ~15 s without frames before an idle stream closes


def _classify_source(source: Any) -> tuple[str, str]:
    """Return (source_type, mode) for a camera source. mode is 'live' or 'replay'."""
    text = str(source or "").strip()
    if text.isdigit():
        return "USB", "live"
    if is_replay_source(text):
        return "FILE", "replay"
    return "STREAM", "live"


def _camera_mode(camera: dict[str, Any]) -> str:
    return _classify_source(camera.get("source"))[1]


USB_SCAN_MAX_INDEX = 9
AUTO_DISCOVERY_INTERVAL_S = 15.0


def _probe_usb_index(index: int) -> bool:
    """Return True when a USB camera at this index opens and gives one frame."""
    cap = None
    try:
        cap = cv2.VideoCapture(int(index))
        if not cap or not cap.isOpened():
            return False
        ok, frame = cap.read()
        return bool(ok and frame is not None)
    except Exception:
        return False
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


def _parse_zone(camera: dict[str, Any]) -> dict[str, Any] | None:
    """Return the camera zone as percentages {name, x1, y1, x2, y2}, or None."""
    raw = camera.get("zone_config")
    if not raw:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    try:
        ref_w = float(data.get("ref_width") or 1000) or 1000.0
        ref_h = float(data.get("ref_height") or 1000) or 1000.0
        x1 = float(data["x1"]) / ref_w * 100.0
        y1 = float(data["y1"]) / ref_h * 100.0
        x2 = float(data["x2"]) / ref_w * 100.0
        y2 = float(data["y2"]) / ref_h * 100.0
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    return {
        "name": str(data.get("name") or "Restricted Zone"),
        "x1": round(x1, 1),
        "y1": round(y1, 1),
        "x2": round(x2, 1),
        "y2": round(y2, 1),
    }


def _display_source(camera: dict[str, Any]) -> str:
    """Return a UI-safe source label. Credentials and query values are removed."""
    source = str(camera.get("source") or "").strip()
    if _camera_mode(camera) == "replay":
        return Path(source).name or "video file"
    if source.isdigit():
        return f"USB {source}"
    if re.match(r"^[a-z][a-z0-9+.-]*://", source, re.I):
        try:
            parsed = urlparse(source)
            host = parsed.hostname or ""
            if parsed.port:
                host = f"{host}:{parsed.port}"
            creds = "***@" if (parsed.username or parsed.password) else ""
            path = parsed.path or ""
            if len(path) > 48:
                path = path[:45] + "…"
            query = "?…" if parsed.query else ""
            return f"{parsed.scheme}://{creds}{host}{path}{query}"
        except Exception:
            return "Stream"
    return "Stream"


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    return value


class SurveillanceService:
    """Owns the Python pipeline used by the Electron interface."""

    def __init__(self) -> None:
        create_incidents_table()
        camera_db.create_cameras_table()

        self.primary_model_path = resolve_model_path(
            base_dir=BASE_DIR, models_dir=MODELS_DIR
        ) or str(DEFAULT_MODEL_PATH)
        self.fire_smoke_model_path = resolve_fire_smoke_model_path(
            base_dir=BASE_DIR, models_dir=MODELS_DIR
        )
        if not self.fire_smoke_model_path and FIRE_SMOKE_MODEL_PATH.is_file():
            self.fire_smoke_model_path = str(FIRE_SMOKE_MODEL_PATH)

        self._lock = threading.Lock()
        self.metrics = PerformanceMonitor()
        self.notifications = NotificationService()
        self.alert_manager = AlertManager(
            notification_service=self.notifications, metrics=self.metrics
        )
        self.alert_worker = AlertProcessingWorker(self.alert_manager)
        self.inference = InferenceManager(
            model_path=self.primary_model_path,
            fire_smoke_model_path=self.fire_smoke_model_path,
            ai_fps=DEFAULT_AI_FPS,
            demo_mode=False,
            source_type="live",
            metrics=self.metrics,
        )

        self._workers: dict[str, CameraWorker] = {}
        self._statuses: dict[str, str] = {}
        self._cameras: dict[str, dict[str, Any]] = {}
        self._zones: dict[str, dict[str, Any] | None] = {}
        self._display_frames: dict[str, Any] = {}
        self._raw_frames: dict[str, Any] = {}
        self._frame_versions: dict[str, int] = {}
        self._jpeg_cache: dict[str, tuple[int, bytes]] = {}
        self._detections: dict[str, dict[str, Any]] = {}
        self._capabilities: dict[str, Any] = {}
        self._last_message = "Loading models..."
        self._last_inference_at: dict[str, float] = {}
        self._retry_counts: dict[str, int] = {}
        self._primary_failed = False
        self._fire_failed = False
        self._events: deque[dict[str, Any]] = deque(maxlen=400)
        self._event_seq = 0
        self._shutting_down = False

        self.inference.detection_ready.connect(self._on_detections, DIRECT)
        self.inference.status_updated.connect(self._on_inference_status, DIRECT)
        self.inference.capabilities_updated.connect(self._on_capabilities, DIRECT)
        self.alert_worker.alerts_processed.connect(self._on_alerts_processed, DIRECT)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self.alert_worker.start()
        self.inference.start_manager()
        threading.Thread(
            target=self._retry_notifications,
            daemon=True,
            name="NotificationRetry",
        ).start()
        if os.environ.get("SURVEILLANCE_AUTO_CONNECT", "0").strip() == "1":
            threading.Thread(
                target=self._auto_connect_registered,
                daemon=True,
                name="AutoConnect",
            ).start()
        threading.Thread(
            target=self._auto_discover_usb,
            daemon=True,
            name="AutoDiscoverUSB",
        ).start()

    def scan_usb_cameras(self) -> list[dict[str, Any]]:
        """List USB camera indices that are registered or currently detected.

        Registered indices are not probed, so running cameras are never touched.
        """
        registered: dict[int, dict[str, Any]] = {}
        for cam in camera_db.list_cameras():
            source = str(cam.get("source") or "").strip()
            if source.isdigit():
                registered[int(source)] = cam
        devices: list[dict[str, Any]] = []
        for index in range(USB_SCAN_MAX_INDEX + 1):
            cam = registered.get(index)
            if cam is not None:
                devices.append(
                    {
                        "index": index,
                        "detected": None,
                        "camera_id": cam.get("camera_id"),
                        "camera_name": cam.get("name") or cam.get("camera_id"),
                    }
                )
                continue
            if _probe_usb_index(index):
                devices.append(
                    {"index": index, "detected": True, "camera_id": None, "camera_name": None}
                )
        return devices

    def discover_usb_cameras(self) -> list[dict[str, Any]]:
        """Add and connect USB cameras that are detected but not registered yet."""
        existing = camera_db.list_cameras()
        used_ids = {str(cam.get("camera_id")) for cam in existing}
        used_sources = {str(cam.get("source") or "").strip() for cam in existing}
        added: list[dict[str, Any]] = []
        for device in self.scan_usb_cameras():
            if device.get("detected") is not True:
                continue
            index = int(device["index"])
            if str(index) in used_sources:
                continue
            camera_id = f"CAM-USB-{index}"
            if camera_id in used_ids:
                camera_id = f"CAM-USB-{index}-{uuid4().hex[:4].upper()}"
            camera_data = {
                "camera_id": camera_id,
                "name": f"USB camera {index}",
                "location": f"USB camera {index}",
                "source_type": "USB",
                "source": str(index),
                "username": None,
                "enabled": True,
                "analytics_enabled": True,
                "recording_enabled": False,
                "expected_resolution": None,
                "expected_fps": None,
            }
            try:
                camera_db.add_camera(camera_data)
            except Exception:
                continue
            camera = camera_db.get_camera(camera_id) or camera_data
            with self._lock:
                self._cameras[camera_id] = camera
            used_ids.add(camera_id)
            used_sources.add(str(index))
            self._push_event("camera", {"camera_id": camera_id, "status": "USB camera detected"})
            try:
                self.connect_camera(camera_id)
            except Exception:
                pass
            added.append(self._camera_payload(camera))
        return added

    def _auto_discover_usb(self) -> None:
        """Watch for USB cameras that get plugged in and add them automatically."""
        if os.environ.get("SURVEILLANCE_AUTO_DISCOVERY", "1").strip() == "0":
            return
        time.sleep(2.0)
        while not self._shutting_down:
            try:
                self.discover_usb_cameras()
            except Exception as exc:
                self._last_message = f"USB camera discovery failed: {exc}"
            slept = 0.0
            while slept < AUTO_DISCOVERY_INTERVAL_S and not self._shutting_down:
                time.sleep(0.5)
                slept += 0.5

    def _auto_connect_registered(self) -> None:
        """Optional startup reconnection (SURVEILLANCE_AUTO_CONNECT=1)."""
        for camera in camera_db.list_cameras():
            if not camera.get("enabled"):
                continue
            try:
                self.connect_camera(camera["camera_id"])
            except Exception:
                continue

    def _retry_notifications(self) -> None:
        try:
            self.notifications.retry_pending()
        except Exception as exc:
            self._last_message = f"Notification retry failed: {exc}"

    def shutdown(self) -> None:
        self._shutting_down = True
        with self._lock:
            workers = list(self._workers.items())
            self._workers.clear()
        for _camera_id, worker in workers:
            try:
                worker.request_stop()
            except Exception:
                pass
        deadline = time.monotonic() + 4.0
        for _camera_id, worker in workers:
            try:
                if worker.isRunning():
                    worker.wait(max(0, int((deadline - time.monotonic()) * 1000)))
            except Exception:
                pass
        try:
            self.inference.stop_manager()
        except Exception:
            pass
        try:
            self.alert_worker.stop()
        except Exception:
            pass

    # ------------------------------------------------------------ signal handlers

    def _on_inference_status(self, message: str) -> None:
        text = str(message)
        self._last_message = text
        if text.startswith("Primary model load failed") or text.startswith("No primary model path"):
            self._primary_failed = True
        elif text.startswith("Primary model loaded"):
            self._primary_failed = False
        elif text.startswith("Fire/smoke model load failed"):
            self._fire_failed = True

    def _on_capabilities(self, info: object) -> None:
        if isinstance(info, dict):
            with self._lock:
                self._capabilities = info

    def _on_frame(self, camera_id: str, frame: Any) -> None:
        zone_config = self._zones.get(camera_id)
        with self._lock:
            self._raw_frames[camera_id] = frame
            if camera_id not in self._display_frames:
                self._frame_versions[camera_id] = self._frame_versions.get(camera_id, 0) + 1
        self.inference.submit_frame(camera_id, frame, zone_config=zone_config)

    def _on_detections(self, camera_id: str, detections: object, annotated_frame: object) -> None:
        detections = detections or []
        with self._lock:
            if annotated_frame is not None:
                self._display_frames[camera_id] = annotated_frame
                self._frame_versions[camera_id] = self._frame_versions.get(camera_id, 0) + 1
            self._detections[camera_id] = {
                "labels": [str(d.get("label", "")) for d in detections[:6]],
                "count": len(detections),
                "timestamp": time.time(),
            }
            camera = self._cameras.get(camera_id) or {}
            self._last_inference_at[camera_id] = time.time()
            mode = _camera_mode(camera) if camera else "live"
        self.metrics.record_display(camera_id)
        if detections:
            # Recorded files are stored as replay incidents and never notify.
            self.alert_worker.submit(
                camera_id,
                camera.get("name") or camera_id,
                detections,
                annotated_frame,
                source_type="replay" if mode == "replay" else "live",
            )

    def _on_alerts_processed(self, camera_id: str, logged: object, error: object) -> None:
        for alert in logged or []:
            self._push_event("alert", alert)
        if error:
            self._push_event(
                "error", {"camera_id": camera_id, "message": str(error)}
            )

    def _on_camera_status(self, camera_id: str, status: str) -> None:
        with self._lock:
            self._statuses[camera_id] = status
            low = status.strip().lower()
            if status == "Online" or status == "Finished":
                self._retry_counts[camera_id] = 0
            elif low.startswith("reconnect") or low in ("reconnecting", "no frame"):
                self._retry_counts[camera_id] = self._retry_counts.get(camera_id, 0) + 1
        self._push_event("camera", {"camera_id": camera_id, "status": status})

    def _push_event(self, kind: str, data: Any) -> None:
        with self._lock:
            self._event_seq += 1
            event = {
                "id": self._event_seq,
                "kind": kind,
                "time": time.time(),
                "data": _json_safe(data),
            }
            self._events.append(event)

    # ------------------------------------------------------------------ cameras

    def connect_camera(self, camera_id: str) -> dict[str, Any]:
        camera = camera_db.get_camera(camera_id)
        if camera is None:
            raise KeyError(camera_id)

        old_worker: CameraWorker | None = None
        with self._lock:
            existing = self._workers.get(camera_id)
            if existing is not None and existing.isRunning():
                existing_state, _ = self._connection_state(camera_id, existing)
            else:
                existing_state = "disconnected"
            if existing is not None and existing.isRunning() and existing_state in ("online", "connecting"):
                already_running = True
            else:
                already_running = False
                old_worker = self._workers.pop(camera_id, None)
                self._statuses[camera_id] = "Connecting"
                self._retry_counts[camera_id] = 0
                self._cameras[camera_id] = camera
                self._detections[camera_id] = {"labels": [], "count": 0, "timestamp": None}
                self._last_inference_at.pop(camera_id, None)
                zone_config = None
                raw_zone = camera.get("zone_config")
                if raw_zone:
                    try:
                        zone_config = json.loads(raw_zone)
                    except Exception:
                        zone_config = None
                self._zones[camera_id] = zone_config
                worker = CameraWorker(
                    camera_id=camera_id,
                    source=camera.get("source"),
                    name=camera.get("name"),
                )
                worker.frame_received.connect(self._on_frame, DIRECT)
                worker.status_updated.connect(self._on_camera_status, DIRECT)
                self._workers[camera_id] = worker

        # Build the payload after releasing the lock: _camera_payload takes it again.
        if already_running:
            return self._camera_payload(camera)

        # Retry now: silence the previous worker before replacing it so its final
        # status update cannot overwrite the new attempt.
        if old_worker is not None:
            try:
                old_worker.frame_received.disconnect(self._on_frame)
                old_worker.status_updated.disconnect(self._on_camera_status)
            except Exception:
                pass
            try:
                old_worker.request_stop()
                if old_worker.isRunning():
                    old_worker.wait(3000)
            except Exception:
                pass

        self.metrics.reset_camera(camera_id)
        self.inference.release_camera(camera_id)
        with self._lock:
            self._display_frames.pop(camera_id, None)
            self._raw_frames.pop(camera_id, None)
            self._jpeg_cache.pop(camera_id, None)
            self._last_inference_at.pop(camera_id, None)
        try:
            camera_db.update_camera(camera_id, {"analytics_enabled": 1})
        except Exception:
            pass
        worker.start()
        self._push_event("camera", {"camera_id": camera_id, "status": "Connecting"})
        return self._camera_payload(camera)

    def disconnect_camera(self, camera_id: str) -> dict[str, Any]:
        with self._lock:
            worker = self._workers.pop(camera_id, None)
            self._statuses[camera_id] = "Disconnected"
            self._display_frames.pop(camera_id, None)
            self._raw_frames.pop(camera_id, None)
            self._jpeg_cache.pop(camera_id, None)
            self._last_inference_at.pop(camera_id, None)
            self._detections[camera_id] = {
                "labels": [],
                "count": 0,
                "timestamp": None,
            }
            camera = camera_db.get_camera(camera_id) or self._cameras.get(camera_id) or {"camera_id": camera_id}
            self._cameras[camera_id] = camera
        if worker is not None:
            try:
                worker.frame_received.disconnect(self._on_frame)
                worker.status_updated.disconnect(self._on_camera_status)
            except Exception:
                pass
            try:
                worker.request_stop()
                if worker.isRunning():
                    worker.wait(3000)
            except Exception:
                pass
        self.inference.release_camera(camera_id)
        self.metrics.reset_camera(camera_id)
        self._push_event("camera", {"camera_id": camera_id, "status": "Disconnected"})
        return self._camera_payload(camera)

    def connect_all(self) -> dict[str, Any]:
        cameras: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for camera in camera_db.list_cameras():
            camera_id = camera["camera_id"]
            try:
                cameras.append(self.connect_camera(camera_id))
            except Exception as exc:
                errors.append({"camera_id": camera_id, "error": str(exc)})
        return {"cameras": cameras, "errors": errors}

    def disconnect_all(self) -> list[dict[str, Any]]:
        with self._lock:
            camera_ids = list(self._workers.keys())
        for camera_id in camera_ids:
            try:
                self.disconnect_camera(camera_id)
            except Exception:
                pass
        return self.list_cameras()

    def add_camera(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        source = str(payload.get("source") or "").strip()
        if not name:
            raise ValueError("Camera name is required.")
        if not source:
            raise ValueError("Camera source is required (USB index, video file or stream URL).")
        existing_ids = {cam["camera_id"] for cam in camera_db.list_cameras()}
        camera_id = payload.get("camera_id")
        if not camera_id:
            slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").upper() or "CAM"
            camera_id = f"CAM-{slug}"
            if camera_id in existing_ids:
                camera_id = f"CAM-{slug}-{uuid4().hex[:4].upper()}"
        source_type, _mode = _classify_source(source)
        camera_data = {
            "camera_id": camera_id,
            "name": name,
            "location": str(payload.get("location") or "").strip(),
            "source_type": source_type,
            "source": source,
            "username": None,
            "enabled": True,
            "analytics_enabled": True,
            "recording_enabled": False,
            "expected_resolution": None,
            "expected_fps": None,
        }
        camera_db.add_camera(camera_data)
        camera = camera_db.get_camera(camera_id) or camera_data
        with self._lock:
            self._cameras[camera_id] = camera
        return self._camera_payload(camera)

    def set_camera_zone(self, camera_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Save or clear the restricted zone of one camera (coordinates in percent)."""
        camera = camera_db.get_camera(camera_id)
        if camera is None:
            raise KeyError(camera_id)
        if payload.get("clear"):
            zone_json = None
        else:
            values: dict[str, float] = {}
            for key in ("x1", "y1", "x2", "y2"):
                try:
                    value = float(payload.get(key))
                except (TypeError, ValueError):
                    raise ValueError(f"Zone edge '{key}' must be a number from 0 to 100.")
                if not 0.0 <= value <= 100.0:
                    raise ValueError(f"Zone edge '{key}' must be between 0 and 100.")
                values[key] = value
            if values["x2"] - values["x1"] < 2.0 or values["y2"] - values["y1"] < 2.0:
                raise ValueError("The zone must be at least 2% wide and 2% tall.")
            name = str(payload.get("name") or "").strip()[:60] or "Restricted Zone"
            # Store on a 1000x1000 reference; inference rescales to each frame size.
            zone = {
                "name": name,
                "x1": round(values["x1"] * 10),
                "y1": round(values["y1"] * 10),
                "x2": round(values["x2"] * 10),
                "y2": round(values["y2"] * 10),
                "ref_width": 1000,
                "ref_height": 1000,
            }
            zone_json = json.dumps(zone)
        camera_db.update_camera(camera_id, {"zone_config": zone_json})
        parsed = json.loads(zone_json) if zone_json else None
        with self._lock:
            self._zones[camera_id] = parsed
            if camera_id in self._cameras:
                self._cameras[camera_id] = {
                    **self._cameras[camera_id],
                    "zone_config": zone_json,
                }
        self._push_event("camera", {"camera_id": camera_id, "status": "Zone updated"})
        fresh = camera_db.get_camera(camera_id) or camera
        return self._camera_payload(fresh)

    def snapshot_frame(self, camera_id: str) -> bytes | None:
        """Return the newest raw frame as JPEG for zone drawing."""
        with self._lock:
            frame = self._raw_frames.get(camera_id)
            if frame is None:
                frame = self._display_frames.get(camera_id)
        if frame is None:
            return None
        ok, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        return buffer.tobytes() if ok else None

    def remove_camera(self, camera_id: str) -> None:
        try:
            self.disconnect_camera(camera_id)
        except Exception:
            pass
        camera_db.delete_camera(camera_id)
        with self._lock:
            self._cameras.pop(camera_id, None)
            self._detections.pop(camera_id, None)
            self._zones.pop(camera_id, None)

    def _connection_state(
        self, camera_id: str, worker: CameraWorker | None
    ) -> tuple[str, str]:
        """Return (state, detail) from the worker and its latest raw status."""
        raw = str(self._statuses.get(camera_id) or "")
        if worker is None:
            return "disconnected", ""
        if not worker.isRunning():
            if raw == "Finished":
                return "finished", "End of recorded video"
            if raw.startswith("Error:"):
                return "failed", raw[len("Error:"):].strip()
            return "disconnected", ""
        if raw == "Online":
            return "online", ""
        low = raw.strip().lower()
        if raw == "Finished":
            return "finished", "End of recorded video"
        if raw.startswith("Error:"):
            return "failed", raw[len("Error:"):].strip()
        if low.startswith("reconnect") or low in ("reconnecting", "no frame"):
            return "retrying", raw
        attempts = self._retry_counts.get(camera_id, 0)
        if attempts > 0:
            # A failed attempt happened since the last successful connection, so a
            # slow new attempt is still reported as retrying (and can be stopped).
            return "retrying", f"Reconnect attempt {attempts + 1}"
        if low in ("disconnected", "stopped"):
            return "connecting", ""
        if low == "connecting":
            return "connecting", ""
        return "connecting", raw

    def _ai_status(self, camera_id: str, state: str) -> tuple[str, str]:
        """Return (ai_state, detail). AI is active only after real analysis."""
        if state != "online":
            return "idle", ""
        with self._lock:
            caps = dict(self._capabilities)
            last = self._last_inference_at.get(camera_id)
            primary_failed = self._primary_failed
        if not caps.get("primary_model"):
            if primary_failed:
                return "unavailable", "Primary model did not load"
            return "loading", "Detection models are loading"
        if last is None:
            return "warming_up", "Waiting for the first analyzed frame"
        age = time.time() - last
        if age > AI_STALE_SECONDS:
            return "stale", f"No analyzed frame for {age:.0f} s"
        capabilities = caps.get("capabilities") or {}
        missing = [
            FEATURE_DISPLAY_NAMES.get(name, name)
            for name in REQUIRED_AI_CAPABILITIES
            if not capabilities.get(name, False)
        ]
        if missing:
            fire_loading = bool(caps.get("fire_smoke_loading")) and set(missing) <= {
                "Fire detection",
                "Smoke detection",
            }
            if fire_loading:
                return "degraded", "Fire and smoke model is still loading"
            return "degraded", "Missing: " + ", ".join(missing)
        return "active", ""

    def _camera_payload(self, camera: dict[str, Any]) -> dict[str, Any]:
        camera_id = camera.get("camera_id")
        with self._lock:
            worker = self._workers.get(camera_id)
            state, detail = self._connection_state(camera_id, worker)
            detection = self._detections.get(camera_id) or {}
        ai_state, ai_detail = self._ai_status(camera_id, state)
        mode = _camera_mode(camera)
        source_type = _classify_source(camera.get("source"))[0]
        return {
            "camera_id": camera_id,
            "name": camera.get("name") or camera_id,
            "location": camera.get("location") or "",
            "source_type": source_type,
            "source_display": _display_source(camera),
            "mode": mode,
            "analytics_enabled": bool(camera.get("analytics_enabled")),
            "connected": state == "online",
            "state": state,
            "state_label": CONNECTION_LABELS.get(state, state),
            "state_detail": detail,
            "status": CONNECTION_LABELS.get(state, state),
            "ai_active": ai_state == "active",
            "ai_state": ai_state,
            "ai_label": AI_LABELS.get(ai_state, ai_state),
            "ai_detail": ai_detail,
            "zone": _parse_zone(camera),
            "labels": detection.get("labels") or [],
            "detection_count": int(detection.get("count") or 0),
            "last_detection_at": detection.get("timestamp"),
        }

    def list_cameras(self) -> list[dict[str, Any]]:
        metrics_cameras = self.metrics.summary().get("cameras") or {}
        result = []
        for camera in camera_db.list_cameras():
            payload = self._camera_payload(camera)
            metric = metrics_cameras.get(payload["camera_id"]) or {}
            if payload["state"] == "online":
                payload["frame_age_s"] = metric.get("frame_age_s")
                payload["capture_age_s"] = metric.get("capture_age_s")
                payload["inference_fps"] = metric.get("inference_fps", 0.0)
                payload["display_fps"] = metric.get("display_fps", 0.0)
                payload["dropped"] = metric.get("dropped", 0)
            else:
                payload["frame_age_s"] = None
                payload["capture_age_s"] = None
                payload["inference_fps"] = 0.0
                payload["display_fps"] = 0.0
                payload["dropped"] = 0
            result.append(payload)
        return result

    # ------------------------------------------------------------------ status

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            capabilities = dict(self._capabilities)
            last_message = self._last_message
            workers = dict(self._workers)
            cameras = dict(self._cameras)
            primary_failed = self._primary_failed
            fire_failed = self._fire_failed
        connected = 0
        live_online = 0
        replay_online = 0
        for camera_id, worker in workers.items():
            state, _ = self._connection_state(camera_id, worker)
            if state != "online":
                continue
            connected += 1
            camera = cameras.get(camera_id) or camera_db.get_camera(camera_id) or {}
            if _camera_mode(camera) == "replay":
                replay_online += 1
            else:
                live_online += 1
        if live_online and replay_online:
            mode, mode_label = "mixed", "LIVE + REPLAY"
        elif replay_online:
            mode, mode_label = "replay", "REPLAY — WHATSAPP OFF"
        elif live_online:
            mode, mode_label = "live", "LIVE MONITORING"
        else:
            mode, mode_label = "standby", "STANDBY"
        capabilities_map = capabilities.get("capabilities") or {}
        if capabilities_map:
            summary = format_missing_capabilities(capabilities_map)
        elif primary_failed:
            summary = "Detection models failed to load"
        else:
            summary = "Models loading..."
        if capabilities.get("primary_model"):
            models_state = "ready"
        elif primary_failed:
            models_state = "unavailable"
        else:
            models_state = "loading"
        return {
            "app": "Industrial Safety Monitor",
            "mode": mode,
            "mode_label": mode_label,
            "models": {
                "primary": self.primary_model_path,
                "fire_smoke": self.fire_smoke_model_path,
                "loaded_primary": capabilities.get("primary_model"),
                "loaded_fire_smoke": capabilities.get("fire_smoke_model"),
                "state": models_state,
                "fire_smoke_loading": bool(capabilities.get("fire_smoke_loading")),
                "fire_smoke_failed": fire_failed,
                "available_labels": capabilities.get("available_labels") or [],
                "capabilities": capabilities_map,
                "missing_capabilities": missing_capabilities(capabilities_map)
                if capabilities_map
                else [],
                "summary": summary,
            },
            "metrics": self.metrics.summary(),
            "connected_cameras": connected,
            "live_cameras": live_online,
            "replay_cameras": replay_online,
            "sms_enabled": bool(getattr(config_module, "TWILIO_SMS_ENABLED", False)),
            "last_message": last_message,
            "backend": "ok",
        }

    # ------------------------------------------------------------------ incidents

    def incidents(self, source: str, limit: int) -> dict[str, Any]:
        source_type = None if source in ("", "all", None) else source
        unresolved = read_unresolved_incidents(source_type=source_type)
        recent = read_recent_incidents(limit=limit, source_type=source_type)
        seen: set[Any] = set()
        combined: list[dict[str, Any]] = []
        for row in unresolved + recent:
            row_id = row.get("id")
            if row_id in seen:
                continue
            seen.add(row_id)
            combined.append(row)
        combined.sort(
            key=lambda row: (str(row.get("timestamp") or ""), int(row.get("id") or 0)),
            reverse=True,
        )
        all_rows = read_incidents(source_type=source_type)
        counts = {
            "open": sum(1 for row in all_rows if row.get("status") == "Open"),
            "acknowledged": sum(
                1 for row in all_rows if row.get("status") == "Acknowledged"
            ),
            "resolved": sum(1 for row in all_rows if row.get("status") == "Resolved"),
        }
        return {
            "incidents": [_json_safe(row) for row in combined],
            "counts": counts,
            "unresolved": len(unresolved),
        }

    def set_incident_status(self, incident_id: int, status: str) -> None:
        if status not in INCIDENT_STATUSES:
            raise ValueError(f"Unsupported incident status: {status}")
        update_incident_status(incident_id, status)

    def evidence_path(self, incident_id: int) -> Path | None:
        with get_connection() as connection:
            row = connection.execute(
                "SELECT evidence_image_path FROM incidents WHERE id = ?",
                (incident_id,),
            ).fetchone()
        if not row or not row["evidence_image_path"]:
            return None
        candidate = Path(str(row["evidence_image_path"]))
        if not candidate.is_file():
            return None
        try:
            resolved = candidate.resolve()
            allowed = EVIDENCE_DIR.resolve()
            if not resolved.is_relative_to(allowed):
                return None
        except Exception:
            return None
        return candidate

    # ------------------------------------------------------------------ events

    def events_after(self, after: int) -> dict[str, Any]:
        with self._lock:
            events = [event for event in self._events if event["id"] > after]
            last = self._event_seq
        return {"events": events, "last": last}

    # ------------------------------------------------------------------ streaming

    def frame_packet(self, camera_id: str) -> tuple[int, bytes] | None:
        """Return (version, jpeg bytes) for the latest frame of a camera."""
        with self._lock:
            frame = self._display_frames.get(camera_id)
            if frame is None:
                frame = self._raw_frames.get(camera_id)
            version = self._frame_versions.get(camera_id, 0)
            cached = self._jpeg_cache.get(camera_id)
        if frame is None:
            return None
        if cached is not None and cached[0] == version:
            return cached
        ok, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        if not ok:
            return None
        packet = (version, buffer.tobytes())
        with self._lock:
            self._jpeg_cache[camera_id] = packet
        return packet

    def jpeg_frame(self, camera_id: str) -> bytes | None:
        packet = self.frame_packet(camera_id)
        return packet[1] if packet is not None else None

    def has_active_worker(self, camera_id: str) -> bool:
        with self._lock:
            worker = self._workers.get(camera_id)
            return bool(worker is not None and worker.isRunning())


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "IndustrialSafetyMonitor/1.0"
    service: SurveillanceService  # set on subclass

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return  # keep Electron logs quiet

    # ---------------------------------------------------------------- helpers

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(_json_safe(payload)).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, message: str, status: int) -> None:
        self._send_json({"error": message}, status=status)

    def _cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("Request body must be valid JSON.")
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object.")
        return data

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors_headers()
        self.end_headers()

    # ---------------------------------------------------------------- GET

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)
        service = self.service

        try:
            if route == "/api/ws" and "websocket" in str(self.headers.get("Upgrade") or "").lower():
                self._serve_ws()
                return

            if route == "/api/status":
                self._send_json(service.status_snapshot())
                return

            if route == "/api/cameras":
                self._send_json({"cameras": service.list_cameras()})
                return

            if route == "/api/devices":
                self._send_json({"devices": service.scan_usb_cameras()})
                return

            if route == "/api/incidents":
                source = (query.get("source") or ["live"])[0]
                try:
                    limit = int((query.get("limit") or ["100"])[0])
                except ValueError:
                    limit = 100
                limit = max(1, min(limit, 500))
                self._send_json(service.incidents(source, limit))
                return

            if route == "/api/notifications":
                try:
                    limit = int((query.get("limit") or ["50"])[0])
                except ValueError:
                    limit = 50
                self._send_json({"notifications": service.notifications.list_notifications(limit)})
                return

            if route == "/api/events":
                try:
                    after = int((query.get("after") or ["0"])[0])
                except ValueError:
                    after = 0
                self._send_json(service.events_after(after))
                return

            match = re.fullmatch(r"/api/cameras/([^/]+)/snapshot", route)
            if match:
                data = service.snapshot_frame(unquote(match.group(1)))
                if data is None:
                    self._send_error_json("No frame is available yet for this camera.", 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self._cors_headers()
                self.end_headers()
                self.wfile.write(data)
                return

            match = re.fullmatch(r"/api/stream/([^/]+)", route)
            if match:
                self._stream_mjpeg(unquote(match.group(1)))
                return

            match = re.fullmatch(r"/api/incidents/(\d+)/evidence", route)
            if match:
                path = service.evidence_path(int(match.group(1)))
                if path is None:
                    self._send_error_json("Evidence image not found.", 404)
                    return
                data = path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self._cors_headers()
                self.end_headers()
                self.wfile.write(data)
                return

            self._send_error_json("Not found.", 404)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            try:
                self._send_error_json(str(exc), 500)
            except Exception:
                pass

    def _serve_ws(self) -> None:
        """Serve one WebSocket that carries JPEG previews for subscribed cameras.

        A single connection replaces many long-lived MJPEG requests, so browser
        connection limits cannot block polling or leave tiles without frames.
        """
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._send_error_json("Missing Sec-WebSocket-Key.", 400)
            return
        accept = base64.b64encode(
            hashlib.sha1((key.strip() + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        try:
            self.wfile.flush()
        except OSError:
            return
        self.close_connection = True
        conn = self.connection
        try:
            conn.settimeout(0.5)
        except OSError:
            return

        send_lock = threading.Lock()
        sub_lock = threading.Lock()
        state: dict[str, Any] = {"cameras": [], "closed": False}
        stop_reader = threading.Event()

        def send_frame(opcode: int, payload: bytes) -> None:
            header = bytearray([0x80 | opcode])
            length = len(payload)
            if length < 126:
                header.append(length)
            elif length < 65536:
                header.append(126)
                header.extend(struct.pack(">H", length))
            else:
                header.append(127)
                header.extend(struct.pack(">Q", length))
            with send_lock:
                conn.sendall(bytes(header) + payload)

        def recv_exact(count: int) -> bytes | None:
            chunks = bytearray()
            while len(chunks) < count:
                try:
                    chunk = conn.recv(count - len(chunks))
                except socket.timeout:
                    raise
                if not chunk:
                    return None
                chunks.extend(chunk)
            return bytes(chunks)

        def reader() -> None:
            try:
                while not stop_reader.is_set():
                    try:
                        header = recv_exact(2)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    if not header:
                        break
                    opcode = header[0] & 0x0F
                    masked = bool(header[1] & 0x80)
                    length = header[1] & 0x7F
                    if length == 126:
                        ext = recv_exact(2)
                        if ext is None:
                            break
                        length = struct.unpack(">H", ext)[0]
                    elif length == 127:
                        ext = recv_exact(8)
                        if ext is None:
                            break
                        length = struct.unpack(">Q", ext)[0]
                    if length > 65536:
                        break
                    mask = recv_exact(4) if masked else b""
                    if mask is None:
                        break
                    payload = recv_exact(length) if length else b""
                    if payload is None:
                        break
                    if masked and mask:
                        payload = bytes(
                            byte ^ mask[index % 4] for index, byte in enumerate(payload)
                        )
                    if opcode == 8:
                        break
                    if opcode == 9:
                        try:
                            send_frame(10, payload)
                        except OSError:
                            break
                        continue
                    if opcode != 1:
                        continue
                    try:
                        message = json.loads(payload.decode("utf-8"))
                    except Exception:
                        continue
                    if isinstance(message, dict) and isinstance(message.get("cameras"), list):
                        cameras = [
                            str(item) for item in message["cameras"] if isinstance(item, str)
                        ][:32]
                        with sub_lock:
                            state["cameras"] = cameras
            except Exception:
                pass
            finally:
                state["closed"] = True
                stop_reader.set()

        thread = threading.Thread(target=reader, daemon=True, name="PreviewSocketReader")
        thread.start()
        sent_versions: dict[str, int] = {}
        last_write = time.monotonic()
        try:
            while not state["closed"] and not stop_reader.is_set():
                with sub_lock:
                    camera_ids = list(state["cameras"])
                active = set(camera_ids)
                for stale in [cid for cid in sent_versions if cid not in active]:
                    sent_versions.pop(stale, None)
                sent_any = False
                for camera_id in camera_ids:
                    packet = self.service.frame_packet(camera_id)
                    if packet is None:
                        continue
                    version, data = packet
                    if sent_versions.get(camera_id) == version:
                        continue
                    sent_versions[camera_id] = version
                    name = camera_id.encode("utf-8")
                    send_frame(2, struct.pack(">H", len(name)) + name + data)
                    sent_any = True
                    if state["closed"]:
                        break
                now = time.monotonic()
                if sent_any:
                    last_write = now
                elif now - last_write > 2.0:
                    send_frame(1, b'{"type":"beat"}')
                    last_write = now
                time.sleep(0.04)
        except (OSError, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            state["closed"] = True
            stop_reader.set()
            try:
                conn.close()
            except OSError:
                pass

    def _stream_mjpeg(self, camera_id: str) -> None:
        boundary = "safetyframe"
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={boundary}")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self._cors_headers()
        self.end_headers()
        idle_checks = 0
        try:
            while True:
                # End the loop when the camera stops; do not wait forever.
                if not self.service.has_active_worker(camera_id):
                    return
                frame = self.service.jpeg_frame(camera_id)
                if frame is None:
                    idle_checks += 1
                    if idle_checks > STREAM_IDLE_CHECKS:
                        return
                    time.sleep(0.1)
                    continue
                idle_checks = 0
                self.wfile.write(
                    f"--{boundary}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode(
                        "ascii"
                    )
                )
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                time.sleep(0.06)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    # ---------------------------------------------------------------- POST

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        route = parsed.path
        service = self.service
        try:
            body = self._read_json()

            if route == "/api/cameras":
                camera = service.add_camera(body)
                connect_error = None
                if body.get("connect", True):
                    try:
                        camera = service.connect_camera(camera["camera_id"])
                    except Exception as exc:
                        connect_error = str(exc)
                self._send_json(
                    {"camera": camera, "connect_error": connect_error}, status=201
                )
                return

            if route == "/api/cameras/connect-all":
                self._send_json(service.connect_all())
                return

            if route == "/api/cameras/disconnect-all":
                self._send_json({"cameras": service.disconnect_all(), "errors": []})
                return

            match = re.fullmatch(r"/api/cameras/([^/]+)/connect", route)
            if match:
                self._send_json({"camera": service.connect_camera(unquote(match.group(1)))})
                return

            match = re.fullmatch(r"/api/cameras/([^/]+)/disconnect", route)
            if match:
                self._send_json({"camera": service.disconnect_camera(unquote(match.group(1)))})
                return

            match = re.fullmatch(r"/api/cameras/([^/]+)/zone", route)
            if match:
                try:
                    camera = service.set_camera_zone(unquote(match.group(1)), body)
                except KeyError as exc:
                    self._send_error_json(f"Camera not found: {exc}", 404)
                    return
                except ValueError as exc:
                    self._send_error_json(str(exc), 400)
                    return
                self._send_json({"camera": camera})
                return

            match = re.fullmatch(r"/api/incidents/(\d+)/status", route)
            if match:
                status = str(body.get("status") or "")
                service.set_incident_status(int(match.group(1)), status)
                self._send_json({"ok": True})
                return

            self._send_error_json("Not found.", 404)
        except KeyError as exc:
            self._send_error_json(f"Camera not found: {exc}", 404)
        except ValueError as exc:
            self._send_error_json(str(exc), 400)
        except Exception as exc:
            self._send_error_json(str(exc), 500)

    # ---------------------------------------------------------------- DELETE

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        match = re.fullmatch(r"/api/cameras/([^/]+)", parsed.path)
        if match:
            try:
                self.service.remove_camera(unquote(match.group(1)))
                self._send_json({"ok": True})
            except Exception as exc:
                self._send_error_json(str(exc), 500)
            return
        self._send_error_json("Not found.", 404)


def _make_handler(service: SurveillanceService):
    class BoundHandler(ApiHandler):
        pass

    BoundHandler.service = service
    return BoundHandler


def _watch_parent(service: SurveillanceService) -> None:
    """Exit when Electron closes our stdin (parent process gone)."""
    try:
        while sys.stdin.read(1) != "":
            pass
    except Exception:
        pass
    try:
        service.shutdown()
    finally:
        os._exit(0)


def main() -> int:
    parser = argparse.ArgumentParser(description="Electron dashboard Python backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("SURVEILLANCE_PORT", "8765")))
    args = parser.parse_args()

    app = QCoreApplication(sys.argv)
    service = SurveillanceService()
    service.start()

    server = ThreadingHTTPServer((args.host, args.port), _make_handler(service))
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True, name="ApiServer")
    server_thread.start()

    threading.Thread(target=_watch_parent, args=(service,), daemon=True, name="ParentWatch").start()

    print(f"READY http://{args.host}:{args.port}", flush=True)
    try:
        return int(app.exec() or 0)
    except KeyboardInterrupt:
        return 0
    finally:
        try:
            server.shutdown()
        except Exception:
            pass
        service.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
