"""Report possible orphan frames without changing the database or filesystem."""

import os
import re
import stat
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from models import Frame


_FRAME_KEY = re.compile(r"[0-9a-f]{32}\.jpg")
_KEY_LENGTH = len("0" * 32 + ".jpg")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class OrphanReport:
    status: Literal["complete", "storage_missing", "storage_error", "database_error"]
    referenced_jpegs: int = 0
    orphan_candidates: int = 0
    recent_unreferenced_jpegs: int = 0
    temporary_files: int = 0
    suspicious_entries: int = 0


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _check_storage_root(root: Path) -> None:
    # Check each component before descending so even a linked parent is rejected.
    for directory in (*reversed(root.parents), root):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
            raise NotADirectoryError


def _referenced_keys(
    session_factory: Callable[[], Session],
    keys: Collection[str],
) -> set[str]:
    # A legacy path with the same final component may still refer to the JPEG.
    reference = func.replace(func.lower(Frame.image_path), "\\", "/")
    length = func.length(reference)
    basename = func.substr(reference, length - _KEY_LENGTH + 1, _KEY_LENGTH)
    statement = select(basename).where(
        basename.in_(keys),
        or_(length == _KEY_LENGTH, func.substr(reference, length - _KEY_LENGTH, 1) == "/"),
    ).distinct()
    with session_factory() as db, db.no_autoflush:
        return set(db.scalars(statement))


def detect_frame_orphans(
    *,
    session_factory: Callable[[], Session],
    storage_root: Path,
    batch_size: int,
    clock: Callable[[], datetime],
    minimum_age: timedelta,
) -> OrphanReport:
    """Scan direct entries in a trusted private directory and return counts only.

    Candidates are snapshots, including when a save may still be committing. A
    failed scan returns no classifications. Temporary files are counted separately
    regardless of age.
    """
    if type(batch_size) is not int or batch_size <= 0:
        raise ValueError("Batch size must be a positive integer")
    if minimum_age <= timedelta(0):
        raise ValueError("Minimum file age must be positive")
    now = clock()
    if now.utcoffset() != timedelta(0):
        raise ValueError("Orphan detector clock must return timezone-aware UTC")
    if not storage_root.is_absolute() or ".." in storage_root.parts:
        raise ValueError("Private storage root must be an absolute path without traversal")

    microsecond = timedelta(microseconds=1)
    cutoff_ns = ((now - _EPOCH) // microsecond - minimum_age // microsecond) * 1_000
    referenced = orphan_candidates = recent = temporary = suspicious = 0
    pending: dict[str, bool] = {}

    def classify_batch() -> None:
        nonlocal referenced, orphan_candidates, recent
        matches = _referenced_keys(session_factory, pending.keys())
        for key, is_old in pending.items():
            if key in matches:
                referenced += 1
            elif is_old:
                orphan_candidates += 1
            else:
                recent += 1
        pending.clear()

    try:
        _check_storage_root(storage_root)
        with os.scandir(storage_root) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    # A writer may rename a staging entry during the scan.
                    continue
                if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
                    suspicious += 1
                elif _FRAME_KEY.fullmatch(entry.name):
                    newest_ns = max(info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_birthtime_ns", 0))
                    pending[entry.name] = newest_ns <= cutoff_ns
                    if len(pending) == batch_size:
                        classify_batch()
                elif entry.name.startswith("tmp") and entry.name.endswith(".tmp"):
                    temporary += 1
                else:
                    suspicious += 1
        if pending:
            classify_batch()
    except SQLAlchemyError:
        return OrphanReport(status="database_error")
    except FileNotFoundError:
        return OrphanReport(status="storage_missing")
    except (OSError, ValueError):
        return OrphanReport(status="storage_error")

    return OrphanReport(
        status="complete",
        referenced_jpegs=referenced,
        orphan_candidates=orphan_candidates,
        recent_unreferenced_jpegs=recent,
        temporary_files=temporary,
        suspicious_entries=suspicious,
    )
