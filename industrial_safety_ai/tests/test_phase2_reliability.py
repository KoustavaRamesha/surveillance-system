from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

import core.alert_manager as alert_manager_module
import core.camera_worker as camera_worker_module
from core.alert_manager import AlertManager
from core.camera_worker import CameraWorker
from core.notification_queue import NotificationService
from core.policy import DetectionPolicy
from database import (
    add_incident,
    create_incidents_table,
    read_recent_incidents,
    read_unresolved_incidents,
)
from ui.camera_tile import CameraTile
from ui.main_window import MainWindow, load_startup_incidents


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


# --- Issue 05: frozen feeds must not keep showing LIVE ---


def test_tile_marks_frozen_feed_stale_and_offline(qt_app) -> None:
    tile = CameraTile()
    frame = np.zeros((32, 48, 3), dtype=np.uint8)

    tile.show_frame(frame)
    assert "LIVE" in tile.live_indicator.text()
    last_time = tile._last_frame_monotonic
    assert last_time is not None

    tile.refresh_freshness(now=last_time + 0.5)
    assert "LIVE" in tile.live_indicator.text()
    assert "0.5s ago" in tile.freshness_label.text()

    tile.refresh_freshness(now=last_time + tile.STALE_AFTER_SECONDS + 1.0)
    assert "OFFLINE" in tile.live_indicator.text()
    assert tile.preview.graphicsEffect() is not None
    tile.close()


def test_ai_status_indicator_is_separate_from_connection_status(qt_app) -> None:
    tile = CameraTile()

    tile.set_ai_status(True)
    assert "AI ACTIVE" in tile.ai_indicator.text()
    tile.set_ai_status(False)
    assert "AI UNAVAILABLE" in tile.ai_indicator.text()
    tile.close()


class _StatusTile:
    def __init__(self) -> None:
        self.info: list[str] = []
        self.live = True
        self.ai = True

    def update_info(self, text: str) -> None:
        self.info.append(text)

    def set_live_status(self, is_live: bool) -> None:
        self.live = is_live

    def set_ai_status(self, active: bool) -> None:
        self.ai = active


def test_disconnect_status_marks_tile_offline_and_ai_unavailable() -> None:
    tile = _StatusTile()
    dashboard = SimpleNamespace(
        _camera_tile_map={"CAM-1": tile},
        statusBar=lambda: SimpleNamespace(showMessage=lambda _m: None),
    )

    MainWindow.on_status(dashboard, "CAM-1", "Reconnecting")

    assert tile.live is False
    assert tile.ai is False

    tile.live = True
    tile.ai = True
    MainWindow.on_status(dashboard, "CAM-1", "Online")
    assert tile.live is True
    assert tile.ai is True


# --- Issue 06: evidence failure must not block incidents ---


def test_evidence_failure_still_records_incident_and_continues(monkeypatch, tmp_path: Path):
    incidents: list[dict] = []
    first_call = {"done": False}

    def fake_save(frame, incident_type, incident_id, base_dir=None):
        if not first_call["done"]:
            first_call["done"] = True
            raise RuntimeError("disk full")
        path = tmp_path / f"{incident_id}.jpg"
        path.write_bytes(b"img")
        return path

    def fake_add(**kwargs):
        incidents.append(kwargs)
        return len(incidents)

    monkeypatch.setattr(alert_manager_module, "save_incident_frame", fake_save)
    monkeypatch.setattr(alert_manager_module, "add_incident", fake_add)
    manager = AlertManager(cooldown_seconds=0)

    logged = manager.process_detections(
        "CAM-1",
        "North",
        [{"label": "fire", "confidence": 0.9}],
        np.zeros((4, 4, 3), dtype=np.uint8),
    )
    logged += manager.process_detections(
        "CAM-1",
        "North",
        [{"label": "knife", "confidence": 0.8}],
        np.zeros((4, 4, 3), dtype=np.uint8),
    )

    assert len(incidents) == 2
    assert logged[0]["evidence_error"] == "disk full"
    assert logged[0]["evidence"] == ""
    assert logged[1]["evidence_error"] is None
    assert logged[1]["evidence"].endswith(".jpg")


