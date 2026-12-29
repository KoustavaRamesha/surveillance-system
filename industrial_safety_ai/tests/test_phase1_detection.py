from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import core.alert_manager as alert_manager_module
import core.inference_manager as inference_module
from core.alert_manager import AlertManager
from core.model_utils import (
    missing_capabilities,
    model_capabilities,
    resolve_fire_smoke_model_path,
    resolve_model_path,
)
from ui.main_window import MainWindow


# --- Issue 01: model roles, multi-model inference and capabilities ---


def test_primary_resolution_never_selects_fire_smoke_checkpoint(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "fire_smoke.pt").write_bytes(b"fire")
    (models_dir / "fire_smoke_yolo26.pt").write_bytes(b"fire2")
    (tmp_path / "yolo11m.pt").write_bytes(b"general")

    resolved = resolve_model_path(base_dir=tmp_path, models_dir=models_dir)

    assert resolved == str(tmp_path / "yolo11m.pt")


def test_primary_resolution_prefers_named_general_model(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "aaa_custom.pt").write_bytes(b"custom")
    (models_dir / "yolo11m.pt").write_bytes(b"general")

    resolved = resolve_model_path(base_dir=tmp_path, models_dir=models_dir)

    assert resolved == str(models_dir / "yolo11m.pt")


def test_fire_smoke_resolution_prefers_configured_checkpoint(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "fire_smoke.pt").write_bytes(b"old")
    (models_dir / "fire_smoke_yolo26.pt").write_bytes(b"new")

    resolved = resolve_fire_smoke_model_path(base_dir=tmp_path, models_dir=models_dir)

    assert resolved == str(models_dir / "fire_smoke_yolo26.pt")


def test_capabilities_report_missing_ppe_features() -> None:
    capabilities = model_capabilities({0: "Person", 43: "knife", 44: "Fire", 45: "Smoke"})

    assert capabilities["person_detection"] is True
    assert capabilities["restricted_area_intrusion"] is True
    assert capabilities["knife"] is True
    assert capabilities["fire"] is True
    assert capabilities["smoke"] is True
    assert capabilities["helmet_detection"] is False
    assert capabilities["missing_helmet"] is False
    assert capabilities["safety_vest"] is False
    assert capabilities["missing_vest"] is False
    assert set(missing_capabilities(capabilities)) == {
        "helmet_detection",
        "missing_helmet",
        "safety_vest",
        "missing_vest",
    }


class _FakeModel:
    def __init__(self, names):
        self.names = names


def test_inference_manager_loads_both_model_roles(monkeypatch) -> None:
    monkeypatch.setattr(
        inference_module,
        "load_model",
        lambda path: _FakeModel({0: "person", 43: "knife"}),
    )
    monkeypatch.setattr(
        inference_module,
        "load_fire_smoke_model",
        lambda path: _FakeModel({0: "Fire", 1: "Smoke"}),
    )
    received = []
    manager = inference_module.InferenceManager(
        model_path="primary.pt", fire_smoke_model_path="fire_smoke.pt"
    )
    manager.capabilities_updated.connect(received.append)

    manager.load_model()

    info = received[-1]
    assert info["primary_model"] == "primary.pt"
    assert info["fire_smoke_model"] == "fire_smoke.pt"
    capabilities = info["capabilities"]
    assert capabilities["person_detection"] is True
    assert capabilities["knife"] is True
    assert capabilities["fire"] is True
    assert capabilities["smoke"] is True
    assert capabilities["helmet_detection"] is False


def test_fire_smoke_model_failure_keeps_primary_running(monkeypatch) -> None:
    monkeypatch.setattr(
        inference_module,
        "load_model",
        lambda path: _FakeModel({0: "person", 43: "knife"}),
    )

    def fail(_path):
        raise RuntimeError("broken checkpoint")

    monkeypatch.setattr(inference_module, "load_fire_smoke_model", fail)
    statuses = []
    manager = inference_module.InferenceManager(
        model_path="primary.pt", fire_smoke_model_path="bad.pt"
    )
    manager.status_updated.connect(statuses.append)

    manager.load_model()

    assert manager._model is not None
    assert "Primary model loaded" in " ".join(statuses)
    assert "Fire/smoke model load failed" in " ".join(statuses)


