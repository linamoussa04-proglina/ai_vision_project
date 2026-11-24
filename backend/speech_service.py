
"""Speech-to-text service for the AI assistant."""

import os

from google import genai
from google.genai import types


MODEL = "gemini-3.5-flash-lite"

MAX_AUDIO_BYTES = 5_000_000

SUPPORTED_LANGUAGES = {
    "en": "English",
    "fr": "French",
    "auto": "the spoken language",
}


def transcribe_audio(
    audio_bytes: bytes,
    language: str = "auto",
    client=None,
) -> str:
    """Transcribe an M4A audio question."""

    if not audio_bytes:
        raise ValueError("Audio recording is empty")

    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise ValueError("Audio recording is too large")

    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("Unsupported language")

    if client is None:
        client = genai.Client(
            api_key=os.environ["GEMINI_API_KEY"]
        )

    instructions = (
        "Transcribe the speech exactly. "
        "Return only the spoken words. "
        "Do not answer the question. "
        "Do not add explanations. "
        f"The expected language is "
        f"{SUPPORTED_LANGUAGES[language]}."
    )

    response = client.models.generate_content(
        model=MODEL,
        contents=[
            instructions,
            types.Part.from_bytes(
                data=audio_bytes,
                mime_type="audio/mp4",
            ),
        ],
        config=types.GenerateContentConfig(
            temperature=0,
        ),
    )

    transcription = (response.text or "").strip()

    if not transcription:
        raise ValueError("No speech was detected")

    return transcription
