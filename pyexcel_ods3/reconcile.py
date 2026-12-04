"""
pyexcel_ods3.reconcile
~~~~~~~~~~~~~~~~~~~~~~

Reconcile old ODS work-order rows whose two ``time`` cells have lost
their source types.

An old exporter wrote both the on-machine start (a ``datetime.time``)
and the occupancy (a ``timedelta``) through pyexcel-ods3.  The writer
stores both as ODS ``time`` values, so the old row cannot say which cell
was which and the reader cannot recover the original Python type.  The
original sheet is read-only: this module reads its literal ``PT...S``
text once, then combines it with the hand-over ticket's approved column
orders and possible on-site windows.

The two physical cells are never retyped.  A ticket supplies the
physical columns and the legal role orders; a candidate interpretation
is only retained while it is jointly feasible with other same-machine
work, including work that runs past midnight into the next calendar day.

Public entry points:

``reconcile``
    Pure in-memory reconciliation over :class:`Ticket` objects.

``IntakeReconciler``
    Read an original ODS once and look results up by original order id.

``write_witness_table`` / ``materialize_witnesses``
    Write each batch witness through the native pyexcel-ods3 writer,
    verify the written ODS ``time`` cells, and re-check the untouched
    original cells.

Command line::

    python -m pyexcel_ods3.reconcile spec.json

See ``python -m pyexcel_ods3.reconcile --help``.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import json
import os
import re
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

START = "start"
DURATION = "duration"
ORDER_SD = (START, DURATION)
ORDER_DS = (DURATION, START)
LEGAL_ORDERS = (ORDER_SD, ORDER_DS)
DAY_SECONDS = 24 * 60 * 60

_PT_RE = re.compile(
    r"^PT(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?P<s>\d+)S$"
)
_CLOCK_RE = re.compile(r"^(?P<h>\d{1,2}):(?P<m>\d{2})(?::(?P<s>\d{2}))?$")


class ReconcileError(Exception):
    """Raised when ticket data or an original-row lookup is invalid."""


def parse_duration_text(text):
    """Return whole seconds from an ODS ``PT...S`` cell text."""
    if not isinstance(text, str):
        raise ValueError("ODS time cell is not text: %r" % (text,))
    match = _PT_RE.match(text.strip())
    if not match:
        raise ValueError("not a whole-second ODS duration: %r" % (text,))
    hours = int(match.group("h")) if match.group("h") else 0
    minutes = int(match.group("m")) if match.group("m") else 0
    seconds = int(match.group("s"))
    if minutes > 59 or seconds > 59:
        raise ValueError("ODS duration field out of range: %r" % (text,))
    return hours * 3600 + minutes * 60 + seconds


_parse_pt = parse_duration_text


def format_pt(seconds):
    """Encode whole seconds exactly as pyexcel-ods3's native writer."""
    seconds = int(seconds)
    if seconds < 0:
        raise ValueError("negative duration")
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return "PT%02dH%02dM%02dS" % (hours, minutes, secs)


def _clock(seconds):
    seconds %= DAY_SECONDS
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if secs:
        return "%02d:%02d:%02d" % (hours, minutes, secs)
    return "%02d:%02d" % (hours, minutes)


def _as_date(value):
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    if isinstance(value, str):
        return _dt.date.fromisoformat(value)
    raise TypeError("workday must be a date or ISO date string: %r" % (value,))


def _offset_seconds(value):
    """Interpret a wall clock or an offset as seconds after midnight."""
    if isinstance(value, _dt.time):
        return (
            value.hour * 3600
            + value.minute * 60
            + value.second
            + value.microsecond // 1_000_000
        )
    if isinstance(value, _dt.datetime):
        return (
            value.hour * 3600
            + value.minute * 60
            + value.second
            + value.microsecond // 1_000_000
        )
    if isinstance(value, _dt.timedelta):
        total = value.total_seconds()
        if total != int(total):
            raise ValueError("sub-second offsets are not supported")
        return int(total)
    if isinstance(value, bool):
        raise TypeError("boolean is not an offset")
    if isinstance(value, (int, float)):
        if value != int(value):
            raise ValueError("sub-second offsets are not supported")
        return int(value)
    if isinstance(value, str):
        match = _CLOCK_RE.match(value.strip())
        if not match:
            raise ValueError("bad clock/offset %r" % (value,))
        return (
            int(match.group("h")) * 3600
            + int(match.group("m")) * 60
            + int(match.group("s") or 0)
        )
    raise TypeError("unsupported clock/offset %r" % (value,))


def _normalise_range(value):
    """Normalise a possible-time window to absolute seconds.

    A pair whose high value is smaller than its low value wraps past
    midnight, e.g. ``(23:00, 01:00)`` becomes ``(82800, 90000)``.  String
    values with an hour of 24 or more also express a post-midnight
    finish, e.g. ``"25:00"``.
    """
    if value is None:
        return None
    try:
        low, high = value
    except (TypeError, ValueError):
        raise TypeError("range must be a two-item pair")
    low_s = _offset_seconds(low)
    high_s = _offset_seconds(high)
    if low_s < 0 or high_s < 0:
        raise ValueError("ranges cannot be negative")
    if high_s < low_s:
        high_s += DAY_SECONDS
    return low_s, high_s


def _normalise_start_range(value, workday):
    """Possible-start window on the absolute axis from *workday* 00:00.

    An explicit next-day clock (hour >= 24) is preserved, while a wrap
    pair such as 23:00-01:00 is treated as that evening's start window.
    """
    del workday
    if value is None:
        return None
    low, high = value
    low_s = _offset_seconds(low)
    high_s = _offset_seconds(high)
    if low_s < 0 or high_s < 0:
        raise ValueError("ranges cannot be negative")
    if high_s < low_s:
        # A start window that wraps simply extends to midnight; a start
        # belongs to the workday whose 00:00 anchors the ticket.
        high_s = DAY_SECONDS
    if low_s > DAY_SECONDS:
        raise ValueError("a start window cannot begin after midnight")
    high_s = min(high_s, DAY_SECONDS)
    return low_s, high_s


def _window_contains(window, seconds, allow_next_day=False):
    """Check an inclusive window, optionally trying the following day."""
    if window is None:
        return True
    low, high = window
    if low <= seconds <= high:
        return True
    if allow_next_day and low + DAY_SECONDS <= seconds <= (
        high + DAY_SECONDS
    ):
        return True
    return False


def _validate_order(order):
    if not isinstance(order, tuple) or len(order) != 2:
        raise ReconcileError("a column order must have two roles")
    if set(order) != {START, DURATION}:
        raise ReconcileError(
            "a column order must contain start and duration exactly once"
        )


