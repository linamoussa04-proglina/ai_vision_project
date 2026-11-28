import os
import stat
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_cleanup import cleanup_expired_frames
    from models import CameraSession, Frame


class FrameCleanupTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.directory / "frames"
        self.root.mkdir()
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Frame.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        self.now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        self.expired = self.now - timedelta(seconds=1)

    def add_frame(self, frame_id, expires_at, *, key=None, session_id=None):
        with self.sessions.begin() as db:
            db.add(Frame(
                id=frame_id,
                expires_at=expires_at,
                image_path=key if key is not None else f"{frame_id}.jpg",
                session_id=session_id,
                captured_at=self.expired.replace(tzinfo=None),
            ))

    def write_file(self, filename):
        file = self.root / filename
        file.write_bytes(b"frame contents")
        return file

    def frame_ids(self):
        with self.sessions() as db:
            return set(db.scalars(select(Frame.id)))

    def clean(self, **overrides):
        options = {
            "session_factory": self.sessions, "storage_root": self.root,
            "now": self.now, "batch_size": 10,
        }
        return cleanup_expired_frames(**(options | overrides))

    def test_expired_frames_are_deleted_including_the_expiration_boundary(self):
        self.add_frame("expired", self.expired)
        self.add_frame("boundary", self.now)
        files = (self.write_file("expired.jpg"), self.write_file("boundary.jpg"))
        result = self.clean()
        self.assertEqual((result.deleted_frames, result.missing_files, result.failures), (2, 0, ()))
        self.assertFalse(any(file.exists() for file in files))
        self.assertEqual(self.frame_ids(), set())

    def test_unexpired_legacy_and_active_session_frames_remain(self):
        with self.sessions.begin() as db:
            db.add(CameraSession(id="active", status="active", started_at=self.expired.replace(tzinfo=None)))
        self.add_frame("unexpired", self.now + timedelta(seconds=1))
        self.add_frame("legacy", None)
        self.add_frame("in-use", self.expired, session_id="active")
        ids = {"unexpired", "legacy", "in-use"}
        files = [self.write_file(f"{frame_id}.jpg") for frame_id in ids]
        self.assertEqual(self.clean().deleted_frames, 0)
        self.assertEqual(self.frame_ids(), ids)
        self.assertTrue(all(file.exists() for file in files))

    def test_missing_file_is_safe_to_clean(self):
        self.add_frame("missing", self.expired)
        result = self.clean()
        self.assertEqual((result.deleted_frames, result.missing_files, result.failures), (1, 1, ()))
        self.assertEqual(self.frame_ids(), set())

    def test_path_traversal_is_rejected(self):
        outside = self.directory / "outside.jpg"
        outside.write_bytes(b"outside")
        self.add_frame("slash", self.expired, key="../outside.jpg")
        self.add_frame("backslash", self.expired, key="..\\outside.jpg")
        result = self.clean()
        self.assertEqual(result.deleted_frames, 0)
        self.assertEqual({failure.reason for failure in result.failures}, {"Unsafe JPEG storage key"})
        self.assertEqual({failure.frame_id for failure in result.failures}, {"slash", "backslash"})
        self.assertEqual(self.frame_ids(), {"slash", "backslash"})
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_absolute_and_drive_paths_are_rejected(self):
        outside = self.directory / "outside.jpg"
        outside.write_bytes(b"outside")
        self.add_frame("absolute", self.expired, key=str(outside))
        self.add_frame("windows", self.expired, key="C:\\outside.jpg")
        self.add_frame("drive-relative", self.expired, key="C:outside.jpg")
        result = self.clean()
        ids = {"absolute", "windows", "drive-relative"}
        self.assertEqual(result.deleted_frames, 0)
        self.assertEqual({failure.frame_id for failure in result.failures}, ids)
        self.assertEqual(self.frame_ids(), ids)
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_symlink_escape_is_rejected(self):
        outside = self.directory / "outside.jpg"
        outside.write_bytes(b"outside")
        link = self.root / "linked.jpg"
        self.add_frame("linked", self.expired)
        try:
            link.symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            # On Windows without symlink privilege, exercise symlink lstat metadata.
            with patch.object(type(link), "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFLNK)):
                result = self.clean()
        else:
            result = self.clean()
            self.assertTrue(link.is_symlink())
        self.assertEqual(result.deleted_frames, 0)
        self.assertEqual(result.failures[0].frame_id, "linked")
        self.assertEqual(self.frame_ids(), {"linked"})
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_unexpired_legacy_alias_protects_shared_image(self):
        image = self.write_file("shared.jpg")
        self.add_frame("expired", self.expired, key="shared.jpg")
        self.add_frame("unexpired", self.now + timedelta(hours=1), key=str(image))
        result = self.clean()
        self.assertEqual(result.deleted_frames, 0)
        self.assertEqual(result.failures[0].reason, "JPEG storage key is shared")
        self.assertEqual(self.frame_ids(), {"expired", "unexpired"})
        self.assertTrue(image.exists())

    def test_repeated_cleanup_is_safe(self):
        self.add_frame("expired", self.expired)
        self.write_file("expired.jpg")
        self.assertEqual(self.clean().deleted_frames, 1)
        repeated = self.clean()
        self.assertEqual((repeated.deleted_frames, repeated.missing_files, repeated.failures), (0, 0, ()))
        self.assertEqual(self.frame_ids(), set())

    def test_database_failure_rolls_back_and_retains_row_for_retry(self):
        self.add_frame("expired", self.expired)
        image = self.write_file("expired.jpg")

        def fail_commit(_session):
            raise SQLAlchemyError("simulated commit failure")

        event.listen(self.sessions, "before_commit", fail_commit, once=True)
        with self.assertRaisesRegex(SQLAlchemyError, "simulated commit failure"):
            self.clean()
        self.assertEqual(self.frame_ids(), {"expired"})
        self.assertFalse(image.exists())
        self.assertEqual(self.clean().missing_files, 1)
        self.assertEqual(self.frame_ids(), set())

    def test_filesystem_failure_preserves_file_and_row_for_retry(self):
        self.add_frame("expired", self.expired)
        image = self.write_file("expired.jpg")
        with patch.object(type(image), "unlink", side_effect=PermissionError("simulated denial")):
            result = self.clean()
        self.assertEqual(result.deleted_frames, 0)
        self.assertEqual(result.failures[0].reason, "Could not remove JPEG")
        self.assertEqual(self.frame_ids(), {"expired"})
        self.assertTrue(image.exists())
        self.assertEqual(self.clean().deleted_frames, 1)

    def test_batch_cursor_respects_limit_and_moves_past_failed_rows(self):
        self.add_frame("a", self.expired, key="../outside.jpg")
        self.add_frame("b", self.expired)
        self.add_frame("c", self.expired)
        first = self.clean(batch_size=1)
        self.assertEqual((first.next_cursor, first.deleted_frames), ("a", 0))
        self.assertEqual([failure.frame_id for failure in first.failures], ["a"])

        second = self.clean(batch_size=1, after_id=first.next_cursor)
        self.assertEqual((second.next_cursor, second.deleted_frames), ("b", 1))
        self.assertEqual(self.frame_ids(), {"a", "c"})

        last = self.clean(batch_size=2, after_id=second.next_cursor)
        self.assertEqual((last.next_cursor, last.deleted_frames), (None, 1))
        self.assertEqual(self.frame_ids(), {"a"})
