"""Connect the receiver and private frame storage for one trusted session."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.frames.frame_storage import SavedRawFrame, save_raw_frame
from models import CameraSession, User

from backend.capture.face_redaction import FaceRedactor
from backend.enrichment.frame_processing_scheduler import FrameProcessingScheduler
from backend.capture.frame_receiver import receive_frames
from backend.capture.frame_selection import DEFAULT_DUPLICATE_THRESHOLD, DEFAULT_MIN_SHARPNESS, FrameSelector
from backend.capture.livekit_frame_adapter import LiveKitFrameAdapter
from backend.capture.session_telemetry import ReceiverTelemetry
from backend.frames.image_preprocessing import LowLightCorrection


# Capture rescue runs only after the original fails the sharpness check.
_CAPTURE_LOW_LIGHT = LowLightCorrection(median_limit=85, upper_limit=150, gamma=0.65)
_FRAME_REFRESH_SECONDS = 5.0


async def run_camera_session(
    *,
    session_id: str,
    session_factory: Callable[[], Session],
    adapter: LiveKitFrameAdapter,
    storage_root: Path,
    retention: timedelta,
    stop: asyncio.Event,
    minimum_sharpness: float = DEFAULT_MIN_SHARPNESS,
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
    processing_scheduler: FrameProcessingScheduler | None = None,
    telemetry: ReceiverTelemetry | None = None,
) -> None:
    """Run one session with a room-scoped adapter and optional caller-owned scheduler."""
    if stop.is_set():
        return
    if retention <= timedelta(0):
        raise ValueError("Retention must be positive")

    def load_session():
        statement = (
            select(CameraSession.user_id, CameraSession.livekit_room_name)
            .join(User, User.id == CameraSession.user_id)
            .where(
                CameraSession.id == session_id,
                CameraSession.status == "active",
                User.role == "camera_user",
            )
        )
        with session_factory() as db:
            return db.execute(statement).one_or_none()

    expected = await asyncio.to_thread(load_session)
    if expected is None or not all(expected) or not expected[1].strip():
        raise ValueError("An active session with a known camera owner and room is required")
    owner_identity, expected_room = expected

    async def session_is_active() -> bool:
        return await asyncio.to_thread(load_session) == expected

    async def save_frame(
        *, session_id: str, captured_at: datetime, jpeg_bytes: bytes, width: int, height: int,
    ) -> SavedRawFrame:
        saved = await save_raw_frame(
            session_id=session_id,
            captured_at=captured_at,
            jpeg_bytes=jpeg_bytes,
            width=width,
            height=height,
            session_factory=session_factory,
            storage_root=storage_root,
            retention=retention,
        )
        if telemetry is not None:
            telemetry.saved()
        if processing_scheduler is not None:
            processing_scheduler.offer(saved.id)
        return saved

    redactor = FaceRedactor()
    await receive_frames(
        session_id=session_id,
        expected_room=expected_room,
        owner_identity=owner_identity,
        connect_room=adapter.connect_room,
        open_stream=adapter.open_stream,
        monotonic=monotonic,
        save_frame=save_frame,
        session_is_active=session_is_active,
        stop=stop,
        selector=FrameSelector(minimum_sharpness=minimum_sharpness, duplicate_threshold=duplicate_threshold),
        encode_redacted_jpeg=redactor.encode_jpeg,
        encode_rescued_jpeg=redactor.encode_rescued_jpeg,
        low_light=_CAPTURE_LOW_LIGHT,
        refresh_interval=_FRAME_REFRESH_SECONDS,
        telemetry=telemetry,
    )
