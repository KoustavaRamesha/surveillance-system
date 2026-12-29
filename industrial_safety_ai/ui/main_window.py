from __future__ import annotations

import threading
import time

import cv2

from PySide6.QtCore import Qt, QTimer, QThread, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QToolBar,
    QVBoxLayout,
    QWidget,
    QComboBox,
    QDialog,
    QListWidgetItem,
    QSplitter,
)

from config import (
    MODELS_DIR,
    BASE_DIR,
    DEFAULT_MODEL_PATH,
    FIRE_SMOKE_MODEL_PATH,
    DEFAULT_AI_FPS,
    DEFAULT_DISPLAY_FPS,
)
from core.alert_worker import AlertProcessingWorker
from core.camera_db import add_camera, delete_camera, get_camera, list_cameras, update_camera, cleanup_duplicate_cameras
from core.camera_worker import CameraWorker
from core.alert_manager import AlertManager
from core.inference_manager import InferenceManager
from core.notification_queue import NotificationService
from core.performance import PerformanceMonitor
from core.model_utils import (
    format_missing_capabilities,
    resolve_fire_smoke_model_path,
    resolve_model_path,
)
from ui.alert_panel import AlertPanel
from ui.camera_dialog import CameraDialog
from ui.camera_tile import CameraTile
from ui.toast import ToastNotificationManager
from rules import severity_for_event


SEVERITY_RANK = {"critical": 3, "high": 2, "medium": 1, "low": 0}
# Flexible minimum so the window still fits smaller or scaled displays.
MIN_WINDOW_WIDTH = 900
MIN_WINDOW_HEIGHT = 600


def load_startup_incidents(
    recent_limit: int = 25,
    db_path=None,
    source_type: str = "live",
) -> list[dict]:
    """Load every unresolved incident plus the newest incidents.

    Unresolved incidents are fetched separately, so old open incidents never
    drop off the dashboard because of newer resolved history.
    """
    from database import read_recent_incidents, read_unresolved_incidents

    kwargs: dict = {"source_type": source_type}
    if db_path is not None:
        kwargs["db_path"] = db_path
    unresolved = read_unresolved_incidents(**kwargs)
    recent = read_recent_incidents(limit=recent_limit, **kwargs)
    seen: set = set()
    combined: list[dict] = []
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
    return combined


