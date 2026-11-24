
"""Authenticated AI question endpoints."""

import os
from pathlib import Path

from dotenv import load_dotenv

# Load the Gemini API key from the AI assistant folder
ENV_PATH = Path(__file__).resolve().parent / "ai_assistant" / ".env"

load_dotenv(dotenv_path=ENV_PATH)

from fastapi import APIRouter, Depends, HTTPException
from google import genai
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

import auth
from database import get_db
from ai_question_service import answer_session_question


class AIQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)

    @field_validator("question")
    @classmethod
    def validate_question(cls, value):
        value = value.strip()

        if not value:
            raise ValueError("Question cannot be empty")

        return value


class AIQuestionResponse(BaseModel):
    question: str
    answer: str


def create_ai_router(
    *,
    authorize_session,
    session_factory,
    storage_root: Path,
    client_factory=None,
):
    """Create routes using the existing backend services."""

    router = APIRouter()

    if client_factory is None:
        def client_factory():
            return genai.Client(
                api_key=os.environ["GEMINI_API_KEY"]
            )

    @router.post(
        "/api/sessions/{session_id}/questions/text",
        response_model=AIQuestionResponse,
    )
    def ask_text_question(
        session_id: str,
        request: AIQuestionRequest,
        user_id: str = Depends(auth.get_current_user),
        db: Session = Depends(get_db),
    ):
        try:
            answer = answer_session_question(
                question=request.question,
                requester_id=user_id,
                session_id=session_id,
                db=db,
                session_factory=session_factory,
                authorize_session=authorize_session,
                storage_root=storage_root,
                gemini_client=client_factory(),
            )

        except HTTPException:
            # Preserve authorization errors
            raise

        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Invalid AI question or evidence",
            )

        except Exception:
            # Do not expose secrets or internal errors
            raise HTTPException(
                status_code=502,
                detail="AI service unavailable",
            )

        return AIQuestionResponse(
            question=request.question,
            answer=answer,
        )

    return router
