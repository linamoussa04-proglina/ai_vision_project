"""Exercise frame storage with a temporary directory and isolated SQLite."""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_storage import FrameStorageError, save_raw_frame
    from models import CameraSession, Frame


class FrameStorageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.storage_root = root / "frames"
        self.storage_root.mkdir()
        engine = create_engine(f"sqlite:///{(root / 'test.sqlite').as_posix()}")
        self.addCleanup(engine.dispose)
        Frame.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        with self.sessions.begin() as db:
            db.add(CameraSession(id="camera-session", status="active"))

        with Image.new("RGB", (8, 6)) as image, BytesIO() as buffer:
            image.save(buffer, format="JPEG")
            self.jpeg = buffer.getvalue()
        self.captured_at = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        self.retention = timedelta(hours=3)

    async def save(self, **overrides):
        arguments = {
            "session_id": "camera-session",
            "captured_at": self.captured_at,
            "jpeg_bytes": self.jpeg,
            "width": 8,
            "height": 6,
            "session_factory": self.sessions,
            "storage_root": self.storage_root,
            "retention": self.retention,
        }
        return await save_raw_frame(**(arguments | overrides))

    def assert_nothing_saved(self):
        self.assertEqual(list(self.storage_root.iterdir()), [])
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(Frame.id)))

    async def test_valid_jpeg_creates_file_and_row(self):
        saved = await self.save()
        self.assertEqual((self.storage_root / saved.storage_reference).read_bytes(), self.jpeg)
        self.assertEqual(saved.captured_at, self.captured_at)
        self.assertEqual(saved.expires_at, self.captured_at + self.retention)
        with self.sessions() as db:
            row = db.get(Frame, saved.id)
            self.assertIsNotNone(row)
            self.assertEqual(row.session_id, saved.session_id)
            self.assertEqual(row.image_path, saved.storage_reference)
            self.assertEqual((row.width, row.height), (8, 6))
            self.assertEqual(row.captured_at, saved.captured_at.replace(tzinfo=None))
            self.assertEqual(row.expires_at.replace(tzinfo=timezone.utc), saved.expires_at)

    async def test_invalid_jpeg_creates_neither_file_nor_row(self):
        with self.assertRaises(ValueError):
            await self.save(jpeg_bytes=b"invalid image")
        self.assert_nothing_saved()

    async def test_inactive_session_is_rejected(self):
        with self.sessions.begin() as db:
            db.get(CameraSession, "camera-session").status = "stopped"
        with self.assertRaisesRegex(ValueError, "must exist and be active"):
            await self.save()
        self.assert_nothing_saved()

    async def test_disk_failure_leaves_no_row_or_temporary_file(self):
        with patch.object(Path, "replace", side_effect=OSError(str(self.storage_root))):
            with self.assertRaisesRegex(FrameStorageError, "^Could not write frame JPEG$"):
                await self.save()
        self.assert_nothing_saved()

    async def test_definite_database_failure_removes_file(self):
        db = self.sessions()
        flush = db.flush
        written = []

        def fail_frame_insert(*args, **kwargs):
            if db.new:
                written.extend(image.read_bytes() for image in self.storage_root.iterdir())
                raise RuntimeError("insert failed")
            return flush(*args, **kwargs)

        with patch.object(db, "flush", side_effect=fail_frame_insert):
            with self.assertRaisesRegex(FrameStorageError, "Could not write frame metadata"):
                await self.save(session_factory=lambda: db)
        self.assertEqual(written, [self.jpeg])
        self.assert_nothing_saved()

    async def test_ambiguous_commit_preserves_the_committed_file(self):
        db = self.sessions()
        commit = db.commit

        def commit_then_raise():
            commit()
            raise RuntimeError("commit acknowledgement lost")

        with patch.object(db, "commit", side_effect=commit_then_raise):
            factory = Mock(side_effect=[db, self.sessions()])
            with self.assertRaisesRegex(FrameStorageError, "Frame was saved but commit acknowledgement failed"):
                await self.save(session_factory=factory)
            self.assertEqual(factory.call_count, 2)
        with self.sessions() as check:
            reference = check.scalar(select(Frame.image_path))
        self.assertIsNotNone(reference)
        self.assertEqual((self.storage_root / reference).read_bytes(), self.jpeg)

    async def test_unverifiable_commit_preserves_file_for_reconciliation(self):
        db = self.sessions()
        reader = self.sessions()
        private_detail = f"private-driver-detail {self.storage_root}"
        factory = Mock(side_effect=[db, reader])
        with (
            patch.object(db, "commit", side_effect=RuntimeError(private_detail)),
            patch.object(reader, "scalar", side_effect=RuntimeError(private_detail)) as lookup,
        ):
            with self.assertRaisesRegex(FrameStorageError, "Frame commit outcome is uncertain") as raised:
                await self.save(session_factory=factory)
        lookup.assert_called_once()
        self.assertNotIn(private_detail, str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)
        image, = self.storage_root.iterdir()
        self.assertEqual(image.read_bytes(), self.jpeg)

    async def test_commit_and_rollback_failure_preserve_jpeg(self):
        db = self.sessions()
        with (
            patch.object(db, "commit", side_effect=RuntimeError("commit failed")),
            patch.object(db, "rollback", side_effect=RuntimeError("rollback failed")),
        ):
            with self.assertRaisesRegex(FrameStorageError, "Frame commit outcome is uncertain"):
                await self.save(session_factory=lambda: db)
        image, = self.storage_root.iterdir()
        self.assertEqual(image.read_bytes(), self.jpeg)
