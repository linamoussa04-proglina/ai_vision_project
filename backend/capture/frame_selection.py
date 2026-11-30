"""Select sharp, visually distinct decoded frames for one camera session."""

from dataclasses import dataclass
from math import isfinite

import numpy as np


DEFAULT_MIN_SHARPNESS = 100.0
DEFAULT_DUPLICATE_THRESHOLD = 0.95
REFRESH_SHARPNESS_FRACTION = 0.25

# Experimental local-change settings. Calibrate against representative recordings.
_LOCAL_PREVIEW_SIZE = (256, 144)
_LOCAL_TILE_SIZE = 16
_LOCAL_PIXEL_DELTA = 32
_LOCAL_MIN_CHANGED_PIXELS = 8


def require_opencv():
    try:
        import cv2
    except (ImportError, OSError):
        raise ImportError("OpenCV (cv2) is required for frame selection") from None
    return cv2


def _has_local_change(difference: np.ndarray) -> bool:
    width, height = _LOCAL_PREVIEW_SIZE
    tile = _LOCAL_TILE_SIZE
    changed = difference >= _LOCAL_PIXEL_DELTA
    changes_per_tile = changed.reshape(height // tile, tile, width // tile, tile).sum(axis=(1, 3))
    return bool(np.any(changes_per_tile >= _LOCAL_MIN_CHANGED_PIXELS))


@dataclass(frozen=True)
class FrameDecision:
    keep: bool
    sharpness_score: float | None
    duplicate_score: float | None
    reason: str


class FrameSelector:
    """Compare each candidate with the last accepted frame."""

    def __init__(self, *, minimum_sharpness: float, duplicate_threshold: float):
        if not isfinite(minimum_sharpness) or minimum_sharpness < 0:
            raise ValueError("Minimum sharpness must be finite and nonnegative")
        if not 0 <= duplicate_threshold <= 1:
            raise ValueError("Duplicate threshold must be between zero and one")
        self._minimum_sharpness = minimum_sharpness
        self._duplicate_threshold = duplicate_threshold
        self._previous: tuple[np.ndarray, np.ndarray] | None = None

    def select(
        self, pixels: np.ndarray | None, *, refresh: bool = False, allow_soft_refresh: bool = False,
    ) -> FrameDecision:
        """Accept uint8 grayscale or RGB pixels."""
        if (
            not isinstance(pixels, np.ndarray)
            or pixels.dtype != np.uint8
            or not (pixels.ndim == 2 or (pixels.ndim == 3 and pixels.shape[2] == 3))
            or min(pixels.shape[:2]) < 3
        ):
            return FrameDecision(False, None, None, "invalid_image")

        cv2 = require_opencv()
        similarity = None
        reason = "sharp_and_distinct"
        try:
            gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY) if pixels.ndim == 3 else pixels
            sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
            if sharpness < self._minimum_sharpness:
                if (
                    not refresh or not allow_soft_refresh
                    or sharpness < self._minimum_sharpness * REFRESH_SHARPNESS_FRACTION
                ):
                    return FrameDecision(False, sharpness, None, "blurry")
                reason = "soft_refresh"
            thumbnail = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA)
            local_preview = cv2.resize(gray, _LOCAL_PREVIEW_SIZE, interpolation=cv2.INTER_AREA)
            if self._previous is not None:
                previous_thumbnail, previous_local_preview = self._previous
                # A score of one means identical luminance thumbnails.
                similarity = 1.0 - float(cv2.absdiff(thumbnail, previous_thumbnail).mean()) / 255.0
                if similarity >= self._duplicate_threshold:
                    difference = cv2.absdiff(local_preview, previous_local_preview)
                    if _has_local_change(difference):
                        if reason != "soft_refresh":
                            reason = "local_change"
                    elif not refresh:
                        return FrameDecision(False, sharpness, similarity, "near_duplicate")
                    elif reason != "soft_refresh":
                        reason = "refresh"
        except cv2.error:
            return FrameDecision(False, None, None, "invalid_image")

        self._previous = (thumbnail, local_preview)
        return FrameDecision(True, sharpness, similarity, reason)
