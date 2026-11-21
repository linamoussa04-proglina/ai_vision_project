"""Issue room-scoped LiveKit credentials for internal frame workers."""

from collections.abc import Callable
from datetime import timedelta
from uuid import uuid4

from livekit import api
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import CameraSession, User


MAX_RECEIVER_TOKEN_TTL = timedelta(minutes=5)


def create_receiver_token(
    *,
    session_id: str,
    session_factory: Callable[[], Session],
    api_key: str | None,
    api_secret: str | None,
    ttl: timedelta,
) -> str:
    """Sign a subscriber token using the room assignment stored in the database."""
    if not api_key or not api_key.strip() or not api_secret or not api_secret.strip():
        raise ValueError("LiveKit server credentials are required")
    # The SDK serializes expiration in whole seconds.
    if not isinstance(ttl, timedelta) or not timedelta(seconds=1) <= ttl <= MAX_RECEIVER_TOKEN_TTL:
        raise ValueError("Receiver token TTL must be between one second and five minutes")

    statement = (
        select(CameraSession.status, CameraSession.livekit_room_name, User.id, User.role)
        .outerjoin(User, User.id == CameraSession.user_id)
        .where(CameraSession.id == session_id)
    )
    with session_factory() as db:
        session = db.execute(statement).one_or_none()

    if session is None:
        raise ValueError("Camera session not found")
    status, room, owner_id, owner_role = session
    if status != "active":
        raise ValueError("Camera session must be active")
    if not room or not room.strip():
        raise ValueError("Camera session has no assigned LiveKit room")
    if not owner_id or owner_role != "camera_user":
        raise ValueError("Camera session has no valid camera owner")

    return (
        api.AccessToken(api_key, api_secret)
        .with_identity(f"receiver_{uuid4().hex}")
        .with_ttl(ttl)
        .with_grants(api.VideoGrants(
            room=room,
            room_join=True,
            can_subscribe=True,
            can_publish=False,
            can_publish_data=False,
        ))
        .to_jwt()
    )
