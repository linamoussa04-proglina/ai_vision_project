"""Detect objects in decoded RGB frames with a local YOLO checkpoint."""

import os
from dataclasses import dataclass
from math import isfinite
from numbers import Real
from pathlib import Path

import numpy as np
from PIL import Image


class InvalidImageError(ValueError):
    """The input is not a decoded, nonempty RGB image."""


class YOLOModelLoadError(RuntimeError):
    """The local YOLO model or its runtime could not be loaded."""


class YOLOInferenceError(RuntimeError):
    """The model failed to infer or returned an invalid detection."""


@dataclass(frozen=True)
class ObjectDetection:
    label: str
    confidence: float
    bounding_box: tuple[float, float, float, float]
    detector: str = "yolo"


class YOLODetector:
    """Use a trusted local .pt checkpoint or an injected Ultralytics-style model."""

    def __init__(self, model=None, *, model_path: str | Path | None = None) -> None:
        self._model = model
        self._model_path = model_path

    def detect(self, image: Image.Image | np.ndarray) -> list[ObjectDetection]:
        """Return XYXY pixel boxes in the original image, including its outer edges."""
        pixels = _model_image(image)
        height, width = pixels.shape[:2]
        model = self._get_model()
        try:
            result, = model.predict(source=pixels, device="cpu", verbose=False, save=False)
            if tuple(result.orig_shape) != (height, width):
                raise YOLOInferenceError("YOLO returned detections for a different image size")
            boxes = result.boxes
            return [
                _detection(result.names, class_id, confidence, box, width, height)
                for class_id, confidence, box in zip(
                    boxes.cls.tolist(), boxes.conf.tolist(), boxes.xyxy.tolist(), strict=True,
                )
            ]
        except YOLOInferenceError:
            raise
        except Exception:
            raise YOLOInferenceError("YOLO inference failed or returned malformed results") from None

    def _get_model(self):
        if self._model is None:
            weights = _local_weights(self._model_path)
            # Ultralytics reads these flags during import and model setup.
            os.environ["YOLO_OFFLINE"] = "true"
            os.environ["YOLO_AUTOINSTALL"] = "false"
            try:
                from ultralytics import YOLO
            except Exception:
                raise YOLOModelLoadError("Ultralytics and its CPU runtime could not be imported") from None

            try:
                self._model = YOLO(str(weights), task="detect")
            except Exception:
                raise YOLOModelLoadError("Could not load the local YOLO checkpoint") from None
        return self._model


def _local_weights(model_path: str | Path | None) -> Path:
    message = "YOLO requires an explicitly configured local .pt checkpoint file"
    if model_path is None or "://" in str(model_path):
        raise YOLOModelLoadError(message)
    path = Path(model_path)
    if path.suffix != ".pt" or str(path).startswith(("\\\\", "//")):
        raise YOLOModelLoadError(message)
    try:
        path = path.resolve(strict=True)
        if not str(path).startswith(("\\\\", "//")) and path.is_file():
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    raise YOLOModelLoadError(message)


def _model_image(image: Image.Image | np.ndarray) -> np.ndarray:
    if isinstance(image, Image.Image) and image.mode == "RGB":
        try:
            image = np.asarray(image)
        except (OSError, SyntaxError, ValueError):
            raise InvalidImageError("Could not read RGB image pixels") from None
    if (
        not isinstance(image, np.ndarray)
        or image.ndim != 3
        or image.shape[2] != 3
        or image.dtype != np.uint8
        or image.size == 0
    ):
        raise InvalidImageError("Expected a nonempty RGB image with 8-bit channels")

    # Ultralytics expects BGR when the source is a NumPy array.
    return np.ascontiguousarray(image[:, :, ::-1])


def _detection(names, class_id, confidence, box, width: int, height: int) -> ObjectDetection:
    if not _finite_number(class_id) or class_id < 0 or int(class_id) != class_id:
        raise YOLOInferenceError("YOLO returned an invalid class ID")
    try:
        label = names[int(class_id)]
    except (KeyError, IndexError):
        raise YOLOInferenceError("YOLO returned an unknown class ID") from None
    if not isinstance(label, str) or not label.strip() or "\0" in label:
        raise YOLOInferenceError("YOLO returned an invalid object label")
    if not _finite_number(confidence) or not 0 <= confidence <= 1:
        raise YOLOInferenceError("YOLO returned an invalid confidence score")

    if not isinstance(box, (list, tuple)) or len(box) != 4 or not all(_finite_number(value) for value in box):
        raise YOLOInferenceError("YOLO returned an invalid bounding box")
    x1, y1, x2, y2 = map(float, box)
    if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
        raise YOLOInferenceError("YOLO returned a bounding box outside image bounds or with no area")
    return ObjectDetection(label.strip(), float(confidence), (x1, y1, x2, y2))


def _finite_number(value: object) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool) and isfinite(value)
