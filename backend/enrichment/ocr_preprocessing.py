"""Lift shadows in clearly underexposed OCR images."""

import numpy as np
from PIL import Image

from backend.frames.image_preprocessing import LowLightCorrection


# Provisional thresholds for 8-bit luminance, measured on a small preview.
DARK_MEDIAN = 55
DARK_UPPER_PERCENTILE = 110
GAMMA = 0.8


class OCRPreprocessor:
    def __init__(self):
        self.correction = LowLightCorrection(median_limit=DARK_MEDIAN, upper_limit=DARK_UPPER_PERCENTILE, gamma=GAMMA)

    def prepare(self, image: Image.Image) -> Image.Image:
        """Return the input or a same-size RGB image for OCR."""
        if not self.correction.is_underexposed(image):
            return image
        return Image.fromarray(self.correction.brighten(np.asarray(image)))