@dataclass(frozen=True)
class Ticket:
    """Source facts for one old work order.

    ``first_cell`` and ``second_cell`` are the physical zero-based
    columns of the two untyped ODS time cells in the order the ticket
    names them.  ``cells`` maps each physical column to the literal
    ``PT...S`` text; :class:`IntakeReconciler` fills this from the old
    sheet.  An order such as ``("start", "duration")`` means the first
    physical cell is the start and the second is the duration.

    ``start_range`` and ``end_range`` are possible on-site windows
    relative to ``workday`` midnight.  They accept ``datetime.time``,
    ``datetime.timedelta``, seconds as int/float, or ``HH:MM[:SS]``.
    Wrap-around windows describe a finish after midnight; offsets may
    exceed 86400 for that purpose.

    ``template_key`` ties rows that share one template version, whose
    column order must agree.  ``fixed_layout`` records an order already
    confirmed by another source.
    """

    order_id: str
    workday: _dt.date
    machine: str
    first_cell: int
    second_cell: int
    layouts: Tuple[Tuple[str, str], ...] = LEGAL_ORDERS
    cells: Mapping[int, str] = field(default_factory=dict)
    start_range: Optional[Tuple[Any, Any]] = None
    end_range: Optional[Tuple[Any, Any]] = None
    template_key: Optional[str] = None
    fixed_layout: Optional[Tuple[str, str]] = None
    source_row: Optional[int] = None

    def __post_init__(self):
        object.__setattr__(self, "workday", _as_date(self.workday))
        object.__setattr__(
            self, "layouts", tuple(tuple(item) for item in self.layouts)
        )
        object.__setattr__(
            self,
            "cells",
            {int(key): str(value) for key, value in dict(self.cells).items()},
        )
        if self.fixed_layout is not None:
            object.__setattr__(
                self, "fixed_layout", tuple(self.fixed_layout)
            )
        for name in ("start_range", "end_range"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, tuple(value))


def _validate_ticket(ticket):
    if ticket.first_cell == ticket.second_cell:
        raise ReconcileError(
            "ticket %s uses one physical cell for both roles"
            % ticket.order_id
        )
    if not ticket.layouts:
        raise ReconcileError(
            "ticket %s allows no column order" % ticket.order_id
        )
    for order in ticket.layouts:
        _validate_order(order)
    if ticket.fixed_layout is not None:
        _validate_order(ticket.fixed_layout)
        if ticket.fixed_layout not in ticket.layouts:
            raise ReconcileError(
                "ticket %s fixes an order that is not allowed"
                % ticket.order_id
            )
    for column in (ticket.first_cell, ticket.second_cell):
        if column < 0:
            raise ReconcileError(
                "negative physical column on %s" % ticket.order_id
            )
    _normalise_range(ticket.start_range)
    _normalise_range(ticket.end_range)


@dataclass(frozen=True)
class BatchEvent:
    """An already-established occupancy interval for one machine."""

    machine: str
    start: _dt.datetime
    end: _dt.datetime
    label: str = ""
    source: str = "reference"
    order_id: Optional[str] = None

    def __post_init__(self):
        if self.start >= self.end:
            raise ReconcileError(
                "event %r has an empty interval" % (self.label or "?")
            )
        if self.end - self.start >= _dt.timedelta(seconds=DAY_SECONDS):
            raise ReconcileError(
                "event %r lasts 24 hours or more" % (self.label or "?")
            )


@dataclass
class Batch:
    """Ticket batch plus external occupancy events."""

    tickets: List[Ticket] = field(default_factory=list)
    events: List[BatchEvent] = field(default_factory=list)


@dataclass(frozen=True)
class Candidate:
    """One feasible interpretation of one old row."""

    order_id: str
    machine: str
    layout: Tuple[str, str]
    first_cell_text: str
    second_cell_text: str
    start_text: str
    duration_text: str
    start: _dt.datetime
    end: _dt.datetime
    duration_seconds: int
    workday: _dt.date
    source_row: Optional[int] = None

    @property
    def interval(self):
        return self.start, self.end

    @property
    def start_offset(self):
        midnight = _dt.datetime.combine(self.workday, _dt.time())
        return int((self.start - midnight).total_seconds())

    @property
    def end_offset(self):
        midnight = _dt.datetime.combine(self.workday, _dt.time())
        return int((self.end - midnight).total_seconds())

    def as_json(self):
        return {
            "order_id": self.order_id,
            "machine": self.machine,
            "layout": list(self.layout),
            "layout_meaning": {
                "first_cell": self.layout[0],
                "second_cell": self.layout[1],
            },
            "first_cell_text": self.first_cell_text,
            "second_cell_text": self.second_cell_text,
            "start_cell_text": self.start_text,
            "duration_cell_text": self.duration_text,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "start_clock": _clock(self.start_offset),
            "end_clock": _clock(self.end_offset),
            "start_offset": self.start_offset,
            "end_offset": self.end_offset,
            "end_day_offset": (self.end.date() - self.workday).days,
            "duration_seconds": self.duration_seconds,
            "source_row": self.source_row,
        }


@dataclass(frozen=True)
class Resolution:
    """Viable intervals and provenance for one original order."""

    order_id: str
    status: str
    candidates: Tuple[Candidate, ...] = ()
    conflict: Optional[str] = None
    detail: str = ""
    source_row: Optional[int] = None
    conflicts_with: Tuple[str, ...] = ()

    @property
    def distinct_intervals(self):
        return tuple(
            sorted({(item.start, item.end) for item in self.candidates})
        )

    @property
    def unique(self):
        return bool(
            self.status == "resolved"
            and len(self.distinct_intervals) == 1
        )

    @property
    def definitively_released(self):
        return self.unique

    @property
    def confirmed(self):
        return self.unique

    def as_json(self):
        intervals = []
        for candidate in self.candidates:
            item = candidate.as_json()
            item["source"] = {
                "order_id": self.order_id,
                "source_row": self.source_row,
                "physical_cells": {
                    "first": candidate.first_cell_text,
                    "second": candidate.second_cell_text,
                },
                "layout": list(candidate.layout),
            }
            intervals.append(item)
        return {
            "order_id": self.order_id,
            "status": self.status,
            "unique": self.unique,
            "definitively_released": self.definitively_released,
            "source_row": self.source_row,
            "conflicts_with": list(self.conflicts_with),
            "conflict": self.conflict,
            "detail": self.detail,
            "intervals": intervals,
        }


@dataclass(frozen=True)
class Witness:
    """One complete jointly feasible assignment of the audited rows."""

    label: str
    assignments: Tuple[Candidate, ...]
    target_order_id: Optional[str] = None
    scoped: bool = False

    def target_interval(self, order_id=None):
        wanted = order_id or self.target_order_id
        for candidate in self.assignments:
            if candidate.order_id == wanted:
                return candidate.start, candidate.end
        return None

    def as_json(self):
        return {
            "label": self.label,
            "target_order_id": self.target_order_id,
            "scoped": self.scoped,
            "assignments": [item.as_json() for item in self.assignments],
        }


# ---------------------------------------------------------------------------
# Candidate construction
# ---------------------------------------------------------------------------


