import asyncio
import os
import sys
import unittest
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
from livekit import rtc
from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.enrichment.frame_processing_scheduler import FrameProcessingEvent, FrameProcessingScheduler
from backend.capture.face_redaction import FaceRedactor
from backend.capture.livekit_frame_adapter import LiveKitFrameAdapter
from backend.tests.test_frame_selection import checkerboard
from backend.tests.test_livekit_frame_adapter import MockRoom

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.capture.frame_worker import run_camera_session, save_raw_frame
    from backend.frames.frame_storage import FrameStorageError
    from models import CameraSession, Frame, User


class FrameWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.storage_root = root / "frames"
        self.storage_root.mkdir()
        engine = create_engine(f"sqlite:///{(root / 'test.sqlite').as_posix()}")
        self.addCleanup(engine.dispose)
        Frame.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        with self.sessions.begin() as db:
            db.add(User(id="owner", role="camera_user"))
            db.add(CameraSession(
                id="session", user_id="owner", status="active",
                livekit_room_name="expected-room",
            ))

        self.room = MockRoom()
        self.adapter = LiveKitFrameAdapter(url="ws://example.invalid", token="test-placeholder")
        self.enterContext(patch.object(rtc, "Room", return_value=self.room))
        self.stream_factory = self.enterContext(patch.object(rtc.VideoStream, "from_track"))
        self.stop = asyncio.Event()

    def publish(self, owner="owner"):
        publication = SimpleNamespace(
            sid="camera", kind=rtc.TrackKind.KIND_VIDEO, source=rtc.TrackSource.SOURCE_CAMERA,
        )
        participant = SimpleNamespace(identity=owner, track_publications={"camera": publication})
        self.room.remote_participants[owner] = participant

        def subscribed(enabled):
            if enabled:
                self.room.emit("track_subscribed", object(), publication, participant)

        publication.set_subscribed = Mock(side_effect=subscribed)
        return publication

    def stream(self, frames):
        class VideoStream:
            def __aiter__(self):
                return frames

        stream = VideoStream()
        stream.aclose = AsyncMock()
        self.stream_factory.return_value = stream
        return stream

    @staticmethod
    def rgb_frame(inverted=False):
        colors = b"\x00" * 3 + b"\xff" * 3
        if inverted:
            colors = colors[::-1]
        return SimpleNamespace(frame=SimpleNamespace(
            width=8, height=6, type=rtc.VideoBufferType.RGB24, data=colors * 24,
        ))

    async def one_frame(self):
        yield self.rgb_frame()
        self.room.emit("disconnected", None)

    async def run_worker(self, session_id="session", **kwargs):
        await run_camera_session(
            session_id=session_id, session_factory=self.sessions, adapter=self.adapter,
            storage_root=self.storage_root, retention=timedelta(hours=3), stop=self.stop,
            **kwargs,
        )

    def assert_saved_frame(self):
        with self.sessions() as db:
            row = db.scalars(select(Frame)).one()
        self.assertEqual(row.session_id, "session")
        self.assertEqual(row.expires_at - row.captured_at, timedelta(hours=3))
        self.assertEqual(len(list(self.storage_root.iterdir())), 1)
        with Image.open(self.storage_root / row.image_path) as image:
            image.load()
            self.assertEqual((image.format, image.size), ("JPEG", (row.width, row.height)))
        self.assertEqual((row.width, row.height), (8, 6))
        return row

    def assert_no_frame(self):
        self.assertEqual(list(self.storage_root.iterdir()), [])
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(Frame.id)))

    def assert_room_released(self):
        self.room.disconnect.assert_awaited_once()
        self.assertFalse(any(self.room.listeners.values()))

    async def test_valid_session_saves_jpeg_and_matching_database_row(self):
        self.publish()
        stream = self.stream(self.one_frame())
        await asyncio.wait_for(self.run_worker(), 5)
        self.assert_saved_frame()
        stream.aclose.assert_awaited_once()
        self.assert_room_released()

    async def test_face_redaction_failure_never_writes_or_queues_the_frame(self):
        self.publish()
        self.stream(self.one_frame())
        scheduler = Mock(spec_set=FrameProcessingScheduler)

        with patch.object(FaceRedactor, "encode_jpeg", side_effect=RuntimeError("Detector failed")):
            with self.assertLogs("backend.capture.frame_receiver", level="WARNING"):
                await asyncio.wait_for(self.run_worker(processing_scheduler=scheduler), 5)

        self.assert_no_frame()
        scheduler.offer.assert_not_called()
        self.assert_room_released()

    def test_blurs_detected_region_before_encoding(self):
        pixels = np.indices((360, 640)).sum(axis=0) % 2 * 255
        pixels = np.repeat(pixels[:, :, None], 3, axis=2).astype(np.uint8)
        detector = Mock()
        detector.detect.return_value = (1, np.array([[100, 100, 80, 80]], dtype=np.float32))
        redactor = FaceRedactor()
        redactor._detector = detector

        with Image.open(BytesIO(redactor.encode_jpeg(pixels))) as jpeg:
            saved = np.asarray(jpeg)
        self.assertLess(saved[110:170, 110:170].std(), 5)
        self.assertGreater(saved[20:80, 20:80].std(), 100)
        self.assertGreater(pixels[110:170, 110:170].std(), 100)

    def test_rescued_frame_blurs_regions_found_in_either_version(self):
        pattern = (np.indices((240, 360)).sum(axis=0) % 2).astype(np.uint8)
        original = np.repeat((20 + pattern * 40)[:, :, None], 3, axis=2)
        corrected = np.repeat((40 + pattern * 140)[:, :, None], 3, axis=2)
        detector = Mock()
        detector.detect.side_effect = [
            (1, np.array([[30, 30, 50, 50]], dtype=np.float32)),
            (1, np.array([[210, 30, 50, 50]], dtype=np.float32)),
        ]
        redactor = FaceRedactor()
        redactor._detector = detector

        with Image.open(BytesIO(redactor.encode_rescued_jpeg(original, corrected))) as jpeg:
            saved = np.asarray(jpeg)
        self.assertEqual(detector.detect.call_count, 2)
        self.assertLess(saved[40:70, 40:70].std(), 5)
        self.assertLess(saved[40:70, 220:250].std(), 5)
        self.assertGreater(saved[40:70, 130:160].std(), 50)

    async def test_confirmed_save_offers_the_committed_frame_id(self):
        self.publish()
        stream = self.stream(self.one_frame())
        completed_saves = []

        async def track_save(**kwargs):
            saved = await save_raw_frame(**kwargs)
            completed_saves.append(saved)
            return saved

        def check_offer(frame_id):
            saved, = completed_saves
            self.assertEqual(frame_id, saved.id)
            self.assertEqual(frame_id, self.assert_saved_frame().id)
            return True

        scheduler = Mock(spec_set=FrameProcessingScheduler)
        scheduler.offer.side_effect = check_offer
        with patch("backend.capture.frame_worker.save_raw_frame", side_effect=track_save):
            await asyncio.wait_for(self.run_worker(processing_scheduler=scheduler), 5)

        scheduler.offer.assert_called_once_with(completed_saves[0].id)
        scheduler.start.assert_not_called()
        scheduler.shutdown.assert_not_called()
        stream.aclose.assert_awaited_once()
        self.assert_room_released()

    async def test_failed_frame_write_does_not_offer(self):
        self.publish()
        stream = self.stream(self.one_frame())
        scheduler = Mock(spec_set=FrameProcessingScheduler)

        def fail_flush(_session, _context, _instances):
            raise RuntimeError("Simulated insert failure")

        event.listen(self.sessions, "before_flush", fail_flush)
        with self.assertRaisesRegex(FrameStorageError, "Could not write frame metadata"):
            await asyncio.wait_for(self.run_worker(processing_scheduler=scheduler), 5)

        scheduler.offer.assert_not_called()
        self.assert_no_frame()
        stream.aclose.assert_awaited_once()
        self.assert_room_released()

    async def test_lost_commit_acknowledgement_does_not_offer_even_if_jpeg_is_saved(self):
        self.publish()
        stream = self.stream(self.one_frame())
        scheduler = Mock(spec_set=FrameProcessingScheduler)
        commit = self.sessions.class_.commit

        def commit_then_raise(session):
            commit(session)
            raise RuntimeError("Simulated lost commit acknowledgement")

        with patch.object(self.sessions.class_, "commit", commit_then_raise):
            with self.assertRaisesRegex(FrameStorageError, "commit acknowledgement failed"):
                await asyncio.wait_for(self.run_worker(processing_scheduler=scheduler), 5)

        scheduler.offer.assert_not_called()
        self.assert_saved_frame()
        stream.aclose.assert_awaited_once()
        self.assert_room_released()

    async def test_full_scheduler_queue_preserves_jpegs_and_capture_continues(self):
        self.publish()
        events = []
        processing_started = asyncio.Event()
        release_processing = Event()
        loop = asyncio.get_running_loop()

        def process(frame_id):
            loop.call_soon_threadsafe(processing_started.set)
            if not release_processing.wait(5):
                raise TimeoutError("Test did not release processing")

        scheduler = FrameProcessingScheduler(
            queue_capacity=1, max_queue_age=30, max_retry_attempts=0, retry_backoff=1,
            ocr_enabled=True, ocr_processor=process, on_event=events.append,
        )

        async def frames():
            yield self.rgb_frame()
            await asyncio.wait_for(processing_started.wait(), 5)
            self.assertFalse(scheduler.offer(events[0].frame_id))
            yield self.rgb_frame(inverted=True)
            yield self.rgb_frame()
            yield self.rgb_frame(inverted=True)
            self.room.emit("disconnected", None)

        stream = self.stream(frames())
        scheduler.start()
        try:
            with patch("backend.capture.frame_worker.monotonic", side_effect=range(4)):
                await asyncio.wait_for(self.run_worker(processing_scheduler=scheduler), 5)
            self.assertEqual([event.kind for event in events], [
                "admitted", "duplicate", "admitted", "queue_full", "queue_full",
            ])
            self.assertEqual(events[1], FrameProcessingEvent("duplicate", events[0].frame_id))
            with self.sessions() as db:
                rows = {row.id: row for row in db.scalars(select(Frame))}
            self.assertEqual(set(rows), {event.frame_id for event in events})
            self.assertEqual(len(rows), 4)
            for row in rows.values():
                with Image.open(self.storage_root / row.image_path) as image:
                    image.load()
                    self.assertEqual((image.format, image.size), ("JPEG", (8, 6)))
            stream.aclose.assert_awaited_once()
            self.assert_room_released()
        finally:
            release_processing.set()
            await scheduler.shutdown()

    async def test_wrong_owner_never_subscribes(self):
        publication = self.publish(owner="other")
        discovered = asyncio.Event()

        class Publications(dict):
            def values(self):
                discovered.set()
                return super().values()

        self.room.remote_participants["other"].track_publications = Publications(camera=publication)
        worker = asyncio.create_task(self.run_worker())
        try:
            await asyncio.wait_for(discovered.wait(), 5)
        finally:
            self.stop.set()
            await asyncio.wait_for(worker, 5)
        publication.set_subscribed.assert_not_called()
        self.assert_no_frame()
        self.assert_room_released()

    async def test_two_sessions_have_independent_selector_state(self):
        with self.sessions.begin() as db:
            db.add(CameraSession(
                id="second", user_id="owner", status="active",
                livekit_room_name="other-room",
            ))
        accepted = []
        image = checkerboard()

        async def observe_selection(*, session_id, selector, **kwargs):
            accepted.append((session_id, selector.select(image).keep))
            self.assertEqual(selector.select(image).reason, "near_duplicate")

        with patch("backend.capture.frame_worker.receive_frames", side_effect=observe_selection):
            await self.run_worker("session")
            await self.run_worker("second")
        self.assertEqual(accepted, [("session", True), ("second", True)])

    async def test_wrong_room_is_rejected(self):
        publication = self.publish()
        self.room.name = "wrong-room"
        with self.assertRaisesRegex(ValueError, "Connected room"):
            await self.run_worker()
        publication.set_subscribed.assert_not_called()
        self.assert_no_frame()
        self.assert_room_released()

    async def test_invalid_sessions_are_rejected_before_connecting(self):
        cases = (
            ("missing", "active", "owner", "expected-room"),
            ("session", "stopped", "owner", "expected-room"),
            ("session", "active", "unknown", "expected-room"),
            ("session", "active", "owner", ""),
        )
        for session_id, status, owner, room in cases:
            with self.subTest(session_id=session_id, status=status, owner=owner, room=room):
                with self.sessions.begin() as db:
                    session = db.get(CameraSession, "session")
                    session.status, session.user_id, session.livekit_room_name = status, owner, room
                with self.assertRaisesRegex(ValueError, "active session"):
                    await self.run_worker(session_id)
        self.room.connect.assert_not_awaited()
        self.assert_no_frame()

    async def test_fresh_session_check_detects_database_stop(self):
        self.publish()

        async def frames():
            with self.sessions.begin() as db:
                db.get(CameraSession, "session").status = "stopped"
            yield self.rgb_frame()

        stream = self.stream(frames())
        await asyncio.wait_for(self.run_worker(), 5)
        self.assert_no_frame()
        stream.aclose.assert_awaited_once()
        self.assert_room_released()

    async def test_stop_waits_for_real_save_commit_before_cleanup(self):
        self.publish()
        scheduler = Mock(spec_set=FrameProcessingScheduler)

        async def frames():
            yield self.rgb_frame()
            self.fail("Receiver read another frame after stop")

        stream = self.stream(frames())
        committing = asyncio.Event()
        release_commit = Event()
        loop = asyncio.get_running_loop()

        def pause_commit(_session):
            loop.call_soon_threadsafe(committing.set)
            if not release_commit.wait(5):
                raise TimeoutError("Test did not release the commit")

        event.listen(self.sessions, "before_commit", pause_commit)
        worker = asyncio.create_task(self.run_worker(processing_scheduler=scheduler))
        try:
            await asyncio.wait_for(committing.wait(), 5)
            self.stop.set()
            done, _ = await asyncio.wait((worker,), timeout=0.01)
            self.assertFalse(done)
            scheduler.offer.assert_not_called()
            stream.aclose.assert_not_awaited()
            self.room.disconnect.assert_not_awaited()
        finally:
            release_commit.set()
            await asyncio.wait_for(worker, 5)
        scheduler.offer.assert_called_once_with(self.assert_saved_frame().id)
        stream.aclose.assert_awaited_once()
        self.assert_room_released()
