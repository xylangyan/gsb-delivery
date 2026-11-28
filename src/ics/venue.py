"""
Batch-aware venue occupancy and hall-swap arbitration.

This module adds a publication-batch view on top of the ordinary ICS calendar
data.  The front desk and every building submit their appointments as regular
ICS calendars; appointments are identified by ``(source, UID)`` and their venue
is taken from the ``LOCATION`` property.  Hall-change documents ("swap orders")
and arbitration rulings are submitted separately.

Only single appointments whose begin and end both carry an explicit timezone
are tracked.  Every time interval is half-open: it includes its begin instant
but not its end instant.

A swap order is atomic: it can only take effect as a whole document over its
whole declared window and a query can never shorten the window it promises.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import (
    Any,
    Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple, Union,
)

import attr
from attr.validators import in_, instance_of, optional

DIRECT = "DIRECT"
TAKEOVER = "TAKEOVER"

# Verdict codes describing what happened to a single swap document.
INCOMPLETE = "INCOMPLETE"
UNCONTESTED = "UNCONTESTED"
AWAITING_RULING = "AWAITING_RULING"
APPROVED = "APPROVED"
REJECTED = "REJECTED"
PRECONDITION_FAILED = "PRECONDITION_FAILED"

EFFECTIVE_VERDICTS = frozenset((UNCONTESTED, APPROVED))


def _aware_datetime(inst: datetime, name: str) -> datetime:
    if not isinstance(inst, datetime):
        raise TypeError(f"{name} must be a datetime, got {type(inst)!r}")
    if inst.tzinfo is None or inst.utcoffset() is None:
        raise ValueError(f"{name} must carry an explicit timezone")
    return inst


def _overlap(begin1: datetime, end1: datetime,
             begin2: datetime, end2: datetime) -> Optional[Tuple[datetime, datetime]]:
    """Return the half-open intersection of two intervals, or ``None``."""
    begin = max(begin1, begin2)
    end = min(end1, end2)
    if begin < end:
        return begin, end
    return None


@attr.s(frozen=True, slots=True)
class Registration:
    """A single venue reservation parsed from an ICS ``VEVENT``."""

    uid: str = attr.ib(validator=instance_of(str))
    begin: datetime = attr.ib(validator=instance_of(datetime))
    end: datetime = attr.ib(validator=instance_of(datetime))
    hall: str = attr.ib(validator=instance_of(str))
    source: Optional[str] = attr.ib(default=None, validator=optional(instance_of(str)))

    def __attrs_post_init__(self):
        _aware_datetime(self.begin, "begin")
        _aware_datetime(self.end, "end")
        if self.begin >= self.end:
            raise ValueError("registration window must be non-empty and begin < end")

    @property
    def key(self) -> "AppointmentKey":
        return AppointmentKey(self.uid, self.source)


@attr.s(frozen=True, slots=True)
class AppointmentKey:
    """Identity of an appointment: its UID plus the submitting source."""

    uid: str = attr.ib()
    source: Optional[str] = attr.ib(default=None)

    def __str__(self) -> str:
        if self.source is None:
            return self.uid
        return f"{self.source}/{self.uid}"


@attr.s(frozen=True, slots=True)
class Move:
    """One target hall for one appointment inside a swap order."""

    uid: str = attr.ib(validator=instance_of(str))
    hall: str = attr.ib(validator=instance_of(str))
    source: Optional[str] = attr.ib(default=None, validator=optional(instance_of(str)))

    @property
    def key(self) -> AppointmentKey:
        return AppointmentKey(self.uid, self.source)


@attr.s(frozen=True, slots=True)
class Predecessor:
    """
    The version a takeover order expects to build upon for one appointment.

    ``document`` is ``None`` for the original registration, otherwise it is the
    id of the swap document (with the exact ``version``) whose result must cover
    the takeover window in full.
    """

    uid: str = attr.ib(validator=instance_of(str))
    document: Optional[str] = attr.ib(default=None)
    version: Optional[str] = attr.ib(default=None)
    source: Optional[str] = attr.ib(default=None, validator=optional(instance_of(str)))

    @property
    def key(self) -> AppointmentKey:
        return AppointmentKey(self.uid, self.source)

    @property
    def ref(self) -> "VersionRef":
        return VersionRef(self.document, self.version)


@attr.s(frozen=True, slots=True)
class VersionRef:
    """A signed document version; ``document is None`` denotes the registration."""

    document: Optional[str] = attr.ib(default=None)
    version: Optional[str] = attr.ib(default=None)

    def __str__(self) -> str:
        if self.document is None:
            return "ORIGINAL"
        return f"{self.document}@{self.version}"


REGISTRATION_REF = VersionRef(None, None)


@attr.s(frozen=True, slots=True)
class SwitchLine:
    """
    A hall-change document ("换厅单").

    A direct swap (``kind=DIRECT``) builds on the original registrations.
    A takeover swap (``kind=TAKEOVER``) only takes effect when every declared
    :class:`Predecessor` version covers its whole window.
    """

    document: str = attr.ib(validator=instance_of(str))
    version: str = attr.ib(validator=instance_of(str))
    kind: str = attr.ib(default=DIRECT, validator=in_((DIRECT, TAKEOVER)))
    begin: Optional[datetime] = attr.ib(default=None)
    end: Optional[datetime] = attr.ib(default=None)
    moves: Tuple[Move, ...] = attr.ib(default=(), converter=tuple)
    predecessors: Tuple[Predecessor, ...] = attr.ib(default=(), converter=tuple)
    declared_complete: bool = attr.ib(default=True)

    @document.validator
    def _check_document(self, attribute, value):
        if not value:
            raise ValueError("document id must not be empty")

    @version.validator
    def _check_version(self, attribute, value):
        if not value:
            raise ValueError("document version must not be empty")

    @classmethod
    def direct(cls, document: str, version: str, begin: datetime, end: datetime,
               moves: Sequence[Move], *, complete: bool = True) -> "SwitchLine":
        return cls(document, version, DIRECT, begin, end, tuple(moves), (), complete)

    @classmethod
    def takeover(cls, document: str, version: str, begin: datetime, end: datetime,
                 moves: Sequence[Move], predecessors: Sequence[Predecessor],
                 *, complete: bool = True) -> "SwitchLine":
        return cls(document, version, TAKEOVER, begin, end,
                   tuple(moves), tuple(predecessors), complete)

    @property
    def ref(self) -> VersionRef:
        return VersionRef(self.document, self.version)

    @property
    def window(self) -> Optional[Tuple[datetime, datetime]]:
        if self.begin is None or self.end is None:
            return None
        return self.begin, self.end

    @property
    def is_complete(self) -> bool:
        """Whether every condition required for participation is present."""
        if not self.declared_complete:
            return False
        if self.begin is None or self.end is None:
            return False
        if self.begin.tzinfo is None or self.end.tzinfo is None:
            return False
        if self.begin >= self.end:
            return False
        if not self.moves or any(not move.hall for move in self.moves):
            return False
        if len({move.key for move in self.moves}) != len(self.moves):
            return False
        if self.kind == TAKEOVER:
            move_keys = {move.key for move in self.moves}
            pred_keys = {pred.key for pred in self.predecessors}
            if pred_keys != move_keys:
                return False
        elif self.predecessors:
            return False
        return True

    def target_hall(self, key: AppointmentKey) -> Optional[str]:
        for move in self.moves:
            if move.key == key or (
                move.source is None and move.uid == key.uid
            ):
                return move.hall
        return None

    def touches(self, key: AppointmentKey) -> bool:
        return any(
            move.key == key or (move.source is None and move.uid == key.uid)
            for move in self.moves
        )


@attr.s(frozen=True, slots=True)
class Ruling:
    """
    An arbitration ruling for one connected group of rival documents.

    ``items`` lists the exact signed versions of every document in the group and
    ``approved`` names the whole documents that may take effect together;
    every other document stays ineffective under this ruling.
    """

    name: str = attr.ib(validator=instance_of(str))
    items: Tuple[VersionRef, ...] = attr.ib(converter=tuple)
    approved: FrozenSet[str] = attr.ib(converter=frozenset)

    @classmethod
    def create(cls, name: str, items: Iterable[Tuple[str, str]],
               approved: Iterable[str]) -> "Ruling":
        return cls(name, tuple(VersionRef(doc, ver) for doc, ver in items),
                   frozenset(approved))

    @property
    def signature(self) -> FrozenSet[VersionRef]:
        return frozenset(self.items)


@attr.s(frozen=True, slots=True)
class _Segment:
    begin: datetime = attr.ib()
    end: datetime = attr.ib()
    holder: VersionRef = attr.ib()


@attr.s(frozen=True, slots=True)
class Occupancy:
    """One appointment's effective venue over one half-open time slice."""

    source: Optional[str] = attr.ib()
    uid: str = attr.ib()
    hall: str = attr.ib()
    begin: datetime = attr.ib()
    end: datetime = attr.ib()
    basis: Tuple[VersionRef, ...] = attr.ib(converter=tuple)

    @property
    def key(self) -> AppointmentKey:
        return AppointmentKey(self.uid, self.source)