def _text_pair(ticket, order):
    try:
        first = ticket.cells[ticket.first_cell]
        second = ticket.cells[ticket.second_cell]
    except KeyError as error:
        raise ReconcileError(
            "ticket %s is missing physical column %s"
            % (ticket.order_id, error.args[0])
        )
    if order[0] == START:
        return first, second
    return second, first


def _candidate_from_order(ticket, order):
    """Build a candidate, or raise ValueError for impossible values."""
    start_text, duration_text = _text_pair(ticket, order)
    start_seconds = parse_duration_text(start_text)
    duration_seconds = parse_duration_text(duration_text)
    if start_seconds >= DAY_SECONDS:
        raise ValueError(
            "start text %r is not a clock within one workday" % start_text
        )
    if duration_seconds <= 0 or duration_seconds >= DAY_SECONDS:
        raise ValueError(
            "duration text %r is not a positive duration under 24h"
            % duration_text
        )
    start_window = _normalise_start_range(ticket.start_range, ticket.workday)
    if not _window_contains(start_window, start_seconds):
        raise ValueError(
            "start %s is outside the ticket start window"
            % _clock(start_seconds)
        )
    end_seconds = start_seconds + duration_seconds
    end_window = _normalise_range(ticket.end_range)
    if not _window_contains(
        end_window, end_seconds, allow_next_day=True
    ):
        raise ValueError(
            "finish %s is outside the ticket end window"
            % _clock(end_seconds)
        )
    midnight = _dt.datetime.combine(ticket.workday, _dt.time())
    start = midnight + _dt.timedelta(seconds=start_seconds)
    end = start + _dt.timedelta(seconds=duration_seconds)
    return Candidate(
        order_id=ticket.order_id,
        machine=ticket.machine,
        layout=order,
        first_cell_text=ticket.cells[ticket.first_cell],
        second_cell_text=ticket.cells[ticket.second_cell],
        start_text=start_text,
        duration_text=duration_text,
        start=start,
        end=end,
        duration_seconds=duration_seconds,
        workday=ticket.workday,
        source_row=ticket.source_row,
    )


def _structurally_legal_orders(ticket):
    """Orders whose two cells could form a clock and a short duration.

    This is intentionally free of ticket windows and occupancy: those
    facts say when work may happen, not which template wrote the cells.
    """
    result = set()
    for order in ticket.layouts:
        if ticket.fixed_layout is not None and order != ticket.fixed_layout:
            continue
        try:
            start_text, duration_text = _text_pair(ticket, order)
            start_seconds = parse_duration_text(start_text)
            duration_seconds = parse_duration_text(duration_text)
        except ValueError:
            continue
        if (
            0 <= start_seconds < DAY_SECONDS
            and 0 < duration_seconds < DAY_SECONDS
        ):
            result.add(order)
    return result


def _intrinsic_candidates(ticket):
    """All candidates passing this ticket's own facts, no other rows."""
    rows = []
    errors = []
    for order in ticket.layouts:
        if ticket.fixed_layout is not None and order != ticket.fixed_layout:
            continue
        try:
            rows.append(_candidate_from_order(ticket, order))
        except ValueError as error:
            errors.append((order, str(error)))
    return rows, errors


def _dedupe(candidates):
    seen = set()
    rows = []
    for candidate in candidates:
        key = (
            candidate.order_id,
            candidate.layout,
            candidate.start,
            candidate.end,
            candidate.start_text,
            candidate.duration_text,
        )
        if key not in seen:
            seen.add(key)
            rows.append(candidate)
    return rows


def _distinct(candidates):
    return len({(item.start, item.end) for item in candidates})


def _overlaps(left, right):
    return left[0] < right[1] and right[0] < left[1]


def _overlaps_event(candidate, event):
    return _overlaps(candidate.interval, (event.start, event.end))


def _with_order(ticket, order):
    return dataclasses.replace(
        ticket,
        layouts=(order,),
        fixed_layout=order,
    )


def _apply_shared_orders(tickets):
    forced, impossible = _shared_orders(tickets)
    applied = []
    for ticket in tickets:
        if ticket.template_key in forced:
            applied.append(_with_order(ticket, forced[ticket.template_key]))
        else:
            applied.append(ticket)
    return applied, impossible


def _shared_orders(tickets):
    """Intersect structurally possible orders for each template version.

    A single common order is forced.  If no order can be common, the rows
    are a genuine template conflict rather than each being solved
    separately under a different order.
    """
    groups = defaultdict(list)
    for ticket in tickets:
        if ticket.template_key is not None:
            groups[ticket.template_key].append(ticket)
    forced = {}
    impossible = {}
    for key, group in groups.items():
        common = None
        for member in group:
            legal = _structurally_legal_orders(member)
            if member.fixed_layout is not None:
                legal &= {member.fixed_layout}
            if common is None:
                common = set(legal)
            else:
                common &= legal
        common = common or set()
        if not common:
            impossible[key] = group
        elif len(common) == 1:
            forced[key] = next(iter(common))
    return forced, impossible


# ---------------------------------------------------------------------------
# Joint feasibility search
# ---------------------------------------------------------------------------


def _no_overlap(candidate, chosen):
    return all(
        other.machine != candidate.machine
        or not _overlaps(candidate.interval, other.interval)
        for other in chosen.values()
    )


def _choose_order(tickets, candidates_by_id, chosen, layouts):
    """Most-constrained-first choice for a small interaction component."""
    best = None
    best_size = None
    for ticket in tickets:
        if ticket.order_id in chosen:
            continue
        blocked = layouts.get(ticket.template_key)
        viable = [
            candidate
            for candidate in candidates_by_id[ticket.order_id]
            if (blocked is None or candidate.layout == blocked)
            and _no_overlap(candidate, chosen)
        ]
        size = len(viable)
        if best is None or size < best_size or (
            size == best_size and ticket.order_id < best.order_id
        ):
            best = ticket
            best_size = size
    return best, best_size


def _search(tickets, candidates_by_id, limit=1, required=None,
            max_steps=50000):
    """Return up to *limit* complete assignments.

    ``required`` is ``(order_id, start, end)`` and pins one conclusion,
    used when a witness must support a specific lookup answer.
    """
    solutions = []
    steps = [0]

    def recurse(chosen, layouts):
        if len(solutions) >= limit or steps[0] >= max_steps:
            return
        steps[0] += 1
        if len(chosen) == len(tickets):
            solutions.append(dict(chosen))
            return
        ticket, viable_count = _choose_order(
            tickets, candidates_by_id, chosen, layouts
        )
        if ticket is None or viable_count == 0:
            return
        blocked = layouts.get(ticket.template_key)
        for candidate in candidates_by_id[ticket.order_id]:
            if blocked is not None and candidate.layout != blocked:
                continue
            if not _no_overlap(candidate, chosen):
                continue
            if required is not None:
                order_id, start, end = required
                if (
                    candidate.order_id == order_id
                    and candidate.start != start
                ):
                    continue
                if (
                    candidate.order_id == order_id
                    and candidate.end != end
                ):
                    continue
            chosen[ticket.order_id] = candidate
            previous = layouts.get(ticket.template_key)
            if ticket.template_key is not None:
                layouts[ticket.template_key] = candidate.layout
            recurse(chosen, layouts)
            if ticket.template_key is not None:
                if previous is None:
                    layouts.pop(ticket.template_key, None)
                else:
                    layouts[ticket.template_key] = previous
            chosen.pop(ticket.order_id, None)
            if len(solutions) >= limit:
                return

    recurse({}, {})
    return solutions


