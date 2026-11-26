"""Run bounded batches of expired-frame cleanup on a fixed delay."""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from sys import maxsize
from threading import Lock, TIMEOUT_MAX
from time import get_clock_info

from sqlalchemy.orm import Session

from backend.frames.frame_cleanup import CleanupResult, cleanup_expired_frames


logger = logging.getLogger(__name__)
_scheduler_lock = Lock()


async def _run_batch(**options) -> CleanupResult:
    batch = asyncio.create_task(asyncio.to_thread(cleanup_expired_frames, **options))
    try:
        return await asyncio.shield(batch)
    except asyncio.CancelledError:
        # Cancelling the await cannot interrupt an unlink or transaction in the thread.
        finished = asyncio.gather(batch, return_exceptions=True)
        while not finished.done():
            try:
                await asyncio.shield(finished)
            except asyncio.CancelledError:
                continue
        raise


async def schedule_frame_cleanup(
    *,
    session_factory: Callable[[], Session],
    storage_root: Path,
    cleanup_interval: float,
    batch_size: int,
    clock: Callable[[], datetime],
    stop: asyncio.Event,
    max_cleanup_interval: float,
    max_batch_size: int,
) -> None:
    """Run one scheduler per process until stopped, draining any in-flight batch.

    Intervals are in seconds and the first cycle runs immediately. The caller
    supplies both configuration ceilings. Each cycle holds a fixed UTC cutoff and
    waits the full interval after finishing or encountering an error.
    """
    resolution = get_clock_info("monotonic").resolution
    if (
        type(cleanup_interval) not in (int, float)
        or type(max_cleanup_interval) not in (int, float)
        or not resolution <= cleanup_interval <= max_cleanup_interval <= TIMEOUT_MAX
    ):
        raise ValueError("Cleanup interval must be positive, measurable, and within its configured limit")
    if (
        type(batch_size) is not int
        or type(max_batch_size) is not int
        or not 0 < batch_size <= max_batch_size <= maxsize
    ):
        raise ValueError("Cleanup batch size must be a positive integer within its configured limit")
    if stop.is_set():
        return
    if not _scheduler_lock.acquire(blocking=False):
        raise RuntimeError("A frame cleanup scheduler is already running in this process")

    try:
        while not stop.is_set():
            cursor = None
            failed_rows = 0
            try:
                now = clock()
                while not stop.is_set():
                    result = await _run_batch(
                        session_factory=session_factory,
                        storage_root=storage_root,
                        now=now,
                        batch_size=batch_size,
                        after_id=cursor,
                    )
                    failed_rows += len(result.failures)
                    if result.next_cursor is None:
                        break
                    cursor = result.next_cursor
            except Exception:
                # Driver and filesystem exceptions can include private paths.
                logger.warning("Frame cleanup cycle failed")
            if failed_rows:
                logger.warning("Frame cleanup deferred %d rows", failed_rows)

            if not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=cleanup_interval)
                except TimeoutError:
                    pass
    finally:
        _scheduler_lock.release()
