from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import cv2
import torch

from config import DEFAULT_CONFIDENCE, DEFAULT_IMG_SIZE, TRACKER_CONFIG
from detector import load_model, track_frame


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark the desktop YOLO tracking path on a local video."
    )
    parser.add_argument("--model", required=True, type=Path, help="Existing .pt checkpoint (no automatic downloads)")
    parser.add_argument("--video", required=True, type=Path, help="Representative local video")
    parser.add_argument("--imgsz", type=int, default=DEFAULT_IMG_SIZE, help="Inference image size")
    parser.add_argument("--frames", type=int, default=300, help="Maximum measured frames")
    parser.add_argument("--warmup", type=int, default=10, help="Warm-up frames excluded from measurements")
    parser.add_argument("--confidence", type=float, default=DEFAULT_CONFIDENCE)
    return parser.parse_args()


def _sync_cuda() -> None:
    if torch.cuda.is_available():
        torch.cuda.synchronize()


def main() -> int:
    args = parse_args()
    if not args.model.is_file():
        raise SystemExit(f"Model checkpoint does not exist: {args.model}")
    if not args.video.is_file():
        raise SystemExit(f"Video file does not exist: {args.video}")
    if args.imgsz <= 0 or args.frames <= 0 or args.warmup < 0:
        raise SystemExit("--imgsz and --frames must be positive; --warmup cannot be negative")

    capture = cv2.VideoCapture(str(args.video))
    if not capture.isOpened():
        capture.release()
        raise SystemExit(f"Could not open video: {args.video}")

    try:
        model = load_model(args.model)
        latencies_ms: list[float] = []
        measured_wall_start: float | None = None
        measured_wall_end: float | None = None
        decoded = 0

        while len(latencies_ms) < args.frames:
            ok, frame = capture.read()
            if not ok or frame is None:
                break
            decoded += 1

            if decoded <= args.warmup:
                track_frame(model, frame, args.confidence, imgsz=args.imgsz, tracker=TRACKER_CONFIG)
                _sync_cuda()
                continue

            _sync_cuda()
            started = time.perf_counter()
            track_frame(model, frame, args.confidence, imgsz=args.imgsz, tracker=TRACKER_CONFIG)
            _sync_cuda()
            finished = time.perf_counter()
            if measured_wall_start is None:
                measured_wall_start = started
            measured_wall_end = finished
            latencies_ms.append((finished - started) * 1000.0)

        if not latencies_ms or measured_wall_start is None or measured_wall_end is None:
            raise SystemExit(
                "Video ended before any measured frames; use a longer video or lower --warmup."
            )

        sorted_latencies = sorted(latencies_ms)
        p95_index = min(len(sorted_latencies) - 1, int(0.95 * len(sorted_latencies)))
        avg_latency = sum(latencies_ms) / len(latencies_ms)
        inference_fps = 1000.0 / avg_latency
        device_name = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"

        print(f"Model: {args.model.resolve()}")
        print(f"Video: {args.video.resolve()}")
        print(f"Device: {device_name}")
        print(f"Image size: {args.imgsz}; measured frames: {len(latencies_ms)}")
        print(f"Mean inference latency: {avg_latency:.2f} ms")
        print(f"P95 inference latency: {sorted_latencies[p95_index]:.2f} ms")
        print(f"Inference throughput (mean latency): {inference_fps:.2f} FPS")
        if len(latencies_ms) < args.frames:
            print(f"Note: video ended; measured {len(latencies_ms)} of requested {args.frames} frames.")
        print("Timing covers the application's YOLO tracking call, excluding video decode and UI rendering.")
        return 0
    finally:
        capture.release()


if __name__ == "__main__":
    raise SystemExit(main())
