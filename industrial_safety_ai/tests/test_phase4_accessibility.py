from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from ui import main_window as main_window_module
from ui.camera_tile import CameraTile
from ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_tile_status_text_scales_with_point_sizes(qt_app) -> None:
    tile = CameraTile()

    px_font = re.compile(r"font-size:\s*\d+px")
    for label in (tile.live_indicator, tile.ai_indicator, tile.freshness_label, tile.info):
        assert not px_font.search(label.styleSheet())
        assert label.font().pointSize() >= 8

    tile.set_live_status(True)
    tile.set_live_status(False)
    tile.set_ai_status(True)
    tile.set_ai_status(False)
    assert not px_font.search(tile.live_indicator.styleSheet())
    assert not px_font.search(tile.ai_indicator.styleSheet())
    tile.close()


def test_tile_exposes_accessible_state_text(qt_app) -> None:
    tile = CameraTile()

    assert tile.live_indicator.accessibleName() == "Camera connection state"
    assert tile.ai_indicator.accessibleName() == "AI analysis state"
    tile.set_live_status(False)
    assert "OFFLINE" in tile.live_indicator.accessibleDescription()
    tile.set_ai_status(False)
    assert "UNAVAILABLE" in tile.ai_indicator.accessibleDescription()
    tile.close()


def test_minimum_window_is_smaller_for_scaled_displays() -> None:
    assert main_window_module.MIN_WINDOW_WIDTH <= 1000
    assert main_window_module.MIN_WINDOW_HEIGHT <= 650


def test_sidebar_toggle_hides_and_shows_left_panel() -> None:
    state = {"visible": True}

    class FakePanel:
        def setVisible(self, visible: bool) -> None:
            state["visible"] = visible

    dashboard = SimpleNamespace(left_panel=FakePanel())

    MainWindow._set_sidebar_visible(dashboard, False)
    assert state["visible"] is False

    MainWindow._set_sidebar_visible(dashboard, True)
    assert state["visible"] is True


def test_sidebar_toggle_handles_missing_panel() -> None:
    MainWindow._set_sidebar_visible(SimpleNamespace(), True)
