import os
import sys
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_cleanup import cleanup_expired_frames
    from backend.enrichment.object_storage import ObjectFrameUnavailableError, ObjectStorageError, save_object_results
    from models import CameraSession, Frame, FrameObject
    from backend.enrichment.object_detection import ObjectDetection


NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
EXPIRES = NOW + timedelta(hours=1)
BOX = (1.25, 2, 9, 11.5)
FULL_BOX = (0, 0, 16, 12)


class ObjectStorageTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = directory / "frames"
        self.root.mkdir()
        self.image = self.root / "frame.jpg"
        with Image.new("RGB", (16, 12), "white") as image:
            image.save(self.image)
        self.jpeg = self.image.read_bytes()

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
            db.add(CameraSession(id="session", status="stopped", started_at=NOW.replace(tzinfo=None)))
            db.flush()
            db.add(Frame(
                id="frame", session_id="session", captured_at=NOW.replace(tzinfo=None),
                image_path=self.image.name, width=16, height=12, expires_at=EXPIRES, ocr_text="Entry",
            ))

    def save(self, detections, *, frame_id="frame", now=NOW):
        with self.sessions() as db:
            return save_object_results(db, frame_id, detections, clock=lambda: now)

    def stored_results(self, frame_id="frame"):
        with self.sessions() as db:
            rows = db.scalars(select(FrameObject).where(
                FrameObject.frame_id == frame_id,
            ).order_by(FrameObject.detection_index)).all()
            return [(row.detection_index, row.label, row.confidence, row.bounding_box, row.detector) for row in rows]

    def assert_frame_intact(self):
        with self.sessions() as db:
            frame = db.get(Frame, "frame")
            self.assertEqual((frame.image_path, frame.width, frame.height), (self.image.name, 16, 12))
            self.assertEqual(frame.ocr_text, "Entry")
            self.assertEqual(frame.expires_at.replace(tzinfo=timezone.utc), EXPIRES)
        self.assertEqual(self.image.read_bytes(), self.jpeg)

    def test_one_object_round_trips_with_fractional_pixel_coordinates(self):
        self.assertEqual(self.save([ObjectDetection("bottle", 0.95, BOX)]), 1)
        self.assertEqual(self.stored_results(), [(0, "bottle", 0.95, list(BOX), "yolo")])
        self.assert_frame_intact()

    def test_multiple_detections_follow_input_order_and_accept_image_edges(self):
        detections = [ObjectDetection(" chair ", 1, FULL_BOX), ObjectDetection("bottle", 0, BOX, " model-v2 ")]

        self.assertEqual(self.save(iter(detections)), 2)
        self.assertEqual(self.stored_results(), [
            (0, "chair", 1, list(FULL_BOX), "yolo"), (1, "bottle", 0, list(BOX), "model-v2"),
        ])

    def test_empty_scan_clears_prior_results(self):
        self.save([ObjectDetection("bottle", 0.95, BOX)])
        self.assertEqual(self.save([]), 0)
        self.assertEqual(self.stored_results(), [])
        self.assert_frame_intact()

    def test_repeated_processing_does_not_create_duplicates(self):
        detections = [ObjectDetection("chair", 0.6, BOX), ObjectDetection("chair", 0.9, FULL_BOX)]
        with self.sessions() as db:
            for _ in range(2):
                self.assertEqual(save_object_results(db, "frame", detections, clock=lambda: NOW), 2)
        self.assertEqual(self.stored_results(), [
            (0, "chair", 0.6, list(BOX), "yolo"), (1, "chair", 0.9, list(FULL_BOX), "yolo"),
        ])

    def test_changed_results_replace_only_the_target_frame_detections(self):
        with self.sessions.begin() as db:
            db.add(Frame(id="other", width=16, height=12, expires_at=EXPIRES, captured_at=NOW.replace(tzinfo=None)))
        old = [ObjectDetection("chair", 0.7, BOX), ObjectDetection("bottle", 0.95, BOX)]
        self.save(old)
        self.save(old[:1], frame_id="other")
        other = self.stored_results("other")

        self.assertEqual(self.save([ObjectDetection("lamp", 0.8, FULL_BOX)]), 1)
        self.assertEqual(self.stored_results(), [(0, "lamp", 0.8, list(FULL_BOX), "yolo")])
        self.assertEqual(self.stored_results("other"), other)

    def test_invalid_labels_are_rejected(self):
        for label in (None, "", " \t\n", "bad\0label", "\ud800"):
            with self.subTest(label=repr(label)):
                with self.assertRaisesRegex(ValueError, "object label"):
                    self.save([ObjectDetection(label, 0.9, BOX)])
        self.assertEqual(self.stored_results(), [])

    def test_invalid_confidences_are_rejected(self):
        for confidence in (None, -0.1, 1.1, float("nan"), float("inf"), "0.8", True, 10**1000):
            with self.subTest(value_type=type(confidence)):
                with self.assertRaisesRegex(ValueError, "confidence"):
                    self.save([ObjectDetection("chair", confidence, BOX)])
        self.assertEqual(self.stored_results(), [])

    def test_malformed_and_out_of_frame_boxes_are_rejected(self):
        boxes = (
            None, BOX[:3], (*BOX, 1), ("1", 2, 9, 11.5), (0, True, 9, 11.5),
            (float("nan"), 2, 9, 11.5), (0, 2, float("inf"), 11.5),
            (-1, 2, 9, 11.5), (0, -1, 9, 11.5), (0, 2, 16.1, 11.5), (0, 2, 9, 12.1),
            (3, 2, 2, 11.5), (0, 8, 9, 7), (3, 2, 3, 11.5), (0, 2, 9, 2),
        )
        for box in boxes:
            with self.subTest(box=box):
                with self.assertRaisesRegex(ValueError, "bounding box"):
                    self.save([ObjectDetection("chair", 0.9, box)])
        self.assertEqual(self.stored_results(), [])

    def test_invalid_detector_identifiers_are_rejected(self):
        for detector in (None, "", " \t", 8, "bad\0detector", "\ud800", "x" * 33):
            with self.subTest(detector=repr(detector)):
                with self.assertRaisesRegex(ValueError, "detector identifier"):
                    self.save([ObjectDetection("chair", 0.9, BOX, detector)])
        self.assertEqual(self.stored_results(), [])

    def test_validation_failure_keeps_prior_results_and_frame(self):
        self.save([ObjectDetection("chair", 0.9, BOX)])
        previous = self.stored_results()
        with self.assertRaises(ValueError):
            self.save([ObjectDetection("new", 0.8, BOX), ObjectDetection("invalid", -1, BOX)])
        self.assertEqual(self.stored_results(), previous)
        self.assert_frame_intact()

    def test_missing_frame_is_unavailable_even_for_an_empty_scan(self):
        with self.assertRaisesRegex(ObjectFrameUnavailableError, "Frame is unavailable"):
            self.save([], frame_id="missing")
        self.assertEqual(self.stored_results("missing"), [])

    def test_expired_frame_is_unavailable_at_and_after_cutoff(self):
        self.save([ObjectDetection("chair", 0.9, BOX)], now=EXPIRES - timedelta(microseconds=1))
        previous = self.stored_results()
        for now in (EXPIRES, EXPIRES + timedelta(seconds=1)):
            with self.subTest(now=now):
                with self.assertRaises(ObjectFrameUnavailableError):
                    self.save([], now=now)
        self.assertEqual(self.stored_results(), previous)

    def test_frame_with_unknown_expiry_is_unavailable(self):
        with self.sessions.begin() as db:
            db.get(Frame, "frame").expires_at = None
        with self.assertRaises(ObjectFrameUnavailableError):
            self.save([ObjectDetection("chair", 0.9, BOX)])
        self.assertEqual(self.stored_results(), [])

    def test_frame_without_dimensions_cannot_receive_a_bounding_box(self):
        with self.sessions.begin() as db:
            db.get(Frame, "frame").width = None
        with self.assertRaisesRegex(ValueError, "Frame dimensions"):
            self.save([ObjectDetection("chair", 0.9, BOX)])

    def test_cleanup_before_persistence_cannot_recreate_frame_or_objects(self):
        self.save([ObjectDetection("chair", 0.9, BOX)])
        result = cleanup_expired_frames(
            session_factory=self.sessions, storage_root=self.root, now=EXPIRES, batch_size=1,
        )
        self.assertEqual(result.deleted_frames, 1)
        with self.assertRaises(ObjectFrameUnavailableError):
            self.save([ObjectDetection("lamp", 0.9, BOX)], now=EXPIRES)
        with self.sessions() as db:
            self.assertIsNone(db.get(Frame, "frame"))
        self.assertEqual(self.stored_results(), [])
        self.assertFalse(self.image.exists())

    def test_sqlite_write_lock_blocks_parent_delete_during_replacement(self):
        def detections():
            with self.sessions() as contender:
                contender.connection().exec_driver_sql("PRAGMA busy_timeout=0")
                contender.delete(contender.get(Frame, "frame"))
                with self.assertRaisesRegex(OperationalError, "database is locked"):
                    contender.flush()
            yield ObjectDetection("chair", 0.9, BOX)

        self.assertEqual(self.save(detections()), 1)
        self.assertEqual(self.stored_results(), [(0, "chair", 0.9, list(BOX), "yolo")])
        self.assert_frame_intact()

    def test_insert_failure_rolls_back_object_replacement(self):
        self.save([ObjectDetection("chair", 0.9, BOX)])
        previous = self.stored_results()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TRIGGER reject_object_insert BEFORE INSERT ON frame_objects
                WHEN NEW.label = 'rejected' BEGIN
                    SELECT RAISE(ABORT, 'simulated database rejection');
                END
            """)
        with self.assertRaisesRegex(ObjectStorageError, "^Could not save object detections$"):
            self.save([ObjectDetection("new", 0.8, BOX), ObjectDetection("rejected", 0.8, BOX)])
        self.assertEqual(self.stored_results(), previous)
        self.assert_frame_intact()

    def test_error_before_commit_rolls_back_flushed_replacement(self):
        self.save([ObjectDetection("chair", 0.9, BOX)])
        previous = self.stored_results()

        def reject_commit(db):
            db.flush()
            self.assertEqual(db.scalar(select(FrameObject.label)), "lamp")
            raise SQLAlchemyError("simulated pre-commit failure")

        with self.sessions() as db:
            event.listen(db, "before_commit", reject_commit, once=True)
            with self.assertRaises(ObjectStorageError):
                save_object_results(db, "frame", [ObjectDetection("lamp", 0.8, BOX)], clock=lambda: NOW)
            self.assertFalse(db.in_transaction())
        self.assertEqual(self.stored_results(), previous)
        self.assert_frame_intact()

    def test_postgresql_uses_row_lock_and_no_parent_update(self):
        db = Mock()
        db.in_transaction.return_value = False
        db.get_bind.return_value.dialect.name = "postgresql"
        db.begin.return_value = nullcontext()
        db.execute.return_value.one_or_none.return_value = None

        with self.assertRaises(ObjectFrameUnavailableError):
            save_object_results(db, "frame", [], clock=lambda: NOW)

        db.execute.assert_called_once()
        statement = db.execute.call_args.args[0]
        self.assertIn("FOR UPDATE", str(statement.compile(dialect=postgresql.dialect())))
        self.assertNotIn("FOR UPDATE", str(statement.compile(dialect=sqlite.dialect())))


if __name__ == "__main__":
    unittest.main()
