import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from backend.enrichment.ocr_processing import OCRProcessingError, OCRProcessor, OCRResult


class OCRProcessingTests(unittest.TestCase):
    def setUp(self):
        self.image = np.zeros((12, 16, 3), dtype=np.uint8)
        self.reader = Mock()
        self.processor = OCRProcessor(reader=self.reader)

    def test_returns_text_confidence_and_original_pixel_coordinates(self):
        english_box = [[1, 2], [8, 2], [8, 5], [1, 5]]
        french_box = np.array([[1, 6], [14, 6], [14, 10], [1, 10]])
        self.reader.readtext.return_value = [
            (english_box, "Exit", 0.95),
            (french_box, "Entrée", np.float64(0.82)),
        ]

        results = self.processor.recognize(self.image)

        self.assertEqual(results, [
            OCRResult("Exit", 0.95, ((1.0, 2.0), (8.0, 2.0), (8.0, 5.0), (1.0, 5.0))),
            OCRResult("Entrée", 0.82, ((1.0, 6.0), (14.0, 6.0), (14.0, 10.0), (1.0, 10.0))),
        ])
        self.reader.readtext.assert_called_once()
        self.assertEqual(self.reader.readtext.call_args.kwargs, {"detail": 1})

    def test_accepts_pillow_and_numpy_rgb_and_passes_contiguous_bgr(self):
        self.reader.readtext.return_value = []
        self.image[0, 0] = (210, 80, 25)
        with Image.fromarray(self.image) as pillow_image:
            for image in (pillow_image, self.image):
                with self.subTest(image_type=type(image)):
                    self.processor.recognize(image)
                    pixels = self.reader.readtext.call_args.args[0]
                    self.assertEqual(pixels.shape, self.image.shape)
                    self.assertTrue(pixels.flags.c_contiguous)
                    self.assertEqual(tuple(pixels[0, 0]), (25, 80, 210))
        self.assertEqual(tuple(self.image[0, 0]), (210, 80, 25))

    def test_no_text_returns_empty_list(self):
        self.reader.readtext.return_value = []
        self.assertEqual(self.processor.recognize(self.image), [])

    def test_invalid_images_are_rejected_before_using_reader(self):
        with Image.new("L", (16, 12)) as grayscale:
            invalid_inputs = (
                None, b"JPEG", grayscale, np.empty((0, 16, 3), dtype=np.uint8),
                np.zeros((12, 16), dtype=np.uint8), np.zeros((12, 16, 4), dtype=np.uint8),
                np.zeros((12, 16, 3), dtype=np.float32),
            )
            for image in invalid_inputs:
                with self.subTest(image_type=type(image), shape=getattr(image, "shape", None)):
                    with self.assertRaisesRegex(ValueError, "nonempty RGB image"):
                        self.processor.recognize(image)
        self.reader.readtext.assert_not_called()

    def test_reader_failure_raises_processing_error_without_backend_details(self):
        self.reader.readtext.side_effect = RuntimeError("private model location")
        with self.assertRaisesRegex(OCRProcessingError, "^Could not recognize text in the image$"):
            self.processor.recognize(self.image)

    def test_malformed_detection_raises_processing_error(self):
        self.reader.readtext.return_value = [([(1, 2)], "Exit", 0.95)]
        with self.assertRaises(OCRProcessingError):
            self.processor.recognize(self.image)

    def test_default_reader_is_lazy_and_reused_with_downloads_disabled(self):
        self.reader.readtext.return_value = []
        easyocr = Mock()
        easyocr.Reader.return_value = self.reader
        with patch.dict(sys.modules, {"easyocr": easyocr}):
            processor = OCRProcessor()
            with self.assertRaises(ValueError):
                processor.recognize(None)
            easyocr.Reader.assert_not_called()
            processor.recognize(self.image)
            processor.recognize(self.image)

        easyocr.Reader.assert_called_once_with(["en", "fr"], gpu=False, download_enabled=False)
        self.assertEqual(self.reader.readtext.call_count, 2)

    def test_missing_easyocr_is_reported_on_first_use(self):
        with patch.dict(sys.modules, {"easyocr": None}):
            with self.assertRaisesRegex(OCRProcessingError, "EasyOCR could not be imported"):
                OCRProcessor().recognize(self.image)

    def test_missing_local_models_are_reported(self):
        easyocr = Mock()
        easyocr.Reader.side_effect = FileNotFoundError("private model location")
        with patch.dict(sys.modules, {"easyocr": easyocr}):
            with self.assertRaisesRegex(OCRProcessingError, "^Could not initialize EasyOCR with local model files$"):
                OCRProcessor().recognize(self.image)


if __name__ == "__main__":
    unittest.main()
