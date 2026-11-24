
"""Coordinate speech recognition and AI question answering."""

from pathlib import Path

from speech_service import transcribe_audio
from ai_question_service import answer_session_question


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
    gemini_client,
    transcribe_fn=None,
    answer_fn=None,
):
    """Process a recorded question using authorized frames."""

    # Allow fake functions during unit tests
    if transcribe_fn is None:
        transcribe_fn = transcribe_audio

    if answer_fn is None:
        answer_fn = answer_session_question

    # Check the recording before processing
    if not isinstance(audio_bytes, bytes) or not audio_bytes:
        raise ValueError("Audio recording is empty")

    if len(audio_bytes) > 5_000_000:
        raise ValueError("Audio recording is too large")

    if language not in ("en", "fr", "auto"):
        raise ValueError("Unsupported language")

    # Verify session authorization before calling Gemini
    authorize_session(session_id, requester_id, db)

    # 1. Convert audio into text
    question = transcribe_fn(
        audio_bytes=audio_bytes,
        language=language,
        client=gemini_client,
    )

    # 2. Validate transcription
    if not question or not question.strip():
        raise ValueError("No question was transcribed")

    # 3. Answer using the existing AI evidence pipeline
    answer = answer_fn(
        question=question,
        requester_id=requester_id,
        session_id=session_id,
        db=db,
        session_factory=session_factory,
        authorize_session=authorize_session,
        storage_root=storage_root,
        gemini_client=gemini_client,
    )

    # 4. Return text for the API
    return {
        "question": question,
        "answer": answer,
        "language": language,
    }
