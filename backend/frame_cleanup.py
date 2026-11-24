"""Remove expired frames from private local storage in retryable batches."""

import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from models import CameraSession, Frame


_JPEG_KEY = re.compile(r"[a-z0-9_-]+\.jpe?g", re.ASCII | re.IGNORECASE)


@dataclass(frozen=True)
class CleanupFailure:
    frame_id: str
    reason: str


@dataclass(frozen=True)
class CleanupResult:
    deleted_frames: int
    missing_files: int
    failures: tuple[CleanupFailure, ...]
    next_cursor: str | None


def _has_other_reference(db: Session, frame: Frame, key: str) -> bool:
    # Protect shared keys and legacy references whose final path component matches.
    reference = func.lower(Frame.image_path)
    filename = key.lower()
    statement = select(Frame.id).where(
        Frame.id != frame.id,
        or_(
            reference == filename,
            reference.endswith(f"/{filename}", autoescape=True),
            reference.endswith(f"\\{filename}", autoescape=True),
        ),
    ).limit(1)
    return db.scalar(statement) is not None


def _unlink_jpeg(path: Path) -> bool:
    """Remove a regular file directly under the trusted root. Return false if absent."""
    try:
        entry = path.lstat()
        if not stat.S_ISREG(entry.st_mode) or (
            getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Storage entry is not a regular file")
        # Unlink never dereferences a file symlink, even if the entry was replaced.
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def cleanup_expired_frames(
    *,
    session_factory: Callable[[], Session],
    storage_root: Path,
    now: datetime,
    batch_size: int,
    after_id: str | None = None,
) -> CleanupResult:
    """Clean one batch, keeping failed rows for a later sweep.

    Continue with next_cursor to move past failed rows, then start a fresh sweep
    without a cursor to retry. Keep the configured storage root under the worker's
    control. Database errors propagate, and a rolled-back row with a missing file
    can be cleaned on retry.
    """
    if now.utcoffset() != timedelta(0):
        raise ValueError("Cleanup time must be timezone-aware UTC")
    if type(batch_size) is not int or batch_size <= 0:
        raise ValueError("Batch size must be a positive integer")
    if not storage_root.is_absolute():
        raise ValueError("Private storage root must be absolute")
    root = storage_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Private storage root must be a directory")

    active_session = select(CameraSession.id).where(
        CameraSession.id == Frame.session_id,
        CameraSession.status == "active",
    ).exists()
    statement = select(Frame).where(
        Frame.expires_at <= now.astimezone(timezone.utc),
        ~active_session,
    )
    if after_id is not None:
        statement = statement.where(Frame.id > after_id)
    statement = statement.order_by(Frame.id).limit(batch_size).with_for_update()

    deleted = missing = 0
    failures = []
    with session_factory() as db, db.begin():
        frames = db.scalars(statement).all()
        next_cursor = frames[-1].id if len(frames) == batch_size else None
        for frame in frames:
            key = frame.image_path
            if not key or not _JPEG_KEY.fullmatch(key) or PureWindowsPath(key).is_reserved():
                failures.append(CleanupFailure(frame.id, "Unsafe JPEG storage key"))
                continue
            if _has_other_reference(db, frame, key):
                failures.append(CleanupFailure(frame.id, "JPEG storage key is shared"))
                continue
            try:
                removed = _unlink_jpeg(root / key)
            except ValueError:
                failures.append(CleanupFailure(frame.id, "Storage entry is not a regular file"))
                continue
            except OSError:
                failures.append(CleanupFailure(frame.id, "Could not remove JPEG"))
                continue
            db.delete(frame)
            deleted += 1
            missing += int(not removed)

    return CleanupResult(deleted, missing, tuple(failures), next_cursor)