@attr.s(frozen=True, slots=True)
class Conflict:
    """Several appointments occupying the same hall on the same slice."""

    hall: str = attr.ib()
    begin: datetime = attr.ib()
    end: datetime = attr.ib()
    occupants: Tuple[AppointmentKey, ...] = attr.ib(converter=tuple)
    basis: Tuple[VersionRef, ...] = attr.ib(converter=tuple)


@attr.s(frozen=True, slots=True)
class LineVerdict:
    """The engine's decision on one swap document, with human-readable detail."""

    document: str = attr.ib()
    version: str = attr.ib()
    kind: str = attr.ib()
    code: str = attr.ib()
    effective: bool = attr.ib()
    detail: Optional[str] = attr.ib(default=None)
    ruling: Optional[str] = attr.ib(default=None)
    group: Tuple[VersionRef, ...] = attr.ib(default=(), converter=tuple)


@attr.s(frozen=True, slots=True)
class GroupReport:
    """One connected rivalry group and how it was (or wasn't) arbitrated."""

    step: str = attr.ib()
    members: Tuple[VersionRef, ...] = attr.ib(converter=tuple)
    ruling: Optional[str] = attr.ib(default=None)
    approved: Tuple[str, ...] = attr.ib(default=(), converter=tuple)
    stale_rulings: Tuple[str, ...] = attr.ib(default=(), converter=tuple)

    @property
    def signature(self) -> FrozenSet[VersionRef]:
        return frozenset(self.members)


