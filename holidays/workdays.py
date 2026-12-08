#  holidays
#  --------
#  A fast, efficient Python library for generating country, province and state
#  specific sets of holidays on the fly. It aims to make determining whether a
#  specific date is a holiday as fast and flexible as possible.
#
#  Authors: Vacanza Team and individual contributors (see CONTRIBUTORS file)
#           dr-prodigy <dr.prodigy.github@gmail.com> (c) 2017-2023
#           ryanss <ryanssdev@icloud.com> (c) 2014-2017
#  Website: https://github.com/vacanza/holidays
#  License: MIT (see LICENSE file)

"""Working-day ranges, reconciliation, receipts and replayable snapshots.

This module turns a holiday calendar into an immutable, compact working-day
index.  The index answers endpoint questions over long date ranges without
materialising a date for every possible answer::

    from holidays import country_holidays, workday_calendar

    calendar = workday_calendar(country_holidays("CN", years=range(1901, 2101)))
    result = calendar.find_end_dates("2024-02-04", 0)
    result.intervals  # every feasible endpoint before the next working day

The index is block based.  Counting is constant time per block plus a short
local scan, and overriding a single historical makeup day creates a new
calendar whose block index is updated in place without re-reading the source
holiday calendar.  Snapshots are immutable and self-contained, so results
produced before an override can always be replayed on their original data.
"""

from __future__ import annotations

__all__ = (
    "DateInterval",
    "JointWorkdayResult",
    "ReceiptVerification",
    "WorkdayCalendar",
    "WorkdayEndDateResult",
    "WorkdayEvidence",
    "WorkdayReceipt",
    "WorkdayReconciler",
    "WorkdaySnapshot",
    "workday_calendar",
)

from array import array
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import date, datetime
import hashlib
from inspect import signature
from typing import TYPE_CHECKING, Any

from dateutil.parser import parse

from holidays.calendars.gregorian import _timedelta
from holidays.holiday_base import HolidayBase, DateLike

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

_BLOCK_SIZE = 64
_ONE_DAY = 1


def _as_date(value: DateLike) -> date:
    """Normalize a date-like value to `datetime.date`."""
    if type(value) is date:
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return date(value.year, value.month, value.day)
    if isinstance(value, str):
        if len(value) in {8, 10}:
            try:
                return date.fromisoformat(value)
            except ValueError:
                pass
        return parse(value).date()
    raise TypeError(f"Cannot convert type '{type(value)}' to date.")


def _ordinal(value: date | str) -> int:
    return _as_date(value).toordinal()


@dataclass(frozen=True, order=True)
class DateInterval:
    """A closed interval of dates, inclusive at both ends."""

    start: date
    end: date

    def __post_init__(self) -> None:
        if self.end < self.start:
            raise ValueError("Interval end must not precede its start.")

    def __contains__(self, value: object) -> bool:
        if isinstance(value, (date, str)):
            value_date = _as_date(value)
            return self.start <= value_date <= self.end
        return False

    def __iter__(self) -> Iterator[date]:
        for ordinal in range(self.start.toordinal(), self.end.toordinal() + 1):
            yield date.fromordinal(ordinal)

    def __len__(self) -> int:
        return self.end.toordinal() - self.start.toordinal() + 1

    def dates(self) -> Iterator[date]:
        """Return the interval dates lazily."""
        yield from self

    def intersection(self, other: DateInterval) -> DateInterval | None:
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        return DateInterval(start, end) if start <= end else None


def _union_intervals(left: Sequence[DateInterval], right: Sequence[DateInterval]):
    """Return the union of two sorted, disjoint interval lists."""
    merged: list[DateInterval] = []
    for interval in sorted((*left, *right)):
        if merged and interval.start <= _timedelta(merged[-1].end, _ONE_DAY):
            previous = merged[-1]
            if interval.end > previous.end:
                merged[-1] = DateInterval(previous.start, interval.end)
        else:
            merged.append(interval)
    return merged


def _intersect_intervals(left: Sequence[DateInterval], right: Sequence[DateInterval]):
    """Return the intersection of two sorted, disjoint interval lists."""
    result: list[DateInterval] = []
    left_index = right_index = 0
    while left_index < len(left) and right_index < len(right):
        left_interval = left[left_index]
        right_interval = right[right_index]
        if intersection := left_interval.intersection(right_interval):
            result.append(intersection)
        if left_interval.end < right_interval.end:
            left_index += 1
        else:
            right_index += 1
    return result


@dataclass(frozen=True)
class WorkdayEvidence:
    """The original-calendar explanation for one date's working status."""

    date: date
    working: bool
    weekend: bool
    weekend_workday: bool
    holiday_name: str | None = None
    override: bool | None = None
    source: str | None = None


