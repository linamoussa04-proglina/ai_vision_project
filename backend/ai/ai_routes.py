"""Authenticated AI text-question endpoints."""

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

import auth
from backend.ai.ai_question_service import MAX_QUESTION_CHARS, answer_session_question, validate_question
from backend.ai.ai_question_store import create_question, question_result_payload
from backend.ai.answer_language import resolve_answer_language
from database import get_db


class PrivateQuestionRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def protect_response(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                response = JSONResponse({"detail": "Invalid question request"}, status_code=422)
            except StarletteHTTPException as exc:
                response = await http_exception_handler(request, exc)
            except Exception:
                response = JSONResponse({"detail": "Question service unavailable"}, status_code=500)
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return protect_response


def require_question_access(authorize_session, session_id, user_id, db):
    if authorize_session(session_id, user_id, db) is None:
        raise HTTPException(404, "Session not found")


class AIQuestionRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    language: Literal["en", "fr", "auto"] = "auto"

    _validate = field_validator("question")(validate_question)


class MobileQuestionRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    question_text: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    language: Literal["en", "fr", "auto"] = "auto"

    _validate = field_validator("question_text")(validate_question)


class AIQuestionResponse(BaseModel):
    question: str
    answer: str


def create_ai_router(*, authorize_session, session_factory, storage_root: Path, client_factory=None):
    router = APIRouter(route_class=PrivateQuestionRoute)

    def answer_question(session_id, question, language, user_id, db):
        try:
            answer = answer_session_question(
                question=question,
                language=language,
                requester_id=user_id,
                session_id=session_id,
                db=db,
                session_factory=session_factory,
                authorize_session=authorize_session,
                storage_root=storage_root,
                client_factory=client_factory,
            )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, "AI service unavailable") from None
        # Recheck access before disclosing or saving a result from a slow request.
        require_question_access(authorize_session, session_id, user_id, db)
        return answer

    @router.post("/api/sessions/{session_id}/questions/text", response_model=AIQuestionResponse)
    def ask_text_question(
        session_id: str,
        request: AIQuestionRequest,
        user_id: str = Depends(auth.get_current_user),
        db: Session = Depends(get_db),
    ):
        language = resolve_answer_language(request.language, request.question)
        answer = answer_question(session_id, request.question, language, user_id, db)
        return AIQuestionResponse(question=request.question, answer=answer)

    @router.post("/api/ask-text")
    def ask_mobile_text_question(
        request: MobileQuestionRequest,
        user_id: str = Depends(auth.get_current_user),
        db: Session = Depends(get_db),
    ):
        language = resolve_answer_language(request.language, request.question_text)
        answer = answer_question(request.session_id, request.question_text, language, user_id, db)
        saved = create_question(
            db,
            session_id=request.session_id,
            requester_id=user_id,
            language=language,
            question_text=request.question_text,
            answer_text=answer,
        )
        return question_result_payload(saved)

    return router
