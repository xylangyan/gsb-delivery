"""EXIF orientation read/write built on the bundled ``piexif`` library.

The produced archives carry a real EXIF Orientation tag that can be reopened
and inspected with piexif or Pillow (``Image.getexif()[274]``).
"""

from __future__ import annotations

import io
from typing import Optional

import piexif

from .geometry import VALID_ORIENTATIONS

ORIENTATION_TAG = 274  # piexif.ImageIFD.Orientation


class ExifError(RuntimeError):
    pass


def read_orientation(jpeg_bytes: bytes) -> Optional[int]:
    """Return the EXIF Orientation value (1..8) or None when absent."""
    try:
        exif_dict = piexif.load(jpeg_bytes)
    except Exception as exc:  # pragma: no cover - defensive
        raise ExifError(f"piexif failed to load EXIF: {exc}") from exc
    value = exif_dict.get("0th", {}).get(piexif.ImageIFD.Orientation)
    if value is None:
        return None
    value = int(value)
    if value not in VALID_ORIENTATIONS:
        raise ExifError(f"unsupported EXIF orientation {value}")
    return value


def read_dimensions(jpeg_bytes: bytes):
    """Return (width, height) from the JPEG SOF marker (no decoder needed)."""
    from .jpeg_codec import parse_jpeg

    info = parse_jpeg(jpeg_bytes)
    return info.width, info.height


def write_orientation(jpeg_bytes: bytes, orientation: int,
                      extra: Optional[dict] = None) -> bytes:
    """Insert (or replace) the EXIF APP1 with a single Orientation tag.

    The input must already have its source EXIF APP1 removed by the lossless
    cropper (or contain no Exif APP1); piexif inserts a fresh APP1 after SOI.
    """
    if orientation not in VALID_ORIENTATIONS:
        raise ExifError(f"orientation must be 1..8, got {orientation}")
    zeroth = {piexif.ImageIFD.Orientation: int(orientation)}
    if extra:
        zeroth.update(extra)
    exif_bytes = piexif.dump({
        "0th": zeroth,
        "Exif": {},
        "GPS": {},
        "1st": {},
        "thumbnail": None,
    })
    sink = io.BytesIO()
    # This piexif snapshot writes merged bytes to the supplied file-like sink
    # (it does not return bytes for an in-memory JPEG argument).
    piexif.insert(exif_bytes, jpeg_bytes, sink)
    return sink.getvalue()


def pillow_orientation(jpeg_bytes: bytes) -> Optional[int]:
    """Independent reader used by verification (Pillow, not piexif)."""
    from PIL import Image

    with Image.open(io.BytesIO(jpeg_bytes)) as im:
        try:
            value = im.getexif().get(ORIENTATION_TAG)
        except Exception:
            value = None
    return int(value) if value is not None else None