def _components(tickets, candidates_by_id):
    """Group only rows that can actually interact."""
    graph = {ticket.order_id: set() for ticket in tickets}
    by_machine = defaultdict(list)
    for ticket in tickets:
        by_machine[ticket.machine].append(ticket)
    for machine_tickets in by_machine.values():
        for index, left in enumerate(machine_tickets):
            for right in machine_tickets[index + 1:]:
                if any(
                    _overlaps(a.interval, b.interval)
                    for a in candidates_by_id[left.order_id]
                    for b in candidates_by_id[right.order_id]
                ):
                    graph[left.order_id].add(right.order_id)
                    graph[right.order_id].add(left.order_id)
    by_template = defaultdict(list)
    for ticket in tickets:
        if ticket.template_key is not None:
            by_template[ticket.template_key].append(ticket)
    for group in by_template.values():
        for member in group[1:]:
            first = group[0].order_id
            graph[first].add(member.order_id)
            graph[member.order_id].add(first)

    components = []
    unseen = set(graph)
    while unseen:
        first = unseen.pop()
        component = {first}
        queue = deque([first])
        while queue:
            current = queue.popleft()
            for neighbour in graph[current]:
                if neighbour in unseen:
                    unseen.remove(neighbour)
                    component.add(neighbour)
                    queue.append(neighbour)
        components.append(
            [ticket for ticket in tickets if ticket.order_id in component]
        )
    return components


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


def _enforce_template_consistency(tickets, candidates_by_id, viable,
                                    confirmed, conflicts):
    """Make one template use one column order across all of its rows."""
    groups = defaultdict(list)
    for ticket in tickets:
        if ticket.template_key is not None:
            groups[ticket.template_key].append(ticket)
    for key, group in groups.items():
        members = [item for item in group if item.order_id not in conflicts]
        if len(members) < 2:
            continue
        allowed = set(LEGAL_ORDERS)
        unresolved = set()
        for member in members:
            rows = list(viable.get(member.order_id, [])) or list(
                candidates_by_id[member.order_id]
            )
            if not rows:
                continue
            orders = {item.layout for item in rows}
            allowed &= orders
            if len(orders) > 1:
                unresolved.add(member.order_id)
        if not allowed:
            for member in members:
                conflicts[member.order_id] = (
                    "rows sharing template %r cannot agree on one column "
                    "order" % key,
                    tuple(
                        other.order_id
                        for other in group
                        if other.order_id != member.order_id
                    ),
                )
            continue
        if len(allowed) != 1:
            continue
        order = next(iter(allowed))
        for member in members:
            rows = list(viable.get(member.order_id, [])) or list(
                candidates_by_id[member.order_id]
            )
            filtered = [item for item in rows if item.layout == order]
            if not filtered:
                conflicts[member.order_id] = (
                    "no usable row under shared template column order %r"
                    % (order,),
                    tuple(
                        other.order_id
                        for other in group
                        if other.order_id != member.order_id
                    ),
                )
                continue
            candidates_by_id[member.order_id] = filtered
            if member.order_id in viable:
                viable[member.order_id] = filtered
            if member.order_id in confirmed:
                if confirmed[member.order_id].layout != order:
                    conflicts[member.order_id] = (
                        "confirmed interval conflicts with shared template "
                        "column order %r" % (order,),
                        tuple(
                            other.order_id
                            for other in group
                            if other.order_id != member.order_id
                        ),
                    )


def _resolution_from_candidates(order_id, candidates, source_row=None,
                                detail="", status=None):
    rows = tuple(_dedupe(candidates))
    if not rows:
        return Resolution(
            order_id=order_id,
            status="conflict",
            conflict=detail or "no jointly feasible interval",
            detail=detail,
            source_row=source_row,
        )
    if status is None:
        status = "resolved" if _distinct(rows) == 1 else "ambiguous"
    return Resolution(
        order_id=order_id,
        status=status,
        candidates=rows,
        source_row=source_row,
        detail=detail,
    )


