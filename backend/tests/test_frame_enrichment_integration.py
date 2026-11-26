import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from backend.enrichment.frame_processing_scheduler import FrameProcessingEvent, FrameProcessingScheduler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.enrichment import object_frame_processor, ocr_frame_processor
    from backend.frames.frame_access import open_private_jpeg
    from backend.frames.frame_storage import save_raw_frame
    from models import CameraSession, Frame, FrameObject, FrameText, User
    from backend.enrichment.object_detection import YOLODetector
    from backend.enrichment.ocr_processing import OCRProcessor


CAPTURED_AT = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
RETENTION = timedelta(hours=1)
SIZE = (16, 12)
WAIT_TIMEOUT = 10


class TrackedSession(Session):
    closed = False

    def close(self):
        super().close()
        self.closed = True


class FrameEnrichmentIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.storage_root = directory / "private_frames"
        self.storage_root.mkdir()
        self.engine = create_engine(
            URL.create("sqlite", database=str(directory / "test.sqlite")),
            connect_args={"autocommit": False},
        )
        self.addCleanup(self.engine.dispose)

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.autocommit = True
            try:
                connection.execute("PRAGMA foreign_keys=ON").close()
            finally:
                connection.autocommit = False

        Frame.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, class_=TrackedSession)
        with self.sessions.begin() as db:
            db.add(User(id="owner", role="camera_user", created_at=CAPTURED_AT.replace(tzinfo=None)))
            db.flush()
            db.add(CameraSession(
                id="session", user_id="owner", livekit_room_name="camera-room", status="active",
                started_at=CAPTURED_AT.replace(tzinfo=None),
            ))
        with Image.new("RGB", SIZE, (240, 40, 10)) as image, BytesIO() as buffer:
            image.save(buffer, format="JPEG")
            self.jpeg = buffer.getvalue()

        self.opened_sessions = []
        self.jpeg_handles = []
        self.events = []
        self.event_ready = asyncio.Event()
        self.service_stop = asyncio.Event()
        self.now = CAPTURED_AT
        self.ocr_reader = Mock(spec_set=["readtext"])
        self.ocr_reader.readtext.return_value = [
            ([(1, 1), (8, 1), (8, 5), (1, 5)], "Entrée", 0.95),
            ([(2, 6), (7, 6), (7, 10), (2, 10)], "A", 0.85),
        ]
        self.yolo_model = Mock(spec_set=["predict"])
        self.yolo_model.predict.return_value = [SimpleNamespace(
            orig_shape=(SIZE[1], SIZE[0]), names={0: "bottle", 1: "chair"},
            boxes=SimpleNamespace(
                cls=np.array([0, 1]), conf=np.array([0.9, 0.8]),
                xyxy=np.array([[1.25, 1, 9, 11], [3, 2, 16, 12]]),
            ),
        )]
        self.enterContext(patch.dict(sys.modules, dict.fromkeys(("easyocr", "ultralytics", "torch", "torchvision"))))
        self.enterContext(patch.object(ocr_frame_processor, "open_private_jpeg", side_effect=self.track_jpeg_open))
        self.enterContext(patch.object(object_frame_processor, "open_private_jpeg", side_effect=self.track_jpeg_open))
        self.addCleanup(self.assert_resources_closed)

    def session_factory(self):
        db = self.sessions()
        self.opened_sessions.append(db)
        return db

    def track_jpeg_open(self, path):
        stream, stat = open_private_jpeg(path)
        self.jpeg_handles.append(stream)
        return stream, stat

    def assert_resources_closed(self):
        self.assertTrue(self.opened_sessions)
        self.assertTrue(all(db.closed for db in self.opened_sessions))
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertTrue(all(handle.closed for handle in self.jpeg_handles))

    async def save_frame(self):
        return await save_raw_frame(
            session_id="session", captured_at=CAPTURED_AT, width=SIZE[0], height=SIZE[1],
            jpeg_bytes=self.jpeg, session_factory=self.session_factory,
            storage_root=self.storage_root, retention=RETENTION,
        )

    def start_scheduler(self):
        ocr = OCRProcessor(reader=self.ocr_reader)
        yolo = YOLODetector(model=self.yolo_model)
        stored_frame_settings = {
            "storage_root": self.storage_root, "session_factory": self.session_factory,
            "clock": lambda: self.now,
        }

        def process_ocr(frame_id):
            return ocr_frame_processor.process_stored_frame(
                frame_id=frame_id, processor=ocr, **stored_frame_settings,
            )

        def process_yolo(frame_id):
            return object_frame_processor.process_stored_object_frame(
                frame_id=frame_id, detector=yolo, **stored_frame_settings,
            )

        def record(processing_event):
            self.events.append(processing_event)
            self.event_ready.set()

        scheduler = FrameProcessingScheduler(
            queue_capacity=1, max_queue_age=30, max_retry_attempts=0, retry_backoff=1,
            ocr_enabled=True, yolo_enabled=True, ocr_processor=process_ocr, yolo_processor=process_yolo,
            on_event=record, stop_requested=self.service_stop.is_set,
        )
        scheduler.start()
        self.addAsyncCleanup(scheduler.shutdown)
        return scheduler

    async def wait_for_event(self, kind, frame_id, stage=None, *, count=1):
        expected = FrameProcessingEvent(kind, frame_id, stage, 1 if stage else None)
        async with asyncio.timeout(WAIT_TIMEOUT):
            while self.events.count(expected) < count:
                self.event_ready.clear()
                await self.event_ready.wait()

    def assert_saved_image(self, saved, *, ocr_text=None):
        self.assertEqual((self.storage_root / saved.storage_reference).read_bytes(), self.jpeg)
        with self.sessions() as db:
            frame = db.get(Frame, saved.id)
            self.assertIsNotNone(frame)
            self.assertEqual((frame.session_id, frame.session.user_id), (saved.session_id, "owner"))
            self.assertEqual((frame.width, frame.height), SIZE)
            self.assertEqual(frame.captured_at, saved.captured_at.replace(tzinfo=None))
            self.assertEqual(frame.expires_at, saved.expires_at.replace(tzinfo=None))
            self.assertEqual(frame.image_path, saved.storage_reference)
            self.assertEqual(frame.ocr_text, ocr_text)

    def ocr_rows(self, frame_id):
        with self.sessions() as db:
            return db.scalars(select(FrameText).where(
                FrameText.frame_id == frame_id,
            ).order_by(FrameText.detection_index)).all()

    def object_rows(self, frame_id):
        with self.sessions() as db:
            return db.scalars(select(FrameObject).where(
                FrameObject.frame_id == frame_id,
            ).order_by(FrameObject.detection_index)).all()

    def assert_ocr_results(self, frame_id):
        rows = self.ocr_rows(frame_id)
        self.assertEqual([(row.frame_id, row.detection_index, row.text, row.confidence) for row in rows], [
            (frame_id, 0, "Entrée", 0.95), (frame_id, 1, "A", 0.85),
        ])
        self.assertEqual([row.bounding_box for row in rows], [
            [[1, 1], [8, 1], [8, 5], [1, 5]], [[2, 6], [7, 6], [7, 10], [2, 10]],
        ])

    def assert_object_results(self, frame_id):
        rows = self.object_rows(frame_id)
        self.assertEqual([
            (row.frame_id, row.detection_index, row.label, row.confidence, row.bounding_box, row.detector)
            for row in rows
        ], [
            (frame_id, 0, "bottle", 0.9, [1.25, 1, 9, 11], "yolo"),
            (frame_id, 1, "chair", 0.8, [3, 2, 16, 12], "yolo"),
        ])

    async def test_saved_frame_produces_ocr_and_object_records_without_duplicates(self):
        saved = await self.save_frame()
        scheduler = self.start_scheduler()

        self.assertTrue(scheduler.offer(saved.id))
        self.assertFalse(scheduler.offer(saved.id))
        self.assertIn(FrameProcessingEvent("duplicate", saved.id), self.events)
        await self.wait_for_event("succeeded", saved.id, "yolo")
        self.ocr_reader.readtext.assert_called_once()
        self.yolo_model.predict.assert_called_once()
        self.assert_saved_image(saved, ocr_text="Entrée A")
        self.assert_ocr_results(saved.id)
        self.assert_object_results(saved.id)

        self.assertTrue(scheduler.offer(saved.id))
        await self.wait_for_event("succeeded", saved.id, "yolo", count=2)
        await scheduler.shutdown()
        self.assert_ocr_results(saved.id)
        self.assert_object_results(saved.id)
        self.assertEqual(len(self.jpeg_handles), 4)
        self.assert_resources_closed()

    async def test_ocr_inference_failure_still_commits_objects(self):
        saved = await self.save_frame()
        self.ocr_reader.readtext.side_effect = RuntimeError("Fake OCR failure")
        scheduler = self.start_scheduler()

        self.assertTrue(scheduler.offer(saved.id))
        await self.wait_for_event("failed", saved.id, "ocr")
        await self.wait_for_event("succeeded", saved.id, "yolo")
        self.assert_saved_image(saved)
        self.assertEqual(self.ocr_rows(saved.id), [])
        self.assert_object_results(saved.id)

    async def test_yolo_inference_failure_keeps_ocr_commit(self):
        saved = await self.save_frame()
        self.yolo_model.predict.side_effect = RuntimeError("Fake YOLO failure")
        scheduler = self.start_scheduler()

        self.assertTrue(scheduler.offer(saved.id))
        await self.wait_for_event("succeeded", saved.id, "ocr")
        await self.wait_for_event("failed", saved.id, "yolo")
        self.assert_saved_image(saved, ocr_text="Entrée A")
        self.assert_ocr_results(saved.id)
        self.assertEqual(self.object_rows(saved.id), [])

    async def test_deleted_frame_is_skipped_even_when_its_jpeg_remains(self):
        saved = await self.save_frame()
        with self.sessions.begin() as db:
            db.delete(db.get(Frame, saved.id))
        scheduler = self.start_scheduler()

        self.assertTrue(scheduler.offer(saved.id))
        await self.wait_for_event("failed", saved.id, "ocr")
        await self.wait_for_event("failed", saved.id, "yolo")
        with self.sessions() as db:
            self.assertIsNone(db.get(Frame, saved.id))
        self.assertEqual((self.storage_root / saved.storage_reference).read_bytes(), self.jpeg)
        self.assertEqual(self.ocr_rows(saved.id), [])
        self.assertEqual(self.object_rows(saved.id), [])
        self.ocr_reader.readtext.assert_not_called()
        self.yolo_model.predict.assert_not_called()
        self.assertEqual(self.jpeg_handles, [])

    async def test_frame_at_expiry_is_skipped_before_decoding(self):
        saved = await self.save_frame()
        self.now = saved.expires_at
        scheduler = self.start_scheduler()

        self.assertTrue(scheduler.offer(saved.id))
        await self.wait_for_event("failed", saved.id, "ocr")
        await self.wait_for_event("failed", saved.id, "yolo")
        self.assert_saved_image(saved)
        self.assertEqual(self.ocr_rows(saved.id), [])
        self.assertEqual(self.object_rows(saved.id), [])
        self.ocr_reader.readtext.assert_not_called()
        self.yolo_model.predict.assert_not_called()
        self.assertEqual(self.jpeg_handles, [])

    async def test_queue_overload_keeps_jpegs_and_shutdown_waits_for_active_inference(self):
        active = await self.save_frame()
        queued = await self.save_frame()
        rejected = await self.save_frame()
        loop = asyncio.get_running_loop()
        inference_started = asyncio.Event()
        release_inference = Event()
        detections = self.ocr_reader.readtext.return_value

        def hold_inference(_pixels, *, detail):
            loop.call_soon_threadsafe(inference_started.set)
            if not release_inference.wait(WAIT_TIMEOUT):
                raise TimeoutError("Test did not release fake OCR inference")
            return detections

        self.ocr_reader.readtext.side_effect = hold_inference
        scheduler = self.start_scheduler()
        self.addCleanup(release_inference.set)
        self.assertTrue(scheduler.offer(active.id))
        await asyncio.wait_for(inference_started.wait(), WAIT_TIMEOUT)
        self.assertTrue(scheduler.offer(queued.id))
        self.assertFalse(scheduler.offer(rejected.id))
        self.assertIn(FrameProcessingEvent("queue_full", rejected.id), self.events)

        stopping = asyncio.create_task(scheduler.shutdown())
        try:
            await self.wait_for_event("discarded", queued.id)
            self.assertFalse(stopping.done())
        finally:
            release_inference.set()
            await asyncio.wait_for(stopping, WAIT_TIMEOUT)

        await self.wait_for_event("succeeded", active.id, "ocr")
        self.assert_saved_image(active, ocr_text="Entrée A")
        self.assert_ocr_results(active.id)
        for saved in (queued, rejected):
            self.assert_saved_image(saved)
            self.assertEqual(self.ocr_rows(saved.id), [])
            self.assertEqual(self.object_rows(saved.id), [])
        self.ocr_reader.readtext.assert_called_once()
        self.yolo_model.predict.assert_not_called()
        self.assertEqual(len(self.jpeg_handles), 1)

    async def test_stop_aware_admission_keeps_late_jpeg_without_enrichment(self):
        accepted = await self.save_frame()
        late = await self.save_frame()
        scheduler = self.start_scheduler()
        self.assertTrue(scheduler.offer(accepted.id))

        self.service_stop.set()
        self.assertFalse(scheduler.offer(late.id))
        self.assertIn(FrameProcessingEvent("admission_stopped", late.id), self.events)
        await self.wait_for_event("succeeded", accepted.id, "yolo")
        await scheduler.shutdown()

        self.assert_ocr_results(accepted.id)
        self.assert_object_results(accepted.id)
        self.assert_saved_image(late)
        self.assertEqual(self.ocr_rows(late.id), [])
        self.assertEqual(self.object_rows(late.id), [])
        self.ocr_reader.readtext.assert_called_once()
        self.yolo_model.predict.assert_called_once()


if __name__ == "__main__":
    unittest.main()
