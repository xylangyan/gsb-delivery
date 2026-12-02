"""Exact rational calendar alignment for the rainfall settlement ledger.

Two native calendars are in play:

* ``360_day`` (the cftime calendar whose February has 30 days);
* ``noleap`` (a.k.a. ``365_day``, the approved monthly-report calendar).

The approved alignment rule is month-label based: the month labelled
``(year, month)`` in either calendar shares its anchor positions.  A point
at source offset ``u`` days from the source month start (source month length
``Ls``) maps to the noleap offset

    u_target = u * L_target / L_source

so the whole source month maps onto the canonical noleap month with the same
``(year, month)`` label (fraction 0 -> month start, fraction 1 -> next
month start).  This never materialises an invalid date such as 360_day
February 30 on the Gregorian/noleap axis: e.g. 360_day ``2024-02-30 00``
maps to ``2024-02-28 01:36`` on noleap, and the end of that all-day record
maps exactly to noleap ``2024-03-01 00``.

All coordinates are ``fractions.Fraction`` days on a per-calendar axis with
``year 1 month 1 day 1 00:00`` at coordinate 0.  The math is exact; cftime
is only used by the optional bridge/demo for constructing native dates and
for cross-checking the integer day coordinates.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable

CAL_360 = "360_day"
CAL_NOLEAP = "noleap"

_CALENDAR_ALIASES = {
    "360_day": CAL_360,
    "360day": CAL_360,
    "360": CAL_360,
    "cf360": CAL_360,
    "noleap": CAL_NOLEAP,
    "no_leap": CAL_NOLEAP,
    "365_day": CAL_NOLEAP,
    "365day": CAL_NOLEAP,
    "365": CAL_NOLEAP,
}

#: Month lengths (days) for the two supported calendars.  Both have fixed
#: year lengths (no leap years in noleap; every 360_day month is 30 days).
MONTH_LENGTHS: dict[str, tuple[int, ...]] = {
    CAL_NOLEAP: (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31),
    CAL_360: (30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),
}

YEAR_LENGTH: dict[str, int] = {CAL_NOLEAP: 365, CAL_360: 360}

_SECONDS_PER_DAY = 86_400


def normalize_calendar(name: str) -> str:
    """Return the canonical calendar name for ``name`` (accepts aliases)."""
    if not isinstance(name, str):
        raise TypeError(f"calendar name must be a string, got {type(name)!r}")
    key = name.strip().lower().replace("-", "_")
    try:
        return _CALENDAR_ALIASES[key]
    except KeyError as exc:
        raise ValueError(
            f"unsupported calendar {name!r}; supported: {sorted(set(MONTH_LENGTHS))}"
        ) from exc


def month_length(calendar: str, year: int, month: int) -> int:
    """Length in days of month ``(year, month)`` in ``calendar``."""
    cal = normalize_calendar(calendar)
    if not 1 <= month <= 12:
        raise ValueError(f"month must be in 1..12, got {month}")
    if year < 1:
        raise ValueError(f"year must be >= 1, got {year}")
    return MONTH_LENGTHS[cal][month - 1]


@dataclass(frozen=True)
class Date:
    """A wall-clock date-time in some local calendar.

    ``second`` may be a ``Fraction`` for exact sub-second display; every
    boundary used by the ledger samples is at midnight with integer fields.
    """

    year: int
    month: int
    day: int
    hour: int = 0
    minute: int = 0
    second: Fraction | int = 0

    def __post_init__(self) -> None:
        if not 1 <= self.month <= 12:
            raise ValueError(f"month must be in 1..12, got {self.month}")
        if not 1 <= self.hour <= 23 and self.hour != 0:
            raise ValueError(f"hour out of range: {self.hour}")
        if not 0 <= self.minute <= 59:
            raise ValueError(f"minute out of range: {self.minute}")
        sec = self.second if isinstance(self.second, Fraction) else Fraction(self.second)
        if not 0 <= sec < 60:
            raise ValueError(f"second out of range: {self.second}")
        object.__setattr__(self, "second", sec)

    def validate_day(self, calendar: str) -> None:
        length = month_length(calendar, self.year, self.month)
        if not 1 <= self.day <= length:
            raise ValueError(
                f"{calendar} {self.year:04d}-{self.month:02d} has no day "
                f"{self.day:02d} (month length {length})"
            )

    def is_midnight(self) -> bool:
        return self.hour == 0 and self.minute == 0 and self.second == 0

    def __str__(self) -> str:
        sec = self.second
        if sec.denominator == 1:
            sec_text = f"{int(sec):02d}"
        else:
            sec_text = f"{float(sec):06.3f}"
        return (
            f"{self.year:04d}-{self.month:02d}-{self.day:02d} "
            f"{self.hour:02d}:{self.minute:02d}:{sec_text}"
        )


def date_coord(calendar: str, date: Date) -> Fraction:
    """Exact day coordinate of ``date`` on ``calendar``'s own axis."""
    cal = normalize_calendar(calendar)
    date.validate_day(cal)
    day_part = Fraction(
        (date.year - 1) * YEAR_LENGTH[cal]
        + sum(MONTH_LENGTHS[cal][: date.month - 1])
        + (date.day - 1)
    )
    time_part = (
        Fraction(date.hour, 24)
        + Fraction(date.minute, 24 * 60)
        + date.second / _SECONDS_PER_DAY
    )
    return day_part + time_part


