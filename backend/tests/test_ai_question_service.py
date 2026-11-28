
"""Tests for the AI question service."""

import sys
import os
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

# Allow imports from the existing backend structure
BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("DATABASE_URL", "sqlite://")

import backend.ai.ai_question_service as service
from backend.frames.frame_evidence import FrameEvidence


def make_test_frame(frame_id, captured_at):
    """Create simulated authorized frame evidence."""

    return FrameEvidence(
        frame_id=frame_id,
        session_id="session_001",
        captured_at=captured_at,
        ocr_text="EXIT",
        object_labels=("door",),
        jpeg_bytes=b"fake-jpeg-data",
    )


def test_question_pipeline(monkeypatch):
    """Test search -> retrieval -> evidence -> Gemini."""

    now = datetime.now(timezone.utc)

    # Fake search results: deliberately unordered
    candidates = [
        SimpleNamespace(
            frame_id="frame_old",
            captured_at=now.replace(hour=8),
        ),
        SimpleNamespace(
            frame_id="frame_new",
            captured_at=now.replace(hour=10),
        ),
    ]

    fake_search = Mock(return_value=candidates)

    def fake_load(**kwargs):
        # Return evidence in selected order
        return [
            make_test_frame(frame_id, now)
            for frame_id in kwargs["frame_ids"]
        ]

    fake_reader = Mock(side_effect=fake_load)

    # Replace database functions during the test
    monkeypatch.setattr(
        service, "search_authorized_frames", fake_search
    )

    monkeypatch.setattr(
        service, "load_frame_evidence", fake_reader
    )

    # Replace the real Gemini call
    fake_answer = Mock(
        return_value="The sign says EXIT."
    )

    monkeypatch.setattr(
        service, "answer_from_evidence", fake_answer
    )

    auth_function = Mock()
    session_factory = Mock()
    gemini_client = object()

    # Call your actual question service
    answer = service.answer_session_question(
        question="What does the sign say?",
        requester_id="user_001",
        session_id="session_001",
        db=Mock(),
        session_factory=session_factory,
        authorize_session=auth_function,
        storage_root=Path("test_storage"),
        gemini_client=gemini_client,
    )

    assert answer == "The sign says EXIT."

    # Verify the correct authenticated context
    search_kwargs = fake_search.call_args.kwargs

    assert search_kwargs["requester_id"] == "user_001"
    assert search_kwargs["session_id"] == "session_001"
    assert search_kwargs["authorize_session"] is auth_function

    # Verify selected frame order
    reader_kwargs = fake_reader.call_args.kwargs

    assert reader_kwargs["frame_ids"] == [
        "frame_new", "frame_old"
    ]

    assert reader_kwargs["session_factory"] is session_factory
    assert reader_kwargs["authorize_session"] is auth_function

    # Verify Gemini receives adapted evidence
    evidence = fake_answer.call_args.args[0]

    assert evidence.status == "ready"
    assert len(evidence.frames) == 2
    assert evidence.frames[0].observations.ocr_text == "EXIT"
    assert fake_answer.call_args.kwargs["client"] is gemini_client


def test_empty_question():
    """Reject an empty question before searching."""

    with pytest.raises(ValueError, match="empty"):
        service.answer_session_question(
            question="   ",
            requester_id="user_001",
            session_id="session_001",
            db=Mock(),
            session_factory=None,
            authorize_session=None,
            storage_root=Path("test_storage"),
            gemini_client=None,
        )


def test_unauthorized_session(monkeypatch):
    """Authorization errors must stop the AI pipeline."""

    from fastapi import HTTPException

    def deny_access(*args, **kwargs):
        raise HTTPException(
            status_code=404,
            detail="Session not found",
        )

    fake_answer = Mock()

    monkeypatch.setattr(
        service, "search_authorized_frames", deny_access
    )

    monkeypatch.setattr(
        service, "answer_from_evidence", fake_answer
    )

    with pytest.raises(HTTPException) as error:
        service.answer_session_question(
            question="What is visible?",
            requester_id="wrong_user",
            session_id="session_001",
            db=Mock(),
            session_factory=None,
            authorize_session=None,
            storage_root=Path("test_storage"),
            gemini_client=None,
        )

    assert error.value.status_code == 404
    fake_answer.assert_not_called()


def test_no_frames(monkeypatch):
    """No stored images must produce uncertainty."""

    monkeypatch.setattr(
        service,
        "search_authorized_frames",
        Mock(return_value=[]),
    )

    monkeypatch.setattr(
        service,
        "load_frame_evidence",
        Mock(return_value=[]),
    )

    answer = service.answer_session_question(
        question="What is in front of me?",
        requester_id="user_001",
        session_id="session_001",
        db=Mock(),
        session_factory=None,
        authorize_session=None,
        storage_root=Path("test_storage"),
        gemini_client=object(),
    )

    assert "not sure" in answer.lower()


def test_search_filters(monkeypatch):
    """Verify search filters are passed correctly."""

    fake_search = Mock(return_value=[])
    fake_reader = Mock(return_value=[])

    monkeypatch.setattr(
        service,
        "search_authorized_frames",
        fake_search,
    )

    monkeypatch.setattr(
        service,
        "load_frame_evidence",
        fake_reader,
    )

    start = datetime(
        2026, 11, 24, 10, 0,
        tzinfo=timezone.utc
    )

    end = datetime(
        2026, 11, 24, 10, 30,
        tzinfo=timezone.utc
    )

    answer = service.answer_session_question(
        question="What was written on the door?",
        requester_id="user_001",
        session_id="session_001",
        db=Mock(),
        session_factory=Mock(),
        authorize_session=Mock(),
        storage_root=Path("test_storage"),
        gemini_client=object(),
        start_at=start,
        end_at=end,
        object_label="door",
    )

    kwargs = fake_search.call_args.kwargs

    assert kwargs["start_at"] == start
    assert kwargs["end_at"] == end
    assert kwargs["object_label"] == "door"
    assert kwargs["ocr_query"] is None
    assert "not sure" in answer.lower()

def test_evidence_access_denied(monkeypatch):
    """Do not call Gemini if frame retrieval denies access."""

    from fastapi import HTTPException

    now = datetime.now(timezone.utc)

    # Search returns one candidate frame
    fake_search = Mock(return_value=[
        SimpleNamespace(
            frame_id="frame_001",
            captured_at=now
        )
    ])

    # Evidence reader rejects access
    def deny_evidence(**kwargs):
        raise HTTPException(
            status_code=404,
            detail="Session not found"
        )

    fake_gemini = Mock()

    monkeypatch.setattr(
        service,
        "search_authorized_frames",
        fake_search
    )

    monkeypatch.setattr(
        service,
        "load_frame_evidence",
        deny_evidence
    )

    monkeypatch.setattr(
        service,
        "answer_from_evidence",
        fake_gemini
    )

    with pytest.raises(HTTPException) as error:
        service.answer_session_question(
            question="What does the sign say?",
            requester_id="user_001",
            session_id="session_001",
            db=Mock(),
            session_factory=Mock(),
            authorize_session=Mock(),
            storage_root=Path("test_storage"),
            gemini_client=object()
        )

    assert error.value.status_code == 404

    # Gemini must never receive unauthorized images
    fake_gemini.assert_not_called()
