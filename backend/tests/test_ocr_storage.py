import os
import sys
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_cleanup import cleanup_expired_frames
    from backend.enrichment.ocr_storage import (
        OCRDetection, OCRFrameUnavailableError, OCRStorageError, save_ocr_results,
    )
    from models import CameraSession, Frame, FrameText
    from backend.enrichment.ocr_processing import OCRResult


NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
EXPIRES = NOW + timedelta(hours=1)
BOX = ((0, 0), (13.5, 1), (15, 11), (1, 10))


class OCRStorageTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = directory / "frames"
        self.root.mkdir()
        self.image = self.root / "frame.jpg"
        with Image.new("RGB", (16, 12), "white") as image:
            image.save(self.image)
        self.jpeg = self.image.read_bytes()

        engine = create_engine(
            URL.create("sqlite", database=str(directory / "test.sqlite")),
            connect_args={"autocommit": False},
        )
        self.addCleanup(engine.dispose)

        @event.listens_for(engine, "connect")
        def enforce_foreign_keys(connection, _record):
            connection.autocommit = True
            try:
                connection.execute("PRAGMA foreign_keys=ON").close()
            finally:
                connection.autocommit = False

        Frame.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        with self.sessions.begin() as db:
            db.add(CameraSession(id="session", status="stopped", started_at=NOW.replace(tzinfo=None)))
            db.flush()
            db.add(Frame(
                id="frame", session_id="session", captured_at=NOW.replace(tzinfo=None),
                image_path="frame.jpg", width=16, height=12, expires_at=EXPIRES,
            ))

    def save(self, detections, *, frame_id="frame", now=NOW):
        with self.sessions() as db:
            return save_ocr_results(db, frame_id, detections, clock=lambda: now)

    def stored_results(self):
        with self.sessions() as db:
            summary = db.get(Frame, "frame").ocr_text
            rows = db.scalars(select(FrameText).order_by(FrameText.detection_index)).all()
            return summary, [
                (row.detection_index, row.text, row.confidence, row.bounding_box, row.language)
                for row in rows
            ]

    def test_saves_one_detection_from_ocr_processor(self):
        self.assertEqual(self.save([OCRResult("Exit", 0.95, BOX)]), 1)
        self.assertEqual(self.stored_results(), (
            "Exit", [(0, "Exit", 0.95, [list(point) for point in BOX], None)],
        ))
        self.assertEqual(self.image.read_bytes(), self.jpeg)

    def test_multiple_detections_preserve_order_accented_text_and_boxes(self):
        second_box = ((1, 1), (4, 1), (4, 3.25), (1, 3.25))
        detections = (
            OCRDetection("  Entrée  ", 1, BOX, "fr-CA"),
            OCRDetection("du musée", 0, second_box, "fr"),
        )

        self.assertEqual(self.save(iter(detections)), 2)
        self.assertEqual(self.stored_results(), ("Entrée du musée", [
            (0, "Entrée", 1, [list(point) for point in BOX], "fr-CA"),
            (1, "du musée", 0, [list(point) for point in second_box], "fr"),
        ]))

    def test_empty_results_clear_previous_detections_and_store_empty_summary(self):
        self.save([OCRResult("Exit", 0.9, BOX)])
        self.assertEqual(self.save([]), 0)
        self.assertEqual(self.stored_results(), ("", []))

    def test_repeated_processing_replaces_results_without_duplicates(self):
        initial = [OCRResult("Old", 0.9, BOX), OCRResult("Old", 0.9, BOX)]
        replacement = [OCRResult("New", 0.8, BOX)]
        self.save(initial)
        with self.sessions() as db:
            for _ in range(2):
                self.assertEqual(save_ocr_results(db, "frame", replacement, clock=lambda: NOW), 1)
        self.assertEqual(self.stored_results(), (
            "New", [(0, "New", 0.8, [list(point) for point in BOX], None)],
        ))

    def test_invalid_confidence_is_rejected(self):
        for confidence in (-0.01, 1.01, float("nan"), float("inf"), "0.5", True):
            with self.subTest(confidence=confidence):
                with self.assertRaisesRegex(ValueError, "confidence"):
                    self.save([OCRResult("Exit", confidence, BOX)])
        self.assertEqual(self.stored_results(), (None, []))

    def test_invalid_boxes_are_rejected(self):
        bad_boxes = [BOX[:3], BOX + ((1, 1),)]
        bad_boxes += [(bad_point, *BOX[1:]) for bad_point in (
            (1,), (1, 2, 3), b"\x01\x02", {1: "x", 2: "y"}, ("1", 2), (True, 1),
            (float("nan"), 2), (1, float("inf")),
            (-(10**1000), 1), (-1, 0), (16, 0), (1, 12), (1, -1),
        )]
        for index, box in enumerate(bad_boxes):
            with self.subTest(case=index):
                with self.assertRaisesRegex(ValueError, "bounding box"):
                    self.save([OCRResult("Exit", 0.9, box)])
        self.assertEqual(self.stored_results(), (None, []))

    def test_invalid_text_and_language_are_rejected(self):
        for text in (None, "", " \t\n", "bad\0text", "\ud800"):
            with self.subTest(text=repr(text)):
                with self.assertRaisesRegex(ValueError, "OCR text"):
                    self.save([OCRResult(text, 0.9, BOX)])
        for language in ("", " fr", "fr_CA", "French", "fr-@!", "en-99", 123):
            with self.subTest(language=language):
                with self.assertRaisesRegex(ValueError, "OCR language"):
                    self.save([OCRDetection("Exit", 0.9, BOX, language)])

    def test_validation_failure_preserves_all_prior_results(self):
        self.save([OCRResult("Previous", 0.9, BOX)])
        previous = self.stored_results()
        with self.assertRaises(ValueError):
            self.save([OCRResult("Valid", 0.8, BOX), OCRResult("Invalid", -1, BOX)])
        self.assertEqual(self.stored_results(), previous)
        self.assertEqual(self.image.read_bytes(), self.jpeg)

    def test_missing_frame_is_rejected(self):
        with self.assertRaisesRegex(OCRFrameUnavailableError, "Frame is unavailable"):
            self.save([], frame_id="missing")
        self.assertEqual(self.stored_results(), (None, []))

    def test_expired_frame_at_and_after_cutoff_keeps_prior_results(self):
        self.save([OCRResult("Previous", 0.9, BOX)], now=EXPIRES - timedelta(microseconds=1))
        previous = self.stored_results()
        for now in (EXPIRES, EXPIRES + timedelta(seconds=1)):
            with self.subTest(now=now):
                with self.assertRaises(OCRFrameUnavailableError):
                    self.save([], now=now)
        self.assertEqual(self.stored_results(), previous)

    def test_frame_with_unknown_expiry_is_rejected(self):
        with self.sessions.begin() as db:
            db.get(Frame, "frame").expires_at = None
        with self.assertRaises(OCRFrameUnavailableError):
            self.save([OCRResult("Exit", 0.9, BOX)])

    def test_cleanup_before_write_does_not_recreate_frame_or_detections(self):
        self.save([OCRResult("Previous", 0.9, BOX)])
        result = cleanup_expired_frames(
            session_factory=self.sessions, storage_root=self.root, now=EXPIRES, batch_size=5,
        )
        self.assertEqual(result.deleted_frames, 1)

        with self.assertRaises(OCRFrameUnavailableError):
            self.save([OCRResult("Exit", 0.9, BOX)], now=EXPIRES)
        with self.sessions() as db:
            self.assertIsNone(db.get(Frame, "frame"))
            self.assertIsNone(db.scalar(select(FrameText.frame_id)))
        self.assertFalse(self.image.exists())

    def test_parent_disappearing_between_lookup_and_update_prevents_detection_writes(self):
        db = Mock()
        db.in_transaction.return_value = False
        db.begin.return_value = nullcontext()
        found = Mock()
        found.one_or_none.return_value = SimpleNamespace(width=16, height=12, expires_at=EXPIRES)
        db.execute.side_effect = [found, SimpleNamespace(rowcount=0)]

        with self.assertRaises(OCRFrameUnavailableError):
            save_ocr_results(db, "frame", [OCRResult("Exit", 0.9, BOX)], clock=lambda: NOW)

        self.assertEqual(db.execute.call_count, 2)
        db.add_all.assert_not_called()

    def test_database_insert_failure_rolls_back_summary_and_detections(self):
        self.save([OCRResult("Previous", 0.9, BOX)])
        previous = self.stored_results()
        with self.sessions.begin() as db:
            db.connection().exec_driver_sql("""
                CREATE TRIGGER reject_ocr_insert BEFORE INSERT ON frame_text
                WHEN NEW.text = 'Rejected' BEGIN
                    SELECT RAISE(ABORT, 'simulated database rejection');
                END
            """)

        with self.assertRaisesRegex(OCRStorageError, "^Could not save OCR results$"):
            self.save([OCRResult("Accepted", 0.8, BOX), OCRResult("Rejected", 0.8, BOX)])

        self.assertEqual(self.stored_results(), previous)
        self.assertEqual(self.image.read_bytes(), self.jpeg)

    def test_failure_before_commit_rolls_back_flushed_ocr_results(self):
        self.save([OCRResult("Previous", 0.9, BOX)])
        previous = self.stored_results()

        def reject_commit(db):
            db.flush()
            self.assertEqual(db.scalar(select(Frame.ocr_text)), "Replacement")
            self.assertEqual(db.scalar(select(FrameText.text)), "Replacement")
            raise SQLAlchemyError("simulated pre-commit failure")

        with self.sessions() as db:
            event.listen(db, "before_commit", reject_commit, once=True)
            with self.assertRaises(OCRStorageError):
                save_ocr_results(db, "frame", [OCRResult("Replacement", 0.8, BOX)], clock=lambda: NOW)
            self.assertFalse(db.in_transaction())
        self.assertEqual(self.stored_results(), previous)
        self.assertEqual(self.image.read_bytes(), self.jpeg)

    def test_parent_lookup_uses_postgresql_row_lock_and_compiles_for_sqlite(self):
        db = Mock()
        db.in_transaction.return_value = False
        db.begin.return_value = nullcontext()
        db.execute.return_value.one_or_none.return_value = None
        with self.assertRaises(OCRFrameUnavailableError):
            save_ocr_results(db, "frame", [], clock=lambda: NOW)

        statement = db.execute.call_args.args[0]
        self.assertIn("FOR UPDATE", str(statement.compile(dialect=postgresql.dialect())))
        self.assertNotIn("FOR UPDATE", str(statement.compile(dialect=sqlite.dialect())))


if __name__ == "__main__":
    unittest.main()
