import asyncio
import unittest
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np

from backend.capture.frame_receiver import JpegFrame, PublishedTrack, receive_frames
from backend.capture.frame_selection import FrameSelector
from backend.frames.image_preprocessing import LowLightCorrection


async def events(*items):
    for item in items:
        yield item


class FrameReceiverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.camera = PublishedTrack("camera-track", "owner", "video", "camera")
        self.frame = JpegFrame(b"simulated JPEG", 8, 6)
        self.room = SimpleNamespace(
            name="expected-room",
            existing_tracks=Mock(return_value=[self.camera]),
            new_tracks=Mock(side_effect=events),
        )
        self.stop = asyncio.Event()
        self.active = AsyncMock(return_value=True)
        self.save = AsyncMock()
        self.clock = Mock(return_value=0.0)
        self.frames = Mock(side_effect=lambda: events(self.frame))
        self.subscriptions = []
        self.closed = []

    @asynccontextmanager
    async def connect_room(self):
        try:
            yield self.room
        finally:
            self.closed.append("room")

    @asynccontextmanager
    async def open_stream(self, track):
        self.subscriptions.append(track)
        try:
            yield self.frames()
        finally:
            self.closed.append("stream")

    async def receive(self, **options):
        await receive_frames(
            session_id="session",
            expected_room="expected-room",
            owner_identity="owner",
            connect_room=self.connect_room,
            open_stream=self.open_stream,
            monotonic=self.clock,
            save_frame=self.save,
            session_is_active=self.active,
            stop=self.stop,
            **options,
        )

    async def test_wrong_room_closes_connection_without_subscribing(self):
        self.room.name = "other-room"
        with self.assertRaisesRegex(ValueError, "Connected room"):
            await self.receive()
        self.assertEqual(self.subscriptions, [])
        self.assertEqual(self.closed, ["room"])
        self.save.assert_not_awaited()

    async def test_wrong_publisher_is_rejected(self):
        self.room.existing_tracks.return_value = [
            PublishedTrack("other-track", "other", "video", "camera")
        ]
        await self.receive()
        self.assertEqual(self.subscriptions, [])
        self.save.assert_not_awaited()

    async def test_non_camera_tracks_are_rejected(self):
        self.room.existing_tracks.return_value = [
            PublishedTrack("screen", "owner", "video", "screen_share"),
            PublishedTrack("audio", "owner", "audio", "microphone"),
        ]
        await self.receive()
        self.assertEqual(self.subscriptions, [])
        self.save.assert_not_awaited()

    async def test_existing_camera_track_is_saved(self):
        await self.receive()
        self.assertEqual(self.subscriptions, [self.camera])
        self.save.assert_awaited_once()
        saved = self.save.await_args.kwargs
        self.assertEqual(saved["session_id"], "session")
        self.assertEqual(saved["jpeg_bytes"], self.frame.jpeg_bytes)
        self.assertEqual((saved["width"], saved["height"]), (8, 6))
        self.assertEqual(saved["captured_at"].utcoffset(), timedelta(0))
        self.assertEqual(self.closed, ["stream", "room"])

    async def test_newly_published_camera_track_is_saved(self):
        self.room.existing_tracks.return_value = []
        self.room.new_tracks.side_effect = lambda: events(self.camera)
        await self.receive()
        self.assertEqual(self.subscriptions, [self.camera])
        self.save.assert_awaited_once()

    async def test_samples_at_most_once_per_second_without_catching_up(self):
        self.clock.side_effect = [0.0, 0.9, 1.0, 5.0, 5.1]
        self.frames.side_effect = lambda: events(
            *(JpegFrame(bytes([i]), 8, 6) for i in range(5))
        )
        await self.receive()
        self.assertEqual(
            [call.kwargs["jpeg_bytes"] for call in self.save.await_args_list],
            [b"\x00", b"\x02", b"\x03"],
        )

    async def test_inactive_session_stops_processing(self):
        self.active.side_effect = [True, True, True, False]
        self.frames.side_effect = lambda: events(self.frame, self.frame)
        await self.receive()
        self.save.assert_awaited_once()
        self.assertEqual(self.closed, ["stream", "room"])

    async def test_dark_frame_retries_sharpness_before_redaction_and_periodic_refresh(self):
        stripes = np.tile([40, 40, 50, 50], (32, 8)).astype(np.uint8)
        dark = np.repeat(stripes[:, :, None], 3, axis=2)
        flat = np.full_like(dark, 40)
        self.frames.side_effect = lambda: events(*(
            SimpleNamespace(rgb_pixels=pixels, width=32, height=32)
            for pixels in (flat, dark, dark, dark)
        ))
        self.clock.side_effect = [0, 1, 2, 6]
        selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
        self.assertEqual(selector.select(dark).reason, "blurry")
        original_encoder = Mock()
        rescued_encoder = Mock(return_value=b"redacted JPEG")
        await self.receive(
            selector=selector, low_light=LowLightCorrection(median_limit=85, upper_limit=150, gamma=0.65),
            encode_redacted_jpeg=original_encoder, encode_rescued_jpeg=rescued_encoder, refresh_interval=5,
        )
        original_encoder.assert_not_called()
        self.assertEqual(rescued_encoder.call_count, 2)
        self.assertEqual(self.save.await_count, 2)
        for call in rescued_encoder.call_args_list:
            original, corrected = call.args
            self.assertIs(original, dark)
            self.assertTrue(np.all(corrected > dark))
        for call in self.save.await_args_list:
            self.assertEqual(call.kwargs["jpeg_bytes"], b"redacted JPEG")

    async def test_stationary_soft_view_refreshes_without_moving_camera(self):
        stripes = np.tile([120, 120, 128, 128], (32, 8)).astype(np.uint8)
        soft = np.repeat(stripes[:, :, None], 3, axis=2)
        flat = np.full_like(soft, 120)
        selector = FrameSelector(minimum_sharpness=100, duplicate_threshold=0.95)
        self.assertEqual(selector.select(soft).reason, "blurry")
        self.assertEqual(selector.select(flat, refresh=True, allow_soft_refresh=True).reason, "blurry")
        self.frames.side_effect = lambda: events(*(
            SimpleNamespace(rgb_pixels=pixels, width=32, height=32)
            for pixels in (flat, *(soft for _ in range(16)))
        ))
        self.clock.side_effect = range(17)
        encoder = Mock(return_value=b"redacted JPEG")
        sampled_at = []

        async def save(**_):
            sampled_at.append(self.clock.call_count - 1)

        self.save.side_effect = save
        await self.receive(selector=selector, encode_redacted_jpeg=encoder, refresh_interval=5)
        self.assertEqual(sampled_at, [1, 6, 11, 16])
        self.assertEqual(encoder.call_count, 4)
        self.assertTrue(all(call.args[0] is soft for call in encoder.call_args_list))

    async def test_save_error_releases_resources(self):
        self.save.side_effect = OSError("save failed")
        with self.assertRaisesRegex(OSError, "save failed"):
            await self.receive()
        self.assertEqual(self.closed, ["stream", "room"])

    async def test_stop_releases_idle_room(self):
        waiting = asyncio.Event()

        async def wait_for_tracks():
            waiting.set()
            await asyncio.Event().wait()
            for track in ():
                yield track

        self.room.existing_tracks.return_value = []
        self.room.new_tracks.side_effect = wait_for_tracks
        receiver = asyncio.create_task(self.receive())
        await asyncio.wait_for(waiting.wait(), 2)
        self.stop.set()
        await asyncio.wait_for(receiver, 2)
        self.assertEqual(self.closed, ["room"])

    async def test_stop_waits_for_in_flight_save(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def slow_save(**kwargs):
            started.set()
            await finish.wait()
            self.closed.append("save")

        self.save.side_effect = slow_save
        receiver = asyncio.create_task(self.receive())
        await asyncio.wait_for(started.wait(), 2)
        self.stop.set()
        try:
            done, _ = await asyncio.wait((receiver,), timeout=0.01)
            self.assertFalse(done)
            self.assertEqual(self.closed, [])
        finally:
            finish.set()
            await asyncio.wait_for(receiver, 2)
        self.assertEqual(self.closed, ["save", "stream", "room"])