class WorkdaySnapshot:
    """An immutable, self-contained view of a working-day calendar.

    Snapshots own their bit data as `bytes`.  Creating another snapshot for an
    override never mutates the original, and `replay()` does not consult the
    live holiday calendar, so historical results remain reproducible after a
    calendar or makeup-day change.
    """

    __slots__ = (
        "_bits",
        "_digest",
        "_end",
        "_overrides",
        "_source",
        "_start",
        "_weekend",
        "_weekend_bits",
    )

    def __init__(
        self,
        start: date,
        end: date,
        bits: bytes,
        weekend,
        overrides: Mapping[date, bool],
        source: str | None = None,
        weekend_bits: bytes | None = None,
    ) -> None:
        self._start = start
        self._end = end
        self._bits = bits
        self._weekend = tuple(sorted(weekend)) if weekend_bits is None else ()
        self._weekend_bits = weekend_bits or b""
        self._overrides = {_as_date(dt): bool(working) for dt, working in overrides.items()}
        self._source = source
        self._digest = self._compute_digest()

    @property
    def start(self) -> date:
        return self._start

    @property
    def end(self) -> date:
        return self._end

    @property
    def digest(self) -> str:
        """Stable SHA-256 identity of this snapshot's data and overrides."""
        return self._digest

    @property
    def bits(self) -> bytes:
        return self._bits

    @property
    def weekend_bits(self) -> bytes:
        return self._weekend_bits

    @property
    def overrides(self) -> dict[date, bool]:
        return dict(self._overrides)

    @property
    def source(self) -> str | None:
        return self._source

    def __len__(self) -> int:
        return len(self._bits)

    def _compute_digest(self) -> str:
        payload = bytearray()
        payload.extend(self._start.isoformat().encode("ascii"))
        payload.extend(b"\0")
        payload.extend(self._end.isoformat().encode("ascii"))
        payload.extend(b"\0")
        payload.extend(",".join(str(day) for day in self._weekend).encode("ascii"))
        payload.extend(b"\0")
        payload.extend(self._source.encode("utf-8") if self._source else b"")
        payload.extend(b"\0")
        payload.extend(self._weekend_bits)
        payload.extend(b"\0")
        payload.extend(self._bits)
        for dt, working in sorted(self._overrides.items()):
            payload.extend(dt.isoformat().encode("ascii"))
            payload.extend(b"1" if working else b"0")
        return hashlib.sha256(payload).hexdigest()

    def replay(self) -> WorkdayCalendar:
        """Build an independent calendar from this snapshot alone."""
        return WorkdayCalendar._from_snapshot(self)

    def query(self, start: date | str, workdays: int, **kwargs: Any) -> WorkdayEndDateResult:
        """Run an endpoint query directly against this snapshot."""
        return self.replay().find_end_dates(start, workdays, **kwargs)

    def with_override(self, value: date | str, *, working: bool) -> WorkdaySnapshot:
        """Return a new snapshot with one workday status overridden."""
        calendar = self.replay().with_override(value, working=working)
        return calendar.snapshot()

    def with_overrides(self, overrides: Mapping[date | str, bool]) -> WorkdaySnapshot:
        """Return a new snapshot with several workday statuses overridden."""
        calendar = self.replay().with_overrides(overrides)
        return calendar.snapshot()


