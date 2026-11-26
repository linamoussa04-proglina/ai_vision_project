import unittest
from io import BytesIO

from PIL import Image

from backend.frames.image_validation import validate_jpeg


class ImageValidationTests(unittest.TestCase):
    def setUp(self):
        self.jpeg = self.make_image("JPEG")

    @staticmethod
    def make_image(image_format):
        with Image.new("RGB", (8, 6)) as image, BytesIO() as buffer:
            image.save(buffer, format=image_format)
            return buffer.getvalue()

    def test_valid_jpeg(self):
        self.assertEqual(validate_jpeg(self.jpeg, 8, 6), (8, 6))

    def test_empty_input(self):
        with self.assertRaises(ValueError):
            validate_jpeg(b"", 8, 6)

    def test_corrupted_jpeg(self):
        with self.assertRaises(ValueError):
            validate_jpeg(self.jpeg[:-8], 8, 6)

    def test_png_passed_as_jpeg(self):
        with self.assertRaises(ValueError):
            validate_jpeg(self.make_image("PNG"), 8, 6)

    def test_incorrect_expected_dimensions(self):
        for width, height in ((9, 6), (8, 7)):
            with self.subTest(width=width, height=height), self.assertRaises(ValueError):
                validate_jpeg(self.jpeg, width, height)

    def test_non_positive_expected_dimensions(self):
        for width, height in ((0, 6), (-1, 6), (8, 0), (8, -1)):
            with self.subTest(width=width, height=height), self.assertRaises(ValueError):
                validate_jpeg(self.jpeg, width, height)
