"""Redact detected faces locally before encoding a saved frame."""

from functools import cached_property
from io import BytesIO
from math import ceil, floor
from pathlib import Path

import numpy as np
from PIL import Image

from backend.capture.frame_selection import require_opencv


_MODEL = Path(__file__).resolve().parents[1] / "face_models" / "face_detection_yunet_2026may.onnx"
_MAX_DETECTION_EDGE = 640


class FaceRedactor:
    @cached_property
    def _detector(self):
        # Each receiver owns its detector because setInputSize mutates it.
        return self.create_detector()

    @staticmethod
    def create_detector():
        cv2 = require_opencv()
        return cv2.FaceDetectorYN.create(str(_MODEL), "", (320, 320), 0.55)

    def _face_regions(self, pixels: np.ndarray):
        cv2 = require_opencv()
        height, width = pixels.shape[:2]
        scale = min(1.0, _MAX_DETECTION_EDGE / max(width, height))
        input_width, input_height = max(1, round(width * scale)), max(1, round(height * scale))
        detection_image = cv2.cvtColor(pixels, cv2.COLOR_RGB2BGR)
        if (input_width, input_height) != (width, height):
            detection_image = cv2.resize(detection_image, (input_width, input_height), interpolation=cv2.INTER_AREA)

        detector = self._detector
        detector.setInputSize((input_width, input_height))
        status, faces = detector.detect(detection_image)
        if status != 1:
            raise RuntimeError("Face detection did not complete")

        if faces is not None:
            x_ratio, y_ratio = width / input_width, height / input_height
            for face in faces:
                x, y, w, h = face[:4]
                if not np.isfinite((x, y, w, h)).all() or w <= 0 or h <= 0:
                    raise ValueError("Invalid face detection bounds")
                yield x * x_ratio, y * y_ratio, w * x_ratio, h * y_ratio

    def encode_jpeg(self, pixels: np.ndarray, *, original: np.ndarray | None = None) -> bytes:
        regions = list(self._face_regions(pixels))
        if original is not None:
            regions.extend(self._face_regions(original))
        if regions:
            pixels = pixels.copy()
            for region in regions:
                self._blur_region(pixels, *region)

        with Image.fromarray(pixels) as image, BytesIO() as output:
            image.save(output, format="JPEG")
            return output.getvalue()

    def encode_rescued_jpeg(self, original: np.ndarray, corrected: np.ndarray) -> bytes:
        return self.encode_jpeg(corrected, original=original)

    @staticmethod
    def _blur_region(pixels, x, y, width, height):
        image_height, image_width = pixels.shape[:2]
        # Cover facial features near the edges of the detector's bounding box.
        left = max(0, floor(x - 0.25 * width))
        top = max(0, floor(y - 0.25 * height))
        right = min(image_width, ceil(x + 1.25 * width))
        bottom = min(image_height, ceil(y + 1.25 * height))
        if right <= left or bottom <= top:
            raise ValueError("Face detection lies outside the frame")

        cv2 = require_opencv()
        region = pixels[top:bottom, left:right]
        # Blur at reduced resolution to remove fine detail at any face size.
        small = cv2.resize(region, (min(12, right - left), min(12, bottom - top)),
                           interpolation=cv2.INTER_AREA)
        blurred = cv2.GaussianBlur(small, (0, 0), 3)
        region[:] = cv2.resize(blurred, (right - left, bottom - top), interpolation=cv2.INTER_LINEAR)
