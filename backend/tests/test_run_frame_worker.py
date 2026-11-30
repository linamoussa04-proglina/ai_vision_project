import asyncio
import os
import signal
import sys
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import jwt
from livekit import rtc
from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.capture.frame_selection import FrameDecision, FrameSelector
from backend.capture.session_telemetry import SessionTelemetry
from backend.enrichment.frame_processing_scheduler import FrameProcessingEvent, FrameProcessingScheduler
from backend.run_frame_worker import ConfigurationError, _serve, load_settings, main, run_frame_service
from backend.tests.test_livekit_frame_adapter import MockRoom

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_cleanup import cleanup_expired_frames
    from backend.frames.frame_storage import save_raw_frame
    from models import CameraSession, Frame, User


def _test_environment(directory):
    return {
        "DATABASE_URL": f"sqlite:///{(directory / 'test.sqlite').as_posix()}",
        "LIVEKIT_URL": "ws://example.invalid",
        "LIVEKIT_API_KEY": "test-key",
        "LIVEKIT_API_SECRET": "frame-service-test-signing-secret-only",
        "FRAME_STORAGE_ROOT": str(directory / "frames"),
        "FRAME_RETENTION_HOURS": "3",
        "FRAME_MAX_SESSION_SECONDS": "600",
        "FRAME_POLL_INTERVAL_SECONDS": "0.02",
        "LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS": "60",
        "FRAME_CLEANUP_INTERVAL_SECONDS": "0.03",
        "FRAME_CLEANUP_BATCH_SIZE": "1",
        "FRAME_MAX_CLEANUP_INTERVAL_SECONDS": "60",
        "FRAME_MAX_CLEANUP_BATCH_SIZE": "4",
    }


class FrameServiceConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.environ = _test_environment(self.directory)
        Path(self.environ["FRAME_STORAGE_ROOT"]).mkdir()
        self.cli_environ = self.environ | {
            "FRAME_MIN_SHARPNESS": "100",
            "FRAME_DUPLICATE_THRESHOLD": "0.95",
            "FRAME_OCR_ENABLED": "false",
            "FRAME_YOLO_ENABLED": "false",
            "FRAME_OCR_PREPROCESSING": "off",
        }

    def test_valid_configuration_is_accepted_without_credentials_in_repr(self):
        settings = load_settings(self.environ)
        self.assertEqual(settings.storage_root, Path(self.environ["FRAME_STORAGE_ROOT"]).resolve())
        self.assertEqual(settings.retention, timedelta(hours=3))
        self.assertEqual(settings.max_session_duration, timedelta(seconds=600))
        self.assertEqual(settings.poll_interval, 0.02)
        self.assertEqual(settings.token_ttl, timedelta(seconds=60))
        self.assertEqual((settings.minimum_sharpness, settings.duplicate_threshold), (100, 0.95))
        self.assertEqual((settings.cleanup_interval, settings.cleanup_batch_size), (0.03, 1))
        self.assertEqual((settings.max_cleanup_interval, settings.max_cleanup_batch_size), (60, 4))
        for key in ("DATABASE_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
            self.assertNotIn(self.environ[key], repr(settings))

    def test_all_settings_are_required(self):
        for key in self.environ:
            with self.subTest(key=key):
                incomplete = self.environ.copy()
                del incomplete[key]
                with self.assertRaisesRegex(ConfigurationError, f"{key} is required"):
                    load_settings(incomplete)

    def test_invalid_retention_polling_and_duration_values_are_rejected(self):
        keys = (
            "FRAME_RETENTION_HOURS", "FRAME_POLL_INTERVAL_SECONDS",
            "FRAME_MAX_SESSION_SECONDS", "LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS",
        )
        for key in keys:
            for value in ("-1", "0", "NaN", "inf", "invalid"):
                with self.subTest(key=key, value=value):
                    with self.assertRaisesRegex(ConfigurationError, key):
                        load_settings(self.environ | {key: value})

    def test_invalid_urls_are_rejected_without_including_their_values(self):
        cases = (
            ("DATABASE_URL", "malformed-dummy-value"),
            ("DATABASE_URL", "sqlite:///:memory:"),
            ("LIVEKIT_URL", "https://example.invalid"),
            ("LIVEKIT_URL", "wss://user:dummy-password@example.invalid"),
            ("LIVEKIT_URL", "wss://example.invalid:not-a-port"),
        )
        for key, value in cases:
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ConfigurationError, key) as raised:
                    load_settings(self.environ | {key: value})
                self.assertNotIn(value, str(raised.exception))

    def test_invalid_cleanup_settings_prevent_startup(self):
        for key, value in (
            ("FRAME_CLEANUP_INTERVAL_SECONDS", "61"),
            ("FRAME_MAX_CLEANUP_INTERVAL_SECONDS", "inf"),
            ("FRAME_CLEANUP_BATCH_SIZE", "5"),
            ("FRAME_CLEANUP_BATCH_SIZE", "0"),
            ("FRAME_CLEANUP_BATCH_SIZE", "1.5"),
            ("FRAME_MAX_CLEANUP_BATCH_SIZE", "0"),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ConfigurationError, key):
                    load_settings(self.environ | {key: value})

    def test_selection_threshold_settings(self):
        settings = load_settings(self.environ | {"FRAME_MIN_SHARPNESS": "0", "FRAME_DUPLICATE_THRESHOLD": "1"})
        self.assertEqual((settings.minimum_sharpness, settings.duplicate_threshold), (0, 1))
        for key, value in (
            ("FRAME_MIN_SHARPNESS", "-1"), ("FRAME_MIN_SHARPNESS", "nan"),
            ("FRAME_DUPLICATE_THRESHOLD", "1.01"), ("FRAME_DUPLICATE_THRESHOLD", "inf"),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ConfigurationError, key):
                    load_settings(self.environ | {key: value})

    def test_enrichment_models_require_explicit_independent_opt_in(self):
        settings = load_settings(self.environ | {
            "FRAME_OCR_MODEL_DIR": "ignored-ocr-path",
            "FRAME_YOLO_CHECKPOINT": "ignored-yolo-path",
        })
        self.assertFalse(settings.ocr_enabled)
        self.assertFalse(settings.yolo_enabled)
        self.assertIsNone(settings.ocr_model_dir)
        self.assertIsNone(settings.yolo_checkpoint)
        for flag, asset in (
            ("FRAME_OCR_ENABLED", "FRAME_OCR_MODEL_DIR"),
            ("FRAME_YOLO_ENABLED", "FRAME_YOLO_CHECKPOINT"),
        ):
            with self.subTest(flag=flag):
                with self.assertRaisesRegex(ConfigurationError, flag):
                    load_settings(self.environ | {flag: "not-a-boolean"})
                with self.assertRaisesRegex(ConfigurationError, f"{asset} is required"):
                    load_settings(self.environ | {flag: "1"})
                model_path = self.directory / "test-model-asset"
                settings = load_settings(self.environ | {flag: "TRUE", asset: str(model_path)})
                self.assertEqual(settings.ocr_enabled, flag == "FRAME_OCR_ENABLED")
                self.assertEqual(settings.yolo_enabled, flag == "FRAME_YOLO_ENABLED")
                self.assertNotIn(model_path.name, repr(settings))

    def test_ocr_preprocessing_defaults_off_and_validates_mode(self):
        self.assertEqual(load_settings(self.environ).ocr_preprocessing, "off")
        for mode in ("off", "on"):
            settings = load_settings(self.environ | {"FRAME_OCR_PREPROCESSING": mode})
            self.assertEqual(settings.ocr_preprocessing, mode)
        with self.assertRaisesRegex(ConfigurationError, "FRAME_OCR_PREPROCESSING"):
            load_settings(self.environ | {"FRAME_OCR_PREPROCESSING": "unknown"})

    def test_engine_disposal_follows_both_tasks_draining(self):
        database = SimpleNamespace(SessionLocal=Mock(), engine=Mock())
        order = []
        database.engine.dispose.side_effect = lambda: order.append("dispose")

        async def supervisor(*, stop, **_):
            await stop.wait()
            order.append("supervisor")

        async def scheduler(*, stop, **_):
            stop.set()
            order.append("scheduler")

        with (
            patch.dict(os.environ, self.cli_environ),
            patch.dict(sys.modules, {"database": database}),
            patch("backend.capture.frame_supervisor.supervise_sessions", side_effect=supervisor),
            patch("backend.frames.frame_cleanup_scheduler.schedule_frame_cleanup", side_effect=scheduler),
        ):
            self.assertEqual(main(), 0)
        self.assertEqual(order, ["scheduler", "supervisor", "dispose"])

    def test_storage_directory_must_exist_be_absolute_and_outside_public_tree(self):
        public = self.directory / "public" / "frames"
        public.mkdir(parents=True)
        for path in ("relative/frames", str(self.directory / "missing"), str(public)):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ConfigurationError, "FRAME_STORAGE_ROOT"):
                    load_settings(self.environ | {"FRAME_STORAGE_ROOT": path})

    def test_entry_point_uses_validated_settings_and_disposes_engine(self):
        database = SimpleNamespace(SessionLocal=Mock(), engine=Mock())
        with (
            patch.dict(os.environ, self.cli_environ),
            patch.dict(sys.modules, {"database": database}),
            patch("backend.run_frame_worker._serve", new_callable=AsyncMock) as serve,
        ):
            self.assertEqual(main(), 0)
        serve.assert_awaited_once_with(load_settings(self.environ), database.SessionLocal)
        database.engine.dispose.assert_called_once()

    def test_entry_point_hides_runtime_error_details(self):
        database = SimpleNamespace(SessionLocal=Mock(), engine=Mock())
        with (
            patch.dict(os.environ, self.cli_environ),
            patch.dict(sys.modules, {"database": database}),
            patch("backend.run_frame_worker._serve", side_effect=RuntimeError(self.environ["LIVEKIT_API_SECRET"])),
            self.assertLogs("backend.run_frame_worker", level="ERROR") as logged,
        ):
            self.assertEqual(main(), 1)
        self.assertEqual(len(logged.records), 1)
        self.assertNotIn(self.environ["LIVEKIT_API_SECRET"], logged.output[0])
        self.assertIsNone(logged.records[0].exc_info)
        database.engine.dispose.assert_called_once()


class FrameServiceIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.environ = _test_environment(directory)
        Path(self.environ["FRAME_STORAGE_ROOT"]).mkdir()
        self.settings = load_settings(self.environ)
        engine = create_engine(self.settings.database_url)
        self.addCleanup(engine.dispose)
        Frame.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        with self.sessions.begin() as db:
            db.add(User(id="camera-owner", role="camera_user"))
            db.add(CameraSession(
                id="session", user_id="camera-owner", status="active",
                livekit_room_name="expected-room",
            ))

        self.room = MockRoom()
        self.enterContext(patch.object(rtc, "Room", return_value=self.room))
        self.stream_factory = self.enterContext(patch.object(rtc.VideoStream, "from_track"))
        self.disconnected = asyncio.Event()
        self.room.disconnect.side_effect = self.disconnected.set
        self.stop = asyncio.Event()

        participant = SimpleNamespace(identity="camera-owner", track_publications={})
        publication = SimpleNamespace(
            sid="camera", kind=rtc.TrackKind.KIND_VIDEO, source=rtc.TrackSource.SOURCE_CAMERA,
        )

        def subscribe(enabled):
            if enabled:
                self.room.emit("track_subscribed", object(), publication, participant)

        publication.set_subscribed = Mock(side_effect=subscribe)
        participant.track_publications[publication.sid] = publication
        self.room.remote_participants[participant.identity] = participant
        self.participant = participant
        self.publication = publication

    @asynccontextmanager
    async def status_api(self, *, settings=None, clock=monotonic):
        settings = settings or self.settings
        with patch.dict(os.environ, {"DATABASE_URL": "sqlite://", "JWT_SECRET_KEY": "test-key-" * 4}):
            api = import_module("main")
        telemetry = SessionTelemetry(settings.max_session_duration, clock=clock)

        def get_db():
            with self.sessions() as db:
                yield db

        with (
            patch.object(api.database, "SessionLocal", self.sessions, create=True),
            patch.object(api, "load_settings", return_value=settings),
            patch.object(api, "SessionTelemetry", return_value=telemetry),
            patch.object(api, "FRAME_STORAGE_ROOT", self.settings.storage_root),
            patch.dict(api.app.dependency_overrides, {
                api.get_db: get_db, api.auth.get_current_user: lambda: "camera-owner",
            }),
        ):
            async with api.app.router.lifespan_context(api.app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=api.app), base_url="http://test",
                ) as client:
                    yield client

    async def session_status(self, client, state=None, **fields):
        async def poll():
            while True:
                response = await client.get("/api/sessions/session/status")
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                if (state is None or payload["receiver_state"] == state) and all(
                    payload[name] == value for name, value in fields.items()
                ):
                    return payload
                await asyncio.sleep(0.01)
        return await asyncio.wait_for(poll(), 4)

    async def test_session_status_follows_camera_arrival_save_staleness_and_disconnect(self):
        self.room.remote_participants.clear()
        samples = asyncio.Queue()
        start_save = asyncio.Event()
        finish_save = asyncio.Event()
        stream = self.stream_factory.return_value
        stream.aclose = AsyncMock()

        async def stream_frames():
            while True:
                yield await samples.get()

        stream.__aiter__.side_effect = stream_frames
        frames = SimpleNamespace(frame=rtc.VideoFrame(
            8, 6, rtc.VideoBufferType.RGB24, (b"\x00" * 3 + b"\xff" * 3) * 24,
        ))

        async def deferred_save(**kwargs):
            start_save.set()
            await finish_save.wait()
            return await save_raw_frame(**kwargs)

        clock = Mock(return_value=100.0)
        with (
            patch("backend.capture.frame_worker.monotonic", side_effect=[0.0, 1.0]),
            patch("backend.frames.image_preprocessing.LowLightCorrection.apply", side_effect=lambda pixels: pixels),
            patch.object(FrameSelector, "select", side_effect=[
                FrameDecision(False, 0, None, "blurry"),
                FrameDecision(False, 0, None, "blurry"),
                FrameDecision(True, 100, None, "accepted"),
            ]),
            patch("backend.capture.frame_worker.save_raw_frame", side_effect=deferred_save),
        ):
            async with self.status_api(clock=clock) as client:
                try:
                    waiting = await self.session_status(client, "waiting", streaming_active=False)
                    self.assertIs(waiting["streaming_active"], False)
                    self.assertEqual(waiting["saved_frame_count"], 0)
                    self.assertEqual((await client.get("/health")).json(), {"status": "ok"})

                    self.room.remote_participants[self.participant.identity] = self.participant
                    self.room.emit("track_published", self.publication, self.participant)
                    samples.put_nowait(frames)
                    receiving = await self.session_status(client, "receiving", last_frame_rejection="blurry")
                    self.assertIs(receiving["streaming_active"], True)
                    self.assertIsNotNone(receiving["last_received_at"])
                    self.assertEqual(receiving["last_frame_rejection"], "blurry")
                    self.assertEqual(receiving["saved_frame_count"], 0)
                    self.assertIsNone(receiving["last_frame_at"])

                    samples.put_nowait(frames)
                    await asyncio.wait_for(start_save.wait(), 4)
                    self.assertEqual((await self.session_status(client))["saved_frame_count"], 0)
                    finish_save.set()
                    saved = await self.session_status(client, saved_frame_count=1, last_frame_rejection=None)
                    row = self.assert_saved_frame()
                    self.assertEqual(saved["saved_frame_count"], 1)
                    self.assertEqual(saved["last_frame_at"], row.captured_at.replace(tzinfo=timezone.utc).isoformat())
                    self.assertIsNone(saved["last_frame_rejection"])

                    clock.return_value = 110.0
                    stale = await self.session_status(client)
                    self.assertIsNone(stale["streaming_active"])
                    self.assertEqual(stale["receiver_state"], "unavailable")
                    self.assertEqual(stale["last_received_at"], saved["last_received_at"])
                    self.assertEqual(stale["saved_frame_count"], 1)

                    self.participant.track_publications.clear()
                    self.room.emit("track_unpublished", self.publication, self.participant)
                    disconnected = await self.session_status(client, "disconnected")
                    self.assertIs(disconnected["streaming_active"], False)
                    self.assertEqual(disconnected["saved_frame_count"], 1)

                    with self.sessions.begin() as db:
                        db.get(CameraSession, "session").status = "stopped"
                    stopped = await self.session_status(client)
                    self.assertEqual(stopped["status"], "stopped")
                    self.assertEqual(stopped["receiver_state"], "stopped")
                    self.assertIs(stopped["streaming_active"], False)
                    self.assertEqual(stopped["saved_frame_count"], 1)
                    await asyncio.wait_for(self.disconnected.wait(), 4)
                finally:
                    finish_save.set()

    async def wait_for_room(self):
        async def poll():
            while not self.room.connect.await_count:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(poll(), 4)

    async def test_session_status_shows_sanitized_receiver_error_while_process_is_healthy(self):
        self.room.remote_participants.clear()
        self.room.connect.side_effect = [RuntimeError("private connection detail"), None]
        async with self.status_api(settings=replace(self.settings, poll_interval=0.5)) as client:
            payload = await self.session_status(client, "error")
            self.assertIsNone(payload["streaming_active"])
            self.assertEqual(payload["saved_frame_count"], 0)
            self.assertNotIn("private connection detail", str(payload))
            self.assertEqual((await client.get("/health")).json(), {"status": "ok"})
            retry = await self.session_status(client, "waiting", streaming_active=False)
            self.assertIsNone(retry["last_received_at"])

    async def test_session_expiry_stops_capture_but_leaves_database_session_active(self):
        self.room.remote_participants.clear()
        async with self.status_api() as client:
            await self.wait_for_room()
            with self.sessions.begin() as db:
                db.get(CameraSession, "session").started_at = datetime.now(timezone.utc) - timedelta(hours=1)
            expired = await self.session_status(client)
            self.assertEqual(expired["status"], "active")
            self.assertEqual(expired["receiver_state"], "expired")
            self.assertIsNone(expired["streaming_active"])
            await asyncio.wait_for(self.disconnected.wait(), 4)

    def mock_stream(self, *, send_frame):
        waiting = asyncio.Event()

        class Stream:
            async def __aiter__(self):
                if send_frame:
                    frame = rtc.VideoFrame(8, 6, rtc.VideoBufferType.RGB24, (b"\x00" * 3 + b"\xff" * 3) * 24)
                    yield SimpleNamespace(frame=frame)
                waiting.set()
                await asyncio.Event().wait()

        stream = Stream()
        stream.aclose = AsyncMock()
        self.stream_factory.return_value = stream
        return stream, waiting

    async def run_service(self, **kwargs):
        await run_frame_service(settings=self.settings, session_factory=self.sessions, stop=self.stop, **kwargs)

    async def finish_service(self, service):
        self.stop.set()
        await asyncio.wait_for(service, 5)

    def assert_pipeline_released(self, stream):
        stream.aclose.assert_awaited_once()
        self.room.disconnect.assert_awaited_once()
        self.assertFalse(any(self.room.listeners.values()))

    def assert_saved_frame(self):
        with self.sessions() as db:
            row = db.scalars(select(Frame)).one()
        self.assertEqual(row.session_id, "session")
        self.assertEqual((row.width, row.height), (8, 6))
        self.assertEqual(row.expires_at - row.captured_at, timedelta(hours=3))
        with Image.open(self.settings.storage_root / row.image_path) as image:
            image.load()
            self.assertEqual((image.format, image.size), ("JPEG", (row.width, row.height)))
        return row

    def processing_factory(self, *, on_event=None):
        processor = Mock()

        def build(*, stop_requested):
            return FrameProcessingScheduler(
                queue_capacity=1, max_queue_age=30, max_retry_attempts=0, retry_backoff=1,
                ocr_enabled=True, ocr_processor=processor, on_event=on_event,
                stop_requested=stop_requested,
            )

        return Mock(side_effect=build), processor

    async def test_invalid_token_ttl_is_rejected_before_polling(self):
        for ttl in ("0.5", "301"):
            with self.subTest(ttl=ttl):
                settings = load_settings(self.environ | {"LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS": ttl})
                sessions = Mock()
                with self.assertRaisesRegex(ConfigurationError, "LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS"):
                    await run_frame_service(settings=settings, session_factory=sessions, stop=self.stop)
                sessions.assert_not_called()
        self.room.connect.assert_not_awaited()

    async def test_missing_opencv_prevents_startup(self):
        sessions = Mock()
        factory = Mock()
        with patch.dict(sys.modules, {"cv2": None}):
            with self.assertRaisesRegex(ConfigurationError, "OpenCV .* could not be loaded"):
                await run_frame_service(
                    settings=self.settings, session_factory=sessions, stop=self.stop,
                    scheduler_factory=factory,
                )
        factory.assert_not_called()
        sessions.assert_not_called()
        self.room.connect.assert_not_awaited()

    async def test_invalid_face_model_prevents_readiness(self):
        ready = asyncio.Event()
        with (
            patch("backend.capture.face_redaction.FaceRedactor.create_detector", side_effect=OSError("private path")),
            self.assertRaisesRegex(ConfigurationError, "could not load the bundled YuNet model") as raised,
        ):
            await self.run_service(ready=ready)
        self.assertFalse(ready.is_set())
        self.assertNotIn("private path", str(raised.exception))
        self.room.connect.assert_not_awaited()

    async def test_active_session_signs_token_and_saves_jpeg_and_database_row(self):
        stream, waiting = self.mock_stream(send_frame=True)
        service = asyncio.create_task(self.run_service())
        self.addAsyncCleanup(self.finish_service, service)
        await asyncio.wait_for(waiting.wait(), 5)

        url, token, options = self.room.connect.await_args.args
        self.assertEqual(url, self.settings.livekit_url)
        self.assertFalse(options.auto_subscribe)
        claims = jwt.decode(
            token, self.settings.livekit_api_secret, algorithms=["HS256"],
            issuer=self.settings.livekit_api_key,
        )
        self.assertTrue(claims["sub"].startswith("receiver_"))
        self.assertEqual(claims["video"], {
            "room": "expected-room", "roomJoin": True, "canSubscribe": True,
            "canPublish": False, "canPublishData": False,
        })
        self.assert_saved_frame()
        await self.finish_service(service)
        self.assert_pipeline_released(stream)

    async def test_committed_frame_is_offered_to_running_scheduler(self):
        stream, _ = self.mock_stream(send_frame=True)
        events = []
        processed = asyncio.Event()

        def record(event):
            events.append(event)
            if event.kind == "succeeded":
                processed.set()

        factory, processor = self.processing_factory(on_event=record)
        service = asyncio.create_task(self.run_service(scheduler_factory=factory))
        self.addAsyncCleanup(self.finish_service, service)
        await asyncio.wait_for(processed.wait(), 5)

        frame = self.assert_saved_frame()
        self.assertIn(FrameProcessingEvent("admitted", frame.id), events)
        processor.assert_called_once_with(frame.id)
        await self.finish_service(service)
        self.assert_pipeline_released(stream)

    async def test_rejected_frame_is_not_offered(self):
        self.settings = replace(self.settings, minimum_sharpness=1e12)
        stream, waiting = self.mock_stream(send_frame=True)
        events = Mock()
        factory, processor = self.processing_factory(on_event=events)
        service = asyncio.create_task(self.run_service(scheduler_factory=factory))
        self.addAsyncCleanup(self.finish_service, service)
        await asyncio.wait_for(waiting.wait(), 5)
        await self.finish_service(service)
        events.assert_not_called()
        processor.assert_not_called()
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(Frame.id)))
        self.assert_pipeline_released(stream)

    async def check_unsuccessful_save(self, *, commit_succeeded):
        stream, _ = self.mock_stream(send_frame=True)
        events = Mock()
        factory, processor = self.processing_factory(on_event=events)
        commit = self.sessions.class_.commit

        def fail_commit(session):
            if commit_succeeded:
                commit(session)
            raise RuntimeError("Simulated frame commit failure")

        self.room.disconnect.side_effect = self.stop.set
        with patch.object(self.sessions.class_, "commit", fail_commit):
            await asyncio.wait_for(self.run_service(scheduler_factory=factory), 5)
        events.assert_not_called()
        processor.assert_not_called()
        if commit_succeeded:
            self.assert_saved_frame()
        else:
            with self.sessions() as db:
                self.assertIsNone(db.scalar(select(Frame.id)))
        self.assert_pipeline_released(stream)

    async def test_failed_save_is_not_offered(self):
        await self.check_unsuccessful_save(commit_succeeded=False)

    async def test_ambiguous_save_is_not_offered(self):
        await self.check_unsuccessful_save(commit_succeeded=True)

    async def test_stop_closes_admission_while_commit_is_in_flight(self):
        stream, _ = self.mock_stream(send_frame=True)
        committing = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        observed = []
        factory, processor = self.processing_factory(on_event=observed.append)

        def pause_commit(db):
            if db.scalar(select(Frame.id)) is not None:
                loop.call_soon_threadsafe(committing.set)
                if not release.wait(5):
                    raise TimeoutError("Test did not release frame commit")

        async def disconnect():
            self.assertEqual([entry.kind for entry in observed], ["admission_stopped"])

        self.room.disconnect.side_effect = disconnect
        event.listen(self.sessions, "before_commit", pause_commit)
        service = asyncio.create_task(self.run_service(scheduler_factory=factory))
        try:
            await asyncio.wait_for(committing.wait(), 5)
            self.stop.set()
            self.assertTrue(factory.call_args.kwargs["stop_requested"]())
            self.room.disconnect.assert_not_awaited()
        finally:
            self.stop.set()
            release.set()
            await self.finish_service(service)
        frame = self.assert_saved_frame()
        self.assertEqual(observed, [FrameProcessingEvent("admission_stopped", frame.id)])
        processor.assert_not_called()
        self.assert_pipeline_released(stream)

    async def test_database_stop_ends_idle_session_and_releases_resources(self):
        stream, waiting = self.mock_stream(send_frame=False)
        service = asyncio.create_task(self.run_service())
        self.addAsyncCleanup(self.finish_service, service)
        await asyncio.wait_for(waiting.wait(), 5)
        with self.sessions.begin() as db:
            db.get(CameraSession, "session").status = "stopped"
        await asyncio.wait_for(self.disconnected.wait(), 5)
        self.assertFalse(service.done())
        self.assert_pipeline_released(stream)
        self.assertEqual(list(self.settings.storage_root.iterdir()), [])

    async def test_shutdown_signal_waits_for_in_flight_commit_and_restores_handlers(self):
        stream, _ = self.mock_stream(send_frame=True)
        committing = asyncio.Event()
        release_commit = Event()
        loop = asyncio.get_running_loop()
        handlers = {}

        def install(signum, handler):
            previous = handlers.get(signum, signal.SIG_DFL)
            handlers[signum] = handler
            return previous

        def pause_commit(db):
            if db.scalar(select(Frame.id)) is None:
                return
            loop.call_soon_threadsafe(committing.set)
            if not release_commit.wait(5):
                raise TimeoutError("Test did not release the commit")

        event.listen(self.sessions, "before_commit", pause_commit)
        with patch.object(signal, "signal", side_effect=install):
            service = asyncio.create_task(_serve(self.settings, self.sessions))
            try:
                await asyncio.wait_for(committing.wait(), 5)
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                done, _ = await asyncio.wait((service,), timeout=0.01)
                self.assertFalse(done)
                stream.aclose.assert_not_awaited()
                self.room.disconnect.assert_not_awaited()
            finally:
                release_commit.set()
                if not service.done() and callable(handlers.get(signal.SIGTERM)):
                    handlers[signal.SIGTERM](signal.SIGTERM, None)
                await asyncio.wait_for(service, 5)
        self.assert_saved_frame()
        self.assert_pipeline_released(stream)
        self.assertTrue(handlers)
        self.assertTrue(all(handler == signal.SIG_DFL for handler in handlers.values()))

    def add_expired_frame(self, frame_id, *, active=False):
        key = f"{frame_id}.jpg"
        image_path = self.settings.storage_root / key
        with Image.new("RGB", (8, 6)) as image:
            image.save(image_path, format="JPEG")
        now = datetime.now(timezone.utc)
        with self.sessions.begin() as db:
            if not active:
                db.add(CameraSession(id="stopped", status="stopped"))
            db.add(Frame(
                id=frame_id, session_id="session" if active else "stopped",
                image_path=key, captured_at=now.replace(tzinfo=None),
                expires_at=now - timedelta(seconds=1),
            ))
        return image_path

    async def test_worker_startup_automatically_cleans_only_eligible_frames(self):
        deleted = self.add_expired_frame("expired")
        retained = self.add_expired_frame("active", active=True)
        stream, connected = self.mock_stream(send_frame=False)
        cleaned = asyncio.Event()
        loop = asyncio.get_running_loop()

        def observe_cleanup(**kwargs):
            result = cleanup_expired_frames(**kwargs)
            if result.deleted_frames:
                loop.call_soon_threadsafe(cleaned.set)
            return result

        self.enterContext(patch(
            "backend.frames.frame_cleanup_scheduler.cleanup_expired_frames", side_effect=observe_cleanup,
        ))
        service = asyncio.create_task(self.run_service())
        self.addAsyncCleanup(self.finish_service, service)
        await asyncio.wait_for(connected.wait(), 5)
        await asyncio.wait_for(cleaned.wait(), 5)
        self.assertFalse(deleted.exists())
        self.assertTrue(retained.exists())
        with self.sessions() as db:
            self.assertEqual(db.scalars(select(Frame.id)).all(), ["active"])
        await self.finish_service(service)
        self.assert_pipeline_released(stream)

    async def test_shutdown_waits_for_cleanup_commit_and_closes_camera_stream(self):
        image_path = self.add_expired_frame("expired")
        stream, connected = self.mock_stream(send_frame=False)
        committing = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()

        def pause_cleanup_commit(db):
            if any(isinstance(row, Frame) for row in db.deleted):
                loop.call_soon_threadsafe(committing.set)
                if not release.wait(5):
                    raise TimeoutError("Test did not release cleanup commit")

        event.listen(self.sessions, "before_commit", pause_cleanup_commit)
        service = asyncio.create_task(self.run_service())
        self.addAsyncCleanup(self.finish_service, service)
        self.addCleanup(release.set)
        try:
            await asyncio.wait_for(committing.wait(), 5)
            await asyncio.wait_for(connected.wait(), 5)
            self.stop.set()
            await asyncio.wait_for(self.disconnected.wait(), 5)
            self.assertFalse(service.done())
        finally:
            release.set()
            await self.finish_service(service)
        self.assertFalse(image_path.exists())
        with self.sessions() as db:
            self.assertIsNone(db.get(Frame, "expired"))
        self.assert_pipeline_released(stream)

    async def test_either_task_failure_signals_peer_and_surfaces_original_exception(self):
        for failing_task in ("supervisor", "scheduler"):
            with self.subTest(task=failing_task):
                stop = asyncio.Event()
                peer_started = asyncio.Event()
                drained = asyncio.Event()
                failure = RuntimeError(f"simulated {failing_task} failure")

                async def fail(*, stop, **_):
                    await peer_started.wait()
                    raise failure

                async def peer(*, stop, **_):
                    peer_started.set()
                    await stop.wait()
                    drained.set()

                with (
                    patch("backend.capture.frame_supervisor.supervise_sessions", side_effect=fail if failing_task == "supervisor" else peer) as supervisor,
                    patch("backend.frames.frame_cleanup_scheduler.schedule_frame_cleanup", side_effect=fail if failing_task == "scheduler" else peer) as scheduler,
                ):
                    with self.assertRaises(RuntimeError) as raised:
                        await asyncio.wait_for(run_frame_service(
                            settings=self.settings, session_factory=self.sessions, stop=stop,
                        ), 5)
                self.assertIs(raised.exception, failure)
                self.assertIs(supervisor.await_args.kwargs["stop"], stop)
                self.assertIs(scheduler.await_args.kwargs["stop"], stop)
                self.assertTrue(drained.is_set())

    async def test_scheduler_is_shared_and_shuts_down_after_workers_and_retention(self):
        calls = []
        scheduler = Mock(spec_set=FrameProcessingScheduler)
        scheduler.start.side_effect = lambda: calls.append("start")
        scheduler.shutdown.side_effect = lambda: calls.append("shutdown")
        factory = Mock(return_value=scheduler)
        capturing = asyncio.Event()
        ready = asyncio.Event()
        sessions = []

        async def capture(*, session_id, processing_scheduler, **_):
            self.assertTrue(ready.is_set())
            self.assertIs(processing_scheduler, scheduler)
            self.assertEqual(calls[0], "start")
            sessions.append(session_id)
            if len(sessions) == 2:
                capturing.set()
            await self.stop.wait()
            calls.append(session_id)

        async def supervise(*, worker, stop, **_):
            await asyncio.gather(*(
                worker(session_id=session_id, stop=asyncio.Event())
                for session_id in ("first", "second")
            ))
            await worker(session_id="late", stop=asyncio.Event())

        async def cleanup(*, stop, **_):
            self.assertEqual(calls[0], "start")
            await stop.wait()
            calls.append("retention")

        with (
            patch("backend.capture.frame_supervisor.supervise_sessions", side_effect=supervise),
            patch("backend.frames.frame_cleanup_scheduler.schedule_frame_cleanup", side_effect=cleanup),
            patch("backend.capture.worker_tokens.create_receiver_token", return_value="test-token") as token,
            patch("backend.capture.frame_worker.run_camera_session", side_effect=capture),
        ):
            service = asyncio.create_task(self.run_service(scheduler_factory=factory, ready=ready))
            try:
                await asyncio.wait_for(capturing.wait(), 5)
            finally:
                await self.finish_service(service)
        self.assertCountEqual(calls[1:-1], ["first", "second", "retention"])
        self.assertEqual(calls[-1], "shutdown")
        self.assertCountEqual([call.kwargs["session_id"] for call in token.call_args_list], ["first", "second"])
        factory.assert_called_once_with(stop_requested=self.stop.is_set)
        scheduler.start.assert_called_once_with()
        scheduler.shutdown.assert_awaited_once_with()

    async def test_stop_during_token_creation_prevents_capture(self):
        entered = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()

        def create_token(**_):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError("Test did not release token creation")
            return "test-token"

        with (
            patch("backend.capture.worker_tokens.create_receiver_token", side_effect=create_token),
            patch("backend.capture.frame_worker.run_camera_session") as capture,
        ):
            service = asyncio.create_task(self.run_service())
            try:
                await asyncio.wait_for(entered.wait(), 5)
                self.stop.set()
            finally:
                self.stop.set()
                release.set()
                await self.finish_service(service)
        capture.assert_not_called()

    async def test_scheduler_startup_failure_prevents_service_tasks_and_keeps_original_error(self):
        for phase in ("construction", "start"):
            with self.subTest(phase=phase):
                self.stop.clear()
                startup_error = RuntimeError(phase)
                ready = asyncio.Event()
                scheduler = Mock(spec_set=FrameProcessingScheduler)
                scheduler.start.side_effect = startup_error
                scheduler.shutdown.side_effect = RuntimeError("cleanup failed")
                factory = Mock(return_value=scheduler)
                if phase == "construction":
                    factory.side_effect = startup_error
                with (
                    patch("backend.capture.frame_supervisor.supervise_sessions") as supervisor,
                    patch("backend.frames.frame_cleanup_scheduler.schedule_frame_cleanup") as cleanup,
                    self.assertRaises(RuntimeError) as raised,
                ):
                    await self.run_service(scheduler_factory=factory, ready=ready)
                self.assertIs(raised.exception, startup_error)
                self.assertFalse(ready.is_set())
                self.assertTrue(self.stop.is_set())
                supervisor.assert_not_called()
                cleanup.assert_not_called()
                if phase == "start":
                    scheduler.shutdown.assert_awaited_once_with()
                else:
                    scheduler.shutdown.assert_not_called()

    async def test_scheduler_shutdown_failure_surfaces_only_without_an_earlier_failure(self):
        for supervisor_fails in (False, True):
            with self.subTest(supervisor_fails=supervisor_fails):
                self.stop.clear()
                supervisor_error = RuntimeError("supervisor failed")
                shutdown_error = RuntimeError("shutdown failed")
                scheduler = Mock(spec_set=FrameProcessingScheduler)
                scheduler.shutdown.side_effect = shutdown_error

                async def supervise(*, stop, **_):
                    if supervisor_fails:
                        raise supervisor_error
                    stop.set()

                with (
                    patch("backend.capture.frame_supervisor.supervise_sessions", side_effect=supervise),
                    self.assertRaises(RuntimeError) as raised,
                ):
                    await self.run_service(scheduler_factory=Mock(return_value=scheduler))
                self.assertIs(raised.exception, supervisor_error if supervisor_fails else shutdown_error)
                scheduler.shutdown.assert_awaited_once_with()

    async def test_repeated_cancellation_waits_for_scheduler_shutdown_and_preserves_cancellation(self):
        stream, connected = self.mock_stream(send_frame=False)
        stopping = asyncio.Event()
        release = asyncio.Event()
        scheduler = Mock(spec_set=FrameProcessingScheduler)

        async def shutdown():
            self.assert_pipeline_released(stream)
            stopping.set()
            await release.wait()
            raise RuntimeError("shutdown failed")

        scheduler.shutdown.side_effect = shutdown
        service = asyncio.create_task(self.run_service(scheduler_factory=Mock(return_value=scheduler)))
        try:
            await asyncio.wait_for(connected.wait(), 5)
            service.cancel("initial cancellation")
            await asyncio.wait_for(stopping.wait(), 5)
            self.assertTrue(self.stop.is_set())
            service.cancel("second cancellation")
            await asyncio.sleep(0)
            self.assertFalse(service.done())
        finally:
            release.set()
            self.stop.set()
            with self.assertRaisesRegex(asyncio.CancelledError, "initial cancellation"):
                await asyncio.wait_for(service, 5)
        scheduler.shutdown.assert_awaited_once_with()

    def configured_model_assets(self):
        models = self.settings.storage_root.parent / "models"
        models.mkdir()
        for filename in ("craft_mlt_25k.pth", "latin_g2.pth", "detector.pt"):
            (models / filename).touch()
        return {
            "FRAME_OCR_ENABLED": "true", "FRAME_OCR_MODEL_DIR": str(models),
            "FRAME_YOLO_ENABLED": "true", "FRAME_YOLO_CHECKPOINT": str(models / "detector.pt"),
        }

    async def test_default_entrypoint_skips_enrichment_factory_and_model_imports(self):
        async def supervise(*, stop, **_):
            stop.set()

        with (
            patch.dict(sys.modules, dict.fromkeys(("torch", "torchvision", "easyocr", "ultralytics"))),
            patch("backend.run_frame_worker.import_module", side_effect=AssertionError("unexpected model import")),
            patch("backend.enrichment.frame_processing_scheduler.FrameProcessingScheduler") as scheduler,
            patch("backend.capture.frame_supervisor.supervise_sessions", side_effect=supervise) as supervisor,
        ):
            await _serve(self.settings, self.sessions)
        scheduler.assert_not_called()
        supervisor.assert_awaited_once()

    async def test_enabled_entrypoint_builds_one_scheduler_with_production_processors(self):
        from backend.enrichment.object_detection import YOLODetector
        from backend.enrichment.ocr_preprocessing import OCRPreprocessor
        from backend.enrichment.ocr_processing import OCRProcessor

        settings = load_settings(self.environ | self.configured_model_assets() | {"FRAME_OCR_PREPROCESSING": "on"})
        reader = Mock()
        reader_type = Mock(return_value=reader)
        model = Mock()

        def load_model(*args, **kwargs):
            self.assertEqual(os.environ["YOLO_OFFLINE"], "true")
            self.assertEqual(os.environ["YOLO_AUTOINSTALL"], "false")
            return model

        model_type = Mock(side_effect=load_model)
        scheduler = Mock(spec_set=FrameProcessingScheduler)
        all_capturing = asyncio.Event()
        sessions = []

        async def capture(*, session_id, processing_scheduler, **_):
            scheduler.start.assert_called_once_with()
            self.assertIs(processing_scheduler, scheduler)
            sessions.append(session_id)
            if len(sessions) == 2:
                all_capturing.set()

        async def supervise(*, worker, stop, **_):
            await asyncio.gather(*(
                worker(session_id=session_id, stop=asyncio.Event()) for session_id in ("one", "two")
            ))
            await stop.wait()

        with (
            patch.dict(os.environ),
            patch.dict(sys.modules, {
                "torch": Mock(), "torchvision": Mock(),
                "easyocr": SimpleNamespace(Reader=reader_type),
                "ultralytics": SimpleNamespace(YOLO=model_type),
            }),
            patch("backend.enrichment.frame_processing_scheduler.FrameProcessingScheduler", return_value=scheduler) as constructor,
            patch("backend.capture.frame_supervisor.supervise_sessions", side_effect=supervise),
            patch("backend.capture.worker_tokens.create_receiver_token", return_value="test-token"),
            patch("backend.capture.frame_worker.run_camera_session", side_effect=capture),
            patch("backend.enrichment.ocr_frame_processor.process_stored_frame") as process_ocr,
            patch("backend.enrichment.object_frame_processor.process_stored_object_frame") as process_yolo,
        ):
            service = asyncio.create_task(_serve(settings, self.sessions))
            try:
                await asyncio.wait_for(all_capturing.wait(), 5)
                constructor.assert_called_once()
                options = constructor.call_args.kwargs
                self.assertTrue(options["ocr_enabled"] and options["yolo_enabled"])
                self.assertFalse(options["stop_requested"]())
                options["ocr_processor"]("saved-id")
                options["yolo_processor"]("saved-id")
            finally:
                service.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(service, 5)

        self.assertCountEqual(sessions, ["one", "two"])
        self.assertTrue(options["stop_requested"]())
        reader_type.assert_called_once_with(
            ["en", "fr"], gpu=False, download_enabled=False,
            model_storage_directory=str(settings.ocr_model_dir.resolve()),
        )
        model_type.assert_called_once_with(str(settings.yolo_checkpoint.resolve()), task="detect")
        ocr = process_ocr.call_args.kwargs["processor"]
        detector = process_yolo.call_args.kwargs["detector"]
        self.assertIsInstance(ocr, OCRProcessor)
        self.assertIsInstance(detector, YOLODetector)
        self.assertIs(ocr._get_reader(), reader)
        self.assertIs(detector._get_model(), model)
        inputs = {"frame_id": "saved-id", "session_factory": self.sessions, "storage_root": settings.storage_root}
        preprocessor = process_ocr.call_args.kwargs["preprocessor"]
        self.assertIsInstance(preprocessor, OCRPreprocessor)
        process_ocr.assert_called_once_with(processor=ocr, preprocessor=preprocessor, **inputs)
        process_yolo.assert_called_once_with(detector=detector, **inputs)
        reader.readtext.assert_not_called()
        model.predict.assert_not_called()
        scheduler.shutdown.assert_awaited_once_with()

    async def test_model_preflight_failure_prevents_scheduler_supervision_and_cleanup(self):
        assets = self.configured_model_assets()
        valid = load_settings(self.environ | assets)
        for settings, modules, message in (
            (replace(valid, ocr_model_dir=Path("relative")), {}, "FRAME_OCR_MODEL_DIR"),
            (replace(valid, ocr_model_dir=self.settings.storage_root), {}, "craft_mlt_25k"),
            (replace(valid, yolo_checkpoint=Path("missing.pt")), {}, "FRAME_YOLO_CHECKPOINT"),
            (replace(valid, yolo_checkpoint=valid.ocr_model_dir / "missing.pt"), {}, "FRAME_YOLO_CHECKPOINT"),
            (replace(valid, yolo_checkpoint=valid.ocr_model_dir / "latin_g2.pth"), {}, "FRAME_YOLO_CHECKPOINT"),
            (valid, {"torch": None}, "torch CPU runtime"),
            (valid, {"torch": Mock(), "torchvision": None}, "torchvision CPU runtime"),
            (valid, {"torch": Mock(), "torchvision": Mock(), "easyocr": None}, "EasyOCR.*imported"),
            (
                replace(valid, ocr_enabled=False),
                {"torch": Mock(), "torchvision": Mock(), "ultralytics": None}, "Ultralytics.*imported",
            ),
            (
                replace(valid, yolo_enabled=False),
                {"torch": Mock(), "torchvision": Mock(),
                 "easyocr": SimpleNamespace(Reader=Mock(side_effect=RuntimeError("sensitive details")))},
                "EasyOCR.*FRAME_OCR_MODEL_DIR",
            ),
            (
                replace(valid, ocr_enabled=False),
                {"torch": Mock(), "torchvision": Mock(),
                 "ultralytics": SimpleNamespace(YOLO=Mock(side_effect=RuntimeError("sensitive details")))},
                "Could not load the local YOLO checkpoint",
            ),
        ):
            with (
                self.subTest(message=message),
                patch.dict(os.environ),
                patch.dict(sys.modules, modules),
                patch("backend.enrichment.frame_processing_scheduler.FrameProcessingScheduler") as scheduler,
                patch("backend.capture.frame_supervisor.supervise_sessions") as supervisor,
                patch("backend.frames.frame_cleanup_scheduler.schedule_frame_cleanup") as cleanup,
                self.assertRaisesRegex(ConfigurationError, message) as raised,
            ):
                await _serve(settings, self.sessions)
            self.assertNotIn("sensitive details", str(raised.exception))
            scheduler.assert_not_called()
            supervisor.assert_not_called()
            cleanup.assert_not_called()

    async def test_each_stage_can_start_without_the_other_model_library(self):
        valid = load_settings(self.environ | self.configured_model_assets())

        async def supervise(*, stop, **_):
            stop.set()

        for ocr_enabled in (True, False):
            with (
                self.subTest(ocr_enabled=ocr_enabled),
                patch.dict(os.environ),
                patch.dict(sys.modules, {
                    "torch": Mock(), "torchvision": Mock(),
                    "easyocr": SimpleNamespace(Reader=Mock()) if ocr_enabled else None,
                    "ultralytics": None if ocr_enabled else SimpleNamespace(YOLO=Mock()),
                }),
                patch("backend.enrichment.frame_processing_scheduler.FrameProcessingScheduler") as constructor,
                patch("backend.capture.frame_supervisor.supervise_sessions", side_effect=supervise),
            ):
                # Preserve the scheduler's synchronous start and asynchronous shutdown interface.
                constructor.return_value = Mock(spec_set=FrameProcessingScheduler)
                await _serve(replace(valid, ocr_enabled=ocr_enabled, yolo_enabled=not ocr_enabled), self.sessions)
            constructor.assert_called_once()
            options = constructor.call_args.kwargs
            self.assertEqual(callable(options["ocr_processor"]), ocr_enabled)
            self.assertEqual(callable(options["yolo_processor"]), not ocr_enabled)
            constructor.return_value.shutdown.assert_awaited_once_with()
