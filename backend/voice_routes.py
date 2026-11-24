
"""Authenticated audio-question endpoints."""

import os
from pathlib import Path

from dotenv import load_dotenv
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
)
from google import genai
from sqlalchemy.orm import Session

from auth import get_current_user
from database import get_db
from ai_question_store import (
    create_question,
    get_question,
    update_question,
)
from voice_question_service import process_voice_question


load_dotenv(
    Path(__file__).resolve().parent
    / "ai_assistant"
    / ".env"
)

MAX_AUDIO_BYTES = 5_000_000


def get_requester_id(user):
    """Extract the authenticated user's stable ID."""

    if isinstance(user, str):
        return user

    if isinstance(user, dict):
        value = user.get("id") or user.get("user_id") or user.get("sub")
    else:
        value = (
            getattr(user, "id", None)
            or getattr(user, "user_id", None)
        )

    if value is None:
        raise HTTPException(
            status_code=500,
            detail="Invalid authenticated user",
        )

    return str(value)


def create_voice_router(
    *,
    authorize_session,
    session_factory,
    storage_root,
    client_factory=None,
):
    router = APIRouter()

    if client_factory is None:
        client_factory = lambda: genai.Client(
            api_key=os.environ["GEMINI_API_KEY"]
        )

    def process_saved_question(
        question_id,
        requester_id,
        session_id,
        language,
        audio_bytes,
    ):
        """Run processing with a fresh database session."""

        db = session_factory()

        try:
            update_question(
                db,
                question_id=question_id,
                requester_id=requester_id,
                status="processing",
            )

            result = process_voice_question(
                audio_bytes=audio_bytes,
                language=language,
                requester_id=requester_id,
                session_id=session_id,
                db=db,
                session_factory=session_factory,
                authorize_session=authorize_session,
                storage_root=storage_root,
                gemini_client=client_factory(),
            )

            answer = result["answer"]

            if not isinstance(answer, str):
                raise ValueError(
                    "AI service returned an invalid answer"
                )

            update_question(
                db,
                question_id=question_id,
                requester_id=requester_id,
                status="completed",
                question_text=result["question"],
                answer_text=answer,
            )

        except Exception:
            db.rollback()

            # Never store provider secrets or raw exception text.
            try:
                update_question(
                    db,
                    question_id=question_id,
                    requester_id=requester_id,
                    status="failed",
                    error_message="AI processing failed",
                )
            except Exception:
                db.rollback()
                # A production worker should log this securely.
        finally:
            db.close()

    @router.post(
        "/api/sessions/{session_id}/questions/audio",
        status_code=202,
    )
    async def upload_audio_question(
        session_id: str,
        background_tasks: BackgroundTasks,
        audio: UploadFile = File(...),
        language: str = Form("auto"),
        current_user=Depends(get_current_user),
        db: Session = Depends(get_db),
    ):
        requester_id = get_requester_id(current_user)

        # Deny access before reading or processing audio.
        authorize_session(session_id, current_user, db)

        if language not in ("en", "fr", "auto"):
            raise HTTPException(
                status_code=400,
                detail="Unsupported language",
            )

        if audio.content_type not in (
            "audio/mp4",
            "audio/m4a",
            "audio/x-m4a",
        ):
            raise HTTPException(
                status_code=415,
                detail="Only M4A audio is supported",
            )

        audio_bytes = await audio.read(
            MAX_AUDIO_BYTES + 1
        )

        if not audio_bytes:
            raise HTTPException(
                status_code=400,
                detail="Audio recording is empty",
            )

        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Audio recording is too large",
            )

        question = create_question(
            db,
            session_id=session_id,
            requester_id=requester_id,
            language=language,
        )

        background_tasks.add_task(
            process_saved_question,
            question.id,
            requester_id,
            session_id,
            language,
            audio_bytes,
        )

        return {
            "id": question.id,
            "session_id": question.session_id,
            "status": question.status,
            "language": question.language,
        }

    @router.get("/api/questions/{question_id}")
    def read_question(
        question_id: str,
        current_user=Depends(get_current_user),
        db: Session = Depends(get_db),
    ):
        requester_id = get_requester_id(current_user)

        question = get_question(
            db,
            question_id=question_id,
            requester_id=requester_id,
        )

        if question is None:
            raise HTTPException(
                status_code=404,
                detail="Question not found",
            )

        # Verify that session access still exists.
        authorize_session(
            question.session_id,
            current_user,
            db,
        )

        return {
            "question": {
                "id": question.id,
                "session_id": question.session_id,
                "question_text": question.question_text,
                "language": question.language,
                "status": question.status,
                "error_message": question.error_message,
            },
            "answer": {
                "question_id": question.id,
                "answer_text": question.answer_text,
                "language": question.language,
                "status": question.status,
                "is_uncertain": None,
                "audio_url": None,
                "evidence": [],
            },
        }

    return router
