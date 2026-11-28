"""Persist OCR detections for a previously saved frame."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from numbers import Real

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.frames.frame_access import is_expired
from models import Frame, FrameText
from backend.enrichment.ocr_processing import OCRResult


_LANGUAGE_TAG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?")


@dataclass(frozen=True)
class OCRDetection(OCRResult):
    """An OCR result with an optional language, script, and region tag."""

    language: str | None = None


class OCRFrameUnavailableError(LookupError):
    """The frame is missing or has no known future expiration."""


class OCRStorageError(RuntimeError):
    """The database write could not be confirmed."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def save_ocr_results(
    db: Session,
    frame_id: str,
    detections: Iterable[OCRResult],
    *,
    clock: Callable[[], datetime] = _utc_now,
) -> int:
    """Replace a frame's OCR results and return the committed detection count.

    Pass a dedicated session with no active transaction. This function owns
    the transaction and leaves the session open. Invalid detections raise ValueError.
    Coordinates must satisfy 0 <= x < width and 0 <= y < height.
    """
    if db.in_transaction():
        raise ValueError("OCR storage requires a session without an active transaction")

    try:
        with db.begin():
            statement = select(Frame.width, Frame.height, Frame.expires_at).where(
                Frame.id == frame_id
            ).with_for_update()
            frame = db.execute(statement).one_or_none()
            if frame is None or frame.expires_at is None or is_expired(frame.expires_at, clock=clock):
                raise OCRFrameUnavailableError("Frame is unavailable for OCR")

            rows = [
                _validate_detection(frame_id, index, detection, frame.width, frame.height)
                for index, detection in enumerate(detections)
            ]
            summary = " ".join(row.text for row in rows)
            # SQLite ignores FOR UPDATE. Check that the parent still exists when writing it.
            updated = db.execute(update(Frame).where(Frame.id == frame_id).values(ocr_text=summary))
            if updated.rowcount == 0:
                raise OCRFrameUnavailableError("Frame is unavailable for OCR")
            db.execute(delete(FrameText).where(FrameText.frame_id == frame_id))
            db.add_all(rows)
    except SQLAlchemyError:
        raise OCRStorageError("Could not save OCR results") from None

    return len(rows)


def _validate_detection(
    frame_id: str, index: int, detection: OCRResult, width: int | None, height: int | None
) -> FrameText:
    text = getattr(detection, "text", None)
    if not isinstance(text, str) or not text.strip() or "\0" in text:
        raise ValueError("OCR text must be nonblank text without NUL characters")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("OCR text must be valid Unicode") from None

    confidence = _finite_number(getattr(detection, "confidence", None), "Invalid OCR confidence")
    if not 0 <= confidence <= 1:
        raise ValueError("OCR confidence must be between 0 and 1")

    language = getattr(detection, "language", None)
    if language is not None and (not isinstance(language, str) or not _LANGUAGE_TAG.fullmatch(language)):
        raise ValueError("Invalid OCR language tag")

    return FrameText(
        frame_id=frame_id,
        detection_index=index,
        text=text.strip(),
        confidence=confidence,
        bounding_box=_validate_box(getattr(detection, "bounding_box", None), width, height),
        language=language,
    )


def _validate_box(box: object, width: int | None, height: int | None) -> list[list[float]]:
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("Frame dimensions must be known and positive for OCR detections")
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ValueError("OCR bounding box must contain four x/y pairs")

    coordinates = []
    for point in box:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError("OCR bounding box must contain four x/y pairs")
        x, y = point
        x = _finite_number(x, "OCR bounding box coordinates must be finite numbers")
        y = _finite_number(y, "OCR bounding box coordinates must be finite numbers")
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("OCR bounding box coordinates must be inside the frame")
        coordinates.append([x, y])
    return coordinates


def _finite_number(value: object, message: str) -> float:
    if not isinstance(value, Real) or isinstance(value, bool):
        raise ValueError(message)
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(message) from None
    if not isfinite(number):
        raise ValueError(message)
    return number
