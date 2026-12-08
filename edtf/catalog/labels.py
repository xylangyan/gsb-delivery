"""Expand EDTF labels into the concrete Gregorian dates they can claim."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from functools import lru_cache

from edtf.catalog.calendar import (
    MAX_YEAR,
    MIN_YEAR,
    days_in_month,
    from_ordinal,
    is_valid_date,
    to_ordinal,
)
from edtf.convert import old_specs_to_new_specs_expression
from edtf.parser import (
    Date,
    DateAndTime,
    EarlierConsecutives,
    ExponentialYear,
    Interval,
    LaterConsecutives,
    Level2Season,
    LongYear,
    MultipleDates,
    OneOfASet,
    PartialUncertainOrApproximate,
    PartialUnspecified,
    Season,
    UncertainOrApproximate,
    Unspecified,
    UnspecifiedIntervalSection,
    parse_edtf,
)

MIN_ORDINAL = to_ordinal(MIN_YEAR, 1, 1)
MAX_ORDINAL = to_ordinal(MAX_YEAR, 12, 31)


class LabelError(ValueError):
    """Raised when an EDTF label cannot be mapped onto supported dates."""


@dataclass(frozen=True)
class Coverage:
    """A set of Gregorian dates represented as inclusive ordinal intervals."""

    intervals: tuple[tuple[int, int], ...] = ()

    @classmethod
    def from_points(cls, points) -> Coverage:
        points = sorted(set(points))
        if not points:
            return cls()
        intervals = []
        start = previous = points[0]
        for point in points[1:]:
            if point == previous + 1:
                previous = point
                continue
            intervals.append((start, previous))
            start = previous = point
        intervals.append((start, previous))
        return cls(tuple(intervals))

    @classmethod
    def from_intervals(cls, intervals) -> Coverage:
        ordered = sorted(intervals)
        merged: list[tuple[int, int]] = []
        for start, end in ordered:
            if end < start:
                continue
            if merged and start <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return cls(tuple(merged))

    @classmethod
    def between(cls, start: int, end: int) -> Coverage:
        if end < start:
            return cls()
        return cls(((start, end),))

    def __bool__(self) -> bool:
        return bool(self.intervals)

    def __len__(self) -> int:
        return sum(end - start + 1 for start, end in self.intervals)

    def __iter__(self):
        for start, end in self.intervals:
            yield from range(start, end + 1)

    def contains(self, ordinal: int) -> bool:
        for start, end in self.intervals:
            if ordinal < start:
                return False
            if ordinal <= end:
                return True
        return False

    def union(self, other: Coverage) -> Coverage:
        if not self:
            return other
        if not other:
            return self
        return Coverage.from_intervals(self.intervals + other.intervals)

    def intersection(self, other: Coverage) -> Coverage:
        if not self or not other:
            return Coverage()
        result = []
        left = right = 0
        while left < len(self.intervals) and right < len(other.intervals):
            a_start, a_end = self.intervals[left]
            b_start, b_end = other.intervals[right]
            start = max(a_start, b_start)
            end = min(a_end, b_end)
            if start <= end:
                result.append((start, end))
            if a_end < b_end:
                left += 1
            else:
                right += 1
        return Coverage(tuple(result))

    def difference(self, other: Coverage) -> Coverage:
        if not self or not other:
            return self
        result = []
        right = 0
        for start, end in self.intervals:
            cursor = start
            while right < len(other.intervals) and other.intervals[right][1] < cursor:
                right += 1
            scan = right
            while scan < len(other.intervals) and other.intervals[scan][0] <= end:
                other_start, other_end = other.intervals[scan]
                if other_start > cursor:
                    result.append((cursor, min(end, other_start - 1)))
                cursor = max(cursor, other_end + 1)
                if cursor > end:
                    break
                scan += 1
            if cursor <= end:
                result.append((cursor, end))
        return Coverage(tuple(result))

    def is_subset(self, other: Coverage) -> bool:
        if not self:
            return True
        right = 0
        for start, end in self.intervals:
            while right < len(other.intervals) and other.intervals[right][1] < start:
                right += 1
            if right >= len(other.intervals):
                return False
            other_start, other_end = other.intervals[right]
            if start < other_start:
                return False
            cursor = start
            while cursor <= end:
                if right >= len(other.intervals):
                    return False
                other_start, other_end = other.intervals[right]
                if other_start > cursor:
                    return False
                cursor = other_end + 1
                if cursor <= end:
                    right += 1
            if cursor > end:
                continue
        return True

    def overlaps(self, other: Coverage) -> bool:
        if not self or not other:
            return False
        left = right = 0
        while left < len(self.intervals) and right < len(other.intervals):
            start, end = self.intervals[left]
            other_start, other_end = other.intervals[right]
            if end < other_start:
                left += 1
            elif other_end < start:
                right += 1
            else:
                return True
        return False

    def to_json(self) -> list[dict[str, str]]:
        return [
            {"start": _iso(start), "end": _iso(end)} for start, end in self.intervals
        ]

    def points(self, limit: int | None = None):
        produced = 0
        for start, end in self.intervals:
            for value in range(start, end + 1):
                yield value
                produced += 1
                if limit is not None and produced >= limit:
                    return


def _iso(ordinal: int) -> str:
    year, month, day = from_ordinal(ordinal)
    return f"{year:04d}-{month:02d}-{day:02d}"


def _digit_expansions(pattern: str):
    if not pattern:
        yield 0
        return
    if "X" not in pattern:
        yield int(pattern)
        return
    for digits in itertools.product("0123456789", repeat=pattern.count("X")):
        value = list(pattern)
        counter = iter(digits)
        for index, char in enumerate(value):
            if char == "X":
                value[index] = next(counter)
        yield int("".join(value))


def _year_expansions(pattern: str) -> list[int]:
    if pattern.startswith("-"):
        return []
    values = _digit_expansions(pattern)
    return [value for value in values if MIN_YEAR <= value <= MAX_YEAR]


def _date_points(year: str | None, month: str | None, day: str | None) -> Coverage:
    if not year:
        raise LabelError("label has no year")
    years = _year_expansions(year)
    if not years:
        return Coverage()

    def month_values(year_value: int):
        if month is None or month == "XX":
            return range(1, 13)
        if "X" in month:
            return [value for value in _digit_expansions(month) if 1 <= value <= 12]
        return [int(month)]

    def day_values(year_value: int, month_value: int):
        if day is None or day == "XX":
            return range(1, days_in_month(year_value, month_value) + 1)
        if "X" in day:
            return list(_digit_expansions(day))
        return [int(day)]

    intervals: list[tuple[int, int]] = []
    interval_start = interval_end = None
    for year_value in years:
        for month_value in month_values(year_value):
            if not 1 <= month_value <= 12:
                continue
            for day_value in day_values(year_value, month_value):
                if not is_valid_date(year_value, month_value, day_value):
                    continue
                ordinal = to_ordinal(year_value, month_value, day_value)
                if interval_start is None:
                    interval_start = interval_end = ordinal
                elif ordinal == interval_end + 1:
                    interval_end = ordinal
                else:
                    intervals.append((interval_start, interval_end))
                    interval_start = interval_end = ordinal
    if interval_start is not None:
        intervals.append((interval_start, interval_end))
    return Coverage(tuple(intervals))


def _expand_object(obj) -> Coverage:
    if isinstance(obj, DateAndTime):
        return _expand_object(obj.date)
    if isinstance(obj, UncertainOrApproximate):
        return _expand_object(obj.date)
    if isinstance(
        obj, (Unspecified, PartialUnspecified, PartialUncertainOrApproximate)
    ):
        if getattr(obj, "season", None):
            return _expand_season(obj.season, obj.year)
        return _date_points(obj.year, obj.month, obj.day)
    if isinstance(obj, (Season, Level2Season)):
        return _expand_season(obj, obj.year)
    if isinstance(obj, Date):
        return _date_points(obj.year, obj.month, obj.day)
    if isinstance(obj, (LongYear, ExponentialYear)):
        year_value = obj._precise_year()
        if not MIN_YEAR <= year_value <= MAX_YEAR:
            return Coverage()
        return Coverage.between(
            to_ordinal(year_value, 1, 1),
            to_ordinal(year_value, 12, 31),
        )
    if isinstance(obj, EarlierConsecutives):
        return Coverage.between(MIN_ORDINAL, _coverage_end(obj.upper))
    if isinstance(obj, LaterConsecutives):
        return Coverage.between(_coverage_start(obj.lower), MAX_ORDINAL)
    if isinstance(obj, Interval):
        start = _interval_start(obj.lower, obj.upper)
        end = _interval_end(obj.upper, obj.lower)
        if start is None or end is None or end < start:
            return Coverage()
        return Coverage.between(start, end)
    if isinstance(obj, (OneOfASet, MultipleDates)):
        result = Coverage()
        for item in obj.objects:
            result = result.union(_expand_object(item))
        return result
    raise LabelError(f"unsupported EDTF label type: {type(obj).__name__}")


def _expand_season(season, year) -> Coverage:
    year_text = str(year)
    if "X" in year_text or year_text.startswith("-"):
        raise LabelError(f"unsupported season year: {year!r}")
    year_value = int(year_text)
    if not MIN_YEAR <= year_value <= MAX_YEAR:
        return Coverage()
    first = season._precise_month("earliest")
    last = season._precise_month("latest")
    return Coverage.between(
        to_ordinal(year_value, first, 1),
        to_ordinal(year_value, last, days_in_month(year_value, last)),
    )


def _coverage_start(obj) -> int:
    coverage = _expand_object(obj)
    if not coverage:
        raise LabelError(f"label {obj} has no supported Gregorian dates")
    return coverage.intervals[0][0]


def _coverage_end(obj) -> int:
    coverage = _expand_object(obj)
    if not coverage:
        raise LabelError(f"label {obj} has no supported Gregorian dates")
    return coverage.intervals[-1][1]


def _interval_start(lower, upper) -> int | None:
    if isinstance(lower, UnspecifiedIntervalSection):
        if lower.is_open:
            return MIN_ORDINAL
        end = _coverage_end(upper)
        return max(MIN_ORDINAL, end - 3660)
    return _coverage_start(lower)


def _interval_end(upper, lower) -> int | None:
    if isinstance(upper, UnspecifiedIntervalSection):
        if upper.is_open:
            return MAX_ORDINAL
        start = _coverage_start(lower)
        return min(MAX_ORDINAL, start + 3660)
    return _coverage_end(upper)


@lru_cache(maxsize=4096)
def expand_edtf(edtf_text: str) -> Coverage:
    """Return every Gregorian date an EDTF label can literally claim."""

    if not edtf_text or not isinstance(edtf_text, str):
        raise LabelError(f"invalid EDTF label: {edtf_text!r}")
    try:
        parsed = parse_edtf(old_specs_to_new_specs_expression(edtf_text))
    except Exception as exc:  # noqa: BLE001 - expose a catalog-level error
        raise LabelError(f"cannot parse EDTF label {edtf_text!r}: {exc}") from exc
    if parsed is None:
        raise LabelError(f"cannot parse EDTF label {edtf_text!r}")
    try:
        return _expand_object(parsed)
    except LabelError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LabelError(f"cannot expand EDTF label {edtf_text!r}: {exc}") from exc
