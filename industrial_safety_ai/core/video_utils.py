"""Video capture and temporary upload cleanup helpers."""

from __future__ import annotations

import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import cv2

from config import TEMP_DIR

DEFAULT_TEMP_MAX_AGE_SECONDS = 24 * 60 * 60


@contextmanager
def open_video_capture(video_path: Path | str) -> Iterator[Any]:
    """Open a video capture and always release it, including on errors."""
    capture = cv2.VideoCapture(str(video_path))
    try:
        if not capture.isOpened():
            raise RuntimeError("Unable to open the selected video file.")
        yield capture
    finally:
        try:
            capture.release()
        except Exception:
            pass


def cleanup_temp_uploads(
    directory: Path = TEMP_DIR,
    max_age_seconds: float = DEFAULT_TEMP_MAX_AGE_SECONDS,
    now: float | None = None,
) -> dict[str, list[Any]]:
    """Delete abandoned temporary uploads older than ``max_age_seconds``.

    Returns removed paths and failed deletions so failures are reported instead
    of being silently ignored.
    """
    removed: list[str] = []
    failed: list[tuple[str, str]] = []
    directory = Path(directory)
    if not directory.exists():
        return {"removed": removed, "failed": failed}

    current = time.time() if now is None else now
    for path in directory.iterdir():
        try:
            if not path.is_file():
                continue
            if current - path.stat().st_mtime < max_age_seconds:
                continue
            path.unlink()
            removed.append(str(path))
        except OSError as exc:
            failed.append((str(path), str(exc)))
    return {"removed": removed, "failed": failed}
