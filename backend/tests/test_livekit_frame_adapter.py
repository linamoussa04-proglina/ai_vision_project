import asyncio
import unittest
from collections import defaultdict
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from livekit import rtc
from PIL import Image

from backend.capture.frame_receiver import receive_frames
from backend.capture.frame_selection import FrameSelector
from backend.capture.livekit_frame_adapter import LiveKitFrameAdapter, _LazyJpegFrame


class LiveKitFrameEncodingTests(unittest.TestCase):
    def assert_jpeg_pixels(self, jpeg, size, expected):
        with Image.open(BytesIO(jpeg)) as image:
            self.assertEqual((image.format, image.mode, image.size), ("JPEG", "RGB", size))
            for position in ((0, 0), (size[0] - 1, size[1] - 1)):
                for actual, target in zip(image.getpixel(position), expected):
                    self.assertAlmostEqual(actual, target, delta=5)

    def test_rgb24_uses_original_pixels(self):
        width, height = 9, 7
        color = (20, 120, 230)
        frame = rtc.VideoFrame(
            width, height, rtc.VideoBufferType.RGB24, bytes(color) * (width * height),
        )
        with patch.object(frame, "convert", side_effect=AssertionError("RGB24 needs no conversion")):
            self.assert_jpeg_pixels(_LazyJpegFrame(frame).jpeg_bytes, (width, height), color)

    def test_i420_delegates_rgb24_conversion_and_encodes_returned_pixels(self):
        width, height = 9, 7
        color = (254, 0, 0)
        rgb = SimpleNamespace(
            width=width, height=height, type=rtc.VideoBufferType.RGB24,
            data=bytes(color) * (width * height),
        )
        frame = SimpleNamespace(
            width=width, height=height, type=rtc.VideoBufferType.I420,
            convert=Mock(return_value=rgb),
        )

        self.assert_jpeg_pixels(_LazyJpegFrame(frame).jpeg_bytes, (width, height), color)
        frame.convert.assert_called_once_with(rtc.VideoBufferType.RGB24)

    def test_unsupported_format_is_rejected_without_conversion(self):
        frame = rtc.VideoFrame(8, 6, rtc.VideoBufferType.BGRA, bytes(8 * 6 * 4))
        with patch.object(frame, "convert") as convert:
            with self.assertRaisesRegex(ValueError, "Unsupported LiveKit video buffer format: BGRA"):
                _LazyJpegFrame(frame).jpeg_bytes
        convert.assert_not_called()

    def test_rgb24_buffer_size_must_match_dimensions(self):
        frame = rtc.VideoFrame(8, 6, rtc.VideoBufferType.RGB24, bytes(8 * 6 * 3 + 1))
        with self.assertRaisesRegex(ValueError, "pixel buffer size does not match"):
            _LazyJpegFrame(frame).jpeg_bytes

    def test_conversion_cannot_change_dimensions(self):
        rgb = rtc.VideoFrame(4, 3, rtc.VideoBufferType.RGB24, bytes(4 * 3 * 3))
        frame = SimpleNamespace(width=8, height=6, convert=Mock(return_value=rgb))
        with self.assertRaisesRegex(ValueError, "original dimensions"):
            _LazyJpegFrame(frame).jpeg_bytes


class MockRoom:
    def __init__(self):
        self.name = "expected-room"
        self.remote_participants = {}
        self.listeners = defaultdict(list)
        self.connect = AsyncMock()
        self.disconnect = AsyncMock()

    def on(self, event, callback):
        self.listeners[event].append(callback)

    def off(self, event, callback):
        self.listeners[event].remove(callback)

    def emit(self, event, *args):
        for callback in list(self.listeners[event]):
            callback(*args)


class LiveKitFrameAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.room = MockRoom()
        self.adapter = LiveKitFrameAdapter(url="ws://example.invalid", token="test-placeholder")
        self.enterContext(patch.object(rtc, "Room", return_value=self.room))
        self.open_stream = self.enterContext(patch.object(rtc.VideoStream, "from_track"))
        self.stop = asyncio.Event()
        self.save = AsyncMock()
        self.active = AsyncMock(return_value=True)
        self.clock = Mock(return_value=0.0)

    def publish(self, sid="camera", owner="owner", source=rtc.TrackSource.SOURCE_CAMERA):
        participant = self.room.remote_participants.setdefault(
            owner, SimpleNamespace(identity=owner, track_publications={}),
        )
        publication = SimpleNamespace(sid=sid, kind=rtc.TrackKind.KIND_VIDEO, source=source)
        video = object()

        def subscribe(enabled):
            if enabled:
                self.room.emit("track_subscribed", video, publication, participant)

        publication.set_subscribed = Mock(side_effect=subscribe)
        participant.track_publications[sid] = publication
        self.room.emit("track_published", publication, participant)
        return publication, participant, video

    def stream(self, events):
        class Frames:
            def __aiter__(self):
                return events

        stream = Frames()
        stream.aclose = AsyncMock()
        self.open_stream.return_value = stream
        return stream

    async def receive(self, *, selector=None):
        await receive_frames(
            session_id="session", expected_room="expected-room", owner_identity="owner",
            connect_room=self.adapter.connect_room, open_stream=self.adapter.open_stream,
            monotonic=self.clock, save_frame=self.save, session_is_active=self.active,
            stop=self.stop, selector=selector,
        )

    def assert_room_released(self):
        self.room.disconnect.assert_awaited_once()
        self.assertFalse(any(self.room.listeners.values()))

    async def test_only_selected_owner_frames_are_encoded(self):
        other, _, _ = self.publish("other-camera", "other")
        screen, _, _ = self.publish("screen", source=rtc.TrackSource.SOURCE_SCREENSHARE)
        publication, _, video = self.publish()
        rgb = rtc.VideoFrame(8, 6, rtc.VideoBufferType.RGB24, b"\x80" * (8 * 6 * 3))
        frame = SimpleNamespace(
            width=8, height=6, type=rtc.VideoBufferType.I420, convert=Mock(return_value=rgb),
        )

        async def frames():
            yield SimpleNamespace(frame=frame)
            yield SimpleNamespace(frame=frame)
            self.room.emit("disconnected", None)

        stream = self.stream(frames())
        await asyncio.wait_for(self.receive(), 2)
        self.assertFalse(self.room.connect.await_args.args[2].auto_subscribe)
        publication.set_subscribed.assert_called_once_with(True)
        other.set_subscribed.assert_not_called()
        screen.set_subscribed.assert_not_called()
        self.open_stream.assert_called_once_with(track=video, capacity=1)
        frame.convert.assert_called_once_with(rtc.VideoBufferType.RGB24)
        self.save.assert_awaited_once()
        with Image.open(BytesIO(self.save.await_args.kwargs["jpeg_bytes"])) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (8, 6)))
        stream.aclose.assert_awaited_once()
        self.assert_room_released()

    async def test_new_track_and_track_loss_close_stream(self):
        connected = asyncio.Event()
        reading = asyncio.Event()
        self.room.connect.side_effect = lambda *_: connected.set()

        async def frames():
            reading.set()
            await asyncio.Event().wait()
            yield

        stream = self.stream(frames())
        closed = asyncio.Event()
        stream.aclose.side_effect = closed.set
        receiver = asyncio.create_task(self.receive())
        await asyncio.wait_for(connected.wait(), 2)
        publication, participant, _ = self.publish()
        await asyncio.wait_for(reading.wait(), 2)
        self.room.emit("track_unpublished", publication, participant)
        await asyncio.wait_for(closed.wait(), 2)
        self.room.emit("disconnected", None)
        await asyncio.wait_for(receiver, 2)
        stream.aclose.assert_awaited_once()
        self.save.assert_not_awaited()
        self.assert_room_released()

    async def test_only_sharp_distinct_sampled_candidates_are_encoded_and_saved(self):
        self.publish()
        self.clock.side_effect = [0, 0.5, 1, 1.5, 2, 3, 4]
        sharp = (b"\x00" * 3 + b"\xff" * 3) * 24

        def rgb(data):
            return SimpleNamespace(width=8, height=6, type=rtc.VideoBufferType.RGB24, data=data)

        first = SimpleNamespace(
            width=8, height=6, type=rtc.VideoBufferType.I420, convert=Mock(return_value=rgb(sharp)),
        )
        skipped = SimpleNamespace(
            width=8, height=6, type=rtc.VideoBufferType.I420, convert=Mock(return_value=rgb(sharp)),
        )

        async def frames():
            for frame in (first, skipped, rgb(sharp), skipped, rgb(bytes(144)), rgb(b""), rgb(sharp[::-1])):
                yield SimpleNamespace(frame=frame)
            self.room.emit("disconnected", None)

        self.stream(frames())
        selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
        with patch.object(Image.Image, "save", autospec=True, side_effect=Image.Image.save) as encode:
            await asyncio.wait_for(self.receive(selector=selector), 2)
        skipped.convert.assert_not_called()
        first.convert.assert_called_once_with(rtc.VideoBufferType.RGB24)
        self.assertEqual(encode.call_count, 2)
        self.assertEqual(self.save.await_count, 2)
        for call in self.save.await_args_list:
            with Image.open(BytesIO(call.kwargs["jpeg_bytes"])) as image:
                self.assertEqual((image.format, image.size), ("JPEG", (8, 6)))

    async def test_wrong_room_never_subscribes(self):
        publication, _, _ = self.publish()
        self.room.name = "wrong-room"
        with self.assertRaisesRegex(ValueError, "Connected room"):
            await self.receive()
        publication.set_subscribed.assert_not_called()
        self.assert_room_released()

    async def test_inactive_session_never_connects(self):
        self.active.return_value = False
        await self.receive()
        self.room.connect.assert_not_awaited()

    async def test_subscription_error_releases_resources(self):
        publication, participant, _ = self.publish()

        def fail(enabled):
            if enabled:
                self.room.emit("track_subscription_failed", participant, publication.sid, "failed")

        publication.set_subscribed.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, "camera subscription failed"):
            await asyncio.wait_for(self.receive(), 2)
        self.assertEqual([call.args for call in publication.set_subscribed.call_args_list], [(True,), (False,)])
        self.open_stream.assert_not_called()
        self.assert_room_released()
