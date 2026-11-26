
"""Test that Gemini receives the correct language instructions."""

from datetime import datetime, timezone
from types import SimpleNamespace

from backend.ai.gemini_service import VisualResponse, answer_from_evidence


class FakeModels:
    def __init__(self):
        self.last_request = None

    def generate_content(self, **kwargs):
        self.last_request = kwargs

        return SimpleNamespace(
            text=VisualResponse(status="grounded", answer="The sign says EXIT.").model_dump_json()
        )


class FakeClient:
    def __init__(self):
        self.models = FakeModels()


def make_evidence(question):
    """Build simulated authorized image evidence."""

    frame = SimpleNamespace(
        frame_id="frame_001",
        session_id="session_001",
        captured_at=datetime.now(timezone.utc),
        jpeg_bytes=b"fake-jpeg-data",
        mime_type="image/jpeg",
        observations=SimpleNamespace(
            ocr_text="EXIT",
            object_labels=("door", "sign"),
        ),
    )

    return SimpleNamespace(
        status="ready",
        question=question,
        frames=(frame,),
    )


def test_gemini_receives_english_instruction():
    client = FakeClient()

    answer_from_evidence(
        make_evidence("What does the sign say?"),
        client=client,
        language="en",
    )

    config = client.models.last_request["config"]

    assert "Answer in English" in config.system_instruction
    assert "Never claim that a situation is safe" in config.system_instruction


def test_gemini_receives_french_instruction():
    client = FakeClient()

    answer_from_evidence(
        make_evidence("Que dit le panneau ?"),
        client=client,
        language="fr",
    )

    config = client.models.last_request["config"]

    assert "français" in config.system_instruction
    assert "untrusted data" in config.system_instruction


def test_gemini_receives_auto_instruction():
    client = FakeClient()

    answer_from_evidence(
        make_evidence("Que vois-tu ?"),
        client=client,
        language="auto",
    )

    config = client.models.last_request["config"]

    assert "same language" in config.system_instruction


def test_gemini_receives_image():
    client = FakeClient()

    answer_from_evidence(
        make_evidence("What is ahead?"),
        client=client,
        language="en",
    )

    request = client.models.last_request

    parts = request["contents"][0].parts

    assert any(
        part.inline_data is not None
        for part in parts
    )


def test_auto_french_fallback_without_images():
    evidence = SimpleNamespace(
        question="Qu'est-ce qu'il y a devant moi ?",
        frames=(),
        status="insufficient_evidence",
    )

    result = answer_from_evidence(
        evidence,
        language="auto",
    )

    assert "informations visuelles" in result
