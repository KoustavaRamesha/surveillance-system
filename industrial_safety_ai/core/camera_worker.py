from __future__ import annotations

import time
from pathlib import Path
import cv2
from typing import Any

from PySide6.QtCore import QThread, Signal

from config import DEFAULT_DISPLAY_FPS

VIDEO_EXTENSIONS = {
    ".avi", ".mp4", ".mov", ".mkv", ".webm", ".m4v", ".wmv", ".flv", ".mpg", ".mpeg", ".ts",
}


def is_replay_source(source: Any) -> bool:
    """Return True when ``source`` points to a recorded video file."""
    if not isinstance(source, str):
        return False
    text = source.strip()
    if not text or text.isdigit():
        return False
    if "://" in text:
        return False
    try:
        if Path(text).is_file():
            return True
    except (OSError, ValueError):
        return False
    return Path(text).suffix.lower() in VIDEO_EXTENSIONS


class CameraWorker(QThread):
    """Camera capture worker with automatic reconnection/backoff.

    Signals:
        frame_received(camera_id: str, frame: Any)
        status_updated(camera_id: str, status: str)

    Recorded video files play at their native speed and end with the
    ``Finished`` status. Live sources (USB index, RTSP, HTTP) retry with backoff.
    """

    frame_received = Signal(str, object)
    status_updated = Signal(str, str)

    def __init__(
        self,
        camera_id: str,
        source: str | int,
        name: str | None = None,
        reconnect_initial: float = 2.0,
        reconnect_max: float = 30.0,
        display_fps: int = DEFAULT_DISPLAY_FPS,
        parent=None,
    ):
        super().__init__(parent)
        self.camera_id = camera_id
        self.source = source
        self.name = name or camera_id
        try:
            # name the thread for easier debugging
            self.setObjectName(str(self.camera_id))
        except Exception:
            pass
        self._running = False
        self.reconnect_initial = reconnect_initial
        self.reconnect_max = reconnect_max
        self.display_fps = max(1, display_fps)
        self._last_emit_time = 0.0
        self._replay = is_replay_source(source)

    def _open_capture(self):
        """Open a video capture handle.

        For numeric sources (USB camera indices), uses the default backend
        which works reliably on OpenCV 5.x.  For string URIs (RTSP, HTTP),
        passes the string directly.
        """
        try:
            if isinstance(self.source, str) and self.source.isdigit():
                idx = int(self.source)
            elif isinstance(self.source, int):
                idx = int(self.source)
            else:
                # assume string URI (RTSP, HTTP, file path, etc.)
                return cv2.VideoCapture(self.source)

            # OpenCV 5.x: explicit DSHOW/MSMF backends no longer support
            # index-based capture. Plain VideoCapture(idx) works correctly.
            cap = cv2.VideoCapture(idx)
            if cap is not None and cap.isOpened():
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                return cap
            try:
                cap.release()
            except Exception:
                pass
            return None
        except Exception:
            return cv2.VideoCapture(self.source)

    def _wait_interruptible(self, seconds: float) -> bool:
        """Sleep in short steps so stop requests end reconnect waits quickly.

        Returns False when the worker was asked to stop during the wait.
        """
        if seconds <= 0:
            return self._running and not self.isInterruptionRequested()
        deadline = time.monotonic() + seconds
        while self._running and not self.isInterruptionRequested():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.1, remaining))
        return False

    def _run_replay(self) -> None:
        """Play a recorded video file once, paced by its own timestamps."""
        self._running = True
        terminal = "Stopped"
        cap = None
        try:
            self.status_updated.emit(self.camera_id, "Connecting")
            cap = self._open_capture()
            if not cap or not cap.isOpened():
                terminal = "Error: cannot open video file"
                return

            self.status_updated.emit(self.camera_id, "Online")
            try:
                fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            except Exception:
                fps = 0.0
            if not (0.5 <= fps <= 240.0):
                fps = 15.0
            frame_interval = 1.0 / fps
            min_emit_interval = 1.0 / self.display_fps
            start_wall = time.monotonic()
            frame_index = 0

            while self._running and not self.isInterruptionRequested():
                ret, frame = cap.read()
                if not ret or frame is None:
                    terminal = "Finished"
                    break

                # Media timestamps give the true playback position; fall back to FPS.
                try:
                    pos_ms = float(cap.get(cv2.CAP_PROP_POS_MSEC) or 0.0)
                except Exception:
                    pos_ms = 0.0
                expected = frame_index * frame_interval
                if pos_ms <= 0.0 or pos_ms > 86_400_000.0:
                    target = expected
                else:
                    target = pos_ms / 1000.0
                    if target < expected - 0.5:
                        target = expected
                frame_index += 1

                wait = start_wall + target - time.monotonic()
                if wait > 0 and not self._wait_interruptible(min(wait, 30.0)):
                    break
                if not self._running or self.isInterruptionRequested():
                    break

                now = time.time()
                if now - self._last_emit_time >= min_emit_interval:
                    self._last_emit_time = now
                    self.frame_received.emit(self.camera_id, frame)
        except Exception as exc:
            terminal = f"Error: {exc}"
        finally:
            try:
                if cap is not None and cap.isOpened():
                    cap.release()
            except Exception:
                pass
            self.status_updated.emit(self.camera_id, terminal)

    def run(self) -> None:
        if self._replay:
            self._run_replay()
            return
        self._running = True
        backoff = self.reconnect_initial
        cap = None
        try:
            while self._running and not self.isInterruptionRequested():
                self.status_updated.emit(self.camera_id, "Connecting")
                cap = self._open_capture()
                if not cap or not cap.isOpened():
                    self.status_updated.emit(self.camera_id, f"Reconnect in {backoff:.0f}s")
                    if not self._wait_interruptible(backoff):
                        break
                    backoff = min(self.reconnect_max, backoff * 2)
                    continue

                # reset backoff after successful open
                backoff = self.reconnect_initial
                self.status_updated.emit(self.camera_id, "Online")

                consecutive_failures = 0
                min_emit_interval = 1.0 / self.display_fps
                while self._running and cap.isOpened() and not self.isInterruptionRequested():
                    ret, frame = cap.read()
                    if not ret or frame is None:
                        consecutive_failures += 1
                        self.status_updated.emit(self.camera_id, "No Frame")
                        if not self._wait_interruptible(0.5):
                            break
                        if consecutive_failures >= 5:
                            # treat as lost connection
                            self.status_updated.emit(self.camera_id, "Reconnecting")
                            break
                        continue

                    consecutive_failures = 0
                    now = time.time()
                    if now - self._last_emit_time >= min_emit_interval:
                        self._last_emit_time = now
                        self.frame_received.emit(self.camera_id, frame)
                        
                    # Yield slightly to avoid blocking other threads entirely if reading is instant
                    time.sleep(0.001)

                # release capture and try reconnecting
                try:
                    if cap is not None and cap.isOpened():
                        cap.release()
                except Exception:
                    pass
                self.status_updated.emit(self.camera_id, "Disconnected")
                if not self._wait_interruptible(backoff):
                    break
                backoff = min(self.reconnect_max, backoff * 2)

        except Exception as exc:
            import traceback

            self.status_updated.emit(self.camera_id, f"Error: {exc}")
            traceback.print_exc()
        finally:
            try:
                if cap is not None and cap.isOpened():
                    cap.release()
            except Exception:
                pass
            self.status_updated.emit(self.camera_id, "Stopped")

    def request_stop(self) -> None:
        """Ask the worker to stop without waiting for it to finish."""
        self._running = False
        try:
            self.requestInterruption()
        except Exception:
            pass

    def stop(self) -> None:
        # Request cooperative stop and allow interruption
        self.request_stop()
        try:
            if self.isRunning():
                self.wait(3000)
        except Exception:
            pass
