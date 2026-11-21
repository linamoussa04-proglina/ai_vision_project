import asyncio
import os
import signal
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import jwt
from livekit import rtc
from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.run_frame_worker import ConfigurationError, _serve, load_settings, main, run_frame_service
from backend.tests.test_livekit_frame_adapter import MockRoom

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from models import CameraSession, Frame, User


def test_environment(directory):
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
    }


class FrameServiceConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.environ = test_environment(self.directory)
        Path(self.environ["FRAME_STORAGE_ROOT"]).mkdir()

    def test_valid_configuration_is_accepted_without_credentials_in_repr(self):
        settings = load_settings(self.environ)
        self.assertEqual(settings.storage_root, Path(self.environ["FRAME_STORAGE_ROOT"]).resolve())
        self.assertEqual(settings.retention, timedelta(hours=3))
        self.assertEqual(settings.max_session_duration, timedelta(seconds=600))
        self.assertEqual(settings.poll_interval, 0.02)
        self.assertEqual(settings.token_ttl, timedelta(seconds=60))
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
            patch.dict(os.environ, self.environ),
            patch.dict(sys.modules, {"database": database}),
            patch("backend.run_frame_worker._serve", new_callable=AsyncMock) as serve,
        ):
            self.assertEqual(main(), 0)
        serve.assert_awaited_once_with(load_settings(self.environ), database.SessionLocal)
        database.engine.dispose.assert_called_once()

    def test_entry_point_hides_runtime_error_details(self):
        database = SimpleNamespace(SessionLocal=Mock(), engine=Mock())
        with (
            patch.dict(os.environ, self.environ),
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
        self.environ = test_environment(directory)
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

    def mock_stream(self, *, send_frame):
        waiting = asyncio.Event()

        class Stream:
            async def __aiter__(self):
                if send_frame:
                    frame = rtc.VideoFrame(8, 6, rtc.VideoBufferType.RGB24, b"\x80" * (8 * 6 * 3))
                    yield SimpleNamespace(frame=frame)
                waiting.set()
                await asyncio.Event().wait()

        stream = Stream()
        stream.aclose = AsyncMock()
        self.stream_factory.return_value = stream
        return stream, waiting

    async def run_service(self):
        await run_frame_service(settings=self.settings, session_factory=self.sessions, stop=self.stop)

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

    async def test_invalid_token_ttl_is_rejected_before_polling(self):
        for ttl in ("0.5", "301"):
            with self.subTest(ttl=ttl):
                settings = load_settings(self.environ | {"LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS": ttl})
                sessions = Mock()
                with self.assertRaisesRegex(ConfigurationError, "LIVEKIT_RECEIVER_TOKEN_TTL_SECONDS"):
                    await run_frame_service(settings=settings, session_factory=sessions, stop=self.stop)
                sessions.assert_not_called()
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

        def pause_commit(_session):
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
