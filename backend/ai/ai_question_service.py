"""Connect authorized multimedia evidence to the AI assistant."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.ai.ai_evidence_adapter import build_ai_evidence_input
from backend.ai.answer_language import resolve_answer_language
from backend.frames.authorized_frame_search import search_authorized_frames
from backend.frames.frame_evidence import load_frame_evidence
from backend.ai.gemini_service import MAX_FRAMES, MAX_JPEG_BYTES, answer_from_evidence

MAX_QUESTION_CHARS = 500
LIVE_FRAME_MAX_AGE = timedelta(seconds=7)


def validate_question(question):
    if not isinstance(question, str) or not question.strip() or "\0" in question:
        raise ValueError("Question must be nonempty text")
    if len(question) > MAX_QUESTION_CHARS:
        raise ValueError("Question is too long")
    question.encode("utf-8")
    return question.strip()


def answer_session_question(
    *,
    question,
    requester_id,
    session_id,
    db,
    session_factory,
    authorize_session,
    storage_root: Path,
    gemini_client=None,
    client_factory=None,
    language="auto",
    start_at=None,
    end_at=None,
    ocr_query=None,
    object_label=None,
    question_at: datetime | None = None,
):
    """Answer using evidence from an authorized session."""

    if question_at is None:
        question_at = datetime.now(timezone.utc)
    question = validate_question(question)
    language = resolve_answer_language(language, question)

    # Release the search locks before the private reader starts its transaction.
    try:
        candidates = search_authorized_frames(
            db,
            requester_id=requester_id,
            session_id=session_id,
            authorize_session=authorize_session,
            start_at=start_at,
            end_at=end_at,
            ocr_query=ocr_query,
            object_label=object_label,
            limit=20,
            active_frame_max_age=LIVE_FRAME_MAX_AGE,
            question_at=question_at,
        )
    finally:
        db.rollback()

    candidates = sorted(
        candidates,
        key=lambda frame: frame.captured_at.timestamp()
        if frame.captured_at is not None
        else 0,
        reverse=True,
    )

    selected_ids = [
        frame.frame_id
        for frame in candidates[:MAX_FRAMES]
    ]

    frames = load_frame_evidence(
        requester_id=requester_id,
        session_id=session_id,
        frame_ids=selected_ids,
        session_factory=session_factory,
        authorize_session=authorize_session,
        storage_root=storage_root,
        max_frames=MAX_FRAMES,
        max_total_jpeg_bytes=MAX_JPEG_BYTES,
    )

    evidence = build_ai_evidence_input(
        question=question,
        evidence=frames,
        max_question_chars=MAX_QUESTION_CHARS,
        max_frames=MAX_FRAMES,
        max_total_jpeg_bytes=MAX_JPEG_BYTES,
    )

    return answer_from_evidence(
        evidence,
        client=gemini_client,
        client_factory=client_factory,
        language=language,
    )
