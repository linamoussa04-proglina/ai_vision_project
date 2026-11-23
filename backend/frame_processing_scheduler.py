"""Best-effort post-save enrichment. Pending jobs are lost on process restart.

Cancelling or timing out a thread await cannot forcibly interrupt native inference.
Shutdown waits for the processor call already running in the dedicated thread.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import TIMEOUT_MAX
from time import monotonic
from typing import Literal


logger = logging.getLogger(__name__)
Processor = Callable[[str], object]
Stage = Literal["ocr", "yolo"]


class TransientProcessingError(RuntimeError):
    """An injected processor has identified a retryable failure."""


@dataclass(frozen=True)
class FrameProcessingEvent:
    kind: str
    frame_id: str
    stage: Stage | None = None
    attempt: int | None = None


@dataclass(frozen=True)
class _Job:
    frame_id: str
    admitted_at: float


async def _wait_for_retry(stop: asyncio.Event, delay: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
    except TimeoutError:
        pass


class FrameProcessingScheduler:
    """Run injected processors for trusted, committed frame IDs on one event loop.

    Capacity counts waiting frames. One more frame can be in flight. A frame
    stays deduplicated until its enabled stages and retries finish. Queue age
    applies when dequeuing. Retry attempts are additional tries at a fixed delay.
    The optional event hook and stop check run inline and must be nonblocking.
    The external stop check gates admissions only. Call shutdown to stop processing.
    """

    def __init__(
        self,
        *,
        queue_capacity: int,
        max_queue_age: float,
        max_retry_attempts: int,
        retry_backoff: float,
        ocr_enabled: bool = False,
        yolo_enabled: bool = False,
        ocr_processor: Processor | None = None,
        yolo_processor: Processor | None = None,
        on_event: Callable[[FrameProcessingEvent], None] | None = None,
        clock: Callable[[], float] = monotonic,
        wait_for_retry: Callable[[asyncio.Event, float], Awaitable[None]] = _wait_for_retry,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        if type(queue_capacity) is not int or queue_capacity <= 0:
            raise ValueError("Queue capacity must be a positive integer")
        if type(max_retry_attempts) is not int or max_retry_attempts < 0:
            raise ValueError("Maximum retry attempts must be a nonnegative integer")
        for name, value in (("Maximum queue age", max_queue_age), ("Retry backoff", retry_backoff)):
            if type(value) not in (int, float) or not 0 < value <= TIMEOUT_MAX:
                raise ValueError(f"{name} must be positive and within the supported timer range")

        self._processors: dict[Stage, Processor] = {}
        for stage, enabled, processor in (("ocr", ocr_enabled, ocr_processor), ("yolo", yolo_enabled, yolo_processor)):
            if type(enabled) is not bool:
                raise ValueError("Processing flags must be boolean")
            if enabled:
                if not callable(processor):
                    raise ValueError(f"An enabled {stage} stage requires a processor")
                self._processors[stage] = processor

        self._queue: asyncio.Queue[_Job | None] = asyncio.Queue(maxsize=queue_capacity)
        self._pending: set[str] = set()
        self._stop = asyncio.Event()
        self._consumer: asyncio.Task[None] | None = None
        self._max_queue_age = max_queue_age
        self._max_retry_attempts = max_retry_attempts
        self._retry_backoff = retry_backoff
        self._clock = clock
        self._on_event = on_event
        self._wait_for_retry = wait_for_retry
        self._stop_requested = stop_requested

    def start(self) -> None:
        """Start the single consumer on the caller's running event loop."""
        if self._stop.is_set():
            raise RuntimeError("Frame processing scheduler has shut down")
        if self._processors and self._consumer is None:
            loop = asyncio.get_running_loop()
            self._consumer = loop.create_task(self._consume(), name="frame-processing")

    def offer(self, frame_id: str) -> bool:
        """Admit a saved frame without waiting for queue capacity or reading it."""
        if not isinstance(frame_id, str) or not frame_id.strip() or "\0" in frame_id:
            raise ValueError("Expected a saved frame ID")
        if self._stop.is_set():
            self._emit("closed", frame_id)
            return False
        if self._stop_requested is not None:
            try:
                stopped = bool(self._stop_requested())
            except (Exception, asyncio.CancelledError):
                self._emit("admission_check_failed", frame_id)
                return False
            if stopped:
                self._emit("admission_stopped", frame_id)
                return False

        if not self._processors:
            self._emit("disabled", frame_id)
        elif self._consumer is None or self._consumer.done():
            self._emit("not_running", frame_id)
        elif frame_id in self._pending:
            self._emit("duplicate", frame_id)
        else:
            try:
                self._queue.put_nowait(_Job(frame_id, self._clock()))
            except asyncio.QueueFull:
                self._emit("queue_full", frame_id)
            else:
                self._pending.add(frame_id)
                self._emit("admitted", frame_id)
                return True
        return False

    async def shutdown(self) -> None:
        """Discard waiting work and wait for the active processor to finish."""
        consumer = self._consumer
        if not self._stop.is_set():
            self._stop.set()
            self._discard_queue()
            if consumer is not None and not consumer.done():
                self._queue.put_nowait(None)
        if consumer is None:
            return

        interrupted = False
        while not consumer.done():
            try:
                await asyncio.shield(consumer)
            except asyncio.CancelledError:
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError
        consumer.result()

    def _discard_queue(self) -> None:
        while not self._queue.empty():
            job = self._queue.get_nowait()
            if job is not None:
                self._pending.discard(job.frame_id)
                self._emit("discarded", job.frame_id)
            self._queue.task_done()

    async def _consume(self) -> None:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="frame-processing")
        try:
            while True:
                job = await self._queue.get()
                try:
                    if job is None:
                        return
                    if self._clock() - job.admitted_at >= self._max_queue_age:
                        self._emit("queue_expired", job.frame_id)
                        continue
                    for stage, processor in self._processors.items():
                        if self._stop.is_set():
                            self._emit("discarded", job.frame_id, stage)
                        else:
                            await self._process(executor, processor, job.frame_id, stage)
                finally:
                    if job is not None:
                        self._pending.discard(job.frame_id)
                    self._queue.task_done()
        finally:
            self._stop.set()
            self._discard_queue()
            executor.shutdown(wait=True)

    async def _process(self, executor: ThreadPoolExecutor, processor: Processor, frame_id: str, stage: Stage) -> None:
        for attempt in range(1, self._max_retry_attempts + 2):
            try:
                await self._invoke(executor, processor, frame_id)
            except TransientProcessingError:
                if attempt > self._max_retry_attempts:
                    self._emit("retry_exhausted", frame_id, stage, attempt)
                    return
                if not self._stop.is_set():
                    self._emit("retry_scheduled", frame_id, stage, attempt)
                    await self._wait_for_retry(self._stop, self._retry_backoff)
                if self._stop.is_set():
                    self._emit("discarded", frame_id, stage, attempt)
                    return
            except Exception:
                # Storage, image, and model failures may include private details.
                self._emit("failed", frame_id, stage, attempt)
                return
            else:
                self._emit("succeeded", frame_id, stage, attempt)
                return

    @staticmethod
    async def _invoke(executor: ThreadPoolExecutor, processor: Processor, frame_id: str) -> None:
        work = asyncio.get_running_loop().run_in_executor(executor, processor, frame_id)
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            finished = asyncio.gather(work, return_exceptions=True)
            while not finished.done():
                try:
                    await asyncio.shield(finished)
                except asyncio.CancelledError:
                    continue
            raise

    def _emit(self, kind: str, frame_id: str, stage: Stage | None = None, attempt: int | None = None) -> None:
        if self._on_event is not None:
            try:
                self._on_event(FrameProcessingEvent(kind, frame_id, stage, attempt))
            except (Exception, asyncio.CancelledError):
                logger.warning("Frame processing event hook failed")