def test_supplemental_fire_smoke_thresholds_and_confirmation(monkeypatch) -> None:
    manager = inference_module.InferenceManager(
        model_path="primary.pt",
        fire_smoke_model_path="fs.pt",
        ai_fps=8,
        fire_confidence=0.75,
        smoke_confidence=0.25,
    )
    manager._primary_labels = {"person", "knife"}
    manager._fire_smoke_model = object()
    infer_calls = []

    def fake_infer(_model, _frame, confidence, imgsz=None):
        infer_calls.append(confidence)
        return [
            {"label": "fire", "confidence": 0.8, "box": [0, 0, 1, 1], "centre": [0.5, 0.5]},
            {"label": "fire", "confidence": 0.4, "box": [0, 0, 1, 1], "centre": [0.5, 0.5]},
            {"label": "smoke", "confidence": 0.3, "box": [0, 0, 1, 1], "centre": [0.5, 0.5]},
        ]

    monkeypatch.setattr(inference_module, "infer_frame", fake_infer)

    results = [manager._supplemental_detections("CAM-1", object()) for _ in range(5)]

    assert infer_calls == [0.25] * 5
    for result in results[:4]:
        assert [d["label"] for d in result] == ["smoke"]
    assert sorted(d["label"] for d in results[4]) == ["fire", "smoke"]


def test_supplemental_model_skipped_when_primary_has_fire_and_smoke(monkeypatch) -> None:
    manager = inference_module.InferenceManager(
        model_path="primary.pt", fire_smoke_model_path="fs.pt"
    )
    manager._primary_labels = {"person", "fire", "smoke"}
    manager._fire_smoke_model = object()

    def fail(*_args, **_kwargs):
        raise AssertionError("supplementary model should not run")

    monkeypatch.setattr(inference_module, "infer_frame", fail)

    assert manager._supplemental_detections("CAM-1", object()) == []


# --- Issue 02: monitoring is independent from the visible camera grid ---


class _FakeTile:
    def __init__(self) -> None:
        self.info: list[str] = []
        self.frames: list = []
        self.alerts: list = []

    def update_info(self, text: str) -> None:
        self.info.append(text)

    def show_frame(self, frame) -> None:
        self.frames.append(frame)

    def set_alert_state(self, *args, **kwargs) -> None:
        self.alerts.append((args, kwargs))

    def set_ai_status(self, active: bool) -> None:
        self.ai_active = active


class _FakeAlertWorker:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit(self, camera_id, camera_name, detections, frame) -> bool:
        self.submitted.append((camera_id, camera_name, detections, frame))
        return True


def _dashboard(tile_map: dict) -> SimpleNamespace:
    return SimpleNamespace(
        _closing=False,
        _workers={"CAM-1": object(), "CAM-2": object()},
        _camera_tile_map=tile_map,
        _camera_config_cache={
            "CAM-1": {"name": "North"},
            "CAM-2": {"name": "South"},
        },
        _last_annotation_display={},
        display_frame_interval=0.0,
        alert_worker=_FakeAlertWorker(),
    )


def test_hidden_connected_camera_still_submits_alerts() -> None:
    dashboard = _dashboard({"CAM-1": _FakeTile()})
    detections = [{"label": "fire", "confidence": 0.9}]
    frame = object()

    MainWindow.on_detections(dashboard, "CAM-2", detections, frame)

    assert dashboard.alert_worker.submitted == [("CAM-2", "South", detections, frame)]


def test_visible_camera_still_draws_and_submits_alerts() -> None:
    tile = _FakeTile()
    dashboard = _dashboard({"CAM-1": tile})
    detections = [{"label": "restricted_area_intrusion", "confidence": 0.9}]
    frame = object()

    MainWindow.on_detections(dashboard, "CAM-1", detections, frame)

    assert tile.frames == [frame]
    assert tile.alerts
    assert dashboard.alert_worker.submitted == [("CAM-1", "North", detections, frame)]


def test_disconnected_camera_results_are_ignored() -> None:
    dashboard = _dashboard({"CAM-1": _FakeTile()})

    MainWindow.on_detections(dashboard, "CAM-9", [{"label": "fire"}], object())

    assert dashboard.alert_worker.submitted == []


