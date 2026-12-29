import numpy as np

from detector import track_frame


class EmptyTrackingModel:
    names = {}

    def __init__(self) -> None:
        self.kwargs = None

    def track(self, frame, **kwargs):
        self.kwargs = kwargs
        return []


def test_track_frame_uses_cuda_fp16_when_available(monkeypatch):
    import detector

    monkeypatch.setattr(detector.torch.cuda, "is_available", lambda: True)
    model = EmptyTrackingModel()

    detections, plot = track_frame(model, object(), 0.5, imgsz=640, tracker="bytetrack.yaml")

    assert detections == []
    assert plot is None
    assert model.kwargs == {
        "persist": True,
        "conf": 0.5,
        "verbose": False,
        "device": 0,
        "half": True,
        "imgsz": 640,
        "tracker": "bytetrack.yaml",
    }


def test_track_frame_uses_cpu_fp32_when_cuda_unavailable(monkeypatch):
    import detector

    monkeypatch.setattr(detector.torch.cuda, "is_available", lambda: False)
    model = EmptyTrackingModel()

    detections, plot = track_frame(model, object(), 0.5)

    assert detections == []
    assert plot is None
    assert model.kwargs["device"] == "cpu"
    assert model.kwargs["half"] is False


class NumpyLike:
    def __init__(self, value):
        self.value = np.asarray(value)

    def cpu(self):
        return self

    def numpy(self):
        return self.value


class FakeBoxes:
    xyxy = NumpyLike([[1, 2, 30, 40]])
    conf = NumpyLike([0.75])
    cls = NumpyLike([0])

    def __len__(self):
        return 1


class FakePrediction:
    boxes = FakeBoxes()


class FakeInferenceModel:
    names = {0: "knife"}

    def predict(self, frame, **kwargs):
        self.kwargs = kwargs
        return [FakePrediction()]


def test_infer_frame_forwards_confidence_and_image_size():
    from detector import infer_frame

    model = FakeInferenceModel()

    detections = infer_frame(model, object(), confidence_threshold=0.15, imgsz=960)

    assert model.kwargs == {"conf": 0.15, "verbose": False, "imgsz": 960}
    assert detections == [
        {
            "track_id": -1,
            "label": "knife",
            "confidence": 0.75,
            "box": [1.0, 2.0, 30.0, 40.0],
            "centre": [15.5, 21.0],
            "interpolated": False,
        }
    ]


def test_fire_detection_requires_persistent_hits():
    from detector import FireDetectionConfirmer

    confirmer = FireDetectionConfirmer()
    fire = {"label": "Fire", "confidence": 0.9}
    smoke = {"label": "smoke", "confidence": 0.8}

    assert confirmer.filter([fire, smoke], frame_index=1, video_fps=30) == [smoke]
    assert confirmer.filter([fire], frame_index=10, video_fps=30) == []
    assert confirmer.filter([fire], frame_index=16, video_fps=30) == [fire]


def test_fire_confirmation_expires_after_window():
    from detector import FireDetectionConfirmer

    confirmer = FireDetectionConfirmer()
    fire = {"label": "fire", "confidence": 0.9}

    assert confirmer.filter([fire], frame_index=1, video_fps=30) == []
    assert confirmer.filter([fire], frame_index=16, video_fps=30) == []
    assert confirmer.filter([fire], frame_index=90, video_fps=30) == []