class WorkdayCalendar:
    """A compact, immutable working-day index over a closed date range.

    Args:
        source:
            A [`HolidayBase`][holidays.holiday_base.HolidayBase] instance, a
            holiday entity class, or a factory returning a `HolidayBase`.  A
            class is instantiated with the years covered by `start`/`end`; a
            factory that requires `years` receives the same year range.
        years:
            Optional years to cover.  Defaults to the explicit bounds, the
            source's populated years, or the entity's supported year range.
        start, end:
            Optional explicit range bounds.
        overrides:
            Optional mapping of dates to workday status overrides.  `True`
            marks a date as working, `False` as non-working.

    The source calendar is only read while the index is built.  `overrides`
    and `with_override()` are applied to the index directly, so adjusting one
    historical makeup day never re-reads the entire holiday calendar.
    """

    __slots__ = (
        "_bits",
        "_block_counts",
        "_digest_cache",
        "_end",
        "_n",
        "_overrides",
        "_source",
        "_source_name",
        "_start",
        "_weekend",
        "_weekend_bits",
    )

    def __init__(
        self,
        source: HolidayBase | type[HolidayBase] | Any,
        *,
        years: int | Iterable[int] | None = None,
        start: date | str | None = None,
        end: date | str | None = None,
        overrides: Mapping[date | str, bool] | None = None,
    ) -> None:
        if isinstance(source, HolidayBase):
            holiday_source = source
        elif isinstance(source, type):
            first_year = (
                getattr(source, "start_year", 1901) if start is None else _as_date(start).year
            )
            last_year = getattr(source, "end_year", 2100) if end is None else _as_date(end).year
            if years is not None:
                first_year, last_year = _first_year(years, None), _last_year(years, None)
            holiday_source = source(years=range(first_year, last_year + 1))
        elif callable(source):
            if years is not None:
                holiday_source = source(years=years)
            elif not _requires_years(source):
                holiday_source = source()
            else:
                start_year = _as_date(start or end).year
                end_year = _as_date(end or start).year
                holiday_source = source(years=range(start_year, end_year + 1))
            if not isinstance(holiday_source, HolidayBase):
                raise TypeError("Source factory must return a HolidayBase instance.")
        else:
            raise TypeError("Source must be a HolidayBase instance, entity class, or factory.")

        self._source = holiday_source
        self._source_name = _source_name(holiday_source)
        self._start, self._end = _resolve_bounds(holiday_source, years, start, end)
        self._ensure_years()
        self._n = self._end.toordinal() - self._start.toordinal() + 1
        self._weekend = tuple(sorted(getattr(holiday_source, "weekend", {5, 6})))
        self._weekend_bits: bytes = b""
        self._overrides: dict[date, bool] = {
            _as_date(dt): bool(working) for dt, working in (overrides or {}).items()
        }
        self._bits, self._block_counts = self._build_bits()
        self._digest_cache: str | None = None

    def _ensure_years(self) -> None:
        """Populate the source years covered by the index, even with `expand=False`."""
        for year in range(self._start.year, self._end.year + 1):
            if year not in self._source.years:
                self._source.years.add(year)
                if year >= self._source.start_year and year <= self._source.end_year:
                    self._source._populate(year)

    @classmethod
    def _from_snapshot(cls, snapshot: WorkdaySnapshot) -> WorkdayCalendar:
        calendar = cls.__new__(cls)
        calendar._source = None
        calendar._source_name = snapshot.source
        calendar._start = snapshot.start
        calendar._end = snapshot.end
        calendar._n = len(snapshot.bits)
        calendar._weekend = snapshot._weekend
        calendar._weekend_bits = snapshot.weekend_bits
        calendar._overrides = dict(snapshot._overrides)
        calendar._bits = snapshot.bits
        calendar._block_counts = _build_block_counts(calendar._bits)
        calendar._digest_cache = snapshot.digest
        return calendar

    def _build_bits(self) -> tuple[bytes, array]:
        bits = bytearray(self._n)
        weekend_bits = bytearray(self._n)
        source = self._source
        for index, ordinal in enumerate(range(self._start.toordinal(), self._end.toordinal() + 1)):
            dt = date.fromordinal(ordinal)
            is_weekend = source._is_weekend(dt)
            weekend_bits[index] = 1 if is_weekend else 0
            working = dt in source.weekend_workdays if is_weekend else dt not in source
            if dt in self._overrides:
                working = self._overrides[dt]
            bits[index] = 1 if working else 0
        self._weekend_bits = bytes(weekend_bits)
        return bytes(bits), _build_block_counts(bits)

    @property
    def start(self) -> date:
        """First date covered by the index."""
        return self._start

    @property
    def end(self) -> date:
        """Last date covered by the index."""
        return self._end

    @property
    def source(self) -> HolidayBase | None:
        """The holiday calendar used to build the index, if still attached."""
        return self._source

    @property
    def source_name(self) -> str:
        return self._source_name or "snapshot"

    @property
    def overrides(self) -> dict[date, bool]:
        return dict(self._overrides)

    @property
    def digest(self) -> str:
        """Stable SHA-256 identity of the current index and override set."""
        if self._digest_cache is None:
            self._digest_cache = self.snapshot().digest
        return self._digest_cache

    def __len__(self) -> int:
        return self._n

    def _index(self, value: date | str) -> int:
        ordinal = _ordinal(value)
        index = ordinal - self._start.toordinal()
        if not 0 <= index < self._n:
            raise ValueError(
                f"Date {_as_date(value)} is outside the calendar range "
                f"[{self._start}, {self._end}]."
            )
        return index

    def _prefix(self, index: int) -> int:
        """Number of working days at indexes `0..index` (inclusive)."""
        if index < 0:
            return 0
        if index >= self._n:
            return self._total
        block, offset = divmod(index, _BLOCK_SIZE)
        return self._block_counts[block] + sum(self._bits[block * _BLOCK_SIZE : index + 1])

    @property
    def _total(self) -> int:
        return self._block_counts[-1]

    def is_working_day(self, value: date | str) -> bool:
        """Return whether the date is a working day in this index."""
        return bool(self._bits[self._index(value)])

    def is_weekend(self, value: date | str) -> bool:
        """Return whether the date falls on the calendar's weekend."""
        dt = _as_date(value)
        if self._source is not None:
            return self._source._is_weekend(dt)
        index = self._index(dt)
        return (
            bool(self._weekend_bits[index])
            if self._weekend_bits
            else dt.weekday() in self._weekend
        )

    def count(self, start: date | str, end: date | str) -> int:
        """Count working days in the closed interval `[start, end]`."""
        first = self._index(start)
        last = self._index(end)
        if first > last:
            first, last = last, first
        return self._prefix(last) - self._prefix(first - 1)

    def explain(self, value: date | str) -> WorkdayEvidence:
        """Explain a date using the original holiday calendar and overrides."""
        dt = _as_date(value)
        index = self._index(dt)
        weekend = self.is_weekend(dt)
        weekend_workday = weekend and bool(self._bits[index])
        override = self._overrides.get(dt)
        holiday_name = self._source.get(dt) if self._source is not None else None
        return WorkdayEvidence(
            date=dt,
            working=bool(self._bits[index]),
            weekend=weekend,
            weekend_workday=weekend_workday,
            holiday_name=holiday_name,
            override=override,
            source=self._source_name,
        )

    def _nth_working_index(self, start_index: int, n: int) -> int | None:
        """Index of the n-th (1-based) working day at or after `start_index`."""
        if n <= 0 or start_index >= self._n:
            return None

        base = self._prefix(start_index - 1)
        target = base + n
        if target > self._total:
            return None

        start_block = start_index // _BLOCK_SIZE
        if self._block_counts[start_block + 1] < target:
            block = bisect_left(self._block_counts, target, lo=start_block + 1) - 1
        else:
            block = start_block

        if block == start_block:
            index = start_index
            running = base
        else:
            index = block * _BLOCK_SIZE
            running = self._block_counts[block]

        block_end = min((block + 1) * _BLOCK_SIZE, self._n)
        while index < block_end:
            running += self._bits[index]
            if running >= target:
                return index
            index += 1
        raise AssertionError("Working-day block index is inconsistent.")

    def next_working_day(self, value: date | str, *, include_self: bool = False) -> date | None:
        """Return the next working day, optionally including the given date."""
        start_index = self._index(value) + (0 if include_self else 1)
        index = self._nth_working_index(start_index, 1)
        return date.fromordinal(self._start.toordinal() + index) if index is not None else None

    def previous_working_day(
        self, value: date | str, *, include_self: bool = False
    ) -> date | None:
        """Return the previous working day, optionally including the given date."""
        end_index = self._index(value) - (0 if include_self else 1)
        if end_index < 0:
            return None
        working_before = self._prefix(end_index)
        if working_before == 0:
            return None
        index = self._nth_working_index(0, working_before)
        return date.fromordinal(self._start.toordinal() + index) if index is not None else None

    def find_end_dates(
        self,
        start: date | str,
        workdays: int,
        *,
        end: date | str | None = None,
        working_endpoint: bool = False,
    ) -> WorkdayEndDateResult:
        """Find every feasible endpoint with `workdays` working days in `[start, end]`.

        Args:
            start:
                Inclusive start of the search.
            workdays:
                Exact number of working days required in the interval.
            end:
                Optional inclusive upper search bound.  Defaults to the
                calendar's last date.
            working_endpoint:
                Require the endpoint itself to be a working day.  By default
                any date in the feasible plateau is accepted, which is what
                makes a zero result potentially ambiguous.

        Returns:
            A replayable result whose `intervals` cover every feasible endpoint.
        """
        if not isinstance(workdays, int) or isinstance(workdays, bool):
            raise TypeError("workdays must be an integer.")
        if workdays < 0:
            raise ValueError("workdays must not be negative.")

        start_date = _as_date(start)
        start_index = self._index(start_date)
        if end is None:
            end_date = self._end
            end_index = self._n - 1
        else:
            end_date = _as_date(end)
            if end_date < self._start:
                raise ValueError("Search end must not precede the calendar start.")
            end_index = min(self._index(end_date), self._n - 1)
        if end_index < start_index:
            intervals: list[DateInterval] = []
        elif workdays == 0:
            if self._bits[start_index] or working_endpoint:
                intervals = []
            else:
                first_working = self._nth_working_index(start_index, 1)
                last_index = (
                    end_index if first_working is None else min(first_working - 1, end_index)
                )
                intervals = (
                    [DateInterval(self._date(start_index), self._date(last_index))]
                    if last_index >= start_index
                    else []
                )
        else:
            end_working_index = self._nth_working_index(start_index, workdays)
            if end_working_index is None or end_working_index > end_index:
                intervals = []
            elif working_endpoint:
                end_date_value = self._date(end_working_index)
                intervals = [DateInterval(end_date_value, end_date_value)]
            else:
                next_working_index = self._nth_working_index(end_working_index + 1, 1)
                last_index = (
                    end_index
                    if next_working_index is None
                    else min(next_working_index - 1, end_index)
                )
                intervals = [DateInterval(self._date(end_working_index), self._date(last_index))]

        return WorkdayEndDateResult(
            self.snapshot(),
            start_date,
            workdays,
            bool(working_endpoint),
            end_date,
            intervals,
        )

    def find_endpoints(self, start: date | str, workdays: int, **kwargs: Any):
        """Alias for [`find_end_dates`][holidays.workdays.WorkdayCalendar.find_end_dates]."""
        return self.find_end_dates(start, workdays, **kwargs)

    def end_dates(self, start: date | str, workdays: int, **kwargs: Any):
        """Alias for [`find_end_dates`][holidays.workdays.WorkdayCalendar.find_end_dates]."""
        return self.find_end_dates(start, workdays, **kwargs)

    def _date(self, index: int) -> date:
        return date.fromordinal(self._start.toordinal() + index)

    def snapshot(self) -> WorkdaySnapshot:
        """Capture an immutable, self-contained snapshot of this calendar."""
        return WorkdaySnapshot(
            self._start,
            self._end,
            self._bits,
            self._weekend,
            self._overrides,
            self._source_name,
            weekend_bits=self._weekend_bits,
        )

    def with_override(self, value: date | str, *, working: bool) -> WorkdayCalendar:
        """Return a new calendar with one workday status overridden.

        The update touches one block-local bit and shifts the block prefix
        counts after it; the source holiday calendar is not re-read.
        """
        dt = _as_date(value)
        index = self._index(dt)
        if bool(self._bits[index]) == working:
            return self

        bits = bytearray(self._bits)
        bits[index] = 1 if working else 0
        block_counts = array("I", self._block_counts)
        delta = 1 if working else -1
        block = index // _BLOCK_SIZE
        for block_index in range(block + 1, len(block_counts)):
            block_counts[block_index] += delta

        calendar = self.__class__.__new__(self.__class__)
        calendar._source = self._source
        calendar._source_name = self._source_name
        calendar._start = self._start
        calendar._end = self._end
        calendar._n = self._n
        calendar._weekend = self._weekend
        calendar._weekend_bits = self._weekend_bits
        calendar._overrides = dict(self._overrides)
        calendar._overrides[dt] = bool(working)
        calendar._bits = bytes(bits)
        calendar._block_counts = block_counts
        calendar._digest_cache = None
        return calendar

    def with_overrides(self, overrides: Mapping[date | str, bool]) -> WorkdayCalendar:
        """Return a new calendar with several workday statuses overridden."""
        calendar: WorkdayCalendar = self
        for value, working in overrides.items():
            calendar = calendar.with_override(value, working=bool(working))
        return calendar

    def verify_receipt(self, receipt: WorkdayReceipt, *, label: str | None = None):
        """Verify one historical receipt against this calendar."""
        return receipt.verify(self, label=label)

    def _receipt_counts(self, start: date, end: date) -> tuple[int, list[date]]:
        return self.count(start, end), list(
            self._iter_working_dates(self._index(start), self._index(end))
        )

    def _iter_working_dates(self, first: int, last: int) -> Iterator[date]:
        for index in range(first, last + 1):
            if self._bits[index]:
                yield self._date(index)


