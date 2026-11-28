import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_cleanup import CleanupResult, cleanup_expired_frames
    from backend.frames.frame_cleanup_scheduler import schedule_frame_cleanup
    from models import Frame


_EMPTY_BATCH = CleanupResult(deleted_frames=0, missing_files=0, failures=(), next_cursor=None)
_BATCH_TARGET = "backend.frames.frame_cleanup_scheduler.cleanup_expired_frames"


class FrameCleanupSchedulerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.root = directory / "frames"
        self.root.mkdir()
        self.engine = create_engine(f"sqlite:///{(directory / 'test.sqlite').as_posix()}")
        self.addCleanup(self.engine.dispose)
        Frame.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine)
        self.now = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
        self.interval = 0.03
        self.stop = asyncio.Event()

    def add_frame(self, frame_id, *, expires_at=None, key=None):
        key = key or f"{frame_id}.jpg"
        with self.sessions.begin() as db:
            db.add(Frame(
                id=frame_id, image_path=key,
                expires_at=expires_at or self.now - timedelta(seconds=1),
                captured_at=self.now.replace(tzinfo=None),
            ))
        image = self.root / f"{frame_id}.jpg"
        image.write_bytes(b"frame contents")
        return image

    def frame_ids(self):
        with self.sessions() as db:
            return set(db.scalars(select(Frame.id)))

    async def run_scheduler(self, **overrides):
        arguments = {
            "session_factory": self.sessions,
            "storage_root": self.root,
            "cleanup_interval": self.interval,
            "batch_size": 1,
            "clock": lambda: self.now,
            "stop": self.stop,
            "max_cleanup_interval": 60,
            "max_batch_size": 3,
        }
        await schedule_frame_cleanup(**(arguments | overrides))

    def start_scheduler(self, **overrides):
        scheduler = asyncio.create_task(self.run_scheduler(**overrides))
        self.addAsyncCleanup(self.finish_scheduler, scheduler)
        return scheduler

    async def finish_scheduler(self, scheduler):
        self.stop.set()
        await asyncio.wait_for(scheduler, 5)

    def observe_cycles(self):
        loop = asyncio.get_running_loop()
        cycles = asyncio.Queue()

        def cleanup(**options):
            result = cleanup_expired_frames(**options)
            if result.next_cursor is None:
                loop.call_soon_threadsafe(cycles.put_nowait, None)
            return result

        self.cleanup_calls = self.enterContext(patch(_BATCH_TARGET, side_effect=cleanup))
        return cycles

    async def test_automatic_cleanup_uses_batches_and_preserves_unexpired_frames(self):
        expired = [self.add_frame(f"expired-{index}") for index in range(3)]
        future = self.add_frame("future", expires_at=self.now + timedelta(hours=1))
        cycles = self.observe_cycles()
        self.start_scheduler()
        await asyncio.wait_for(cycles.get(), 5)
        self.assertFalse(any(image.exists() for image in expired))
        self.assertTrue(future.exists())
        self.assertEqual(self.frame_ids(), {"future"})
        batches = [call.kwargs for call in self.cleanup_calls.call_args_list[:4]]
        self.assertEqual([batch["batch_size"] for batch in batches], [1, 1, 1, 1])
        self.assertEqual(
            [batch["after_id"] for batch in batches],
            [None, "expired-0", "expired-1", "expired-2"],
        )

    async def test_repeated_cycles_are_safe_and_use_a_fresh_clock(self):
        image = self.add_frame("expires-later", expires_at=self.now + timedelta(seconds=1))
        cycles = self.observe_cycles()
        self.start_scheduler()
        await asyncio.wait_for(cycles.get(), 5)
        self.assertTrue(image.exists())
        self.now += timedelta(seconds=1)
        await asyncio.wait_for(cycles.get(), 5)
        self.assertFalse(image.exists())
        await asyncio.wait_for(cycles.get(), 5)
        self.assertEqual(self.frame_ids(), set())

    async def test_configured_interval_separates_cycles(self):
        loop = asyncio.get_running_loop()
        calls = asyncio.Queue()

        def cleanup(**_options):
            loop.call_soon_threadsafe(calls.put_nowait, monotonic())
            return _EMPTY_BATCH

        self.enterContext(patch(_BATCH_TARGET, side_effect=cleanup))
        self.start_scheduler()
        first = await asyncio.wait_for(calls.get(), 5)
        second = await asyncio.wait_for(calls.get(), 5)
        self.assertGreaterEqual(second - first, self.interval)

    async def test_invalid_intervals_and_interval_ceilings_are_rejected(self):
        cases = (
            {"cleanup_interval": 0}, {"cleanup_interval": -1}, {"cleanup_interval": float("nan")},
            {"cleanup_interval": float("inf")}, {"cleanup_interval": 61},
            {"cleanup_interval": True}, {"max_cleanup_interval": 0},
            {"max_cleanup_interval": float("inf")},
        )
        with patch(_BATCH_TARGET) as cleanup:
            for options in cases:
                with self.subTest(options=options):
                    with self.assertRaisesRegex(ValueError, "Cleanup interval"):
                        await self.run_scheduler(**options)
        cleanup.assert_not_called()

    async def test_invalid_batch_sizes_and_ceilings_are_rejected(self):
        cases = (
            {"batch_size": 0}, {"batch_size": -1}, {"batch_size": 1.5},
            {"batch_size": True}, {"batch_size": 4}, {"max_batch_size": 0},
        )
        with patch(_BATCH_TARGET) as cleanup:
            for options in cases:
                with self.subTest(options=options):
                    with self.assertRaisesRegex(ValueError, "Cleanup batch size"):
                        await self.run_scheduler(**options)
        cleanup.assert_not_called()

    async def test_stop_wakes_scheduler_during_interval(self):
        cycles = self.observe_cycles()
        scheduler = self.start_scheduler(cleanup_interval=30)
        await asyncio.wait_for(cycles.get(), 5)
        await asyncio.sleep(0)
        await self.finish_scheduler(scheduler)
        self.assertTrue(cycles.empty())

    async def test_failed_cycle_waits_before_retry_and_hides_private_paths(self):
        loop = asyncio.get_running_loop()
        calls = asyncio.Queue()
        private_path = str(self.root / "private.jpg")
        failed = False

        def cleanup(**_options):
            nonlocal failed
            loop.call_soon_threadsafe(calls.put_nowait, monotonic())
            if not failed:
                failed = True
                raise OSError(private_path)
            return _EMPTY_BATCH

        self.enterContext(patch(_BATCH_TARGET, side_effect=cleanup))
        with self.assertLogs("backend.frames.frame_cleanup_scheduler", level="WARNING") as logged:
            scheduler = self.start_scheduler()
            first = await asyncio.wait_for(calls.get(), 5)
            retry = await asyncio.wait_for(calls.get(), 5)
            await self.finish_scheduler(scheduler)
        self.assertGreaterEqual(retry - first, self.interval)
        self.assertEqual([entry.getMessage() for entry in logged.records], ["Frame cleanup cycle failed"])
        self.assertNotIn(private_path, "\n".join(logged.output))

    async def test_failed_row_does_not_block_later_batches(self):
        kept = self.add_frame("bad", key="../private.jpg")
        deleted = self.add_frame("good")
        cycles = self.observe_cycles()
        with self.assertLogs("backend.frames.frame_cleanup_scheduler", level="WARNING") as logged:
            scheduler = self.start_scheduler()
            await asyncio.wait_for(cycles.get(), 5)
            await self.finish_scheduler(scheduler)
        self.assertIn("Frame cleanup deferred 1 rows", "\n".join(logged.output))
        self.assertNotIn("private.jpg", "\n".join(logged.output))
        self.assertEqual(self.frame_ids(), {"bad"})
        self.assertTrue(kept.exists())
        self.assertFalse(deleted.exists())

    async def test_slow_cleanup_does_not_overlap_another_scheduler(self):
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = Event()

        def cleanup(**_options):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise TimeoutError("Test did not release cleanup")
            return _EMPTY_BATCH

        mocked = self.enterContext(patch(_BATCH_TARGET, side_effect=cleanup))
        scheduler = self.start_scheduler()
        self.addCleanup(release.set)
        await asyncio.wait_for(entered.wait(), 5)
        with self.assertRaisesRegex(RuntimeError, "already running"):
            await self.run_scheduler(stop=asyncio.Event())
        done, _ = await asyncio.wait((scheduler,), timeout=self.interval * 2)
        self.assertFalse(done)
        mocked.assert_called_once()
        self.stop.set()
        release.set()
        await self.finish_scheduler(scheduler)

    async def test_shutdown_lets_current_batch_commit_and_releases_database_session(self):
        deleted = self.add_frame("first")
        kept = self.add_frame("second")
        loop = asyncio.get_running_loop()
        committing = asyncio.Event()
        release_commit = Event()

        def pause_commit(_session):
            loop.call_soon_threadsafe(committing.set)
            if not release_commit.wait(5):
                raise TimeoutError("Test did not release commit")

        event.listen(self.sessions, "before_commit", pause_commit)
        scheduler = self.start_scheduler()
        self.addCleanup(release_commit.set)
        await asyncio.wait_for(committing.wait(), 5)
        self.stop.set()
        done, _ = await asyncio.wait((scheduler,), timeout=0.01)
        self.assertFalse(done)
        release_commit.set()
        await self.finish_scheduler(scheduler)
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertFalse(deleted.exists())
        self.assertTrue(kept.exists())
        self.assertEqual(self.frame_ids(), {"second"})
