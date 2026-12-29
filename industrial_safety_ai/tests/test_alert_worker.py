from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt

from core.alert_worker import AlertProcessingWorker


class _FakeAlertManager:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls = []
        self.error = error

    def process_detections(self, camera_id, camera_name, detections, annotated_frame):
        self.calls.append((camera_id, camera_name, detections, annotated_frame))
        if self.error:
            raise self.error
        return [{"camera_id": camera_id, "event_type": "fire"}]


def test_worker_processes_requests_off_thread_and_emits_results():
    manager = _FakeAlertManager()
    worker = AlertProcessingWorker(manager)
    done = threading.Event()
    results = []
    callback_thread_ids = []
    worker.alerts_processed.connect(
        lambda *result: (
            results.append(result),
            callback_thread_ids.append(threading.get_ident()),
            done.set(),
        ),
        Qt.ConnectionType.DirectConnection,
    )
    worker.start()

    assert worker.submit("CAM-1", "North", [{"label": "fire"}], None)
    assert done.wait(2)
    worker.stop()

    assert manager.calls[0][0:2] == ("CAM-1", "North")
    assert callback_thread_ids[0] != threading.get_ident()
    assert results[0][0] == "CAM-1"
    assert results[0][1] == [{"camera_id": "CAM-1", "event_type": "fire"}]
    assert results[0][2] is None


def test_worker_reports_processing_errors():
    manager = _FakeAlertManager(RuntimeError("database unavailable"))
    worker = AlertProcessingWorker(manager)
    done = threading.Event()
    results = []
    worker.alerts_processed.connect(
        lambda *result: (results.append(result), done.set()),
        Qt.ConnectionType.DirectConnection,
    )
    worker.start()
    try:
        assert worker.submit("CAM-2", "South", [{"label": "smoke"}], None)
        assert done.wait(2)
    finally:
        worker.stop()

    assert results[0][1] == []
    assert results[0][2] == "database unavailable"


def test_worker_merges_distinct_pending_events_per_camera():
    started = threading.Event()
    release = threading.Event()

    class BlockingManager(_FakeAlertManager):
        def process_detections(self, camera_id, camera_name, detections, annotated_frame):
            if not self.calls:
                started.set()
                assert release.wait(2)
            return super().process_detections(
                camera_id, camera_name, detections, annotated_frame
            )

    manager = BlockingManager()
    worker = AlertProcessingWorker(manager)
    worker.start()
    try:
        assert worker.submit("CAM-3", "East", [{"label": "fire", "frame_id": 1}], "frame-A")
        assert started.wait(2)
        assert worker.submit("CAM-3", "East", [{"label": "smoke", "frame_id": 2}], "frame-B")
        assert worker.submit("CAM-3", "East", [{"label": "no hardhat", "frame_id": 3}], "frame-C")
        release.set()

        # Each pending event is processed with its own frame, not the latest one.
        assert _wait_for_calls(manager, 3)
    finally:
        release.set()
        worker.stop()

    assert [d["label"] for d in manager.calls[0][2]] == ["fire"]
    assert manager.calls[0][3] == "frame-A"
    assert [d["label"] for d in manager.calls[1][2]] == ["smoke"]
    assert manager.calls[1][3] == "frame-B"
    assert [d["label"] for d in manager.calls[2][2]] == ["no hardhat"]
    assert manager.calls[2][3] == "frame-C"


def test_worker_keeps_first_pending_frame_for_duplicate_event():
    started = threading.Event()
    release = threading.Event()

    class BlockingManager(_FakeAlertManager):
        def process_detections(self, camera_id, camera_name, detections, annotated_frame):
            if not self.calls:
                started.set()
                assert release.wait(2)
            return super().process_detections(
                camera_id, camera_name, detections, annotated_frame
            )

    manager = BlockingManager()
    worker = AlertProcessingWorker(manager)
    worker.start()
    try:
        assert worker.submit("CAM-4", "West", [{"label": "fire"}], "frame-blocker")
        assert started.wait(2)
        assert worker.submit("CAM-4", "West", [{"label": "fire", "frame_id": 1}], "frame-A")
        assert worker.submit("CAM-4", "West", [{"label": "fire", "frame_id": 2}], "frame-B")
        release.set()
        assert _wait_for_calls(manager, 2)
    finally:
        release.set()
        worker.stop()

    assert manager.calls[1][3] == "frame-A"
    assert manager.calls[1][2][0]["frame_id"] == 1


def _wait_for_calls(manager, count: int) -> bool:
    deadline = time.monotonic() + 2
    while len(manager.calls) < count and time.monotonic() < deadline:
        time.sleep(0.01)
    return len(manager.calls) >= count

