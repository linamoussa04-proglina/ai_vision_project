"""Exercise the FastAPI camera worker lifespan with no external services."""

import asyncio
import os
import sys
import unittest
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, sentinel

import httpx


class APIFrameWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        backend_dir = str(Path(__file__).resolve().parents[1])
        self.enterContext(patch.object(sys, "path", [backend_dir, *sys.path]))
        with patch.dict(os.environ, {"DATABASE_URL": "sqlite://", "JWT_SECRET_KEY": "test-key-" * 4}):
            self.api = import_module("main")
        self.app = self.api.app
        self.worker_settings = SimpleNamespace(max_session_duration=timedelta(hours=1))
        self.settings = self.enterContext(patch.object(self.api, "load_settings", return_value=self.worker_settings))
        self.worker = self.enterContext(patch.object(self.api, "run_frame_service", new_callable=AsyncMock))
        self.enterContext(patch.object(self.api.database, "SessionLocal", sentinel.sessions, create=True))

    async def health(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            return await client.get("/health")

    async def test_starts_once_waits_for_readiness_and_drains_on_shutdown(self):
        started = asyncio.Event()
        allow_startup = asyncio.Event()
        stopping = asyncio.Event()
        allow_shutdown = asyncio.Event()
        finished = asyncio.Event()

        async def worker(*, settings, session_factory, stop, ready, telemetry):
            self.assertIs(settings, self.worker_settings)
            self.assertIs(session_factory, sentinel.sessions)
            self.assertFalse(stop.is_set())
            started.set()
            await allow_startup.wait()
            ready.set()
            await stop.wait()
            self.assertIs(telemetry, self.app.state.session_telemetry)
            stopping.set()
            await allow_shutdown.wait()
            finished.set()

        self.worker.side_effect = worker
        lifespan = self.app.router.lifespan_context(self.app)
        startup = asyncio.create_task(lifespan.__aenter__())
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.assertFalse(startup.done())
        finally:
            allow_startup.set()
            await asyncio.wait_for(startup, 2)
        try:
            self.worker.assert_awaited_once()
            self.assertEqual((await self.health()).status_code, 200)
        finally:
            shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
            try:
                await asyncio.wait_for(stopping.wait(), 2)
                self.assertFalse(shutdown.done())
            finally:
                allow_shutdown.set()
                await asyncio.wait_for(shutdown, 2)
        self.assertTrue(finished.is_set())
        self.assertEqual((await self.health()).status_code, 503)

    async def test_invalid_settings_fail_before_worker_starts(self):
        self.settings.side_effect = self.api.ConfigurationError("FRAME_STORAGE_ROOT must be absolute")
        with self.assertRaisesRegex(RuntimeError, "Camera frame worker startup failed: FRAME_STORAGE_ROOT"):
            async with self.app.router.lifespan_context(self.app):
                self.fail("API should not start")
        self.worker.assert_not_called()

    async def test_dependency_error_before_readiness_fails_startup(self):
        self.worker.side_effect = self.api.ConfigurationError("LiveKit RTC could not be loaded")
        with self.assertRaisesRegex(RuntimeError, "Camera frame worker startup failed: LiveKit RTC"):
            async with self.app.router.lifespan_context(self.app):
                self.fail("API should not start")
        self.worker.assert_awaited_once()

    async def test_unexpected_startup_failure_is_sanitized(self):
        self.worker.side_effect = RuntimeError("private startup value")
        with self.assertRaisesRegex(RuntimeError, "Check worker settings and dependencies") as raised:
            async with self.app.router.lifespan_context(self.app):
                self.fail("API should not start")
        self.assertTrue(raised.exception.__suppress_context__)
        self.assertNotIn("private startup value", str(raised.exception))

    async def test_unexpected_worker_exit_logs_error_and_fails_health(self):
        for error in (None, RuntimeError("private runtime value"), asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                exit_worker = asyncio.Event()

                async def worker(*, ready, **_):
                    ready.set()
                    await exit_worker.wait()
                    if error is not None:
                        raise error

                self.worker.side_effect = worker
                with self.assertLogs(self.api.logger, level="ERROR") as logs:
                    async with self.app.router.lifespan_context(self.app):
                        self.assertEqual((await self.health()).status_code, 200)
                        exit_worker.set()
                        await asyncio.wait_for(
                            asyncio.gather(self.app.state.frame_worker_task, return_exceptions=True), 2,
                        )
                        self.assertEqual((await self.health()).status_code, 503)
                self.assertIn("Camera frame worker stopped unexpectedly", logs.output[0])
                self.assertNotIn("private runtime value", "\n".join(logs.output))
