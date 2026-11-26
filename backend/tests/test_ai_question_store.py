
"""Tests for AI question storage and recovery."""

from datetime import datetime, timezone, timedelta
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from backend.ai.ai_question_store import (
    AIQuestionBase,
    create_question,
    get_question,
    update_question,
    recover_stale_questions,
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    AIQuestionBase.metadata.create_all(engine)

    Session = sessionmaker(bind=engine)
    session = Session()

    yield session

    session.close()
    engine.dispose()


def test_create_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
        language="en",
    )

    assert question.id.startswith("question_")
    assert question.status == "pending"
    assert question.language == "en"


def test_get_own_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
    )

    result = get_question(
        db,
        question_id=question.id,
        requester_id="user_001",
    )

    assert result is not None
    assert result.id == question.id


def test_cannot_read_another_users_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
    )

    result = get_question(
        db,
        question_id=question.id,
        requester_id="user_002",
    )

    assert result is None


def test_update_completed_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
    )

    updated = update_question(
        db,
        question_id=question.id,
        requester_id="user_001",
        status="completed",
        question_text="What is ahead?",
        answer_text="I can see a door.",
    )

    assert updated.status == "completed"
    assert updated.question_text == "What is ahead?"
    assert updated.answer_text == "I can see a door."


def test_update_failed_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
    )

    updated = update_question(
        db,
        question_id=question.id,
        requester_id="user_001",
        status="failed",
        error_message="AI processing failed",
    )

    assert updated.status == "failed"
    assert updated.error_message == "AI processing failed"


def test_cannot_modify_another_users_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
    )

    with pytest.raises(
        ValueError,
        match="Question not found",
    ):
        update_question(
            db,
            question_id=question.id,
            requester_id="user_002",
            status="completed",
        )


def test_reject_invalid_language(db):
    with pytest.raises(
        ValueError,
        match="Unsupported language",
    ):
        create_question(
            db,
            session_id="session_001",
            requester_id="user_001",
            language="invalid",
        )


def test_recover_stale_processing_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
    )

    question.status = "processing"
    question.created_at = (
        datetime.now(timezone.utc) - timedelta(minutes=30)
    )
    db.commit()

    recovered = recover_stale_questions(
        db,
        max_age_minutes=15,
    )

    db.refresh(question)

    assert recovered == 1
    assert question.status == "failed"
    assert question.error_message == "AI processing was interrupted"


def test_recovery_preserves_completed_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
    )

    question.status = "completed"
    question.created_at = (
        datetime.now(timezone.utc) - timedelta(minutes=30)
    )
    db.commit()

    recovered = recover_stale_questions(db)

    db.refresh(question)

    assert recovered == 0
    assert question.status == "completed"


def test_recovery_preserves_recent_question(db):
    question = create_question(
        db,
        session_id="session_001",
        requester_id="user_001",
    )

    question.status = "processing"
    db.commit()

    recovered = recover_stale_questions(db)

    db.refresh(question)

    assert recovered == 0
    assert question.status == "processing"


def test_recovery_cannot_be_overwritten_by_a_late_worker(db):
    question = create_question(db, session_id="session_001", requester_id="user_001")
    question_id = question.id
    claim = dict(question_id=question_id, requester_id="user_001", status="processing", expected_status="pending")
    assert update_question(db, **claim) is not None
    assert update_question(db, **claim) is None
    question.created_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    assert recover_stale_questions(db) == 1

    updated = update_question(
        db, question_id=question_id, requester_id="user_001",
        expected_status="processing", status="completed", answer_text="Late response",
    )
    assert updated is None
    assert question.status == "failed" and question.answer_text is None


def test_invalid_recovery_age(db):
    with pytest.raises(ValueError, match="positive"):
        recover_stale_questions(
            db,
            max_age_minutes=0,
        )