class CameraDiscoveryWorker(QThread):
    """Scans USB indices 0..9 for available cameras in a background thread.

    Emits all discovered indices at once via ``cameras_discovered`` to avoid
    race-condition duplicates that occur when indices are emitted one-by-one.
    """

    cameras_discovered = Signal(list)   # emits list[int] of valid USB indices
    finished_scan = Signal()

    def run(self):
        found: list[int] = []
        for idx in range(10):
            try:
                # OpenCV 5.x: explicit DSHOW/MSMF backends no longer support
                # index-based capture. Plain VideoCapture(idx) uses the default
                # backend which handles device enumeration correctly.
                cap = cv2.VideoCapture(idx)
                if cap and cap.isOpened():
                    ret, _ = cap.read()
                    cap.release()
                    if ret:
                        found.append(idx)
                else:
                    try:
                        cap.release()
                    except Exception:
                        pass
            except Exception:
                continue
        self.cameras_discovered.emit(found)
        self.finished_scan.emit()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Industrial Safety Monitor")
        self.setMinimumSize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
        self.resize(1440, 900)
        self.setStyleSheet("""
            QMainWindow, QWidget#DashboardRoot { background: #111820; color: #E7EDF0; }
            QWidget { color: #E7EDF0; font-family: "Segoe UI", sans-serif; font-size: 10pt; }
            QToolBar { background: #172129; border: none; border-bottom: 1px solid #34414A; spacing: 6px; padding: 6px 10px; }
            QToolBar QToolButton { color: #E7EDF0; background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 7px 10px; min-height: 30px; }
            QToolBar QToolButton:hover { background: #26343D; border-color: #44535D; }
            QToolBar QToolButton:focus { border: 2px solid #E8B04B; }
            QMenuBar { background: #172129; color: #E7EDF0; }
            QMenuBar::item:selected, QMenu::item:selected { background: #34414A; }
            QMenu { background: #1B262E; color: #E7EDF0; border: 1px solid #46545D; }
            QMenu::item { padding: 7px 28px; }
            QFrame#Sidebar, QFrame#WorkspaceHeader { background: #172129; border: 1px solid #34414A; border-radius: 7px; }
            QLabel#Eyebrow { color: #E8B04B; font-size: 9pt; font-weight: 700; }
            QLabel#PanelTitle { color: #F3F5F6; font-size: 14pt; font-weight: 650; }
            QLabel#Muted { color: #B2BEC5; }
            QListWidget { background: #111820; color: #E7EDF0; border: 1px solid #34414A; border-radius: 5px; padding: 3px; outline: none; }
            QListWidget::item { min-height: 38px; padding: 5px 7px; border-radius: 3px; }
            QListWidget::item:selected { background: #34414A; border-left: 3px solid #E8B04B; }
            QListWidget::item:hover { background: #26343D; }
            QPushButton { background: #26343D; color: #F3F5F6; border: 1px solid #46545D; border-radius: 5px; padding: 7px 10px; min-height: 30px; }
            QPushButton:hover { background: #34414A; border-color: #71818B; }
            QPushButton:focus, QComboBox:focus { border: 2px solid #E8B04B; }
            QComboBox { background: #111820; color: #F3F5F6; border: 1px solid #46545D; border-radius: 5px; padding: 6px 9px; min-height: 30px; }
            QSplitter::handle { background: #34414A; width: 1px; }
            QStatusBar { background: #172129; color: #B2BEC5; border-top: 1px solid #34414A; }
        """)

        commands = {
            "add": ("Add Camera", self.add_camera_dialog),
            "remove": ("Remove Camera", self.remove_selected_camera),
            "connect": ("Connect Selected", self.connect_selected),
            "disconnect": ("Disconnect Selected", self.disconnect_selected),
            "connect_all": ("Connect All", self.connect_all),
            "disconnect_all": ("Disconnect All", self.disconnect_all),
            "focus": ("Focus Selected", self.focus_selected),
            "zone": ("Draw Restricted Zone", self.draw_zone_dialog),
            "refresh": ("Refresh Camera List", self.refresh_cameras),
        }
        self._actions = {}
        for key, (title, callback) in commands.items():
            action = QAction(title, self)
            action.triggered.connect(callback)
            self._actions[key] = action

        camera_menu = self.menuBar().addMenu("&Cameras")
        for key in ("add", "remove", "refresh"):
            camera_menu.addAction(self._actions[key])
        camera_menu.addSeparator()
        for key in ("connect", "disconnect", "connect_all", "disconnect_all"):
            camera_menu.addAction(self._actions[key])
        self._sidebar_action = QAction("Cameras panel", self)
        self._sidebar_action.setCheckable(True)
        self._sidebar_action.setChecked(True)
        self._sidebar_action.setShortcut("Ctrl+B")
        self._sidebar_action.setToolTip("Show or hide the camera list panel (Ctrl+B)")
        self._sidebar_action.toggled.connect(self._set_sidebar_visible)

        view_menu = self.menuBar().addMenu("&View")
        view_menu.addAction(self._actions["focus"])
        view_menu.addAction(self._actions["zone"])
        view_menu.addAction(self._sidebar_action)

        toolbar = QToolBar("Workspace")
        toolbar.setMovable(False)
        toolbar.setFloatable(False)
        self.addToolBar(toolbar)
        for key in ("add", "connect_all", "disconnect_all", "zone"):
            toolbar.addAction(self._actions[key])
        toolbar.addSeparator()
        toolbar.addWidget(QLabel("Camera layout"))
        self.layout_combo = QComboBox()
        self.layout_combo.setAccessibleName("Camera grid layout")
        self.layout_combo.addItems(["1x1", "2x2", "3x3", "4x4"])
        self.layout_combo.setCurrentIndex(1)
        self.layout_combo.currentIndexChanged.connect(self.on_layout_changed)
        toolbar.addWidget(self.layout_combo)
        toolbar.addAction(self._sidebar_action)

        central = QWidget()
        central.setObjectName("DashboardRoot")
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(12, 12, 12, 10)
        root_layout.setSpacing(10)

        workspace_header = QFrame()
        workspace_header.setObjectName("WorkspaceHeader")
        header_layout = QHBoxLayout(workspace_header)
        header_layout.setContentsMargins(16, 10, 16, 10)
        title_stack = QVBoxLayout()
        eyebrow = QLabel("PLANT OPERATIONS  /  LIVE MONITORING")
        eyebrow.setObjectName("Eyebrow")
        title = QLabel("Camera overview")
        title.setObjectName("PanelTitle")
        title_stack.addWidget(eyebrow)
        title_stack.addWidget(title)
        header_layout.addLayout(title_stack)
        header_layout.addStretch(1)
        header_status = QVBoxLayout()
        header_status.setSpacing(2)
        self.mode_label = QLabel("MODE: LIVE MONITORING")
        self.mode_label.setObjectName("Eyebrow")
        self.model_status_label = QLabel("Models loading...")
        self.model_status_label.setObjectName("Muted")
        self.model_status_label.setAccessibleName("Detection model capabilities")
        self.model_status_label.setWordWrap(True)
        self.fault_label = QLabel("")
        self.fault_label.setAccessibleName("System fault message")
        self.fault_label.setStyleSheet("color: #EF4444; font-weight: 700;")
        self.fault_label.setWordWrap(True)
        self.fault_label.setVisible(False)
        self.metrics_label = QLabel("Performance: waiting for frames")
        self.metrics_label.setObjectName("Muted")
        header_status.addWidget(self.mode_label)
        header_status.addWidget(self.model_status_label)
        header_status.addWidget(self.metrics_label)
        header_status.addWidget(self.fault_label)
        header_layout.addLayout(header_status)
        root_layout.addWidget(workspace_header)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)

        left_panel = QFrame()
        left_panel.setObjectName("Sidebar")
        left_panel.setMinimumWidth(160)
        left_panel.setAccessibleName("Camera list panel")
        self.left_panel = left_panel
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(12, 14, 12, 12)
        left_layout.setSpacing(9)
        camera_heading = QLabel("CAMERAS")
        camera_heading.setObjectName("Eyebrow")
        left_layout.addWidget(camera_heading)
        self.camera_count_label = QLabel("Registered sources")
        self.camera_count_label.setObjectName("Muted")
        left_layout.addWidget(self.camera_count_label)
        self.camera_list = QListWidget()
        self.camera_list.setAccessibleName("Registered cameras")
        left_layout.addWidget(self.camera_list, 1)
        camera_actions = QHBoxLayout()
        connect_button = QPushButton("Connect")
        connect_button.setToolTip("Connect the selected camera")
        connect_button.setAccessibleName("Connect selected camera")
        connect_button.clicked.connect(self.connect_selected)
        disconnect_button = QPushButton("Disconnect")
        disconnect_button.setToolTip("Disconnect the selected camera")
        disconnect_button.setAccessibleName("Disconnect selected camera")
        disconnect_button.clicked.connect(self.disconnect_selected)
        camera_actions.addWidget(connect_button)
        camera_actions.addWidget(disconnect_button)
        left_layout.addLayout(camera_actions)
        refresh_btn = QPushButton("Refresh camera list")
        refresh_btn.clicked.connect(self.refresh_cameras)
        left_layout.addWidget(refresh_btn)
        splitter.addWidget(left_panel)

        center_panel = QWidget()
        center_panel.setMinimumWidth(360)
        center_layout = QVBoxLayout(center_panel)
        center_layout.setContentsMargins(4, 0, 4, 0)
        center_layout.setSpacing(8)
        grid_heading = QLabel("LIVE FEEDS")
        grid_heading.setObjectName("Eyebrow")
        center_layout.addWidget(grid_heading)
        self.grid_widget = QWidget()
        self.grid_layout = QGridLayout(self.grid_widget)
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setSpacing(8)
        center_layout.addWidget(self.grid_widget, 1)
        self.current_rows, self.current_cols = 2, 2
        self.tiles: list[CameraTile] = []
        self._create_tiles(self.current_rows, self.current_cols)
        splitter.addWidget(center_panel)

        self.alert_panel = AlertPanel()
        self.alert_panel.setMinimumWidth(300)
        self.toast_manager = ToastNotificationManager(self)
        self.toast_manager.view_snapshot_requested.connect(self.alert_panel._open_evidence_dialog)
        self.toast_manager.resolve_requested.connect(lambda a: self.alert_panel._resolve_by_db_id(a.get("db_id")))
        self.alert_panel.focus_camera_requested.connect(self._on_focus_camera)
        self.alert_panel.sound_toggled.connect(self.toast_manager.set_sound_enabled)
        splitter.addWidget(self.alert_panel)
        splitter.setSizes([230, 790, 370])
        root_layout.addWidget(splitter, 1)
        self.setCentralWidget(central)
        self.statusBar().showMessage("Ready")

        self._workers: dict[str, CameraWorker] = {}
        self._camera_tile_map: dict[str, CameraTile] = {}
        self._camera_config_cache: dict[str, dict] = {}
        self._parsed_zone_cache: dict[str, dict | None] = {}  # pre-parsed zone configs
        self._latest_detections: dict[str, list] = {}
        self._last_frame_display: dict[str, float] = {}
        self._last_annotation_display: dict[str, float] = {}

        self._closing = False
        self.metrics = PerformanceMonitor()
        self.alert_worker = AlertProcessingWorker(
            AlertManager(notification_service=NotificationService(), metrics=self.metrics),
            parent=self,
        )
        self.alert_worker.alerts_processed.connect(self._on_alerts_processed)
        self.alert_worker.start()

        # Show live capture / inference / display / alert latency metrics.
        self._metrics_timer = QTimer(self)
        self._metrics_timer.setInterval(2000)
        self._metrics_timer.timeout.connect(self._update_metrics_label)
        self._metrics_timer.start()

        # Retry any queued or failed SMS notifications from earlier sessions.
        try:
            threading.Thread(
                target=NotificationService().retry_pending,
                daemon=True,
                name="SmsNotificationRetry",
            ).start()
        except Exception as e:
            print(f"Notification retry warning: {e}")

        # Model roles are explicit: general detector (person/knife) + fire/smoke.
        model_path = resolve_model_path(base_dir=BASE_DIR, models_dir=MODELS_DIR)
        if not model_path:
            model_path = str(DEFAULT_MODEL_PATH)
        fire_smoke_model_path = resolve_fire_smoke_model_path(
            base_dir=BASE_DIR, models_dir=MODELS_DIR
        )
        if not fire_smoke_model_path and FIRE_SMOKE_MODEL_PATH.is_file():
            fire_smoke_model_path = str(FIRE_SMOKE_MODEL_PATH)

        self.display_frame_interval = 1.0 / max(DEFAULT_DISPLAY_FPS, 1)
        self.inference = InferenceManager(
            model_path=model_path,
            fire_smoke_model_path=fire_smoke_model_path,
            ai_fps=DEFAULT_AI_FPS,
            demo_mode=False,
            source_type="live",
            metrics=self.metrics,
        )
        self.inference.detection_ready.connect(self.on_detections)
        self.inference.status_updated.connect(lambda s: self.statusBar().showMessage(s))
        self.inference.capabilities_updated.connect(self._on_capabilities)
        self.inference.start_manager()

        # Preload unresolved incidents and recent history into alert panel
        try:
            startup_incidents = load_startup_incidents(recent_limit=25, source_type="live")
            for inc in reversed(startup_incidents):
                self.alert_panel.add_alert({
                    "db_id": inc.get("id"),
                    "camera_id": inc.get("camera_id") or "CAM",
                    "camera_name": inc.get("camera_name") or "System",
                    "event_type": inc.get("event_type"),
                    "severity": inc.get("severity"),
                    "confidence": float(inc.get("confidence", 0.0) or 0.0),
                    "zone": inc.get("zone", "Global"),
                    "recommendation": inc.get("recommendation"),
                    "evidence": inc.get("evidence_image_path"),
                    "timestamp": str(inc.get("timestamp", "")),
                    "status": inc.get("status", "Open"),
                })
        except Exception as e:
            print(f"Error preloading incidents: {e}")

        # Clean up any duplicate camera entries from previous sessions
        try:
            removed = cleanup_duplicate_cameras()
            if removed:
                print(f"Cleaned up {removed} duplicate camera entries.")
        except Exception as e:
            print(f"Camera cleanup warning: {e}")

        self.refresh_cameras()
        # Discover cameras in background thread to avoid blocking UI
        self._discovery = CameraDiscoveryWorker()
        self._discovery.cameras_discovered.connect(self._on_cameras_discovered)
        self._discovery.finished_scan.connect(lambda: self.statusBar().showMessage("Camera scan complete"))
        QTimer.singleShot(500, self._discovery.start)

    def add_camera_dialog(self) -> None:
        dlg = CameraDialog(self)
        if dlg.exec() == QDialog.Accepted:
            self.refresh_cameras()

    def refresh_cameras(self) -> None:
        self.camera_list.clear()
        cams = list_cameras()
        self.camera_count_label.setText(f"{len(cams)} registered source{'s' if len(cams) != 1 else ''}")
        for cam in cams:
            camera_id = cam["camera_id"]
            label = cam.get("name") or cam.get("source") or "Unnamed source"
            item = QListWidgetItem(f"{camera_id} — {label}")
            item.setData(Qt.UserRole, camera_id)
            self.camera_list.addItem(item)


    def draw_zone_dialog(self) -> None:
        item = self.camera_list.currentItem()
        if not item:
            QMessageBox.warning(self, "No Selection", "Please select a camera from the list on the left to draw a zone.")
            return
        selected_id = item.data(Qt.UserRole)

        tile = self._camera_tile_map.get(selected_id)
        if not tile or not tile.preview.pixmap() or tile.preview.pixmap().isNull():
            QMessageBox.warning(self, "No Feed", "Please connect the camera and wait for a frame before drawing a zone.")
            return

        from ui.zone_dialog import ZoneDialog
        import json
        from core.camera_db import update_camera

        current_zone = self._parsed_zone_cache.get(selected_id)
        dialog = ZoneDialog(selected_id, tile.preview.pixmap(), current_zone, self)
        if dialog.exec() == QDialog.Accepted:
            if dialog.is_cleared:
                # Remove zone for this camera
                try:
                    update_camera(selected_id, {"zone_config": None})
                    if selected_id in self._camera_config_cache:
                        self._camera_config_cache[selected_id]["zone_config"] = None
                    self._parsed_zone_cache[selected_id] = None
                    if hasattr(self, "inference") and self.inference is not None:
                        with self.inference._frames_lock:
                            self.inference._camera_zones[selected_id] = None
                    QMessageBox.information(self, "Zone Cleared", f"Restricted zone removed for {selected_id}.")
                except Exception as e:
                    QMessageBox.critical(self, "Error", f"Failed to clear zone: {e}")
            else:
                zone_data = dialog.get_zone_data()
                if zone_data:
                    zone_json = json.dumps(zone_data)
                    try:
                        update_camera(selected_id, {"zone_config": zone_json})
                        if selected_id in self._camera_config_cache:
                            self._camera_config_cache[selected_id]["zone_config"] = zone_json
                        # Update pre-parsed zone cache
                        self._parsed_zone_cache[selected_id] = zone_data
                        if hasattr(self, "inference") and self.inference is not None:
                            with self.inference._frames_lock:
                                self.inference._camera_zones[selected_id] = zone_data
                        QMessageBox.information(self, "Success", f"Restricted zone saved for {selected_id} ({zone_data.get('name')})!")
                    except Exception as e:
                        QMessageBox.critical(self, "Error", f"Failed to save zone: {e}")

    def connect_selected(self) -> None:
        item = self.camera_list.currentItem()
        if not item:
            QMessageBox.information(self, "Connect", "Select a camera first.")
            return
        camera_id = item.data(Qt.UserRole)
        cam = get_camera(camera_id)
        if not cam:
            QMessageBox.warning(self, "Connect", "Camera record not found.")
            return

        source = cam.get("source")
        if camera_id in self._workers:
            QMessageBox.information(self, "Connect", "Camera already connected.")
            return

        # Cache camera config to avoid per-frame DB queries
        self._camera_config_cache[camera_id] = cam

        # Pre-parse zone config once at connect time
        zone_json = cam.get("zone_config")
        if zone_json:
            import json
            try:
                self._parsed_zone_cache[camera_id] = json.loads(zone_json)
            except Exception:
                self._parsed_zone_cache[camera_id] = None
        else:
            self._parsed_zone_cache[camera_id] = None

        worker = CameraWorker(camera_id=camera_id, source=source)
        worker.frame_received.connect(self.on_frame)
        worker.status_updated.connect(self.on_status)
        self._workers[camera_id] = worker
        worker.start()
        self.statusBar().showMessage(f"Connecting {camera_id}...")

        # assign a free tile
        free_tile = self._find_free_tile()
        if free_tile:
            self._camera_tile_map[camera_id] = free_tile
            free_tile.set_live_status(False)
            free_tile.set_ai_status(False)
            free_tile.update_info(f"{camera_id}: Connecting")
        # ensure analytics enabled for live inference when connected
        try:
            update_camera(camera_id, {"analytics_enabled": 1})
            self._camera_config_cache[camera_id]["analytics_enabled"] = 1
        except Exception:
            pass

    def on_frame(self, camera_id: str, frame) -> None:
        analytics_enabled = False
        # submit frame for inference if manager running and analytics enabled (cached)
        if hasattr(self, "inference") and self.inference is not None:
            cam = self._camera_config_cache.get(camera_id)
            if cam and cam.get("analytics_enabled", 0):
                analytics_enabled = True
                
                # Use pre-parsed zone config (cached to avoid json.loads per frame)
                zone_config = self._parsed_zone_cache.get(camera_id)
                        
                self.inference.submit_frame(camera_id, frame, zone_config=zone_config)

        if not analytics_enabled:
            now = time.time()
            tile = self._camera_tile_map.get(camera_id)
            if tile:
                last_display = self._last_frame_display.get(camera_id, 0.0)
                if now - last_display >= self.display_frame_interval:
                    self._last_frame_display[camera_id] = now
                    tile.show_frame(frame)
                    metrics = getattr(self, "metrics", None)
                    if metrics is not None:
                        metrics.record_display(camera_id)

    def on_detections(self, camera_id: str, detections: object, annotated_frame: object) -> None:
        if self._closing:
            return
        # Only monitor cameras that are still connected. Tile visibility must not
        # control incident processing.
        if camera_id not in self._workers:
            return
        tile = self._camera_tile_map.get(camera_id)

        # Keep the displayed frame synchronized with the detections.
        if tile is not None and annotated_frame is not None:
            now = time.time()
            last_display = self._last_annotation_display.get(camera_id, 0.0)
            if now - last_display >= self.display_frame_interval:
                self._last_annotation_display[camera_id] = now
                tile.show_frame(annotated_frame)
                metrics = getattr(self, "metrics", None)
                if metrics is not None:
                    metrics.record_display(camera_id)

        if not detections:
            if tile is not None:
                tile.set_ai_status(True)
                tile.update_info(f"{camera_id}: No detections")
            return

        if tile is not None:
            tile.set_ai_status(True)
            labels = [d.get("label") for d in detections[:3]]
            tile.update_info(f"{camera_id}: {', '.join(labels)}")

            # Mark the tile with the highest detected threat severity.
            highest_sev = None
            max_rank = -1
            for detection in detections:
                severity = severity_for_event(detection.get("label", "")).lower()
                rank = SEVERITY_RANK.get(severity, -1)
                if rank > max_rank and rank > 0:
                    max_rank = rank
                    highest_sev = severity

            if highest_sev:
                tile.set_alert_state(True, severity=highest_sev)

        # Evidence writes, database operations, and SMS dispatch run off the UI thread.
        # This runs for every connected camera, including cameras without a visible tile.
        cam = self._camera_config_cache.get(camera_id)
        cam_name = cam.get("name") if cam else camera_id
        self.alert_worker.submit(camera_id, cam_name, detections, annotated_frame)

    def _update_metrics_label(self) -> None:
        metrics = getattr(self, "metrics", None)
        label = getattr(self, "metrics_label", None)
        if metrics is None or label is None:
            return
        try:
            summary = metrics.summary()
        except Exception:
            return
        cameras = summary.get("cameras") or {}
        if not cameras:
            label.setText("Performance: no frames analyzed yet")
            return
        ages = [
            info["frame_age_s"]
            for info in cameras.values()
            if info.get("frame_age_s") is not None
        ]
        max_age = max(ages) if ages else 0.0
        p95_ms = max(info.get("p95_inference_ms", 0.0) for info in cameras.values())
        label.setText(
            f"Inference: {summary.get('inference_fps', 0.0):.1f} FPS | "
            f"P95 inference: {p95_ms:.0f} ms | "
            f"Frame age: {max_age:.1f}s | "
            f"Alert p95: {summary.get('alert_latency_p95_s', 0.0):.2f}s | "
            f"Dropped: {summary.get('dropped_total', 0)}"
        )

    def _on_capabilities(self, info: object) -> None:
        """Persistently show loaded model roles and unavailable detection features."""
        if not isinstance(info, dict):
            return
        import os

        capabilities = info.get("capabilities") or {}
        primary = os.path.basename(str(info.get("primary_model") or "none"))
        fire_smoke = os.path.basename(str(info.get("fire_smoke_model") or "none"))
        missing_text = format_missing_capabilities(capabilities)
        self.model_status_label.setText(
            f"Models: {primary} + {fire_smoke} | {missing_text}"
        )
        if "Unavailable" in missing_text:
            self.model_status_label.setStyleSheet("color: #F59E0B;")
            self.statusBar().showMessage(f"Detection limits: {missing_text}")
        else:
            self.model_status_label.setStyleSheet("")


    def _on_alerts_processed(self, camera_id: str, logged: list, error: object) -> None:
        """Apply worker results to widgets on the GUI thread."""
        if error:
            message = f"Alert processing error ({camera_id}): {error}"
            print(message)
            self._set_fault(message)
        evidence_failures: list[str] = []
        notification_failures: list[str] = []
        for alert in logged or []:
            self.alert_panel.add_alert(alert)
            self.toast_manager.show_alert_toast(alert)
            if alert.get("evidence_error"):
                evidence_failures.append(
                    f"incident #{alert.get('db_id')} {alert.get('event_type')} ({alert.get('evidence_error')})"
                )
            if alert.get("notification_status") == "failed":
                notification_failures.append(
                    f"incident #{alert.get('db_id')} {alert.get('event_type')}"
                )
        if evidence_failures:
            self._set_fault("EVIDENCE STORAGE FAILURE: " + "; ".join(evidence_failures))
        if notification_failures:
            self._set_fault("SMS NOTIFICATION FAILED: " + "; ".join(notification_failures))

    def _set_fault(self, text: str) -> None:
        """Show a persistent fault in the header and status bar."""
        label = getattr(self, "fault_label", None)
        if label is not None:
            label.setText(text)
            label.setVisible(True)
        status_bar = getattr(self, "statusBar", None)
        if callable(status_bar):
            try:
                status_bar().showMessage(text)
            except Exception:
                pass

    def _on_focus_camera(self, camera_id: str) -> None:
        """Highlight and select camera in UI when an operator clicks Focus in the alert panel."""
        for idx in range(self.camera_list.count()):
            item = self.camera_list.item(idx)
            if item.data(Qt.UserRole) == camera_id:
                self.camera_list.setCurrentItem(item)
                break
        tile = self._camera_tile_map.get(camera_id)
        if tile:
            tile.set_alert_state(True, severity="medium", duration_ms=2500)
            self.statusBar().showMessage(f"Focused camera: {camera_id}")

    def on_status(self, camera_id: str, status: str) -> None:
        tile = self._camera_tile_map.get(camera_id)
        if tile:
            tile.update_info(f"{camera_id}: {status}")
            lowered = status.strip().lower()
            offline = (
                lowered in {"disconnected", "stopped", "reconnecting", "no frame"}
                or lowered.startswith("reconnect")
                or lowered.startswith("error")
            )
            if offline:
                tile.set_live_status(False)
                tile.set_ai_status(False)
        self.statusBar().showMessage(f"{camera_id} — {status}")

    def disconnect_selected(self) -> None:
        item = self.camera_list.currentItem()
        if not item:
            QMessageBox.information(self, "Disconnect", "Select a camera first.")
            return
        camera_id = item.data(Qt.UserRole)
        worker = self._workers.get(camera_id)
        if not worker:
            QMessageBox.information(self, "Disconnect", "Camera is not connected.")
            return
        try:
            worker.stop()
            # wait briefly for thread to finish
            worker.wait(3000)
        except Exception:
            pass
        # only remove mapping if thread is not running
        try:
            if not worker.isRunning():
                if camera_id in self._workers:
                    del self._workers[camera_id]
            else:
                QMessageBox.warning(self, "Disconnect", "Failed to stop thread cleanly; try again.")
                return
        except Exception:
            pass
        tile = self._camera_tile_map.pop(camera_id, None)
        if tile:
            tile.preview.clear()
            tile.set_live_status(False)
            tile.set_ai_status(False)
            tile.update_info(f"{camera_id}: Disconnected")
        self._release_inference_camera(camera_id)

    def _release_inference_camera(self, camera_id: str) -> None:
        inference = getattr(self, "inference", None)
        if inference is not None and hasattr(inference, "release_camera"):
            try:
                inference.release_camera(camera_id)
            except Exception:
                pass

    def connect_all(self) -> None:
        cams = list_cameras()
        for cam in cams:
            camera_id = cam["camera_id"]
            # select item in list
            for idx in range(self.camera_list.count()):
                item = self.camera_list.item(idx)
                if item.data(Qt.UserRole) == camera_id:
                    self.camera_list.setCurrentItem(item)
                    self.connect_selected()
                    break

    def disconnect_all(self) -> None:
        """Stop all camera workers together with one shared deadline."""
        workers = list(self._workers.items())
        # Request every stop first so all workers end at the same time.
        for _camera_id, worker in workers:
            try:
                if hasattr(worker, "request_stop"):
                    worker.request_stop()
                else:
                    worker.stop()
            except Exception:
                pass

        deadline = time.monotonic() + 5.0
        for camera_id, worker in workers:
            finished = True
            try:
                if worker.isRunning():
                    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                    worker.wait(remaining_ms)
                    finished = not worker.isRunning()
            except Exception:
                finished = False
            if finished and camera_id in self._workers:
                try:
                    del self._workers[camera_id]
                except Exception:
                    pass
            elif not finished:
                self._set_fault(f"Camera {camera_id} did not stop before the shutdown timeout")
            tile = self._camera_tile_map.pop(camera_id, None)
            if tile:
                tile.preview.clear()
                tile.set_live_status(False)
                tile.set_ai_status(False)
                tile.update_info(f"{camera_id}: Disconnected")
            self._release_inference_camera(camera_id)
        self._camera_tile_map = {}

    def on_layout_changed(self, index: int) -> None:
        mapping = {0: (1, 1), 1: (2, 2), 2: (3, 3), 3: (4, 4)}
        rows, cols = mapping.get(index, (2, 2))
        self._create_tiles(rows, cols)

    def _set_sidebar_visible(self, visible: bool) -> None:
        panel = getattr(self, "left_panel", None)
        if panel is not None:
            panel.setVisible(bool(visible))

    def _create_tiles(self, rows: int, cols: int) -> None:
        # remove existing widgets
        for i in reversed(range(self.grid_layout.count())):
            w = self.grid_layout.itemAt(i).widget()
            if w:
                self.grid_layout.removeWidget(w)
                w.setParent(None)
        # Preserve every connected camera, even when the grid is too small to show it.
        # Hidden cameras stay monitored; only their display tile is dropped.
        assigned_camera_ids = self._ordered_connected_camera_ids()
        self.tiles = []
        self._camera_tile_map = {}
        self.current_rows, self.current_cols = rows, cols
        for r in range(rows):
            for c in range(cols):
                tile = CameraTile()
                tile.double_clicked.connect(lambda t=tile: self._toggle_maximise(t))
                self.grid_layout.addWidget(tile, r, c)
                self.tiles.append(tile)
        # reassign visible cameras to tiles in stable order
        for idx, cam_id in enumerate(assigned_camera_ids):
            if idx < len(self.tiles):
                self._camera_tile_map[cam_id] = self.tiles[idx]
                self.tiles[idx].update_info(f"{cam_id}: Restored")
        hidden_count = max(0, len(assigned_camera_ids) - len(self.tiles))
        if hidden_count:
            self.statusBar().showMessage(
                f"{hidden_count} connected camera(s) continue monitoring in the background"
            )

    def _ordered_connected_camera_ids(self) -> list[str]:
        """Return all connected camera IDs in stable order, including hidden ones."""
        workers = getattr(self, "_workers", {}) or {}
        tile_map = getattr(self, "_camera_tile_map", {}) or {}
        ordered = [cid for cid in tile_map if cid in workers]
        for cid in workers:
            if cid not in ordered:
                ordered.append(cid)
        return ordered

    def _find_free_tile(self) -> CameraTile | None:
        assigned = set(self._camera_tile_map.values())
        for t in self.tiles:
            if t not in assigned:
                return t
        return None

    def _toggle_maximise(self, tile: CameraTile) -> None:
        # simple maximise: if tile is full size, restore; otherwise show only that tile
        if tile.maximumHeight() > 0 and tile.maximumHeight() > 300:
            # already maximised? restore grid
            self.on_layout_changed(self.layout_combo.currentIndex())
            return
        # clear grid and show single tile
        for i in reversed(range(self.grid_layout.count())):
            w = self.grid_layout.itemAt(i).widget()
            if w:
                self.grid_layout.removeWidget(w)
                w.setParent(None)
        self.grid_layout.addWidget(tile, 0, 0)
        tile.setMaximumHeight(9999)

    def remove_selected_camera(self) -> None:
        item = self.camera_list.currentItem()
        if not item:
            QMessageBox.information(self, "Remove", "Select a camera first.")
            return
        camera_id = item.data(Qt.UserRole)
        # stop worker if running
        worker = self._workers.get(camera_id)
        if worker:
            try:
                worker.stop()
            except Exception:
                pass
            try:
                if camera_id in self._workers:
                    del self._workers[camera_id]
            except Exception:
                pass
        # remove DB record
        try:
            delete_camera(camera_id)
        except Exception as exc:
            QMessageBox.warning(self, "Remove", f"Failed to remove camera: {exc}")
            return
        # remove mapping, cache, and refresh UI
        self._camera_config_cache.pop(camera_id, None)
        self._release_inference_camera(camera_id)
        tile = self._camera_tile_map.pop(camera_id, None)
        if tile:
            tile.preview.clear()
            tile.update_info(f"{camera_id}: Removed")
        self.refresh_cameras()

    def focus_selected(self) -> None:
        item = self.camera_list.currentItem()
        if not item:
            QMessageBox.information(self, "Focus", "Select a camera first.")
            return
        camera_id = item.data(Qt.UserRole)
        tile = self._camera_tile_map.get(camera_id)
        if not tile:
            QMessageBox.information(self, "Focus", "Camera is not connected or not in the grid.")
            return
        self._toggle_maximise(tile)

    def _on_cameras_discovered(self, indices: list) -> None:
        """Batch handler – receives *all* discovered USB indices at once.

        Steps:
        1. Build a source-keyed lookup of existing USB cameras in the DB.
        2. Prune DB entries whose USB source was NOT found during this scan
           (i.e. the device was disconnected).
        3. Register any newly discovered indices that are not yet in the DB.
        4. Refresh the UI list and auto-connect every discovered camera.
        """
        discovered_sources = {str(i) for i in indices}
        existing = list_cameras()

        # Map existing USB cameras by their source string for fast lookup
        usb_by_source: dict[str, dict] = {}
        for cam in existing:
            if cam.get("source_type") == "USB":
                usb_by_source[str(cam.get("source"))] = cam

        # --- Prune stale USB entries whose source index is gone ---
        for src, cam in usb_by_source.items():
            if src not in discovered_sources:
                cam_id = cam["camera_id"]
                # Disconnect worker if still running
                worker = self._workers.get(cam_id)
                if worker:
                    try:
                        worker.stop()
                    except Exception:
                        pass
                    self._workers.pop(cam_id, None)
                tile = self._camera_tile_map.pop(cam_id, None)
                if tile:
                    tile.preview.clear()
                    tile.set_live_status(False)
                    tile.set_ai_status(False)
                    tile.update_info("")
                self._camera_config_cache.pop(cam_id, None)
                self._parsed_zone_cache.pop(cam_id, None)
                self._release_inference_camera(cam_id)
                try:
                    delete_camera(cam_id)
                except Exception:
                    pass

        # --- Register new cameras ---
        changed = False
        camera_ids_to_connect: list[str] = []
        for idx in indices:
            src_str = str(idx)
            if src_str in usb_by_source:
                # Already in DB – just queue for connection
                camera_ids_to_connect.append(usb_by_source[src_str]["camera_id"])
                continue

            camera_id = f"CAM-USB-{idx}"
            # Guard against camera_id collision (different source, same name pattern)
            if any(c.get("camera_id") == camera_id for c in existing):
                camera_id = f"CAM-USB-{idx}-{int(time.time()) % 10000}"

            cam_data = {
                "camera_id": camera_id,
                "name": f"USB Camera {idx}",
                "location": "",
                "source_type": "USB",
                "source": src_str,
                "username": None,
                "enabled": True,
                "analytics_enabled": True,
                "recording_enabled": False,
                "expected_resolution": None,
                "expected_fps": None,
            }
            try:
                add_camera(cam_data)
                camera_ids_to_connect.append(camera_id)
                changed = True
            except Exception as e:
                print(f"Failed to register camera idx {idx}: {e}")

        if changed:
            self.refresh_cameras()

        # --- Auto-connect all discovered cameras ---
        for cam_id in camera_ids_to_connect:
            if cam_id in self._workers:
                continue  # already connected
            for i in range(self.camera_list.count()):
                item = self.camera_list.item(i)
                if item.data(Qt.UserRole) == cam_id:
                    self.camera_list.setCurrentItem(item)
                    self.connect_selected()
                    break

    def closeEvent(self, event) -> None:
        # Ignore late queued inference results while shutting down.
        self._closing = True
        # Disconnect all cameras first, then stop inference and alert workers.
        try:
            self.disconnect_all()
        except Exception:
            pass

        try:
            if hasattr(self, "inference") and self.inference is not None:
                self.inference.stop_manager()
        except Exception:
            pass

        try:
            if hasattr(self, "alert_worker") and self.alert_worker is not None:
                self.alert_worker.stop()
        except Exception:
            pass

        super().closeEvent(event)
