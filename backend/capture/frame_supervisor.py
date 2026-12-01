"""Supervise frame receivers in a single process."""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import isfinite
from threading import Lock
from time import monotonic
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from models import CameraSession
from backend.capture.session_telemetry import SessionTelemetry


logger = logging.getLogger(__name__)
_supervisor_lock = Lock()


class SessionWorker(Protocol):
    def __call__(self, *, session_id: str, stop: asyncio.Event) -> Coroutine[Any, Any, None]: ...


@dataclass
class _WorkerState:
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    retry_at: float = 0.0
    retry_exponent: int = 0


def _utc(timestamp: datetime) -> datetime:
    # CameraSession.started_at stores naive UTC in the current schema.
    if timestamp.utcoffset() is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def _active_sessions(session_factory: Callable[[], Session]):
    statement = select(CameraSession.id, CameraSession.started_at).where(
        CameraSession.status == "active"
    )
    with session_factory() as db:
        return db.execute(statement).all()


async def _drain_workers(registry: dict[str, _WorkerState]) -> None:
    for state in registry.values():
        state.stop.set()
    shutdown = asyncio.gather(
        *(state.task for state in registry.values() if state.task is not None),
        return_exceptions=True,
    )
    interrupted = False
    while not shutdown.done():
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError:
            # Keep draining when the caller cancels during graceful shutdown.
            interrupted = True
    if interrupted:
        raise asyncio.CancelledError


async def supervise_sessions(
    *,
    session_factory: Callable[[], Session],
    worker: SessionWorker,
    poll_interval: float,
    max_session_duration: timedelta,
    clock: Callable[[], datetime],
    stop: asyncio.Event,
    retry_clock: Callable[[], float] = monotonic,
    telemetry: SessionTelemetry | None = None,
) -> None:
    """Poll session state and reconcile workers until stopped.

    Workers must finish when their stop event is set. Retry delays grow from
    one polling interval to at most sixteen intervals while a session is eligible.
    """
    if not isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("Polling interval must be finite and positive")
    if max_session_duration <= timedelta(0):
        raise ValueError("Maximum session duration must be positive")
    if stop.is_set():
        return
    if not _supervisor_lock.acquire(blocking=False):
        raise RuntimeError("A frame supervisor is already running in this process")

    registry: dict[str, _WorkerState] = {}
    try:
        while not stop.is_set():
            active = await asyncio.to_thread(_active_sessions, session_factory)
            if stop.is_set():
                break
            cutoff = _utc(clock()) - max_session_duration
            eligible = {
                session_id
                for session_id, started_at in active
                if started_at is not None and _utc(started_at) > cutoff
            }
            now = retry_clock()

            for session_id, state in list(registry.items()):
                if state.task is not None and state.task.done():
                    failed = state.task.cancelled() or state.task.exception() is not None
                    state.task = None
                    if session_id in eligible and not state.stop.is_set():
                        logger.warning(
                            "Frame worker %s unexpectedly; retry scheduled",
                            "failed" if failed else "exited",
                        )
                        state.retry_at = now + poll_interval * 2**state.retry_exponent
                        state.retry_exponent = min(state.retry_exponent + 1, 4)
                if session_id not in eligible:
                    state.stop.set()
                    state.retry_at = now
                    state.retry_exponent = 0
                    if state.task is None:
                        del registry[session_id]
                        if telemetry is not None:
                            telemetry.discard(session_id)

            for session_id in eligible:
                if session_id not in registry:
                    registry[session_id] = _WorkerState(retry_at=now)
                state = registry[session_id]
                if state.task is None and now >= state.retry_at:
                    state.stop.clear()
                    state.task = asyncio.create_task(worker(session_id=session_id, stop=state.stop))

            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_interval)
            except TimeoutError:
                pass
    finally:
        try:
            await _drain_workers(registry)
        finally:
            if telemetry is not None:
                telemetry.clear()
            _supervisor_lock.release()
