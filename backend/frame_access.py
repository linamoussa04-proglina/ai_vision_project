"""Private frame availability checks for callers that have authorized access."""

import re
import stat
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath


# Match the flat JPEG storage keys accepted by frame cleanup.
_JPEG_KEY = re.compile(r"[a-z0-9_-]+\.jpe?g", re.ASCII | re.IGNORECASE)


def is_expired(expires_at: datetime, *, clock: Callable[[], datetime]) -> bool:
    """Check a known expiration against the injected UTC clock."""
    now = clock()
    if now.utcoffset() != timedelta(0):
        raise ValueError("Frame access clock must return a timezone-aware UTC timestamp")
    if expires_at.utcoffset() is None:
        # SQLite drops timezone metadata when reading timestamps stored as UTC.
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= now


def resolve_private_jpeg(*, storage_root: Path, storage_key: str | None) -> Path | None:
    """Return an internal path for an existing regular JPEG file, or None."""
    if (
        not isinstance(storage_key, str)
        or not _JPEG_KEY.fullmatch(storage_key)
        or PureWindowsPath(storage_key).is_reserved()
        or not storage_root.is_absolute()
    ):
        return None

    try:
        # Only the configured root can contain directories. Never follow the
        # final entry, including Windows reparse points.
        path = storage_root.resolve(strict=True) / storage_key
        entry = path.lstat()
    except (OSError, RuntimeError, ValueError):
        return None
    if not stat.S_ISREG(entry.st_mode) or (
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return None
    return path


def available_frame_path(
    *,
    storage_root: Path,
    storage_key: str | None,
    expires_at: datetime | None,
    clock: Callable[[], datetime],
) -> Path | None:
    """Return an internal path only for a present frame with a known future expiry."""
    if expires_at is None or is_expired(expires_at, clock=clock):
        return None
    return resolve_private_jpeg(storage_root=storage_root, storage_key=storage_key)
