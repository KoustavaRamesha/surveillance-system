"""Benchmark sequential multi-camera inference like the desktop InferenceManager.

The desktop manager analyzes cameras one after another in a single loop, with
one model instance per connected camera. This tool simulates 1, 4, 9 and 16
connected cameras using synthetic frames and reports per-cycle time, per-camera
FPS, GPU memory and 95th percentile frame latency.

Example:
    python tools/benchmark_multi_camera.py --model yolo11m.pt --cameras 1,4,9,16
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import numpy as np
import torch

from config import DEFAULT_CONFIDENCE, DEFAULT_IMG_SIZE, TRACKER_CONFIG
from detector import load_model, track_frame


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark sequential multi-camera tracking inference.")
    parser.add_argument("--model", required=True, type=Path, help="Existing .pt checkpoint")
    parser.add_argument("--cameras", default="1,4,9,16", help="Comma-separated camera counts")
    parser.add_argument("--frames-per-camera", type=int, default=3, help="Measured frames per camera")
    parser.add_argument("--warmup", type=int, default=1, help="Warm-up frames per camera")
    parser.add_argument("--imgsz", type=int, default=DEFAULT_IMG_SIZE)
    parser.add_argument("--confidence", type=float, default=DEFAULT_CONFIDENCE)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    return parser.parse_args()


def _sync_cuda() -> None:
    if torch.cuda.is_available():
        torch.cuda.synchronize()


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]


def _make_frame(width: int, height: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, size=(height, width, 3), dtype=np.uint8)


def benchmark(camera_count: int, args) -> dict:
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.reset_peak_memory_stats()
    frame = _make_frame(args.width, args.height, seed=7)
    models = [load_model(args.model) for _ in range(camera_count)]
    _sync_cuda()
    baseline_memory = (
        torch.cuda.memory_allocated() / (1024 * 1024) if torch.cuda.is_available() else 0.0
    )

    # Warm-up
    for model in models:
        for _ in range(args.warmup):
            track_frame(
                model, frame, args.confidence, imgsz=args.imgsz, tracker=TRACKER_CONFIG
            )
    _sync_cuda()

    latencies_ms: list[float] = []
    cycle_times: list[float] = []
    for _ in range(args.frames_per_camera):
        cycle_started = time.perf_counter()
        for model in models:
            _sync_cuda()
            started = time.perf_counter()
            track_frame(
                model, frame, args.confidence, imgsz=args.imgsz, tracker=TRACKER_CONFIG
            )
            _sync_cuda()
            latencies_ms.append((time.perf_counter() - started) * 1000.0)
        cycle_times.append(time.perf_counter() - cycle_started)

    mean_cycle = sum(cycle_times) / len(cycle_times)
    peak_memory = (
        torch.cuda.max_memory_allocated() / (1024 * 1024) if torch.cuda.is_available() else 0.0
    )
    result = {
        "cameras": camera_count,
        "frames": len(latencies_ms),
        "mean_frame_ms": sum(latencies_ms) / len(latencies_ms),
        "p95_frame_ms": _p95(latencies_ms),
        "mean_cycle_s": mean_cycle,
        "per_camera_fps": camera_count / mean_cycle if mean_cycle > 0 else 0.0,
        "gpu_model_memory_mb": baseline_memory,
        "gpu_peak_memory_mb": peak_memory,
    }
    del models
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    return result


def main() -> int:
    args = parse_args()
    if not args.model.is_file():
        raise SystemExit(f"Model checkpoint does not exist: {args.model}")
    camera_counts = [int(part) for part in args.cameras.split(",") if part.strip()]
    if not camera_counts or any(count <= 0 for count in camera_counts):
        raise SystemExit("--cameras must list positive integers, e.g. 1,4,9,16")
    device = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"

    print(f"Model: {args.model.resolve()}")
    print(f"Device: {device}; image size: {args.imgsz}; frames per camera: {args.frames_per_camera}")
    print("Mode: sequential camera processing with one model instance per camera")
    print(
        f"{'Cameras':>8} | {'Frame mean ms':>13} | {'Frame p95 ms':>12} | "
        f"{'Cycle s':>8} | {'Per-camera FPS':>14} | {'GPU peak MB':>11}"
    )
    for count in camera_counts:
        result = benchmark(count, args)
        print(
            f"{result['cameras']:>8} | {result['mean_frame_ms']:>13.2f} | "
            f"{result['p95_frame_ms']:>12.2f} | {result['mean_cycle_s']:>8.3f} | "
            f"{result['per_camera_fps']:>14.2f} | {result['gpu_peak_memory_mb']:>11.1f}"
        )
    print("Timing covers YOLO tracking only, excluding capture, drawing and network I/O.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
