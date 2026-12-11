# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2021 Taneli Hukkinen
# Licensed to PSF under a Contributor Agreement.

"""Lossless date/time values and source locations.

``datetime.datetime`` stores microseconds only. Calibration documents may
contain offset date-times with as many as eighteen fractional digits and
validity windows may be shorter than a microsecond. The types in this module
keep the complete value and the location of the token in the UTF-8 source.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
import re
from typing import Any

ATTOSECONDS_PER_SECOND = 10**18
ATTOSECONDS_PER_NANOSECOND = 10**9
ATTOSECONDS_PER_MICROSECOND = 10**12
NANOSECONDS_PER_SECOND = 10**9
MICROSECONDS_PER_SECOND = 10**6
SECONDS_PER_DAY = 86400
MAX_FRACTION_DIGITS = 18

_TIME_RE_STR = r"""
(?P<hour>[01][0-9]|2[0-3])
:(?P<minute>[0-5][0-9])
(?:
    :(?P<second>[0-5][0-9])
    (?:\.(?P<fraction>[0-9]+))?
)?
"""

_DATETIME_RE = re.compile(
    rf"""
    (?P<year>[0-9]{{4}})-(?P<month>0[1-9]|1[0-2])-(?P<day>0[1-9]|[12][0-9]|3[01])
    (?:[Tt ]
        {_TIME_RE_STR}
        (?:
            (?P<zulu>[Zz])
            |
            (?P<sign>[+-])
            (?P<offset_hour>[01][0-9]|2[0-3]):(?P<offset_minute>[0-5][0-9])
        )?
    )?
    """,
    flags=re.VERBOSE,
)
RE_DATETIME_PRECISE = _DATETIME_RE
RE_LOCALTIME_PRECISE = re.compile(_TIME_RE_STR, flags=re.VERBOSE)


class PreciseTimestampError(ValueError):
    """Raised when a timestamp can not be represented losslessly."""


def _days_before_year(year: int) -> int:
    y = year - 1
    return y * 365 + y // 4 - y // 100 + y // 400


def _is_leap(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def _days_before_month(year: int, month: int) -> int:
    days = (0, 0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    result = days[month]
    if month > 2 and _is_leap(year):
        result += 1
    return result


def _days_from_civil(year: int, month: int, day: int) -> int:
    """Days since 1970-01-01 for a proleptic Gregorian date."""
    return (
        _days_before_year(year)
        + _days_before_month(year, month)
        + day
        - 1
        - _days_before_year(1970)
        - _days_before_month(1970, 1)
    )


def civil_from_days(days: int) -> tuple[int, int, int]:
    """Inverse of :func:`_days_from_civil`."""
    z = days + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    return y + (1 if m <= 2 else 0), m, d


def _days_in_month(year: int, month: int) -> int:
    if month == 2:
        return 29 if _is_leap(year) else 28
    if month in (4, 6, 9, 11):
        return 30
    return 31


def _fraction_to_attoseconds(fraction: str) -> int:
    if len(fraction) > MAX_FRACTION_DIGITS:
        raise PreciseTimestampError(
            f"more than {MAX_FRACTION_DIGITS} fractional second digits"
        )
    return int(fraction.ljust(MAX_FRACTION_DIGITS, "0")) if fraction else 0


@dataclass(frozen=True)
class SourceSpan:
    """A half-open character and UTF-8 byte span in the original source."""

    start: int
    end: int
    start_byte: int
    end_byte: int
    line: int = 1
    column: int = 1

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError("invalid character span")
        if self.start_byte < 0 or self.end_byte < self.start_byte:
            raise ValueError("invalid byte span")
        if self.line < 1 or self.column < 1:
            raise ValueError("invalid source position")


class SourceMap:
    """Map indices in the parser's LF-normalized text to original bytes.

    TOML permits converting CRLF to LF before parsing. Byte positions must
    nevertheless refer to the original file, so a mapping is retained. The
    mapping is built lazily so ordinary parsing pays nothing for it.
    """

    __slots__ = (
        "original",
        "normalized",
        "_char_to_byte",
        "_line_starts",
    )

    def __init__(self, original: str) -> None:
        self.original = original
        self.normalized = original.replace("\r\n", "\n")
        self._char_to_byte: list[int] | None = None
        self._line_starts: list[int] | None = None

    def _build(self) -> None:
        if self._char_to_byte is not None:
            return
        char_to_byte: list[int] = []
        byte_pos = 0
        original = self.original
        index = 0
        length = len(original)
        while index < length:
            char_to_byte.append(byte_pos)
            char = original[index]
            if char == "\r" and index + 1 < length and original[index + 1] == "\n":
                index += 2
                byte_pos += 2
            else:
                index += 1
                byte_pos += len(char.encode("utf-8"))
        char_to_byte.append(byte_pos)
        self._char_to_byte = char_to_byte

        line_starts = [0]
        for index, char in enumerate(self.normalized):
            if char == "\n":
                line_starts.append(index + 1)
        self._line_starts = line_starts

    def span(self, start: int, end: int) -> SourceSpan:
        self._build()
        assert self._char_to_byte is not None
        assert self._line_starts is not None
        char_to_byte = self._char_to_byte
        line_starts = self._line_starts
        lo, hi = 0, len(line_starts)
        while lo < hi:
            mid = (lo + hi) // 2
            if line_starts[mid] <= start:
                lo = mid + 1
            else:
                hi = mid
        line_index = lo - 1
        return SourceSpan(
            start=start,
            end=end,
            start_byte=char_to_byte[start],
            end_byte=char_to_byte[end],
            line=line_index + 1,
            column=start - line_starts[line_index] + 1,
        )


@dataclass(frozen=True)
class PreciseDateTime:
    """An offset or local date-time with attosecond precision.

    ``attoseconds`` is the fractional part of the printed second, from 0 up
    to but excluding ``10**18``. ``offset_seconds`` is ``None`` for a local
    date-time. ``token`` is the exact source text.
    """

    year: int
    month: int
    day: int
    hour: int
    minute: int
    second: int
    attoseconds: int
    offset_seconds: int | None
    token: str = ""
    span: SourceSpan | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.attoseconds < ATTOSECONDS_PER_SECOND:
            raise PreciseTimestampError("fractional second out of range")

    @property
    def is_offset(self) -> bool:
        return self.offset_seconds is not None

    @property
    def nanosecond(self) -> int:
        return self.attoseconds // ATTOSECONDS_PER_NANOSECOND

    @property
    def fractional_digits(self) -> int:
        token = self.token
        if not token or "." not in token:
            return 0
        fraction = token.split(".", 1)[1]
        digits = 0
        for char in fraction:
            if not char.isdigit():
                break
            digits += 1
        return digits

    @property
    def wall_attoseconds(self) -> int:
        """Attoseconds since the Unix epoch before applying the offset."""
        seconds = (
            _days_from_civil(self.year, self.month, self.day) * SECONDS_PER_DAY
            + self.hour * 3600
            + self.minute * 60
            + self.second
        )
        return seconds * ATTOSECONDS_PER_SECOND + self.attoseconds

    @property
    def epoch_attoseconds(self) -> int:
        """Attoseconds since the Unix epoch in UTC."""
        offset = self.offset_seconds
        if offset is None:
            raise PreciseTimestampError("local date-time has no UTC position")
        return self.wall_attoseconds - offset * ATTOSECONDS_PER_SECOND

    @property
    def epoch_nanoseconds(self) -> int:
        value = self.epoch_attoseconds
        if value % ATTOSECONDS_PER_NANOSECOND:
            raise PreciseTimestampError("timestamp is not on a nanosecond boundary")
        return value // ATTOSECONDS_PER_NANOSECOND

    def to_datetime(self) -> datetime:
        """Return the ordinary TOML representation (microsecond precision)."""
        micros = self.attoseconds // ATTOSECONDS_PER_MICROSECOND
        tz: tzinfo | None
        if self.offset_seconds is None:
            tz = None
        elif self.offset_seconds == 0:
            tz = timezone.utc
        else:
            tz = timezone(timedelta(seconds=self.offset_seconds))
        return datetime(
            self.year,
            self.month,
            self.day,
            self.hour,
            self.minute,
            self.second,
            micros,
            tzinfo=tz,
        )

    def with_span(self, span: SourceSpan) -> PreciseDateTime:
        return replace(self, span=span)

    def __str__(self) -> str:
        return self.token or self.isoformat()

    def isoformat(
        self,
        *,
        fraction_digits: int | None = None,
        trim: bool = True,
    ) -> str:
        if fraction_digits is None:
            fraction_digits = MAX_FRACTION_DIGITS
        if not 0 <= fraction_digits <= MAX_FRACTION_DIGITS:
            raise ValueError("fraction_digits must be between 0 and 18")
        scaled = self.attoseconds // 10 ** (MAX_FRACTION_DIGITS - fraction_digits)
        if trim and fraction_digits:
            while fraction_digits and scaled % 10 == 0:
                scaled //= 10
                fraction_digits -= 1
        base = (
            f"{self.year:04d}-{self.month:02d}-{self.day:02d}"
            f"T{self.hour:02d}:{self.minute:02d}:{self.second:02d}"
        )
        if fraction_digits:
            base += f".{scaled:0{fraction_digits}d}"
        if self.offset_seconds is None:
            return base
        if self.offset_seconds == 0:
            return base + "Z"
        sign = "+" if self.offset_seconds >= 0 else "-"
        offset = abs(self.offset_seconds)
        return (
            base
            + f"{sign}{offset // 3600:02d}:{offset % 3600 // 60:02d}"
        )

    @classmethod
    def from_epoch_attoseconds(
        cls,
        value: int,
        *,
        offset_seconds: int = 0,
        fraction_digits: int = 9,
    ) -> PreciseDateTime:
        local = value + offset_seconds * ATTOSECONDS_PER_SECOND
        days, rem = divmod(local, SECONDS_PER_DAY * ATTOSECONDS_PER_SECOND)
        year, month, day = civil_from_days(days)
        hour, rem = divmod(rem, 3600 * ATTOSECONDS_PER_SECOND)
        minute, rem = divmod(rem, 60 * ATTOSECONDS_PER_SECOND)
        second, attoseconds = divmod(rem, ATTOSECONDS_PER_SECOND)
        result = cls(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second),
            int(attoseconds),
            offset_seconds,
            "",
            None,
        )
        return replace(result, token=result.isoformat(fraction_digits=fraction_digits))

    @classmethod
    def from_epoch_nanoseconds(
        cls,
        value: int,
        *,
        offset_seconds: int = 0,
        fraction_digits: int = 9,
    ) -> PreciseDateTime:
        return cls.from_epoch_attoseconds(
            value * ATTOSECONDS_PER_NANOSECOND,
            offset_seconds=offset_seconds,
            fraction_digits=fraction_digits,
        )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, PreciseDateTime):
            return NotImplemented
        return self.epoch_attoseconds < other.epoch_attoseconds


@dataclass(frozen=True)
class PreciseLocalDate:
    year: int
    month: int
    day: int
    token: str = ""
    span: SourceSpan | None = None

    def to_date(self) -> date:
        return date(self.year, self.month, self.day)

    def with_span(self, span: SourceSpan) -> PreciseLocalDate:
        return replace(self, span=span)

    def __str__(self) -> str:
        return self.token or f"{self.year:04d}-{self.month:02d}-{self.day:02d}"


@dataclass(frozen=True)
class PreciseLocalTime:
    hour: int
    minute: int
    second: int
    attoseconds: int
    token: str = ""
    span: SourceSpan | None = None

    def to_time(self) -> time:
        micros = self.attoseconds // ATTOSECONDS_PER_MICROSECOND
        return time(self.hour, self.minute, self.second, micros)

    def with_span(self, span: SourceSpan) -> PreciseLocalTime:
        return replace(self, span=span)

    def __str__(self) -> str:
        return self.token


def parse_precise_datetime(
    text: str,
) -> PreciseDateTime | PreciseLocalDate:
    """Parse one complete TOML date or date-time token."""
    match = _DATETIME_RE.fullmatch(text)
    if match is None:
        raise PreciseTimestampError(f"invalid date or datetime {text!r}")
    groups = match.groupdict()
    year = int(groups["year"])
    month = int(groups["month"])
    day = int(groups["day"])
    if not 1 <= day <= _days_in_month(year, month):
        raise PreciseTimestampError(f"invalid date or datetime {text!r}")
    hour_str = groups["hour"]
    if hour_str is None:
        return PreciseLocalDate(year, month, day, text)
    fraction = groups["fraction"] or ""
    attoseconds = _fraction_to_attoseconds(fraction)
    if groups["zulu"]:
        offset_seconds: int | None = 0
    elif groups["sign"]:
        sign = 1 if groups["sign"] == "+" else -1
        offset_seconds = sign * (
            int(groups["offset_hour"]) * 3600 + int(groups["offset_minute"]) * 60
        )
    else:
        offset_seconds = None
    return PreciseDateTime(
        year,
        month,
        day,
        int(hour_str),
        int(groups["minute"]),
        int(groups["second"] or 0),
        attoseconds,
        offset_seconds,
        text,
    )


def parse_precise_localtime(text: str) -> PreciseLocalTime:
    match = RE_LOCALTIME_PRECISE.fullmatch(text)
    if match is None:
        raise PreciseTimestampError(f"invalid time {text!r}")
    groups = match.groupdict()
    return PreciseLocalTime(
        int(groups["hour"]),
        int(groups["minute"]),
        int(groups["second"] or 0),
        _fraction_to_attoseconds(groups["fraction"] or ""),
        text,
    )


def coerce_epoch_attoseconds(value: Any, *, unit: str = "attoseconds") -> int:
    """Convert common timestamp inputs to attoseconds since the Unix epoch.

    Strings are parsed as TOML date-time tokens. ``datetime`` values must be
    timezone-aware. Integers use the unit named by ``unit``.
    """
    if isinstance(value, PreciseDateTime):
        return value.epoch_attoseconds
    if isinstance(value, datetime):
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise PreciseTimestampError("a UTC offset is required")
        delta = value - datetime(1970, 1, 1, tzinfo=timezone.utc)
        micros = (
            delta.days * SECONDS_PER_DAY + delta.seconds
        ) * MICROSECONDS_PER_SECOND + delta.microseconds
        return micros * ATTOSECONDS_PER_MICROSECOND
    if isinstance(value, str):
        parsed = parse_precise_datetime(value)
        if not isinstance(parsed, PreciseDateTime) or not parsed.is_offset:
            raise PreciseTimestampError("a UTC offset is required")
        return parsed.epoch_attoseconds
    if isinstance(value, int):
        if unit == "attoseconds":
            return value
        if unit == "nanoseconds":
            return value * ATTOSECONDS_PER_NANOSECOND
        if unit == "microseconds":
            return value * ATTOSECONDS_PER_MICROSECOND
        if unit == "seconds":
            return value * ATTOSECONDS_PER_SECOND
        raise ValueError(f"unknown time unit {unit!r}")
    raise TypeError(f"unsupported timestamp type {type(value).__qualname__}")
