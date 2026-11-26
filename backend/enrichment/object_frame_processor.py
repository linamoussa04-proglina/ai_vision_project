"""Detect objects in an existing private frame and persist the results."""

from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.frames.frame_access import available_frame_path, open_private_jpeg, resolve_private_jpeg
from models import Frame
from backend.enrichment.object_detection import ObjectDetection
from backend.enrichment.object_storage import ObjectFrameUnavailableError, ObjectStorageError, save_object_results


class ObjectDetector(Protocol):
    def detect(self, image: Image.Image) -> Iterable[ObjectDetection]: ...


class ObjectFrameImageError(RuntimeError):
    """The stored JPEG cannot be decoded or does not match its metadata."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def process_stored_object_frame(
    *,
    frame_id: str,
    storage_root: Path,
    session_factory: Callable[[], Session],
    detector: ObjectDetector,
    clock: Callable[[], datetime] = _utc_now,
) -> int:
    """Return the committed detection count for a trusted frame ID.

    The caller supplies the configured private root and a factory for fresh
    sessions. Decoding and inference run between the read and write sessions.
    """
    try:
        with session_factory() as db:
            frame = db.execute(select(
                Frame.image_path, Frame.width, Frame.height, Frame.expires_at,
            ).where(Frame.id == frame_id)).one_or_none()
    except SQLAlchemyError:
        raise ObjectStorageError("Could not read frame metadata") from None

    if frame is None:
        raise ObjectFrameUnavailableError("Frame is unavailable for object detection")
    path = available_frame_path(
        storage_root=storage_root, storage_key=frame.image_path,
        expires_at=frame.expires_at, clock=clock,
    )
    if path is None:
        raise ObjectFrameUnavailableError("Frame is unavailable for object detection")

    with closing(_decode_jpeg(path, frame.width, frame.height)) as pixels:
        detections = list(detector.detect(pixels))

    if resolve_private_jpeg(storage_root=storage_root, storage_key=frame.image_path) is None:
        raise ObjectFrameUnavailableError("Frame is unavailable for object detection")
    with session_factory() as db:
        return save_object_results(db, frame_id, detections, clock=clock)


def _decode_jpeg(path: Path, width: int | None, height: int | None) -> Image.Image:
    try:
        stream, _ = open_private_jpeg(path)
    except OSError:
        raise ObjectFrameUnavailableError("Frame is unavailable for object detection") from None

    try:
        with stream, Image.open(stream, formats=("JPEG",)) as image:
            if image.size != (width, height):
                raise ObjectFrameImageError("Stored JPEG dimensions do not match frame metadata")
            if Image.MAX_IMAGE_PIXELS is not None and image.width * image.height > Image.MAX_IMAGE_PIXELS:
                raise ObjectFrameImageError("Stored JPEG exceeds Pillow's pixel limit")
            image.load()
            return image.convert("RGB")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ObjectFrameImageError("Could not decode stored JPEG") from None
