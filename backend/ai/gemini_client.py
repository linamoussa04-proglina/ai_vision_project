"""Create Gemini clients with a bounded request timeout."""

import os
from contextlib import nullcontext
from pathlib import Path

import config  # Load backend/.env first.
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv(Path(__file__).resolve().parents[1] / "ai_assistant" / ".env", override=False)

MODEL = "gemini-3.5-flash-lite"


def gemini_connection(client=None, client_factory=None):
    """Close clients created here and leave injected clients with their caller."""
    if client is not None:
        return nullcontext(client)
    if client_factory is not None:
        return nullcontext(client_factory())
    return genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(
            timeout=15_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