def _build_block_counts(bits: bytes | bytearray) -> array:
    counts = array("I", [0])
    running = 0
    for block_start in range(0, len(bits), _BLOCK_SIZE):
        running += sum(bits[block_start : block_start + _BLOCK_SIZE])
        counts.append(running)
    return counts


def _requires_years(source: object) -> bool:
    """Return whether a callable's ``years`` parameter has no default."""
    try:
        parameters = signature(source).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == "years" and parameter.default is parameter.empty
        for parameter in parameters
    )


def _source_name(source: HolidayBase) -> str:
    value = getattr(source, "country", None) or getattr(source, "market", None)
    return value if isinstance(value, str) and value else type(source).__name__


def _first_year(years: int | Iterable[int] | None, start: date | str | None) -> int:
    if start is not None:
        return _as_date(start).year
    if years is None:
        return 1901
    if isinstance(years, int):
        return years
    return min(years)


def _last_year(years: int | Iterable[int] | None, end: date | str | None) -> int | None:
    if end is not None:
        return _as_date(end).year
    if years is None:
        return None
    if isinstance(years, int):
        return years
    return max(years)


def _resolve_bounds(
    source: HolidayBase,
    years: int | Iterable[int] | None,
    start: date | str | None,
    end: date | str | None,
) -> tuple[date, date]:
    if start is not None:
        first = _as_date(start)
    elif years is not None:
        first = date(_first_year(years, None), 1, 1)
    elif getattr(source, "years", None):
        first = date(min(source.years), 1, 1)
    else:
        first = date(getattr(source, "start_year", 1901), 1, 1)

    if end is not None:
        last = _as_date(end)
    elif years is not None:
        last = date(_last_year(years, None), 12, 31)
    elif getattr(source, "years", None):
        last = date(max(source.years), 12, 31)
    else:
        last = date(getattr(source, "end_year", 2100), 12, 31)

    if last < first:
        raise ValueError("Calendar end must not precede its start.")
    return first, last