def test_dashboard_shows_persistent_fault_on_evidence_failure() -> None:
    faults: list[str] = []
    panel_alerts: list[dict] = []
    dashboard = SimpleNamespace(
        alert_panel=SimpleNamespace(add_alert=lambda a: panel_alerts.append(a)),
        toast_manager=SimpleNamespace(show_alert_toast=lambda a: None),
        _set_fault=lambda text: faults.append(text),
    )
    alert = {
        "db_id": 7,
        "event_type": "fire",
        "evidence_error": "disk full",
        "notification_status": "failed",
    }

    MainWindow._on_alerts_processed(dashboard, "CAM-1", [alert], None)

    assert panel_alerts == [alert]
    assert any("EVIDENCE STORAGE FAILURE" in f for f in faults)
    assert any("SMS NOTIFICATION FAILED" in f for f in faults)

    MainWindow._on_alerts_processed(dashboard, "CAM-1", [], "database unavailable")
    assert any("database unavailable" in f for f in faults)


# --- Issue 07: shared detection policy for desktop and web ---


def test_policy_applies_per_label_confidence_thresholds() -> None:
    policy = DetectionPolicy(
        confidence=0.5,
        knife_confidence=0.15,
        fire_confidence=0.75,
        smoke_confidence=0.25,
    )

    assert policy.inference_confidence() == 0.15
    assert policy.supplemental_inference_confidence() == 0.25
    detections = [
        {"label": "person", "confidence": 0.4},
        {"label": "person", "confidence": 0.6},
        {"label": "knife", "confidence": 0.2},
        {"label": "fire", "confidence": 0.6},
        {"label": "fire", "confidence": 0.8},
        {"label": "smoke", "confidence": 0.3},
    ]

    filtered = policy.filter_detections(detections)

    assert [(d["label"], d["confidence"]) for d in filtered] == [
        ("person", 0.6),
        ("knife", 0.2),
        ("fire", 0.8),
        ("smoke", 0.3),
    ]


def test_policy_supplemental_labels_and_filter() -> None:
    policy = DetectionPolicy(fire_confidence=0.75, smoke_confidence=0.25)
    missing = policy.supplemental_labels({0: "person", 43: "knife"})
    assert missing == {"fire", "smoke"}
    assert policy.supplemental_labels({"person", "Fire", "smoke"}) == set()

    raw = [
        {"label": "Fire", "confidence": 0.7},
        {"label": "fire", "confidence": 0.8},
        {"label": "smoke", "confidence": 0.3},
        {"label": "person", "confidence": 0.99},
    ]
    filtered = policy.filter_supplemental(raw, missing)
    assert [(d["label"], d["confidence"]) for d in filtered] == [
        ("fire", 0.8),
        ("smoke", 0.3),
    ]


# --- Issue 08: persistent notification queue with delivery state ---


def test_notification_queue_tracks_sent_failed_and_dedup(tmp_path: Path) -> None:
    db = tmp_path / "notifications.db"
    sent_messages: list[str] = []
    outcome = {"ok": True}

    def sender(message: str) -> bool:
        sent_messages.append(message)
        return outcome["ok"]

    service = NotificationService(db_path=db, sender=sender)

    result = service.notify(incident_id=1, message="first alert", camera_id="CAM-1", event_type="fire")
    assert result["status"] == "sent"
    assert sent_messages == ["first alert"]

    # Duplicate for the same incident is not sent again.
    duplicate = service.notify(incident_id=1, message="first alert")
    assert duplicate["status"] == "sent"
    assert sent_messages == ["first alert"]

    outcome["ok"] = False
    failed = service.notify(incident_id=2, message="second alert", event_type="fire")
    assert failed["status"] == "failed"
    row = service.get_notification(failed["id"])
    assert row["attempts"] == 1
    assert row["error"]

    # Recovery: retry after restart resends only the failed notification.
    outcome["ok"] = True
    retry_result = service.retry_pending()
    assert retry_result == {"sent": 1, "failed": 0}
    row = service.get_notification(failed["id"])
    assert row["status"] == "sent"
    assert row["attempts"] == 2
    assert sent_messages == ["first alert", "second alert", "second alert"]


