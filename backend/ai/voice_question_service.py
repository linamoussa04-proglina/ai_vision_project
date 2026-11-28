"""Coordinate speech recognition and AI question answering."""

from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from backend.ai.ai_question_service import answer_session_question, validate_question
from backend.ai.answer_language import SUPPORTED_LANGUAGES, resolve_answer_language
from backend.ai.speech_service import MAX_AUDIO_BYTES, transcribe_audio


def process_voice_question(
    *,
    audio_bytes: bytes,
    language: str,
    requester_id: str,
    session_id: str,
    db,
    session_factory,
    authorize_session,
    storage_root: Path,
    gemini_client=None,
    client_factory=None,
    transcribe_fn=None,
    answer_fn=None,
    on_transcribed=None,
    question_at: datetime | None = None,
):
    """Process a recorded question using authorized frames."""
    if not isinstance(audio_bytes, bytes) or not audio_bytes:
        raise ValueError("Audio recording is empty")
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise ValueError("Audio recording is too large")
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("Unsupported language")

    try:
        if authorize_session(session_id, requester_id, db) is None:
            raise HTTPException(404, "Session not found")
    finally:
        db.rollback()

    question = (transcribe_fn or transcribe_audio)(
        audio_bytes=audio_bytes,
        language=language,
        client=gemini_client,
        client_factory=client_factory,
    )
    if not question or not question.strip():
        raise ValueError("No question was transcribed")

    question = validate_question(question)
    language = resolve_answer_language(language, question)
    if on_transcribed is not None:
        on_transcribed(question, language)

    answer = (answer_fn or answer_session_question)(
        question=question,
        requester_id=requester_id,
        session_id=session_id,
        db=db,
        session_factory=session_factory,
        authorize_session=authorize_session,
        storage_root=storage_root,
        gemini_client=gemini_client,
        client_factory=client_factory,
        language=language,
        question_at=question_at,
    )
    return {"question": question, "answer": answer, "language": language}