@dataclass(frozen=True)
class WorkdayEndDateResult:
    """Every feasible endpoint for one start/workday-count query."""

    snapshot: WorkdaySnapshot
    start: date
    workdays: int
    working_endpoint: bool
    end: date
    intervals: tuple[DateInterval, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "intervals", tuple(self.intervals))

    @property
    def digest(self) -> str:
        return self.snapshot.digest

    @property
    def is_empty(self) -> bool:
        return not self.intervals

    @property
    def is_unique(self) -> bool:
        return len(self.intervals) == 1 and len(self.intervals[0]) == 1

    @property
    def is_ambiguous(self) -> bool:
        return sum(len(interval) for interval in self.intervals) > 1

    @property
    def count(self) -> int:
        return sum(len(interval) for interval in self.intervals)

    @property
    def first(self) -> date | None:
        return self.intervals[0].start if self.intervals else None

    @property
    def last(self) -> date | None:
        return self.intervals[-1].end if self.intervals else None

    @property
    def dates(self) -> tuple[date, ...]:
        return tuple(self.iter_dates())

    def iter_dates(self) -> Iterator[date]:
        for interval in self.intervals:
            yield from interval

    def replay(self) -> WorkdayEndDateResult:
        """Recompute this result from its original snapshot."""
        return self.snapshot.query(
            self.start,
            self.workdays,
            end=self.end,
            working_endpoint=self.working_endpoint,
        )

    def verify(self) -> bool:
        """Return whether replaying the snapshot reproduces the same intervals."""
        return self.replay().intervals == self.intervals


