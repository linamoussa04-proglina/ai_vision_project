"""Connect the receiver and private frame storage for one trusted session."""

import asyncio
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from pathlib import Path
from time import monotonic

from sqlalchemy import select
from sqlalchemy.orm import Session

from frame_storage import save_raw_frame
from models import CameraSession, User

from .frame_receiver import receive_frames
from .livekit_frame_adapter import LiveKitFrameAdapter


async def run_camera_session(
    *,
    session_id: str,
    session_factory: Callable[[], Session],
    adapter: LiveKitFrameAdapter,
    storage_root: Path,
    retention: timedelta,
    stop: asyncio.Event,
) -> None:
    """Run one session with a caller-provided, room-scoped subscriber adapter."""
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

    await receive_frames(
        session_id=session_id,
        expected_room=expected_room,
        owner_identity=owner_identity,
        connect_room=adapter.connect_room,
        open_stream=adapter.open_stream,
        monotonic=monotonic,
        save_frame=partial(
            save_raw_frame,
            session_factory=session_factory,
            storage_root=storage_root,
            retention=retention,
        ),
        session_is_active=session_is_active,
        stop=stop,
    )
