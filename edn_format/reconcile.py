# -*- coding: utf-8 -*-
"""
Precision-preserving reconciliation of imprecise EDN ``#inst`` inbound slips
against signed warehouse counts.

The legacy ``edn_format.loads`` reader turns ``#inst "2024"`` and
``#inst "2024-01"`` into ``datetime.date(2024, 1, 1)`` by filling the missing
month/day with the first day.  That reading is still used for ordinary EDN
values, but this module never treats the filled day as evidence.  Every date
is re-parsed from its original string and interpreted as the whole year,
whole month or single day that the writing precision actually denotes.

The solver works on compressed atomic day-segments (boundaries shared by all
date ranges and filters) instead of generating one variable per item per day.
All count constraints (the signed slips) are enforced over one global
assignment of every physical item (one original document number) to one
concrete day, so the same item can never be assigned different dates for
different totals.

The module is standard-library only; the EDN source loader lives in
:mod:`edn_format.edn_source`.
"""
from __future__ import absolute_import, division, print_function, unicode_literals

import datetime as _dt
import re
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

# The compressed search depth is one branch per item; larger batches need a
# deeper Python stack than the default 1000 frames.
if sys.getrecursionlimit() < 100000:
    sys.setrecursionlimit(100000)

__all__ = [
    "DatePrecision",
    "InvalidPreciseDate",
    "parse_precise_date",
    "PreciseDate",
    "DateSpan",
    "DayDomain",
    "merge_spans",
    "ord_to_date",
    "date_to_ord",
    "MIN_ORD",
    "MAX_ORD",
    "SourceLocation",
    "Receipt",
    "ScopeFilter",
    "Sign",
    "WorkOrder",
    "Admission",
    "Case",
    "DataIssue",
    "AtomicSegment",
    "CompiledModel",
    "compile_model",
    "Solver",
    "ItemAssignment",
    "SignCheck",
    "Witness",
    "ItemLedger",
    "SignLedger",
    "QueryResult",
    "BoundViolation",
    "CoreMember",
    "ConflictReport",
    "ReconciliationReport",
    "reconcile_case",
    "reconcile_edn",
    "reconcile_edn_file",
    "item_possible_segments",
    "work_order_bounds",
    "verify_witness",
    "render_text",
    "report_to_jsonable",
]

# ---------------------------------------------------------------------------
# Precision dates
# ---------------------------------------------------------------------------

_YEAR_RE = re.compile(r"^([0-9]{4})$")
_YEAR_MONTH_RE = re.compile(r"^([0-9]{4})-([0-9]{2})$")
_YEAR_MONTH_DAY_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")

MIN_ORD = _dt.date(1, 1, 1).toordinal()
MAX_ORD = _dt.date(9999, 12, 31).toordinal()
_ALL_MASK_SEGMENTS = None  # set once the segment count is known


class DatePrecision(str, Enum):
    YEAR = "year"
    MONTH = "month"
    DAY = "day"

    @property
    def chinese(self):
        return {"year": "整年", "month": "整月", "day": "单日"}[self.value]


class InvalidPreciseDate(ValueError):
    """Raised when a date string is not one of the three legal Gregorian forms."""


def _gregorian_days_in_month(year, month):
    if month == 2:
        if (year % 4 == 0 and year % 100 != 0) or year % 400 == 0:
            return 29
        return 28
    return [0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month]


def parse_precise_date(raw):
    # type: (str) -> PreciseDate
    """
    Parse exactly one of ``YYYY``, ``YYYY-MM`` or ``YYYY-MM-DD``.

    The year must be four digits in the Gregorian range 1..9999 and every
    component must be a real calendar date (leap years included).  Missing
    components are never defaulted to the first day here; instead the
    returned :class:`PreciseDate` carries the full range denoted by the
    written precision.
    """
    if not isinstance(raw, str):
        raise InvalidPreciseDate("date must be a string, got %r" % (type(raw),))
    text = raw.strip()
    match = _YEAR_MONTH_DAY_RE.match(text)
    if match:
        year, month, day = (int(match.group(i)) for i in (1, 2, 3))
        if year < 1 or year > 9999:
            raise InvalidPreciseDate("year out of Gregorian range: %r" % raw)
        if month < 1 or month > 12:
            raise InvalidPreciseDate("month out of range: %r" % raw)
        last_day = _gregorian_days_in_month(year, month)
        if day < 1 or day > last_day:
            raise InvalidPreciseDate(
                "day %d invalid for %04d-%02d (month has %d days): %r"
                % (day, year, month, last_day, raw)
            )
        start = _dt.date(year, month, day)
        return PreciseDate(
            raw=text,
            precision=DatePrecision.DAY,
            year=year,
            month=month,
            day=day,
            start_ord=start.toordinal(),
            end_ord=start.toordinal(),
        )
    match = _YEAR_MONTH_RE.match(text)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        if year < 1 or year > 9999:
            raise InvalidPreciseDate("year out of Gregorian range: %r" % raw)
        if month < 1 or month > 12:
            raise InvalidPreciseDate("month out of range: %r" % raw)
        start = _dt.date(year, month, 1)
        end = _dt.date(year, month, _gregorian_days_in_month(year, month))
        return PreciseDate(
            raw=text,
            precision=DatePrecision.MONTH,
            year=year,
            month=month,
            day=1,
            start_ord=start.toordinal(),
            end_ord=end.toordinal(),
        )
    match = _YEAR_RE.match(text)
    if match:
        year = int(match.group(1))
        if year < 1 or year > 9999:
            raise InvalidPreciseDate("year out of Gregorian range: %r" % raw)
        start = _dt.date(year, 1, 1)
        end = _dt.date(year, 12, 31)
        return PreciseDate(
            raw=text,
            precision=DatePrecision.YEAR,
            year=year,
            month=1,
            day=1,
            start_ord=start.toordinal(),
            end_ord=end.toordinal(),
        )
    raise InvalidPreciseDate(
        "only YYYY, YYYY-MM or YYYY-MM-DD four-digit Gregorian dates are "
        "accepted: %r" % raw
    )


def ord_to_date(ordinal):
    # type: (int) -> _dt.date
    return _dt.date.fromordinal(ordinal)


def date_to_ord(day):
    # type: (_dt.date) -> int
    return day.toordinal()


@dataclass(frozen=True)
class PreciseDate:
    raw: str
    precision: DatePrecision
    year: int
    month: int
    day: int
    start_ord: int
    end_ord: int

    @property
    def start_date(self):
        return ord_to_date(self.start_ord)

    @property
    def end_date(self):
        return ord_to_date(self.end_ord)

    @property
    def span(self):
        # type: () -> DateSpan
        return DateSpan(self.start_ord, self.end_ord)

    def precision_label(self):
        return "%s（%s）" % (self.raw, self.precision.chinese)

    def iso_range(self):
        return [ord_to_date(self.start_ord).isoformat(),
                ord_to_date(self.end_ord).isoformat()]


@dataclass(frozen=True)
class DateSpan:
    """Inclusive interval of Julian/Gregorian ordinal days."""

    start_ord: int
    end_ord: int

    def __post_init__(self):
        if self.end_ord < self.start_ord:
            raise ValueError("empty date span: %r" % (self,))

    @classmethod
    def from_dates(cls, start, end):
        return cls(start.toordinal(), end.toordinal())

    @property
    def start_date(self):
        return ord_to_date(self.start_ord)

    @property
    def end_date(self):
        return ord_to_date(self.end_ord)

    @property
    def length_days(self):
        return self.end_ord - self.start_ord + 1

    def contains_ord(self, ordinal):
        return self.start_ord <= ordinal <= self.end_ord

    def contains_date(self, day):
        return self.contains_ord(day.toordinal())

    def intersects(self, other):
        return self.start_ord <= other.end_ord and other.start_ord <= self.end_ord

    def intersection(self, other):
        start = max(self.start_ord, other.start_ord)
        end = min(self.end_ord, other.end_ord)
        if start > end:
            return None
        return DateSpan(start, end)

    def iso_pair(self):
        return [ord_to_date(self.start_ord).isoformat(),
                ord_to_date(self.end_ord).isoformat()]

    def describe(self):
        start = self.start_date.isoformat()
        end = self.end_date.isoformat()
        if start == end:
            return start
        return "%s..%s" % (start, end)