def test_notification_retry_stops_after_max_attempts(tmp_path: Path) -> None:
    db = tmp_path / "notifications.db"
    attempts = {"count": 0}

    def failing_sender(message: str) -> bool:
        attempts["count"] += 1
        return False

    service = NotificationService(db_path=db, sender=failing_sender, max_attempts=2)
    failed = service.notify(incident_id=5, message="alert")
    assert failed["status"] == "failed"

    assert service.retry_pending() == {"sent": 0, "failed": 1}
    assert service.retry_pending() == {"sent": 0, "failed": 0}
    assert attempts["count"] == 2
    assert service.notify(incident_id=5, message="alert")["status"] == "failed"
    assert attempts["count"] == 2


def test_alert_manager_records_notification_outcome(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(
        alert_manager_module,
        "save_incident_frame",
        lambda frame, t, i, base_dir=None: tmp_path / f"{i}.jpg",
    )
    monkeypatch.setattr(alert_manager_module, "add_incident", lambda **kw: 42)
    service = NotificationService(db_path=tmp_path / "n.db", sender=lambda msg: False)
    manager = AlertManager(cooldown_seconds=0, notification_service=service)

    logged = manager.process_detections(
        "CAM-1",
        "North",
        [{"label": "fire", "confidence": 0.9}],
        np.zeros((4, 4, 3), dtype=np.uint8),
        source_type="live",
    )

    assert logged[0]["notification_status"] == "failed"
    rows = service.list_notifications()
    assert len(rows) == 1
    assert rows[0]["incident_id"] == 42
    assert rows[0]["status"] == "failed"


# --- Issue 11: workers stop quickly during reconnect waits ---


def test_camera_worker_stops_during_long_reconnect_wait(monkeypatch) -> None:
    class ClosedCapture:
        def isOpened(self):
            return False

        def release(self):
            pass

    monkeypatch.setattr(camera_worker_module.cv2, "VideoCapture", lambda _source: ClosedCapture())
    worker = CameraWorker("CAM-WAIT", "0", reconnect_initial=30.0, reconnect_max=30.0)
    statuses: list[str] = []
    worker.status_updated.connect(
        lambda _cid, status: statuses.append(status),
        __import__("PySide6.QtCore", fromlist=["Qt"]).Qt.ConnectionType.DirectConnection,
    )
    worker.start()
    deadline = time.monotonic() + 2
    while not any("Reconnect" in s for s in statuses) and time.monotonic() < deadline:
        time.sleep(0.01)

    started = time.monotonic()
    worker.request_stop()
    assert worker.wait(2000)
    assert time.monotonic() - started < 1.5
    assert statuses[-1] == "Stopped"


# --- Issue 12: unresolved incidents survive restart ---


def _insert(db: Path, event_type: str, status: str, timestamp: str) -> int:
    return add_incident(
        event_type=event_type,
        severity="Critical" if event_type == "fire" else "Low",
        zone="Zone A",
        confidence=0.9,
        recommendation="Check",
        evidence_image_path="",
        status=status,
        timestamp=timestamp,
        db_path=db,
        source_type="live",
    )


def test_old_unresolved_incident_is_kept_with_25_newer_resolved(tmp_path: Path) -> None:
    db = tmp_path / "startup.db"
    create_incidents_table(db)
    old_fire_id = _insert(db, "fire", "Open", "2026-01-01 10:00:00")
    for day in range(2, 27):
        _insert(db, "smoke", "Resolved", f"2026-01-{day:02d} 10:00:00")

    unresolved = read_unresolved_incidents(db_path=db, source_type="live")
    recent = read_recent_incidents(db_path=db, limit=25, source_type="live")
    combined = load_startup_incidents(recent_limit=25, db_path=db, source_type="live")
    combined_ids = [row["id"] for row in combined]

    assert [row["id"] for row in unresolved] == [old_fire_id]
    assert len(recent) == 25
    assert old_fire_id not in [row["id"] for row in recent]
    assert old_fire_id in combined_ids
    assert len(combined_ids) == 26
    assert combined[0]["id"] == recent[0]["id"]
    assert combined[-1]["id"] == old_fire_id
    fire_row = next(row for row in combined if row["id"] == old_fire_id)
    assert fire_row["timestamp"] == "2026-01-01 10:00:00"
