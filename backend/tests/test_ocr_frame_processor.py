import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.enrichment import ocr_frame_processor
    from backend.enrichment.object_detection import YOLODetector
    from backend.enrichment.object_frame_processor import process_stored_object_frame
    from backend.enrichment.ocr_preprocessing import OCRPreprocessor
    from backend.frames.frame_storage import save_raw_frame
    from models import CameraSession, Frame, FrameText
    from backend.enrichment.ocr_processing import OCRProcessingError, OCRProcessor
    from backend.enrichment.ocr_storage import OCRFrameUnavailableError, OCRStorageError


NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
RETENTION = timedelta(hours=1)
BOX = [[1, 1], [8, 1], [8, 7], [1, 7]]
SECOND_BOX = [[1, 8], [12, 8], [12, 11], [1, 11]]


def image_bytes(*, size=(16, 12), format="JPEG"):
    with Image.new("RGB", size, (240, 40, 10)) as image, BytesIO() as buffer:
        image.save(buffer, format=format)
        return buffer.getvalue()


class OCRFrameProcessorTests(unittest.TestCase):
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
            retention=RETENTION,
        ))
        self.image = self.root / self.saved.storage_reference
        self.now = NOW
        self.reader = Mock()
        self.reader.readtext.return_value = [(BOX, "Exit", 0.95)]
        self.processor = OCRProcessor(reader=self.reader)

    def process(self, **overrides):
        arguments = {
            "frame_id": self.saved.id, "storage_root": self.root, "session_factory": self.sessions,
            "processor": self.processor, "clock": lambda: self.now,
        }
        return ocr_frame_processor.process_stored_frame(**(arguments | overrides))

    def stored_results(self):
        with self.sessions() as db:
            frame = db.get(Frame, self.saved.id)
            detections = db.scalars(select(FrameText).order_by(FrameText.detection_index)).all()
            return frame, [
                (row.frame_id, row.detection_index, row.text, row.confidence, row.bounding_box)
                for row in detections
            ]

    def set_frame_fields(self, **fields):
        with self.sessions.begin() as db:
            frame = db.get(Frame, self.saved.id)
            for field, value in fields.items():
                setattr(frame, field, value)

    def test_recognizes_stored_jpeg_and_persists_detection(self):
        def recognize(pixels, *, detail):
            self.assertEqual(self.engine.pool.checkedout(), 0)
            self.assertEqual(pixels.shape, (12, 16, 3))
            self.assertEqual(detail, 1)
            for actual, expected in zip(pixels[0, 0], (10, 40, 240), strict=True):
                self.assertAlmostEqual(int(actual), expected, delta=5)
            return [(BOX, "Exit", 0.95)]

        self.reader.readtext.side_effect = recognize
        self.assertEqual(self.process(), 1)

        frame, detections = self.stored_results()
        self.assertEqual(frame.ocr_text, "Exit")
        self.assertEqual(detections, [(self.saved.id, 0, "Exit", 0.95, BOX)])
        self.assertEqual(self.image.read_bytes(), self.jpeg)
        self.assertEqual(self.engine.pool.checkedout(), 0)

    def test_persists_multiple_accented_detections_in_order(self):
        self.reader.readtext.return_value = [(BOX, "Entrée", 0.91), (SECOND_BOX, "du musée", 0.8)]

        self.assertEqual(self.process(), 2)

        frame, detections = self.stored_results()
        self.assertEqual(frame.ocr_text, "Entrée du musée")
        self.assertEqual(detections, [
            (self.saved.id, 0, "Entrée", 0.91, BOX), (self.saved.id, 1, "du musée", 0.8, SECOND_BOX),
        ])

    def test_only_reliable_nonblank_detections_are_written_to_both_tables(self):
        self.reader.readtext.return_value = [
            (BOX, "p", 0.335),
            (BOX, "  ", 0.99),
            (BOX, "Entrée", 0.82),
            (SECOND_BOX, "204", 0.65),
        ]
        self.assertEqual(self.process(), 2)
        self.reader.readtext.assert_called_once()
        frame, detections = self.stored_results()
        self.assertEqual(frame.ocr_text, "Entrée 204")
        self.assertEqual([row[2] for row in detections], ["Entrée", "204"])

    def test_preprocessing_is_private_to_ocr_and_recognizes_once(self):
        with Image.new("RGB", (16, 12), (30, 24, 18)) as source, BytesIO() as buffer:
            source.save(buffer, format="JPEG")
            self.jpeg = buffer.getvalue()
        self.image.write_bytes(self.jpeg)
        with Image.open(BytesIO(self.jpeg)) as original:
            expected_bgr = np.asarray(original)[:, :, ::-1]

        self.assertEqual(self.process(preprocessor=OCRPreprocessor()), 1)
        self.reader.readtext.assert_called_once()
        actual = self.reader.readtext.call_args.args[0]
        self.assertEqual(actual.shape, expected_bgr.shape)
        self.assertTrue(np.all(actual > expected_bgr))
        self.assertEqual(self.stored_results()[1][0][-1], BOX)

        model = Mock()
        result = Mock(orig_shape=(12, 16))
        for property_name in ("cls", "conf", "xyxy"):
            getattr(result.boxes, property_name).tolist.return_value = []
        model.predict.return_value = [result]
        self.assertEqual(process_stored_object_frame(
            frame_id=self.saved.id, storage_root=self.root, session_factory=self.sessions,
            detector=YOLODetector(model), clock=lambda: self.now,
        ), 0)
        model.predict.assert_called_once()
        np.testing.assert_array_equal(model.predict.call_args.kwargs["source"], expected_bgr)
        self.assertEqual(self.image.read_bytes(), self.jpeg)

    def test_no_text_clears_prior_results_and_stores_empty_summary(self):
        self.process()
        self.reader.readtext.return_value = []
        self.assertEqual(self.process(), 0)
        frame, detections = self.stored_results()
        self.assertEqual(frame.ocr_text, "")
        self.assertEqual(detections, [])

    def test_missing_frame_is_rejected_before_recognition(self):
        with self.assertRaises(OCRFrameUnavailableError):
            self.process(frame_id="missing")
        self.reader.readtext.assert_not_called()

    def test_missing_jpeg_is_rejected_without_losing_frame(self):
        self.image.unlink()
        with self.assertRaisesRegex(OCRFrameUnavailableError, "^Frame is unavailable for OCR$"):
            self.process()
        self.reader.readtext.assert_not_called()
        frame, detections = self.stored_results()
        self.assertIsNone(frame.ocr_text)
        self.assertEqual(detections, [])

    def test_absolute_and_traversal_keys_are_rejected_before_recognition(self):
        outside = self.root.parent / "outside.jpg"
        outside.write_bytes(self.jpeg)
        for key in (str(outside), "../outside.jpg", "..\\outside.jpg"):
            with self.subTest(key=key):
                self.set_frame_fields(image_path=key)
                with self.assertRaisesRegex(OCRFrameUnavailableError, "^Frame is unavailable for OCR$"):
                    self.process()
        self.reader.readtext.assert_not_called()
        self.assertEqual(outside.read_bytes(), self.jpeg)

    def test_image_removed_between_resolution_and_open_is_unavailable(self):
        open_jpeg = ocr_frame_processor.open_private_jpeg

        def remove_before_open(path):
            self.image.unlink()
            return open_jpeg(path)

        with patch.object(ocr_frame_processor, "open_private_jpeg", side_effect=remove_before_open):
            with self.assertRaisesRegex(OCRFrameUnavailableError, "^Frame is unavailable for OCR$"):
                self.process()
        self.reader.readtext.assert_not_called()

    def test_corrupt_truncated_and_non_jpeg_images_are_rejected(self):
        cases = {"corrupt": b"invalid JPEG", "truncated": self.jpeg[:-16], "PNG": image_bytes(format="PNG")}
        for label, payload in cases.items():
            with self.subTest(label=label):
                self.image.write_bytes(payload)
                with self.assertRaisesRegex(ocr_frame_processor.OCRFrameImageError, "^Could not decode stored JPEG$"):
                    self.process()
                self.assertEqual(self.image.read_bytes(), payload)
        self.reader.readtext.assert_not_called()
        frame, detections = self.stored_results()
        self.assertIsNone(frame.ocr_text)
        self.assertEqual(detections, [])

    def test_jpeg_with_mismatched_dimensions_is_rejected(self):
        self.image.write_bytes(image_bytes(size=(17, 12)))
        with self.assertRaisesRegex(ocr_frame_processor.OCRFrameImageError, "dimensions do not match"):
            self.process()
        self.reader.readtext.assert_not_called()

    def test_jpeg_over_pillow_pixel_limit_is_rejected_before_inference(self):
        with patch.object(Image, "MAX_IMAGE_PIXELS", 150), self.assertWarns(Image.DecompressionBombWarning):
            with self.assertRaisesRegex(ocr_frame_processor.OCRFrameImageError, "pixel limit"):
                self.process()
        self.reader.readtext.assert_not_called()

    def test_recognition_failure_preserves_prior_results_and_image(self):
        self.process()
        self.reader.readtext.side_effect = RuntimeError("simulated recognition failure")
        with self.assertRaises(OCRProcessingError):
            self.process()
        self.assert_prior_results_intact()

    def test_database_failure_rolls_back_replacement_and_preserves_image(self):
        self.process()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TRIGGER reject_ocr_replace BEFORE INSERT ON frame_text
                BEGIN SELECT RAISE(ABORT, 'simulated database rejection'); END
            """)
        self.reader.readtext.return_value = [(BOX, "Replacement", 0.9)]
        with self.assertRaisesRegex(OCRStorageError, "^Could not save OCR results$"):
            self.process()
        self.assert_prior_results_intact()

    def test_frame_deleted_during_recognition_is_not_recreated(self):
        def delete_frame(_pixels, *, detail):
            self.assertEqual(self.engine.pool.checkedout(), 0)
            with self.sessions.begin() as db:
                db.delete(db.get(Frame, self.saved.id))
            return [(BOX, "Exit", 0.95)]

        self.reader.readtext.side_effect = delete_frame
        with self.assertRaises(OCRFrameUnavailableError):
            self.process()
        self.assertEqual(self.stored_results(), (None, []))
        self.assertEqual(self.image.read_bytes(), self.jpeg)

    def test_jpeg_removed_during_recognition_does_not_receive_results(self):
        def remove_image(_pixels, *, detail):
            self.image.unlink()
            return [(BOX, "Exit", 0.95)]

        self.reader.readtext.side_effect = remove_image
        with self.assertRaises(OCRFrameUnavailableError):
            self.process()
        frame, detections = self.stored_results()
        self.assertIsNone(frame.ocr_text)
        self.assertEqual(detections, [])

    def test_expired_or_unknown_expiry_frame_is_rejected_before_recognition(self):
        self.now = self.saved.expires_at
        with self.assertRaises(OCRFrameUnavailableError):
            self.process()
        self.now = NOW
        self.set_frame_fields(expires_at=None)
        with self.assertRaises(OCRFrameUnavailableError):
            self.process()
        self.reader.readtext.assert_not_called()

    def test_frame_expiring_during_inference_does_not_receive_results(self):
        def advance_clock(_pixels, *, detail):
            self.now = self.saved.expires_at
            return [(BOX, "Exit", 0.95)]

        self.reader.readtext.side_effect = advance_clock
        with self.assertRaises(OCRFrameUnavailableError):
            self.process()
        frame, detections = self.stored_results()
        self.assertIsNone(frame.ocr_text)
        self.assertEqual(detections, [])
        self.assertEqual(self.image.read_bytes(), self.jpeg)

    def test_repeat_processing_replaces_results_without_duplicates(self):
        self.process()
        self.reader.readtext.return_value = [(SECOND_BOX, "Sortie", 0.8)]
        self.assertEqual(self.process(), 1)
        self.assertEqual(self.process(), 1)
        frame, detections = self.stored_results()
        self.assertEqual(frame.ocr_text, "Sortie")
        self.assertEqual(detections, [(self.saved.id, 0, "Sortie", 0.8, SECOND_BOX)])

    def assert_prior_results_intact(self):
        frame, detections = self.stored_results()
        self.assertEqual(frame.ocr_text, "Exit")
        self.assertEqual(detections, [(self.saved.id, 0, "Exit", 0.95, BOX)])
        self.assertEqual(self.image.read_bytes(), self.jpeg)


if __name__ == "__main__":
    unittest.main()
