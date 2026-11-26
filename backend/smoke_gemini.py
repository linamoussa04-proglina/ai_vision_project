"""Opt-in Gemini smoke check with local, non-sensitive demo media."""

import argparse
import sys
from io import BytesIO
from pathlib import Path

from PIL import Image

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.ai.ai_evidence_adapter import AIEvidenceInput, AIFrameInput, UntrustedObservations
from backend.ai.answer_language import resolve_answer_language
from backend.ai.gemini_service import MAX_JPEG_BYTES, answer_from_evidence
from backend.ai.speech_service import MAX_AUDIO_BYTES, is_m4a_recording, transcribe_audio


def read_media(path, limit):
    with path.open("rb") as file:
        media = file.read(limit + 1)
    if not media or len(media) > limit:
        raise ValueError("Empty or oversized demo file")
    return media


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audio", type=Path, help="M4A/AAC recording to transcribe")
    parser.add_argument("--image", type=Path, help="JPEG to use as visual evidence")
    parser.add_argument("--question", default="What word is on the sign?")
    parser.add_argument("--language", choices=("en", "fr", "auto"), default="auto")
    args = parser.parse_args()
    if args.audio is None and args.image is None:
        parser.error("Provide --audio or --image")

    try:
        question = args.question
        jpeg = None
        if args.image is not None:
            jpeg = read_media(args.image, MAX_JPEG_BYTES)
            with Image.open(BytesIO(jpeg), formats=("JPEG",)) as image:
                image.verify()
        if args.audio is not None:
            audio = read_media(args.audio, MAX_AUDIO_BYTES)
            if not is_m4a_recording(audio):
                raise ValueError("Invalid M4A demo file")
            question = transcribe_audio(audio, args.language)
            print("Transcription:", question)
        if jpeg is not None:
            frame = AIFrameInput(
                "demo-frame", "demo-session", None, jpeg, "image/jpeg", UntrustedObservations(None, ()),
            )
            language = resolve_answer_language(args.language, question)
            answer = answer_from_evidence(AIEvidenceInput(question, (frame,)), language=language)
            print("Answer:", answer)
        return 0
    except Exception as exc:
        print(f"Gemini smoke check failed ({type(exc).__name__}). Verify the demo files and provider configuration.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
