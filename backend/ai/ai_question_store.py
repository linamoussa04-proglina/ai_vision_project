
"""Database storage for AI questions and answers."""

import uuid
from datetime import datetime, timezone, timedelta

from sqlalchemy import (
    Column,
    String,
    Text,
    DateTime,
    update,
)
from sqlalchemy.orm import declarative_base

from backend.ai.answer_language import SUPPORTED_LANGUAGES, UNCERTAIN_ANSWERS


AIQuestionBase = declarative_base()


def utc_now():
    return datetime.now(timezone.utc)


class AIQuestion(AIQuestionBase):
    __tablename__ = "ai_questions"

    id = Column(
        String(64),
        primary_key=True,
    )

    session_id = Column(
        String(128),
        nullable=False,
        index=True,
    )

    requester_id = Column(
        String(128),
        nullable=False,
        index=True,
    )

    language = Column(
        String(10),
        nullable=False,
        default="auto",
    )

    status = Column(
        String(20),
        nullable=False,
        default="pending",
    )

    question_text = Column(
        Text,
        nullable=True,
    )

    answer_text = Column(
        Text,
        nullable=True,
    )

    error_message = Column(
        Text,
        nullable=True,
    )

    created_at = Column(
        DateTime(timezone=True),
        default=utc_now,
        nullable=False,
    )


def create_question(
    db,
    *,
    session_id,
    requester_id,
    language="auto",
    question_text=None,
    answer_text=None,
):
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("Unsupported language")

    question = AIQuestion(
        id="question_" + uuid.uuid4().hex,
        session_id=session_id,
        requester_id=str(requester_id),
        language=language,
        status="pending" if answer_text is None else "completed",
        question_text=question_text,
        answer_text=answer_text,
    )

    db.add(question)
    db.commit()
    db.refresh(question)

    return question


def list_session_questions(db, *, session_id, requester_id):
    return (
        db.query(AIQuestion)
        .filter_by(session_id=session_id, requester_id=str(requester_id))
        .order_by(AIQuestion.created_at.desc(), AIQuestion.id.desc())
        .limit(100)
        .all()
    )


def get_question(
    db,
    *,
    question_id,
    requester_id,
):
    return (
        db.query(AIQuestion)
        .filter(
            AIQuestion.id == question_id,
            AIQuestion.requester_id == str(requester_id),
        )
        .first()
    )


def update_question(
    db,
    *,
    question_id,
    requester_id,
    status,
    question_text=None,
    answer_text=None,
    error_message=None,
    language=None,
    expected_status=None,
):
    previous_statuses = {
        "processing": ("pending", "processing"),
        "completed": ("pending", "processing"),
        "failed": ("pending", "processing"),
    }
    if status not in previous_statuses:
        raise ValueError("Invalid question status")
    if language is not None and language not in SUPPORTED_LANGUAGES:
        raise ValueError("Unsupported language")
    prior = previous_statuses[status]
    if expected_status is not None:
        if expected_status not in prior:
            raise ValueError("Invalid previous status")
        prior = (expected_status,)

    values = {"status": status}
    for name, value in (
        ("question_text", question_text), ("answer_text", answer_text),
        ("error_message", error_message), ("language", language),
    ):
        if value is not None:
            values[name] = value

    result = db.execute(
        update(AIQuestion)
        .where(
            AIQuestion.id == question_id,
            AIQuestion.requester_id == str(requester_id),
            AIQuestion.status.in_(prior),
        )
        .values(**values)
    )
    if not result.rowcount:
        db.rollback()
        if expected_status is not None:
            return None
        if get_question(db, question_id=question_id, requester_id=requester_id) is None:
            raise ValueError("Question not found")
        raise ValueError("Invalid question status transition")
    db.commit()
    return get_question(db, question_id=question_id, requester_id=requester_id)


def question_payload(question):
    asked_at = question.created_at
    if asked_at.tzinfo is None:
        asked_at = asked_at.replace(tzinfo=timezone.utc)
    return {
        "id": question.id,
        "session_id": question.session_id,
        "question_text": question.question_text,
        "language": question.language,
        "status": question.status,
        "asked_at": asked_at.astimezone(timezone.utc).isoformat(),
        "error_message": question.error_message,
    }


def question_result_payload(question):
    return {
        "question": question_payload(question),
        "answer": {
            "question_id": question.id,
            "answer_text": question.answer_text,
            "language": question.language,
            "status": question.status,
            "is_uncertain": question.answer_text in UNCERTAIN_ANSWERS,
            "audio_url": None,
            "evidence": [],
        },
    }


def recover_stale_questions(db, max_age_minutes=15):
    """
    Mark old pending or processing questions as failed.

    Run only when previous workers have stopped.
    This does not automatically retry interrupted requests.
    """

    if max_age_minutes <= 0:
        raise ValueError("Recovery age must be positive")

    cutoff = datetime.now(timezone.utc) - timedelta(
        minutes=max_age_minutes
    )

    result = db.execute(
        update(AIQuestion)
        .where(
            AIQuestion.status.in_(["pending", "processing"]),
            AIQuestion.created_at < cutoff,
        )
        .values(
            status="failed",
            error_message="AI processing was interrupted",
        )
    )

    db.commit()

    return result.rowcount
