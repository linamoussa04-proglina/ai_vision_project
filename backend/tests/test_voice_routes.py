
"""Tests for the authenticated audio-question API."""

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

import voice_routes

from auth import get_current_user
from database import get_db
from ai_question_store import AIQuestionBase
from voice_routes import create_voice_router


@pytest.fixture
def api(tmp_path, monkeypatch):
    # Separate temporary database, independent of Member 2.
    database_path = tmp_path / "questions.db"

    engine = create_engine(
        f"sqlite:///{database_path}",
        connect_args={"check_same_thread": False},
    )

    AIQuestionBase.metadata.create_all(engine)

    SessionLocal = sessionmaker(
        bind=engine,
        expire_on_commit=False,
    )

    def test_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    def test_user(
        x_test_user: str = Header(default="user_001"),
    ):
        return x_test_user

    def authorize_session(session_id, user, db):
        if session_id != "session_001":
            raise HTTPException(
                status_code=404,
                detail="Session not found",
            )

        if user not in ("user_001", "user_002"):
            raise HTTPException(
                status_code=403,
                detail="Access denied",
            )

        return True

    def fake_voice_question(**kwargs):
        return {
            "question": "What does the sign say?",
            "answer": "The sign says EXIT.",
            "language": kwargs["language"],
        }

    monkeypatch.setattr(
        voice_routes,
        "process_voice_question",
        fake_voice_question,
    )

    app = FastAPI()

    app.dependency_overrides[get_current_user] = test_user
    app.dependency_overrides[get_db] = test_db

    app.include_router(
        create_voice_router(
            authorize_session=authorize_session,
            session_factory=SessionLocal,
            storage_root=tmp_path,
            client_factory=lambda: object(),
        )
    )

    with TestClient(app) as client:
        yield client

    engine.dispose()


def upload(client, *, content=b"fake-audio", mime="audio/mp4"):
    return client.post(
        "/api/sessions/session_001/questions/audio",
        files={
            "audio": ("question.m4a", content, mime),
        },
        data={"language": "en"},
    )


def test_upload_audio(api):
    response = upload(api)

    assert response.status_code == 202

    data = response.json()
    assert data["id"].startswith("question_")
    assert data["session_id"] == "session_001"


def test_get_completed_question(api):
    response = upload(api)
    assert response.status_code == 202

    question_id = response.json()["id"]

    result = api.get(
        f"/api/questions/{question_id}"
    )

    assert result.status_code == 200

    data = result.json()

    assert data["question"]["status"] == "completed"
    assert (
        data["question"]["question_text"]
        == "What does the sign say?"
    )

    assert (
        data["answer"]["answer_text"]
        == "The sign says EXIT."
    )


def test_unsupported_audio_format(api):
    response = upload(
        api,
        content=b"fake-data",
        mime="audio/wav",
    )

    assert response.status_code == 415


def test_empty_audio(api):
    response = upload(
        api,
        content=b"",
    )

    assert response.status_code == 400


def test_cannot_access_other_users_question(api):
    response = upload(api)
    question_id = response.json()["id"]

    result = api.get(
        f"/api/questions/{question_id}",
        headers={"X-Test-User": "user_002"},
    )

    assert result.status_code == 404


def test_invalid_session(api):
    response = api.post(
        "/api/sessions/nonexistent/questions/audio",
        files={
            "audio": (
                "question.m4a",
                b"fake-audio",
                "audio/mp4",
            )
        },
        data={"language": "en"},
    )

    assert response.status_code == 404


def test_failed_ai_processing(api, monkeypatch):
    def failing_voice_question(**kwargs):
        raise RuntimeError("Simulated provider failure")

    monkeypatch.setattr(
        voice_routes,
        "process_voice_question",
        failing_voice_question,
    )

    response = upload(api)
    assert response.status_code == 202

    question_id = response.json()["id"]

    result = api.get(
        f"/api/questions/{question_id}"
    )

    assert result.status_code == 200

    data = result.json()

    assert data["question"]["status"] == "failed"

    # The API should not expose provider exception details.
    assert (
        data["question"]["error_message"]
        == "AI processing failed"
    )


def test_unauthorized_audio_not_processed(api, monkeypatch):
    """An invalid session must not invoke Gemini."""

    called = {"count": 0}

    def fake_processing(**kwargs):
        called["count"] += 1
        return {
            "question": "What is ahead?",
            "answer": "A door.",
            "language": "en",
        }

    monkeypatch.setattr(
        voice_routes,
        "process_voice_question",
        fake_processing,
    )

    response = api.post(
        "/api/sessions/nonexistent/questions/audio",
        files={
            "audio": (
                "question.m4a",
                b"fake-audio-data",
                "audio/mp4",
            )
        },
        data={"language": "en"},
    )

    assert response.status_code == 404
    assert called["count"] == 0


def test_invalid_audio_language(api):
    response = api.post(
        "/api/sessions/session_001/questions/audio",
        files={
            "audio": (
                "question.m4a",
                b"fake-audio-data",
                "audio/mp4",
            )
        },
        data={"language": "es"},
    )

    assert response.status_code == 400
