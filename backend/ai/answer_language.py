
"""Language instructions and fallback answers for Gemini."""

from langdetect import detect, DetectorFactory, LangDetectException

DetectorFactory.seed = 0

SUPPORTED_LANGUAGES = {"en", "fr", "auto"}

FALLBACK_ANSWERS = {
    "insufficient_evidence": {
        "en": "I'm not sure. I don't have enough visual evidence.",
        "fr": "Je ne suis pas sûr. Je n'ai pas assez d'informations visuelles.",
    },
    "analysis_failed": {
        "en": "I'm not sure. I couldn't analyze the images.",
        "fr": "Je ne suis pas sûr. Je n'ai pas pu analyser les images.",
    },
    "safety_or_identity": {
        "en": "I can't determine safety or identify people from images.",
        "fr": "Je ne peux pas évaluer la sécurité ni identifier des personnes à partir d'images.",
    },
}

UNCERTAIN_ANSWERS = frozenset(
    answer for translations in FALLBACK_ANSWERS.values() for answer in translations.values()
)


def get_language_instruction(language: str) -> str:
    """Return the language instruction for Gemini."""

    if language == "en":
        return (
            "Answer in English. "
            "Use short, clear sentences suitable for speech."
        )

    if language == "fr":
        return (
            "Réponds uniquement en français. "
            "Utilise des phrases courtes et claires, "
            "adaptées à une réponse orale."
        )

    if language == "auto":
        return (
            "Answer in the same language as the user's "
            "question. If the question is in French, "
            "answer in French. If it is in English, "
            "answer in English."
        )

    raise ValueError("Unsupported language")


def resolve_answer_language(language: str, question: str = "") -> str:
    """Detect English or French when language is auto."""

    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("Unsupported language")

    if language in ("en", "fr"):
        return language

    if not question.strip():
        return "en"

    try:
        detected = detect(question)
        return "fr" if detected == "fr" else "en"
    except LangDetectException:
        return "en"


def get_fallback_answer(
    language: str,
    reason: str,
    question: str = "",
) -> str:
    """Return a safe fallback in the selected language."""

    if reason not in FALLBACK_ANSWERS:
        raise ValueError("Unsupported fallback reason")

    selected_language = resolve_answer_language(
        language,
        question,
    )

    return FALLBACK_ANSWERS[reason][selected_language]
