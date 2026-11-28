
import os
import sys
from pathlib import Path
from io import BytesIO
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from backend.ai.ai_evidence_adapter import build_ai_evidence_input
from backend.ai.gemini_service import VisualResponse, answer_from_evidence


# Member 2's frame_evidence.py uses backend-local imports
BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

with patch.dict(os.environ, {"DATABASE_URL": "sqlite://"}):
    from backend.frames.frame_evidence import FrameEvidence


class FakeModels:
    def __init__(self):
        self.request = None

    def generate_content(self, **kwargs):
        self.request = kwargs
        return SimpleNamespace(
            text=VisualResponse(status="grounded", answer="The sign says EXIT.").model_dump_json()
        )


class FakeClient:
    def __init__(self):
        self.models = FakeModels()


def test_complete_evidence_handoff():

    # 1. Create a valid test JPEG
    output = BytesIO()

    with Image.new("RGB", (100, 100), "white") as image:
        image.save(output, format="JPEG")

    jpeg_data = output.getvalue()

    # 2. Simulate Member 2's frame evidence
    frame = FrameEvidence(
        frame_id="frame_001",
        session_id="session_001",
        captured_at=datetime.now(timezone.utc),
        ocr_text="EXIT",
        object_labels=("door", "sign"),
        jpeg_bytes=jpeg_data
    )

    # 3. Use Member 2's actual adapter
    evidence = build_ai_evidence_input(
        question="What does the sign say?",
        evidence=[frame],
        max_question_chars=500,
        max_frames=3,
        max_total_jpeg_bytes=5_000_000
    )

    assert evidence.status == "ready"
    assert evidence.frames[0].jpeg_bytes == jpeg_data
    assert evidence.frames[0].observations.ocr_text == "EXIT"

    # 4. Send the evidence to your Gemini service
    fake_client = FakeClient()

    answer = answer_from_evidence(
        evidence,
        client=fake_client
    )

    # 5. Verify the service response
    assert answer == "The sign says EXIT."
    assert fake_client.models.request is not None

    print("Evidence adapter connected successfully!")
    print("AI Answer:", answer)