def merge_spans(spans):
    # type: (Iterable[DateSpan]) -> Tuple[DateSpan, ...]
    """Merge overlapping or adjacent inclusive spans into sorted disjoint ones."""
    ordered = sorted((s for s in spans if s is not None),
                     key=lambda s: (s.start_ord, s.end_ord))
    merged = []  # type: List[DateSpan]
    for span in ordered:
        if not merged:
            merged.append(span)
            continue
        last = merged[-1]
        if span.start_ord <= last.end_ord + 1:
            if span.end_ord > last.end_ord:
                merged[-1] = DateSpan(last.start_ord, span.end_ord)
        else:
            merged.append(span)
    return tuple(merged)


@dataclass(frozen=True)
class DayDomain:
    """A possibly disconnected set of days, normalised to merged spans."""

    spans: Tuple[DateSpan, ...] = ()

    @classmethod
    def empty(cls):
        return cls(())

    @classmethod
    def all_days(cls):
        return cls((DateSpan(MIN_ORD, MAX_ORD),))

    @classmethod
    def of_span(cls, span):
        if span is None:
            return cls.empty()
        return cls((span,))

    @classmethod
    def of_spans(cls, spans):
        return cls(merge_spans(spans))

    @property
    def is_empty(self):
        return not self.spans

    @property
    def total_days(self):
        return sum(span.length_days for span in self.spans)

    def contains_ord(self, ordinal):
        return any(span.contains_ord(ordinal) for span in self.spans)

    def contains_date(self, day):
        return self.contains_ord(day.toordinal())

    def intersect(self, other):
        pieces = []  # type: List[DateSpan]
        for left in self.spans:
            for right in other.spans:
                hit = left.intersection(right)
                if hit is not None:
                    pieces.append(hit)
        return DayDomain(merge_spans(pieces))

    def union(self, other):
        return DayDomain(merge_spans(list(self.spans) + list(other.spans)))

    def boundary_cuts(self):
        """Half-open boundary ordinals (span start and one past span end)."""
        cuts = set()
        for span in self.spans:
            cuts.add(span.start_ord)
            cuts.add(span.end_ord + 1)
        return sorted(cuts)

    def describe(self):
        if not self.spans:
            return "<空集>"
        return " / ".join(span.describe() for span in self.spans)

    def iso_segments(self):
        return [span.iso_pair() for span in self.spans]


# ---------------------------------------------------------------------------
# Source locations and domain objects
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SourceLocation:
    file: Optional[str]
    line: int
    column: int
    offset: int

    def ref(self):
        name = self.file if self.file else "<edn>"
        return "%s:%d:%d" % (name, self.line, self.column)

    def to_dict(self):
        return {"file": self.file, "line": self.line,
                "column": self.column, "offset": self.offset, "ref": self.ref()}


@dataclass(frozen=True)
class Receipt:
    """One EDN receipt row (一条收据/原条) with its own source position."""

    receipt_id: str
    source_id: str
    raw_date: str
    precise: PreciseDate
    location: Optional[SourceLocation] = None
    venue: Optional[str] = None
    kind: Optional[str] = None
    source_file: Optional[str] = None

    @property
    def span(self):
        return self.precise.span

    def ref_dict(self):
        return {
            "receipt_id": self.receipt_id,
            "source_id": self.source_id,
            "raw_inst": "#inst %s" % _edn_string(self.raw_date),
            "raw_date": self.raw_date,
            "precision": self.precise.precision.value,
            "precision_cn": self.precise.precision.chinese,
            "range": self.precise.iso_range(),
            "kind": self.kind,
            "venue": self.venue,
            "location": self.location.to_dict() if self.location else None,
        }