def coords_of(calendar: str, year: int, month: int, day: int,
              hour: int = 0, minute: int = 0, second: int = 0) -> Fraction:
    """Convenience wrapper around :func:`date_coord`."""
    return date_coord(calendar, Date(year, month, day, hour, minute, second))


def month_start_coord(calendar: str, year: int, month: int) -> Fraction:
    """Coordinate of the first instant of month ``(year, month)``."""
    return date_coord(calendar, Date(year, month, 1))


def locate(calendar: str, coordinate: Fraction) -> tuple[int, int, Fraction]:
    """Locate a coordinate inside its calendar.

    Returns ``(year, month, offset_days)`` where ``offset_days`` is the exact
    elapsed time since that month's first instant.  A coordinate exactly on a
    month/year boundary is attributed to the month starting there.
    """
    cal = normalize_calendar(calendar)
    if coordinate < 0:
        raise ValueError("coordinates before year 1 are not supported")
    year_length = YEAR_LENGTH[cal]
    year = math.floor(coordinate / year_length) + 1
    within_year = coordinate - (year - 1) * year_length
    consumed = Fraction(0)
    for month, length in enumerate(MONTH_LENGTHS[cal], start=1):
        length_f = Fraction(length)
        if within_year < consumed + length_f:
            return year, month, within_year - consumed
        consumed += length_f
    raise AssertionError(f"failed to locate coordinate {coordinate!r} on {cal}")


def coord_to_date(calendar: str, coordinate: Fraction) -> Date:
    """Inverse of :func:`date_coord` (used for human-readable trace output)."""
    year, month, offset = locate(calendar, coordinate)
    length = month_length(calendar, year, month)
    if offset >= length:
        raise AssertionError("locate returned offset outside the month")
    whole_days = math.floor(offset)
    day = whole_days + 1
    remainder = offset - whole_days
    seconds_total = remainder * _SECONDS_PER_DAY
    hour = int(seconds_total // 3600)
    minute = int((seconds_total - hour * 3600) // 60)
    second = seconds_total - hour * 3600 - minute * 60
    return Date(year, month, day, hour, minute, second)


def map_coord(source_calendar: str, target_calendar: str,
              coordinate: Fraction) -> Fraction:
    """Map one source-axis instant onto the target calendar axis.

    The mapping is the month-relative proportional alignment described in
    the module docstring.
    """
    src = normalize_calendar(source_calendar)
    dst = normalize_calendar(target_calendar)
    year, month, offset = locate(src, coordinate)
    src_len = month_length(src, year, month)
    dst_len = month_length(dst, year, month)
    target_offset = offset * Fraction(dst_len, src_len)
    return month_start_coord(dst, year, month) + target_offset


def month_scale(source_calendar: str, target_calendar: str,
                year: int, month: int) -> Fraction:
    """Target days per source day inside month ``(year, month)``."""
    return Fraction(
        month_length(target_calendar, year, month),
        month_length(source_calendar, year, month),
    )


def split_at_month_boundaries(
    calendar: str, start: Fraction, end: Fraction
) -> list[tuple[int, int, Fraction, Fraction]]:
    """Split ``[start, end)`` into pieces each lying inside one source month.

    Returns tuples ``(year, month, piece_start_coord, piece_end_coord)``.
    Month boundaries crossed by the interval become split points; this is
    what lets a cross-month source segment be measured/split by its own
    source-calendar durations before each piece is transformed with its
    month's ratio.
    """
    if end <= start:
        raise ValueError(f"empty or reversed interval: [{start}, {end})")
    pieces: list[tuple[int, int, Fraction, Fraction]] = []
    cursor = start
    while cursor < end:
        year, month, _offset = locate(calendar, cursor)
        month_end = month_start_coord(calendar, year, month) + month_length(
            calendar, year, month
        )
        piece_end = min(end, month_end)
        pieces.append((year, month, cursor, piece_end))
        cursor = piece_end
    return pieces


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    """Return the ``(year, month)`` label ``delta`` months away."""
    total = (year * 12 + (month - 1)) + delta
    return total // 12, total % 12 + 1


def window_month_labels(
    query_start: Fraction, query_end: Fraction,
    calendar: str = CAL_NOLEAP,
) -> list[tuple[int, int]]:
    """Month labels whose canonical month interval intersects ``[q0, q1)``.

    For the approved alignment a source month labelled ``(y, m)`` maps onto
    exactly the target-calendar month with the same label, so these labels
    are the only candidate source months a query can touch.
    """
    cal = normalize_calendar(calendar)
    if query_end <= query_start:
        raise ValueError("query window must be non-empty")
    year, month, _offset = locate(cal, query_start)
    labels: list[tuple[int, int]] = []
    guard = 0
    while True:
        guard += 1
        if guard > 100_000:
            raise RuntimeError("window spans too many months")
        month_begin = month_start_coord(cal, year, month)
        if month_begin >= query_end:
            break
        labels.append((year, month))
        year, month = shift_month(year, month, 1)
    return labels


def format_days(value: Fraction) -> str:
    """Exact days plus a decimal glance, e.g. ``29/15 天 (1.933333)``."""
    return f"{value} 天 (≈{float(value):.6f})"


def format_coord(calendar: str, coordinate: Fraction) -> str:
    """Human-readable local wall time for an exact coordinate."""
    return f"{normalize_calendar(calendar)} {coord_to_date(calendar, coordinate)}"
