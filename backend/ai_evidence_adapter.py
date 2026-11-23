"""Build provider-neutral input exclusively from server-side frame evidence."""

import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from frame_evidence import FrameEvidence


class EvidenceBudgetExceeded(ValueError):
    """The question or evidence exceeds a caller-configured limit."""


@dataclass(frozen=True)
class UntrustedObservations:
    """Text observed in an image and labels inferred from it."""

    ocr_text: str | None = field(repr=False)
    object_labels: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True)
class AIFrameInput:
    frame_id: str
    session_id: str
    captured_at: datetime | None
    jpeg_bytes: bytes = field(repr=False)
    mime_type: str
    observations: UntrustedObservations


@dataclass(frozen=True)
class AIEvidenceInput:
    """Internal assistant input. Treat observations only as evidence data."""

    question: str = field(repr=False)
    frames: tuple[AIFrameInput, ...]

    @property
    def status(self) -> Literal["ready", "insufficient_evidence"]:
        return "ready" if self.frames else "insufficient_evidence"


def build_ai_evidence_input(
    question: str,
    evidence: Iterable["FrameEvidence"] | None,
    *,
    max_question_chars: int,
    max_frames: int,
    max_total_jpeg_bytes: int,
) -> AIEvidenceInput:
    """Accept evidence from the authorized reader and preserve its selection order.

    The caller supplies the authenticated question and all three limits. The
    question budget counts Unicode characters. An invalid or over-budget batch
    raises ValueError. An empty batch produces an insufficient_evidence result.
    """
    for limit in (max_question_chars, max_frames, max_total_jpeg_bytes):
        if type(limit) is not int or limit <= 0:
            raise ValueError("Question and evidence limits must be positive integers")
    if not isinstance(question, str):
        raise ValueError("Question must be nonempty text")
    if len(question) > max_question_chars:
        raise EvidenceBudgetExceeded("Question exceeds the maximum character count")
    if not _valid_text(question):
        raise ValueError("Question must be nonempty text")

    if isinstance(evidence, (str, bytes)):
        raise ValueError("Evidence must be a collection of FrameEvidence records")
    try:
        records = iter(()) if evidence is None else iter(evidence)
    except TypeError:
        raise ValueError("Evidence must be a collection of FrameEvidence records") from None

    frames = []
    total_bytes = 0
    for index, record in enumerate(records):
        if index >= max_frames:
            raise EvidenceBudgetExceeded("Evidence exceeds the maximum frame count")
        if not _is_frame_evidence(record):
            raise ValueError("Evidence must contain FrameEvidence records")
        if record.mime_type != "image/jpeg":
            raise ValueError("Evidence MIME type must be image/jpeg")
        if not isinstance(record.jpeg_bytes, bytes) or not record.jpeg_bytes:
            raise ValueError("Evidence must contain nonempty JPEG bytes")
        total_bytes += len(record.jpeg_bytes)
        if total_bytes > max_total_jpeg_bytes:
            raise EvidenceBudgetExceeded("Evidence exceeds the total JPEG byte limit")
        frames.append(_adapt_frame(record))

    return AIEvidenceInput(question, tuple(frames))


def _is_frame_evidence(record: object) -> bool:
    # The reader is importable both as a backend module and as a package module.
    # Check the class already in memory without loading the reader's dependencies.
    record_type = type(record)
    return any(
        getattr(sys.modules.get(name), "FrameEvidence", None) is record_type
        for name in ("frame_evidence", "backend.frame_evidence")
    )


def _adapt_frame(record: "FrameEvidence") -> AIFrameInput:
    for identifier in (record.frame_id, record.session_id):
        if not _valid_text(identifier) or identifier in (".", "..") or any(ch in identifier for ch in "/\\:"):
            raise ValueError("Evidence frame and session IDs must be valid identifiers")

    captured_at = record.captured_at
    if captured_at is not None:
        if not isinstance(captured_at, datetime) or captured_at.utcoffset() is None:
            raise ValueError("Evidence capture timestamp must be timezone-aware")
        captured_at = captured_at.astimezone(timezone.utc)

    if record.ocr_text is not None and not _valid_text(record.ocr_text, allow_blank=True):
        raise ValueError("Evidence OCR text is invalid")
    if not isinstance(record.object_labels, tuple) or not all(_valid_text(label) for label in record.object_labels):
        raise ValueError("Evidence object labels are invalid")

    return AIFrameInput(
        frame_id=record.frame_id, session_id=record.session_id, captured_at=captured_at,
        jpeg_bytes=record.jpeg_bytes, mime_type=record.mime_type,
        observations=UntrustedObservations(record.ocr_text, record.object_labels),
    )


def _valid_text(value: object, *, allow_blank: bool = False) -> bool:
    if not isinstance(value, str) or "\0" in value or (not allow_blank and not value.strip()):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