def _edn_string(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass(frozen=True)
class ScopeFilter:
    """A group selector: original document numbers and/or venues."""

    source_ids: Optional[frozenset] = None
    venues: Optional[frozenset] = None

    def matches(self, source_id, venue):
        if self.source_ids is not None and source_id not in self.source_ids:
            return False
        if self.venues is not None:
            if venue is None or venue not in self.venues:
                return False
        return True

    def is_empty(self):
        return ((self.source_ids is not None and not self.source_ids)
                or (self.venues is not None and not self.venues))

    def describe(self):
        parts = []
        if self.source_ids is not None:
            parts.append("原件组{%s}" % ", ".join(sorted(self.source_ids)))
        if self.venues is not None:
            parts.append("场地组{%s}" % ", ".join(sorted(self.venues)))
        return " + ".join(parts) if parts else "全部原件"

    def to_dict(self):
        return {
            "source_ids": sorted(self.source_ids) if self.source_ids is not None else None,
            "venues": sorted(self.venues) if self.venues is not None else None,
            "description": self.describe(),
        }


@dataclass(frozen=True)
class Sign:
    """A signed physical-count slip (实盘签): circled window, group, total."""

    sign_id: str
    window: DayDomain
    scope: ScopeFilter
    quantity: int
    location: Optional[SourceLocation] = None
    raw_window: Optional[str] = None

    def describe(self):
        return "签 %s：窗口[%s]，%s，签收 %d 件" % (
            self.sign_id, self.window.describe(), self.scope.describe(), self.quantity)


@dataclass(frozen=True)
class WorkOrder:
    """A query work order: day segments plus an original/venue set."""

    work_order_id: str
    segments: DayDomain
    scope: ScopeFilter


@dataclass(frozen=True)
class Admission:
    """Separately supplied inbound calendar windows, venues and original roster."""

    windows: Optional[DayDomain] = None
    venues: Optional[frozenset] = None
    source_ids: Optional[frozenset] = None


@dataclass
class DataIssue:
    code: str
    message: str
    location: Optional[SourceLocation] = None
    raw: Optional[str] = None

    def to_dict(self):
        return {"code": self.code, "message": self.message,
                "raw": self.raw,
                "location": self.location.to_dict() if self.location else None}


@dataclass
class Case:
    name: str = "case"
    receipts: List[Receipt] = field(default_factory=list)
    signs: List[Sign] = field(default_factory=list)
    work_orders: List[WorkOrder] = field(default_factory=list)
    admission: Optional[Admission] = None
    issues: List[DataIssue] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Compressed segment model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AtomicSegment:
    index: int
    start_ord: int
    end_ord: int

    @property
    def span(self):
        return DateSpan(self.start_ord, self.end_ord)

    @property
    def representative_date(self):
        return ord_to_date(self.start_ord)

    def iso_pair(self):
        return self.span.iso_pair()


@dataclass
class ItemView:
    source_id: str
    venue: Optional[str]
    receipts: Tuple[Receipt, ...]
    evidence: DayDomain
    feasible: DayDomain


@dataclass
class CompiledModel:
    case: Case
    item_ids: Tuple[str, ...]
    venues: Dict[str, Optional[str]]
    items: Tuple[ItemView, ...]
    segments: Tuple[AtomicSegment, ...]
    initial_dom: Tuple[int, ...]          # bitmask of segment indices per item
    sign_window_masks: Tuple[int, ...]
    sign_item_indices: Tuple[Tuple[int, ...], ...]
    item_sign_indices: Tuple[Tuple[int, ...], ...]
    sign_by_id: Dict[str, Sign]
    all_mask: int

    def segment_mask(self, domain):
        mask = 0
        for seg in self.segments:
            if domain.contains_ord(seg.start_ord):
                mask |= 1 << seg.index
        return mask

    def item_index(self, source_id):
        return self.item_ids.index(source_id) if source_id in self.item_ids else -1


def _item_venue(receipts):
    for receipt in receipts:
        if receipt.venue:
            return receipt.venue
    return None


def compile_model(case, receipt_override=None, sign_override=None,
                  item_ids=None, venues=None):
    """
    Build the segment-compressed CSP.

    ``receipt_override`` / ``sign_override`` are used by conflict-core
    extraction to drop individual constraints while keeping the item
    universe fixed.
    """
    receipts = list(case.receipts if receipt_override is None else receipt_override)
    signs = list(case.signs if sign_override is None else sign_override)
    admission = case.admission

    if item_ids is None:
        seen = []
        for receipt in receipts:
            if receipt.source_id not in seen:
                seen.append(receipt.source_id)
        item_ids = tuple(seen)
    else:
        item_ids = tuple(item_ids)

    receipts_by_item = {}
    for receipt in receipts:
        receipts_by_item.setdefault(receipt.source_id, []).append(receipt)

    venue_map = dict(venues or {})
    if not venue_map:
        for source_id in item_ids:
            group = receipts_by_item.get(source_id, [])
            venue_map[source_id] = _item_venue(group) if group else None

    # Evidence = conjunction of every receipt for the same original.
    evidence_by_item = {}
    feasible_by_item = {}
    for source_id in item_ids:
        group = receipts_by_item.get(source_id, [])
        if not group:
            evidence = DayDomain.all_days()
        else:
            evidence = DayDomain.of_span(group[0].span)
            for receipt in group[1:]:
                evidence = evidence.intersect(DayDomain.of_span(receipt.span))
        feasible = evidence
        if admission is not None and admission.windows is not None:
            feasible = feasible.intersect(admission.windows)
        if admission is not None and admission.source_ids is not None:
            if source_id not in admission.source_ids:
                feasible = DayDomain.empty()
        if admission is not None and admission.venues is not None:
            venue = venue_map.get(source_id)
            if venue is None or venue not in admission.venues:
                feasible = DayDomain.empty()
        evidence_by_item[source_id] = evidence
        feasible_by_item[source_id] = feasible

    # Collect every boundary that can change membership in any constraint.
    cuts = set()
    for domain in feasible_by_item.values():
        cuts.update(domain.boundary_cuts())
    for sign in signs:
        cuts.update(sign.window.boundary_cuts())
    for order in case.work_orders:
        cuts.update(order.segments.boundary_cuts())
    if admission is not None and admission.windows is not None:
        cuts.update(admission.windows.boundary_cuts())
    if not cuts:
        cuts = {MIN_ORD, MAX_ORD + 1}
    ordered_cuts = sorted(cuts)
    segments = []  # type: List[AtomicSegment]
    for index in range(len(ordered_cuts) - 1):
        start = ordered_cuts[index]
        end = ordered_cuts[index + 1] - 1
        if start <= end:
            segments.append(AtomicSegment(index=len(segments),
                                          start_ord=start, end_ord=end))
    segments = tuple(segments)
    all_mask = (1 << len(segments)) - 1 if segments else 0

    items = []
    initial_dom = []
    for source_id in item_ids:
        evidence = evidence_by_item[source_id]
        feasible = feasible_by_item[source_id]
        group = tuple(receipts_by_item.get(source_id, []))
        items.append(ItemView(source_id=source_id,
                              venue=venue_map.get(source_id),
                              receipts=group,
                              evidence=evidence,
                              feasible=feasible))
        mask = 0
        for seg in segments:
            if feasible.contains_ord(seg.start_ord):
                mask |= 1 << seg.index
        initial_dom.append(mask)

    sign_window_masks = []
    sign_item_indices = []
    item_sign_lists = [[] for _ in item_ids]
    for sign_pos, sign in enumerate(signs):
        mask = 0
        for seg in segments:
            if sign.window.contains_ord(seg.start_ord):
                mask |= 1 << seg.index
        sign_window_masks.append(mask)
        indices = tuple(
            index for index, source_id in enumerate(item_ids)
            if sign.scope.matches(source_id, venue_map.get(source_id))
        )
        sign_item_indices.append(indices)
        for item_index in indices:
            item_sign_lists[item_index].append(sign_pos)
    item_sign_indices = tuple(tuple(positions) for positions in item_sign_lists)

    return CompiledModel(
        case=case,
        item_ids=item_ids,
        venues=venue_map,
        items=tuple(items),
        segments=segments,
        initial_dom=tuple(initial_dom),
        sign_window_masks=tuple(sign_window_masks),
        sign_item_indices=tuple(sign_item_indices),
        item_sign_indices=item_sign_indices,
        sign_by_id={sign.sign_id: sign for sign in signs},
        all_mask=all_mask,
    )


# ---------------------------------------------------------------------------
# Constraint solver: bound-consistency propagation + MRV backtracking
# ---------------------------------------------------------------------------

class _BudgetReached(Exception):
    pass


class Solver:
    def __init__(self, model, node_budget=200000):
        self.model = model
        self.node_budget = node_budget
        self.nodes = 0

    # -- propagation -------------------------------------------------------

    def propagate(self, dom):
        """
        Apply cardinality bound consistency to every signed count.

        ``dom[i]`` is a bitmask of still-possible atomic segments for item i.
        Returns ``(ok, dom, violations)``.
        """
        dom = list(dom)
        violations = []
        changed = True
        while changed:
            changed = False
            for sign_pos, sign in enumerate(self.model.case.signs):
                win_mask = self.model.sign_window_masks[sign_pos]
                scope_indices = self.model.sign_item_indices[sign_pos]
                lo = 0
                hi = 0
                flexible = []  # (item_index, current_mask, possible-in/out)
                for item_index in scope_indices:
                    mask = dom[item_index]
                    if mask == 0:
                        return False, dom, violations
                    in_mask = mask & win_mask
                    out_mask = mask & (self.model.all_mask ^ win_mask)
                    can_in = bool(in_mask)
                    can_out = bool(out_mask)
                    if can_in and not can_out:
                        lo += 1
                        hi += 1
                    elif can_out and not can_in:
                        hi += 0
                    else:
                        hi += 1
                        flexible.append((item_index, win_mask))
                expected = sign.quantity
                if expected < lo or expected > hi:
                    violations.append(BoundViolation(
                        sign_id=sign.sign_id,
                        expected=expected,
                        must_count=lo,
                        can_count=hi,
                        scope_size=len(scope_indices),
                        window_desc=sign.window.describe(),
                        scope_desc=sign.scope.describe(),
                    ))
                    return False, dom, violations
                # q == lower bound: every flexible item must stay OUT of window
                if expected == lo:
                    for item_index, _ in flexible:
                        new_mask = dom[item_index] & ~win_mask
                        if new_mask != dom[item_index]:
                            if new_mask == 0:
                                return False, dom, violations
                            dom[item_index] = new_mask
                            changed = True
                # q == upper bound: every flexible item must go IN window
                elif expected == hi:
                    for item_index, _ in flexible:
                        new_mask = dom[item_index] & win_mask
                        if new_mask != dom[item_index]:
                            if new_mask == 0:
                                return False, dom, violations
                            dom[item_index] = new_mask
                            changed = True
            for mask in dom:
                if mask == 0:
                    return False, dom, violations
        return True, dom, violations

    # -- search ------------------------------------------------------------

    def _next_variable(self, dom):
        best_index = -1
        best_size = None
        best_degree = -1
        item_sign_indices = self.model.item_sign_indices
        for index, mask in enumerate(dom):
            size = mask.bit_count() if hasattr(int, "bit_count") else bin(mask).count("1")
            if size <= 1:
                continue
            degree = len(item_sign_indices[index])
            if (best_size is None or size < best_size
                    or (size == best_size and degree > best_degree)):
                best_index = index
                best_size = size
                best_degree = degree
        return best_index

    @staticmethod
    def _bit_indices(mask):
        indices = []
        cursor = mask
        while cursor:
            low = cursor & -cursor
            indices.append(low.bit_length() - 1)
            cursor -= low
        return indices

    def _search(self, dom, order="asc", limit=100000, stats=None):
        if stats is None:
            stats = {"nodes": 0}
        stats["nodes"] += 1
        if stats["nodes"] > limit:
            raise _BudgetReached()
        ok, dom, _ = self.propagate(dom)
        if not ok:
            return None
        variable = self._next_variable(dom)
        if variable < 0:
            return dom
        mask = dom[variable]
        bits = self._bit_indices(mask)
        if order == "desc":
            bits.reverse()
        for seg_index in bits:
            trial = list(dom)
            trial[variable] = 1 << seg_index
            result = self._search(trial, order=order, limit=limit, stats=stats)
            if result is not None:
                return result
        return None

    def solve_dom(self, order="asc", forced=None, limit=None):
        """Return a singleton-domain solution mask list, or None if unsat/budget."""
        dom = list(self.model.initial_dom)
        if forced:
            for item_index, seg_index in forced.items():
                dom[item_index] = 1 << seg_index
        stats = {"nodes": 0}
        try:
            return self._search(dom, order=order,
                                limit=self.node_budget if limit is None else limit,
                                stats=stats)
        except _BudgetReached:
            return None

    def feasibility_status(self):
        """Return 'sat', 'unsat' or 'budget'."""
        ok, root_dom, _ = self.propagate(self.model.initial_dom)
        if not ok:
            return "unsat", root_dom
        stats = {"nodes": 0}
        try:
            result = self._search(list(root_dom), order="asc",
                                  limit=self.node_budget, stats=stats)
            return ("sat" if result is not None else "unsat"), root_dom
        except _BudgetReached:
            return "budget", root_dom

    def feasible(self):
        status, _ = self.feasibility_status()
        return status == "sat"

    def root_domains(self):
        ok, dom, violations = self.propagate(self.model.initial_dom)
        return ok, dom, violations

    def all_bound_violations(self, dom=None):
        """
        Check every signed count against the given domains (default: initial
        feasible domains) and return all out-of-range violations, without
        stopping at the first one.  Used by conflict reporting.
        """
        if dom is None:
            dom = list(self.model.initial_dom)
        violations = []
        for sign_pos, sign in enumerate(self.model.case.signs):
            win_mask = self.model.sign_window_masks[sign_pos]
            scope_indices = self.model.sign_item_indices[sign_pos]
            lo = 0
            hi = 0
            for item_index in scope_indices:
                mask = dom[item_index]
                in_mask = mask & win_mask
                out_mask = mask & (self.model.all_mask ^ win_mask)
                if in_mask and not out_mask:
                    lo += 1
                    hi += 1
                elif in_mask and out_mask:
                    hi += 1
                # must-out contributes neither
            if sign.quantity < lo or sign.quantity > hi:
                violations.append(BoundViolation(
                    sign_id=sign.sign_id, expected=sign.quantity,
                    must_count=lo, can_count=hi,
                    scope_size=len(scope_indices),
                    window_desc=sign.window.describe(),
                    scope_desc=sign.scope.describe()))
        return violations

    # -- projections and optimization --------------------------------------

    def possible_segments(self, item_index, root_dom=None, per_check_limit=60000):
        """Exact projection of the solution space onto one item's segments."""
        if root_dom is None:
            _, root_dom, _ = self.root_domains()
        viable = []
        for seg_index in self._bit_indices(root_dom[item_index]):
            if self.solve_dom(forced={item_index: seg_index},
                              limit=per_check_limit) is not None:
                viable.append(seg_index)
        spans = [self.model.segments[idx].span for idx in viable]
        return merge_spans(spans), viable

    def projection_for_items(self, item_indices, root_dom,
                             total_node_limit=12000, per_check_limit=4000):
        """
        Batched exact projection under a shared node budget.

        Returns ``(projection, complete)`` where ``projection[i]`` is the
        viable segment-index list and ``complete`` holds item indices whose
        every root value was checked definitively.  Items outside
        ``complete`` keep their propagated root mask (a sound superset).
        """
        projection = {}
        complete = set()
        spent = 0
        for item_index in item_indices:
            root_mask = root_dom[item_index]
            viable = []
            item_complete = True
            for seg_index in self._bit_indices(root_mask):
                if spent >= total_node_limit:
                    item_complete = False
                    break
                stats = {"nodes": 0}
                dom = list(root_dom)
                dom[item_index] = 1 << seg_index
                try:
                    solution = self._search(dom, order="asc",
                                            limit=per_check_limit, stats=stats)
                    status = "sat" if solution is not None else "unsat"
                except _BudgetReached:
                    status = "budget"
                spent += stats["nodes"]
                if status == "sat":
                    viable.append(seg_index)
                elif status == "budget":
                    item_complete = False
                    break
            projection[item_index] = viable if item_complete else \
                self._bit_indices(root_mask)
            if item_complete:
                complete.add(item_index)
        return projection, complete

    def _matching_sign_quantity(self, item_indices, query_mask):
        """Return the sign quantity when a sign mirrors this exact query."""
        item_tuple = tuple(item_indices)
        for sign_pos, sign in enumerate(self.model.case.signs):
            if (self.model.sign_window_masks[sign_pos] == query_mask
                    and self.model.sign_item_indices[sign_pos] == item_tuple):
                return sign.quantity
        return None

    def count_bounds(self, item_indices, query_mask, root_dom=None,
                     opt_node_budget=2500):
        """
        Min/max of ``sum [item chosen segment in query_mask]`` over all global
        witnesses, using branch-and-bound over the compressed CSP.

        Returns ``(lo, hi, exact, lo_dom, hi_dom)``; when the budget is
        exhausted the propagated root bounds are returned with
        ``exact=False`` and ``None`` assignments.
        """
        if root_dom is None:
            ok, root_dom, _ = self.root_domains()
            if not ok:
                return 0, 0, False, None, None
        item_indices = tuple(item_indices)

        mirrored = self._matching_sign_quantity(item_indices, query_mask)
        if mirrored is not None:
            mirrored_dom = self.solve_dom(order="asc")
            if mirrored_dom is not None:
                return mirrored, mirrored, True, mirrored_dom, mirrored_dom

        incumbent = self.solve_dom(order="asc")
        if incumbent is None:
            return 0, 0, False, None, None

        def contribution(dom):
            return sum(1 for i in item_indices if dom[i] & query_mask)

        best_lo = contribution(incumbent)
        best_hi = best_lo
        best_lo_dom = incumbent
        best_hi_dom = incumbent
        budget_hit = False
        nodes = [0]

        def bounds_at(dom):
            lower = 0
            upper = 0
            for i in item_indices:
                mask = dom[i]
                in_query = mask & query_mask
                if not in_query:
                    continue
                out_query = mask & (self.model.all_mask ^ query_mask)
                if out_query:
                    upper += 1
                else:
                    lower += 1
                    upper += 1
            return lower, upper

        def dfs(dom):
            nonlocal best_lo, best_hi, best_lo_dom, best_hi_dom, budget_hit
            nodes[0] += 1
            if nodes[0] > opt_node_budget:
                budget_hit = True
                raise _BudgetReached()
            ok, dom, _ = self.propagate(dom)
            if not ok:
                return
            lower, upper = bounds_at(dom)
            if all(bin(mask).count("1") == 1 for mask in dom):
                value = lower
                if value < best_lo:
                    best_lo = value
                    best_lo_dom = list(dom)
                if value > best_hi:
                    best_hi = value
                    best_hi_dom = list(dom)
                return
            if lower >= best_lo and upper <= best_hi:
                return
            variable = self._next_variable(dom)
            if variable < 0:
                value = lower
                if value < best_lo:
                    best_lo = value
                    best_lo_dom = list(dom)
                if value > best_hi:
                    best_hi = value
                    best_hi_dom = list(dom)
                return
            mask = dom[variable]
            bits = self._bit_indices(mask)
            for seg_index in bits:
                trial = list(dom)
                trial[variable] = 1 << seg_index
                dfs(trial)

        try:
            dfs(list(root_dom))
        except _BudgetReached:
            budget_hit = True

        root_lower, root_upper = bounds_at(root_dom)
        if budget_hit:
            return root_lower, root_upper, False, None, None
        return best_lo, best_hi, True, best_lo_dom, best_hi_dom


# ---------------------------------------------------------------------------
# Witnesses and verification
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ItemAssignment:
    source_id: str
    day: str
    segment: List[str]
    segment_index: int
    supporting_receipts: List[Dict[str, Any]]

    def to_dict(self):
        return {"source_id": self.source_id, "day": self.day,
                "segment": self.segment, "segment_index": self.segment_index,
                "supporting_receipts": self.supporting_receipts}


@dataclass(frozen=True)
class SignCheck:
    sign_id: str
    expected: int
    actual: int
    satisfied: bool
    window: str
    scope: str

    def to_dict(self):
        return {"sign_id": self.sign_id, "expected": self.expected,
                "actual": self.actual, "satisfied": self.satisfied,
                "window": self.window, "scope": self.scope}


@dataclass(frozen=True)
class Witness:
    witness_id: str
    style: str
    assignments: Dict[str, ItemAssignment]
    sign_checks: List[SignCheck]
    sign_counts: Dict[str, int]
    all_satisfied: bool

    def to_dict(self):
        return {
            "witness_id": self.witness_id,
            "style": self.style,
            "all_satisfied": self.all_satisfied,
            "assignments": {sid: a.to_dict() for sid, a in self.assignments.items()},
            "sign_counts": self.sign_counts,
            "sign_checks": [c.to_dict() for c in self.sign_checks],
        }


def build_witness(case, model, dom, witness_id, style, day_choice="start"):
    """
    Build one complete arrangement from singleton segment domains.

    ``day_choice`` picks the concrete day inside each assigned atomic segment:
    ``"start"`` (earliest day, used by the earliest witness) or ``"end"``
    (last day, used by the latest witness).  Segment membership is constant
    inside an atomic segment, so either day recomputes every sign identically
    and stays inside every raw receipt precision range.
    """
    assignments = {}  # type: Dict[str, ItemAssignment]
    sign_counts = {sign.sign_id: 0 for sign in case.signs}
    for item_index, item in enumerate(model.items):
        mask = dom[item_index]
        if bin(mask).count("1") != 1:
            raise ValueError("witness requires singleton domains")
        seg_index = mask.bit_length() - 1
        seg = model.segments[seg_index]
        day = seg.span.end_date if day_choice == "end" else seg.representative_date
        day_ord = day.toordinal()
        supporting = []
        for receipt in item.receipts:
            if receipt.span.contains_ord(day_ord):
                supporting.append(receipt.ref_dict())
        assignments[item.source_id] = ItemAssignment(
            source_id=item.source_id,
            day=day.isoformat(),
            segment=seg.iso_pair(),
            segment_index=seg_index,
            supporting_receipts=supporting,
        )
    checks = []
    for sign_pos, sign in enumerate(case.signs):
        win_mask = model.sign_window_masks[sign_pos]
        actual = 0
        for item_index in model.sign_item_indices[sign_pos]:
            if dom[item_index] & win_mask:
                actual += 1
        sign_counts[sign.sign_id] = actual
        checks.append(SignCheck(
            sign_id=sign.sign_id, expected=sign.quantity, actual=actual,
            satisfied=actual == sign.quantity,
            window=sign.window.describe(), scope=sign.scope.describe()))
    return Witness(
        witness_id=witness_id, style=style, assignments=assignments,
        sign_checks=checks, sign_counts=sign_counts,
        all_satisfied=all(check.satisfied for check in checks),
    )


def verify_witness(case, witness):
    """
    Independently recompute every sign from a witness's concrete days and
    re-check that each chosen day is covered by every raw receipt precision
    range and by the admission windows.  Returns the list of :class:`SignCheck`
    (recomputed from scratch, not from the witness's own counters).
    """
    day_by_item = {}
    for source_id, assignment in witness.assignments.items():
        day_by_item[source_id] = _dt.date.fromisoformat(assignment.day)

    problems = []
    for source_id, day in day_by_item.items():
        receipts = [r for r in case.receipts if r.source_id == source_id]
        for receipt in receipts:
            if not receipt.span.contains_date(day):
                problems.append(
                    "原件 %s 的安排日 %s 超出原条 %s 的可取范围 %s"
                    % (source_id, day.isoformat(), receipt.raw_date,
                       receipt.precise.span.describe()))
        if case.admission is not None and case.admission.windows is not None:
            if not case.admission.windows.contains_date(day):
                problems.append(
                    "原件 %s 的安排日 %s 不在允许入仓窗 %s 内"
                    % (source_id, day.isoformat(),
                       case.admission.windows.describe()))
    venue_by_item = {}
    for receipt in case.receipts:
        if receipt.venue and receipt.source_id not in venue_by_item:
            venue_by_item[receipt.source_id] = receipt.venue

    checks = []
    for sign in case.signs:
        actual = 0
        for source_id, day in day_by_item.items():
            if not sign.scope.matches(source_id, venue_by_item.get(source_id)):
                continue
            if sign.window.contains_date(day):
                actual += 1
        checks.append(SignCheck(
            sign_id=sign.sign_id, expected=sign.quantity, actual=actual,
            satisfied=actual == sign.quantity and not problems,
            window=sign.window.describe(), scope=sign.scope.describe()))
    if problems and all(check.satisfied for check in checks):
        checks = [_with_failed(check) for check in checks]
    return checks, problems


def _with_failed(check):
    return SignCheck(check.sign_id, check.expected, check.actual, False,
                     check.window, check.scope)


# ---------------------------------------------------------------------------
# Ledgers, queries and conflict diagnosis
# ---------------------------------------------------------------------------

@dataclass
class ItemLedger:
    source_id: str
    venue: Optional[str]
    receipt_count: int
    raw_entries: List[Dict[str, Any]]
    evidence_segments: List[List[str]]
    feasible_segments: List[List[str]]
    possible_segments: List[List[str]]
    state: str                      # confirmed-day | pending | conflicted
    confirmed_day: Optional[str]
    possible_day_count: int
    note: str
    projection_exact: bool = True

    def to_dict(self):
        return {
            "source_id": self.source_id,
            "venue": self.venue,
            "receipt_count": self.receipt_count,
            "raw_entries": self.raw_entries,
            "evidence_segments": self.evidence_segments,
            "feasible_segments": self.feasible_segments,
            "possible_segments": self.possible_segments,
            "state": self.state,
            "confirmed_day": self.confirmed_day,
            "possible_day_count": self.possible_day_count,
            "projection_exact": self.projection_exact,
            "note": self.note,
        }


@dataclass
class SignLedger:
    sign_id: str
    window: List[List[str]]
    scope: Dict[str, Any]
    quantity: int
    recomputed: int
    satisfied: bool
    note: str

    def to_dict(self):
        return {
            "sign_id": self.sign_id,
            "window": self.window,
            "scope": self.scope,
            "quantity": self.quantity,
            "recomputed": self.recomputed,
            "satisfied": self.satisfied,
            "note": self.note,
        }


@dataclass
class QueryResult:
    query_id: str
    kind: str                       # item-segments | work-order
    target: str
    segments: List[List[str]]
    scope: Dict[str, Any]
    min_count: Optional[int]
    max_count: Optional[int]
    exact: bool
    possible_segments: Optional[List[List[str]]] = None
    min_assignment: Optional[Dict[str, str]] = None
    max_assignment: Optional[Dict[str, str]] = None
    note: str = ""

    def to_dict(self):
        return {
            "query_id": self.query_id,
            "kind": self.kind,
            "target": self.target,
            "segments": self.segments,
            "scope": self.scope,
            "min_count": self.min_count,
            "max_count": self.max_count,
            "exact": self.exact,
            "possible_segments": self.possible_segments,
            "min_assignment": self.min_assignment,
            "max_assignment": self.max_assignment,
            "note": self.note,
        }


@dataclass(frozen=True)
class BoundViolation:
    sign_id: str
    expected: int
    must_count: int
    can_count: int
    scope_size: int
    window_desc: str
    scope_desc: str

    def to_dict(self):
        return {
            "sign_id": self.sign_id,
            "expected": self.expected,
            "must_count": self.must_count,
            "can_count": self.can_count,
            "scope_size": self.scope_size,
            "window": self.window_desc,
            "scope": self.scope_desc,
            "explanation": (
                "签 %s 圈定窗口 %s、组 %s：按现有原条，组内至少 %d 件必在窗内、"
                "至多 %d 件可能在窗内，而签收总量为 %d，超出可成立范围。"
                % (self.sign_id, self.window_desc, self.scope_desc,
                   self.must_count, self.can_count, self.expected)),
        }


@dataclass(frozen=True)
class CoreMember:
    kind: str                       # receipt | sign
    ref_id: str
    detail: Dict[str, Any]

    def to_dict(self):
        return {"kind": self.kind, "ref_id": self.ref_id, "detail": self.detail}


@dataclass
class ConflictReport:
    explanation_zh: str
    issues: List[DataIssue]
    empty_date_groups: List[Dict[str, Any]]
    bound_violations: List[BoundViolation]
    core: List[CoreMember]
    core_status: str               # minimal-ish | truncated

    def to_dict(self):
        return {
            "feasible": False,
            "explanation_zh": self.explanation_zh,
            "issues": [issue.to_dict() for issue in self.issues],
            "empty_date_groups": self.empty_date_groups,
            "bound_violations": [v.to_dict() for v in self.bound_violations],
            "core": [m.to_dict() for m in self.core],
            "core_status": self.core_status,
        }


@dataclass
class ReconciliationReport:
    case_name: str
    feasible: bool
    item_count: int
    receipt_count: int
    duplicate_original_count: int
    items: List[ItemLedger]
    signs: List[SignLedger]
    queries: List[QueryResult]
    witnesses: List[Witness]
    confirmed: List[Dict[str, Any]]
    pending: List[Dict[str, Any]]
    conflict: Optional[ConflictReport]
    issues: List[DataIssue]

    def to_dict(self):
        return report_to_jsonable(self)


def report_to_jsonable(report):
    return {
        "case_name": report.case_name,
        "feasible": report.feasible,
        "item_count": report.item_count,
        "receipt_count": report.receipt_count,
        "duplicate_original_count": report.duplicate_original_count,
        "items": [item.to_dict() for item in report.items],
        "signs": [sign.to_dict() for sign in report.signs],
        "queries": [query.to_dict() for query in report.queries],
        "witnesses": [witness.to_dict() for witness in report.witnesses],
        "confirmed_ledger": report.confirmed,
        "pending_ledger": report.pending,
        "conflict": report.conflict.to_dict() if report.conflict else None,
        "issues": [issue.to_dict() for issue in report.issues],
    }


# ---------------------------------------------------------------------------
# Conflict diagnosis (deletion-based unsatisfiable core)
# ---------------------------------------------------------------------------

def _oracle_sat(case, keep_receipt_indices, keep_sign_indices, item_ids, venues,
                node_budget=4000):
    receipts = [case.receipts[i] for i in keep_receipt_indices]
    signs = [case.signs[j] for j in keep_sign_indices]
    sub_case = Case(name=case.name, receipts=receipts, signs=signs,
                    work_orders=[], admission=case.admission)
    model = compile_model(sub_case, item_ids=item_ids, venues=venues)
    solver = Solver(model, node_budget=node_budget)
    status, _ = solver.feasibility_status()
    return status  # sat | unsat | budget


def diagnose_conflict(case, model=None):
    if model is None:
        model = compile_model(case)
    item_ids = model.item_ids
    venues = dict(model.venues)

    empty_groups = []
    admission = case.admission
    for item in model.items:
        if item.feasible.is_empty:
            raw_entries = [r.ref_dict() for r in item.receipts]
            if not item.receipts:
                reason = "该原件没有任何日期原条"
            elif item.evidence.is_empty:
                reason = "同一原件各收据的精度范围交集为空（原日期互相矛盾）"
            elif admission is not None and admission.windows is not None and (
                    item.evidence.intersect(admission.windows).is_empty):
                reason = "原条日期范围与允许入仓日历窗不相交"
            elif admission is not None and admission.source_ids is not None and (
                    item.source_id not in admission.source_ids):
                reason = "原件号不在另行给出的允许原件名单内"
            elif admission is not None and admission.venues is not None and (
                    item.venue is None or item.venue not in admission.venues):
                reason = "原件场地不在允许场地名单内"
            else:
                reason = "原条范围与允许入仓窗/场地/原件名单不相交"
            empty_groups.append({
                "source_id": item.source_id,
                "reason": reason,
                "raw_entries": raw_entries,
            })

    solver = Solver(model)
    solver.root_domains()
    violations = solver.all_bound_violations()

    all_r = tuple(range(len(case.receipts)))
    all_s = tuple(range(len(case.signs)))
    kept_r = set(all_r)
    kept_s = set(all_s)
    core_status = "core"

    initial_status = _oracle_sat(case, tuple(kept_r), tuple(kept_s),
                                 item_ids, venues)
    if initial_status == "sat":
        # Root propagation said fail but search says sat? Defensive: no conflict.
        return None

    for receipt_index in all_r:
        trial_r = kept_r - {receipt_index}
        status = _oracle_sat(case, tuple(sorted(trial_r)), tuple(sorted(kept_s)),
                             item_ids, venues)
        if status == "unsat":
            kept_r.discard(receipt_index)
        elif status == "budget":
            core_status = "truncated"
    for sign_index in all_s:
        trial_s = kept_s - {sign_index}
        status = _oracle_sat(case, tuple(sorted(kept_r)), tuple(sorted(trial_s)),
                             item_ids, venues)
        if status == "unsat":
            kept_s.discard(sign_index)
        elif status == "budget":
            core_status = "truncated"

    core_members = []
    for index in sorted(kept_r):
        receipt = case.receipts[index]
        core_members.append(CoreMember(
            kind="receipt", ref_id=receipt.receipt_id,
            detail={
                "source_id": receipt.source_id,
                "raw_inst": "#inst %s" % _edn_string(receipt.raw_date),
                "raw_date": receipt.raw_date,
                "precision": receipt.precise.precision.value,
                "range": receipt.precise.iso_range(),
                "kind": receipt.kind,
                "venue": receipt.venue,
                "location": receipt.location.to_dict() if receipt.location else None,
                "note": "原件 %s 的日期原条（原文位置 %s）"
                        % (receipt.source_id,
                           receipt.location.ref() if receipt.location else "未知"),
            }))
    for index in sorted(kept_s):
        sign = case.signs[index]
        core_members.append(CoreMember(
            kind="sign", ref_id=sign.sign_id,
            detail={
                "window": sign.window.iso_segments(),
                "scope": sign.scope.to_dict(),
                "quantity": sign.quantity,
                "location": sign.location.to_dict() if sign.location else None,
                "note": sign.describe(),
            }))

    date_names = []
    for member in core_members:
        if member.kind == "receipt":
            detail = member.detail
            date_names.append("%s 的 %s（%s，%s）" % (
                detail["source_id"], detail["raw_inst"],
                detail["precision"],
                detail["location"]["ref"] if detail["location"] else "位置未知"))
    sign_names = []
    for violation in violations:
        sign_names.append(violation.sign_id)
    for member in core_members:
        if member.kind == "sign" and member.ref_id not in sign_names:
            sign_names.append(member.ref_id)

    parts = ["全部签收依据与日期原条无法同时成立。"]
    if date_names:
        parts.append("共同不能成立的原件日期：" + "；".join(date_names) + "。")
    if violations:
        violation_texts = [v.to_dict()["explanation"].rstrip("。")
                           for v in violations]
        parts.append("实盘签的数量越界：" + "；".join(violation_texts) + "。")
    elif sign_names:
        parts.append("共同不能成立的实盘签：" + ", ".join(sign_names) + "。")
    if empty_groups:
        parts.append("另有日期范围自身矛盾的原件："
                     + ", ".join(g["source_id"] for g in empty_groups) + "。")
    explanation = "".join(parts)

    return ConflictReport(
        explanation_zh=explanation,
        issues=list(case.issues),
        empty_date_groups=empty_groups,
        bound_violations=violations,
        core=core_members,
        core_status=core_status,
    )


# ---------------------------------------------------------------------------
# Top-level reconciliation entry point
# ---------------------------------------------------------------------------

# Story-sized cases get exact per-item projection.  Larger repeated-range
# datasets use propagation domains for the ledger and exact targeted queries.
EXACT_PROJECTION_MAX_ITEMS = 40


def _segments_from_spans(spans):
    return [span.iso_pair() for span in spans]


def reconcile_case(case, witness_count=2, node_budget=200000):
    # type: (Case, int, int) -> ReconciliationReport
    model = compile_model(case)
    solver = Solver(model, node_budget=node_budget)
    ok, root_dom, violations = solver.root_domains()

    conflict = None
    witnesses = []  # type: List[Witness]
    item_ledgers = []  # type: List[ItemLedger]
    query_results = []  # type: List[QueryResult]
    confirmed = []  # type: List[Dict[str, Any]]
    pending = []  # type: List[Dict[str, Any]]

    if not ok:
        conflict = diagnose_conflict(case, model)
        for item in model.items:
            item_ledgers.append(ItemLedger(
                source_id=item.source_id, venue=item.venue,
                receipt_count=len(item.receipts),
                raw_entries=[r.ref_dict() for r in item.receipts],
                evidence_segments=item.evidence.iso_segments(),
                feasible_segments=item.feasible.iso_segments(),
                possible_segments=[],
                state="conflicted", confirmed_day=None,
                possible_day_count=0,
                note="约束不可行，该原件的日期安排无法与全部签收签同时成立，见冲突诊断。"))
    else:
        early_dom = solver.solve_dom(order="asc")
        late_dom = solver.solve_dom(order="desc")
        if early_dom is None:
            conflict = diagnose_conflict(case, model)
            ok = False
        else:
            witnesses.append(build_witness(
                case, model, early_dom, "W1-earliest",
                "最早日段/段首见证", day_choice="start"))
            if witness_count >= 2 and late_dom is not None:
                root_ambiguous = any(
                    bin(mask).count("1") > 1
                    or sum(model.segments[idx].span.length_days
                           for idx in Solver._bit_indices(mask)) > 1
                    for mask in root_dom)
                if late_dom != early_dom or root_ambiguous:
                    witnesses.append(build_witness(
                        case, model, late_dom, "W2-latest",
                        "最晚日段/段尾见证", day_choice="end"))

        if ok:
            # Exact per-value projection is cheap for story-sized cases.
            # For large repeated-range data, use the fixpoint propagation
            # domains (a sound superset) and keep the targeted
            # item_possible_segments() query exact for one specified original.
            if len(model.items) <= EXACT_PROJECTION_MAX_ITEMS:
                projection, projection_complete = solver.projection_for_items(
                    range(len(model.items)), root_dom=root_dom)
            else:
                projection = {i: Solver._bit_indices(root_dom[i])
                              for i in range(len(model.items))}
                projection_complete = set()

            for item_index, item in enumerate(model.items):
                viable_indices = projection[item_index]
                projection_exact = item_index in projection_complete
                possible_spans = merge_spans(
                    [model.segments[idx].span for idx in viable_indices])
                possible_days = sum(span.length_days for span in possible_spans)
                raw_entries = [r.ref_dict() for r in item.receipts]
                if not projection_exact and possible_days > 1:
                    note_suffix = ("大规模数据下本账的日段取自约束传播可行域"
                                    "（可靠范围，未逐值穷尽）；对指定原件调用 "
                                    "item_possible_segments 可得精确日段。")
                else:
                    note_suffix = ""
                if possible_days == 1:
                    state = "confirmed-day"
                    confirmed_day = possible_spans[0].start_date.isoformat()
                    note = ("全部签收约束下，原件 %s 的实物发生日唯一确定为 %s；"
                            "其 %d 条重复收据均成立且只计一件。%s"
                            % (item.source_id, confirmed_day,
                               len(item.receipts), note_suffix))
                    confirmed.append({
                        "kind": "item-date",
                        "source_id": item.source_id,
                        "date": confirmed_day,
                        "receipt_ids": [r.receipt_id for r in item.receipts],
                        "raw_entries": raw_entries,
                    })
                else:
                    state = "pending"
                    confirmed_day = None
                    note = ("原件 %s 在所有整仓见证中仍有 %d 个可能入仓日，"
                            "压缩为日段 %s，需待核；两份完整见证给出不同安排，"
                            "且同一原件在所有查询中只使用这一份全局日期。%s"
                            % (item.source_id, possible_days,
                               " / ".join(s.describe() for s in possible_spans),
                               note_suffix))
                    pending.append({
                        "kind": "item-segments",
                        "source_id": item.source_id,
                        "possible_segments": _segments_from_spans(possible_spans),
                        "possible_day_count": possible_days,
                        "projection_exact": projection_exact,
                        "receipt_ids": [r.receipt_id for r in item.receipts],
                        "witness_ids": [w.witness_id for w in witnesses],
                    })
                item_ledgers.append(ItemLedger(
                    source_id=item.source_id, venue=item.venue,
                    receipt_count=len(item.receipts),
                    raw_entries=raw_entries,
                    evidence_segments=item.evidence.iso_segments(),
                    feasible_segments=item.feasible.iso_segments(),
                    possible_segments=_segments_from_spans(possible_spans),
                    state=state, confirmed_day=confirmed_day,
                    possible_day_count=possible_days, note=note,
                    projection_exact=projection_exact))

            for order in case.work_orders:
                query_results.append(_evaluate_work_order(
                    case, model, solver, root_dom, order))

    sign_ledgers = []
    for sign in case.signs:
        check = None
        for witness in witnesses:
            for candidate in witness.sign_checks:
                if candidate.sign_id == sign.sign_id:
                    check = candidate
                    break
            if check is not None:
                break
        recomputed = check.actual if check else sign.quantity
        satisfied = check.satisfied if check else (conflict is None)
        if conflict is not None:
            note = "约束冲突，签收量无法与日期原条共同成立，见冲突诊断。"
            satisfied = False
            recomputed = None
        else:
            note = ("在每份完整见证中重算该签：窗口 %s、组 %s，"
                    "实计 %d 件，与签收总量 %d %s。"
                    % (sign.window.describe(), sign.scope.describe(),
                       recomputed, sign.quantity,
                       "一致" if satisfied else "不一致"))
        sign_ledgers.append(SignLedger(
            sign_id=sign.sign_id,
            window=sign.window.iso_segments(),
            scope=sign.scope.to_dict(),
            quantity=sign.quantity,
            recomputed=recomputed,
            satisfied=bool(satisfied),
            note=note))

    unique_sources = {r.source_id for r in case.receipts}
    duplicate_count = len(case.receipts) - len(unique_sources)

    report = ReconciliationReport(
        case_name=case.name,
        feasible=conflict is None,
        item_count=len(unique_sources),
        receipt_count=len(case.receipts),
        duplicate_original_count=duplicate_count,
        items=item_ledgers,
        signs=sign_ledgers,
        queries=query_results,
        witnesses=witnesses,
        confirmed=confirmed,
        pending=pending,
        conflict=conflict,
        issues=list(case.issues),
    )
    return report


def _evaluate_work_order(case, model, solver, root_dom, order):
    query_mask = model.segment_mask(order.segments)
    item_indices = tuple(
        index for index, source_id in enumerate(model.item_ids)
        if order.scope.matches(source_id, model.venues.get(source_id))
    )
    lo, hi, exact, lo_dom, hi_dom = solver.count_bounds(
        item_indices, query_mask, root_dom=root_dom)

    min_assignment = None
    max_assignment = None
    if lo_dom is not None:
        witness = build_witness(case, model, lo_dom, "tmp-min", "min")
        min_assignment = {sid: assignment.day
                         for sid, assignment in witness.assignments.items()
                         if sid in {model.item_ids[i] for i in item_indices}}
    if hi_dom is not None:
        witness = build_witness(case, model, hi_dom, "tmp-max", "max")
        max_assignment = {sid: assignment.day
                          for sid, assignment in witness.assignments.items()
                          if sid in {model.item_ids[i] for i in item_indices}}

    if exact and lo == hi:
        note = "该工单日段与原件集合内的确切收货数为 %d（所有整仓见证一致）。" % lo
    elif exact:
        note = "该工单在所有整仓安排下最少 %d 件、最多 %d 件。" % (lo, hi)
    else:
        note = ("搜索预算内未穷尽所有安排；依据约束传播给出可靠上下界 "
                "[%d, %d]，可缩小范围后复核。" % (lo, hi))
    return QueryResult(
        query_id=order.work_order_id, kind="work-order",
        target=order.work_order_id,
        segments=order.segments.iso_segments(),
        scope=order.scope.to_dict(),
        min_count=lo, max_count=hi, exact=exact,
        min_assignment=min_assignment, max_assignment=max_assignment,
        note=note,
    )


# ---------------------------------------------------------------------------
# Convenience query functions
# ---------------------------------------------------------------------------

def item_possible_segments(case, source_id):
    """Return the merged day segments an original can occupy in some witness."""
    model = compile_model(case)
    solver = Solver(model)
    if source_id not in model.item_ids:
        return []
    index = model.item_index(source_id)
    _, root_dom, violations = solver.root_domains()
    if violations:
        return []
    spans, _ = solver.possible_segments(index, root_dom=root_dom)
    return list(spans)


def work_order_bounds(case, work_order):
    """Return ``(min_count, max_count, exact)`` for one work order."""
    model = compile_model(case)
    solver = Solver(model)
    ok, root_dom, _ = solver.root_domains()
    if not ok:
        return None
    query_mask = model.segment_mask(work_order.segments)
    item_indices = tuple(
        index for index, source_id in enumerate(model.item_ids)
        if work_order.scope.matches(source_id, model.venues.get(source_id))
    )
    lo, hi, exact, _, _ = solver.count_bounds(
        item_indices, query_mask, root_dom=root_dom)
    return lo, hi, exact


def reconcile_edn(text, source_name="<edn>"):
    """
    Load a complete EDN case document with the source-preserving loader and
    reconcile it in one call.  The EDN loader is imported lazily so that the
    core engine stays importable without the ``ply``-dependent reader stack.
    """
    from .edn_source import load_case_text
    case = load_case_text(text, source_name)
    return reconcile_case(case)


def reconcile_edn_file(path):
    """Load an EDN case file (``case.edn`` or a section file) and reconcile."""
    from .edn_source import load_case_file
    case = load_case_file(path)
    return reconcile_case(case)


# ---------------------------------------------------------------------------
# Chinese text rendering
# ---------------------------------------------------------------------------

def _line(char="-", width=72):
    return char * width


def render_text(report):
    # type: (ReconciliationReport) -> str
    out = []
    out.append("=" * 72)
    out.append("入仓实物汇总核对报告：%s" % report.case_name)
    out.append("=" * 72)
    out.append("EDN 收据 %d 条；不同原件（实物身份）%d 个；重复收据 %d 条（同原件只计一次）。"
               % (report.receipt_count, report.item_count,
                  report.duplicate_original_count))
    if report.issues:
        out.append("")
        out.append("数据问题（未作为日期证据计数）：")
        for issue in report.issues:
            loc = issue.location.ref() if issue.location else "位置未知"
            out.append("  - [%s] %s @ %s %s"
                       % (issue.code, issue.message, loc,
                          ("原文=" + issue.raw) if issue.raw else ""))

    out.append("")
    out.append(_line())
    if report.feasible:
        out.append("核对结论：全部日期原条与 %d 张实盘签可由同一份整仓安排同时满足。"
                    % len(report.signs))
    else:
        out.append("核对结论：不存在同时满足全部原条日期与实盘签的整仓安排（待核冲突）。")
        if report.conflict:
            out.append("")
            out.append(report.conflict.explanation_zh)

    out.append("")
    out.append(_line())
    out.append("一、原件日期与可行日段（保留原书写精度与原文位置）")
    for item in report.items:
        out.append("")
        state_cn = {
            "confirmed-day": "已确认到日",
            "confirmed-range": "已确认到段",
            "pending": "仍有多个可能（待核）",
            "conflicted": "冲突",
        }[item.state]
        out.append("● 原件 %s（场地 %s）— %s；收据 %d 条"
                   % (item.source_id, item.venue or "未注明", state_cn,
                      item.receipt_count))
        for entry in item.raw_entries:
            loc = entry["location"]["ref"] if entry["location"] else "位置未知"
            out.append("    原条 %s %s 精度=%s 可取范围=%s 位置=%s%s"
                       % (entry["receipt_id"], entry["raw_inst"],
                          entry["precision_cn"],
                          "..".join(entry["range"]), loc,
                          (" 类别=" + entry["kind"]) if entry.get("kind") else ""))
        out.append("    证据交集范围：%s"
                   % (" / ".join("%s..%s" % tuple(seg) for seg in item.evidence_segments)
                      or "<空>"))
        out.append("    允许窗后范围：%s"
                   % (" / ".join("%s..%s" % tuple(seg) for seg in item.feasible_segments)
                      or "<空>"))
        out.append("     reconcile 后可能日段：%s"
                   % (" / ".join("%s..%s" % tuple(seg) for seg in item.possible_segments)
                      or "<无>"))
        if item.confirmed_day:
            out.append("    => 确认入仓日：%s" % item.confirmed_day)
        out.append("    说明：%s" % item.note)

    out.append("")
    out.append(_line())
    out.append("二、已确认出账")
    if report.confirmed:
        for entry in report.confirmed:
            if entry["kind"] == "item-date":
                out.append("  - %s：%s 入仓（依据收据 %s）"
                           % (entry["source_id"], entry["date"],
                              ", ".join(entry["receipt_ids"])))
            else:
                out.append("  - %s：确定日段 %s（依据收据 %s）"
                           % (entry["source_id"],
                              " / ".join("%s..%s" % tuple(s) for s in entry["segments"]),
                              ", ".join(entry["receipt_ids"])))
    else:
        out.append("  - （无）")

    out.append("")
    out.append(_line())
    out.append("三、仍有多个可能（待核）与两份完整见证")
    if report.pending:
        for entry in report.pending:
            out.append("  - 原件 %s 可能日段：%s（共 %d 个候选日）；见证 %s"
                       % (entry["source_id"],
                          " / ".join("%s..%s" % tuple(s) for s in entry["possible_segments"]),
                          entry["possible_day_count"],
                          ", ".join(entry["witness_ids"])))
    elif report.feasible:
        out.append("  - （所有原件的入仓日都已由全部签收依据唯一确定）")
    else:
        out.append("  - （约束冲突，不存在任何完整见证；见第六节冲突诊断）")

    for witness in report.witnesses:
        out.append("")
        out.append("  见证 %s（%s）：" % (witness.witness_id, witness.style))
        for source_id, assignment in sorted(witness.assignments.items()):
            out.append("    %s -> %s（日段 %s..%s）；读回原条 %d 条：%s"
                       % (source_id, assignment.day,
                          assignment.segment[0], assignment.segment[1],
                          len(assignment.supporting_receipts),
                          ", ".join("%s@%s" % (r["raw_inst"],
                                               r["location"]["ref"] if r["location"] else "?")
                                    for r in assignment.supporting_receipts)))
        for check in witness.sign_checks:
            out.append("    重算签 %s：窗口[%s] %s => 实计 %d / 签收 %d %s"
                       % (check.sign_id, check.window, check.scope,
                          check.actual, check.expected,
                          "OK" if check.satisfied else "MISMATCH"))

    out.append("")
    out.append(_line())
    out.append("四、签收签重算")
    for sign in report.signs:
        status = "成立" if sign.satisfied else ("冲突" if report.conflict else "不一致")
        out.append("  - %s：窗口 %s；%s；签收 %d；重算 %s => %s"
                   % (sign.sign_id,
                      " / ".join("%s..%s" % tuple(s) for s in sign.window),
                      sign.scope["description"], sign.quantity,
                      sign.recomputed if sign.recomputed is not None else "-",
                      status))

    if report.queries:
        out.append("")
        out.append(_line())
        out.append("五、工单/范围查询（最少、最多可收件数）")
        for query in report.queries:
            segments = " / ".join("%s..%s" % tuple(s) for s in query.segments)
            out.append("  - 工单 %s：日段[%s]；%s"
                       % (query.query_id, segments, query.scope["description"]))
            if query.min_count is None:
                out.append("      不可行（冲突）")
            elif query.exact and query.min_count == query.max_count:
                out.append("      确切数：%d 件" % query.min_count)
            else:
                out.append("      下界 %d 件 / 上界 %d 件（exact=%s）"
                           % (query.min_count, query.max_count, query.exact))
            out.append("      %s" % query.note)
    elif not report.feasible:
        out.append("")
        out.append(_line())
        out.append("五、工单/范围查询")
        out.append("  - 约束冲突，工单上下界不成立；请先按第六节解除冲突。")

    if report.conflict:
        out.append("")
        out.append(_line())
        out.append("六、冲突诊断：共同不能成立的原件日期与实盘签")
        out.append(report.conflict.explanation_zh)
        if report.conflict.bound_violations:
            for violation in report.conflict.bound_violations:
                out.append("  * %s" % violation.to_dict()["explanation"])
        out.append("  不可行核心（删除式提取，状态=%s）：" % report.conflict.core_status)
        for member in report.conflict.core:
            if member.kind == "receipt":
                detail = member.detail
                out.append("    [原条] %s 原件=%s %s 范围=%s 位置=%s"
                           % (member.ref_id, detail["source_id"], detail["raw_inst"],
                              "..".join(detail["range"]),
                              detail["location"]["ref"] if detail["location"] else "未知"))
            else:
                detail = member.detail
                out.append("    [实盘签] %s 窗口=%s 组=%s 签收=%d"
                           % (member.ref_id,
                              " / ".join("%s..%s" % tuple(s) for s in detail["window"]),
                              detail["scope"]["description"], detail["quantity"]))

    out.append("")
    out.append("=" * 72)
    return "\n".join(out)
