"""
Reconstruction of the actual on-site attendance (attendance worksheet) from a shared
iCalendar that mixes several kinds of blocks.

Not every block marked as busy counts as working time:

* confirmed events (``STATUS:CONFIRMED``) prove actual presence,
* tentative events (``STATUS:TENTATIVE`` or without an explicit status) are only
  pre-booked slots that still need confirmation and are listed for review without
  adding any working time,
* approved leaves do not count by themselves either, but may retract the coverage
  provided by specific confirmed events they refer to.

A leave only retracts coverage of the confirmed events it explicitly refers to
(through the iCalendar ``RELATED-TO`` property); the same time range covered by
another, unreferenced confirmation still proves presence. A leave referring to an
event that does not exist (or that never intersects the leave) can't retract
anything and is reported as a relation lacking evidence instead of being silently
applied.
"""
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import urlparse

import attr
from attr.validators import instance_of

from ics.attendee import Attendee
from ics.contentline import ContentLine
from ics.event import Event
from ics.timespan import EventTimespan, Timespan

RELATION_PROPERTY = "RELATED-TO"
RELATION_PARAM = "RELTYPE"

CONFIRMED_STATUS = "CONFIRMED"
TENTATIVE_STATUS = "TENTATIVE"
CANCELLED_STATUS = "CANCELLED"

DEFAULT_LEAVE_RELATION_TYPES = ("LEAVE",)
DEFAULT_TENTATIVE_STATUSES = (None, TENTATIVE_STATUS)

__all__ = [
    "AttendanceReport",
    "AttendanceSegment",
    "AttendanceStatus",
    "Deduction",
    "MissingRelation",
    "PersonAttendance",
    "TentativeSlot",
    "add_leave_relation",
    "attendance_report",
    "classify_event",
    "event_person_ids",
    "normalize_person_id",
    "relation_targets",
]


class AttendanceStatus:
    """Classification of a calendar event for attendance accounting."""

    CONFIRMED = "confirmed"
    TENTATIVE = "tentative"
    LEAVE = "leave"
    IGNORED = "ignored"


def person_id_from_attendee(attendee: Attendee) -> str:
    """Extract the stable identifier (the mail address) of an attendee."""
    email = attendee.email
    if isinstance(email, str):
        return email
    return email.path or email.geturl()


def normalize_person_id(person: str) -> str:
    """Normalize a person identifier, stripping a possible ``mailto:`` prefix."""
    parsed = urlparse(person)
    if parsed.scheme:
        return parsed.path or person
    return person


def event_person_ids(event: Event) -> List[str]:
    """Collect the normalized identifiers of all event attendees."""
    return [normalize_person_id(person_id_from_attendee(a)) for a in event.attendees]


def relation_targets(event: Event) -> List[str]:
    """Return the uids referenced by the event's ``RELATED-TO`` lines."""
    return [line.value for line in event.extra[RELATION_PROPERTY]]


def _relation_types(event: Event) -> Tuple[Optional[str], ...]:
    return tuple(
        (line.params.get(RELATION_PARAM) or [None])[0]
        for line in event.extra[RELATION_PROPERTY]
    )


def classify_event(
    event: Event,
    leave_relation_types: Sequence[str] = DEFAULT_LEAVE_RELATION_TYPES,
    tentative_statuses: Sequence[Optional[str]] = DEFAULT_TENTATIVE_STATUSES,
) -> str:
    """Classify an event as ``confirmed``, ``tentative``, ``leave`` or ``ignored``.

    An event is recognized as a leave when it carries a ``RELATED-TO`` line whose
    explicit ``RELTYPE`` parameter is one of `leave_relation_types` (default
    ``LEAVE``). A bare ``RELATED-TO`` line defaults to the iCalendar ``PARENT``
    relation and therefore does not count as a leave. Confirmed events always count
    as presence evidence, even when they relate to other events.
    """
    has_leave_relation = any(
        reltype in leave_relation_types for reltype in _relation_types(event)
    )
    if event.status == CONFIRMED_STATUS:
        return AttendanceStatus.CONFIRMED
    if has_leave_relation and event.status != CANCELLED_STATUS:
        return AttendanceStatus.LEAVE
    if event.status in tentative_statuses:
        return AttendanceStatus.TENTATIVE
    return AttendanceStatus.IGNORED


