
from types import SimpleNamespace

import pytest

from backend.ai.speech_service import transcribe_audio


class FakeModels:
    def generate_content(self, **kwargs):
        return SimpleNamespace(
            text="What is in front of me?"
        )


class FakeClient:
    def __init__(self):
        self.models = FakeModels()


def test_transcribe_english():
    result = transcribe_audio(
        audio_bytes=b"fake-m4a-data",
        language="en",
        client=FakeClient(),
    )

    assert result == "What is in front of me?"


def test_empty_audio():
    with pytest.raises(ValueError, match="empty"):
        transcribe_audio(
            audio_bytes=b"",
            client=FakeClient(),
        )


def test_oversized_audio():
    with pytest.raises(ValueError, match="too large"):
        transcribe_audio(
            audio_bytes=b"x" * 5_000_001,
            client=FakeClient(),
        )


def test_invalid_language():
    with pytest.raises(ValueError, match="Unsupported"):
        transcribe_audio(
            audio_bytes=b"fake-m4a-data",
            language="invalid",
            client=FakeClient(),
        )


def test_french_transcription():
    class FrenchModels:
        def generate_content(self, **kwargs):
            return SimpleNamespace(
                text="Qu'est-ce qu'il y a devant moi ?"
            )

    class FrenchClient:
        models = FrenchModels()

    result = transcribe_audio(
        audio_bytes=b"fake-m4a-data",
        language="fr",
        client=FrenchClient(),
    )

    assert "devant moi" in result