@attr.s(frozen=True, slots=True)
class VenueReport:
    """Result of one occupancy/conflict query on one sealed batch."""

    batch_index: int = attr.ib()
    occupancies: Tuple[Occupancy, ...] = attr.ib(converter=tuple)
    conflicts: Tuple[Conflict, ...] = attr.ib(converter=tuple)
    evidence: Tuple[LineVerdict, ...] = attr.ib(converter=tuple)
    groups: Tuple[GroupReport, ...] = attr.ib(converter=tuple)


class BatchView:
    """An immutable snapshot of everything known when one batch was sealed."""

    def __init__(self, index: int,
                 registrations: Sequence[Registration],
                 lines: Sequence[SwitchLine],
                 rulings: Sequence[Ruling],
                 segments: Dict[AppointmentKey, Tuple[_Segment, ...]],
                 verdicts: Dict[str, LineVerdict],
                 groups: Sequence[GroupReport]):
        self.index = index
        self.registrations: Tuple[Registration, ...] = tuple(registrations)
        self.lines: Tuple[SwitchLine, ...] = tuple(lines)
        self.rulings: Tuple[Ruling, ...] = tuple(rulings)
        self._segments = {key: tuple(segs) for key, segs in segments.items()}
        self._verdicts = dict(verdicts)
        self.groups: Tuple[GroupReport, ...] = tuple(groups)

    @property
    def verdicts(self) -> Tuple[LineVerdict, ...]:
        return tuple(self._verdicts[key] for key in sorted(self._verdicts))

    def line(self, document: str) -> Optional[SwitchLine]:
        for line in self.lines:
            if line.document == document:
                return line
        return None

    def verdict(self, document: str) -> Optional[LineVerdict]:
        return self._verdicts.get(document)


def _union_find_groups(nodes: Sequence[SwitchLine],
                       rivals) -> List[List[SwitchLine]]:
    parent = {line.document: line.document for line in nodes}

    def find(doc):
        while parent[doc] != doc:
            parent[doc] = parent[parent[doc]]
            doc = parent[doc]
        return doc

    def union(a, b):
        root_a, root_b = find(a), find(b)
        if root_a != root_b:
            parent[root_b] = root_a

    for i, first in enumerate(nodes):
        for second in nodes[i + 1:]:
            if rivals(first, second):
                union(first.document, second.document)

    buckets: Dict[str, List[SwitchLine]] = {}
    for line in nodes:
        buckets.setdefault(find(line.document), []).append(line)
    return [sorted(bucket, key=lambda line: line.document)
            for bucket in buckets.values()]


