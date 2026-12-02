"""Exact window settlement engine.

Pipeline for a :class:`~rain_ledger.model.QueryWindow` and a
:class:`~rain_ledger.model.Version`:

1. Materialise the window-scoped original records (lazy repeat expansion
   happens here, only for the queried months).
2. Split every measured native segment at its own calendar month boundaries,
   map each month-piece onto the noleap canonical axis with the month ratio,
   and clip it to the query window.  A piece carries the exact rainfall
   density per *target* day, derived from the segment's uniform source-calendar
   rate divided by the month stretch factor.
3. Sweep all mapped endpoints to form atomic cells.  Each cell is assigned to
   the highest-priority roster station whose measured piece covers it; cells
   with no measured coverage are retained as gaps.
4. Accumulate exact totals, target-axis coverage, per-station accounts and
   per-record used components.  Losing overlaps are kept as audit traces so a
   short-window drill-down can show every original record that was used (and
   which records were fully shadowed by the priority station).
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Sequence

from .calendars import (
    CAL_NOLEAP,
    format_coord,
    month_scale,
    month_start_coord,
    split_at_month_boundaries,
)
from .model import Roster, SourceRecord, Version, QueryWindow


@dataclass(frozen=True)
class Candidate:
    """One clipped, month-homogeneous mapped piece on the noleap axis."""

    record: SourceRecord
    year: int
    month: int
    left: Fraction
    right: Fraction
    stretch: Fraction  # target days per native source day inside this month
    density: Fraction  # rainfall amount per target day
    source_piece_duration: Fraction


@dataclass(frozen=True)
class UsedSpan:
    """A target-axis interval actually charged to one original record."""

    left: Fraction
    right: Fraction
    amount: Fraction
    source_duration: Fraction

    @property
    def target_days(self) -> Fraction:
        return self.right - self.left


@dataclass(frozen=True)
class MonthComponent:
    """Amount charged to one native-calendar month piece of a record."""

    year: int
    month: int
    amount: Fraction
    source_duration: Fraction
    left: Fraction
    right: Fraction


@dataclass(frozen=True)
class UsageLine:
    """The component contributed by one original record in the window."""

    record_id: str
    station_id: str
    calendar: str
    version_id: str
    source_amount: Fraction
    source_duration: Fraction
    amount: Fraction
    used_source_duration: Fraction
    spans: tuple[UsedSpan, ...]
    month_parts: tuple[MonthComponent, ...] = ()

    @property
    def used_fraction(self) -> Fraction:
        if self.source_duration == 0:
            return Fraction(0)
        return self.used_source_duration / self.source_duration

    @property
    def coverage_days(self) -> Fraction:
        return sum((span.target_days for span in self.spans), Fraction(0))


@dataclass(frozen=True)
class StationAccount:
    station_id: str
    priority: int
    amount: Fraction
    coverage_days: Fraction
    used_record_ids: tuple[str, ...]


@dataclass(frozen=True)
class ShadowedSpan:
    """A mapped piece portion that lost an overlap to a priority record."""

    record_id: str
    station_id: str
    left: Fraction
    right: Fraction
    winner_record_id: str
    winner_station_id: str


@dataclass(frozen=True)
class GapSpan:
    left: Fraction
    right: Fraction

    @property
    def days(self) -> Fraction:
        return self.right - self.left


@dataclass(frozen=True)
class SettlementReport:
    version_id: str
    window: QueryWindow
    roster: Roster
    total_amount: Fraction
    coverage_days: Fraction
    window_days: Fraction
    gap_days: Fraction
    stations: tuple[StationAccount, ...]
    usage: tuple[UsageLine, ...]
    shadowed: tuple[ShadowedSpan, ...]
    gaps: tuple[GapSpan, ...]
    missing_records: tuple[str, ...]
    records_materialized: int
    candidates_considered: int

    def station(self, station_id: str) -> StationAccount:
        for acc in self.stations:
            if acc.station_id == station_id:
                return acc
        raise KeyError(station_id)

    def usage_for(self, record_id: str) -> UsageLine | None:
        for line in self.usage:
            if line.record_id == record_id:
                return line
        return None

    def as_dict(self) -> dict[str, Any]:
        def frac(value: Fraction) -> dict[str, str]:
            return {"exact": str(value), "decimal": f"{float(value):.12f}".rstrip("0").rstrip(".")}

        return {
            "version_id": self.version_id,
            "window": {
                "start": str(self.window.start),
                "end": str(self.window.end),
                "calendar": self.window.calendar,
                "days": str(self.window_days),
            },
            "total_amount": frac(self.total_amount),
            "coverage_days": frac(self.coverage_days),
            "gap_days": frac(self.gap_days),
            "window_days": frac(self.window_days),
            "stations": [
                {
                    "station_id": acc.station_id,
                    "priority": acc.priority,
                    "amount": frac(acc.amount),
                    "coverage_days": frac(acc.coverage_days),
                    "used_record_ids": list(acc.used_record_ids),
                }
                for acc in self.stations
            ],
            "usage": [
                {
                    "record_id": line.record_id,
                    "station_id": line.station_id,
                    "calendar": line.calendar,
                    "source_amount": str(line.source_amount),
                    "source_duration_days": str(line.source_duration),
                    "amount": frac(line.amount),
                    "used_source_duration_days": str(line.used_source_duration),
                    "used_fraction": str(line.used_fraction),
                    "coverage_days": str(line.coverage_days),
                    "spans": [
                        {
                            "left": str(span.left),
                            "right": str(span.right),
                            "target_interval": (
                                f"{format_coord(CAL_NOLEAP, span.left)} -> "
                                f"{format_coord(CAL_NOLEAP, span.right)}"
                            ),
                            "target_days": str(span.target_days),
                            "amount": str(span.amount),
                            "source_duration_days": str(span.source_duration),
                        }
                        for span in line.spans
                    ],
                    "month_parts": [
                        {
                            "year": part.year,
                            "month": part.month,
                            "amount": str(part.amount),
                            "source_duration_days": str(part.source_duration),
                            "target_interval": (
                                f"{format_coord(CAL_NOLEAP, part.left)} -> "
                                f"{format_coord(CAL_NOLEAP, part.right)}"
                            ),
                        }
                        for part in line.month_parts
                    ],
                }
                for line in self.usage
            ],
            "shadowed": [
                {
                    "record_id": s.record_id,
                    "station_id": s.station_id,
                    "interval": (
                        f"{format_coord(CAL_NOLEAP, s.left)} -> "
                        f"{format_coord(CAL_NOLEAP, s.right)}"
                    ),
                    "days": str(s.right - s.left),
                    "winner_record_id": s.winner_record_id,
                    "winner_station_id": s.winner_station_id,
                }
                for s in self.shadowed
            ],
            "gaps": [
                {
                    "interval": f"{format_coord(CAL_NOLEAP, g.left)} -> {format_coord(CAL_NOLEAP, g.right)}",
                    "days": str(g.days),
                }
                for g in self.gaps
            ],
            "missing_records": list(self.missing_records),
            "records_materialized": self.records_materialized,
            "candidates_considered": self.candidates_considered,
        }


def build_candidates(
    records: Sequence[SourceRecord], window: QueryWindow
) -> tuple[list[Candidate], list[str]]:
    """Map and clip every measured record; return candidates and missing ids."""
    q0, q1 = window.start_coord, window.end_coord
    candidates: list[Candidate] = []
    missing: list[str] = []
    for rec in records:
        if not rec.measured:
            missing.append(rec.record_id)
            continue
        total_source_duration = rec.duration_days
        for year, month, a, b in split_at_month_boundaries(
            rec.calendar, rec.start_coord, rec.end_coord
        ):
            stretch = month_scale(rec.calendar, CAL_NOLEAP, year, month)
            src_month_begin = month_start_coord(rec.calendar, year, month)
            dst_month_begin = month_start_coord(CAL_NOLEAP, year, month)
            ta = dst_month_begin + (a - src_month_begin) * stretch
            tb = dst_month_begin + (b - src_month_begin) * stretch
            left = max(ta, q0)
            right = min(tb, q1)
            if left >= right:
                continue
            source_piece_duration = b - a
            # Uniform rate in the record's native calendar: amount/source-day.
            # On the target axis the piece is stretched by ``stretch`` target
            # days per source day, so target density is rate / stretch.
            density = rec.amount / total_source_duration / stretch
            candidates.append(
                Candidate(
                    record=rec,
                    year=year,
                    month=month,
                    left=left,
                    right=right,
                    stretch=stretch,
                    density=density,
                    source_piece_duration=source_piece_duration,
                )
            )
    return candidates, missing


def _merge_spans(spans: list[UsedSpan]) -> tuple[UsedSpan, ...]:
    spans = sorted(spans, key=lambda s: (s.left, s.right))
    merged: list[UsedSpan] = []
    for span in spans:
        if merged and span.left == merged[-1].right:
            prev = merged[-1]
            merged[-1] = UsedSpan(
                left=prev.left,
                right=span.right,
                amount=prev.amount + span.amount,
                source_duration=prev.source_duration + span.source_duration,
            )
        else:
            merged.append(span)
    return tuple(merged)


def settle(
    window: QueryWindow, version: Version, roster: Roster
) -> SettlementReport:
    """Run the exact priority settlement for one window and one edition."""
    records = version.records_for_window(window)
    candidates, missing = build_candidates(records, window)
    q0, q1 = window.start_coord, window.end_coord

    # Touch roster early so an unknown station fails with a clear error.
    for cand in candidates:
        roster.rank(cand.record.station_id)

    endpoints = sorted(
        {q0, q1, *(c.left for c in candidates), *(c.right for c in candidates)}
    )

    total_amount = Fraction(0)
    coverage_days = Fraction(0)
    station_amount: dict[str, Fraction] = {sid: Fraction(0) for sid in roster.station_ids}
    station_coverage: dict[str, Fraction] = {sid: Fraction(0) for sid in roster.station_ids}
    station_used: dict[str, list[str]] = {sid: [] for sid in roster.station_ids}
    usage_cells: dict[str, list[UsedSpan]] = {}
    usage_source_duration: dict[str, Fraction] = {}
    # key: (record_id, year, month) -> [amount, source_duration, left, right]
    month_part_acc: dict[tuple[str, int, int], list[Any]] = {}
    shadow_pieces: list[ShadowedSpan] = []
    gap_cells: list[GapSpan] = []

    for index in range(len(endpoints) - 1):
        left = endpoints[index]
        right = endpoints[index + 1]
        if right <= left:
            continue
        width = right - left
        covering = [
            cand
            for cand in candidates
            if cand.left <= left and right <= cand.right
        ]
        if not covering:
            gap_cells.append(GapSpan(left, right))
            continue

        winner = min(
            covering,
            key=lambda c: (
                roster.rank(c.record.station_id),
                c.record.record_id,
                c.year,
                c.month,
            ),
        )
        winner_id = winner.record.record_id
        winner_station = winner.record.station_id
        cell_amount = winner.density * width
        cell_source_duration = width / winner.stretch

        total_amount += cell_amount
        coverage_days += width
        station_amount[winner_station] += cell_amount
        station_coverage[winner_station] += width
        if winner_id not in station_used[winner_station]:
            station_used[winner_station].append(winner_id)
        usage_cells.setdefault(winner_id, []).append(
            UsedSpan(left, right, cell_amount, cell_source_duration)
        )
        usage_source_duration[winner_id] = (
            usage_source_duration.get(winner_id, Fraction(0)) + cell_source_duration
        )
        part_key = (winner_id, winner.year, winner.month)
        part = month_part_acc.get(part_key)
        if part is None:
            month_part_acc[part_key] = [
                cell_amount, cell_source_duration, left, right
            ]
        else:
            part[0] += cell_amount
            part[1] += cell_source_duration
            part[2] = min(part[2], left)
            part[3] = max(part[3], right)

        for loser in covering:
            if loser is winner:
                continue
            shadow_pieces.append(
                ShadowedSpan(
                    record_id=loser.record.record_id,
                    station_id=loser.record.station_id,
                    left=left,
                    right=right,
                    winner_record_id=winner_id,
                    winner_station_id=winner_station,
                )
            )

    gaps = _merge_gaps(gap_cells)
    shadowed = _merge_shadowed(shadow_pieces)

    usage_lines: list[UsageLine] = []
    record_by_id: dict[str, SourceRecord] = {rec.record_id: rec for rec in records}
    for record_id, spans in usage_cells.items():
        record = record_by_id[record_id]
        merged_spans = _merge_spans(spans)
        month_parts = tuple(
            MonthComponent(
                year=year,
                month=month,
                amount=acc[0],
                source_duration=acc[1],
                left=acc[2],
                right=acc[3],
            )
            for (rid, year, month), acc in sorted(month_part_acc.items())
            if rid == record_id
        )
        usage_lines.append(
            UsageLine(
                record_id=record_id,
                station_id=record.station_id,
                calendar=record.calendar,
                version_id=version.version_id,
                source_amount=record.amount,
                source_duration=record.duration_days,
                amount=sum((s.amount for s in merged_spans), Fraction(0)),
                used_source_duration=usage_source_duration[record_id],
                spans=merged_spans,
                month_parts=month_parts,
            )
        )
    usage_lines.sort(key=lambda line: (roster.rank(line.station_id), line.record_id))

    stations = tuple(
        StationAccount(
            station_id=sid,
            priority=roster.rank(sid),
            amount=station_amount[sid],
            coverage_days=station_coverage[sid],
            used_record_ids=tuple(station_used[sid]),
        )
        for sid in roster.station_ids
    )

    return SettlementReport(
        version_id=version.version_id,
        window=window,
        roster=roster,
        total_amount=total_amount,
        coverage_days=coverage_days,
        window_days=q1 - q0,
        gap_days=sum((g.days for g in gaps), Fraction(0)),
        stations=stations,
        usage=tuple(usage_lines),
        shadowed=shadowed,
        gaps=gaps,
        missing_records=tuple(missing),
        records_materialized=len(records),
        candidates_considered=len(candidates),
    )


def _merge_gaps(cells: list[GapSpan]) -> tuple[GapSpan, ...]:
    cells = sorted(cells, key=lambda g: (g.left, g.right))
    merged: list[GapSpan] = []
    for cell in cells:
        if merged and cell.left == merged[-1].right:
            merged[-1] = GapSpan(merged[-1].left, cell.right)
        else:
            merged.append(cell)
    return tuple(merged)


def _merge_shadowed(pieces: list[ShadowedSpan]) -> tuple[ShadowedSpan, ...]:
    pieces = sorted(
        pieces, key=lambda s: (s.record_id, s.winner_record_id, s.left, s.right)
    )
    merged: list[ShadowedSpan] = []
    for piece in pieces:
        if (
            merged
            and piece.record_id == merged[-1].record_id
            and piece.winner_record_id == merged[-1].winner_record_id
            and piece.left == merged[-1].right
        ):
            prev = merged[-1]
            merged[-1] = ShadowedSpan(
                record_id=prev.record_id,
                station_id=prev.station_id,
                left=prev.left,
                right=piece.right,
                winner_record_id=prev.winner_record_id,
                winner_station_id=prev.winner_station_id,
            )
        else:
            merged.append(piece)
    return tuple(merged)
