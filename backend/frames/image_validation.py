"""Validate JPEG frames before they enter the image pipeline."""

from io import BytesIO

from PIL import Image


def validate_jpeg(
    jpeg_bytes: bytes, expected_width: int, expected_height: int
) -> tuple[int, int]:
    """Return the decoded dimensions or raise ValueError for an invalid frame."""
    if not jpeg_bytes:
        raise ValueError("JPEG input is empty")
    if expected_width <= 0 or expected_height <= 0:
        raise ValueError("Expected dimensions must be positive")

    try:
        with Image.open(BytesIO(jpeg_bytes), formats=("JPEG",)) as image:
            width, height = image.size
            if width <= 0 or height <= 0:
                raise ValueError("JPEG dimensions must be positive")
            if (width, height) != (expected_width, expected_height):
                raise ValueError("JPEG dimensions do not match the expected dimensions")
            # Pillow opens images lazily. Decode the pixels to catch truncated data.
            image.load()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Input is not a valid JPEG") from exc

    return width, height
