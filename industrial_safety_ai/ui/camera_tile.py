from __future__ import annotations

import time

import cv2
from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QImage, QPixmap, QFont
from PySide6.QtWidgets import QLabel, QVBoxLayout, QHBoxLayout, QFrame, QGraphicsOpacityEffect


class CameraTile(QFrame):
    """Display a camera feed, camera status, and steady safety alerts."""

    double_clicked = Signal()

    # A frame older than this is shown as stale, never as LIVE.
    STALE_AFTER_SECONDS = 3.0

    # Status text uses point sizes so it scales with Windows display scaling.
    STATUS_FONT_PT = 9
    INFO_FONT_PT = 10

    THREAT_COLORS = {
        "critical": {"border": "#EF4444", "background": "rgba(239, 68, 68, 0.12)"},
        "high": {"border": "#F97316", "background": "rgba(249, 115, 22, 0.10)"},
        "medium": {"border": "#F59E0B", "background": "rgba(245, 158, 11, 0.08)"},
        "low": {"border": "#06B6D4", "background": "rgba(6, 182, 212, 0.06)"},
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("CameraTile")
        # Allow dense 3×3 and 4×4 monitoring layouts to resize cleanly.
        self.setMinimumSize(160, 120)

        self._alert_active = False
        self._alert_severity = "critical"
        self._last_set_style = ""
        self._last_frame_monotonic: float | None = None
        self._stale = False
        self._ai_active = False

        self._alert_timer = QTimer(self)
        self._alert_timer.setSingleShot(True)
        self._alert_timer.timeout.connect(self._clear_alert)

        self._setup_ui()
        self._clear_alert()

        # Frame freshness monitor: a frozen feed must not keep showing LIVE.
        self._freshness_timer = QTimer(self)
        self._freshness_timer.setInterval(500)
        self._freshness_timer.timeout.connect(self.refresh_freshness)
        self._freshness_timer.start()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)

        # -------------------------------------------------------------
        # 1. Header HUD Bar
        # -------------------------------------------------------------
        self.hud_header = QHBoxLayout()
        self.hud_header.setSpacing(6)

        # Camera Identifier Badge
        self.cam_badge = QLabel("CAM --")
        self.cam_badge.setFont(QFont("Arial", 8, QFont.Bold))
        self.cam_badge.setStyleSheet("""
            background: #182030;
            color: #93C5FD;
            border: 1px solid #2B3A55;
            border-radius: 4px;
            padding: 2px 7px;
            font-size: 10pt;
        """)
        self.cam_badge.setAccessibleName("Camera identifier")
        self.hud_header.addWidget(self.cam_badge)

        # Live connection status indicator
        self.live_indicator = QLabel("● STANDBY")
        self.live_indicator.setFont(QFont("Segoe UI", self.STATUS_FONT_PT, QFont.Bold))
        self.live_indicator.setStyleSheet("color: #64748B;")
        self.live_indicator.setAccessibleName("Camera connection state")
        self.live_indicator.setToolTip("Camera connection state (LIVE or OFFLINE)")
        self.hud_header.addWidget(self.live_indicator)

        # AI analysis status indicator (separate from the connection state)
        self.ai_indicator = QLabel("● AI IDLE")
        self.ai_indicator.setFont(QFont("Segoe UI", self.STATUS_FONT_PT, QFont.Bold))
        self.ai_indicator.setStyleSheet("color: #64748B;")
        self.ai_indicator.setAccessibleName("AI analysis state")
        self.ai_indicator.setToolTip("AI analysis state (ACTIVE or UNAVAILABLE)")
        self.hud_header.addWidget(self.ai_indicator)

        # Severity banner (shown only while an alert is active)
        self.threat_banner = QLabel("THREAT ACTIVE")
        self.threat_banner.setFont(QFont("Segoe UI", 8, QFont.Bold))
        self.threat_banner.setStyleSheet("""
            background: #EF4444;
            color: #FFFFFF;
            border-radius: 3px;
            padding: 2px 6px;
            font-size: 9pt;
            font-weight: bold;
        """)
        self.threat_banner.setVisible(False)
        self.hud_header.addWidget(self.threat_banner)

        self.hud_header.addStretch()

        # Restricted Zone Tag
        self.zone_badge = QLabel("")
        self.zone_badge.setFont(QFont("Arial", 8))
        self.zone_badge.setStyleSheet("""
            background: #271733;
            color: #E879F9;
            border: 1px solid #48235F;
            border-radius: 4px;
            padding: 2px 6px;
            font-size: 9pt;
            font-weight: 500;
        """)
        self.zone_badge.setVisible(False)
        self.hud_header.addWidget(self.zone_badge)

        layout.addLayout(self.hud_header)

        # -------------------------------------------------------------
        # 2. Video Preview Canvas
        # -------------------------------------------------------------
        self.preview = QLabel("No Signal\nDouble click or connect camera feed")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setStyleSheet("""
            background: #06090F;
            color: #64748B;
            font-size: 11pt;
            border-radius: 6px;
            border: 1px solid #131A29;
        """)
        self.preview.setAccessibleName("Camera preview")
        layout.addWidget(self.preview, 1)

        # -------------------------------------------------------------
        # 3. Bottom Tactical Status Bar
        # -------------------------------------------------------------
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(6)
        self.info = QLabel("Ready")
        self.info.setFont(QFont("Segoe UI", self.INFO_FONT_PT))
        self.info.setStyleSheet("color: #94A3B8; padding: 2px 4px;")
        bottom_row.addWidget(self.info)
        bottom_row.addStretch()
        self.freshness_label = QLabel("No frames yet")
        self.freshness_label.setFont(QFont("Segoe UI", self.INFO_FONT_PT))
        self.freshness_label.setStyleSheet("color: #94A3B8; padding: 2px 4px;")
        self.freshness_label.setAccessibleName("Last frame age")
        bottom_row.addWidget(self.freshness_label)
        layout.addLayout(bottom_row)

        self._preview_effect = QGraphicsOpacityEffect(self.preview)
        self._preview_effect.setOpacity(0.35)

    def set_camera_label(self, label: str, zone_name: str | None = None):
        self.cam_badge.setText(label)
        if zone_name:
            self.zone_badge.setText(f"ZONE: {zone_name}")
            self.zone_badge.setVisible(True)
        else:
            self.zone_badge.setVisible(False)

    def set_live_status(self, is_live: bool):
        if is_live:
            self.live_indicator.setText("● LIVE")
            self.live_indicator.setStyleSheet("color: #10B981; font-weight: bold;")
        else:
            self.live_indicator.setText("● OFFLINE")
            self.live_indicator.setStyleSheet("color: #EF4444; font-weight: bold;")
        self.live_indicator.setAccessibleDescription(self.live_indicator.text())

    def set_ai_status(self, active: bool):
        """Show whether AI analysis is producing results for this feed."""
        self._ai_active = bool(active)
        if active:
            self.ai_indicator.setText("● AI ACTIVE")
            self.ai_indicator.setStyleSheet("color: #10B981; font-weight: bold;")
        else:
            self.ai_indicator.setText("● AI UNAVAILABLE")
            self.ai_indicator.setStyleSheet("color: #F59E0B; font-weight: bold;")
        self.ai_indicator.setAccessibleDescription(self.ai_indicator.text())

    def refresh_freshness(self, now: float | None = None) -> None:
        """Mark the feed stale when no new frame arrived within the limit."""
        if self._last_frame_monotonic is None:
            self.freshness_label.setText("No frames yet")
            return
        current = time.monotonic() if now is None else now
        age = max(0.0, current - self._last_frame_monotonic)
        self.freshness_label.setText(f"Last frame: {age:.1f}s ago")
        stale = age > self.STALE_AFTER_SECONDS
        if stale != self._stale:
            self._stale = stale
            if stale:
                self.preview.setGraphicsEffect(self._preview_effect)
                self.set_live_status(False)
            else:
                self.preview.setGraphicsEffect(None)

    def set_alert_state(self, active: bool, severity: str = "critical", duration_ms: int = 3500) -> None:
        """Show a steady severity cue and clear it after ``duration_ms``."""
        sev = str(severity).lower()
        if active:
            # If already active with the same severity, simply extend the timer without re-triggering
            if self._alert_active and self._alert_severity == sev:
                self._alert_timer.start(duration_ms)
                return

            self._alert_active = True
            self._alert_severity = sev

            threat_cfg = self.THREAT_COLORS.get(sev, self.THREAT_COLORS["critical"])
            self.threat_banner.setText(f"{sev.upper()} ALERT")
            self.threat_banner.setStyleSheet(f"""
                background: {threat_cfg['border']};
                color: #FFFFFF;
                border-radius: 3px;
                padding: 2px 6px;
                font-size: 9pt;
                font-weight: bold;
            """)
            self.threat_banner.setVisible(True)

            # Keep incident emphasis steady without a distracting animation.
            self._alert_timer.start(duration_ms)
            self._apply_alert_style()
        else:
            self._clear_alert()

    def _apply_alert_style(self) -> None:
        severity = self.THREAT_COLORS.get(
            self._alert_severity, self.THREAT_COLORS["critical"]
        )
        style = f"""
            QFrame#CameraTile {{
                background-color: {severity['background']};
                border: 2px solid {severity['border']};
                border-radius: 8px;
            }}
        """
        if style != self._last_set_style:
            self.setStyleSheet(style)
            self._last_set_style = style

    def _clear_alert(self) -> None:
        self._alert_active = False
        self._alert_timer.stop()
        self.threat_banner.setVisible(False)

        resting_style = """
            QFrame#CameraTile {{
                background-color: #0D111A;
                border: 1px solid #1E2638;
                border-radius: 8px;
            }}
            QFrame#CameraTile:hover {{
                border-color: #2F3D59;
            }}
        """
        if resting_style != self._last_set_style:
            self.setStyleSheet(resting_style)
            self._last_set_style = resting_style

    def update_info(self, text: str) -> None:
        self.info.setText(text)

    def show_frame(self, frame) -> None:
        try:
            target_w = self.preview.width()
            target_h = self.preview.height()
            h, w = frame.shape[:2]
            if w > 0 and h > 0 and target_w > 0 and target_h > 0:
                scale = min(target_w / w, target_h / h)
                if scale < 1.0:
                    new_w = max(1, int(w * scale))
                    new_h = max(1, int(h * scale))
                    frame = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)
            h, w, ch = frame.shape
            bytes_per_line = ch * w
            # OpenCV frames are BGR; Qt can consume that layout directly,
            # avoiding a full-frame color conversion on every displayed frame.
            qimg = QImage(frame.data, w, h, bytes_per_line, QImage.Format_BGR888)
            self.preview.setPixmap(QPixmap.fromImage(qimg))
            self._last_frame_monotonic = time.monotonic()
            if self._stale:
                self._stale = False
                self.preview.setGraphicsEffect(None)
            self.freshness_label.setText("Last frame: 0.0s ago")
            self.set_live_status(True)
        except Exception:
            self.preview.setText("Unable to display frame")

    def mouseDoubleClickEvent(self, event) -> None:
        self.double_clicked.emit()
        super().mouseDoubleClickEvent(event)
