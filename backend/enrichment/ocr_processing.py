"""Recognize English and French text in decoded RGB frames."""

from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite
from typing import Protocol

import numpy as np
from PIL import Image


Point = tuple[float, float]
MIN_OCR_CONFIDENCE = 0.65


class OCRReader(Protocol):
    def readtext(
        self, image: np.ndarray, *, detail: int
    ) -> Iterable[tuple[Iterable[Point], str, float]]: ...


class OCRProcessingError(RuntimeError):
    """OCR failed to initialize, process the image, or return usable results."""


@dataclass(frozen=True)
class OCRResult:
    text: str
    confidence: float
    bounding_box: tuple[Point, ...]


class OCRProcessor:
    def __init__(self, reader: OCRReader | None = None) -> None:
        self._reader = reader

    def _get_reader(self) -> OCRReader:
        if self._reader is None:
            try:
                import easyocr
            except ImportError:
                raise OCRProcessingError("EasyOCR could not be imported") from None
            except Exception:
                raise OCRProcessingError("Could not load EasyOCR") from None

            try:
                self._reader = easyocr.Reader(["en", "fr"], gpu=False, download_enabled=False)
            except Exception:
                raise OCRProcessingError(
                    "Could not initialize EasyOCR with local model files"
                ) from None
        return self._reader

    def recognize(self, image: Image.Image | np.ndarray) -> list[OCRResult]:
        """Return text detections with four corner points in input-image pixels.

        Invalid input raises ValueError. Reader failures raise OCRProcessingError.
        A successful scan that finds no text returns an empty list.
        """
        bgr = _reader_image(image)
        reader = self._get_reader()
        try:
            detections = [
                _recognized_text(box, text, confidence)
                for box, text, confidence in reader.readtext(bgr, detail=1)
            ]
            return [result for result in detections if result.confidence >= MIN_OCR_CONFIDENCE and result.text.strip()]
        except Exception:
            raise OCRProcessingError("Could not recognize text in the image") from None


def _reader_image(image: Image.Image | np.ndarray) -> np.ndarray:
    if isinstance(image, Image.Image) and image.mode == "RGB":
        try:
            image = np.asarray(image)
        except (OSError, ValueError):
            raise ValueError("Could not read RGB image pixels") from None

    if (
        not isinstance(image, np.ndarray)
        or image.dtype != np.uint8
        or image.ndim != 3
        or image.shape[2] != 3
        or image.size == 0
    ):
        raise ValueError("Expected a nonempty RGB image with 8-bit channels")

    # EasyOCR interprets three-channel NumPy inputs as BGR.
    return np.ascontiguousarray(image[:, :, ::-1])


def _recognized_text(box: Iterable[Point], text: str, confidence: float) -> OCRResult:
    corners = tuple((float(x), float(y)) for x, y in box)
    score = float(confidence)
    if (
        not isinstance(text, str)
        or not 0 <= score <= 1
        or len(corners) != 4
        or not all(isfinite(value) for point in corners for value in point)
    ):
        raise ValueError("Invalid OCR detection")
    return OCRResult(text, score, corners)
