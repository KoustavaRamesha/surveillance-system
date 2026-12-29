from __future__ import annotations

import time
from pathlib import Path

from core import video_utils
from core.video_utils import cleanup_temp_uploads, open_video_capture


class _FakeCapture:
    def __init__(self, opened: bool = True) -> None:
        self.opened = opened
        self.released = False

    def isOpened(self) -> bool:
        return self.opened

    def release(self) -> None:
        self.released = True


def test_video_capture_is_released_on_success(monkeypatch) -> None:
    capture = _FakeCapture()
    monkeypatch.setattr(video_utils.cv2, "VideoCapture", lambda _path: capture)

    with open_video_capture("video.mp4") as opened:
        assert opened is capture

    assert capture.released is True


def test_video_capture_is_released_when_processing_raises(monkeypatch) -> None:
    capture = _FakeCapture()
    monkeypatch.setattr(video_utils.cv2, "VideoCapture", lambda _path: capture)

    try:
        with open_video_capture("video.mp4"):
            raise RuntimeError("inference failed mid-video")
    except RuntimeError:
        pass

    assert capture.released is True


def test_video_capture_is_released_when_open_fails(monkeypatch) -> None:
    capture = _FakeCapture(opened=False)
    monkeypatch.setattr(video_utils.cv2, "VideoCapture", lambda _path: capture)

    try:
        with open_video_capture("missing.mp4"):
            raise AssertionError("unopened capture must not be yielded")
    except RuntimeError as exc:
        assert "Unable to open" in str(exc)

    assert capture.released is True


def test_cleanup_temp_uploads_removes_only_old_files(tmp_path: Path) -> None:
    old_file = tmp_path / "old.mp4"
    fresh_file = tmp_path / "fresh.mp4"
    old_file.write_bytes(b"old")
    fresh_file.write_bytes(b"fresh")
    now = time.time()
    old_time = now - 48 * 3600
    old_file.touch()
    import os

    os.utime(old_file, (old_time, old_time))
    fresh_file.touch()

    result = cleanup_temp_uploads(directory=tmp_path, max_age_seconds=24 * 3600, now=now)

    assert result["removed"] == [str(old_file)]
    assert result["failed"] == []
    assert not old_file.exists()
    assert fresh_file.exists()


def test_cleanup_temp_uploads_reports_failed_deletions(tmp_path: Path, monkeypatch) -> None:
    old_file = tmp_path / "locked.mp4"
    old_file.write_bytes(b"old")
    now = time.time()
    old_time = now - 48 * 3600
    import os

    os.utime(old_file, (old_time, old_time))

    def failing_unlink(self):
        raise PermissionError("file is in use")

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    result = cleanup_temp_uploads(directory=tmp_path, max_age_seconds=24 * 3600, now=now)

    assert result["removed"] == []
    assert len(result["failed"]) == 1
    assert "in use" in result["failed"][0][1]


def test_cleanup_handles_missing_directory(tmp_path: Path) -> None:
    result = cleanup_temp_uploads(directory=tmp_path / "missing")

    assert result == {"removed": [], "failed": []}
