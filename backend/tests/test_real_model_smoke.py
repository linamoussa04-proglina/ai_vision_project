"""Opt-in CPU inference checks using pre-provisioned local assets.

Set RUN_REAL_MODEL_SMOKE=1 in an approved offline environment. OCR requires
REAL_OCR_MODEL_DIR with the EasyOCR CRAFT and English/French recognition files.
YOLO requires REAL_YOLO_CHECKPOINT (a trusted local .pt file) and
REAL_YOLO_TEST_JPEG (a local photo). REAL_YOLO_EXPECTED_LABEL is optional.
Run individual test methods to check just one model. All asset paths must be
absolute and local.
"""

import os
import socket
import unittest
from importlib import import_module
from importlib.util import find_spec
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import normalize
from unittest.mock import patch


def _block_network(*_args, **_kwargs):
    raise OSError("Network access is disabled for local model smoke tests")


@unittest.skipUnless(os.environ.get("RUN_REAL_MODEL_SMOKE") == "1", "Set RUN_REAL_MODEL_SMOKE=1 to run local inference")
class RealModelSmokeTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "YOLO_CONFIG_DIR": str(self.directory / "ultralytics"),
            "YOLO_OFFLINE": "true",
            "YOLO_AUTOINSTALL": "false",
        }))
        for name in ("connect", "connect_ex", "sendto"):
            self.enterContext(patch.object(socket.socket, name, new=_block_network))
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
            self.enterContext(patch.object(socket, name, new=_block_network))

    def require_dependencies(self, *packages):
        missing = [package for package in packages if find_spec(package) is None]
        if missing:
            self.fail(f"Missing local model dependencies: {', '.join(missing)}")

    def load_dependency(self, package):
        try:
            return import_module(package)
        except ModuleNotFoundError as exc:
            raise self.failureException(f"Missing local dependency {exc.name} while importing {package}") from None
        except Exception as exc:
            raise self.failureException(f"Installed runtime {package} could not load ({type(exc).__name__})") from None

    def local_asset(self, setting, *, suffixes=()):
        value = os.environ.get(setting, "").strip()
        if not value:
            self.fail(f"Missing local asset configuration: set {setting}")
        path = Path(value)
        if not path.is_absolute() or value.startswith(("\\\\", "//")):
            self.fail(f"{setting} must point to an absolute local path")
        try:
            path = path.resolve(strict=True)
            if str(path).startswith(("\\\\", "//")):
                self.fail(f"{setting} must resolve to an absolute local path")
            if suffixes and path.is_file() and path.suffix.casefold() in suffixes:
                return path
            if not suffixes and path.is_dir():
                return path
        except (OSError, RuntimeError, ValueError):
            raise self.failureException(f"Local asset configured by {setting} is missing or unreadable") from None
        expected = " or ".join(suffixes) + " file" if suffixes else "directory"
        self.fail(f"{setting} must point to a local {expected}")

    def test_easyocr_recognizes_room_number_from_synthetic_jpeg(self):
        self.require_dependencies("PIL", "numpy", "torch", "torchvision", "easyocr")
        weights = self.local_asset("REAL_OCR_MODEL_DIR")
        if not any(path.is_file() for path in weights.glob("*.pth")):
            self.fail("Missing EasyOCR weights in REAL_OCR_MODEL_DIR")

        self.load_dependency("PIL.Image")
        self.load_dependency("numpy")
        easyocr = self.load_dependency("easyocr")
        from PIL import Image, ImageDraw, ImageFont

        from backend.enrichment.ocr_processing import OCRProcessingError, OCRProcessor, OCRResult

        try:
            reader = easyocr.Reader(
                ["en", "fr"], gpu=False, download_enabled=False,
                model_storage_directory=str(weights),
                user_network_directory=str(self.directory / "easyocr_user_network"),
            )
        except FileNotFoundError:
            raise self.failureException("Required EasyOCR weights are missing or invalid in REAL_OCR_MODEL_DIR") from None
        except Exception as exc:
            raise self.failureException(f"EasyOCR model initialization failed ({type(exc).__name__})") from None

        jpeg = self.directory / "room.jpg"
        width, height = 800, 240
        font = ImageFont.load_default(size=110)
        _, top, _, bottom = font.getbbox("ROOM 204")
        self.assertGreaterEqual(bottom - top, 55, "Pillow's scalable font support is required for the OCR fixture")
        with Image.new("RGB", (width, height), "white") as canvas:
            ImageDraw.Draw(canvas).text(
                (width // 2, height // 2), "ROOM 204", fill="black", font=font, anchor="mm",
            )
            canvas.save(jpeg, "JPEG", quality=95)

        with Image.open(jpeg, formats=("JPEG",)) as source, source.convert("RGB") as pixels:
            try:
                results = OCRProcessor(reader=reader).recognize(pixels)
            except OCRProcessingError as exc:
                self.fail(f"EasyOCR inference or output validation failed: {exc}")

        self.assertIsInstance(results, list)
        self.assertTrue(results, "EasyOCR returned no text for the synthetic ROOM 204 JPEG")
        for result in results:
            self.assertIsInstance(result, OCRResult)
            self.assertTrue(result.text.strip(), "EasyOCR returned a blank detection")
            self.assertTrue(isfinite(result.confidence) and 0 <= result.confidence <= 1)
            self.assertEqual(len(result.bounding_box), 4)
            for x, y in result.bounding_box:
                self.assertTrue(isfinite(x) and isfinite(y))

        observed = " ".join(result.text for result in results)
        self.assertRegex(
            normalize("NFKC", observed).upper(),
            r"(?<![A-Z0-9])ROOM[^A-Z0-9]*204(?![A-Z0-9])",
            f"Expected EasyOCR to recognize ROOM 204 in the synthetic JPEG. Recognized {observed!r}",
        )

    def test_yolo_detects_an_object_in_local_jpeg(self):
        self.require_dependencies("PIL", "numpy", "torch", "torchvision", "ultralytics")
        weights = self.local_asset("REAL_YOLO_CHECKPOINT", suffixes=(".pt",))
        jpeg = self.local_asset("REAL_YOLO_TEST_JPEG", suffixes=(".jpg", ".jpeg"))
        expected_label = os.environ.get("REAL_YOLO_EXPECTED_LABEL", "").strip().casefold()
        image_module = self.load_dependency("PIL.Image")
        self.load_dependency("numpy")
        self.load_dependency("ultralytics")
        from backend.enrichment.object_detection import (
            ObjectDetection, YOLODetector, YOLOInferenceError, YOLOModelLoadError,
        )

        try:
            with image_module.open(jpeg, formats=("JPEG",)) as source:
                pixels = source.convert("RGB")
        except (OSError, ValueError, image_module.DecompressionBombError):
            raise self.failureException("REAL_YOLO_TEST_JPEG could not be decoded as a JPEG") from None

        with pixels:
            width, height = pixels.size
            try:
                results = YOLODetector(model_path=weights).detect(pixels)
            except YOLOModelLoadError as exc:
                self.fail(f"YOLO model initialization failed: {exc}")
            except YOLOInferenceError as exc:
                self.fail(f"YOLO inference or output validation failed: {exc}")

        self.assertIsInstance(results, list)
        self.assertTrue(results, "YOLO detected no objects in REAL_YOLO_TEST_JPEG")
        for result in results:
            self.assertIsInstance(result, ObjectDetection)
            self.assertTrue(result.label.strip(), "YOLO returned a blank label")
            self.assertEqual(result.detector, "yolo")
            self.assertTrue(isfinite(result.confidence) and 0 <= result.confidence <= 1)
            self.assertEqual(len(result.bounding_box), 4)
            x1, y1, x2, y2 = result.bounding_box
            self.assertTrue(0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height)
        if expected_label:
            labels = [result.label.strip().casefold() for result in results]
            self.assertIn(expected_label, labels, f"YOLO detected {labels!r}, expected {expected_label!r}")


if __name__ == "__main__":
    unittest.main()