def reconcile(batch, extra_events=None):
    """Resolve a batch of old orders jointly.

    ``batch`` may be a :class:`Batch`, a mapping with ``tickets`` and
    ``events``, or a sequence of tickets.  The return value is an
    ``OrderedDict`` keyed by original order id.

    A result is released as determined only when exactly one distinct
    interval survives.  Multiple viable intervals stay ambiguous and
    retain every jointly feasible source.  A conflict names the concrete
    same-machine order it collides with; a conflicting ticket is never
    rescued by pretending another order belongs to another machine.
    """
    if isinstance(batch, Batch):
        tickets = list(batch.tickets)
        events = list(batch.events)
    elif isinstance(batch, Mapping):
        tickets = list(batch.get("tickets", []))
        events = list(batch.get("events", []))
    else:
        tickets = list(batch)
        events = []
    if extra_events:
        events.extend(extra_events)

    for ticket in tickets:
        _validate_ticket(ticket)
    if len({ticket.order_id for ticket in tickets}) != len(tickets):
        raise ReconcileError("duplicate order id in batch")
    order_ids = [ticket.order_id for ticket in tickets]
    original = {ticket.order_id: ticket for ticket in tickets}

    tickets, impossible_templates = _apply_shared_orders(tickets)
    source_rows = {item.order_id: item.source_row for item in tickets}

    candidates_by_id = {}
    errors_by_id = {}
    for ticket in tickets:
        rows, errors = _intrinsic_candidates(ticket)
        rows = [
            row for row in rows
            if not any(
                event.machine == ticket.machine and _overlaps_event(row, event)
                for event in events
            )
        ]
        candidates_by_id[ticket.order_id] = _dedupe(rows)
        errors_by_id[ticket.order_id] = errors

    confirmed: Dict[str, Candidate] = {}
    conflicts: Dict[str, Tuple[str, Tuple[str, ...]]] = {}

    for key, group in impossible_templates.items():
        for member in group:
            conflicts[member.order_id] = (
                "rows sharing template %r have no common usable column "
                "order" % key,
                tuple(
                    other.order_id
                    for other in group
                    if other.order_id != member.order_id
                ),
            )

    # Tickets whose own facts already determine one interval are seeded
    # earliest-first.  Later anchors that collide name the earlier real
    # order rather than relocating it.
    intrinsic_anchors = []
    for ticket in tickets:
        if ticket.order_id in conflicts:
            continue
        rows = candidates_by_id[ticket.order_id]
        if rows and _distinct(rows) == 1:
            intrinsic_anchors.append(rows[0])
    intrinsic_anchors.sort(key=lambda item: (item.start, item.order_id))

    def blockers_for(candidate, confirmed_values, exclude=None):
        return tuple(
            sorted(
                order_id
                for order_id, other in confirmed_values.items()
                if order_id != exclude
                and other.machine == candidate.machine
                and _overlaps(candidate.interval, other.interval)
            )
        )

    for anchor in intrinsic_anchors:
        if anchor.order_id in confirmed or anchor.order_id in conflicts:
            continue
        blockers = blockers_for(anchor, confirmed)
        if blockers:
            conflicts[anchor.order_id] = (
                "interval %s-%s overlaps confirmed same-machine order(s) %s"
                % (
                    _clock(anchor.start_offset),
                    _clock(anchor.end_offset),
                    ", ".join(blockers),
                ),
                blockers,
            )
            continue
        confirmed[anchor.order_id] = anchor

    def force_shared_orders():
        changed = False
        groups = defaultdict(list)
        for ticket in tickets:
            if ticket.template_key is not None:
                groups[ticket.template_key].append(ticket)
        for key, group in groups.items():
            if any(
                member.order_id in conflicts for member in group
            ):
                continue
            forced_sets = []
            for member in group:
                if member.order_id in confirmed:
                    layouts = {confirmed[member.order_id].layout}
                else:
                    layouts = {
                        candidate.layout
                        for candidate in candidates_by_id[member.order_id]
                    }
                if layouts:
                    forced_sets.append(layouts)
            if not forced_sets:
                continue
            common = set.intersection(*forced_sets)
            if not common:
                for member in group:
                    if member.order_id not in conflicts:
                        conflicts[member.order_id] = (
                            "rows sharing template %r cannot agree on one "
                            "column order" % key,
                            tuple(
                                other.order_id
                                for other in group
                                if other.order_id != member.order_id
                            ),
                        )
                changed = True
                continue
            if len(common) == 1:
                order = next(iter(common))
                for member in group:
                    if member.order_id in conflicts:
                        continue
                    before = candidates_by_id[member.order_id]
                    after = [
                        candidate for candidate in before
                        if candidate.layout == order
                    ]
                    if after != before:
                        candidates_by_id[member.order_id] = after
                        changed = True
                    if not after:
                        conflicts[member.order_id] = (
                            "row has no candidate under the shared template "
                            "column order %r" % (order,),
                            tuple(
                                other.order_id
                                for other in group
                                if other.order_id != member.order_id
                            ),
                        )
                        changed = True
        return changed

    def propagate_occupancy():
        changed = False
        for ticket in tickets:
            if (
                ticket.order_id in confirmed
                or ticket.order_id in conflicts
            ):
                continue
            rows = candidates_by_id[ticket.order_id]
            kept = []
            removed_by = set()
            for candidate in rows:
                blockers = blockers_for(candidate, confirmed)
                if blockers:
                    removed_by.update(blockers)
                    continue
                kept.append(candidate)
            if kept != rows:
                candidates_by_id[ticket.order_id] = kept
                changed = True
            if not rows:
                continue
            if not kept:
                conflicts[ticket.order_id] = (
                    "every approved interpretation overlaps confirmed "
                    "same-machine occupancy",
                    tuple(sorted(removed_by)) or (
                        tuple(
                            sorted(
                                order_id
                                for order_id, other in confirmed.items()
                                if other.machine == ticket.machine
                            )
                        )
                    ),
                )
                changed = True
                continue
            if _distinct(kept) == 1:
                confirmed[ticket.order_id] = kept[0]
                changed = True
        return changed

    change = True
    while change:
        change = False
        if force_shared_orders():
            change = True
        if propagate_occupancy():
            change = True

    # Remaining ambiguous rows: only their actual interaction component
    # is searched, and each candidate must occur in at least one full
    # joint assignment.
    remaining = [
        ticket for ticket in tickets
        if ticket.order_id not in confirmed
        and ticket.order_id not in conflicts
        and candidates_by_id[ticket.order_id]
    ]
    viable = {ticket.order_id: [] for ticket in tickets}
    components = _components(remaining, candidates_by_id)
    group_of = {}
    for index, component in enumerate(components):
        for ticket in component:
            group_of[ticket.order_id] = index

    def find(index):
        while group_of.get(("parent", index), index) != index:
            index = group_of[("parent", index)]
        return index

    merged = False
    by_template = defaultdict(list)
    for ticket in remaining:
        if ticket.template_key is not None:
            by_template[ticket.template_key].append(ticket)
    for members in by_template.values():
        if len(members) < 2:
            continue
        anchor = min(members, key=lambda item: item.order_id)
        for member in members:
            if member.order_id == anchor.order_id:
                continue
            # Merge only when both rows are already uncertain.  If a
            # sibling is fixed, force_shared_orders has already narrowed
            # this row; the component is not expanded just to re-learn a
            # layout that is already known.
            left = find(group_of[anchor.order_id])
            right = find(group_of[member.order_id])
            if left != right:
                group_of[("parent", right)] = left
                merged = True
    if merged:
        roots = {}
        for ticket in remaining:
            root = find(group_of[ticket.order_id])
            roots.setdefault(root, []).append(ticket)
        components = list(roots.values())
    for component in components:
        ids = [ticket.order_id for ticket in component]
        any_solution = _search(component, candidates_by_id, limit=1)
        if not any_solution:
            for ticket in component:
                others = tuple(sorted(
                    other for other in ids if other != ticket.order_id
                ))
                conflicts[ticket.order_id] = (
                    "no joint same-machine schedule exists for the "
                    "interacting group",
                    others,
                )
            continue
        for ticket in component:
            for candidate in candidates_by_id[ticket.order_id]:
                if _search(
                    component,
                    candidates_by_id,
                    limit=1,
                    required=(
                        ticket.order_id,
                        candidate.start,
                        candidate.end,
                    ),
                ):
                    viable[ticket.order_id].append(candidate)
        for ticket in component:
            if not viable[ticket.order_id]:
                conflicts[ticket.order_id] = (
                    "no candidate supports a complete joint schedule",
                    tuple(
                        sorted(other for other in ids
                               if other != ticket.order_id)
                    ),
                )
                continue
            if _distinct(viable[ticket.order_id]) == 1:
                confirmed[ticket.order_id] = viable[
                    ticket.order_id
                ][0]

    # A template's column order is a property of the template, even for
    # rows that never overlap.  Enforce it after per-component solving so
    # two non-interacting siblings cannot resolve under different orders.
    _enforce_template_consistency(
        tickets, candidates_by_id, viable, confirmed, conflicts
    )

    results = OrderedDict()
    for order_id in order_ids:
        ticket = original[order_id]
        if order_id in conflicts:
            reason, with_ids = conflicts[order_id]
            results[order_id] = Resolution(
                order_id=order_id,
                status="conflict",
                conflict=reason,
                detail=reason,
                source_row=source_rows.get(order_id),
                conflicts_with=with_ids,
            )
            continue
        if order_id in confirmed:
            chosen = confirmed[order_id]
            rows = [
                candidate
                for candidate in candidates_by_id[order_id]
                if candidate.interval == chosen.interval
                and candidate.layout == chosen.layout
            ]
            if not rows:
                rows = [chosen]
            results[order_id] = _resolution_from_candidates(
                order_id,
                rows,
                source_row=source_rows.get(order_id),
            )
            continue
        rows = viable.get(order_id) or candidates_by_id[order_id]
        if not rows:
            error_text = "; ".join(
                "%s" % error for _order, error in errors_by_id[order_id]
            )
            results[order_id] = Resolution(
                order_id=order_id,
                status="conflict",
                conflict="no usable source interpretation",
                detail=error_text or "no usable source interpretation",
                source_row=source_rows.get(order_id),
            )
            continue
        results[order_id] = _resolution_from_candidates(
            order_id,
            rows,
            source_row=source_rows.get(order_id),
        )
    return results


