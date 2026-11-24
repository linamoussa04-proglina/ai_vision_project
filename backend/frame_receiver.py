"""SDK-independent receiver for one camera session."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from numpy import ndarray

from .frame_selection import FrameSelector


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
        async with connect_room() as room:
            if room.name != expected_room:
                raise ValueError("Connected room does not match the camera session")
            async for track in _published_tracks(room):
                if stop.is_set() or not await session_is_active():
                    return
                if (
                    track.publisher_identity != owner_identity
                    or track.kind != "video"
                    or track.source != "camera"
                ):
                    continue
                async with open_stream(track) as frames:
                    async for frame in frames:
                        if stop.is_set() or not await session_is_active():
                            return
                        now = monotonic()
                        if now - last_sample < 1.0:
                            continue
                        last_sample = now
                        if selector is not None:
                            try:
                                pixels = frame.rgb_pixels
                            except ValueError:
                                continue
                            if not selector.select(pixels).keep:
                                continue
                        await _finish_save(save_frame(
                            session_id=session_id,
                            captured_at=datetime.now(timezone.utc),
                            jpeg_bytes=frame.jpeg_bytes,
                            width=frame.width,
                            height=frame.height,
                        ))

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