@dataclass(frozen=True)
class ReceiptVerification:
    """Support and conflict evidence for one receipt under one calendar."""

    receipt: WorkdayReceipt
    label: str
    supported: bool
    supporting_dates: tuple[date, ...]
    conflicting_dates: tuple[date, ...]
    actual_workdays: int | None
    expected_workdays: int | None
    evidence: tuple[WorkdayEvidence, ...] = field(default_factory=tuple)

    def __bool__(self) -> bool:
        return self.supported


@dataclass(frozen=True)
class WorkdayReceipt:
    """A historical workday claim.

    A receipt either claims one date's status (`date` plus `working`) or a
    whole span's working-day count (`start`, `end` plus `workdays`).
    """

    date: date | None = None
    working: bool | None = None
    start: date | None = None
    end: date | None = None
    workdays: int | None = None
    source: str = ""

    def __post_init__(self) -> None:
        single = self.date is not None
        span = self.start is not None or self.end is not None or self.workdays is not None
        if single and span:
            raise ValueError("A receipt cannot be both a single date and a span.")
        if not single and not span:
            raise ValueError("A receipt must have either a date or a span.")
        if single:
            if self.working is None:
                raise ValueError("A single-date receipt requires `working`.")
            object.__setattr__(self, "date", _as_date(self.date))
        else:
            if self.start is None or self.end is None or self.workdays is None:
                raise ValueError("A span receipt requires start, end, and workdays.")
            first, last = _as_date(self.start), _as_date(self.end)
            if last < first:
                raise ValueError("Receipt span end must not precede its start.")
            if self.workdays < 0:
                raise ValueError("workdays must not be negative.")
            object.__setattr__(self, "start", first)
            object.__setattr__(self, "end", last)

    @classmethod
    def working_on(cls, value: date | str, *, source: str = "") -> WorkdayReceipt:
        return cls(date=_as_date(value), working=True, source=source)

    @classmethod
    def not_working_on(cls, value: date | str, *, source: str = "") -> WorkdayReceipt:
        return cls(date=_as_date(value), working=False, source=source)

    @classmethod
    def observed_span(
        cls, start: date | str, end: date | str, workdays: int, *, source: str = ""
    ) -> WorkdayReceipt:
        return cls(
            start=_as_date(start),
            end=_as_date(end),
            workdays=workdays,
            source=source,
        )

    def verify(
        self, calendar: WorkdayCalendar, *, label: str | None = None
    ) -> ReceiptVerification:
        """Verify this receipt against a calendar."""
        label = label or calendar.source_name
        if self.date is not None:
            evidence = (calendar.explain(self.date),)
            actual = evidence[0].working
            supported = actual == self.working
            return ReceiptVerification(
                receipt=self,
                label=label,
                supported=supported,
                supporting_dates=(self.date,) if supported else (),
                conflicting_dates=() if supported else (self.date,),
                actual_workdays=1 if actual else 0,
                expected_workdays=1 if self.working else 0,
                evidence=evidence,
            )

        actual_count, working_dates = calendar._receipt_counts(self.start, self.end)
        supported = actual_count == self.workdays
        working_date_set = set(working_dates)
        dates = tuple(
            date.fromordinal(ordinal)
            for ordinal in range(self.start.toordinal(), self.end.toordinal() + 1)
        )

        # A span receipt is supported by its actual working dates.  When the
        # count is off, the dates whose status flip would move it toward the
        # claimed count are the relevant conflicts: non-working dates when
        # more workdays are claimed, working dates when fewer are claimed.
        if supported:
            supporting_dates = working_dates
            conflicting_dates: tuple[date, ...] = ()
        elif actual_count < self.workdays:
            supporting_dates = working_dates
            conflicting_dates = tuple(dt for dt in dates if dt not in working_date_set)
        else:
            supporting_dates = tuple(dt for dt in dates if dt not in working_date_set)
            conflicting_dates = working_dates

        return ReceiptVerification(
            receipt=self,
            label=label,
            supported=supported,
            supporting_dates=tuple(supporting_dates),
            conflicting_dates=tuple(conflicting_dates),
            actual_workdays=actual_count,
            expected_workdays=self.workdays,
        )


