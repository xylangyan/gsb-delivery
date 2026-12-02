"""Lazy long-archive repeat sources.

A station's long file is described by a small *in-month scheme* (a handful of
template segments with month-relative offsets, amounts and flags) that repeats
every ``period_years`` years over ``[start_year, end_year]``.  Every repeat
instance carries deterministic original identifiers built from an id base and
an ``id_stride`` (the original-number step between consecutive repeat
segments).

The crucial scalability rule: a window query never enumerates the whole year
range, never expands repeat segments eagerly and never computes the LCM of
two stations' periods.  Candidate repeat indices are obtained with integer
ceil/floor division from the window's own year span, so the materialised work
is proportional to the months and template items inside the queried window.
The LCM of two periods may be far larger than the window (or than the whole
archive); each spec is resolved independently.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .calendars import (
    Date,
    date_coord,
    normalize_calendar,
    window_month_labels,
)
from .model import QueryWindow, SourceRecord, as_fraction


def _ceil_div(a: int, b: int) -> int:
    """Ceiling of ``a / b`` for ``b > 0``, exact for all signs."""
    return -((-a) // b)


@dataclass(frozen=True)
class TemplateItem:
    """One scheme segment expressed as offsets in days from the scheme month.

    Offsets use the native calendar's continuous day axis, so an end offset
    greater than the scheme month length naturally crosses the month boundary
    (e.g. a 360_day February scheme with ``start_offset=28, end_offset=31`` runs
    from 2024-02-29 through 2024-03-02).
    """

    start_offset: int
    end_offset: int
    amount: object
    code: str = "R"
    measured: bool = True

    def __post_init__(self) -> None:
        if self.end_offset <= self.start_offset:
            raise ValueError("template item must have end_offset > start_offset")
        as_fraction(self.amount)


@dataclass(frozen=True)
class RepeatSpec:
    """A periodically repeated in-month scheme for one station."""

    spec_id: str
    station_id: str
    calendar: str
    scheme_month: int
    items: tuple[TemplateItem, ...]
    period_years: int
    start_year: int
    end_year: int
    id_prefix: str
    id_start: int = 1
    id_stride: int = 100
    priority: int = 0

    def __post_init__(self) -> None:
        normalize_calendar(self.calendar)
        if not 1 <= self.scheme_month <= 12:
            raise ValueError("scheme_month must be in 1..12")
        if self.period_years < 1:
            raise ValueError("period_years must be >= 1")
        if self.start_year < 1 or self.end_year < self.start_year:
            raise ValueError("invalid [start_year, end_year] range")
        if self.id_stride < 1:
            raise ValueError("id_stride must be >= 1")
        if not self.items:
            raise ValueError("repeat spec needs at least one template item")

    def repeat_index(self, year: int) -> int:
        """Zero-based repeat index of a matching year (requires membership)."""
        if (year - self.start_year) % self.period_years != 0:
            raise ValueError(f"year {year} is not a repeat year of {self.spec_id}")
        return (year - self.start_year) // self.period_years

    def repeat_count(self) -> int:
        """Number of repeat instances in the block (arithmetic, no expansion)."""
        return (self.end_year - self.start_year) // self.period_years + 1

    def matching_years(self) -> tuple[int, ...]:
        """All repeat years in the block (inspection only; small blocks)."""
        count = self.repeat_count()
        return tuple(self.start_year + k * self.period_years for k in range(count))

    def potential_record_count(self) -> int:
        """Analytical total of original rows the full block would contain."""
        return self.repeat_count() * len(self.items)

    def candidate_repeat_indices(self, year_lo: int, year_hi: int) -> range:
        """Repeat indices ``k`` whose year lies in ``[year_lo, year_hi]``.

        Pure integer arithmetic against the block bounds; no year-by-year
        expansion of the block is performed.
        """
        k_low = max(0, _ceil_div(year_lo - self.start_year, self.period_years))
        k_high = min(
            (self.end_year - self.start_year) // self.period_years,
            (year_hi - self.start_year) // self.period_years,
        )
        if k_high < k_low:
            return range(0)
        return range(k_low, k_high + 1)

    def record_id_for(self, year: int, item_index: int) -> str:
        """Deterministic original identifier for one instantiated row."""
        item = self.items[item_index]
        k = self.repeat_index(year)
        original_number = self.id_start + k * self.id_stride + item_index
        return f"{self.id_prefix}-N{original_number:010d}-Y{year:04d}-{item.code}"

    def instance_record(
        self, year: int, item_index: int, *, measured: bool | None = None,
        amount: object = None, record_id: str | None = None,
    ) -> SourceRecord:
        """Instantiate one template item for repeat ``year``."""
        item = self.items[item_index]
        month_begin = date_coord(self.calendar, Date(year, self.scheme_month, 1))
        start_coord = month_begin + item.start_offset
        end_coord = month_begin + item.end_offset
        from .calendars import coord_to_date

        start_date = coord_to_date(self.calendar, start_coord)
        end_date = coord_to_date(self.calendar, end_coord)
        return SourceRecord(
            record_id=record_id or self.record_id_for(year, item_index),
            station_id=self.station_id,
            calendar=self.calendar,
            start=start_date,
            end=end_date,
            amount=item.amount if amount is None else amount,
            measured=item.measured if measured is None else measured,
            source_ref=(
                f"{self.spec_id}:repeat-year={year}:"
                f"k={self.repeat_index(year)}:stride={self.id_stride}"
            ),
        )

    def records_for_window(self, window: QueryWindow) -> tuple[SourceRecord, ...]:
        """Instantiate only the repeat segments whose months touch the window."""
        labels = window_month_labels(window.start_coord, window.end_coord, window.calendar)
        window_years = [year for year, _month in labels]
        # A scheme item may cross one month boundary (and rarely a year), so
        # widen the year probe by one on each side; index arithmetic stays O(1).
        year_lo = min(window_years) - 1
        year_hi = max(window_years) + 1
        touching_labels = set(labels)
        records: list[SourceRecord] = []
        for k in self.candidate_repeat_indices(year_lo, year_hi):
            year = self.start_year + k * self.period_years
            for item_index, _item in enumerate(self.items):
                record = self.instance_record(year, item_index)
                if record.month_labels() & touching_labels:
                    records.append(record)
        return tuple(records)


@dataclass(frozen=True)
class RepeatCatalog:
    """A collection of station repeat specs (the long-archive base source)."""

    specs: tuple[RepeatSpec, ...] = field(default_factory=tuple)
    version_scope: str = "repeat-catalog"

    def records_for_window(self, window: QueryWindow) -> tuple[SourceRecord, ...]:
        records: list[SourceRecord] = []
        for spec in self.specs:
            records.extend(spec.records_for_window(window))
        return tuple(records)

    def potential_record_count(self) -> int:
        return sum(spec.potential_record_count() for spec in self.specs)

    def spec(self, spec_id: str) -> RepeatSpec:
        for spec in self.specs:
            if spec.spec_id == spec_id:
                return spec
        raise KeyError(spec_id)
