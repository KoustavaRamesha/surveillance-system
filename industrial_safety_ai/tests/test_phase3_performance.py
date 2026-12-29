from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import core.alert_manager as alert_manager_module
import core.inference_manager as inference_module
from core.alert_manager import AlertManager
from core.inference_manager import InferenceManager
from core.performance import PerformanceMonitor


class _FakeModel:
    def __init__(self, names=None):
        self.names = names or {0: "person"}
        self.predictor = SimpleNamespace(trackers=["old-tracker"])
        self.reset_count = 0


# --- Issue 13: separate performance metrics ---


def test_performance_monitor_reports_separate_rates_and_latency() -> None:
    now = [100.0]

    def clock() -> float:
        return now[0]

    monitor = PerformanceMonitor(window_seconds=5.0, clock=clock)
    monitor.record_frame_submitted("CAM-1")
    monitor.record_frame_submitted("CAM-1")
    monitor.record_frame_dropped("CAM-1")
    monitor.record_inference("CAM-1", 0.1)
    monitor.record_inference("CAM-1", 0.2)
    monitor.record_display("CAM-1")
    monitor.record_alert("CAM-1", 0.45)
    monitor.record_alert("CAM-1", 0.15)
    now[0] += 1.0

    summary = monitor.summary()
    camera = summary["cameras"]["CAM-1"]

    assert camera["submitted"] == 2
    assert camera["dropped"] == 1
    assert camera["processed"] == 2
    assert camera["capture_fps"] == 2.0
    assert camera["inference_fps"] == 2.0
    assert camera["display_fps"] == 1.0
    assert camera["mean_inference_ms"] == 150.0
    assert camera["frame_age_s"] == 1.0
    assert summary["alert_latency_samples"] == 2
    assert summary["dropped_total"] == 1
    assert 0.1 <= summary["alert_latency_p95_s"] <= 0.45


def test_inference_manager_records_frame_age_and_drops() -> None:
    manager = InferenceManager(model_path="m.pt", demo_mode=False)
    manager._running = True
    # Queue is full at maxlen=2; the oldest frame will be dropped.
    manager.submit_frame("CAM-1", np.zeros((4, 4, 3), dtype=np.uint8))
    manager.submit_frame("CAM-1", np.zeros((4, 4, 3), dtype=np.uint8))
    manager.submit_frame("CAM-1", np.zeros((4, 4, 3), dtype=np.uint8))

    summary = manager.metrics.summary()
    camera = summary["cameras"]["CAM-1"]
    assert camera["submitted"] == 3
    assert camera["dropped"] == 1


def test_alert_manager_records_alert_latency(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        alert_manager_module,
        "save_incident_frame",
        lambda frame, t, i, base_dir=None: tmp_path / f"{i}.jpg",
    )
    monkeypatch.setattr(alert_manager_module, "add_incident", lambda **kw: 1)
    monitor = PerformanceMonitor()
    manager = AlertManager(cooldown_seconds=0, metrics=monitor)
    import time as time_module

    captured_at = time_module.time() - 0.25
    manager.process_detections(
        "CAM-1",
        "North",
        [{"label": "fire", "confidence": 0.9, "captured_at": captured_at}],
        np.zeros((4, 4, 3), dtype=np.uint8),
    )

    summary = monitor.summary()
    assert summary["alert_latency_samples"] == 1
    assert 0.2 <= summary["alert_latency_p95_s"] < 5.0


# --- Issue 14: model lifecycle and per-camera state cleanup ---


def test_primary_and_first_camera_share_one_loaded_model(monkeypatch) -> None:
    load_calls = []

    def fake_load(path):
        load_calls.append(path)
        return _FakeModel()

    monkeypatch.setattr(inference_module, "load_model", fake_load)
    manager = InferenceManager(model_path="m.pt")

    manager.load_model()
    assert len(load_calls) == 1
    assert len(manager._idle_models) == 1

    first = manager._acquire_camera_model()
    assert first is manager._model
    assert len(load_calls) == 1  # reused, no duplicate load

    second = manager._acquire_camera_model()
    assert second is not first
    assert len(load_calls) == 2


def test_release_camera_frees_state_and_reuses_model_without_tracking(monkeypatch) -> None:
    load_calls = []

    def fake_load(path):
        load_calls.append(path)
        return _FakeModel()

    monkeypatch.setattr(inference_module, "load_model", fake_load)
    manager = InferenceManager(model_path="m.pt")
    manager.load_model()
    cam_model = manager._acquire_camera_model()
    manager._camera_models["CAM-1"] = cam_model
    manager._stabilizers["CAM-1"] = object()
    manager._fire_confirmers["CAM-1"] = object()
    manager._processed_frames["CAM-1"] = 10
    manager._last_infer_time["CAM-1"] = 123.0
    manager._camera_zones["CAM-1"] = {"name": "Zone"}
    manager._frame_counter["CAM-1"] = 5
    manager._frames["CAM-1"] = __import__("collections").deque([("frame", 0.0, 1)])

    manager.release_camera("CAM-1")
    manager._process_pending_releases()

    assert "CAM-1" not in manager._camera_models
    assert "CAM-1" not in manager._stabilizers
    assert "CAM-1" not in manager._fire_confirmers
    assert "CAM-1" not in manager._processed_frames
    assert "CAM-1" not in manager._last_infer_time
    assert "CAM-1" not in manager._camera_zones
    assert "CAM-1" not in manager._frames
    assert "CAM-1" not in manager._frame_counter
    # Tracker history was cleared and the model went back to the pool.
    assert cam_model.predictor is None
    assert manager._idle_models == [cam_model]

    reused = manager._acquire_camera_model()
    assert reused is cam_model
    assert len(load_calls) == 1  # no new model load after release
    assert reused.predictor is None


def test_release_all_state_clears_models(monkeypatch) -> None:
    monkeypatch.setattr(inference_module, "load_model", lambda path: _FakeModel())
    monkeypatch.setattr(
        inference_module, "load_fire_smoke_model", lambda path: _FakeModel({0: "Fire"})
    )
    manager = InferenceManager(model_path="m.pt", fire_smoke_model_path="fs.pt")
    manager.load_model()
    manager._camera_models["CAM-1"] = manager._acquire_camera_model()

    manager._release_all_state()

    assert manager._camera_models == {}
    assert manager._idle_models == []
    assert manager._model is None
    assert manager._fire_smoke_model is None
