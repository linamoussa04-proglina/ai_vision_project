"""Persist validated JPEGs and their frame metadata."""

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.frames.image_validation import validate_jpeg
from models import CameraSession, Frame


class FrameStorageError(RuntimeError):
    """A frame storage failure with a message safe to report."""


@dataclass(frozen=True)
class SavedRawFrame:
    id: str
    session_id: str
    captured_at: datetime
    storage_reference: str
    width: int
    height: int
    expires_at: datetime


async def save_raw_frame(
    *,
    session_id: str,
    captured_at: datetime,
    jpeg_bytes: bytes,
    width: int,
    height: int,
    session_factory: Callable[[], Session],
    storage_root: Path,
    retention: timedelta,
) -> SavedRawFrame:
    """Save a frame using fresh, dedicated sessions from session_factory."""
    if captured_at.utcoffset() != timedelta(0):
        raise ValueError("Capture time must be timezone-aware UTC")
    if retention <= timedelta(0):
        raise ValueError("Retention must be positive")

    captured_at = captured_at.astimezone(timezone.utc)
    frame_id = uuid4().hex
    saved = SavedRawFrame(
        frame_id, session_id, captured_at, f"{frame_id}.jpg",
        width, height, captured_at + retention,
    )
    return await asyncio.to_thread(_save_frame, saved, jpeg_bytes, session_factory, storage_root)


def _write_jpeg(path: Path, jpeg_bytes: bytes) -> None:
    temporary_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(jpeg_bytes)
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _persist_frame(
    db: Session,
    saved: SavedRawFrame,
    path: Path,
    jpeg_bytes: bytes,
    session_factory: Callable[[], Session],
) -> None:
    try:
        _write_jpeg(path, jpeg_bytes)
    except OSError:
        raise FrameStorageError("Could not write frame JPEG") from None

    try:
        db.add(Frame(
            id=saved.id,
            session_id=saved.session_id,
            # The existing capture column stores naive UTC.
            captured_at=saved.captured_at.replace(tzinfo=None),
            image_path=saved.storage_reference,
            width=saved.width,
            height=saved.height,
            expires_at=saved.expires_at,
        ))
        db.flush()
    except Exception:
        try:
            db.rollback()
            path.unlink(missing_ok=True)
        except Exception:
            raise FrameStorageError(
                "Frame metadata write failed and JPEG cleanup could not be confirmed"
            ) from None
        raise FrameStorageError("Could not write frame metadata") from None

    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
            with session_factory() as check:
                reference = check.scalar(select(Frame.image_path).where(Frame.id == saved.id))
        except Exception:
            reference = None
        # An empty or failed lookup cannot establish that the original commit failed.
        if reference == saved.storage_reference:
            raise FrameStorageError("Frame was saved but commit acknowledgement failed") from None
        raise FrameStorageError("Frame commit outcome is uncertain. JPEG retained for reconciliation") from None


def _save_frame(
    saved: SavedRawFrame,
    jpeg_bytes: bytes,
    session_factory: Callable[[], Session],
    storage_root: Path,
) -> SavedRawFrame:
    validate_jpeg(jpeg_bytes, saved.width, saved.height)
    path = storage_root / saved.storage_reference

    try:
        with session_factory() as db:
            statement = select(CameraSession.status).where(
                CameraSession.id == saved.session_id
            ).with_for_update()
            if db.scalar(statement) == "active":
                _persist_frame(db, saved, path, jpeg_bytes, session_factory)
                return saved
    except FrameStorageError:
        raise
    except Exception:
        raise FrameStorageError("Frame storage operation failed") from None
    raise ValueError("Camera session must exist and be active")
