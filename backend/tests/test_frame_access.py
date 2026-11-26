import stat
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from sqlalchemy import Column, DateTime, MetaData, Table, create_engine, select

from backend.frames.frame_access import available_frame_path, is_expired, resolve_private_jpeg


class FrameAccessTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.directory / "stored_frames"
        self.root.mkdir()
        self.now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        self.key = f"{1:032x}.jpg"
        self.image = self.root / self.key
        with Image.new("RGB", (8, 6)) as image:
            image.save(self.image, format="JPEG")

    def available(self, **overrides):
        arguments = {
            "storage_root": self.root,
            "storage_key": self.key,
            "expires_at": self.now + timedelta(seconds=1),
            "clock": lambda: self.now,
        }
        return available_frame_path(**(arguments | overrides))

    def test_unexpired_frame_is_available(self):
        self.assertEqual(self.available(), self.image.resolve())

    def test_expired_frame_is_unavailable_even_if_file_exists(self):
        self.assertIsNone(self.available(expires_at=self.now - timedelta(seconds=1)))
        self.assertTrue(self.image.is_file())

    def test_null_expiration_is_unavailable(self):
        self.assertIsNone(self.available(expires_at=None))

    def test_missing_file_is_unavailable(self):
        self.assertIsNone(self.available(storage_key="missing.jpg"))

    def test_absolute_storage_keys_are_rejected(self):
        for key in (str(self.image), "/var/private/frame.jpg", "C:\\frames\\frame.jpg"):
            with self.subTest(key=key):
                self.assertIsNone(self.available(storage_key=key))

    def test_traversal_keys_are_rejected(self):
        for key in ("../outside.jpg", "..\\outside.jpg", f"nested/../{self.key}"):
            with self.subTest(key=key):
                self.assertIsNone(self.available(storage_key=key))

    def test_symlink_escape_is_rejected(self):
        outside = self.directory / "outside.jpg"
        outside.write_bytes(self.image.read_bytes())
        link = self.root / "link.jpg"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            # Windows can forbid creating symlinks for unprivileged tests.
            with patch.object(type(link), "lstat", return_value=SimpleNamespace(st_mode=stat.S_IFLNK)):
                result = self.available(storage_key=link.name)
        else:
            result = self.available(storage_key=link.name)
        self.assertIsNone(result)

    def test_malformed_storage_keys_and_directories_are_rejected(self):
        directory = self.root / "directory.jpg"
        directory.mkdir()
        keys = (None, "", "frame.jpg:stream", "frame.png", "frame.jpg ", "NUL.jpg", "frame\x00.jpg", directory.name)
        for key in keys:
            with self.subTest(key=key):
                self.assertIsNone(self.available(storage_key=key))

    def test_windows_reparse_point_is_unavailable_even_if_marked_regular(self):
        info = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with patch.object(type(self.image), "lstat", return_value=info):
            self.assertIsNone(self.available())

    def test_key_is_resolved_only_under_configured_root(self):
        other_root = self.directory / "other_frames"
        other_root.mkdir()
        self.assertIsNone(self.available(storage_root=other_root))
        self.assertEqual(
            resolve_private_jpeg(storage_root=self.root, storage_key=self.key),
            self.image.resolve(),
        )

    def test_expiration_boundary_for_sqlite_and_postgresql_timestamps(self):
        metadata = MetaData()
        frames = Table("frames", metadata, Column("expires_at", DateTime(timezone=True)))
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with engine.begin() as connection:
            metadata.create_all(connection)
            connection.execute(frames.insert().values(expires_at=self.now))
            sqlite_expiry = connection.scalar(select(frames.c.expires_at))
        self.assertIsNone(sqlite_expiry.tzinfo)

        offset = timezone(timedelta(hours=2))
        for expires_at in (sqlite_expiry, self.now.astimezone(offset)):
            with self.subTest(expires_at=expires_at):
                self.assertTrue(is_expired(expires_at, clock=lambda: self.now))
                self.assertIsNone(self.available(expires_at=expires_at))
                just_before = self.now - timedelta(microseconds=1)
                self.assertEqual(
                    self.available(expires_at=expires_at, clock=lambda: just_before),
                    self.image.resolve(),
                )

    def test_filesystem_errors_are_reported_as_unavailable_without_paths(self):
        with patch.object(type(self.image), "lstat", side_effect=PermissionError(str(self.image))):
            self.assertIsNone(self.available())
        with self.assertRaisesRegex(ValueError, "^Frame access clock must return a timezone-aware UTC timestamp$"):
            self.available(clock=lambda: self.now.replace(tzinfo=None))
