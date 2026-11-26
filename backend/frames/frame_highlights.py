"""Group nearby dashboard frames by appearance and enrichment metadata."""

from functools import lru_cache

import numpy as np
from PIL import Image

from backend.frames.frame_access import open_private_jpeg
from backend.capture.frame_selection import require_opencv


@lru_cache(maxsize=512)
def _appearance(path, frame_id):
    # Saved frame IDs identify immutable JPEGs. Cache only the small preview.
    file, _ = open_private_jpeg(path)
    with file, Image.open(file, formats=("JPEG",)) as image:
        image.draft("RGB", (640, 360))
        image.thumbnail((640, 640))
        pixels = np.asarray(image.convert("RGB"))
    cv2 = require_opencv()
    gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    preview = cv2.resize(pixels, (64, 36), interpolation=cv2.INTER_AREA)
    return preview.astype(np.int16), sharpness


def group_highlights(frames, path_for, metadata):
    """Return each frame's representative ID for a newest-first timeline."""
    representatives = {}
    group = []
    anchor = None
    for frame in frames:
        preview, sharpness = None, 0.0
        path = path_for(frame)
        if path is not None:
            try:
                preview, sharpness = _appearance(path, frame.id)
            except (ImportError, OSError, ValueError, Image.DecompressionBombError):
                pass

        ocr, labels = metadata[frame.id]
        description = (" ".join((ocr or "").casefold().split()), frozenset(labels))
        if anchor is not None and frame.captured_at is not None and preview is not None and anchor[1] is not None:
            time_gap = (anchor[0] - frame.captured_at).total_seconds()
            change = np.abs(preview - anchor[1]).mean(axis=2)
            if (
                time_gap <= 90
                and description == anchor[2]
                and change.mean() <= 18
                and (change >= 55).mean() <= 0.08
            ):
                group.append((frame.id, sharpness))
                continue
        _assign_representative(group, representatives)
        anchor = (frame.captured_at, preview if frame.captured_at else None, description)
        group = [(frame.id, sharpness)]
    _assign_representative(group, representatives)
    return representatives


def _assign_representative(group, representatives):
    if group:
        representative, _ = max(group, key=lambda item: item[1])
        representatives.update((frame_id, representative) for frame_id, _ in group)
