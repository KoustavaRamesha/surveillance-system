from __future__ import annotations

import threading
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from core import camera_worker as camera_worker_module
from core.camera_worker import CameraWorker
from ui import main_window as main_window_module
from ui.camera_tile import CameraTile
from ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_camera_worker_releases_capture_when_stopped(monkeypatch):
    released = threading.Event()
    worker_ref = {}

    class FakeCapture:
        def isOpened(self):
            return not released.is_set()

        def set(self, *_args):
            return True

        def read(self):
            # Stop cooperatively after the first successful read.
            worker_ref["worker"]._running = False
            return True, np.zeros((8, 8, 3), dtype=np.uint8)

        def release(self):
            released.set()

    monkeypatch.setattr(camera_worker_module.cv2, "VideoCapture", lambda _source: FakeCapture())
    worker = CameraWorker("CAM-TEST", "0", reconnect_initial=0, reconnect_max=0)
    worker_ref["worker"] = worker
    statuses = []
    worker.status_updated.connect(
        lambda _camera_id, status: statuses.append(status),
        Qt.ConnectionType.DirectConnection,
    )

    worker.start()
    try:
        assert worker.wait(2000)
    finally:
        worker.stop()

    assert released.is_set()
    assert statuses[0] == "Connecting"
    assert statuses[-1] == "Stopped"


def test_tile_renders_bgr_frame_without_color_conversion(qt_app, monkeypatch):
    tile = CameraTile()
    tile.resize(320, 240)
    tile.show()
    qt_app.processEvents()

    frame = np.zeros((48, 64, 3), dtype=np.uint8)
    frame[:, :, 2] = 255  # OpenCV BGR red.

    def unexpected_conversion(*_args, **_kwargs):
        raise AssertionError("BGR frames should not need color conversion")

    monkeypatch.setattr("ui.camera_tile.cv2.cvtColor", unexpected_conversion)
    tile.show_frame(frame)

    pixmap = tile.preview.pixmap()
    assert not pixmap.isNull()
    assert pixmap.toImage().pixelColor(0, 0).red() == 255
    assert pixmap.toImage().pixelColor(0, 0).blue() == 0
    assert "LIVE" in tile.live_indicator.text()
    tile.close()


def test_dashboard_throttles_raw_frames_and_uses_cached_analytics(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(main_window_module.time, "time", lambda: now[0])

    class FakeTile:
        def __init__(self):
            self.frames = []

        def show_frame(self, frame):
            self.frames.append(frame)

    class FakeInference:
        def __init__(self):
            self.frames = []

        def submit_frame(self, camera_id, frame, zone_config=None):
            self.frames.append((camera_id, frame, zone_config))

    tile = FakeTile()
    inference = FakeInference()
    first_frame = object()
    next_frame = object()
    zone = {"name": "Restricted"}
    dashboard = SimpleNamespace(
        inference=inference,
        _camera_config_cache={"CAM-1": {"analytics_enabled": 0}},
        _parsed_zone_cache={},
        _camera_tile_map={"CAM-1": tile},
        _last_frame_display={},
        display_frame_interval=0.03,
    )

    MainWindow.on_frame(dashboard, "CAM-1", first_frame)
    now[0] += 0.01
    MainWindow.on_frame(dashboard, "CAM-1", next_frame)
    assert tile.frames == [first_frame]

    now[0] += 0.03
    MainWindow.on_frame(dashboard, "CAM-1", next_frame)
    assert tile.frames == [first_frame, next_frame]

    dashboard._camera_config_cache["CAM-1"]["analytics_enabled"] = 1
    dashboard._parsed_zone_cache["CAM-1"] = zone
    MainWindow.on_frame(dashboard, "CAM-1", first_frame)

    assert inference.frames == [("CAM-1", first_frame, zone)]
    assert tile.frames == [first_frame, next_frame]
