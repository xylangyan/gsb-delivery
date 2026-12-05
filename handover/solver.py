"""
Solver for the RES handover reconstruction.

Legal completions are enumerated from the mirror-sheet catalog.  Every
candidate volume is rendered in full and parsed back with standard resfo;
periods are delimited by the actual occurrences of SEQNUM, ACTNUM gives
the activity of each cell in position order, and the PRESSURE array fills
values in active-cell order only.  A cell is confirmed exactly when every
legal completion agrees on its state.  When no legal completion remains,
the conflicting supply sheets and receipts are reported.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from itertools import combinations
from typing import Optional, Union

import numpy as np

import resfo
from resfo.types import ArrayValue, MessType

from .model import (
    BlockRef,
    Hole,
    MirrorSheet,
    Receipt,
    VolumeTemplate,
    block_markers_ok,
)


@dataclass(frozen=True)
class CellState:
    """One cell in one period: activity, and its reading if it is active."""

    active: bool
    value: Optional[float]


class InconsistentPeriodError(Exception):
    """The completed period violates the active-cell/reading correspondence."""


def parse_periods(volume: bytes) -> list[list[tuple[str, ArrayValue]]]:
    """Group the records of a volume into periods by SEQNUM occurrences."""
    entries = resfo.read(io.BytesIO(volume), resfo.Format.UNFORMATTED)
    periods: list[list[tuple[str, ArrayValue]]] = []
    current: Optional[list[tuple[str, ArrayValue]]] = None
    for keyword, array in entries:
        if keyword.strip() == "SEQNUM" or current is None:
            current = []
            periods.append(current)
        current.append((keyword, array))
    return periods


def period_cell_states(
    records: list[tuple[str, ArrayValue]],
) -> Optional[tuple[CellState, ...]]:
    """
    Derive the cell states of one period from its ACTNUM and PRESSURE
    arrays.  Returns None for periods without cell data.  Inactive cells
    carry no reading; the number of readings must equal the number of
    active cells exactly.
    """
    actnum: Optional[np.ndarray] = None
    pressure: Optional[np.ndarray] = None
    for keyword, array in records:
        name = keyword.strip()
        if isinstance(array, MessType):
            continue
        if name == "ACTNUM":
            actnum = np.asarray(array, dtype=bool)
        elif name == "PRESSURE":
            pressure = np.asarray(array)
    if actnum is None and pressure is None:
        return None
    if actnum is None or pressure is None:
        raise InconsistentPeriodError("ACTNUM and PRESSURE must come in pairs")
    states = []
    rank = 0
    for active in actnum:
        if active:
            if rank >= len(pressure):
                raise InconsistentPeriodError(
                    "more active cells than pressure readings"
                )
            states.append(CellState(True, float(pressure[rank])))
            rank += 1
        else:
            states.append(CellState(False, None))
    if rank != len(pressure):
        raise InconsistentPeriodError("pressure readings without an active cell")
    return tuple(states)


def sheet_is_valid(
    template: VolumeTemplate, holes: dict[BlockRef, Hole], sheet: MirrorSheet
) -> bool:
    """
    A sheet is admissible when every candidate block fits its declared
    target: holes require matching size and markers, substitutions of
    factual blocks require byte-identical material.
    """
    for candidate in sheet.blocks:
        target = template.block_at(candidate.target)
        if isinstance(target, Hole):
            if len(candidate.data) != target.size:
                return False
            if not block_markers_ok(candidate.data):
                return False
        elif candidate.data != target:
            return False
    return True


@dataclass(frozen=True)
class Completion:
    """One legal completion of the volume, with provenance."""

    sheets: frozenset
    assignment: dict
    provenance: dict
    volume: bytes
    periods: tuple


@dataclass(frozen=True)
class CompletionViolation:
    """Why one sheet combination is not a legal completion."""

    sheets: frozenset
    receipt: Optional[Receipt]
    reason: str


def enumerate_completions(
    template: VolumeTemplate,
    holes: dict[BlockRef, Hole],
    sheets: list[MirrorSheet],
) -> list[tuple[frozenset, dict, dict]]:
    """
    All sheet combinations that cover every hole exactly once.  Sheets are
    selected as a whole: one id is one set of material across all periods.
    Substitution sheets (targeting factual blocks) may join freely since
    they were validated byte-identical.
    """
    combinations_out = []
    for size in range(len(sheets) + 1):
        for combo in combinations(sheets, size):
            coverage: dict[BlockRef, bytes] = {}
            provenance: dict[BlockRef, str] = {}
            overlaps = False
            for sheet in combo:
                for candidate in sheet.blocks:
                    ref = candidate.target
                    if ref in provenance and coverage.get(ref) != candidate.data:
                        overlaps = True
                        break
                    coverage[ref] = candidate.data
                    provenance[ref] = sheet.sheet_id
                if overlaps:
                    break
            if overlaps:
                continue
            if set(holes) <= set(coverage):
                assignment = {ref: coverage[ref] for ref in holes}
                sheet_ids = frozenset(sheet.sheet_id for sheet in combo)
                combinations_out.append((sheet_ids, assignment, provenance))
    return combinations_out


def receipt_holds(receipt: Receipt, periods: tuple) -> bool:
    try:
        states = periods[receipt.period]
        if states is None:
            return False
        state = states[receipt.cell]
    except IndexError:
        return False
    if receipt.field == "active":
        return state.active == bool(receipt.value)
    if receipt.field == "value":
        return bool(state.active) and state.value == float(receipt.value)
    raise ValueError(f"unknown receipt field {receipt.field!r}")


@dataclass(frozen=True)
class ConflictReport:
    """Delivered when no legal completion remains: the conflicting
    original supply sheets and the receipts that exclude them."""

    sheets: tuple
    receipts: tuple
    violations: tuple


@dataclass
class SolveResult:
    template: VolumeTemplate
    legal: tuple
    violations: tuple
    uncovered_holes: tuple
    receipts: tuple

    @property
    def solvable(self) -> bool:
        return bool(self.legal)

    @property
    def conflict(self) -> Optional[ConflictReport]:
        if self.legal or self.uncovered_holes:
            return None
        sheets = tuple(
            sorted({sid for violation in self.violations for sid in violation.sheets})
        )
        return ConflictReport(sheets, self.receipts, self.violations)

    def cell_options(self) -> dict:
        options: dict = {}
        for completion in self.legal:
            for period, states in enumerate(completion.periods):
                if states is None:
                    continue
                for cell, state in enumerate(states):
                    options.setdefault((period, cell), set()).add(state)
        return options

    def confirmed(self) -> dict:
        return {
            key: next(iter(states))
            for key, states in self.cell_options().items()
            if len(states) == 1
        }

    def pending_cells(self) -> list:
        return sorted(
            key for key, states in self.cell_options().items() if len(states) > 1
        )

    def distinct_legal(self) -> list:
        """One representative completion per distinct rendered volume."""
        seen: dict = {}
        for completion in self.legal:
            seen.setdefault(completion.volume, completion)
        return list(seen.values())


def solve(
    template: VolumeTemplate,
    sheets: Union[list, tuple],
    receipts: Union[list, tuple] = (),
) -> SolveResult:
    holes = template.holes()
    valid_sheets = [
        sheet for sheet in sheets if sheet_is_valid(template, holes, sheet)
    ]
    covered = {
        candidate.target for sheet in valid_sheets for candidate in sheet.blocks
    }
    uncovered = tuple(ref for ref in holes if ref not in covered)
    legal = []
    violations = []
    for sheet_ids, assignment, provenance in enumerate_completions(
        template, holes, valid_sheets
    ):
        volume = template.render(assignment)
        try:
            periods = tuple(
                period_cell_states(records) for records in parse_periods(volume)
            )
        except (InconsistentPeriodError, resfo.ResfoParsingError) as error:
            violations.append(CompletionViolation(sheet_ids, None, str(error)))
            continue
        contradicted = next(
            (r for r in receipts if not receipt_holds(r, periods)), None
        )
        if contradicted is not None:
            violations.append(
                CompletionViolation(sheet_ids, contradicted, "receipt contradicted")
            )
            continue
        legal.append(Completion(sheet_ids, assignment, provenance, volume, periods))
    return SolveResult(
        template,
        tuple(legal),
        tuple(violations),
        uncovered,
        tuple(receipts),
    )


@dataclass(frozen=True)
class CellInterval:
    """A run of cells [start, end) sharing one verdict (None = pending)."""

    start: int
    end: int
    state: Optional[CellState]


@dataclass(frozen=True)
class PeriodVerdict:
    intervals: tuple


def record_periods(template: VolumeTemplate) -> dict:
    """Map each record index to its period, split at SEQNUM records."""
    mapping = {}
    period = -1
    for index, spec in enumerate(template.records):
        if spec.keyword.strip() == "SEQNUM":
            period += 1
        mapping[index] = max(period, 0)
    return mapping


class Warehouse:
    """
    Incremental store of per-period verdicts.  Warehousing a new receipt
    re-judges only the periods implicated by the new evidence through the
    implicated blocks and their common sources (shared sheet ids); the
    cell intervals of independent periods are retained as they are.
    """

    def __init__(
        self,
        template: VolumeTemplate,
        sheets: Union[list, tuple],
        receipts: Union[list, tuple] = (),
    ) -> None:
        self.template = template
        self.sheets = tuple(sheets)
        self.receipts = list(receipts)
        self._period_of_record = record_periods(template)
        self.result = solve(template, self.sheets, self.receipts)
        self.verdicts: dict = {}
        periods = set(self._period_of_record.values())
        for period in periods:
            self.verdicts[period] = self._judge(period)
        self.last_recomputed = set(periods)

    def _judge(self, period: int) -> PeriodVerdict:
        options = self.result.cell_options()
        intervals: list = []
        for (p, cell), states in sorted(options.items()):
            if p != period:
                continue
            state = next(iter(states)) if len(states) == 1 else None
            if intervals and intervals[-1].state == state and intervals[-1].end == cell:
                intervals[-1] = CellInterval(intervals[-1].start, cell + 1, state)
            else:
                intervals.append(CellInterval(cell, cell + 1, state))
        return PeriodVerdict(tuple(intervals))

    def _implicated_periods(self, period: int) -> set:
        implicated = {period}
        sheet_ids: set = set()
        while True:
            new_sheets = {
                sheet.sheet_id
                for sheet in self.sheets
                for candidate in sheet.blocks
                if self._period_of_record[candidate.target.record] in implicated
            } - sheet_ids
            if not new_sheets:
                return implicated
            sheet_ids |= new_sheets
            implicated |= {
                self._period_of_record[candidate.target.record]
                for sheet in self.sheets
                if sheet.sheet_id in new_sheets
                for candidate in sheet.blocks
            }

    def warehouse_receipt(self, receipt: Receipt) -> SolveResult:
        self.receipts.append(receipt)
        self.result = solve(self.template, self.sheets, self.receipts)
        affected = self._implicated_periods(receipt.period)
        for period in affected:
            self.verdicts[period] = self._judge(period)
        self.last_recomputed = affected
        return self.result


@dataclass(frozen=True)
class LedgerEntry:
    """One record in the source ledger.  The resfo type and element count
    keep message-type empty records (MESS) and ordinary zero-length arrays
    distinguishable even though both carry no payload."""

    record: int
    keyword: str
    type_str: bytes
    length: int
    source: str


def build_ledger(
    template: VolumeTemplate, sheets: Union[list, tuple] = ()
) -> tuple:
    coverage = {}
    for sheet in sheets:
        for candidate in sheet.blocks:
            coverage.setdefault(candidate.target, sheet.sheet_id)
    entries = []
    for index, spec in enumerate(template.records):
        sources = []
        for j, part in enumerate(spec.blocks):
            if isinstance(part, Hole):
                sources.append(coverage.get(BlockRef(index, j), "unresolved"))
        source = "signed-original" if not sources else "+".join(sorted(set(sources)))
        entries.append(
            LedgerEntry(index, spec.keyword, spec.type_str, spec.length, source)
        )
    return tuple(entries)
