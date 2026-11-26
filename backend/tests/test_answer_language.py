
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

from backend.ai.answer_language import (
    get_language_instruction,
    get_fallback_answer,
    resolve_answer_language,
)


def test_english_instruction():
    instruction = get_language_instruction("en")
    assert "Answer in English" in instruction


def test_french_instruction():
    instruction = get_language_instruction("fr")
    assert "français" in instruction


def test_auto_instruction():
    instruction = get_language_instruction("auto")
    assert "same language" in instruction


def test_invalid_language():
    with pytest.raises(ValueError, match="Unsupported"):
        get_language_instruction("es")


def test_english_insufficient_evidence():
    result = get_fallback_answer(
        "en",
        "insufficient_evidence",
    )

    assert "visual evidence" in result


def test_french_insufficient_evidence():
    result = get_fallback_answer(
        "fr",
        "insufficient_evidence",
    )

    assert "informations visuelles" in result


def test_french_analysis_failure():
    result = get_fallback_answer(
        "fr",
        "analysis_failed",
    )

    assert "analyser les images" in result


def test_unsupported_fallback_reason():
    with pytest.raises(ValueError):
        get_fallback_answer(
            "en",
            "invalid_reason",
        )


def test_auto_detect_french():
    result = resolve_answer_language(
        "auto",
        "Qu'est-ce qu'il y a devant moi ?",
    )
    assert result == "fr"


def test_auto_detect_english():
    result = resolve_answer_language(
        "auto",
        "What objects can you see in front of me?",
    )
    assert result == "en"


def test_auto_french_fallback():
    result = get_fallback_answer(
        "auto",
        "insufficient_evidence",
        "Qu'est-ce qu'il y a devant moi ?",
    )
    assert "informations visuelles" in result
