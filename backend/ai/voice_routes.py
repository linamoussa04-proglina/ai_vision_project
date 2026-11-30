"""Authenticated audio-question upload and question status endpoints."""

from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from backend.ai.ai_question_store import (
    create_question, get_question, list_session_questions,
    question_payload, question_result_payload, update_question,
)
from backend.ai.ai_routes import PrivateQuestionRoute, require_question_access
from backend.ai.answer_language import SUPPORTED_LANGUAGES
from auth import get_current_user
from database import get_db
from backend.ai.speech_service import MAX_AUDIO_BYTES, is_m4a_recording
from backend.ai.voice_question_service import process_voice_question


MAX_FORM_BYTES = MAX_AUDIO_BYTES + 16_384
AUDIO_TYPES = {"audio/mp4", "audio/m4a", "audio/x-m4a", "application/octet-stream"}


class UploadTooLarge(MultiPartException):
    pass


async def read_audio_upload(request):
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "multipart/form-data":
        raise HTTPException(415, "Expected multipart form data")

    async def bounded_stream():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_FORM_BYTES:
                raise UploadTooLarge("Audio upload is too large")
            yield chunk

    content_length = request.headers.get("content-length", "")
    if content_length.isascii() and content_length.isdecimal() and int(content_length) > MAX_FORM_BYTES:
        raise HTTPException(413, "Audio upload is too large")

    try:
        form = await MultiPartParser(
            request.headers, bounded_stream(), max_files=1, max_fields=1, max_part_size=16,
        ).parse()
    except UploadTooLarge:
        raise HTTPException(413, "Audio upload is too large") from None
    except (MultiPartException, ClientDisconnect):
        raise HTTPException(400, "Invalid audio upload") from None

    try:
        audio = form.get("audio")
        language = form.get("language", "auto")
        if form.keys() - {"audio", "language"} or not isinstance(audio, UploadFile):
            raise HTTPException(400, "Expected one audio file")
        if not isinstance(language, str) or language not in SUPPORTED_LANGUAGES:
            raise HTTPException(400, "Unsupported language")
        if audio.content_type not in AUDIO_TYPES:
            raise HTTPException(415, "Only M4A audio is supported")
        audio_bytes = await audio.read(MAX_AUDIO_BYTES + 1)
        if not audio_bytes:
            raise HTTPException(400, "Audio recording is empty")
        if len(audio_bytes) > MAX_AUDIO_BYTES:
            raise HTTPException(413, "Audio recording is too large")
        if not await run_in_threadpool(is_m4a_recording, audio_bytes):
            raise HTTPException(415, "Invalid M4A recording")
        return audio_bytes, language
    finally:
        await form.close()


def create_voice_router(*, authorize_session, session_factory, storage_root, client_factory=None):
    router = APIRouter(route_class=PrivateQuestionRoute)

    def process_saved_question(question_id, requester_id, session_id, language, audio_bytes, question_at):
        def save_status(status, expected_status, **values):
            with session_factory() as db:
                return update_question(
                    db, question_id=question_id, requester_id=requester_id,
                    status=status, expected_status=expected_status, **values,
                ) is not None

        def save_transcription(question, resolved_language):
            if not save_status(
                "processing", "processing", question_text=question, language=resolved_language,
            ):
                raise RuntimeError("Question processing was interrupted")

        try:
            if not save_status("processing", "pending"):
                return
            with session_factory() as db:
                result = process_voice_question(
                    audio_bytes=audio_bytes,
                    language=language,
                    requester_id=requester_id,
                    session_id=session_id,
                    db=db,
                    session_factory=session_factory,
                    authorize_session=authorize_session,
                    storage_root=storage_root,
                    client_factory=client_factory,
                    on_transcribed=save_transcription,
                    question_at=question_at,
                )
                require_question_access(authorize_session, session_id, requester_id, db)
                update_question(
                    db, question_id=question_id, requester_id=requester_id,
                    status="completed", expected_status="processing",
                    question_text=result["question"], answer_text=result["answer"], language=result["language"],
                )
        except Exception:
            # If persistence itself is unavailable, the stale-question recovery handles the row.
            try:
                save_status("failed", "processing", error_message="AI processing failed")
            except Exception:
                pass

    @router.post(
        "/api/sessions/{session_id}/questions/audio",
        status_code=202,
        openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {
            "schema": {"type": "object", "required": ["audio"], "properties": {
                "audio": {"type": "string", "format": "binary"},
                "language": {"type": "string", "enum": ["en", "fr", "auto"], "default": "auto"},
            }},
        }}}},
    )
    async def upload_audio_question(
        session_id: str,
        request: Request,
        background_tasks: BackgroundTasks,
        requester_id: str = Depends(get_current_user),
    ):
        question_at = datetime.now(timezone.utc)

        def check_access():
            with session_factory() as db:
                require_question_access(authorize_session, session_id, requester_id, db)

        def save_question():
            with session_factory() as db:
                require_question_access(authorize_session, session_id, requester_id, db)
                saved = create_question(db, session_id=session_id, requester_id=requester_id, language=language)
                return question_payload(saved)

        await run_in_threadpool(check_access)
        audio_bytes, language = await read_audio_upload(request)
        question = await run_in_threadpool(save_question)
        background_tasks.add_task(
            process_saved_question, question["id"], requester_id, session_id, language, audio_bytes, question_at,
        )
        return question

    @router.get("/api/sessions/{session_id}/questions")
    def read_session_questions(
        session_id: str,
        requester_id: str = Depends(get_current_user),
        db=Depends(get_db),
    ):
        session = authorize_session(session_id, requester_id, db)
        if session is None:
            raise HTTPException(404, "Session not found")
        questions = list_session_questions(db, session_id=session_id, requester_id=session.user_id)
        return {"questions": [question_result_payload(question) for question in questions]}

    @router.get("/api/questions/{question_id}")
    def read_question(
        question_id: str,
        requester_id: str = Depends(get_current_user),
        db=Depends(get_db),
    ):
        question = get_question(db, question_id=question_id, requester_id=requester_id)
        if question is None:
            raise HTTPException(404, "Question not found")
        require_question_access(authorize_session, question.session_id, requester_id, db)
        return question_result_payload(question)

    return router