# ---------------------------------------------------------------------------
# Intake over an original ODS
# ---------------------------------------------------------------------------


class _TimeCell:
    __slots__ = ("text",)

    def __init__(self, text):
        self.text = text

    def __repr__(self):
        return "TimeCell(%r)" % self.text


def _order_key(value):
    if isinstance(value, _TimeCell):
        return value.text
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


class IntakeSheet:
    """Single read-only scan of one original ODS sheet.

    Time cells are held as literal text.  This class never chooses
    ``datetime.time`` versus ``datetime.timedelta`` for an original cell.
    """

    def __init__(self, path, sheet_name=None, order_column=0, header_row=None):
        self.path = path
        self.sheet_name = sheet_name
        self.order_column = order_column
        self.header_row = header_row
        self.rows: List[List[Any]] = []
        self._row_by_order: Dict[str, int] = {}
        self._time_types: Dict[Tuple[int, int], str] = {}
        self.read_count = 0
        self._load()

    def _load(self):
        import ezodf

        self.read_count += 1
        book = ezodf.opendoc(self.path)
        sheets = list(book.sheets)
        if not sheets:
            raise ReconcileError(
                "original ODS %r has no readable sheets" % (self.path,)
            )
        if self.sheet_name is None:
            sheet = sheets[0]
        else:
            try:
                sheet = book.sheets[self.sheet_name]
            except KeyError:
                raise ReconcileError(
                    "original ODS %r has no sheet %r"
                    % (self.path, self.sheet_name)
                )
        rows = []
        for row_index in range(sheet.nrows()):
            values = []
            for column_index in range(sheet.ncols()):
                cell = sheet.get_cell((row_index, column_index))
                if cell.value_type == "time":
                    self._time_types[(row_index, column_index)] = "time"
                    values.append(_TimeCell(str(cell.value)))
                else:
                    values.append(cell.value)
            rows.append(values)
        self.rows = rows
        start = 0 if self.header_row is None else self.header_row + 1
        for row_index in range(start, len(rows)):
            if self.order_column >= len(rows[row_index]):
                continue
            key = _order_key(rows[row_index][self.order_column])
            if key in (
                None, "", "order", "order_id", "Order", "Order ID",
                "工单", "原工单", "原工单号",
            ):
                continue
            if key in self._row_by_order:
                raise ReconcileError(
                    "duplicate original order id %r in %s"
                    % (key, self.path)
                )
            self._row_by_order[key] = row_index
        self._book = book

    def row_index(self, order_id):
        key = str(order_id)
        if key not in self._row_by_order:
            raise KeyError(
                "original order id %r is not in %s" % (key, self.path)
            )
        return self._row_by_order[key]

    def order_id_at(self, row_index):
        return _order_key(self.rows[row_index][self.order_column])

    def time_texts(self, order_id, first_cell, second_cell):
        row_index = self.row_index(order_id)
        row = self.rows[row_index]
        first = row[first_cell]
        second = row[second_cell]
        if not isinstance(first, _TimeCell) or not isinstance(
            second, _TimeCell
        ):
            raise ReconcileError(
                "original order %r does not have ODS time cells at "
                "columns %s and %s"
                % (order_id, first_cell, second_cell)
            )
        return first.text, second.text, row_index

    def all_time_texts(self):
        result = {}
        for row_index, row in enumerate(self.rows):
            for column, value in enumerate(row):
                if isinstance(value, _TimeCell):
                    result[(row_index, column)] = value.text
        return result


class IntakeReconciler:
    """Reconcile-once intake with lookup by original work order."""

    def __init__(self, source, sheet_name=None, order_column=0,
                 header_row=None, events=()):
        if isinstance(source, IntakeSheet):
            self.sheet = source
        else:
            self.sheet = IntakeSheet(
                source,
                sheet_name=sheet_name,
                order_column=order_column,
                header_row=header_row,
            )
        self.events = list(events)
        self._tickets: List[Ticket] = []
        self._results = None

    def audit(self, tickets):
        materialised = []
        for ticket in tickets:
            first_text, second_text, row_index = self.sheet.time_texts(
                ticket.order_id, ticket.first_cell, ticket.second_cell
            )
            if ticket.cells:
                if ticket.cells.get(ticket.first_cell) not in (
                    None, first_text
                ):
                    raise ReconcileError(
                        "ticket %s does not match original column %s"
                        % (ticket.order_id, ticket.first_cell)
                    )
                if ticket.cells.get(ticket.second_cell) not in (
                    None, second_text
                ):
                    raise ReconcileError(
                        "ticket %s does not match original column %s"
                        % (ticket.order_id, ticket.second_cell)
                    )
            if self.sheet.order_id_at(row_index) != str(ticket.order_id):
                raise ReconcileError(
                    "cell lookup for %r landed on a different original order"
                    % ticket.order_id
                )
            materialised.append(
                dataclasses.replace(
                    ticket,
                    cells={
                        ticket.first_cell: first_text,
                        ticket.second_cell: second_text,
                    },
                    source_row=row_index,
                )
            )
        self._tickets = materialised
        self._results = reconcile(
            Batch(tickets=materialised, events=self.events)
        )
        return self._results

    def lookup(self, order_id):
        if self._results is None:
            raise RuntimeError("call audit() before lookup()")
        key = str(order_id)
        if key not in self._results:
            return Resolution(
                order_id=key,
                status="unknown-order",
                detail="order id was not in the audited ticket set",
            )
        return self._results[key]

    def all_results(self):
        if self._results is None:
            raise RuntimeError("call audit() before lookup()")
        return self._results

    def witnesses(self, order_id, out_dir, limit=2, prefix=None):
        if self._results is None:
            raise RuntimeError("call audit() before witnesses()")
        batch_witnesses = build_witnesses(
            self._tickets,
            self._results,
            target_order_id=order_id,
            limit=limit,
        )
        return materialize_witnesses(
            out_dir,
            batch_witnesses,
            prefix or str(order_id),
            source=self.sheet,
            tickets=self._tickets,
        )

    def verify_source_unchanged(self):
        if self._results is None:
            raise RuntimeError("call audit() before verification")
        return verify_source_cells(self.sheet, self._tickets)


