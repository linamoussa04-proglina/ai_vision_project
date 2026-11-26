"""Replace object detections for an existing stored frame."""

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from math import isfinite
from numbers import Real

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.frames.frame_access import is_expired
from models import Frame, FrameObject
from backend.enrichment.object_detection import ObjectDetection


class ObjectFrameUnavailableError(LookupError):
    """The frame is missing or has no known future expiration."""


class ObjectStorageError(RuntimeError):
    """The database write could not be confirmed."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def save_object_results(
    db: Session,
    frame_id: str,
    detections: Iterable[ObjectDetection],
    *,
    clock: Callable[[], datetime] = _utc_now,
) -> int:
    """Replace the frame's detections and return the committed detection count.

    Pass a dedicated session with no active transaction. The caller runs
    inference before calling this function. Invalid detections raise ValueError.
    """
    if db.in_transaction():
        raise ValueError("Object storage requires a session without an active transaction")

    try:
        with db.begin():
            if db.get_bind(mapper=Frame).dialect.name == "sqlite":
                # SQLite ignores FOR UPDATE. Acquire its write lock before reading
                # the parent so cleanup cannot delete it during replacement.
                db.execute(update(Frame).where(Frame.id == frame_id).values(expires_at=Frame.expires_at))

            statement = select(Frame.width, Frame.height, Frame.expires_at).where(
                Frame.id == frame_id
            ).with_for_update()
            frame = db.execute(statement).one_or_none()
            if frame is None or frame.expires_at is None or is_expired(frame.expires_at, clock=clock):
                raise ObjectFrameUnavailableError("Frame is unavailable for object detection")

            rows = [
                _validate_detection(frame_id, index, detection, frame.width, frame.height)
                for index, detection in enumerate(detections)
            ]
            db.execute(delete(FrameObject).where(FrameObject.frame_id == frame_id))
            db.add_all(rows)
    except SQLAlchemyError:
        raise ObjectStorageError("Could not save object detections") from None

    return len(rows)


def _validate_detection(
    frame_id: str, index: int, detection: ObjectDetection, width: int | None, height: int | None
) -> FrameObject:
    label = _nonblank_text(getattr(detection, "label", None), "object label")
    detector = _nonblank_text(getattr(detection, "detector", None), "detector identifier")
    if len(detector) > FrameObject.__table__.c.detector.type.length:
        raise ValueError("Invalid detector identifier length")

    confidence = _finite_number(getattr(detection, "confidence", None), "Invalid object confidence")
    if not 0 <= confidence <= 1:
        raise ValueError("Object confidence must be between 0 and 1")

    box = getattr(detection, "bounding_box", None)
    if not isinstance(box, (tuple, list)) or len(box) != 4:
        raise ValueError("Object bounding box must contain four coordinates")
    x1, y1, x2, y2 = [_finite_number(value, "Invalid object bounding box coordinate") for value in box]
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("Frame dimensions must be known and positive for object detections")
    # XYXY boxes can end at the right and bottom edges, as in the YOLO adapter.
    if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
        raise ValueError("Object bounding box must have positive area inside the frame")

    return FrameObject(
        frame_id=frame_id, detection_index=index, label=label, confidence=confidence,
        bounding_box=[x1, y1, x2, y2], detector=detector,
    )


def _nonblank_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"Invalid {field}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"Invalid {field}") from None
    return value.strip()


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
