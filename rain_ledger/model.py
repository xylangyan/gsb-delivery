"""Domain model: source records, query windows, roster priority, versions.

A *source record* is one delivered rainfall row: a half-open interval in the
station's native calendar, the whole-segment rainfall total, a measured /
missing flag and the source identifier.  Same-station valid intervals inside
one version never overlap each other (cross-station overlaps are resolved by
the roster priority in :mod:`rain_ledger.engine`).

A *version* is an immutable accounting edition: a base :class:`RecordSource`
(the given original table, or the lazy long-archive repeat catalog) plus a
small tuple of corrections.  Corrections are ``insert`` (new id) or
``replace`` (same id overwrites the base row).  Creating a corrected version
never mutates the signed old edition.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Protocol, Sequence

from .calendars import (
    CAL_NOLEAP,
    Date,
    date_coord,
    normalize_calendar,
    window_month_labels,
)


def as_fraction(value: Any) -> Fraction:
    """Coerce amounts to exact :class:`Fraction`.

    Floats are converted through their shortest decimal spelling so that
    ``12.5`` stays exactly ``25/2`` instead of a binary artefact.
    """
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, str):
        return Fraction(value.strip())
    raise TypeError(f"cannot coerce rainfall amount {value!r} to Fraction")


@dataclass(frozen=True)
class SourceRecord:
    """One original rainfall record (the ledger's atomic source row)."""

    record_id: str
    station_id: str
    calendar: str
    start: Date
    end: Date
    amount: Any
    measured: bool = True
    source_ref: str = ""

    def __post_init__(self) -> None:
        cal = normalize_calendar(self.calendar)
        object.__setattr__(self, "calendar", cal)
        self.start.validate_day(cal)
        self.end.validate_day(cal)
        x0 = date_coord(cal, self.start)
        x1 = date_coord(cal, self.end)
        if x1 <= x0:
            raise ValueError(
                f"record {self.record_id!r}: half-open interval must satisfy "
                f"start < end, got {self.start} -> {self.end}"
            )
        amount = as_fraction(self.amount)
        if amount < 0:
            raise ValueError(f"record {self.record_id!r}: rainfall amount is negative")
        object.__setattr__(self, "amount", amount)
        if not self.record_id:
            raise ValueError("record_id (source identifier) must be non-empty")
        if not self.station_id:
            raise ValueError("station_id must be non-empty")

    @property
    def start_coord(self) -> Fraction:
        return date_coord(self.calendar, self.start)

    @property
    def end_coord(self) -> Fraction:
        return date_coord(self.calendar, self.end)

    @property
    def duration_days(self) -> Fraction:
        return self.end_coord - self.start_coord

    def month_labels(self) -> set[tuple[int, int]]:
        """Month labels (in the record's native calendar) its interval spans."""
        from .calendars import split_at_month_boundaries

        return {
            (year, month)
            for year, month, _a, _b in split_at_month_boundaries(
                self.calendar, self.start_coord, self.end_coord
            )
        }


@dataclass(frozen=True)
class QueryWindow:
    """A noleap half-open query window ``[start, end)``."""

    start: Date
    end: Date
    calendar: str = CAL_NOLEAP

    def __post_init__(self) -> None:
        cal = normalize_calendar(self.calendar)
        object.__setattr__(self, "calendar", cal)
        self.start.validate_day(cal)
        self.end.validate_day(cal)
        if self.end_coord <= self.start_coord:
            raise ValueError("query window must satisfy start < end")

    @property
    def start_coord(self) -> Fraction:
        return date_coord(self.calendar, self.start)

    @property
    def end_coord(self) -> Fraction:
        return date_coord(self.calendar, self.end)

    @property
    def length_days(self) -> Fraction:
        return self.end_coord - self.start_coord

    def month_labels(self) -> list[tuple[int, int]]:
        return window_month_labels(self.start_coord, self.end_coord, self.calendar)


@dataclass(frozen=True)
class Roster:
    """Station priority roster; earlier station ids win overlaps."""

    station_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.station_ids:
            raise ValueError("roster must list at least one station")
        if len(set(self.station_ids)) != len(self.station_ids):
            raise ValueError("roster station ids must be unique")

    def rank(self, station_id: str) -> int:
        try:
            return self.station_ids.index(station_id)
        except ValueError as exc:
            raise KeyError(
                f"station {station_id!r} is not on the priority roster {self.station_ids}"
            ) from exc

    def __contains__(self, station_id: object) -> bool:
        return station_id in self.station_ids


class RecordSource(Protocol):
    """Something that can yield the source records relevant to a window."""

    version_scope: str

    def records_for_window(self, window: QueryWindow) -> Sequence[SourceRecord]:
        ...


@dataclass(frozen=True)
class StaticTable:
    """An explicitly given original table (the signed base edition)."""

    records: tuple[SourceRecord, ...] = ()
    version_scope: str = "static-table"

    def records_for_window(self, window: QueryWindow) -> tuple[SourceRecord, ...]:
        labels = set(window.month_labels())
        return tuple(
            rec for rec in self.records if rec.month_labels() & labels
        )

    def validate_station_intervals(self) -> None:
        """Assert the same-station non-overlap invariant for this table."""
        by_station: dict[str, list[SourceRecord]] = {}
        for rec in self.records:
            by_station.setdefault(rec.station_id, []).append(rec)
        for station, recs in by_station.items():
            ordered = sorted(recs, key=lambda r: (r.start_coord, r.record_id))
            for prev, cur in zip(ordered, ordered[1:]):
                if cur.start_coord < prev.end_coord:
                    raise ValueError(
                        f"station {station!r}: intervals overlap in one edition: "
                        f"{prev.record_id} [{prev.start}, {prev.end}) vs "
                        f"{cur.record_id} [{cur.start}, {cur.end})"
                    )


@dataclass(frozen=True)
class Correction:
    """A late correction belonging to a new edition, never mutating the base.

    * ``op="replace"``: ``record.record_id`` overwrites the base row with the
      same source id (e.g. the measured 12 row corrected to a missing flag).
    * ``op="insert"``: a brand-new small segment is added under its own id.
    """

    op: str
    record: SourceRecord

    def __post_init__(self) -> None:
        if self.op not in ("insert", "replace"):
            raise ValueError(f"correction op must be 'insert' or 'replace', got {self.op!r}")


@dataclass(frozen=True)
class Version:
    """An immutable accounting edition: base source plus corrections."""

    version_id: str
    base: RecordSource
    corrections: tuple[Correction, ...] = field(default_factory=tuple)

    def with_corrections(
        self, corrections: Sequence[Correction], version_id: str
    ) -> "Version":
        """Return a NEW edition with ``corrections`` applied on top of this one."""
        return Version(
            version_id=version_id,
            base=self.base,
            corrections=tuple(self.corrections) + tuple(corrections),
        )

    def records_for_window(self, window: QueryWindow) -> tuple[SourceRecord, ...]:
        """Materialise exactly the rows the engine may need for ``window``.

        Base rows come from the lazy source (repeat catalog or static table);
        replace-corrections remove the same-id base row; correction rows whose
        native month labels touch the window are added.  The result is the
        small, window-scoped original-record set used for both aggregation and
        drill-down.
        """
        base_records = tuple(self.base.records_for_window(window))
        replace_ids = {
            corr.record.record_id
            for corr in self.corrections
            if corr.op == "replace"
        }
        merged = [rec for rec in base_records if rec.record_id not in replace_ids]
        labels = set(window.month_labels())
        for corr in self.corrections:
            rec = corr.record
            if rec.month_labels() & labels:
                merged.append(rec)
        return tuple(merged)

    def correction_ids(self) -> tuple[str, ...]:
        return tuple(c.record.record_id for c in self.corrections)
