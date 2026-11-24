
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
):
    if language not in ("en", "fr", "auto"):
        raise ValueError("Unsupported language")

    question = AIQuestion(
        id="question_" + uuid.uuid4().hex,
        session_id=session_id,
        requester_id=str(requester_id),
        language=language,
        status="pending",
    )

    db.add(question)
    db.commit()
    db.refresh(question)

    return question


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
):
    if status not in (
        "pending",
        "processing",
        "completed",
        "failed",
    ):
        raise ValueError("Invalid question status")

    question = get_question(
        db,
        question_id=question_id,
        requester_id=requester_id,
    )

    if question is None:
        raise ValueError("Question not found")

    question.status = status

    if question_text is not None:
        question.question_text = question_text

    if answer_text is not None:
        question.answer_text = answer_text

    if error_message is not None:
        question.error_message = error_message

    db.commit()
    db.refresh(question)

    return question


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
