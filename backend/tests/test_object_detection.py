import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from backend.enrichment.object_detection import (
    InvalidImageError, ObjectDetection, YOLODetector, YOLOInferenceError, YOLOModelLoadError,
)


def yolo_result(boxes=(), *, scores=(), classes=(), names=None, shape=(12, 16)):
    return SimpleNamespace(
        orig_shape=shape,
        names={0: "bottle", 1: "chair"} if names is None else names,
        boxes=SimpleNamespace(
            xyxy=np.array(boxes), conf=np.array(scores), cls=np.array(classes),
        ),
    )


class ObjectDetectionTests(unittest.TestCase):
    def setUp(self):
        self.image = np.zeros((12, 16, 3), dtype=np.uint8)
        self.model = Mock()
        self.model.predict.return_value = [yolo_result()]
        self.detector = YOLODetector(model=self.model)

    def test_injected_model_returns_one_detection_without_yolo_runtime(self):
        self.model.predict.return_value = [yolo_result([(2, 1, 9, 11)], scores=[0.95], classes=[0.0])]
        with patch.dict(sys.modules, {"ultralytics": None, "torch": None, "torchvision": None}):
            self.assertEqual(self.detector.detect(self.image), [
                ObjectDetection("bottle", 0.95, (2.0, 1.0, 9.0, 11.0), "yolo"),
            ])

    def test_multiple_objects_keep_model_order_and_class_labels(self):
        self.model.predict.return_value = [yolo_result(
            [(2, 1, 9, 11), (10, 3, 16, 10)], scores=[0.95, 0.8], classes=[1, 0],
            names=["bottle", "chair"],
        )]
        self.assertEqual(self.detector.detect(self.image), [
            ObjectDetection("chair", 0.95, (2, 1, 9, 11)),
            ObjectDetection("bottle", 0.8, (10, 3, 16, 10)),
        ])

    def test_no_objects_returns_empty_list(self):
        self.assertEqual(self.detector.detect(self.image), [])
        self.model.predict.assert_called_once()

    def test_pillow_and_numpy_images_are_passed_as_contiguous_bgr_on_cpu(self):
        self.image[0, 0] = (230, 90, 17)
        with Image.fromarray(self.image) as pillow_image:
            for image in (pillow_image, self.image):
                with self.subTest(image_type=type(image)):
                    self.detector.detect(image)
                    arguments = self.model.predict.call_args.kwargs
                    pixels = arguments["source"]
                    self.assertEqual(pixels.shape, self.image.shape)
                    self.assertTrue(pixels.flags.c_contiguous)
                    self.assertEqual(tuple(pixels[0, 0]), (17, 90, 230))
                    self.assertEqual(arguments["device"], "cpu")
                    self.assertFalse(arguments["save"])
        self.assertEqual(tuple(self.image[0, 0]), (230, 90, 17))

    def test_invalid_images_are_rejected_before_inference(self):
        with Image.new("L", (16, 12)) as grayscale:
            invalid_images = (
                None, "frame.jpg", b"JPEG", grayscale, np.empty((0, 16, 3), dtype=np.uint8),
                np.empty((12, 0, 3), dtype=np.uint8), np.zeros((12, 16), dtype=np.uint8),
                np.zeros((12, 16, 4), dtype=np.uint8), np.zeros((12, 16, 3), dtype=np.float32),
            )
            for image in invalid_images:
                with self.subTest(image_type=type(image), shape=getattr(image, "shape", None)):
                    with self.assertRaises(InvalidImageError):
                        self.detector.detect(image)

        closed_image = Image.new("RGB", (16, 12))
        closed_image.close()
        with self.assertRaises(InvalidImageError):
            self.detector.detect(closed_image)
        self.model.predict.assert_not_called()

    def test_invalid_confidence_is_rejected_as_inference_error(self):
        for score in (-0.01, 1.01, float("nan"), float("inf"), "0.8", True):
            with self.subTest(score=score):
                self.model.predict.return_value = [yolo_result([(2, 1, 9, 11)], scores=[score], classes=[0])]
                with self.assertRaisesRegex(YOLOInferenceError, "invalid confidence"):
                    self.detector.detect(self.image)

    def test_malformed_non_finite_and_out_of_bounds_boxes_are_rejected(self):
        boxes = (
            (2, 1, 9), (2, 1, 9, 11, 0), (2, float("nan"), 9, 11), (2, 1, float("inf"), 11),
            ("2", 1, 9, 11), (-0.1, 1, 9, 11), (2, -0.1, 9, 11), (2, 1, 16.1, 11),
            (2, 1, 9, 12.1), (9, 1, 2, 11), (2, 11, 9, 1), (2, 1, 2, 11),
        )
        for box in boxes:
            with self.subTest(box=box):
                self.model.predict.return_value = [yolo_result([box], scores=[0.8], classes=[0])]
                with self.assertRaisesRegex(YOLOInferenceError, "bounding box"):
                    self.detector.detect(self.image)

    def test_original_rectangular_pixel_coordinates_and_image_edges_are_preserved(self):
        self.model.predict.return_value = [yolo_result(
            [(0, 0, 16, 12), (2.5, 1.25, 15.75, 11.5)], scores=[1, 0], classes=[0, 1],
        )]
        self.assertEqual([detection.bounding_box for detection in self.detector.detect(self.image)], [
            (0.0, 0.0, 16.0, 12.0), (2.5, 1.25, 15.75, 11.5),
        ])

    def test_results_for_a_different_image_size_are_rejected(self):
        self.model.predict.return_value = [yolo_result(shape=(16, 12))]
        with self.assertRaisesRegex(YOLOInferenceError, "different image size"):
            self.detector.detect(self.image)

    def test_empty_or_invalid_labels_are_rejected(self):
        for label in ("", " \t", None, "bad\0label"):
            with self.subTest(label=label):
                self.model.predict.return_value = [yolo_result(
                    [(2, 1, 9, 11)], scores=[0.9], classes=[0], names={0: label},
                )]
                with self.assertRaisesRegex(YOLOInferenceError, "invalid object label"):
                    self.detector.detect(self.image)

    def test_invalid_and_unknown_class_ids_are_rejected(self):
        for class_id in (-1, 0.5, float("nan"), 2):
            with self.subTest(class_id=class_id):
                self.model.predict.return_value = [yolo_result([(2, 1, 9, 11)], scores=[0.9], classes=[class_id])]
                with self.assertRaisesRegex(YOLOInferenceError, "class ID"):
                    self.detector.detect(self.image)

    def test_mismatched_model_output_lengths_are_rejected(self):
        self.model.predict.return_value = [yolo_result([(2, 1, 9, 11)], scores=[], classes=[0])]
        with self.assertRaisesRegex(YOLOInferenceError, "malformed results"):
            self.detector.detect(self.image)

    def test_inference_failure_hides_backend_details(self):
        self.model.predict.side_effect = RuntimeError("private model path")
        with self.assertRaisesRegex(YOLOInferenceError, "^YOLO inference failed or returned malformed results$"):
            self.detector.detect(self.image)

    def test_loads_local_model_lazily_once_with_offline_settings(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        weights = directory / "detector.pt"
        weights.write_bytes(b"fake local model")
        ultralytics = Mock()

        def load_model(*_args, **_kwargs):
            self.assertEqual(os.environ["YOLO_OFFLINE"], "true")
            self.assertEqual(os.environ["YOLO_AUTOINSTALL"], "false")
            return self.model

        ultralytics.YOLO.side_effect = load_model
        with (
            patch.dict(sys.modules, {"ultralytics": ultralytics}),
            patch.dict(os.environ, {"YOLO_OFFLINE": "false", "YOLO_AUTOINSTALL": "true"}),
        ):
            detector = YOLODetector(model_path=weights)
            with self.assertRaises(InvalidImageError):
                detector.detect(None)
            ultralytics.YOLO.assert_not_called()
            detector.detect(self.image)
            detector.detect(self.image)

        ultralytics.YOLO.assert_called_once_with(str(weights.resolve()), task="detect")
        self.assertEqual(self.model.predict.call_count, 2)

    def test_unconfigured_remote_and_missing_weights_are_rejected_before_loading(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        invalid_checkpoint = directory / "directory.pt"
        invalid_checkpoint.mkdir()
        ultralytics = Mock()
        invalid_paths = (
            None, directory / "yolo11n.pt", invalid_checkpoint, directory / "model.yaml",
            "https://example.invalid/model.pt", r"\\server\share\weights.pt",
        )
        with patch.dict(sys.modules, {"ultralytics": ultralytics}):
            for path in invalid_paths:
                with self.subTest(path=path):
                    with self.assertRaisesRegex(YOLOModelLoadError, r"local \.pt checkpoint"):
                        YOLODetector(model_path=path).detect(self.image)
        ultralytics.YOLO.assert_not_called()

    def test_missing_runtime_and_invalid_checkpoint_are_model_load_errors(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        weights = directory / "detector.pt"
        weights.touch()
        ultralytics = Mock()
        ultralytics.YOLO.side_effect = RuntimeError("private model path")
        with patch.dict(os.environ):
            with patch.dict(sys.modules, {"ultralytics": None}):
                with self.assertRaisesRegex(YOLOModelLoadError, "runtime could not be imported"):
                    YOLODetector(model_path=weights).detect(self.image)
            with patch.dict(sys.modules, {"ultralytics": ultralytics}):
                with self.assertRaisesRegex(YOLOModelLoadError, "^Could not load the local YOLO checkpoint$"):
                    YOLODetector(model_path=weights).detect(self.image)


if __name__ == "__main__":
    unittest.main()
