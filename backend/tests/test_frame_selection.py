import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

from backend.capture.frame_selection import FrameSelector

try:
    import cv2
except ImportError:
    cv2 = None


def checkerboard():
    axis = np.arange(64) // 4
    return (((axis[:, None] + axis) % 2) * 255).astype(np.uint8)


def camera_scene():
    rows = np.arange(360)[:, None] // 10
    columns = np.arange(640) // 10
    return (45 + 160 * ((rows + columns) % 2)).astype(np.uint8)


class FrameSelectionTests(unittest.TestCase):
    def test_invalid_images_are_rejected(self):
        selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
        for image in (None, [], np.empty((0, 5), np.uint8), np.zeros((2, 5), np.uint8),
                      np.zeros((4, 5, 4), np.uint8), np.zeros((4, 5), np.float32)):
            with self.subTest(image_type=type(image), shape=getattr(image, "shape", None)):
                decision = selector.select(image)
                self.assertFalse(decision.keep)
                self.assertEqual(decision.reason, "invalid_image")
                self.assertIsNone(decision.sharpness_score)
                self.assertIsNone(decision.duplicate_score)

    def test_invalid_thresholds_are_rejected(self):
        for sharpness, duplicate in ((-1, 0.9), (float("nan"), 0.9), (0, 1.1), (0, -0.1)):
            with self.subTest(sharpness=sharpness, duplicate=duplicate):
                with self.assertRaises(ValueError):
                    FrameSelector(minimum_sharpness=sharpness, duplicate_threshold=duplicate)

    def test_missing_opencv_is_reported(self):
        selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
        with patch.dict(sys.modules, {"cv2": None}):
            with self.assertRaisesRegex(ImportError, "OpenCV .* is required"):
                selector.select(checkerboard())

    def test_configured_thresholds_and_reference_state_with_stubbed_opencv(self):
        # Verify selection policy even when native OpenCV is unavailable.
        stub = Mock()
        stub.Laplacian.return_value.var.return_value = 100
        stub.resize.side_effect = lambda gray, size, **_: np.full((size[1], size[0]), gray[0, 0], dtype=np.uint8)
        stub.absdiff.side_effect = lambda a, b: np.abs(a.astype(int) - b.astype(int))
        # A uniform shift below the local pixel cutoff isolates the global threshold.
        image = np.full((64, 64), 100, dtype=np.uint8)
        changed = image + 30
        selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.85)
        strict = FrameSelector(minimum_sharpness=101, duplicate_threshold=0.95)
        loose_duplicate = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.9)
        with patch.dict(sys.modules, {"cv2": stub}):
            self.assertEqual(strict.select(image).reason, "blurry")
            self.assertTrue(selector.select(image).keep)
            rejected = selector.select(changed)
            self.assertEqual((rejected.keep, rejected.reason), (False, "near_duplicate"))
            self.assertAlmostEqual(rejected.duplicate_score, 1 - 30 / 255)
            self.assertEqual(selector.select(image).duplicate_score, 1.0)
            self.assertTrue(loose_duplicate.select(image).keep)
            self.assertTrue(loose_duplicate.select(changed).keep)


