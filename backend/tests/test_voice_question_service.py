import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from backend.ai.voice_question_service import process_voice_question


def make_dependencies():
    return {
        "requester_id": "user_001",
        "session_id": "session_001",
        "db": Mock(),
        "session_factory": Mock(),
        "authorize_session": Mock(),
        "storage_root": Path("test_storage"),
        "gemini_client": object(),
    }


def test_voice_question_pipeline():

    fake_stt = Mock(
        return_value="What does the sign say?"
    )

    fake_answer = Mock(
        return_value="The sign says EXIT."
    )

    result = process_voice_question(
        audio_bytes=b"fake-m4a-data",
        language="en",
        transcribe_fn=fake_stt,
        answer_fn=fake_answer,
        **make_dependencies(),
    )

    assert result["question"] == "What does the sign say?"
    assert result["answer"] == "The sign says EXIT."
    assert result["language"] == "en"

    fake_stt.assert_called_once()

    kwargs = fake_answer.call_args.kwargs
    assert kwargs["question"] == "What does the sign say?"
    assert kwargs["requester_id"] == "user_001"
    assert kwargs["session_id"] == "session_001"
    assert kwargs["language"] == "en"


def test_french_voice_question():

    result = process_voice_question(
        audio_bytes=b"fake-m4a-data",
        language="fr",
        transcribe_fn=Mock(
            return_value="Que vois-tu ?"
        ),
        answer_fn=Mock(
            return_value="Je vois une porte."
        ),
        **make_dependencies(),
    )

    assert result["language"] == "fr"
    assert result["answer"] == "Je vois une porte."


def test_empty_transcription():

    fake_answer = Mock()

    with pytest.raises(ValueError, match="No question"):
        process_voice_question(
            audio_bytes=b"fake-m4a-data",
            language="en",
            transcribe_fn=Mock(return_value=""),
            answer_fn=fake_answer,
            **make_dependencies(),
        )

    fake_answer.assert_not_called()


def test_ai_failure_propagates():

    def failing_answer(**kwargs):
        raise RuntimeError("AI provider unavailable")

    with pytest.raises(RuntimeError):
        process_voice_question(
            audio_bytes=b"fake-m4a-data",
            language="en",
            transcribe_fn=Mock(
                return_value="What is visible?"
            ),
            answer_fn=failing_answer,
            **make_dependencies(),
        )


def test_unauthorized_voice_question():

    from fastapi import HTTPException

    fake_stt = Mock()
    fake_answer = Mock()

    def deny_session(session_id, requester_id, db):
        raise HTTPException(
            status_code=404,
            detail="Session not found"
        )

    dependencies = make_dependencies()
    dependencies["authorize_session"] = deny_session

    with pytest.raises(HTTPException) as error:
        process_voice_question(
            audio_bytes=b"fake-m4a-data",
            language="en",
            transcribe_fn=fake_stt,
            answer_fn=fake_answer,
            **dependencies,
        )

    assert error.value.status_code == 404

    # Neither Gemini transcription nor answering should run
    fake_stt.assert_not_called()
    fake_answer.assert_not_called()