def _evaluate(registrations: Sequence[Registration],
              lines: Sequence[SwitchLine],
              rulings: Sequence[Ruling]
              ) -> Tuple[Dict[AppointmentKey, Tuple[_Segment, ...]],
                         Dict[str, LineVerdict],
                         List[GroupReport]]:
    reg_by_key = {reg.key: reg for reg in registrations}
    segments: Dict[AppointmentKey, List[_Segment]] = {
        reg.key: [_Segment(reg.begin, reg.end, REGISTRATION_REF)]
        for reg in registrations
    }
    verdicts: Dict[str, LineVerdict] = {}
    groups: List[GroupReport] = []

    def resolve(move: Move) -> Optional[AppointmentKey]:
        if move.source is not None:
            key = move.key
            return key if key in reg_by_key else None
        matches = [reg.key for reg in registrations if reg.uid == move.uid]
        return matches[0] if len(matches) == 1 else None

    def rivals(first: SwitchLine, second: SwitchLine) -> bool:
        window1, window2 = first.window, second.window
        if window1 is None or window2 is None:
            return False
        if _overlap(*window1, *window2) is None:
            return False
        return any(
            first.touches(key) and second.touches(key)
            for key in reg_by_key
        )

    def match_ruling(component: Sequence[SwitchLine]
                     ) -> Tuple[Optional[Ruling], List[str]]:
        signature = frozenset(line.ref for line in component)
        documents = {line.document for line in component}
        matched = None
        stale: List[str] = []
        for ruling in rulings:
            if ruling.signature == signature:
                matched = ruling
            elif documents & {item.document for item in ruling.items}:
                stale.append(ruling.name)
        return matched, stale

    def apply(line: SwitchLine) -> None:
        for move in line.moves:
            key = resolve(move)
            if key is None:
                continue
            segments.setdefault(key, []).append(
                _Segment(line.begin, line.end, line.ref))

    def effective_holder(key: AppointmentKey, instant: datetime
                         ) -> Optional[VersionRef]:
        covering = [seg for seg in segments.get(key, ())
                    if seg.begin <= instant < seg.end]
        if not covering:
            return None
        covering.sort(key=lambda seg: (seg.begin, seg.holder.document or ""))
        return covering[-1].holder

    def precondition_ok(line: SwitchLine) -> Optional[str]:
        for pred in line.predecessors:
            key = pred.key if pred.source is not None else next(
                (reg.key for reg in registrations if reg.uid == pred.uid), None)
            if key is None or key not in segments:
                return f"appointment {pred.uid} has no registration"
            boundaries = {line.begin, line.end}
            for seg in segments[key]:
                piece = _overlap(line.begin, line.end, seg.begin, seg.end)
                if piece is not None:
                    boundaries.add(piece[0])
                    boundaries.add(piece[1])
            timeline = sorted(boundaries)
            for slice_begin, slice_end in zip(timeline, timeline[1:]):
                holder = effective_holder(key, slice_begin)
                if holder is None:
                    return (f"predecessor {pred.ref} of {pred.uid} does not "
                            f"cover the whole window from {slice_begin}")
                if holder != pred.ref:
                    return (f"predecessor {pred.ref} of {pred.uid} does not "
                            f"cover the whole window: {holder} holds {pred.uid} "
                            f"at {slice_begin}, expected {pred.ref}")
        return None

    def run_step(step: str, candidates: Sequence[SwitchLine]) -> None:
        complete = [line for line in candidates if line.is_complete]
        for line in candidates:
            if not line.is_complete:
                verdicts[line.document] = LineVerdict(
                    line.document, line.version, line.kind,
                    INCOMPLETE, False, "required information is missing")

        components = _union_find_groups(
            sorted(complete, key=lambda item: item.document), rivals)
        components.sort(key=lambda component: component[0].document)
        for component in components:
            signature = tuple(line.ref for line in component)
            if len(component) == 1:
                line = component[0]
                if line.kind == TAKEOVER:
                    failure = precondition_ok(line)
                    if failure is not None:
                        verdicts[line.document] = LineVerdict(
                            line.document, line.version, line.kind,
                            PRECONDITION_FAILED, False, failure,
                            group=signature)
                        continue
                apply(line)
                verdicts[line.document] = LineVerdict(
                    line.document, line.version, line.kind,
                    UNCONTESTED, True, "no rival document in this step",
                    group=signature)
                groups.append(GroupReport(step, signature))
                continue

            ruling, stale = match_ruling(component)
            if ruling is None:
                for line in component:
                    detail = "group awaits arbitration"
                    if stale:
                        detail += "; stale ruling(s): " + ", ".join(stale)
                    verdicts[line.document] = LineVerdict(
                        line.document, line.version, line.kind,
                        AWAITING_RULING, False, detail, group=signature)
                groups.append(GroupReport(step, signature, stale_rulings=tuple(stale)))
                continue

            groups.append(GroupReport(
                step, signature, ruling=ruling.name,
                approved=tuple(sorted(ruling.approved)),
                stale_rulings=tuple(stale)))
            for line in sorted(component, key=lambda item: item.document):
                if line.document not in ruling.approved:
                    verdicts[line.document] = LineVerdict(
                        line.document, line.version, line.kind,
                        REJECTED, False,
                        f"not approved by ruling {ruling.name}",
                        ruling=ruling.name, group=signature)
                    continue
                if line.kind == TAKEOVER:
                    failure = precondition_ok(line)
                    if failure is not None:
                        verdicts[line.document] = LineVerdict(
                            line.document, line.version, line.kind,
                            PRECONDITION_FAILED, False, failure,
                            ruling=ruling.name, group=signature)
                        continue
                apply(line)
                verdicts[line.document] = LineVerdict(
                    line.document, line.version, line.kind,
                    APPROVED, True,
                    f"approved as a whole by ruling {ruling.name}",
                    ruling=ruling.name, group=signature)

    direct_lines = [line for line in lines if line.kind == DIRECT]
    takeover_lines = [line for line in lines if line.kind == TAKEOVER]
    run_step(DIRECT, direct_lines)
    run_step(TAKEOVER, takeover_lines)

    frozen_segments = {
        key: tuple(sorted(value, key=lambda seg: (seg.begin, seg.end,
                                                  seg.holder.document or "")))
        for key, value in segments.items()
    }
    return frozen_segments, verdicts, groups


