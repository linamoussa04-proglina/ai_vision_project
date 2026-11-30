"""Run OCR on an existing private JPEG and persist the detections."""

from collections.abc import Callable
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.frames.frame_access import available_frame_path, open_private_jpeg, resolve_private_jpeg
from models import Frame
from backend.enrichment.ocr_processing import OCRProcessor
from backend.enrichment.ocr_preprocessing import OCRPreprocessor
from backend.enrichment.ocr_storage import OCRFrameUnavailableError, OCRStorageError, save_ocr_results


class OCRFrameImageError(RuntimeError):
    """The stored JPEG cannot be decoded or does not match its metadata."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def process_stored_frame(
    *,
    frame_id: str,
    storage_root: Path,
    session_factory: Callable[[], Session],
    processor: OCRProcessor,
    clock: Callable[[], datetime] = _utc_now,
    preprocessor: OCRPreprocessor | None = None,
) -> int:
    """Process a trusted frame ID using the configured root and fresh sessions.

    Return the committed detection count. Close the metadata session before
    accessing the image, then let the OCR writer recheck the frame in its own
    transaction. The caller is responsible for authorizing the frame ID.
    """
    try:
        with session_factory() as db:
            frame = db.execute(select(
                Frame.image_path, Frame.width, Frame.height, Frame.expires_at,
            ).where(Frame.id == frame_id)).one_or_none()
    except SQLAlchemyError:
        raise OCRStorageError("Could not read frame metadata") from None

    if frame is None:
        raise OCRFrameUnavailableError("Frame is unavailable for OCR")
    path = available_frame_path(
        storage_root=storage_root, storage_key=frame.image_path,
        expires_at=frame.expires_at, clock=clock,
    )
    if path is None:
        raise OCRFrameUnavailableError("Frame is unavailable for OCR")

    with closing(_decode_jpeg(path, frame.width, frame.height)) as pixels:
        prepared = preprocessor.prepare(pixels) if preprocessor is not None else pixels
        with closing(prepared) if prepared is not pixels else nullcontext(pixels):
            detections = list(processor.recognize(prepared))

    if resolve_private_jpeg(storage_root=storage_root, storage_key=frame.image_path) is None:
        raise OCRFrameUnavailableError("Frame is unavailable for OCR")
    with session_factory() as db:
        return save_ocr_results(db, frame_id, detections, clock=clock)


def _decode_jpeg(path: Path, width: int | None, height: int | None) -> Image.Image:
    try:
        stream, _ = open_private_jpeg(path)
    except OSError:
        raise OCRFrameUnavailableError("Frame is unavailable for OCR") from None

    try:
        with stream, Image.open(stream, formats=("JPEG",)) as image:
            if image.size != (width, height):
                raise OCRFrameImageError("Stored JPEG dimensions do not match frame metadata")
            if Image.MAX_IMAGE_PIXELS is not None and image.width * image.height > Image.MAX_IMAGE_PIXELS:
                raise OCRFrameImageError("Stored JPEG exceeds Pillow's pixel limit")
            image.load()
            return image.convert("RGB")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise OCRFrameImageError("Could not decode stored JPEG") from None