def test_camera_order_keeps_hidden_connected_cameras() -> None:
    dashboard = SimpleNamespace(
        _workers={"CAM-1": object(), "CAM-2": object(), "CAM-3": object()},
        _camera_tile_map={"CAM-2": object(), "CAM-1": object()},
    )

    assert MainWindow._ordered_connected_camera_ids(dashboard) == [
        "CAM-2",
        "CAM-1",
        "CAM-3",
    ]


# --- Issues 03 and 04: alert manager evidence, timestamps and SMS isolation ---


def _patch_alert_side_effects(monkeypatch, tmp_path: Path):
    saved: dict[str, np.ndarray] = {}
    incidents: list[dict] = []
    sms: list[tuple[str, dict]] = []

    def fake_save(frame, incident_type, incident_id, base_dir=None):
        path = tmp_path / f"{incident_id}.jpg"
        path.write_bytes(b"img")
        saved[path.name] = frame
        return path

    def fake_add(**kwargs):
        incidents.append(kwargs)
        return len(incidents)

    def fake_sms(message, **kwargs):
        sms.append((message, kwargs))
        return True

    monkeypatch.setattr(alert_manager_module, "save_incident_frame", fake_save)
    monkeypatch.setattr(alert_manager_module, "add_incident", fake_add)
    monkeypatch.setattr(alert_manager_module, "send_sms_alert", fake_sms)
    return saved, incidents, sms


def test_each_incident_keeps_its_own_evidence_frame_and_capture_time(
    monkeypatch, tmp_path: Path
) -> None:
    saved, incidents, _sms = _patch_alert_side_effects(monkeypatch, tmp_path)
    manager = AlertManager(cooldown_seconds=0)
    frame_a = np.zeros((4, 4, 3), dtype=np.uint8)
    frame_a[0, 0, 0] = 1
    frame_b = np.zeros((4, 4, 3), dtype=np.uint8)
    frame_b[0, 0, 0] = 2
    t1 = 1700000000.0
    t2 = 1700000005.0

    manager.process_detections(
        "CAM-1",
        "North",
        [{"label": "fire", "confidence": 0.9, "captured_at": t1, "frame_id": 1}],
        frame_a,
    )
    manager.process_detections(
        "CAM-1",
        "North",
        [{"label": "knife", "confidence": 0.8, "captured_at": t2, "frame_id": 2}],
        frame_b,
    )

    assert len(incidents) == 2
    fire_evidence = saved[Path(incidents[0]["evidence_image_path"]).name]
    knife_evidence = saved[Path(incidents[1]["evidence_image_path"]).name]
    assert fire_evidence[0, 0, 0] == 1
    assert knife_evidence[0, 0, 0] == 2
    assert incidents[0]["timestamp"] == datetime.fromtimestamp(t1).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    assert incidents[1]["timestamp"] == datetime.fromtimestamp(t2).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


@pytest.mark.parametrize("source", ["demo", "replay"])
def test_non_live_sources_record_source_and_never_send_sms(
    monkeypatch, tmp_path: Path, source: str
) -> None:
    _saved, incidents, sms = _patch_alert_side_effects(monkeypatch, tmp_path)
    manager = AlertManager(cooldown_seconds=0)

    logged = manager.process_detections(
        "CAM-1",
        "North",
        [{"label": "fire", "confidence": 0.9}],
        np.zeros((4, 4, 3), dtype=np.uint8),
        source_type=source,
        session_id="sess-1",
    )

    assert sms == []
    assert incidents[0]["source_type"] == source
    assert incidents[0]["session_id"] == "sess-1"
    assert logged[0]["source_type"] == source


def test_live_critical_event_sends_sms(monkeypatch, tmp_path: Path) -> None:
    _saved, incidents, sms = _patch_alert_side_effects(monkeypatch, tmp_path)
    manager = AlertManager(cooldown_seconds=0)

    manager.process_detections(
        "CAM-1",
        "North",
        [{"label": "fire", "confidence": 0.9}],
        np.zeros((4, 4, 3), dtype=np.uint8),
        source_type="live",
    )

    assert len(sms) == 1
    assert sms[0][1]["source"] == "live"
    assert incidents[0]["source_type"] == "live"
