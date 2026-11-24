"""Connect authorized multimedia evidence to the AI assistant."""

from pathlib import Path

from authorized_frame_search import search_authorized_frames
from frame_evidence import load_frame_evidence
from ai_evidence_adapter import build_ai_evidence_input
from gemini_service import answer_from_evidence

MAX_FRAMES = 3
MAX_JPEG_BYTES = 5_000_000
MAX_QUESTION_CHARS = 500


def answer_session_question(
    *,
    question,
    requester_id,
    session_id,
    db,
    session_factory,
    authorize_session,
    storage_root: Path,
    gemini_client,
    start_at=None,
    end_at=None,
    ocr_query=None,
    object_label=None,
):
    """Answer using evidence from an authorized session."""

    # 1. Validate the question
    if not isinstance(question, str) or not question.strip():
        raise ValueError("Question cannot be empty")

    if len(question) > MAX_QUESTION_CHARS:
        raise ValueError("Question is too long")

    # 2. Find candidate frames in the authorized session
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
)

    # Initial selection strategy:
    # most recent candidate frames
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

    # 3. Load private images with fresh authorization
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

    # 4. Build Member 2's evidence input
    evidence = build_ai_evidence_input(
        question=question,
        evidence=frames,
        max_question_chars=MAX_QUESTION_CHARS,
        max_frames=MAX_FRAMES,
        max_total_jpeg_bytes=MAX_JPEG_BYTES,
    )

    # 5. Generate the answer with Gemini
    return answer_from_evidence(
        evidence,
        client=gemini_client,
    )