def verify_source_cells(source_sheet, tickets):
    """Re-open the old table and verify each audited original time cell.

    Lookup is by the recorded original row and order id, never by a
    coincidentally equal number of seconds in another row.
    """
    import ezodf

    book = ezodf.opendoc(source_sheet.path)
    if source_sheet.sheet_name is None:
        sheet = list(book.sheets)[0]
    else:
        sheet = book.sheets[source_sheet.sheet_name]
    checks = []
    for ticket in tickets:
        row_index = source_sheet.row_index(ticket.order_id)
        if _order_key(sheet.get_cell(
            (row_index, source_sheet.order_column)
        ).value) != str(ticket.order_id):
            raise ReconcileError(
                "original row %s no longer carries order %r"
                % (row_index, ticket.order_id)
            )
        expected_first, expected_second, _row = source_sheet.time_texts(
            ticket.order_id, ticket.first_cell, ticket.second_cell
        )
        cells = {}
        for label, column, expected in (
            ("first", ticket.first_cell, expected_first),
            ("second", ticket.second_cell, expected_second),
        ):
            cell = sheet.get_cell((row_index, column))
            if cell.value_type != "time" or cell.value != expected:
                raise ReconcileError(
                    "original time cell changed for order %r at row %s "
                    "column %s" % (ticket.order_id, row_index, column)
                )
            cells[label] = {
                "column": column,
                "value_type": cell.value_type,
                "text": cell.value,
            }
        checks.append(
            {
                "order_id": str(ticket.order_id),
                "source_row": row_index,
                "cells": cells,
            }
        )
    return checks


# ---------------------------------------------------------------------------
# Witnesses
# ---------------------------------------------------------------------------


WITNESS_HEADER = [
    "order_id",
    "start_time",
    "duration",
    "end_iso",
    "layout",
    "start_text",
    "duration_text",
    "source_row",
]


def _usable_tickets(tickets, results):
    return [
        ticket for ticket in tickets
        if results[ticket.order_id].status != "conflict"
        and results[ticket.order_id].candidates
    ]


def build_witnesses(tickets, results, target_order_id=None, limit=2,
                    max_tickets=200, max_steps=50000):
    """Build complete, jointly feasible batch witnesses.

    A unique lookup produces one witness.  An ambiguous lookup produces
    up to *limit* witnesses whose target intervals differ, each
    supporting a different conclusion.  For a large batch only the
    target's actual interaction component (plus template mates) is
    expanded; non-interacting rows are not re-read or re-solved.
    """
    usable = _usable_tickets(tickets, results)
    target = str(target_order_id) if target_order_id is not None else None
    if target is not None:
        if target not in results:
            return []
        if results[target].status == "conflict":
            return []
    if not usable:
        return []

    scoped = False
    if max_tickets is not None and len(usable) > max_tickets:
        # Scope by the original interaction potential, before occupancy
        # pruning.  A hand-over neighbour that removed the target's
        # earlier start must stay in the witness even though the
        # surviving intervals only touch at the boundary.
        scope_candidates = {}
        for ticket in usable:
            rows, _errors = _intrinsic_candidates(ticket)
            scope_candidates[ticket.order_id] = rows
        components = _components(usable, scope_candidates)
        if target is None:
            usable = [
                ticket
                for component in components
                for ticket in component
            ][:max_tickets]
        else:
            target_ticket = next(
                ticket for ticket in usable
                if ticket.order_id == target
            )
            component = next(
                item for item in components
                if target_ticket.order_id in {
                    ticket.order_id for ticket in item
                }
            )
            keep = {ticket.order_id for ticket in component}
            if target_ticket.template_key is not None:
                keep.update(
                    ticket.order_id
                    for ticket in usable
                    if ticket.template_key == target_ticket.template_key
                )
            usable = [ticket for ticket in usable
                      if ticket.order_id in keep]
            scoped = True

    candidates_by_id = {
        ticket.order_id: list(results[ticket.order_id].candidates)
        for ticket in usable
    }

    if target is not None:
        intervals = sorted(
            {(item.start, item.end) for item in candidates_by_id[target]}
        )
    else:
        intervals = [None]

    chosen_solutions = []
    for interval in intervals:
        required = None
        if target is not None:
            required = (target, interval[0], interval[1])
        found = _search(
            usable,
            candidates_by_id,
            limit=1,
            required=required,
            max_steps=max_steps,
        )
        if found:
            chosen_solutions.append(found[0])
        if target is not None and len(chosen_solutions) >= limit:
            break
        if target is None:
            break

    witnesses = []
    for index, chosen in enumerate(chosen_solutions, start=1):
        assignments = tuple(
            chosen[ticket.order_id]
            for ticket in usable
            if ticket.order_id in chosen
        )
        witnesses.append(
            Witness(
                label="witness-%d" % index,
                assignments=assignments,
                target_order_id=target,
                scoped=scoped,
            )
        )
    return witnesses


def _witness_row(candidate):
    start_time = candidate.start.time()
    duration = _dt.timedelta(seconds=candidate.duration_seconds)
    if candidate.layout[0] == START:
        first_text, second_text = (
            candidate.start_text, candidate.duration_text
        )
    else:
        first_text, second_text = (
            candidate.duration_text, candidate.start_text
        )
    return [
        candidate.order_id,
        start_time,
        duration,
        candidate.end.isoformat(),
        "%s/%s" % (candidate.layout[0], candidate.layout[1]),
        first_text,
        second_text,
        candidate.source_row,
    ]


def _inspect_written_time_cells(path, sheet_name, data_rows, header):
    import ezodf

    book = ezodf.opendoc(path)
    sheet = book.sheets[sheet_name]
    cells = {}
    for row in range(1, data_rows + 1):
        for key in ("start_time", "duration"):
            column = header.index(key)
            cell = sheet.get_cell((row, column))
            cells[(row, key)] = {
                "value_type": cell.value_type,
                "text": cell.value,
            }
    return cells