class VenueLedger:
    """
    Collects ICS registrations, swap documents and rulings, seal immutable
    publication batches and answers occupancy/conflict queries per batch.
    """

    def __init__(self):
        self._registrations: Dict[AppointmentKey, Registration] = {}
        self._lines: Dict[str, SwitchLine] = {}
        self._rulings: List[Ruling] = []
        self.batches: List[BatchView] = []
        self.ignored_events: List[Tuple[Optional[str], str, str]] = []

    # ------------------------------------------------------------------ inputs
    def add_registration(self, registration: Registration) -> None:
        self._registrations[registration.key] = registration

    def import_calendar(self, calendar: Any, source: Optional[str] = None
                        ) -> Tuple[Registration, ...]:
        registrations = []
        for event in calendar.events:
            if event.begin is None or event.end is None:
                self.ignored_events.append((source, event.uid, "no begin/end"))
                continue
            if event.begin.tzinfo is None or event.end.tzinfo is None:
                self.ignored_events.append(
                    (source, event.uid, "begin/end without explicit timezone"))
                continue
            if not event.location:
                self.ignored_events.append((source, event.uid, "no LOCATION"))
                continue
            registration = Registration(
                event.uid, event.begin, event.end, event.location, source)
            self.add_registration(registration)
            registrations.append(registration)
        return tuple(registrations)

    def import_ics(self, data: Union[str, Any], source: Optional[str] = None
                   ) -> Tuple[Registration, ...]:
        if isinstance(data, str):
            from ics.icalendar import Calendar

            data = Calendar(imports=data)
        return self.import_calendar(data, source)

    def submit_line(self, line: SwitchLine) -> None:
        self._lines[line.document] = line

    def submit_ruling(self, ruling: Ruling) -> None:
        self._rulings.append(ruling)

    # ------------------------------------------------------------------ batches
    def seal_batch(self) -> BatchView:
        registrations = tuple(sorted(
            self._registrations.values(),
            key=lambda reg: (reg.source or "", reg.uid)))
        lines = tuple(self._lines[doc] for doc in sorted(self._lines))
        rulings = tuple(self._rulings)
        segments, verdicts, groups = _evaluate(registrations, lines, rulings)
        view = BatchView(len(self.batches), registrations, lines, rulings,
                         segments, verdicts, groups)
        self.batches.append(view)
        return view

    @property
    def latest(self) -> BatchView:
        if not self.batches:
            raise ValueError("no batch has been sealed yet")
        return self.batches[-1]

    def batch(self, index: int) -> BatchView:
        return self.batches[index]

    # ------------------------------------------------------------------ queries
    def query(self, begin: datetime, end: Optional[datetime] = None, *,
              hall: Optional[str] = None,
              batch: Optional[BatchView] = None) -> VenueReport:
        view = batch or self.latest
        if end is None:
            return self._query_instant(view, begin, hall)
        if begin >= end:
            raise ValueError("query window must be begin < end")
        return self._query_window(view, begin, end, hall)

    def occupancy_at(self, instant: datetime, *, hall: Optional[str] = None,
                     batch: Optional[BatchView] = None
                     ) -> Tuple[Occupancy, ...]:
        return self.query(instant, hall=hall, batch=batch).occupancies

    def conflicts_at(self, instant: datetime, *, hall: Optional[str] = None,
                     batch: Optional[BatchView] = None
                     ) -> Tuple[Conflict, ...]:
        return self.query(instant, hall=hall, batch=batch).conflicts

    def occupancy_during(self, begin: datetime, end: datetime, *,
                         hall: Optional[str] = None,
                         batch: Optional[BatchView] = None
                         ) -> Tuple[Occupancy, ...]:
        return self.query(begin, end, hall=hall, batch=batch).occupancies

    def conflicts_during(self, begin: datetime, end: datetime, *,
                         hall: Optional[str] = None,
                         batch: Optional[BatchView] = None
                         ) -> Tuple[Conflict, ...]:
        return self.query(begin, end, hall=hall, batch=batch).conflicts

    def _line_by_ref(self, view: BatchView, ref: VersionRef
                     ) -> Optional[SwitchLine]:
        if ref.document is None:
            return None
        line = view.line(ref.document)
        if line is not None and line.version == ref.version:
            return line
        return None

    def _occupancy_slices(self, view: BatchView, registration: Registration,
                          begin: datetime, end: datetime
                          ) -> List[Occupancy]:
        key = registration.key
        covered = _overlap(begin, end, registration.begin, registration.end)
        if covered is None:
            return []
        window_begin, window_end = covered
        raw = view._segments.get(key, ())
        boundaries = {window_begin, window_end}
        for seg in raw:
            piece = _overlap(window_begin, window_end, seg.begin, seg.end)
            if piece is not None:
                boundaries.add(piece[0])
                boundaries.add(piece[1])
        timeline = sorted(boundaries)
        slices: List[Occupancy] = []
        for slice_begin, slice_end in zip(timeline, timeline[1:]):
            middle = slice_begin
            covering = sorted(
                (seg for seg in raw
                 if seg.begin <= middle < seg.end),
                key=lambda seg: (seg.begin, seg.holder.document or ""))
            current_hall = registration.hall
            basis: List[VersionRef] = [REGISTRATION_REF]
            for seg in covering:
                line = self._line_by_ref(view, seg.holder)
                if line is None:
                    continue
                target = line.target_hall(key)
                if target is not None:
                    current_hall = target
                    basis.append(seg.holder)
            slices.append(Occupancy(
                registration.source, registration.uid, current_hall,
                slice_begin, slice_end, tuple(basis)))
        merged: List[Occupancy] = []
        for occupancy in slices:
            if (merged and merged[-1].hall == occupancy.hall
                    and merged[-1].end == occupancy.begin
                    and merged[-1].basis == occupancy.basis
                    and merged[-1].key == occupancy.key):
                merged[-1] = attr.evolve(merged[-1], end=occupancy.end)
            else:
                merged.append(occupancy)
        return merged

    def _query_window(self, view: BatchView, begin: datetime, end: datetime,
                      hall_filter: Optional[str]) -> VenueReport:
        occupancies: List[Occupancy] = []
        for registration in view.registrations:
            if _overlap(begin, end, registration.begin, registration.end) is None:
                continue
            for occupancy in self._occupancy_slices(view, registration, begin, end):
                if hall_filter is None or occupancy.hall == hall_filter:
                    occupancies.append(occupancy)
        conflicts = self._conflicts(view, occupancies)
        evidence, groups = self._evidence(view, begin, end)
        return VenueReport(view.index, tuple(sorted(
            occupancies,
            key=lambda item: (item.hall, item.begin, item.source or "", item.uid))),
            tuple(conflicts), tuple(evidence), tuple(groups))

    def _query_instant(self, view: BatchView, instant: datetime,
                       hall_filter: Optional[str]) -> VenueReport:
        occupancies: List[Occupancy] = []
        for registration in view.registrations:
            if not registration.begin <= instant < registration.end:
                continue
            slices = self._occupancy_slices(
                view, registration, instant, registration.end)
            for occupancy in slices:
                if occupancy.begin <= instant < occupancy.end:
                    if hall_filter is None or occupancy.hall == hall_filter:
                        occupancies.append(occupancy)
                    break
        conflicts = self._conflicts(view, occupancies)
        evidence, groups = self._evidence(
            view, instant, instant + timedelta(microseconds=1))
        return VenueReport(view.index, tuple(sorted(
            occupancies,
            key=lambda item: (item.hall, item.source or "", item.uid))),
            tuple(conflicts), tuple(evidence), tuple(groups))

    def _conflicts(self, view: BatchView,
                   occupancies: Sequence[Occupancy]) -> List[Conflict]:
        by_hall: Dict[str, List[Occupancy]] = {}
        for occupancy in occupancies:
            by_hall.setdefault(occupancy.hall, []).append(occupancy)
        conflicts: List[Conflict] = []
        for hall in sorted(by_hall):
            boundaries = set()
            for occupancy in by_hall[hall]:
                boundaries.add(occupancy.begin)
                boundaries.add(occupancy.end)
            timeline = sorted(boundaries)
            for slice_begin, slice_end in zip(timeline, timeline[1:]):
                active = [occupancy for occupancy in by_hall[hall]
                          if occupancy.begin <= slice_begin < occupancy.end]
                if len(active) < 2:
                    continue
                keys = tuple(sorted((occupancy.key for occupancy in active),
                                    key=lambda key: (key.source or "", key.uid)))
                basis = tuple(sorted(
                    {ref for occupancy in active for ref in occupancy.basis},
                    key=lambda ref: (ref.document or "", ref.version or "")))
                conflict = Conflict(hall, slice_begin, slice_end, keys, basis)
                if (conflicts and conflicts[-1].hall == hall
                        and conflicts[-1].end == slice_begin
                        and conflicts[-1].occupants == conflict.occupants
                        and conflicts[-1].basis == conflict.basis):
                    conflicts[-1] = attr.evolve(conflicts[-1], end=slice_end)
                else:
                    conflicts.append(conflict)
        return conflicts

    def _evidence(self, view: BatchView, begin: datetime,
                  end: datetime) -> Tuple[List[LineVerdict], List[GroupReport]]:
        def window_intersects(line: SwitchLine) -> bool:
            window = line.window
            if window is None:
                return False
            return _overlap(begin, end, *window) is not None

        selected = {line.document for line in view.lines
                    if window_intersects(line)}
        # expand to every document connected through rivalry groups ...
        groups = [group for group in view.groups
                  if any(member.document in selected for member in group.members)]
        changed = True
        while changed:
            changed = False
            for group in view.groups:
                if any(member.document in selected for member in group.members):
                    if group not in groups:
                        groups.append(group)
                    for member in group.members:
                        if member.document not in selected:
                            selected.add(member.document)
                            changed = True
        # ... and through takeover predecessor chains
        pending = list(selected)
        while pending:
            document = pending.pop()
            line = view.line(document)
            if line is None:
                continue
            for pred in line.predecessors:
                if pred.document is not None and pred.document not in selected:
                    selected.add(pred.document)
                    pending.append(pred.document)
        # predecessors may pull in further rivalry groups
        for group in view.groups:
            if any(member.document in selected for member in group.members):
                if group not in groups:
                    groups.append(group)
                selected.update(member.document for member in group.members)
        evidence = [view.verdict(document) for document in sorted(selected)]
        return [item for item in evidence if item is not None], groups
