
"""Speech-to-text service for the AI assistant."""

from struct import unpack_from
from itertools import count

from google.genai import types

from backend.ai.answer_language import SUPPORTED_LANGUAGES
from backend.ai.gemini_client import MODEL, gemini_connection

MAX_AUDIO_BYTES = 5_000_000

AUDIO_LANGUAGE_NAMES = {
    "en": "English",
    "fr": "French",
    "auto": "the spoken language",
}


def _mp4_boxes(data):
    """Yield bounded ISO-BMFF box payloads without copying the recording."""
    offset = 0
    for index in count():
        if offset == len(data):
            return
        if index >= 1024:
            raise ValueError("Too many MP4 boxes")
        if len(data) - offset < 8:
            raise ValueError("Incomplete MP4 box")
        size, kind = unpack_from(">I4s", data, offset)
        header_size = 8
        if size == 1:
            header_size = 16
            if len(data) - offset < header_size:
                raise ValueError("Incomplete MP4 box")
            size = unpack_from(">Q", data, offset + 8)[0]
        elif size == 0:
            size = len(data) - offset
        if size < header_size or size > len(data) - offset:
            raise ValueError("Invalid MP4 box size")
        yield kind, data[offset + header_size:offset + size]
        offset += size


def _audio_only_track(movie):
    tracks = [track for kind, track in _mp4_boxes(movie) if kind == b"trak"]
    if len(tracks) != 1:
        return False
    media = dict(_mp4_boxes(tracks[0]))[b"mdia"]
    media_boxes = dict(_mp4_boxes(media))
    if media_boxes[b"hdlr"][8:12] != b"soun":
        return False
    sample_table = dict(_mp4_boxes(media_boxes[b"minf"]))[b"stbl"]
    samples = dict(_mp4_boxes(sample_table))
    descriptions = samples[b"stsd"]
    sample_sizes = samples.get(b"stsz", samples.get(b"stz2", b""))
    return (
        len(sample_sizes) >= 12
        and int.from_bytes(sample_sizes[8:12], "big") > 0
        and descriptions[4:8] == b"\0\0\0\1"
        and [kind for kind, _ in _mp4_boxes(descriptions[8:])] == [b"mp4a"]
    )


def is_m4a_recording(audio_bytes):
    """Validate an audio-only MPEG-4 container before sending it to Gemini."""
    try:
        boxes = list(_mp4_boxes(memoryview(audio_bytes)))
        movies = [box for kind, box in boxes if kind == b"moov"]
        return (
            any(kind == b"ftyp" and len(box) >= 8 for kind, box in boxes)
            and any(kind == b"mdat" and box for kind, box in boxes)
            and len(movies) == 1
            and _audio_only_track(movies[0])
        )
    except (KeyError, ValueError):
        return False


def transcribe_audio(
    audio_bytes: bytes,
    language: str = "auto",
    client=None,
    client_factory=None,
) -> str:
    """Transcribe an M4A audio question."""

    if not audio_bytes:
        raise ValueError("Audio recording is empty")

    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise ValueError("Audio recording is too large")

    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("Unsupported language")

    instructions = (
        "Transcribe the speech exactly. "
        "Return only the spoken words. "
        "Return an empty response if there is no intelligible speech. "
        "Do not answer the question. "
        "Do not add explanations. "
        f"The expected language is "
        f"{AUDIO_LANGUAGE_NAMES[language]}."
    )

    with gemini_connection(client, client_factory) as connection:
        response = connection.models.generate_content(
            model=MODEL,
            contents=[
                types.Part.from_bytes(data=audio_bytes, mime_type="audio/mp4"),
            ],
            config=types.GenerateContentConfig(
                system_instruction=instructions,
                temperature=0,
                max_output_tokens=512,
            ),
        )

    transcription = (response.text or "").strip()

    if not transcription:
        raise ValueError("No speech was detected")

    return transcription