@attr.s(frozen=True, slots=True)
class Deduction:
    """A concrete coverage deduction: one leave retracting one confirmed event."""

    leave: Event = attr.ib(validator=instance_of(Event))
    target: Event = attr.ib(validator=instance_of(Event))
    target_uid: str = attr.ib(validator=instance_of(str))
    timespan: EventTimespan = attr.ib(validator=instance_of(EventTimespan))

    @property
    def duration(self) -> timedelta:
        return self.timespan.get_effective_duration()


@attr.s(frozen=True, slots=True)
class MissingRelation:
    """A leave relation that can't retract anything because it lacks evidence."""

    leave: Event = attr.ib(validator=instance_of(Event))
    target_uid: str = attr.ib(validator=instance_of(str))
    reason: str = attr.ib(validator=instance_of(str))


@attr.s(frozen=True, slots=True)
class AttendanceSegment:
    """One maximal time range of actual presence and the events proving it.

    Deductions are the holes *between* these segments; every deduction that was
    actually applied is collected on :class:`PersonAttendance`, each one pointing at
    the leave and the original confirmed event involved.
    """

    begin: datetime = attr.ib(validator=instance_of(datetime))
    end: datetime = attr.ib(validator=instance_of(datetime))
    evidence: Tuple[Event, ...] = attr.ib(converter=tuple)

    @property
    def duration(self) -> timedelta:
        return self.end - self.begin

    def as_timespan(self) -> EventTimespan:
        return EventTimespan(self.begin, self.end)


@attr.s(frozen=True, slots=True)
class TentativeSlot:
    """A pre-booked, not yet confirmed time range listed for review only."""

    event: Event = attr.ib(validator=instance_of(Event))
    timespan: EventTimespan = attr.ib(validator=instance_of(EventTimespan))

    @property
    def begin(self) -> datetime:
        return self.timespan.begin_time

    @property
    def end(self) -> datetime:
        return self.timespan.get_effective_end()

    @property
    def duration(self) -> timedelta:
        return self.timespan.get_effective_duration()


class _Coverage(NamedTuple):
    begin: datetime
    end: datetime
    evidence: Tuple[Event, ...]


def _intersection(begin: datetime, end: datetime, timespan: Timespan):
    other_begin = timespan.get_begin()
    other_end = timespan.get_effective_end()
    if other_begin is None or other_end is None:
        return None
    new_begin = max(begin, other_begin)
    new_end = min(end, other_end)
    if new_begin < new_end:
        return new_begin, new_end
    return None


def _subtract(
    begin: datetime, end: datetime, cuts: Sequence[Timespan]
) -> List[Tuple[datetime, datetime]]:
    """Subtract the union of `cuts` from the half-open range ``[begin, end)``."""
    remaining = [(begin, end)]
    for cut in cuts:
        cut_begin = cut.get_begin()
        cut_end = cut.get_effective_end()
        if cut_begin is None or cut_end is None:
            continue
        updated: List[Tuple[datetime, datetime]] = []
        for part_begin, part_end in remaining:
            if cut_end <= part_begin or cut_begin >= part_end:
                updated.append((part_begin, part_end))
                continue
            if cut_begin > part_begin:
                updated.append((part_begin, min(cut_begin, part_end)))
            if cut_end < part_end:
                updated.append((max(cut_end, part_begin), part_end))
        remaining = updated
    return [part for part in remaining if part[0] < part[1]]


def _union_evidence(*groups: Tuple[Event, ...]) -> Tuple[Event, ...]:
    evidence: List[Event] = []
    seen = set()
    for group in groups:
        for event in group:
            if event.uid not in seen:
                seen.add(event.uid)
                evidence.append(event)
    return tuple(evidence)


def _merge_coverage(parts: Iterable[_Coverage]) -> List[_Coverage]:
    """Merge adjacent/overlapping coverage parts, unioning their evidence."""
    ordered = sorted(parts, key=lambda part: part.begin)
    merged: List[_Coverage] = []
    for part in ordered:
        if merged and part.begin <= merged[-1].end:
            last = merged[-1]
            merged[-1] = _Coverage(
                last.begin,
                max(last.end, part.end),
                _union_evidence(last.evidence, part.evidence),
            )
        else:
            merged.append(part)
    return merged