@unittest.skipIf(cv2 is None, "OpenCV is unavailable")
class OpenCVFrameSelectionTests(unittest.TestCase):
    def setUp(self):
        self.selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
        self.image = checkerboard()

    def test_sharp_rgb_image_is_accepted(self):
        decision = self.selector.select(np.repeat(self.image[:, :, None], 3, axis=2))
        self.assertTrue(decision.keep)
        self.assertGreater(decision.sharpness_score, 100)
        self.assertIsNone(decision.duplicate_score)
        self.assertEqual(decision.reason, "sharp_and_distinct")

    def test_blurred_image_is_rejected(self):
        blurred = cv2.GaussianBlur(self.image, (21, 21), 6)
        with patch.object(cv2, "resize", wraps=cv2.resize) as resize:
            decision = self.selector.select(blurred)
            resize.assert_not_called()
        self.assertFalse(decision.keep)
        self.assertLess(decision.sharpness_score, 100)
        self.assertEqual(decision.reason, "blurry")
        first_sharp = self.selector.select(self.image)
        self.assertTrue(first_sharp.keep)
        self.assertIsNone(first_sharp.duplicate_score)
        self.assertEqual(self.selector.select(blurred).reason, "blurry")
        self.assertEqual(self.selector.select(None).reason, "invalid_image")
        self.assertEqual(self.selector.select(self.image).reason, "near_duplicate")

    def test_repeated_image_is_rejected(self):
        self.assertTrue(self.selector.select(self.image).keep)
        decision = self.selector.select(self.image.copy())
        self.assertFalse(decision.keep)
        self.assertEqual(decision.duplicate_score, 1.0)
        self.assertEqual(decision.reason, "near_duplicate")

    def test_visibly_changed_image_is_accepted(self):
        self.assertTrue(self.selector.select(self.image).keep)
        with patch.object(cv2, "absdiff", wraps=cv2.absdiff) as absdiff:
            decision = self.selector.select(255 - self.image)
            absdiff.assert_called_once()
            self.assertEqual(absdiff.call_args.args[0].shape, (32, 32))
        self.assertTrue(decision.keep)
        self.assertLess(decision.duplicate_score, 0.95)
        self.assertEqual(decision.reason, "sharp_and_distinct")

    def test_sign_object_and_small_text_are_kept_despite_global_similarity(self):
        image = camera_scene()
        sign = image.copy()
        sign[100:132, 160:208] = 245
        cv2.putText(sign, "STOP", (162, 120), cv2.FONT_HERSHEY_SIMPLEX, 0.38, 0, 1, cv2.LINE_AA)
        object_entry = image.copy()
        cv2.circle(object_entry, (388, 205), 22, 245, -1)
        small_text = image.copy()
        cv2.putText(small_text, "204", (165, 126), cv2.FONT_HERSHEY_SIMPLEX, 0.37, 255, 1, cv2.LINE_AA)

        for scenario, changed in (("warning sign", sign), ("entering object", object_entry), ("small text", small_text)):
            with self.subTest(scenario=scenario):
                selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
                self.assertTrue(selector.select(image).keep)
                decision = selector.select(changed)
                self.assertTrue(decision.keep)
                self.assertGreaterEqual(decision.duplicate_score, 0.95)
                self.assertEqual(decision.reason, "local_change")
                self.assertEqual(selector.select(changed.copy()).reason, "near_duplicate")

    def test_isolated_one_pixel_change_is_rejected(self):
        image = np.tile(self.image, (3, 4))[:144]
        noise = image.copy()
        noise[20, 14] = 255 - noise[20, 14]
        self.assertTrue(self.selector.select(image).keep)
        decision = self.selector.select(noise)
        self.assertFalse(decision.keep)
        self.assertEqual(decision.reason, "near_duplicate")

    def test_tile_and_pixel_cutoffs_preserve_reference_until_local_acceptance(self):
        # Work at preview resolution so resizing leaves our pixel counts exact.
        image = np.tile(self.image, (3, 4))[:144]

        def change(columns, delta):
            result = image.copy()
            patch = result[20:24, columns]
            patch[:] = np.where(patch == 0, delta, 255 - delta)
            return result

        self.assertTrue(self.selector.select(image).keep)
        split_across_tiles = change(slice(15, 17), 32)  # Four pixels on each side of the tile boundary.
        below_pixel_cutoff = change(slice(14, 17), 31)
        for changed in (split_across_tiles, below_pixel_cutoff):
            self.assertEqual(self.selector.select(changed).reason, "near_duplicate")

        # One tile now has exactly eight 32-level changes against the original reference.
        passes_local_cutoff = change(slice(14, 17), 32)
        decision = self.selector.select(passes_local_cutoff)
        self.assertTrue(decision.keep)
        self.assertGreaterEqual(decision.duplicate_score, 0.95)
        self.assertEqual(decision.reason, "local_change")
        self.assertEqual(self.selector.select(passes_local_cutoff).duplicate_score, 1.0)
        self.assertEqual(self.selector.select(image).reason, "local_change")

    def test_camera_motion_and_lighting_shift_characterization(self):
        image = camera_scene()
        cases = (
            ("camera motion", np.roll(image, 5, axis=1), "local_change"),
            ("small lighting shift", image + 4, "near_duplicate"),
            ("larger lighting shift", image + 20, "sharp_and_distinct"),
        )
        for scenario, changed, reason in cases:
            with self.subTest(scenario=scenario):
                selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
                self.assertTrue(selector.select(image).keep)
                decision = selector.select(changed)
                self.assertEqual(decision.reason, reason)
                self.assertEqual(decision.keep, reason != "near_duplicate")

    def test_sharp_dark_and_low_contrast_first_frames_remain_eligible(self):
        dark = camera_scene() // 8
        low_contrast = np.where(self.image == 0, 116, 133).astype(np.uint8)
        self.assertLess(dark.mean(), 20)
        self.assertLess(low_contrast.std(), 10)
        for image in (dark, low_contrast):
            selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
            decision = selector.select(image)
            self.assertTrue(decision.keep)
            self.assertGreaterEqual(decision.sharpness_score, 100)
            self.assertIsNone(decision.duplicate_score)

    def test_similarity_error_rejects_frame_and_preserves_reference(self):
        self.assertTrue(self.selector.select(self.image).keep)
        changed = 255 - self.image
        with patch.object(cv2, "absdiff", side_effect=cv2.error("simulated frame error")):
            decision = self.selector.select(changed)
        self.assertFalse(decision.keep)
        self.assertEqual(decision.reason, "invalid_image")
        self.assertEqual(self.selector.select(self.image).reason, "near_duplicate")
        self.assertTrue(self.selector.select(changed).keep)

    def test_local_comparison_error_preserves_both_references(self):
        image = camera_scene()
        changed = image.copy()
        changed[100:132, 160:208] = 245
        self.assertTrue(self.selector.select(image).keep)
        absdiff = cv2.absdiff

        def fail_on_local_preview(current, previous):
            if current.shape == (144, 256):
                raise cv2.error("simulated local comparison error")
            return absdiff(current, previous)

        with patch.object(cv2, "absdiff", side_effect=fail_on_local_preview):
            decision = self.selector.select(changed)
        self.assertFalse(decision.keep)
        self.assertEqual(decision.reason, "invalid_image")
        self.assertEqual(self.selector.select(image).reason, "near_duplicate")
        self.assertEqual(self.selector.select(changed).reason, "local_change")