class WorkdayReconciler:
    """Reconcile endpoint queries and receipts across multiple calendars.

    The same endpoint must satisfy every calendar; independently picking one
    feasible endpoint per calendar is not sufficient.  `mode="all"` intersects
    each calendar's feasible endpoint intervals.
    """

    def __init__(
        self,
        calendars: Sequence[WorkdayCalendar | HolidayBase],
        labels: Sequence[str] | None = None,
    ) -> None:
        self._calendars = tuple(
            calendar if isinstance(calendar, WorkdayCalendar) else WorkdayCalendar(calendar)
            for calendar in calendars
        )
        if not self._calendars:
            raise ValueError("At least one calendar is required.")
        if labels is not None and len(labels) != len(self._calendars):
            raise ValueError("Labels must match calendars one-to-one.")
        self._labels = (
            tuple(labels)
            if labels is not None
            else tuple(
                f"{calendar.source_name}:{index}" for index, calendar in enumerate(self._calendars)
            )
        )
        if len(set(self._labels)) != len(self._labels):
            raise ValueError("Calendar labels must be unique.")

        self.start = max(calendar.start for calendar in self._calendars)
        self.end = min(calendar.end for calendar in self._calendars)
        if self.end < self.start:
            raise ValueError("Calendars do not share a common date range.")
        self._reference_start_ordinal = self.start.toordinal()

    @property
    def calendars(self) -> dict[str, WorkdayCalendar]:
        return dict(zip(self._labels, self._calendars))

    @property
    def labels(self) -> tuple[str, ...]:
        return self._labels

    def count(self, start: date | str, end: date | str) -> dict[str, int]:
        """Working-day counts per calendar for a closed interval."""
        return {
            label: calendar.count(start, end)
            for label, calendar in zip(self._labels, self._calendars)
        }

    def find_end_dates(
        self,
        start: date | str,
        workdays: int,
        *,
        end: date | str | None = None,
        working_endpoint: bool = False,
        mode: str = "all",
    ) -> JointWorkdayResult:
        """Find endpoints satisfying every calendar (`all`) or any (`any`)."""
        if mode not in {"all", "any"}:
            raise ValueError("mode must be 'all' or 'any'.")
        last = self.end if end is None else _as_date(end)
        if last < self.start:
            raise ValueError("End must not precede the reconciler's common start.")

        results = {
            label: calendar.find_end_dates(
                start,
                workdays,
                end=last,
                working_endpoint=working_endpoint,
            )
            for label, calendar in zip(self._labels, self._calendars)
        }

        intervals = results[self._labels[0]].intervals
        for label in self._labels[1:]:
            other = results[label].intervals
            intervals = (
                _intersect_intervals(intervals, other)
                if mode == "all"
                else _union_intervals(intervals, other)
            )

        return JointWorkdayResult(
            reconciler=self,
            start=_as_date(start),
            workdays=workdays,
            end=last,
            mode=mode,
            per_calendar=results,
            intervals=tuple(intervals),
            working_endpoint=working_endpoint,
        )

    def agreement(self, start: date | str, end: date | str) -> tuple[DateInterval, ...]:
        """Dates on which all calendars agree either way."""
        first = max(_as_date(start), self.start)
        last = min(_as_date(end), self.end)
        if last < first:
            return ()
        first_index = self._reference_index(first)
        last_index = self._reference_index(last)
        agreeing: list[DateInterval] = []
        run_start: date | None = None
        previous: date | None = None
        for index in range(first_index, last_index + 1):
            day = date.fromordinal(self._reference_start_ordinal + index)
            statuses = {calendar.is_working_day(day) for calendar in self._calendars}
            if len(statuses) == 1:
                if run_start is None:
                    run_start = day
            elif run_start is not None:
                agreeing.append(DateInterval(run_start, previous))
                run_start = None
            previous = day
        if run_start is not None:
            agreeing.append(DateInterval(run_start, previous))
        return tuple(agreeing)

    def _reference_index(self, value: date) -> int:
        return value.toordinal() - self._reference_start_ordinal

    def only_working(
        self, label: str, start: date | str, end: date | str
    ) -> tuple[DateInterval, ...]:
        """Dates where exactly the named calendar is working.

        This answers the signing question "which day is only this location
        working?", with intervals rather than an expanded date list.
        """
        try:
            calendar = self.calendars[label]
        except KeyError as error:
            raise ValueError(f"Unknown calendar label: {label}") from error
        first = max(_as_date(start), self.start)
        last = min(_as_date(end), self.end)
        if last < first:
            return ()
        other_calendars = [
            other
            for other_label, other in zip(self._labels, self._calendars)
            if other_label != label
        ]
        intervals: list[DateInterval] = []
        run_start: date | None = None
        previous: date | None = None
        day = first
        while day <= last:
            only = calendar.is_working_day(day) and all(
                not other.is_working_day(day) for other in other_calendars
            )
            if only:
                if run_start is None:
                    run_start = day
            elif run_start is not None:
                intervals.append(DateInterval(run_start, previous))
                run_start = None
            previous = day
            day = _timedelta(day, 1)
        if run_start is not None:
            intervals.append(DateInterval(run_start, previous))
        return tuple(intervals)

    def any_working(self, start: date | str, end: date | str) -> tuple[DateInterval, ...]:
        """Dates where at least one calendar is working."""
        first = max(_as_date(start), self.start)
        last = min(_as_date(end), self.end)
        if last < first:
            return ()
        intervals: list[DateInterval] = []
        run_start: date | None = None
        previous: date | None = None
        day = first
        while day <= last:
            working = any(calendar.is_working_day(day) for calendar in self._calendars)
            if working:
                if run_start is None:
                    run_start = day
            elif run_start is not None:
                intervals.append(DateInterval(run_start, previous))
                run_start = None
            previous = day
            day = _timedelta(day, 1)
        if run_start is not None:
            intervals.append(DateInterval(run_start, previous))
        return tuple(intervals)

    def verify_receipts(
        self, receipts: Iterable[WorkdayReceipt]
    ) -> dict[str, tuple[ReceiptVerification, ...]]:
        """Verify each receipt under each calendar."""
        return {
            label: tuple(receipt.verify(calendar, label=label) for receipt in receipts)
            for label, calendar in zip(self._labels, self._calendars)
        }