@attr.s(frozen=True, slots=True)
class PersonAttendance:
    """Attendance worksheet for one person inside one query window."""

    person: str = attr.ib(validator=instance_of(str))
    window: EventTimespan = attr.ib(validator=instance_of(EventTimespan))
    segments: Tuple[AttendanceSegment, ...] = attr.ib(converter=tuple)
    deductions: Tuple[Deduction, ...] = attr.ib(converter=tuple)
    tentative: Tuple[TentativeSlot, ...] = attr.ib(converter=tuple)
    missing_relations: Tuple[MissingRelation, ...] = attr.ib(converter=tuple)

    @property
    def total_duration(self) -> timedelta:
        """Total actual on-site duration; tentative slots are not included."""
        total = timedelta()
        for segment in self.segments:
            total += segment.duration
        return total

    @property
    def total_minutes(self) -> float:
        return self.total_duration.total_seconds() / 60

    def timeline(self) -> List[AttendanceSegment]:
        """The attendance segments in chronological order (plain timeline reading)."""
        return sorted(self.segments, key=lambda segment: segment.begin)


@attr.s(frozen=True, slots=True)
class AttendanceReport:
    """Attendance worksheets for all persons found in the queried calendar data."""

    window: EventTimespan = attr.ib(validator=instance_of(EventTimespan))
    persons: Tuple[PersonAttendance, ...] = attr.ib(converter=tuple)

    def __iter__(self):
        return iter(self.persons)

    def __len__(self) -> int:
        return len(self.persons)

    def for_person(self, person: str) -> Optional[PersonAttendance]:
        person = normalize_person_id(person)
        for result in self.persons:
            if result.person == person:
                return result
        return None

    @property
    def missing_relations(self) -> Tuple[MissingRelation, ...]:
        return tuple(
            relation
            for result in self.persons
            for relation in result.missing_relations
        )


def _normalize_timespan(timespan: Timespan, normalization) -> EventTimespan:
    if normalization is not None:
        timespan = normalization.normalize(timespan)
    return timespan


def _dedupe_missing(missing: List[MissingRelation]) -> List[MissingRelation]:
    seen = set()
    unique: List[MissingRelation] = []
    for relation in missing:
        key = (relation.leave.uid, relation.target_uid, relation.reason)
        if key not in seen:
            seen.add(key)
            unique.append(relation)
    return unique


