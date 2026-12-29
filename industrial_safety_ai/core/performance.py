"""Thread-safe runtime performance metrics.

Separates the measurements that are often confused:
- capture FPS: frames received from cameras
- inference FPS: frames analyzed by the AI pipeline
- display FPS: frames drawn on the dashboard
- frame age: time since the last analyzed frame was captured
- alert latency: time from capture to incident logging
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from typing import Any

DEFAULT_WINDOW_SECONDS = 5.0
DEFAULT_MAX_SAMPLES = 500


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(0.95 * len(ordered)))
    return ordered[index]


class PerformanceMonitor:
    def __init__(
        self,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        max_samples: int = DEFAULT_MAX_SAMPLES,
        clock=time.monotonic,
    ) -> None:
        self.window_seconds = float(window_seconds)
        self.max_samples = int(max_samples)
        self._clock = clock
        self._lock = threading.Lock()
        self._started_at = clock()

        self._submitted_times: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=2000))
        self._processed_times: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=2000))
        self._displayed_times: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=2000))
        self._submitted_total: dict[str, int] = defaultdict(int)
        self._processed_total: dict[str, int] = defaultdict(int)
        self._dropped_total: dict[str, int] = defaultdict(int)
        self._last_submitted_at: dict[str, float] = {}
        self._inference_ms: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=max_samples)
        )
        self._alert_latency_s: deque[float] = deque(maxlen=max_samples)
        self._alert_latency_by_camera: dict[str, deque[float]] = defaultdict(
            lambda: deque(maxlen=max_samples)
        )
        self._last_processed_at: dict[str, float] = {}

    def record_frame_submitted(self, camera_id: str) -> None:
        now = self._clock()
        with self._lock:
            self._submitted_times[camera_id].append(now)
            self._submitted_total[camera_id] += 1
            self._last_submitted_at[camera_id] = now

    def reset_camera(self, camera_id: str) -> None:
        """Drop all session metrics for one camera (used on connect and disconnect)."""
        with self._lock:
            self._submitted_times.pop(camera_id, None)
            self._processed_times.pop(camera_id, None)
            self._displayed_times.pop(camera_id, None)
            self._submitted_total.pop(camera_id, None)
            self._processed_total.pop(camera_id, None)
            self._dropped_total.pop(camera_id, None)
            self._inference_ms.pop(camera_id, None)
            self._alert_latency_by_camera.pop(camera_id, None)
            self._last_processed_at.pop(camera_id, None)
            self._last_submitted_at.pop(camera_id, None)

    def record_frame_dropped(self, camera_id: str, count: int = 1) -> None:
        with self._lock:
            self._dropped_total[camera_id] += max(0, int(count))

    def record_inference(
        self,
        camera_id: str,
        duration_s: float,
        frame_age_s: float | None = None,
    ) -> None:
        now = self._clock()
        with self._lock:
            self._processed_times[camera_id].append(now)
            self._processed_total[camera_id] += 1
            self._inference_ms[camera_id].append(max(0.0, duration_s) * 1000.0)
            self._last_processed_at[camera_id] = now

    def record_display(self, camera_id: str) -> None:
        now = self._clock()
        with self._lock:
            self._displayed_times[camera_id].append(now)

    def record_alert(self, camera_id: str, latency_s: float) -> None:
        latency = max(0.0, float(latency_s))
        with self._lock:
            self._alert_latency_s.append(latency)
            self._alert_latency_by_camera[camera_id].append(latency)

    def _rate(self, times: deque[float], now: float, elapsed_total: float) -> float:
        cutoff = now - self.window_seconds
        while times and times[0] < cutoff:
            times.popleft()
        span = min(self.window_seconds, max(1e-6, elapsed_total))
        return len(times) / span

    def summary(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            elapsed_total = max(1e-6, now - self._started_at)
            camera_ids = (
                set(self._submitted_times)
                | set(self._processed_times)
                | set(self._displayed_times)
                | set(self._processed_total)
            )
            cameras: dict[str, dict[str, Any]] = {}
            inference_total = 0.0
            for camera_id in sorted(camera_ids):
                inference_fps = self._rate(
                    self._processed_times[camera_id], now, elapsed_total
                )
                inference_total += inference_fps
                samples = list(self._inference_ms[camera_id])
                last_processed = self._last_processed_at.get(camera_id)
                last_submitted = self._last_submitted_at.get(camera_id)
                cameras[camera_id] = {
                    "submitted": self._submitted_total[camera_id],
                    "dropped": self._dropped_total[camera_id],
                    "processed": self._processed_total[camera_id],
                    "capture_fps": round(
                        self._rate(self._submitted_times[camera_id], now, elapsed_total), 2
                    ),
                    "inference_fps": round(inference_fps, 2),
                    "display_fps": round(
                        self._rate(self._displayed_times[camera_id], now, elapsed_total), 2
                    ),
                    "mean_inference_ms": round(sum(samples) / len(samples), 2)
                    if samples
                    else 0.0,
                    "p95_inference_ms": round(_p95(samples), 2),
                    "frame_age_s": round(max(0.0, now - last_processed), 2)
                    if last_processed is not None
                    else None,
                    "capture_age_s": round(max(0.0, now - last_submitted), 2)
                    if last_submitted is not None
                    else None,
                    "alert_latency_p95_s": round(
                        _p95(list(self._alert_latency_by_camera[camera_id])), 3
                    ),
                }
            alert_samples = list(self._alert_latency_s)
            return {
                "elapsed_s": round(elapsed_total, 2),
                "inference_fps": round(inference_total, 2),
                "dropped_total": sum(self._dropped_total.values()),
                "alert_latency_p95_s": round(_p95(alert_samples), 3),
                "alert_latency_samples": len(alert_samples),
                "cameras": cameras,
            }
