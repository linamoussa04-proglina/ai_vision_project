import unittest

import numpy as np
from PIL import Image

from backend.enrichment.ocr_preprocessing import OCRPreprocessor


class OCRPreprocessingTests(unittest.TestCase):
    def test_gamma_brightens_underexposed_frame_without_mutating_it(self):
        processor = OCRPreprocessor()
        with Image.new("RGB", (96, 64), (20, 30, 40)) as image:
            with processor.prepare(image) as output:
                self.assertIsNot(output, image)
                self.assertEqual(output.size, image.size)
                self.assertEqual(output.mode, image.mode)
                self.assertTrue(np.all(np.asarray(output) > np.asarray(image)))
                self.assertEqual(image.getpixel((0, 0)), (20, 30, 40))

    def test_bypasses_normal_and_uneven_lighting(self):
        processor = OCRPreprocessor()
        with Image.new("RGB", (64, 64), (140, 140, 140)) as normal:
            self.assertIs(processor.prepare(normal), normal)
        with Image.new("RGB", (64, 64), (30, 30, 30)) as uneven:
            uneven.paste((180, 180, 180), (0, 0, 16, 64))
            self.assertIs(processor.prepare(uneven), uneven)
