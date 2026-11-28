"""Search a single camera session using the caller's session authorizer."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import HTTPException
from sqlalchemy.orm import Session

from backend.frames.frame_search import FrameSearchResult, search_frames
from models import CameraSession


@dataclass(frozen=True)
class AuthorizedFrameSearchResult(FrameSearchResult):
    """Frame metadata with a relative reference to the protected image route."""

    image_url: str


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def search_authorized_frames(
    db: Session,
    *,
    requester_id: str,
    session_id: str,
    authorize_session: Callable[[str, str, Session], CameraSession | None],
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    ocr_query: str | None = None,
    object_label: str | None = None,
    limit: int = 50,
    clock: Callable[[], datetime] = _utc_now,
    active_frame_max_age: timedelta | None = None,
    question_at: datetime | None = None,
) -> list[AuthorizedFrameSearchResult]:
    """Authorize and search one session in the caller's database transaction.

    Supply requester_id from a trusted authentication dependency and inject
    viewable_session() as authorize_session. Each image request still requires
    authorization by the protected route. The caller owns the database session.
    """
    try:
        authorized_session = authorize_session(session_id, requester_id, db)
    except HTTPException as exc:
        if exc.status_code not in (403, 404):
            raise
        authorized_session = None

    if authorized_session is None or authorized_session.id != session_id:
        raise HTTPException(404, "Session not found")

    if start_at is None and end_at is None:
        if active_frame_max_age is not None and authorized_session.status == "active":
            end_at = question_at if question_at is not None else clock()
            start_at = end_at - active_frame_max_age
            limit = 1
        elif question_at is not None:
            end_at = question_at

    frames = search_frames(
        db, authorized_session_ids={authorized_session.id}, start_at=start_at, end_at=end_at,
        ocr_query=ocr_query, object_label=object_label, limit=limit, clock=clock,
    )
    return [
        AuthorizedFrameSearchResult(
            frame_id=frame.frame_id, session_id=frame.session_id, captured_at=frame.captured_at,
            ocr_text=frame.ocr_text, object_labels=frame.object_labels, width=frame.width,
            height=frame.height, image_url=f"/api/frames/{quote(frame.frame_id, safe='')}/image",
        )
        for frame in frames
    ]