@dataclass(frozen=True)
class JointWorkdayResult:
    """A joint endpoint result across several calendars."""

    reconciler: WorkdayReconciler
    start: date
    workdays: int
    end: date
    mode: str
    per_calendar: Mapping[str, WorkdayEndDateResult]
    intervals: tuple[DateInterval, ...]
    working_endpoint: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "intervals", tuple(self.intervals))

    @property
    def agreed_intervals(self) -> tuple[DateInterval, ...]:
        """Endpoints feasible under every calendar."""
        intervals = self.per_calendar[self.reconciler.labels[0]].intervals
        for label in self.reconciler.labels[1:]:
            intervals = _intersect_intervals(intervals, self.per_calendar[label].intervals)
        return tuple(intervals)

    @property
    def conflicting_intervals(self) -> tuple[DateInterval, ...]:
        """Feasible for at least one, but not every, calendar."""
        union = self.per_calendar[self.reconciler.labels[0]].intervals
        for label in self.reconciler.labels[1:]:
            union = _union_intervals(union, self.per_calendar[label].intervals)
        return tuple(_subtract_intervals(union, self.agreed_intervals))

    @property
    def signable_dates(self) -> tuple[date, ...]:
        """Dates that every calendar uniquely identifies as the endpoint."""
        unique_dates = {
            label: result.first for label, result in self.per_calendar.items() if result.is_unique
        }
        if len(unique_dates) != len(self.per_calendar):
            return ()
        dates = set(unique_dates.values())
        return (dates.pop(),) if len(dates) == 1 else ()

    @property
    def signed_date(self) -> date | None:
        """The single date every calendar uniquely identifies, if any."""
        dates = self.signable_dates
        return dates[0] if dates else None

    @property
    def is_signable(self) -> bool:
        """Whether a unique endpoint is agreed by every calendar."""
        return bool(self.signable_dates)

    @property
    def count(self) -> int:
        return sum(len(interval) for interval in self.intervals)

    @property
    def is_empty(self) -> bool:
        return not self.intervals

    def iter_dates(self) -> Iterator[date]:
        for interval in self.intervals:
            yield from interval

    def only_working(
        self, label: str, start: date | str | None = None, end: date | str | None = None
    ) -> tuple[DateInterval, ...]:
        """Dates where only `label` is working within this query's range."""
        return self.reconciler.only_working(
            label,
            start or self.start,
            end or self.end,
        )

    def replay(self) -> JointWorkdayResult:
        """Recompute this joint query from each calendar's original snapshot."""
        calendars = [result.snapshot.replay() for result in self.per_calendar.values()]
        reconciler = WorkdayReconciler(calendars, list(self.per_calendar))
        return reconciler.find_end_dates(
            self.start,
            self.workdays,
            end=self.end,
            working_endpoint=self.working_endpoint,
            mode=self.mode,
        )

    def verify(self) -> bool:
        """Return whether replaying every calendar snapshot reproduces the result."""
        replay = self.replay()
        return (
            all(
                replay.per_calendar[label].intervals == result.intervals
                for label, result in self.per_calendar.items()
            )
            and replay.intervals == self.intervals
        )


def _subtract_intervals(
    source: Sequence[DateInterval], remove: Sequence[DateInterval]
) -> list[DateInterval]:
    result: list[DateInterval] = []
    remove_index = 0
    for interval in source:
        current_start = interval.start
        while remove_index < len(remove) and remove[remove_index].end < current_start:
            remove_index += 1
        local_index = remove_index
        while current_start <= interval.end and local_index < len(remove):
            removal = remove[local_index]
            if removal.start > interval.end:
                break
            if removal.start > current_start:
                result.append(DateInterval(current_start, _timedelta(removal.start, -1)))
            current_start = max(current_start, _timedelta(removal.end, 1))
            local_index += 1
        if current_start <= interval.end:
            result.append(DateInterval(current_start, interval.end))
    return result


def workday_calendar(
    source: HolidayBase | type[HolidayBase] | Any,
    *,
    years: int | Iterable[int] | None = None,
    start: date | str | None = None,
    end: date | str | None = None,
    overrides: Mapping[date | str, bool] | None = None,
) -> WorkdayCalendar:
    """Create a [`WorkdayCalendar`][holidays.workdays.WorkdayCalendar]."""
    return WorkdayCalendar(
        source,
        years=years,
        start=start,
        end=end,
        overrides=overrides,
    )
