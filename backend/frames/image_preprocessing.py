"""Conditional brightness correction for RGB images."""

import numpy as np
from PIL import Image

from backend.capture.frame_selection import require_opencv


class LowLightCorrection:
    def __init__(self, *, median_limit: int, upper_limit: int, gamma: float):
        self.median_limit = median_limit
        self.upper_limit = upper_limit
        self.lookup = np.rint(255 * (np.arange(256) / 255) ** gamma).astype(np.uint8)

    def is_underexposed(self, image: Image.Image) -> bool:
        with image.resize((64, 64), Image.Resampling.BOX) as preview, preview.convert("L") as gray:
            median, upper = np.percentile(np.asarray(gray), (50, 90))
        return bool(median <= self.median_limit and upper <= self.upper_limit)

    def brighten(self, pixels: np.ndarray) -> np.ndarray:
        return require_opencv().LUT(pixels, self.lookup)

    def apply(self, pixels: np.ndarray) -> np.ndarray:
        with Image.fromarray(pixels) as image:
            return self.brighten(pixels) if self.is_underexposed(image) else pixels
