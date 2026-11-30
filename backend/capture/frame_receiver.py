"""SDK-independent receiver for one camera session."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from numpy import ndarray

from backend.capture.frame_selection import FrameSelector
from backend.capture.session_telemetry import ReceiverTelemetry
from backend.frames.image_preprocessing import LowLightCorrection


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PublishedTrack:
    sid: str
    publisher_identity: str
    kind: str
    source: str


@dataclass(frozen=True)
class JpegFrame:
    jpeg_bytes: bytes
    width: int
    height: int

    @property
    def rgb_pixels(self) -> ndarray | None:
        return None


class ConnectedRoom(Protocol):
    """Adapter with auto-subscribe disabled and publication events already buffered."""

    name: str

    def existing_tracks(self) -> Iterable[PublishedTrack]: ...

    def new_tracks(self) -> AsyncIterator[PublishedTrack]: ...


class SaveFrame(Protocol):
    def __call__(
        self, *, session_id: str, captured_at: datetime, jpeg_bytes: bytes,
        width: int, height: int,
    ) -> Awaitable[object]: ...


async def _published_tracks(room: ConnectedRoom) -> AsyncIterator[PublishedTrack]:
    for track in room.existing_tracks():
        yield track
    async for track in room.new_tracks():
        yield track


async def _finish_save(save: Awaitable[object]) -> None:
    # Storage can be running in a thread. Cancellation must not abandon the write.
    pending = asyncio.ensure_future(save)
    try:
        await asyncio.shield(pending)
    except asyncio.CancelledError:
        await pending
        raise


async def receive_frames(
    *,
    session_id: str,
    expected_room: str,
    owner_identity: str,
    connect_room: Callable[[], AbstractAsyncContextManager[ConnectedRoom]],
    open_stream: Callable[[PublishedTrack], AbstractAsyncContextManager[AsyncIterator[JpegFrame]]],
    monotonic: Callable[[], float],
    save_frame: SaveFrame,
    session_is_active: Callable[[], Awaitable[bool]],
    stop: asyncio.Event,
    selector: FrameSelector | None = None,
    encode_redacted_jpeg: Callable[[ndarray], bytes] | None = None,
    low_light: LowLightCorrection | None = None,
    encode_rescued_jpeg: Callable[[ndarray, ndarray], bytes] | None = None,
    refresh_interval: float | None = None,
    telemetry: ReceiverTelemetry | None = None,
) -> None:
    """Receive until stopped, inactive, or disconnected.

    The room adapter ends its publication iterator on disconnect. The stream
    adapter bounds its buffer to one frame and closes on track loss or disconnect.
    Set stop when the session ends so an idle receiver can exit immediately.
    """
    async def receive() -> None:
        if not await session_is_active() or stop.is_set():
            return
        last_sample = float("-inf")
        last_saved = float("-inf")
        last_quality_warning = float("-inf")
        first_sample = None
        redaction_failed = False
        async with connect_room() as room:
            if room.name != expected_room:
                raise ValueError("Connected room does not match the camera session")
            if telemetry is not None:
                telemetry.set_state("waiting", False)
            async for track in _published_tracks(room):
                if stop.is_set() or not await session_is_active():
                    return
                if (
                    track.publisher_identity != owner_identity
                    or track.kind != "video"
                    or track.source != "camera"
                ):
                    continue
                if telemetry is not None:
                    telemetry.set_state("waiting")
                async with open_stream(track) as frames:
                    async for frame in frames:
                        if stop.is_set():
                            return
                        now = monotonic()
                        if now - last_sample < 1.0:
                            continue
                        last_sample = now
                        if telemetry is not None:
                            telemetry.received()
                        if first_sample is None:
                            first_sample = now
                        if not await session_is_active() or stop.is_set():
                            return
                        pixels = None
                        if selector is not None or encode_redacted_jpeg is not None:
                            try:
                                pixels = frame.rgb_pixels
                            except ValueError:
                                if telemetry is not None:
                                    telemetry.rejected("invalid_image")
                                continue
                        rescued = None
                        if selector is not None:
                            refresh = refresh_interval is not None and now - last_saved >= refresh_interval
                            decision = selector.select(pixels, refresh=refresh)
                            candidate = pixels
                            if decision.reason == "blurry" and pixels is not None:
                                if low_light is not None and encode_rescued_jpeg is not None:
                                    candidate = await asyncio.to_thread(low_light.apply, pixels)
                                    if candidate is not pixels:
                                        decision = selector.select(candidate, refresh=refresh)
                                if decision.reason == "blurry" and refresh:
                                    decision = selector.select(candidate, refresh=True, allow_soft_refresh=True)
                            if not decision.keep:
                                if telemetry is not None:
                                    telemetry.rejected(decision.reason)
                                if (
                                    refresh and now - max(first_sample, last_saved) >= 10
                                    and now - last_quality_warning >= 15
                                ):
                                    logger.warning(
                                        "No usable camera frame for at least ten seconds (last decision: %s, sharpness: %s)",
                                        decision.reason, decision.sharpness_score,
                                    )
                                    last_quality_warning = now
                                continue
                            if candidate is not pixels:
                                rescued = candidate
                        captured_at = datetime.now(timezone.utc)
                        if encode_redacted_jpeg is not None:
                            if pixels is None:
                                if telemetry is not None:
                                    telemetry.rejected("invalid_image")
                                continue
                            try:
                                if rescued is not None and encode_rescued_jpeg is not None:
                                    jpeg_bytes = await asyncio.to_thread(encode_rescued_jpeg, pixels, rescued)
                                else:
                                    jpeg_bytes = await asyncio.to_thread(encode_redacted_jpeg, pixels)
                            except Exception:
                                if telemetry is not None:
                                    telemetry.rejected("redaction_failed")
                                if not redaction_failed:
                                    logger.warning("Skipping saved frames because face redaction failed")
                                redaction_failed = True
                                continue
                            redaction_failed = False
                            if stop.is_set():
                                return
                        else:
                            jpeg_bytes = frame.jpeg_bytes
                        await _finish_save(save_frame(
                            session_id=session_id,
                            captured_at=captured_at,
                            jpeg_bytes=jpeg_bytes,
                            width=frame.width,
                            height=frame.height,
                        ))
                        last_saved = now
                if telemetry is not None:
                    telemetry.set_state("disconnected", False)

    if stop.is_set():
        return
    worker = asyncio.create_task(receive())
    stopping = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait((worker, stopping), return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopping.cancel()
        if not worker.done():
            worker.cancel()
        cleanup = asyncio.gather(worker, stopping, return_exceptions=True)
        interrupted = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True
        worker_result, _ = cleanup.result()
        if interrupted:
            raise asyncio.CancelledError
        if isinstance(worker_result, BaseException) and not isinstance(worker_result, asyncio.CancelledError):
            raise worker_result