def write_witness_table(path, witness, source=None, tickets=(),
                        sheet_name="witness"):
    """Write one witness through pyexcel-ods3 and verify it.

    The ``start_time`` column is written from a ``datetime.time`` and the
    ``duration`` column from a ``datetime.timedelta``.  Both must be
    ODS ``time`` cells with the exact expected ``PT...S`` text.  The table
    is then reopened through pyexcel-ods3.  If *source* is an
    :class:`IntakeSheet`, every original cell of the supplied tickets is
    re-read by row and order id to prove the old table is unchanged.
    """
    from pyexcel_ods3 import get_data, save_data

    if isinstance(witness, Witness):
        assignments = witness.assignments
    elif isinstance(witness, Candidate):
        assignments = (witness,)
    else:
        assignments = tuple(witness)

    rows = [list(WITNESS_HEADER)]
    for candidate in assignments:
        rows.append(_witness_row(candidate))
    save_data(path, {sheet_name: rows})

    data = get_data(path, library="pyexcel-ods3")
    if sheet_name not in data:
        raise ReconcileError("witness sheet %r was not written" % sheet_name)
    read_rows = list(data[sheet_name])
    if len(read_rows) != len(assignments) + 1:
        raise ReconcileError("witness row count did not survive reopen")
    read_back = []
    for index, (candidate, row) in enumerate(
        zip(assignments, read_rows[1:])
    ):
        if str(row[0]) != str(candidate.order_id):
            raise ReconcileError(
                "witness row %s has order id %r, expected %r; "
                "same seconds in another row must not be used"
                % (index + 1, row[0], candidate.order_id)
            )
        start_value = row[1]
        duration_value = row[2]
        if not isinstance(start_value, _dt.time):
            raise ReconcileError("witness start did not read back as time")
        start_seconds = (
            start_value.hour * 3600
            + start_value.minute * 60
            + start_value.second
        )
        if isinstance(duration_value, _dt.timedelta):
            duration_seconds = int(duration_value.total_seconds())
        elif isinstance(duration_value, _dt.time):
            duration_seconds = (
                duration_value.hour * 3600
                + duration_value.minute * 60
                + duration_value.second
            )
        else:
            raise ReconcileError(
                "witness duration did not read back as a time value"
            )
        expected_start = (
            candidate.start.hour * 3600
            + candidate.start.minute * 60
            + candidate.start.second
        )
        if start_seconds != expected_start:
            raise ReconcileError("witness start seconds changed")
        if duration_seconds != candidate.duration_seconds:
            raise ReconcileError("witness duration seconds changed")
        read_back.append(
            {
                "order_id": str(row[0]),
                "start_seconds": start_seconds,
                "duration_seconds": duration_seconds,
                "start_type": type(start_value).__name__,
                "duration_type": type(duration_value).__name__,
                "source_row": row[7],
            }
        )

    native = _inspect_written_time_cells(
        path, sheet_name, len(assignments), WITNESS_HEADER
    )
    for index, candidate in enumerate(assignments, start=1):
        expected = {
            "start_time": format_pt(
                candidate.start.hour * 3600
                + candidate.start.minute * 60
                + candidate.start.second
            ),
            "duration": format_pt(candidate.duration_seconds),
        }
        for key, text in expected.items():
            cell = native[(index, key)]
            if cell["value_type"] != "time":
                raise ReconcileError(
                    "written witness %s cell is not ODS time" % key
                )
            if cell["text"] != text:
                raise ReconcileError(
                    "written witness %s text is %r, expected %r"
                    % (key, cell["text"], text)
                )

    source_checks = []
    if source is not None:
        source_checks = verify_source_cells(source, list(tickets))

    return {
        "path": path,
        "witness": (
            witness.as_json() if isinstance(witness, Witness)
            else [item.as_json() for item in assignments]
        ),
        "read_back": read_back,
        "written_time_cells": [
            {
                "row": row,
                "column": key,
                "value_type": value["value_type"],
                "text": value["text"],
            }
            for (row, key), value in sorted(native.items())
        ],
        "source_checks": source_checks,
    }


def materialize_witnesses(out_dir, witnesses, prefix, source=None, tickets=()):
    """Write each witness to its own re-openable small ODS file."""
    os.makedirs(out_dir, exist_ok=True)
    artefacts = []
    for index, witness in enumerate(witnesses, start=1):
        path = os.path.join(
            out_dir, "%s-witness-%d.ods" % (prefix, index)
        )
        artefacts.append(
            write_witness_table(
                path, witness, source=source, tickets=tickets
            )
        )
    return artefacts


# ---------------------------------------------------------------------------
# JSON command line
# ---------------------------------------------------------------------------


def _ticket_from_json(item):
    return Ticket(
        order_id=str(item["order_id"]),
        workday=item["workday"],
        machine=str(item["machine"]),
        first_cell=int(item["first_cell"]),
        second_cell=int(item["second_cell"]),
        layouts=tuple(
            tuple(order) for order in item.get("layouts", LEGAL_ORDERS)
        ),
        cells={
            int(key): value for key, value in item.get("cells", {}).items()
        },
        start_range=tuple(item["start_range"])
        if "start_range" in item else None,
        end_range=tuple(item["end_range"]) if "end_range" in item else None,
        template_key=item.get("template_key"),
        fixed_layout=tuple(item["fixed_layout"])
        if "fixed_layout" in item else None,
    )


def _event_from_json(item):
    return BatchEvent(
        machine=str(item["machine"]),
        start=_dt.datetime.fromisoformat(item["start"]),
        end=_dt.datetime.fromisoformat(item["end"]),
        label=item.get("label", ""),
        source=item.get("source", "reference"),
        order_id=item.get("order_id"),
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "Reconcile old pyexcel-ods3 work-order time cells by original "
            "order id."
        )
    )
    parser.add_argument("spec", help="JSON intake specification")
    parser.add_argument("--lookup", help="original order id to answer")
    parser.add_argument(
        "--witness-dir", help="directory for reopenable witness ODS files"
    )
    args = parser.parse_args(argv)

    with open(args.spec, encoding="utf-8") as handle:
        spec = json.load(handle)
    source = spec.get("source")
    if source and not os.path.isabs(source):
        source = os.path.join(
            os.path.dirname(os.path.abspath(args.spec)), source
        )
    tickets = [_ticket_from_json(item) for item in spec["tickets"]]
    events = [_event_from_json(item) for item in spec.get("events", [])]

    if source:
        intake = IntakeReconciler(
            source,
            sheet_name=spec.get("sheet_name"),
            order_column=spec.get("order_column", 0),
            header_row=spec.get("header_row"),
            events=events,
        )
        results = intake.audit(tickets)
        checks = intake.verify_source_unchanged()
    else:
        intake = None
        results = reconcile(Batch(tickets=tickets, events=events))
        checks = []

    payload = {
        "results": [item.as_json() for item in results.values()],
        "source_checks": checks,
    }
    lookup = args.lookup or spec.get("lookup")
    if lookup is not None:
        key = str(lookup)
        if key not in results:
            raise SystemExit("original order %r was not audited" % key)
        payload["lookup"] = results[key].as_json()
        witness_dir = args.witness_dir or spec.get("witness_dir")
        if witness_dir and not os.path.isabs(witness_dir):
            witness_dir = os.path.join(
                os.path.dirname(os.path.abspath(args.spec)), witness_dir
            )
        if witness_dir and results[key].status != "conflict":
            if intake is None:
                raise SystemExit("witness writing requires a source ODS")
            payload["witnesses"] = intake.witnesses(key, witness_dir)
    print(json.dumps(payload, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
