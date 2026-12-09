"""Time parsing and formatting for the SCC review-window subsystem.

All internal times are integer microseconds on the *program* timebase.
SCC files carry their own timecodes (see :mod:`pycaption.scc.reader` for the
frame-accurate conversion); a track's manifest ``offset_us`` maps SCC-local
time onto program time as ``program_us = scc_local_us + offset_us``.
"""

from __future__ import annotations

import re


MICROSECOND = 1
MILLISECOND = 1_000
SECOND = 1_000_000
FRAME_RATE = 30.0

_TIMECODE_RE = re.compile(r"^\s*(\d{1,2}):(\d{2}):(\d{2})[:;](\d{1,2})\s*$")
_CLOCK_RE = re.compile(r"^\s*(\d{1,2}):(\d{2}):(\d{2})(?:[.](\d{1,6}))?\s*$")
_NUMBER_UNIT_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*(us|µs|ms|s|m|h)?\s*$", re.I)


def parse_time(value) -> int:
    """Parse a time value into integer microseconds.

    Accepted forms:

    * ``int`` -- canonical internal unit: microseconds.
    * ``float`` -- seconds (e.g. ``12.5``).
    * strings with an explicit unit: ``"12.5s"``, ``"250ms"``,
      ``"1_500_000us"`` (``µs`` accepted); a bare numeric string is seconds.
    * SCC timecodes ``"00:00:12:15"`` / ``"00:00:12;15"`` (30 fps;
      ``;`` marks drop-frame timecode, which the SCC reader treats as
      wall-clock rate).
    * clock times ``"HH:MM:SS.mmm"``.

    Raises ``ValueError`` for anything that cannot be interpreted.
    """
    if isinstance(value, bool):
        raise ValueError(f"Invalid time value: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value * SECOND))
    if not isinstance(value, str):
        raise ValueError(f"Unsupported time value: {value!r}")

    text = value.strip()

    tc = _TIMECODE_RE.match(text)
    if tc:
        hours, minutes, seconds, frames = (int(group) for group in tc.groups())
        timestamp_seconds = hours * 3600 + minutes * 60 + seconds + frames / FRAME_RATE
        # Drop-frame (';') runs at wall-clock rate; non-drop (':') timecode
        # runs slow by 1000/1001, matching pycaption's SCC translator.
        scale = 1.0 if ";" in text else 1001.0 / 1000.0
        return int(round(timestamp_seconds * scale * SECOND))

    clock = _CLOCK_RE.match(text)
    if clock:
        hours, minutes, seconds, fraction = clock.groups()
        fraction = fraction or "0"
        micros = int((fraction + "000000")[:6])
        return (
            int(hours) * 3600 * SECOND
            + int(minutes) * 60 * SECOND
            + int(seconds) * SECOND
            + micros
        )

    numbered = _NUMBER_UNIT_RE.match(text.replace("_", ""))
    if numbered:
        number = float(numbered.group(1))
        unit = (numbered.group(2) or "s").lower()
        factor = {
            "us": MICROSECOND,
            "µs": MICROSECOND,
            "ms": MILLISECOND,
            "s": SECOND,
            "m": 60 * SECOND,
            "h": 3600 * SECOND,
        }[unit]
        return int(round(number * factor))

    raise ValueError(f"Cannot parse time value: {value!r}")


def format_timecode(us: int, frame_rate: float = FRAME_RATE) -> str:
    """Format microseconds as ``HH:MM:SS:FF`` (non-drop 30 fps)."""
    if us < 0:
        us = 0
    total_seconds = us / SECOND
    hours = int(total_seconds // 3600)
    minutes = int((total_seconds % 3600) // 60)
    seconds = int(total_seconds % 60)
    frames = int(round((total_seconds - int(total_seconds)) * frame_rate))
    if frames >= int(frame_rate):
        seconds += 1
        frames -= int(frame_rate)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}:{frames:02d}"


def format_clock(us: int) -> str:
    """Format microseconds as ``HH:MM:SS.mmm``."""
    if us < 0:
        us = 0
    hours, rem = divmod(us, 3600 * SECOND)
    minutes, rem = divmod(rem, 60 * SECOND)
    seconds, micros = divmod(rem, SECOND)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{micros // 1000:03d}"


def clamp(value: int, lower: int, upper: int) -> int:
    return max(lower, min(value, upper))
