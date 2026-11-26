import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.capture.frame_supervisor import supervise_sessions
    from models import CameraSession


class FrameSupervisorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        engine = create_engine(f"sqlite:///{(directory / 'test.sqlite').as_posix()}")
        self.addCleanup(engine.dispose)
        CameraSession.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        self.now = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        self.max_duration = timedelta(minutes=10)
        self.poll_interval = 0.01
        self.retry_time = 0.0
        self.polls = asyncio.Queue()
        self.started = asyncio.Queue()
        self.stopped = asyncio.Queue()
        self.stop = asyncio.Event()
        self.worker = AsyncMock(side_effect=self.wait_for_worker_stop)

    def add_session(self, session_id="session", *, age=timedelta(0)):
        with self.sessions.begin() as db:
            db.add(CameraSession(
                id=session_id, status="active",
                started_at=(self.now - age).replace(tzinfo=None),
            ))

    async def wait_for_worker_stop(self, *, session_id, stop):
        self.started.put_nowait(session_id)
        await stop.wait()
        self.stopped.put_nowait(session_id)

    def retry_clock(self):
        self.polls.put_nowait(None)
        return self.retry_time

    def run_supervisor(self, stop):
        return supervise_sessions(
            session_factory=self.sessions,
            worker=self.worker,
            poll_interval=self.poll_interval,
            max_session_duration=self.max_duration,
            clock=lambda: self.now,
            stop=stop,
            retry_clock=self.retry_clock,
        )

    def start_supervisor(self):
        task = asyncio.create_task(self.run_supervisor(self.stop))
        self.addAsyncCleanup(self.finish_supervisor, self.stop, task)
        return task

    @staticmethod
    async def finish_supervisor(stop, task):
        stop.set()
        await asyncio.wait_for(task, 5)

    @staticmethod
    async def next_event(queue):
        return await asyncio.wait_for(queue.get(), 5)

    async def wait_for_polls(self, count=2):
        while not self.polls.empty():
            self.polls.get_nowait()
        for _ in range(count):
            await self.next_event(self.polls)

    async def test_active_session_discovered_after_start(self):
        self.start_supervisor()
        await self.wait_for_polls()
        self.worker.assert_not_called()
        self.add_session()
        self.assertEqual(await self.next_event(self.started), "session")

    async def test_database_stop_signals_worker(self):
        self.add_session()
        self.start_supervisor()
        await self.next_event(self.started)
        with self.sessions.begin() as db:
            db.get(CameraSession, "session").status = "stopped"
        self.assertEqual(await self.next_event(self.stopped), "session")
        await self.wait_for_polls()
        self.worker.assert_awaited_once()

    async def test_expired_session_does_not_start(self):
        self.add_session(age=self.max_duration)
        self.start_supervisor()
        await self.wait_for_polls()
        self.worker.assert_not_called()

    async def test_running_session_is_stopped_when_it_expires(self):
        self.add_session()
        self.start_supervisor()
        await self.next_event(self.started)
        self.now += self.max_duration
        self.assertEqual(await self.next_event(self.stopped), "session")
        await self.wait_for_polls()
        self.worker.assert_awaited_once()

    async def test_repeated_polls_and_second_supervisor_do_not_duplicate_worker(self):
        self.add_session()
        self.start_supervisor()
        await self.next_event(self.started)
        await self.wait_for_polls(4)
        self.worker.assert_awaited_once()
        with self.assertRaisesRegex(RuntimeError, "already running"):
            await self.run_supervisor(asyncio.Event())

    async def test_worker_failure_and_early_exit_retry_with_bounded_backoff(self):
        self.add_session()
        self.retry_time = 1.0

        async def exit_early(*, session_id, stop):
            self.started.put_nowait(session_id)
            if self.worker.await_count == 1:
                raise RuntimeError("simulated failure")

        self.worker.side_effect = exit_early
        with self.assertLogs("backend.capture.frame_supervisor", level="WARNING") as logged:
            supervisor = self.start_supervisor()
            await self.next_event(self.started)
            for attempt, intervals in enumerate((1, 2, 4, 8, 16, 16), start=1):
                await self.wait_for_polls()
                delay = self.poll_interval * intervals
                self.retry_time += delay - self.poll_interval / 2
                await self.wait_for_polls()
                self.assertEqual(self.worker.await_count, attempt)
                self.retry_time += self.poll_interval
                self.assertEqual(await self.next_event(self.started), "session")
            await self.finish_supervisor(self.stop, supervisor)

        self.assertIn("failed unexpectedly", logged.output[0])
        self.assertIn("exited unexpectedly", logged.output[1])

    async def test_restart_discovers_existing_active_session(self):
        self.add_session()
        first = self.start_supervisor()
        self.assertEqual(await self.next_event(self.started), "session")
        await self.finish_supervisor(self.stop, first)
        self.assertEqual(await self.next_event(self.stopped), "session")
        self.stop = asyncio.Event()
        self.start_supervisor()
        self.assertEqual(await self.next_event(self.started), "session")
        self.assertEqual(self.worker.await_count, 2)

    async def test_shutdown_signals_all_workers_and_waits_for_cleanup(self):
        self.add_session("one")
        self.add_session("two")
        release = asyncio.Event()
        exited = asyncio.Queue()

        async def finish_later(*, session_id, stop):
            await self.wait_for_worker_stop(session_id=session_id, stop=stop)
            await release.wait()
            exited.put_nowait(session_id)

        self.worker.side_effect = finish_later
        supervisor = self.start_supervisor()
        self.addCleanup(release.set)
        expected = {"one", "two"}
        self.assertEqual({await self.next_event(self.started) for _ in expected}, expected)
        self.stop.set()
        self.assertEqual({await self.next_event(self.stopped) for _ in expected}, expected)
        self.assertFalse(supervisor.done())
        self.assertTrue(exited.empty())
        release.set()
        await asyncio.wait_for(supervisor, 5)
        self.assertEqual({await self.next_event(exited) for _ in expected}, expected)
