
"""Tests for the AI question endpoint."""

import os
import sys
from pathlib import Path
from unittest.mock import Mock

# Configure only the test environment
os.environ.setdefault("DATABASE_URL", "sqlite://")

os.environ.setdefault(
    "JWT_SECRET_KEY",
    "local-test-secret-not-for-production-2026"
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.ai.ai_routes as ai_routes


def make_test_client(monkeypatch, answer="The sign says EXIT."):

    fake_service = Mock(return_value=answer)

    monkeypatch.setattr(
        ai_routes,
        "answer_session_question",
        fake_service,
    )

    app = FastAPI()

    app.include_router(
        ai_routes.create_ai_router(
            authorize_session=Mock(),
            session_factory=Mock(),
            storage_root=Path("test_storage"),
            client_factory=lambda: object(),
        )
    )

    # Simulate an authenticated user and test database
    app.dependency_overrides[
        ai_routes.auth.get_current_user
    ] = lambda: "user_001"

    app.dependency_overrides[
        ai_routes.get_db
    ] = lambda: object()

    return TestClient(app), fake_service


def test_ai_question_endpoint(monkeypatch):

    client, fake_service = make_test_client(monkeypatch)

    response = client.post(
        "/api/sessions/session_001/questions/text",
        json={
            "question": "What does the sign say?"
        },
    )

    assert response.status_code == 200

    assert response.json() == {
        "question": "What does the sign say?",
        "answer": "The sign says EXIT.",
    }

    kwargs = fake_service.call_args.kwargs

    assert kwargs["requester_id"] == "user_001"
    assert kwargs["session_id"] == "session_001"
    assert kwargs["question"] == "What does the sign say?"


def test_empty_question_rejected(monkeypatch):

    client, fake_service = make_test_client(monkeypatch)

    response = client.post(
        "/api/sessions/session_001/questions/text",
        json={"question": "   "},
    )

    assert response.status_code == 422
    fake_service.assert_not_called()


def test_unauthorized_question(monkeypatch):

    from fastapi import HTTPException

    client, fake_service = make_test_client(monkeypatch)

    fake_service.side_effect = HTTPException(
        status_code=404,
        detail="Session not found",
    )

    response = client.post(
        "/api/sessions/session_001/questions/text",
        json={"question": "What is visible?"},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Session not found"
