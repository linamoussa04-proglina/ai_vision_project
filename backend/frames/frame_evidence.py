"""Load bounded, private frame evidence for an authenticated server-side caller."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
from itertools import islice
from pathlib import Path

from fastapi import HTTPException
from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.frames.frame_access import available_frame_path, open_private_jpeg
from models import CameraSession, Frame, FrameObject


@dataclass(frozen=True)
class FrameEvidence:
    """Internal evidence. OCR text is untrusted data and JPEG bytes stay server-side."""

    frame_id: str
    session_id: str
    captured_at: datetime | None
    ocr_text: str | None
    object_labels: tuple[str, ...]
    jpeg_bytes: bytes = field(repr=False)
    mime_type: str = field(default="image/jpeg", init=False)


class FrameEvidenceError(RuntimeError):
    """The database evidence lookup failed."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def load_frame_evidence(
    *,
    requester_id: str,
    session_id: str,
    frame_ids: Iterable[str],
    session_factory: Callable[[], Session],
    authorize_session: Callable[[str, str, Session], CameraSession | None],
    storage_root: Path,
    max_frames: int,
    max_total_jpeg_bytes: int,
    clock: Callable[[], datetime] = _utc_now,
) -> list[FrameEvidence]:
    """Read evidence in selection order from one authorized camera session.

    Supply a trusted authenticated requester, viewable_session(), and a factory
    for fresh sessions. Consider at most the first max_frames selection slots,
    ignoring duplicates and unavailable entries. Bytes read from a corrupt image
    still count against the byte budget. Files and the database session close
    before the result reaches the caller.
    """
    if type(max_frames) is not int or max_frames <= 0:
        raise ValueError("Maximum evidence frame count must be a positive integer")
    if type(max_total_jpeg_bytes) is not int or max_total_jpeg_bytes <= 0:
        raise ValueError("Maximum evidence bytes must be a positive integer")
    if isinstance(frame_ids, (str, bytes)):
        raise ValueError("Evidence frame IDs must be an iterable of IDs")
    if not isinstance(session_id, str) or not session_id or "\0" in session_id:
        raise HTTPException(404, "Session not found")

    try:
        with session_factory() as db, db.no_autoflush:
            try:
                authorized = authorize_session(session_id, requester_id, db)
            except HTTPException as exc:
                if exc.status_code not in (403, 404):
                    raise
                authorized = None
            if authorized is None or authorized.id != session_id:
                raise HTTPException(404, "Session not found")

            selected = tuple(dict.fromkeys(
                frame_id for frame_id in islice(frame_ids, max_frames)
                if isinstance(frame_id, str) and frame_id and "\0" not in frame_id
            ))
            if not selected:
                return []

            statement = select(
                Frame.id, Frame.session_id, Frame.captured_at, Frame.ocr_text,
                Frame.image_path, Frame.expires_at,
            ).where(Frame.session_id == authorized.id, Frame.id.in_(selected)).order_by(
                Frame.id,
            ).with_for_update(read=True)
            frames = {frame.id: frame for frame in db.execute(statement)}
            images = _read_images(frames, selected, storage_root, max_total_jpeg_bytes, clock)
            if not images:
                return []

            labels: dict[str, dict[str, str]] = {frame_id: {} for frame_id in images}
            objects = select(FrameObject.frame_id, FrameObject.label).where(
                FrameObject.frame_id.in_(images),
            ).order_by(FrameObject.frame_id, FrameObject.detection_index)
            with db.execute(objects) as rows:
                for frame_id, label in rows:
                    labels[frame_id].setdefault(label.casefold(), label)

            return [FrameEvidence(
                frame_id, frames[frame_id].session_id, _capture_time(frames[frame_id].captured_at),
                frames[frame_id].ocr_text, tuple(labels[frame_id].values()), jpeg,
            ) for frame_id, jpeg in images.items()]
    except SQLAlchemyError:
        raise FrameEvidenceError("Could not load frame evidence") from None


def _read_images(frames, selected, storage_root: Path, remaining: int, clock) -> dict[str, bytes]:
    images = {}
    for frame_id in selected:
        if not remaining:
            break
        frame = frames.get(frame_id)
        if frame is None:
            continue
        path = available_frame_path(
            storage_root=storage_root, storage_key=frame.image_path,
            expires_at=frame.expires_at, clock=clock,
        )
        if path is None:
            continue
        try:
            stream, info = open_private_jpeg(path)
            with stream:
                if not 0 < info.st_size <= remaining:
                    continue
                jpeg = stream.read(info.st_size)
                remaining -= len(jpeg)
        except (OSError, ValueError):
            continue
        if len(jpeg) == info.st_size and _valid_jpeg(jpeg):
            images[frame_id] = jpeg
    return images


def _valid_jpeg(jpeg: bytes) -> bool:
    try:
        with Image.open(BytesIO(jpeg), formats=("JPEG",)) as image:
            pixels = image.width * image.height
            if pixels <= 0 or (Image.MAX_IMAGE_PIXELS is not None and pixels > Image.MAX_IMAGE_PIXELS):
                return False
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        return False
    return True


def _capture_time(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
