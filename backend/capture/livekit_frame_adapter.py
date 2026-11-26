"""Adapt LiveKit RTC room events and video frames to the receiver core."""

import asyncio
from contextlib import ExitStack, aclosing, asynccontextmanager
from functools import cached_property
from io import BytesIO

from livekit import rtc
import numpy as np
from PIL import Image

from backend.capture.frame_receiver import JpegFrame, PublishedTrack


class _LazyJpegFrame(JpegFrame):
    """Encode when the receiver reads jpeg_bytes after sampling."""

    def __init__(self, frame: rtc.VideoFrame):
        object.__setattr__(self, "_frame", frame)
        object.__setattr__(self, "width", frame.width)
        object.__setattr__(self, "height", frame.height)

    @cached_property
    def rgb_pixels(self) -> np.ndarray:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("LiveKit video frame dimensions must be positive")

        rgb24 = rtc.VideoBufferType.RGB24
        frame_type = getattr(self._frame, "type", None)
        if frame_type == rgb24:
            rgb = self._frame
        elif frame_type in (rtc.VideoBufferType.I420, None):
            # SDK frames declare their type. A frame wrapper can supply its own
            # conversion, but its output must still declare RGB24.
            try:
                rgb = self._frame.convert(rgb24)
            except ImportError:
                raise
            except Exception:
                raise ValueError("Could not convert LiveKit video frame to RGB24") from None
        else:
            try:
                name = rtc.VideoBufferType.Name(frame_type)
            except ValueError:
                name = str(frame_type)
            raise ValueError(f"Unsupported LiveKit video buffer format: {name}")

        if rgb.type != rgb24 or (rgb.width, rgb.height) != (self.width, self.height):
            raise ValueError("LiveKit conversion must return RGB24 with the original dimensions")
        pixels = bytes(rgb.data)
        if len(pixels) != self.width * self.height * 3:
            raise ValueError("LiveKit RGB24 pixel buffer size does not match frame dimensions")
        return np.frombuffer(pixels, dtype=np.uint8).reshape(self.height, self.width, 3)

    @cached_property
    def jpeg_bytes(self) -> bytes:
        with Image.fromarray(self.rgb_pixels) as image:
            with BytesIO() as output:
                image.save(output, format="JPEG")
                return output.getvalue()


def _describe(publication, participant) -> PublishedTrack:
    return PublishedTrack(
        sid=publication.sid,
        publisher_identity=participant.identity,
        kind="video" if publication.kind == rtc.TrackKind.KIND_VIDEO else "other",
        source="camera" if publication.source == rtc.TrackSource.SOURCE_CAMERA else "other",
    )


class _RoomPublications:
    def __init__(self, room):
        self.room = room
        self.events = asyncio.Queue()
        self.seen = set()
        self.disconnected = False

    @property
    def name(self) -> str:
        return self.room.name

    def published(self, publication, participant):
        self.events.put_nowait(_describe(publication, participant))

    def disconnect(self, *_):
        self.disconnected = True
        self.events.put_nowait(None)

    def existing_tracks(self):
        for participant in self.room.remote_participants.values():
            for publication in participant.track_publications.values():
                track = _describe(publication, participant)
                self.seen.add(track.sid)
                yield track

    async def new_tracks(self):
        while not self.disconnected:
            track = await self.events.get()
            if track is not None and track.sid not in self.seen:
                self.seen.add(track.sid)
                yield track


def _listen(stack, room, event, callback):
    room.on(event, callback)
    stack.callback(room.off, event, callback)


async def _track_frames(stream, lost):
    if stream is None:
        return
    iterator = aiter(stream)
    while not lost.done():
        next_frame = asyncio.create_task(anext(iterator))
        try:
            await asyncio.wait((next_frame, lost), return_when=asyncio.FIRST_COMPLETED)
            if lost.done():
                return
            yield _LazyJpegFrame(next_frame.result().frame)
        except StopAsyncIteration:
            return
        finally:
            if not next_frame.done():
                next_frame.cancel()
            await asyncio.gather(next_frame, return_exceptions=True)


class LiveKitFrameAdapter:
    """One room connection per adapter. Pass both context managers to the core."""

    def __init__(self, *, url: str, token: str):
        self._url = url
        self._token = token
        self._connected = None

    @asynccontextmanager
    async def connect_room(self):
        if self._connected is not None:
            raise RuntimeError("Adapter already has a room")
        room = rtc.Room()
        connected = self._connected = _RoomPublications(room)
        try:
            with ExitStack() as listeners:
                _listen(listeners, room, "track_published", connected.published)
                _listen(listeners, room, "disconnected", connected.disconnect)
                _listen(listeners, room, "moved", connected.disconnect)
                await room.connect(self._url, self._token, rtc.RoomOptions(auto_subscribe=False))
                yield connected
        finally:
            try:
                await room.disconnect()
            finally:
                self._connected = None

    @asynccontextmanager
    async def open_stream(self, track: PublishedTrack):
        connected = self._connected
        if connected is None:
            raise RuntimeError("Adapter has no room")
        room = connected.room
        participant = room.remote_participants.get(track.publisher_identity)
        publication = participant.track_publications.get(track.sid) if participant else None
        if (
            connected.disconnected or publication is None
            or track.kind != "video" or track.source != "camera"
            or _describe(publication, participant) != track
        ):
            async with aclosing(_track_frames(None, None)) as frames:
                yield frames
            return

        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        lost = loop.create_future()

        def matches(candidate, publisher):
            return candidate.sid == track.sid and publisher.identity == track.publisher_identity

        def subscribed(video, candidate, publisher):
            if matches(candidate, publisher) and not ready.done():
                ready.set_result(video)

        def ended(*_):
            if not lost.done():
                lost.set_result(None)

        def unpublished(candidate, publisher):
            if matches(candidate, publisher):
                ended()

        def unsubscribed(_video, candidate, publisher):
            unpublished(candidate, publisher)

        def participant_left(publisher):
            if publisher.identity == track.publisher_identity:
                ended()

        def subscription_failed(publisher, sid, _error):
            if sid == track.sid and publisher.identity == track.publisher_identity and not ready.done():
                ready.set_exception(RuntimeError("LiveKit camera subscription failed"))

        with ExitStack() as listeners:
            _listen(listeners, room, "track_subscribed", subscribed)
            _listen(listeners, room, "track_unpublished", unpublished)
            _listen(listeners, room, "track_unsubscribed", unsubscribed)
            _listen(listeners, room, "participant_disconnected", participant_left)
            _listen(listeners, room, "track_subscription_failed", subscription_failed)
            _listen(listeners, room, "disconnected", ended)
            _listen(listeners, room, "moved", ended)
            stream = None
            try:
                publication.set_subscribed(True)
                await asyncio.wait((ready, lost), return_when=asyncio.FIRST_COMPLETED)
                if not lost.done():
                    stream = rtc.VideoStream.from_track(track=ready.result(), capacity=1)
                async with aclosing(_track_frames(stream, lost)) as frames:
                    yield frames
            finally:
                if ready.done() and not ready.cancelled():
                    ready.exception()
                ready.cancel()
                lost.cancel()
                try:
                    if stream is not None:
                        await stream.aclose()
                finally:
                    if not connected.disconnected and participant.track_publications.get(track.sid) is publication:
                        publication.set_subscribed(False)
