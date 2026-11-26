import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.enrichment import object_frame_processor
    from backend.frames.frame_storage import save_raw_frame
    from models import CameraSession, Frame, FrameObject, FrameText
    from backend.enrichment.object_detection import ObjectDetection, YOLOInferenceError
    from backend.enrichment.object_storage import ObjectFrameUnavailableError, ObjectStorageError
    from backend.enrichment.ocr_storage import OCRDetection, save_ocr_results


NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
BOTTLE = ObjectDetection("bottle", 0.95, (1.25, 1, 9, 11))
CHAIR = ObjectDetection("chair", 0.8, (3, 2, 16, 12), "test-yolo")


def image_bytes(size=(16, 12), *, format="JPEG"):
    with Image.new("RGB", size, (240, 40, 10)) as image, BytesIO() as buffer:
        image.save(buffer, format=format)
        return buffer.getvalue()


class ObjectFrameProcessorTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = directory / "frames"
        self.root.mkdir()
        self.engine = create_engine(
            URL.create("sqlite", database=str(directory / "test.sqlite")),
            connect_args={"autocommit": False},
        )
        self.addCleanup(self.engine.dispose)

        @event.listens_for(self.engine, "connect")
        def enforce_foreign_keys(connection, _record):
            connection.autocommit = True
            try:
                connection.execute("PRAGMA foreign_keys=ON").close()
            finally:
                connection.autocommit = False

        Frame.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        with self.sessions.begin() as db:
            db.add(CameraSession(id="session", status="active", started_at=NOW.replace(tzinfo=None)))

        self.jpeg = image_bytes()
        self.saved = asyncio.run(save_raw_frame(
            session_id="session", captured_at=NOW, jpeg_bytes=self.jpeg,
            width=16, height=12, session_factory=self.sessions, storage_root=self.root,
            retention=timedelta(hours=1),
        ))
        self.image_path = self.root / self.saved.storage_reference
        self.now = NOW
        with self.sessions() as db:
            save_ocr_results(db, self.saved.id, [
                OCRDetection("Entrée", 0.97, ((0, 0), (8, 0), (8, 5), (0, 5)), "fr"),
            ], clock=lambda: self.now)
        self.original_metadata = self.stored_metadata()

        self.detector = Mock(spec=object_frame_processor.ObjectDetector)
        self.detector.detect.return_value = [BOTTLE]

    def process(self, **overrides):
        arguments = {
            "frame_id": self.saved.id, "storage_root": self.root, "session_factory": self.sessions,
            "detector": self.detector, "clock": lambda: self.now,
        }
        return object_frame_processor.process_stored_object_frame(**(arguments | overrides))

    def stored_metadata(self):
        with self.sessions() as db:
            frame = db.execute(select(Frame.__table__).where(Frame.id == self.saved.id)).one_or_none()
            ocr = db.execute(select(FrameText.__table__).where(
                FrameText.frame_id == self.saved.id,
            ).order_by(FrameText.detection_index)).all()
            return frame, ocr

    def stored_detections(self):
        with self.sessions() as db:
            rows = db.scalars(select(FrameObject).where(
                FrameObject.frame_id == self.saved.id,
            ).order_by(FrameObject.detection_index)).all()
            return [(row.detection_index, row.label, row.confidence, row.bounding_box, row.detector) for row in rows]

    def assert_original_frame_intact(self):
        self.assertEqual(self.stored_metadata(), self.original_metadata)
        self.assertEqual(self.image_path.read_bytes(), self.jpeg)

    def test_detects_one_object_from_rgb_jpeg_without_a_database_transaction(self):
        opened_sessions = []

        def session_factory():
            db = self.sessions()
            opened_sessions.append(db)
            return db

        open_image = Image.open

        def check_decode(*args, **kwargs):
            self.assertEqual(self.engine.pool.checkedout(), 0)
            self.assertFalse(opened_sessions[0].in_transaction())
            return open_image(*args, **kwargs)

        def detect(pixels):
            self.assertEqual(self.engine.pool.checkedout(), 0)
            self.assertEqual(len(opened_sessions), 1)
            self.assertEqual((pixels.mode, pixels.size), ("RGB", (16, 12)))
            for actual, expected in zip(pixels.getpixel((0, 0)), (240, 40, 10), strict=True):
                self.assertAlmostEqual(actual, expected, delta=5)
            yield BOTTLE

        self.detector.detect.side_effect = detect
        with patch.object(Image, "open", side_effect=check_decode) as decode:
            self.assertEqual(self.process(session_factory=session_factory), 1)

        decode.assert_called_once()
        self.assertEqual(len(opened_sessions), 2)
        self.assertIsNot(opened_sessions[0], opened_sessions[1])
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertEqual(self.stored_detections(), [(0, "bottle", 0.95, [1.25, 1, 9, 11], "yolo")])
        self.assert_original_frame_intact()

    def test_multiple_detections_persist_in_order_and_keep_ocr_records(self):
        self.detector.detect.return_value = [CHAIR, BOTTLE]
        self.assertEqual(self.process(), 2)
        self.assertEqual(self.stored_detections(), [
            (0, "chair", 0.8, [3, 2, 16, 12], "test-yolo"),
            (1, "bottle", 0.95, [1.25, 1, 9, 11], "yolo"),
        ])
        self.assert_original_frame_intact()

    def test_no_detections_clears_prior_objects_and_keeps_ocr(self):
        self.process()
        self.detector.detect.return_value = []
        self.assertEqual(self.process(), 0)
        self.assertEqual(self.stored_detections(), [])
        self.assert_original_frame_intact()

    def test_repeated_processing_replaces_changed_results_without_duplicates(self):
        self.process()
        self.detector.detect.return_value = [CHAIR]
        self.assertEqual(self.process(), 1)
        self.assertEqual(self.process(), 1)
        self.assertEqual(self.stored_detections(), [(0, "chair", 0.8, [3, 2, 16, 12], "test-yolo")])
        self.assert_original_frame_intact()

    def test_missing_frame_is_rejected_before_inference(self):
        with self.assertRaises(ObjectFrameUnavailableError):
            self.process(frame_id="missing")
        self.detector.detect.assert_not_called()

    def test_missing_jpeg_is_rejected_and_keeps_frame_metadata(self):
        self.image_path.unlink()
        with self.assertRaisesRegex(ObjectFrameUnavailableError, "^Frame is unavailable for object detection$"):
            self.process()
        self.detector.detect.assert_not_called()
        self.assertEqual(self.stored_metadata(), self.original_metadata)
        self.assertEqual(self.stored_detections(), [])

    def test_unsafe_storage_keys_are_rejected(self):
        outside = self.root.parent / "outside.jpg"
        outside.write_bytes(self.jpeg)
        for key in (str(outside), "../outside.jpg", "..\\outside.jpg"):
            with self.subTest(key=key):
                with self.sessions.begin() as db:
                    db.get(Frame, self.saved.id).image_path = key
                with self.assertRaisesRegex(ObjectFrameUnavailableError, "^Frame is unavailable for object detection$"):
                    self.process()
        self.detector.detect.assert_not_called()
        self.assertEqual(outside.read_bytes(), self.jpeg)

    def test_corrupt_truncated_and_non_jpeg_files_are_rejected(self):
        for payload in (b"corrupt JPEG", self.jpeg[:-16], image_bytes(format="PNG")):
            with self.subTest(payload_size=len(payload)):
                self.image_path.write_bytes(payload)
                with self.assertRaisesRegex(object_frame_processor.ObjectFrameImageError, "Could not decode stored JPEG"):
                    self.process()
                self.assertEqual(self.image_path.read_bytes(), payload)
        self.detector.detect.assert_not_called()
        self.assertEqual(self.stored_metadata(), self.original_metadata)
        self.assertEqual(self.stored_detections(), [])

    def test_dimension_mismatch_is_rejected_before_inference(self):
        self.image_path.write_bytes(image_bytes((17, 12)))
        with self.assertRaisesRegex(object_frame_processor.ObjectFrameImageError, "dimensions do not match"):
            self.process()
        self.detector.detect.assert_not_called()
        self.assertEqual(self.stored_metadata(), self.original_metadata)

    def test_jpeg_over_pillow_pixel_limit_is_rejected_before_inference(self):
        with patch.object(Image, "MAX_IMAGE_PIXELS", 150), self.assertWarns(Image.DecompressionBombWarning):
            with self.assertRaisesRegex(object_frame_processor.ObjectFrameImageError, "pixel limit"):
                self.process()
        self.detector.detect.assert_not_called()

    def test_inference_failure_preserves_existing_results_ocr_and_jpeg(self):
        self.process()
        prior = self.stored_detections()
        self.detector.detect.side_effect = YOLOInferenceError("simulated inference failure")
        with self.assertRaises(YOLOInferenceError):
            self.process()
        self.assertEqual(self.stored_detections(), prior)
        self.assert_original_frame_intact()

    def test_persistence_failure_rolls_back_replacement_and_keeps_ocr_and_jpeg(self):
        self.process()
        prior = self.stored_detections()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TRIGGER reject_chair BEFORE INSERT ON frame_objects
                WHEN NEW.label = 'chair' BEGIN
                    SELECT RAISE(ABORT, 'simulated database failure');
                END
            """)
        self.detector.detect.return_value = [CHAIR]
        with self.assertRaisesRegex(ObjectStorageError, "^Could not save object detections$"):
            self.process()
        self.assertEqual(self.stored_detections(), prior)
        self.assert_original_frame_intact()

    def test_frame_deleted_during_inference_is_not_recreated(self):
        def delete_frame(_image):
            with self.sessions.begin() as db:
                db.delete(db.get(Frame, self.saved.id))
            return [BOTTLE]

        self.detector.detect.side_effect = delete_frame
        with self.assertRaises(ObjectFrameUnavailableError):
            self.process()
        self.assertEqual(self.stored_metadata(), (None, []))
        self.assertEqual(self.stored_detections(), [])
        self.assertEqual(self.image_path.read_bytes(), self.jpeg)

    def test_frame_expiring_during_inference_keeps_prior_results(self):
        self.process()
        prior = self.stored_detections()

        def advance_clock(_image):
            self.now = self.saved.expires_at
            return [CHAIR]

        self.detector.detect.side_effect = advance_clock
        with self.assertRaises(ObjectFrameUnavailableError):
            self.process()
        self.assertEqual(self.stored_detections(), prior)
        self.assert_original_frame_intact()

    def test_expired_and_unknown_expiry_are_rejected_before_inference(self):
        self.now = self.saved.expires_at
        with self.assertRaises(ObjectFrameUnavailableError):
            self.process()

        self.now = NOW
        with self.sessions.begin() as db:
            db.get(Frame, self.saved.id).expires_at = None
        with self.assertRaises(ObjectFrameUnavailableError):
            self.process()
        self.detector.detect.assert_not_called()
        self.assertEqual(self.stored_detections(), [])

    def test_jpeg_removed_during_inference_does_not_receive_results(self):
        def remove_jpeg(_image):
            self.image_path.unlink()
            return [BOTTLE]

        self.detector.detect.side_effect = remove_jpeg
        with self.assertRaises(ObjectFrameUnavailableError):
            self.process()
        self.assertEqual(self.stored_metadata(), self.original_metadata)
        self.assertEqual(self.stored_detections(), [])


if __name__ == "__main__":
    unittest.main()
