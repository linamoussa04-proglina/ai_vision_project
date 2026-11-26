import os
import stat
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_orphan_detector import _referenced_keys, detect_frame_orphans
    from models import Frame


class FrameOrphanDetectorTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.directory / "frames"
        self.root.mkdir()
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Frame.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        self.engine = engine
        self.minimum_age = timedelta(hours=1)
        self.now = datetime.now(timezone.utc) + 2 * self.minimum_age

    def write_jpeg(self, number):
        file = self.root / f"{number:032x}.jpg"
        file.write_bytes(b"stored JPEG contents")
        return file

    def add_frame(self, frame_id, key):
        with self.sessions.begin() as db:
            db.add(Frame(
                id=frame_id,
                image_path=key,
                captured_at=self.now.replace(tzinfo=None),
                expires_at=self.now + self.minimum_age,
            ))

    def scan(self, **overrides):
        options = {
            "session_factory": self.sessions,
            "storage_root": self.root,
            "batch_size": 2,
            "clock": lambda: self.now,
            "minimum_age": self.minimum_age,
        }
        return detect_frame_orphans(**(options | overrides))

    def test_referenced_jpeg_and_legacy_path_are_protected(self):
        direct = self.write_jpeg(1)
        legacy = self.write_jpeg(2)
        near_match = self.write_jpeg(3)
        self.add_frame("direct", direct.name)
        self.add_frame("legacy", f"stored_frames\\{legacy.name}")
        self.add_frame("near-match", f"stored_frames/prefix-{near_match.name}")
        report = self.scan()
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.referenced_jpegs, 2)
        self.assertEqual(report.orphan_candidates, 1)

    def test_unreferenced_old_jpeg_is_detected(self):
        image = self.write_jpeg(1)
        report = self.scan()
        self.assertEqual((report.referenced_jpegs, report.orphan_candidates), (0, 1))
        self.assertEqual(report.recent_unreferenced_jpegs, 0)
        self.assertNotIn(image.name, repr(report))
        self.assertNotIn(str(self.root), repr(report))

    def test_recently_created_file_is_not_an_orphan_even_with_old_modified_time(self):
        image = self.write_jpeg(1)
        recent_clock = datetime.now(timezone.utc)
        old_timestamp = (recent_clock - 3 * self.minimum_age).timestamp()
        os.utime(image, (old_timestamp, old_timestamp))
        report = self.scan(clock=lambda: recent_clock)
        self.assertEqual((report.orphan_candidates, report.recent_unreferenced_jpegs), (0, 1))

    def test_temporary_and_unsupported_entries_are_separate(self):
        (self.root / "tmpabcd.tmp").write_bytes(b"staging")
        (self.root / "legacy.jpg").write_bytes(b"unsupported key")
        directory = self.root / "nested"
        directory.mkdir()
        (directory / f"{1:032x}.jpg").write_bytes(b"never scanned")
        report = self.scan()
        self.assertEqual((report.temporary_files, report.suspicious_entries), (1, 2))
        self.assertEqual(report.orphan_candidates, 0)

    def test_symlink_is_not_followed(self):
        outside = self.directory / "outside.jpg"
        outside.write_bytes(b"outside")
        name = f"{1:032x}.jpg"
        link = self.root / name
        sessions = Mock()
        try:
            link.symlink_to(outside)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            entry = SimpleNamespace(
                name=name, stat=Mock(return_value=SimpleNamespace(st_mode=stat.S_IFLNK)),
            )
            entries = MagicMock()
            entries.__enter__.return_value = iter([entry])
            with patch("backend.frames.frame_orphan_detector.os.scandir", return_value=entries):
                report = self.scan(session_factory=sessions)
            entry.stat.assert_called_once_with(follow_symlinks=False)
        else:
            report = self.scan(session_factory=sessions)
            self.assertTrue(link.is_symlink())
        self.assertEqual((report.suspicious_entries, report.orphan_candidates), (1, 0))
        self.assertEqual(outside.read_bytes(), b"outside")
        sessions.assert_not_called()

    def test_linked_root_is_rejected_before_enumeration(self):
        with (
            patch.object(type(self.root), "lstat", autospec=True) as lstat,
            patch("backend.frames.frame_orphan_detector.os.scandir") as scandir,
        ):
            lstat.side_effect = lambda path: SimpleNamespace(
                st_mode=stat.S_IFLNK if path == self.root else stat.S_IFDIR,
            )
            report = self.scan()
        self.assertEqual(report.status, "storage_error")
        scandir.assert_not_called()

    def test_missing_storage_is_safe(self):
        sessions = Mock()
        report = self.scan(storage_root=self.root / "missing", session_factory=sessions)
        self.assertEqual((report.status, report.orphan_candidates), ("storage_missing", 0))
        sessions.assert_not_called()

    def test_database_failure_discards_partial_result_and_hides_details(self):
        self.write_jpeg(1)
        self.write_jpeg(2)
        failure = OperationalError("SELECT", (), OSError(str(self.root)))
        sessions = Mock(side_effect=[self.sessions(), failure])
        report = self.scan(batch_size=1, session_factory=sessions)
        self.assertEqual((report.status, report.orphan_candidates), ("database_error", 0))
        self.assertNotIn(str(self.root), repr(report))
        self.assertEqual(sessions.call_count, 2)

    def test_database_batches_are_bounded(self):
        for number in range(5):
            self.write_jpeg(number)
        sizes = []

        def observe(session_factory, keys):
            sizes.append(len(keys))
            return _referenced_keys(session_factory, keys)

        with patch("backend.frames.frame_orphan_detector._referenced_keys", side_effect=observe):
            report = self.scan(batch_size=2)
        self.assertEqual(sizes, [2, 2, 1])
        self.assertEqual(report.orphan_candidates, 5)

    def test_detector_does_not_delete_or_modify_files(self):
        image = self.write_jpeg(1)
        temporary = self.root / "tmpabcd.tmp"
        temporary.write_bytes(b"staging")
        before = {file.name: (file.read_bytes(), file.stat().st_mtime_ns) for file in self.root.iterdir()}
        self.assertEqual(self.scan().orphan_candidates, 1)
        after = {file.name: (file.read_bytes(), file.stat().st_mtime_ns) for file in self.root.iterdir()}
        self.assertEqual(before, after)
        self.assertTrue(image.is_file())

    def test_detector_only_reads_database_rows(self):
        image = self.write_jpeg(1)
        self.add_frame("referenced", image.name)
        statements = []

        def record(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        session = self.sessions()
        session.add(Frame(id="pending", image_path=image.name))
        event.listen(self.engine, "before_cursor_execute", record)
        try:
            self.assertEqual(self.scan(session_factory=lambda: session).referenced_jpegs, 1)
        finally:
            event.remove(self.engine, "before_cursor_execute", record)
        self.assertTrue(statements)
        self.assertTrue(all(statement.startswith("SELECT ") for statement in statements))
        with self.sessions() as db:
            self.assertEqual(db.execute(select(Frame.id, Frame.image_path)).all(), [("referenced", image.name)])

    def test_invalid_age_batch_size_and_clock_are_rejected(self):
        cases = (
            ({"minimum_age": timedelta(0)}, "Minimum file age"),
            ({"batch_size": 0}, "Batch size"),
            ({"clock": lambda: self.now.replace(tzinfo=None)}, "timezone-aware UTC"),
        )
        for options, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    self.scan(**options)
