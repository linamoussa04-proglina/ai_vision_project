
from datetime import datetime, timezone
from types import SimpleNamespace
import pytest

from backend.ai.ai_evidence_adapter import (
    AIEvidenceInput,
    AIFrameInput,
    UntrustedObservations,
)

from backend.ai.gemini_service import VisualResponse, answer_from_evidence


class FakeModels:
    def generate_content(self, **kwargs):
        return SimpleNamespace(
            text=VisualResponse(status="grounded", answer="The sign says EXIT.").model_dump_json()
        )


class FakeClient:
    def __init__(self):
        self.models = FakeModels()


def test_answer_from_evidence():

    frame = AIFrameInput(
        frame_id="frame_001",
        session_id="session_001",
        captured_at=datetime.now(timezone.utc),
        jpeg_bytes=b"fake-jpeg-data",
        mime_type="image/jpeg",
        observations=UntrustedObservations(
            ocr_text="EXIT",
            object_labels=("door",)
        )
    )

    evidence = AIEvidenceInput(
        question="What does the sign say?",
        frames=(frame,)
    )

    answer = answer_from_evidence(
        evidence,
        client=FakeClient()
    )

    assert answer == "The sign says EXIT."



# Test 2: No images available
def test_no_evidence():

    evidence = AIEvidenceInput(
        question="What is in front of me?",
        frames=()
    )

    answer = answer_from_evidence(
        evidence,
        client=FakeClient()
    )

    assert "not sure" in answer.lower()


# Test 3: Too many frames
def test_too_many_frames():

    frames = tuple(
        AIFrameInput(
            frame_id=f"frame_{i}",
            session_id="session_001",
            captured_at=datetime.now(timezone.utc),
            jpeg_bytes=b"fake-jpeg-data",
            mime_type="image/jpeg",
            observations=UntrustedObservations(
                ocr_text=None,
                object_labels=()
            )
        )
        for i in range(4)
    )

    evidence = AIEvidenceInput(
        question="Describe the room.",
        frames=frames
    )

    with pytest.raises(ValueError, match="Too many frames"):
        answer_from_evidence(
            evidence,
            client=FakeClient()
        )


# Test 4: Images exceed the size limit
def test_oversized_images():

    frame = AIFrameInput(
        frame_id="frame_001",
        session_id="session_001",
        captured_at=datetime.now(timezone.utc),
        jpeg_bytes=b"x" * 5_000_001,
        mime_type="image/jpeg",
        observations=UntrustedObservations(
            ocr_text=None,
            object_labels=()
        )
    )

    evidence = AIEvidenceInput(
        question="What is visible?",
        frames=(frame,)
    )

    with pytest.raises(ValueError, match="size limit"):
        answer_from_evidence(
            evidence,
            client=FakeClient()
        )


# Test 5: Gemini returns an empty answer
def test_empty_gemini_response():

    class EmptyModels:
        def generate_content(self, **kwargs):
            return SimpleNamespace(text=None)

    class EmptyClient:
        def __init__(self):
            self.models = EmptyModels()

    frame = AIFrameInput(
        frame_id="frame_001",
        session_id="session_001",
        captured_at=datetime.now(timezone.utc),
        jpeg_bytes=b"fake-jpeg-data",
        mime_type="image/jpeg",
        observations=UntrustedObservations(
            ocr_text="EXIT",
            object_labels=("door",)
        )
    )

    evidence = AIEvidenceInput(
        question="What does the sign say?",
        frames=(frame,)
    )

    answer = answer_from_evidence(
        evidence,
        client=EmptyClient()
    )

    assert "not sure" in answer.lower()