def attendance_report(
    events: Iterable[Event],
    start: datetime,
    stop: datetime,
    person: Optional[str] = None,
    normalization=None,
    leave_relation_types: Sequence[str] = DEFAULT_LEAVE_RELATION_TYPES,
    tentative_statuses: Sequence[Optional[str]] = DEFAULT_TENTATIVE_STATUSES,
) -> AttendanceReport:
    """Build the actual-presence worksheet per person for the window ``[start, stop)``.

    Args:
        events: the calendar events to consider (typically ``calendar.events``).
        start: beginning of the query window (inclusive).
        stop: end of the query window (exclusive).
        person: if given, only this attendee (mail address, ``mailto:`` allowed)
            is evaluated; otherwise one worksheet per attendee is built.
        normalization: optional :class:`~ics.timespan.Normalization` applied to every
            time range before comparison, as used by :class:`~ics.timeline.Timeline`.
        leave_relation_types: ``RELTYPE`` values marking a leave relation.
        tentative_statuses: event statuses treated as tentative (listed, not counted).

    Returns:
        An :class:`AttendanceReport` containing one :class:`PersonAttendance` per
        person; every output segment is split at the real overlap boundaries, so the
        ordinary chronological timeline reading keeps working.
    """
    window = _normalize_timespan(EventTimespan(start, stop), normalization)
    window_begin = window.begin_time
    window_end = window.get_effective_end()
    queried_person = normalize_person_id(person) if person is not None else None

    event_index: Dict[str, Event] = {}
    confirmed: Dict[str, List[Event]] = {}
    leaves: Dict[str, List[Event]] = {}
    tentative: Dict[str, List[Event]] = {}

    for event in events:
        if event.uid:
            event_index.setdefault(event.uid, event)
        classification = classify_event(
            event, leave_relation_types, tentative_statuses
        )
        if classification == AttendanceStatus.IGNORED:
            continue
        event_timespan = _normalize_timespan(event.timespan, normalization)
        if (
            event_timespan.get_begin() is None
            or _intersection(window_begin, window_end, event_timespan) is None
        ):
            continue
        bucket = {
            AttendanceStatus.CONFIRMED: confirmed,
            AttendanceStatus.LEAVE: leaves,
            AttendanceStatus.TENTATIVE: tentative,
        }[classification]
        for attendee in event_person_ids(event):
            if queried_person is not None and attendee != queried_person:
                continue
            bucket.setdefault(attendee, []).append(event)

    results: List[PersonAttendance] = []
    for attendee in sorted(set(confirmed) | set(leaves) | set(tentative)):
        person_confirmed = confirmed.get(attendee, [])
        person_leaves = leaves.get(attendee, [])
        person_tentative = tentative.get(attendee, [])
        confirmed_by_uid = {event.uid: event for event in person_confirmed}

        missing: List[MissingRelation] = []
        deductions_by_target: Dict[str, List[Deduction]] = {}
        for leave in person_leaves:
            leave_timespan = _normalize_timespan(leave.timespan, normalization)
            for target_uid in relation_targets(leave):
                target = event_index.get(target_uid)
                if target is None:
                    missing.append(
                        MissingRelation(
                            leave,
                            target_uid,
                            "no event with this uid exists in the calendar",
                        )
                    )
                    continue
                if target_uid not in confirmed_by_uid:
                    missing.append(
                        MissingRelation(
                            leave,
                            target_uid,
                            "the referenced event is not a confirmed presence "
                            "record of this person",
                        )
                    )
                    continue
                overlap = _intersection(
                    window_begin,
                    window_end,
                    _normalize_timespan(target.timespan, normalization),
                )
                overlap = (
                    _intersection(overlap[0], overlap[1], leave_timespan)
                    if overlap
                    else None
                )
                if overlap is None:
                    missing.append(
                        MissingRelation(
                            leave,
                            target_uid,
                            "the leave never intersects the referenced event "
                            "inside the query window",
                        )
                    )
                    continue
                deductions_by_target.setdefault(target_uid, []).append(
                    Deduction(
                        leave=leave,
                        target=target,
                        target_uid=target_uid,
                        timespan=EventTimespan(overlap[0], overlap[1]),
                    )
                )

        coverage_parts: List[_Coverage] = []
        for target in person_confirmed:
            target_timespan = _normalize_timespan(target.timespan, normalization)
            clipped = _intersection(window_begin, window_end, target_timespan)
            if clipped is None:
                continue
            target_deductions = tuple(deductions_by_target.get(target.uid, []))
            cuts = [deduction.timespan for deduction in target_deductions]
            for part_begin, part_end in _subtract(
                clipped[0], clipped[1], cuts
            ):
                coverage_parts.append(
                    _Coverage(part_begin, part_end, (target,))
                )

        all_deductions = tuple(
            deduction
            for target_deductions in deductions_by_target.values()
            for deduction in target_deductions
        )
        segments = tuple(
            AttendanceSegment(part.begin, part.end, part.evidence)
            for part in _merge_coverage(coverage_parts)
        )

        tentative_slots: List[TentativeSlot] = []
        for event in sorted(person_tentative, key=lambda item: item.begin):
            event_timespan = _normalize_timespan(event.timespan, normalization)
            if _intersection(window_begin, window_end, event_timespan) is not None:
                tentative_slots.append(TentativeSlot(event, event_timespan))

        results.append(
            PersonAttendance(
                person=attendee,
                window=window,
                segments=segments,
                deductions=all_deductions,
                tentative=tuple(tentative_slots),
                missing_relations=tuple(_dedupe_missing(missing)),
            )
        )
    return AttendanceReport(window=window, persons=tuple(results))


def add_leave_relation(leave: Event, target_uid: str, reltype: str = "LEAVE") -> None:
    """Attach a ``RELATED-TO`` reference from a leave event to a target event uid."""
    params = {RELATION_PARAM: [reltype]} if reltype else {}
    leave.extra.append(
        ContentLine(name=RELATION_PROPERTY, params=params, value=target_uid)
    )
