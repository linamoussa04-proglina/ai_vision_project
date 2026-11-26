"""Offline checks using SQLite execution and PostgreSQL SQL compilation only.

Driver recovery, PostgreSQL DDL execution, row locks, and concurrent visibility
still need tests on a dedicated PostgreSQL instance.
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

from PIL import Image
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateColumn, CreateIndex, CreateTable

from backend.frames.frame_access import is_expired

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    import migrate
    from backend.frames.frame_cleanup import cleanup_expired_frames
    from backend.frames.frame_storage import FrameStorageError, save_raw_frame
    from models import CameraSession, Frame, FrameObject, FrameText, User


REVISION_003 = "003_frame_metadata"
REVISION_004 = "004_frame_text"
REVISION_005 = "005_frame_objects"
FRAME_INDEX = "ix_frames_session_id_captured_at"
CAPTURED_AT = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
RETENTION = timedelta(hours=3)


def isolated_sqlite(test, directory):
    url = URL.create("sqlite", database=str(directory / "test.sqlite"))
    engine = create_engine(url, connect_args={"autocommit": False})
    test.addCleanup(engine.dispose)

    @event.listens_for(engine, "connect")
    def enforce_foreign_keys(connection, _record):
        # SQLite only accepts this PRAGMA outside a transaction.
        connection.autocommit = True
        try:
            cursor = connection.execute("PRAGMA foreign_keys=ON")
            cursor.close()
        finally:
            connection.autocommit = False

    return engine


class FrameTransactionSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.root = directory / "frames"
        self.root.mkdir()
        self.engine = isolated_sqlite(self, directory)
        Frame.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        with self.sessions.begin() as db:
            db.add(User(id="owner", created_at=CAPTURED_AT.replace(tzinfo=None)))
            db.flush()
            db.add(CameraSession(id="session", user_id="owner", started_at=CAPTURED_AT.replace(tzinfo=None)))
        with Image.new("RGB", (8, 6)) as image, BytesIO() as buffer:
            image.save(buffer, format="JPEG")
            self.jpeg = buffer.getvalue()

    def save(self, **overrides):
        arguments = {
            "session_id": "session", "captured_at": CAPTURED_AT, "jpeg_bytes": self.jpeg,
            "width": 8, "height": 6, "session_factory": self.sessions,
            "storage_root": self.root, "retention": RETENTION,
        }
        return save_raw_frame(**(arguments | overrides))

    def assert_nothing_saved(self):
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(Frame.id)))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_foreign_keys_are_enabled_and_reject_missing_session(self):
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one(), 1)
        with self.sessions() as db:
            db.add(Frame(id="invalid", session_id="missing", captured_at=CAPTURED_AT.replace(tzinfo=None)))
            with self.assertRaisesRegex(IntegrityError, "FOREIGN KEY constraint failed"):
                db.flush()
            db.rollback()
        self.assert_nothing_saved()

    def test_real_frame_insert_is_rolled_back_after_flush(self):
        with self.sessions() as db:
            db.add(Frame(id="rolled-back", session_id="session", captured_at=CAPTURED_AT.replace(tzinfo=None)))
            db.flush()
            self.assertEqual(db.connection().scalar(select(Frame.id)), "rolled-back")
            db.rollback()
        self.assert_nothing_saved()

    async def test_failed_flush_removes_written_jpeg_and_rolls_back(self):
        def invalidate_session(db, _context, _instances):
            frame, = db.new
            self.assertTrue((self.root / frame.image_path).is_file())
            frame.session_id = "missing"

        event.listen(self.sessions, "before_flush", invalidate_session, once=True)
        with self.assertRaisesRegex(FrameStorageError, "Could not write frame metadata") as raised:
            await self.save()
        self.assertIsInstance(raised.exception.__context__, IntegrityError)
        self.assert_nothing_saved()

    async def test_failed_commit_rolls_back_flushed_insert_and_retains_jpeg(self):
        def fail_commit(db):
            reference = db.connection().scalar(select(Frame.image_path))
            self.assertIsNotNone(reference)
            self.assertTrue((self.root / reference).is_file())
            raise RuntimeError("simulated pre-commit failure")

        event.listen(self.sessions, "before_commit", fail_commit, once=True)
        with self.assertRaisesRegex(FrameStorageError, "Frame commit outcome is uncertain"):
            await self.save()
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(Frame.id)))
        image, = self.root.iterdir()
        self.assertEqual(image.read_bytes(), self.jpeg)

    async def test_ambiguous_commit_preserves_jpeg_when_fresh_lookup_sees_row(self):
        db = self.sessions()
        commit = db.commit

        def commit_then_fail():
            commit()
            raise RuntimeError("simulated lost commit acknowledgement")

        factory = Mock(side_effect=[db, self.sessions()])
        with patch.object(db, "commit", side_effect=commit_then_fail):
            with self.assertRaisesRegex(FrameStorageError, "Frame was saved but commit acknowledgement failed"):
                await self.save(session_factory=factory)

        self.assertEqual(factory.call_count, 2)
        with self.sessions() as check:
            reference = check.scalar(select(Frame.image_path))
        self.assertIsNotNone(reference)
        self.assertEqual((self.root / reference).read_bytes(), self.jpeg)

    async def test_ambiguous_commit_must_preserve_jpeg_if_lookup_cannot_yet_see_row(self):
        writer = self.sessions()
        reader = self.sessions()
        commit = writer.commit

        def commit_then_fail():
            commit()
            raise RuntimeError("simulated lost commit acknowledgement")

        # A missing row observed during an unresolved commit is simulated here.
        # SQLite alone cannot reproduce PostgreSQL connection-loss timing.
        factory = Mock(side_effect=[writer, reader])
        with (
            patch.object(writer, "commit", side_effect=commit_then_fail),
            patch.object(reader, "scalar", return_value=None) as lookup,
        ):
            with self.assertRaisesRegex(FrameStorageError, "Frame commit outcome is uncertain"):
                await self.save(session_factory=factory)
        lookup.assert_called_once()
        with self.sessions() as db:
            reference = db.scalar(select(Frame.image_path))
        self.assertIsNotNone(reference)
        self.assertEqual((self.root / reference).read_bytes(), self.jpeg)

    async def test_utc_metadata_round_trips_through_sqlite_and_expires_at_boundary(self):
        saved = await self.save()
        with self.sessions() as db:
            row = db.get(Frame, saved.id)
            self.assertEqual((row.width, row.height), (8, 6))
            self.assertEqual(row.captured_at, CAPTURED_AT.replace(tzinfo=None))
            self.assertIsNone(row.expires_at.tzinfo)
            deadline = CAPTURED_AT + RETENTION
            self.assertEqual(row.expires_at.replace(tzinfo=timezone.utc), deadline)
            self.assertTrue(is_expired(row.expires_at, clock=lambda: deadline))
            self.assertFalse(is_expired(row.expires_at, clock=lambda: deadline - timedelta(microseconds=1)))

    async def test_writer_rejects_naive_and_non_utc_input(self):
        non_utc = timezone(timedelta(hours=2))
        for invalid in (CAPTURED_AT.replace(tzinfo=None), CAPTURED_AT.astimezone(non_utc)):
            with self.subTest(captured_at=invalid):
                with self.assertRaisesRegex(ValueError, "timezone-aware UTC"):
                    await self.save(captured_at=invalid)
        self.assert_nothing_saved()

    async def test_cleanup_rolls_back_a_delete_already_flushed_to_database(self):
        saved = await self.save()
        with self.sessions.begin() as db:
            db.get(CameraSession, "session").status = "stopped"

        def fail_after_delete(db, _context):
            self.assertIsNone(db.connection().scalar(select(Frame.id)))
            raise RuntimeError("simulated failure after delete")

        event.listen(self.sessions, "after_flush", fail_after_delete, once=True)
        options = {
            "session_factory": self.sessions, "storage_root": self.root,
            "now": saved.expires_at, "batch_size": 1,
        }
        with self.assertRaisesRegex(RuntimeError, "simulated failure after delete"):
            cleanup_expired_frames(**options)
        with self.sessions() as db:
            self.assertIsNotNone(db.get(Frame, saved.id))
        self.assertFalse((self.root / saved.storage_reference).exists())
        self.assertEqual(cleanup_expired_frames(**options).missing_files, 1)
        self.assert_nothing_saved()


class FrameMigrationSafetyTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.engine = isolated_sqlite(self, directory)

    def seed_revision_002(self):
        with self.engine.begin() as connection:
            User.__table__.create(connection)
            CameraSession.__table__.create(connection)
            connection.execute(text(
                "CREATE TABLE frames (id VARCHAR PRIMARY KEY, "
                "session_id VARCHAR REFERENCES camera_sessions(id), "
                "captured_at DATETIME, image_path VARCHAR, ocr_text TEXT)"
            ))
            connection.execute(User.__table__.insert(), {"id": "owner", "created_at": CAPTURED_AT.replace(tzinfo=None)})
            connection.execute(CameraSession.__table__.insert(), {
                "id": "session", "user_id": "owner", "started_at": CAPTURED_AT.replace(tzinfo=None),
            })
            connection.execute(text(
                "INSERT INTO frames (id, session_id, captured_at, image_path, ocr_text) "
                "VALUES ('legacy', 'session', '2026-11-19 12:00:00', 'stored_frames/legacy.jpg', 'sample')"
            ))
        with patch.object(migrate, "REVISIONS", migrate.REVISIONS[:2]):
            migrate.upgrade(self.engine)

    def revisions(self):
        with self.engine.connect() as connection:
            return connection.execute(text("SELECT version FROM schema_revisions ORDER BY version")).scalars().all()

    def assert_frame_schema(self):
        schema = inspect(self.engine)
        columns = {column["name"]: column for column in schema.get_columns("frames")}
        self.assertTrue(all(columns[name]["nullable"] for name in ("width", "height", "expires_at")))
        indexes = [index["column_names"] for index in schema.get_indexes("frames") if index["name"] == FRAME_INDEX]
        self.assertEqual(indexes, [["session_id", "captured_at"]])

    def test_revision_003_is_idempotent_on_fresh_install(self):
        migrate.upgrade(self.engine)
        migrate.upgrade(self.engine)
        self.assert_frame_schema()
        self.assertEqual(self.revisions(), [revision for revision, _ in migrate.REVISIONS])

    def test_upgrade_preserves_revision_002_frame_on_first_run_and_rerun(self):
        self.seed_revision_002()
        for _ in range(2):
            migrate.upgrade(self.engine)
            self.assert_frame_schema()
            with self.engine.connect() as connection:
                row = connection.execute(select(Frame.__table__)).one()
            self.assertEqual((row.id, row.session_id, row.captured_at), (
                "legacy", "session", CAPTURED_AT.replace(tzinfo=None),
            ))
            self.assertEqual((row.image_path, row.ocr_text), ("stored_frames/legacy.jpg", "sample"))
            self.assertEqual((row.width, row.height, row.expires_at), (None, None, None))
        self.assertEqual(self.revisions(), [revision for revision, _ in migrate.REVISIONS])

    def test_revision_003_rolls_back_ddl_and_can_be_retried(self):
        self.seed_revision_002()
        apply_revision = dict(migrate.REVISIONS)[REVISION_003]

        def fail_after_ddl(connection):
            apply_revision(connection)
            self.assertEqual(
                [index["name"] for index in inspect(connection).get_indexes("frames")],
                [FRAME_INDEX],
            )
            raise RuntimeError("simulated failure after migration DDL")

        revisions = [
            (version, fail_after_ddl if version == REVISION_003 else apply)
            for version, apply in migrate.REVISIONS
        ]
        with patch.object(migrate, "REVISIONS", revisions):
            with self.assertRaisesRegex(RuntimeError, "simulated failure after migration DDL"):
                migrate.upgrade(self.engine)
        schema = inspect(self.engine)
        self.assertTrue({"width", "height", "expires_at"}.isdisjoint(
            column["name"] for column in schema.get_columns("frames")
        ))
        self.assertEqual(schema.get_indexes("frames"), [])
        self.assertNotIn(REVISION_003, self.revisions())
        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT id FROM frames")), "legacy")
        migrate.upgrade(self.engine)
        self.assert_frame_schema()
        self.assertIn(REVISION_003, self.revisions())

    def seed_revision_003(self):
        self.seed_revision_002()
        with patch.object(migrate, "REVISIONS", migrate.REVISIONS[:3]):
            migrate.upgrade(self.engine)
        self.assertIn(REVISION_003, self.revisions())
        self.assertFalse(inspect(self.engine).has_table("frame_text"))

    def test_revision_004_creates_frame_text_on_fresh_install(self):
        migrate.upgrade(self.engine)

        schema = inspect(self.engine)
        self.assertIn(REVISION_004, self.revisions())
        self.assertEqual(
            schema.get_pk_constraint("frame_text")["constrained_columns"],
            ["frame_id", "detection_index"],
        )
        foreign_key, = schema.get_foreign_keys("frame_text")
        self.assertEqual(foreign_key["constrained_columns"], ["frame_id"])
        self.assertEqual(foreign_key["referred_table"], "frames")
        self.assertEqual(foreign_key["referred_columns"], ["id"])
        self.assertEqual(foreign_key["options"].get("ondelete"), "CASCADE")

    def test_upgrade_from_revision_003_preserves_existing_frame_and_summary(self):
        self.seed_revision_003()
        with self.engine.begin() as connection:
            connection.execute(Frame.__table__.update().values(width=16, height=12, expires_at=CAPTURED_AT))
            before = connection.execute(select(Frame.__table__)).one()

        migrate.upgrade(self.engine)

        with self.engine.connect() as connection:
            self.assertEqual(connection.execute(select(Frame.__table__)).one(), before)
            self.assertEqual(before.ocr_text, "sample")
            self.assertIsNone(connection.execute(select(FrameText.frame_id)).first())
        self.assertIn(REVISION_004, self.revisions())

    def test_revision_004_rolls_back_ddl_and_can_be_retried(self):
        self.seed_revision_003()
        apply_revision = dict(migrate.REVISIONS)[REVISION_004]

        def fail_after_ddl(connection):
            apply_revision(connection)
            self.assertTrue(inspect(connection).has_table("frame_text"))
            raise RuntimeError("simulated failure after OCR table creation")

        with patch.object(migrate, "REVISIONS", [*migrate.REVISIONS[:3], (REVISION_004, fail_after_ddl)]):
            with self.assertRaisesRegex(RuntimeError, "simulated failure after OCR table creation"):
                migrate.upgrade(self.engine)

        self.assertFalse(inspect(self.engine).has_table("frame_text"))
        self.assertNotIn(REVISION_004, self.revisions())
        migrate.upgrade(self.engine)
        self.assertTrue(inspect(self.engine).has_table("frame_text"))
        self.assertIn(REVISION_004, self.revisions())

    def seed_revision_004(self):
        self.seed_revision_003()
        with patch.object(migrate, "REVISIONS", migrate.REVISIONS[:4]):
            migrate.upgrade(self.engine)
        with self.engine.begin() as connection:
            connection.execute(Frame.__table__.update().values(width=16, height=12))
            connection.execute(FrameText.__table__.insert().values(
                frame_id="legacy", detection_index=0, text="sample", confidence=0.9,
                bounding_box=[[1, 1], [7, 1], [7, 5], [1, 5]], language="en",
            ))
        self.assertIn(REVISION_004, self.revisions())
        self.assertFalse(inspect(self.engine).has_table("frame_objects"))

    def test_revision_005_creates_frame_objects_on_fresh_install(self):
        migrate.upgrade(self.engine)

        schema = inspect(self.engine)
        self.assertIn(REVISION_005, self.revisions())
        self.assertEqual(
            schema.get_pk_constraint("frame_objects")["constrained_columns"],
            ["frame_id", "detection_index"],
        )
        foreign_key, = schema.get_foreign_keys("frame_objects")
        self.assertEqual(foreign_key["constrained_columns"], ["frame_id"])
        self.assertEqual(foreign_key["referred_table"], "frames")
        self.assertEqual(foreign_key["referred_columns"], ["id"])
        self.assertEqual(foreign_key["options"].get("ondelete"), "CASCADE")

    def test_upgrade_from_revision_004_preserves_frame_and_ocr_data_on_rerun(self):
        self.seed_revision_004()
        with self.engine.connect() as connection:
            frame = connection.execute(select(Frame.__table__)).one()
            ocr = connection.execute(select(FrameText.__table__)).one()

        for _ in range(2):
            migrate.upgrade(self.engine)
            with self.engine.connect() as connection:
                self.assertEqual(connection.execute(select(Frame.__table__)).one(), frame)
                self.assertEqual(connection.execute(select(FrameText.__table__)).one(), ocr)
                self.assertIsNone(connection.execute(select(FrameObject.frame_id)).first())
        self.assertEqual(frame.ocr_text, "sample")
        self.assertEqual(self.revisions().count(REVISION_005), 1)

    def test_revision_005_rolls_back_ddl_and_can_be_retried(self):
        self.seed_revision_004()
        apply_revision = dict(migrate.REVISIONS)[REVISION_005]

        def fail_after_ddl(connection):
            apply_revision(connection)
            self.assertTrue(inspect(connection).has_table("frame_objects"))
            raise RuntimeError("simulated failure after object table creation")

        with patch.object(migrate, "REVISIONS", [*migrate.REVISIONS[:4], (REVISION_005, fail_after_ddl)]):
            with self.assertRaisesRegex(RuntimeError, "simulated failure after object table creation"):
                migrate.upgrade(self.engine)

        self.assertFalse(inspect(self.engine).has_table("frame_objects"))
        self.assertNotIn(REVISION_005, self.revisions())
        migrate.upgrade(self.engine)
        self.assertTrue(inspect(self.engine).has_table("frame_objects"))
        self.assertIn(REVISION_005, self.revisions())


class FrameTextSafetyTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.engine = isolated_sqlite(self, directory)
        migrate.upgrade(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        with self.sessions.begin() as db:
            db.add(Frame(id="frame", captured_at=CAPTURED_AT.replace(tzinfo=None)))
        self.box = [[1.5, 2], [7, 2], [7, 5], [1.5, 5]]

    def detection(self, **overrides):
        fields = {
            "frame_id": "frame", "detection_index": 0, "text": "Entrée",
            "confidence": 0.9, "bounding_box": self.box, "language": "fr",
        }
        return FrameText(**(fields | overrides))

    def test_frame_text_round_trip_and_migration_rerun_preserves_detections(self):
        with self.sessions.begin() as db:
            db.add_all([
                self.detection(confidence=0),
                self.detection(detection_index=1, confidence=1, language=None),
            ])

        migrate.upgrade(self.engine)

        with self.sessions() as db:
            rows = db.scalars(select(FrameText).order_by(FrameText.detection_index)).all()
            self.assertEqual(
                [(row.frame_id, row.detection_index, row.text, row.confidence, row.bounding_box, row.language)
                 for row in rows],
                [("frame", 0, "Entrée", 0, self.box, "fr"), ("frame", 1, "Entrée", 1, self.box, None)],
            )

    def test_confidence_outside_range_is_rejected(self):
        for confidence in (-0.01, 1.01):
            with self.subTest(confidence=confidence):
                with self.assertRaisesRegex(IntegrityError, "ck_frame_text_confidence"):
                    with self.sessions.begin() as db:
                        db.add(self.detection(confidence=confidence))

    def test_negative_and_fractional_detection_indices_are_rejected(self):
        for index in (-1, 0.5):
            with self.subTest(index=index):
                with self.assertRaisesRegex(IntegrityError, "ck_frame_text_detection_index"):
                    with self.sessions.begin() as db:
                        db.add(self.detection(detection_index=index))

    def test_foreign_key_rejects_missing_parent_frame(self):
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one(), 1)
        with self.assertRaisesRegex(IntegrityError, "FOREIGN KEY constraint failed"):
            with self.sessions.begin() as db:
                db.add(self.detection(frame_id="missing"))

    def test_duplicate_detection_index_for_same_frame_is_rejected(self):
        with self.sessions.begin() as db:
            db.add(self.detection())
        with self.assertRaisesRegex(IntegrityError, "UNIQUE constraint failed"):
            with self.sessions.begin() as db:
                db.add(self.detection(text="Exit"))
        with self.sessions() as db:
            self.assertEqual(db.get(FrameText, ("frame", 0)).text, "Entrée")

    def test_frame_delete_cascades_only_its_detections(self):
        with self.sessions.begin() as db:
            db.add(Frame(id="other", captured_at=CAPTURED_AT.replace(tzinfo=None)))
            db.flush()
            db.add_all([self.detection(), self.detection(frame_id="other")])

        with self.sessions.begin() as db:
            db.delete(db.get(Frame, "frame"))

        with self.sessions() as db:
            self.assertIsNone(db.get(Frame, "frame"))
            self.assertEqual(db.scalars(select(FrameText.frame_id)).all(), ["other"])

    def test_rollback_restores_cascade_deleted_frame_and_detections(self):
        with self.sessions.begin() as db:
            db.add(self.detection())

        with self.sessions() as db:
            db.delete(db.get(Frame, "frame"))
            db.flush()
            self.assertIsNone(db.scalar(select(Frame.id)))
            self.assertIsNone(db.scalar(select(FrameText.frame_id)))
            db.rollback()

        with self.sessions() as db:
            self.assertIsNotNone(db.get(Frame, "frame"))
            self.assertEqual(db.get(FrameText, ("frame", 0)).text, "Entrée")


class FrameObjectSafetyTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = directory / "frames"
        self.root.mkdir()
        self.engine = isolated_sqlite(self, directory)
        migrate.upgrade(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        with self.sessions.begin() as db:
            db.add(Frame(
                id="frame", image_path="frame.jpg", expires_at=CAPTURED_AT,
                captured_at=CAPTURED_AT.replace(tzinfo=None),
            ))
        self.box = [1.5, 2, 7, 5.25]

    def detection(self, **overrides):
        fields = {
            "frame_id": "frame", "detection_index": 0, "label": "bottle",
            "confidence": 0.9, "bounding_box": self.box, "detector": "yolo",
        }
        return FrameObject(**(fields | overrides))

    def test_objects_round_trip_and_survive_migration_rerun(self):
        with self.sessions.begin() as db:
            db.add_all([
                self.detection(confidence=0),
                self.detection(detection_index=1, label="chair", confidence=1),
            ])

        migrate.upgrade(self.engine)

        with self.sessions() as db:
            rows = db.scalars(select(FrameObject).order_by(FrameObject.detection_index)).all()
            self.assertEqual(
                [(row.frame_id, row.detection_index, row.label, row.confidence, row.bounding_box, row.detector)
                 for row in rows],
                [("frame", 0, "bottle", 0, self.box, "yolo"), ("frame", 1, "chair", 1, self.box, "yolo")],
            )

    def test_confidence_outside_range_is_rejected(self):
        for confidence in (-0.01, 1.01, float("inf")):
            with self.subTest(confidence=confidence):
                with self.assertRaisesRegex(IntegrityError, "ck_frame_objects_confidence"):
                    with self.sessions.begin() as db:
                        db.add(self.detection(confidence=confidence))

    def test_negative_and_fractional_detection_indices_are_rejected(self):
        for index in (-1, 0.5):
            with self.subTest(index=index):
                with self.assertRaisesRegex(IntegrityError, "ck_frame_objects_detection_index"):
                    with self.sessions.begin() as db:
                        db.add(self.detection(detection_index=index))

    def test_empty_label_and_detector_are_rejected(self):
        for field in ("label", "detector"):
            for value in ("", "   "):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(IntegrityError, f"ck_frame_objects_{field}"):
                        with self.sessions.begin() as db:
                            db.add(self.detection(**{field: value}))

    def test_foreign_key_rejects_missing_parent_frame(self):
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one(), 1)
        with self.assertRaisesRegex(IntegrityError, "FOREIGN KEY constraint failed"):
            with self.sessions.begin() as db:
                db.add(self.detection(frame_id="missing"))

    def test_duplicate_detection_index_for_same_frame_is_rejected(self):
        with self.sessions.begin() as db:
            db.add(self.detection())
        with self.assertRaisesRegex(IntegrityError, "UNIQUE constraint failed"):
            with self.sessions.begin() as db:
                db.add(self.detection(label="chair"))
        with self.sessions() as db:
            self.assertEqual(db.get(FrameObject, ("frame", 0)).label, "bottle")

    def test_cleanup_cascades_only_detections_of_deleted_frame(self):
        with self.sessions.begin() as db:
            db.add(Frame(id="other", captured_at=CAPTURED_AT.replace(tzinfo=None)))
            db.flush()
            db.add_all([self.detection(), self.detection(frame_id="other")])

        result = cleanup_expired_frames(
            session_factory=self.sessions, storage_root=self.root, now=CAPTURED_AT, batch_size=2,
        )

        self.assertEqual((result.deleted_frames, result.missing_files, result.failures), (1, 1, ()))
        with self.sessions() as db:
            self.assertIsNone(db.get(Frame, "frame"))
            self.assertEqual(db.scalars(select(FrameObject.frame_id)).all(), ["other"])

    def test_rollback_restores_cascade_deleted_frame_and_objects(self):
        with self.sessions.begin() as db:
            db.add(self.detection())

        with self.sessions() as db:
            db.delete(db.get(Frame, "frame"))
            db.flush()
            self.assertIsNone(db.scalar(select(Frame.id)))
            self.assertIsNone(db.scalar(select(FrameObject.frame_id)))
            db.rollback()

        with self.sessions() as db:
            self.assertIsNotNone(db.get(Frame, "frame"))
            self.assertEqual(db.get(FrameObject, ("frame", 0)).label, "bottle")


class PostgreSQLCompilationTests(unittest.TestCase):
    def test_frame_objects_compile_to_postgresql_json_and_constraints(self):
        ddl = str(CreateTable(FrameObject.__table__).compile(dialect=postgresql.dialect()))
        for clause in (
            "bounding_box JSON NOT NULL", "label TEXT NOT NULL", "detector VARCHAR(32) NOT NULL",
            "PRIMARY KEY (frame_id, detection_index)", "REFERENCES frames (id) ON DELETE CASCADE",
            "CHECK (confidence >= 0 AND confidence <= 1)",
            "CHECK (detection_index >= 0 AND detection_index = CAST(detection_index AS INTEGER))",
            "CHECK (length(trim(label)) > 0)", "CHECK (length(trim(detector)) > 0)",
        ):
            self.assertIn(clause, ddl)

    def test_frame_text_compiles_to_postgresql_json_and_constraints(self):
        ddl = str(CreateTable(FrameText.__table__).compile(dialect=postgresql.dialect()))
        self.assertIn("bounding_box JSON NOT NULL", ddl)
        self.assertIn("PRIMARY KEY (frame_id, detection_index)", ddl)
        self.assertIn("REFERENCES frames (id) ON DELETE CASCADE", ddl)
        self.assertIn("CHECK (confidence >= 0 AND confidence <= 1)", ddl)
        self.assertIn("CHECK (detection_index >= 0", ddl)

    def test_frame_metadata_compiles_to_postgresql_timestamp_and_index(self):
        dialect = postgresql.dialect()
        expires_at = str(CreateColumn(Frame.__table__.c.expires_at).compile(dialect=dialect))
        self.assertEqual(expires_at, "expires_at TIMESTAMP WITH TIME ZONE")
        index = next(index for index in Frame.__table__.indexes if index.name == FRAME_INDEX)
        self.assertEqual(
            str(CreateIndex(index).compile(dialect=dialect)),
            f"CREATE INDEX {FRAME_INDEX} ON frames (session_id, captured_at)",
        )

    def test_cleanup_query_requests_row_locks_only_on_postgresql(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        session = MagicMock()
        db = session.__enter__.return_value
        db.scalars.return_value.all.return_value = []
        cleanup_expired_frames(
            session_factory=lambda: session, storage_root=directory,
            now=CAPTURED_AT, batch_size=1,
        )
        statement = db.scalars.call_args.args[0]
        self.assertIn("FOR UPDATE", str(statement.compile(dialect=postgresql.dialect())))
        self.assertNotIn("FOR UPDATE", str(statement.compile(dialect=sqlite.dialect())))
