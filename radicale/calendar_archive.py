# This file is part of Radicale - CalDAV and CardDAV server
# Copyright © 2026 Claude Code <noreply@anthropic.com>
#
# This library is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Radicale.  If not, see <http://www.gnu.org/licenses/>.

"""Reconcile incoming calendar copies into a deduplicated archive.

The archive projects delivered calendar items into confirmed lessons.
A lesson is identified by its resolved organizer, calendar UID and
occurrence.  Copies of the same lesson retain their source collection and
occurrence references without being counted as separate lessons.

Repeated delivery of the same source item is idempotent.  A copy with an
older logical version cannot restore a participant state that a newer
reply changed.  A copy whose organizer cannot be resolved is kept in a
separate pending queue and does not affect confirmed totals.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

import vobject

__all__ = [
    "ArchiveReport",
    "CalendarArchive",
    "CalendarLedger",
    "CalendarFact",
    "IncomingCalendarRecord",
    "IngestResult",
    "LessonArchive",
    "LessonView",
    "ParticipantState",
    "ParticipantStatus",
    "Relation",
    "UnresolvedOrganizerError",
    "normalize_identity",
    "record_from_vevent",
]

JSONValue = Union[str, int, float, bool, None, List[Any], Dict[str, Any]]
OrganizerResolver = Callable[[Optional[str]], Optional[str]]
Clock = Callable[[], datetime]


class ParticipantStatus(str, Enum):
    ACCEPTED = "ACCEPTED"
    TENTATIVE = "TENTATIVE"
    DECLINED = "DECLINED"
    NEEDS_ACTION = "NEEDS-ACTION"
    DELEGATED = "DELEGATED"
    COMPLETED = "COMPLETED"
    IN_PROCESS = "IN-PROCESS"


class UnresolvedOrganizerError(ValueError):
    """Raised when a pending copy cannot be linked to an organizer."""


@dataclasses.dataclass(frozen=True)
class ParticipantState:
    participant: str
    status: str
    revision: int
    revision_time: Optional[datetime]
    source_id: str
    collection: str
    occurrence_id: Optional[str]


@dataclasses.dataclass(frozen=True)
class Relation:
    source_id: str
    collection: str
    occurrence: str
    occurrence_id: Optional[str]
    received_at: datetime


@dataclasses.dataclass
class CalendarFact:
    source_id: str
    fingerprint: str
    collection: str
    uid: str
    organizer_raw: Optional[str]
    organizer_key: Optional[str]
    occurrence_id: Optional[str]
    start: Optional[datetime]
    end: Optional[datetime]
    duration_minutes: Optional[int]
    sequence: int
    revision_time: Optional[datetime]
    received_at: datetime
    participants: Dict[str, ParticipantState]
    record_kind: str = "event"
    applied: bool = False
    ignored_reason: Optional[str] = None
    ignored_participants: List[str] = dataclasses.field(default_factory=list)
    lesson_id: Optional[str] = None


@dataclasses.dataclass
class IncomingCalendarRecord:
    collection: str
    uid: str
    source_id: Optional[str] = None
    organizer: Optional[str] = None
    start: Optional[Union[datetime, date, str]] = None
    end: Optional[Union[datetime, date, str]] = None
    duration_minutes: Optional[int] = None
    duration: Optional[timedelta] = None
    occurrence_id: Optional[str] = None
    sequence: int = 0
    revision_time: Optional[Union[datetime, date, str]] = None
    received_at: Optional[Union[datetime, date, str]] = None
    participants: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    record_kind: str = "event"


@dataclasses.dataclass
class Lesson:
    lesson_id: str
    organizer_key: str
    uid: str
    occurrence_id: str
    collections: List[str]
    start: Optional[datetime]
    end: Optional[datetime]
    duration_minutes: Optional[int]
    version_sequence: int
    version_time: Optional[datetime]
    participants: Dict[str, ParticipantState]
    source_ids: List[str]
    relations: List[Relation]
    created_at: datetime
    updated_at: datetime


@dataclasses.dataclass(frozen=True)
class LessonView:
    lesson_id: str
    organizer: str
    uid: str
    occurrence_id: str
    collections: Tuple[str, ...]
    start: Optional[datetime]
    end: Optional[datetime]
    duration_minutes: Optional[int]
    participants: Mapping[str, str]
    confirmed_participants: Tuple[str, ...]
    declined_participants: Tuple[str, ...]
    source_ids: Tuple[str, ...]
    relations: Tuple[Relation, ...]


@dataclasses.dataclass(frozen=True)
class ArchiveReport:
    lessons: Tuple[LessonView, ...]
    pending: Tuple[CalendarFact, ...]
    total_duration_minutes: int
    lesson_count: int
    source_count: int
    pending_count: int


@dataclasses.dataclass(frozen=True)
class IngestResult:
    source_id: str
    status: str
    lesson_id: Optional[str]
    fact: CalendarFact
    changed: bool

    @property
    def duplicate(self) -> bool:
        return self.status == "duplicate"


def normalize_identity(value: Optional[Any]) -> Optional[str]:
    """Return a stable lower-cased participant or organizer identity."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    mail_match = re.search(r"mailto:([^;]+)", text, flags=re.IGNORECASE)
    candidate = mail_match.group(1) if mail_match else text
    email_match = re.search(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", candidate)
    if email_match:
        return email_match.group(0).lower()
    return candidate.lower()


def parse_datetime(value: Optional[Union[datetime, date, str]]) -> Optional[datetime]:
    """Parse calendar date/time values into timezone-aware UTC datetimes."""
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            formats = (
                "%Y%m%dT%H%M%S%z",
                "%Y%m%dT%H%M%SZ",
                "%Y%m%dT%H%M%S",
                "%Y%m%dT%H%M",
                "%Y%m%d",
            )
            moment = None
            for date_format in formats:
                try:
                    moment = datetime.strptime(value.strip(), date_format)
                    break
                except ValueError:
                    continue
            if moment is None:
                raise ValueError("Unsupported calendar datetime: %r" % value)
    else:
        raise TypeError("Unsupported calendar datetime: %r" % (value,))
    assert moment is not None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def duration_in_minutes(
    start: Optional[datetime],
    end: Optional[datetime],
    duration: Optional[timedelta],
    explicit: Optional[int],
) -> Optional[int]:
    if explicit is not None:
        try:
            return max(0, int(explicit))
        except (TypeError, ValueError):
            return None
    delta: Optional[timedelta] = None
    if duration is not None:
        delta = duration
    elif start is not None and end is not None and end >= start:
        delta = end - start
    if delta is None:
        return None
    return max(0, int(round(delta.total_seconds() / 60)))


def logical_version(sequence: int, revision_time: Optional[datetime]) -> Tuple[int, float]:
    timestamp = revision_time.timestamp() if revision_time is not None else 0.0
    return int(sequence or 0), timestamp


def lesson_identity(organizer_key: str, uid: str, occurrence_id: str) -> str:
    raw = "%s\x1f%s\x1f%s" % (organizer_key, uid, occurrence_id)
    return "lesson-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _json_default(value: Any) -> JSONValue:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    raise TypeError("Object is not JSON serializable: %r" % type(value))


def _component_lines(component: vobject.base.Component, name: str) -> List[Any]:
    lines = component.contents.get(name.lower(), [])
    if isinstance(lines, list):
        return lines
    return [lines]


def _first_value(component: vobject.base.Component, name: str) -> Optional[Any]:
    lines = _component_lines(component, name)
    return lines[0].value if lines else None


def record_from_vevent(
    event: vobject.base.Component,
    collection: str,
    source_id: Optional[str] = None,
    received_at: Optional[Union[datetime, date, str]] = None,
) -> IncomingCalendarRecord:
    """Build an incoming record from one parsed VEVENT component."""
    uid = _first_value(event, "uid")
    if not uid:
        raise ValueError("VEVENT in collection %r has no UID" % collection)
    organizer = _first_value(event, "organizer")
    recurrence_id = _first_value(event, "recurrence-id")
    sequence_value = _first_value(event, "sequence")
    try:
        sequence = int(sequence_value) if sequence_value is not None else 0
    except (TypeError, ValueError):
        sequence = 0
    revision_time = _first_value(event, "dtstamp")
    start = _first_value(event, "dtstart")
    end = _first_value(event, "dtend")
    duration = _first_value(event, "duration")
    participants: Dict[str, Dict[str, Any]] = {}
    for attendee in _component_lines(event, "attendee"):
        participant = normalize_identity(getattr(attendee, "value", attendee))
        if participant is None or participant in participants:
            continue
        parameters = getattr(attendee, "params", {}) or {}
        status_values = parameters.get("PARTSTAT", [])
        status = status_values[0] if status_values else None
        participants[participant] = {
            "status": status or ParticipantStatus.NEEDS_ACTION.value,
            "revision": sequence,
            "revision_time": revision_time,
        }
    return IncomingCalendarRecord(
        collection=collection,
        uid=str(uid),
        source_id=source_id,
        organizer=str(organizer) if organizer is not None else None,
        start=start,
        end=end,
        duration=duration if isinstance(duration, timedelta) else None,
        occurrence_id=str(recurrence_id) if recurrence_id is not None else None,
        sequence=sequence,
        revision_time=str(revision_time) if revision_time is not None else None,
        received_at=received_at,
        participants=participants,
        record_kind="event",
    )


class CalendarArchive:
    """Append-only reconciliation state for incoming calendar copies."""

    def __init__(
        self,
        organizer_resolver: Optional[OrganizerResolver] = None,
        clock: Optional[Clock] = None,
    ) -> None:
        self._organizer_resolver: OrganizerResolver = (
            organizer_resolver or normalize_identity)
        self._clock: Clock = clock or (lambda: datetime.now(timezone.utc))
        self._sources: Dict[str, CalendarFact] = {}
        self._facts: List[CalendarFact] = []
        self._pending: Dict[str, CalendarFact] = {}
        self._lessons: Dict[str, Lesson] = {}
        self._history: Dict[str, List[ParticipantState]] = {}
        self._source_lesson: Dict[str, str] = {}

    def ingest(self, record: Union[IncomingCalendarRecord, Mapping[str, Any]]) -> IngestResult:
        normalized = self._normalize_record(record)
        received_at = parse_datetime(normalized.received_at) or self._clock()
        revision_time = parse_datetime(normalized.revision_time)
        start = parse_datetime(normalized.start)
        end = parse_datetime(normalized.end)
        duration = normalized.duration
        duration_minutes = duration_in_minutes(
            start, end, duration, normalized.duration_minutes)
        participants = self._normalize_participants(
            normalized.participants,
            normalized.source_id or "",
            normalized.sequence,
            revision_time,
        )
        fingerprint = self._fingerprint(
            normalized, start, end, duration_minutes, participants)
        source_id = normalized.source_id or "source-" + fingerprint[:16]
        if source_id in self._sources:
            existing = self._sources[source_id]
            return IngestResult(
                source_id=source_id,
                status="duplicate",
                lesson_id=self._source_lesson.get(source_id),
                fact=existing,
                changed=False,
            )

        fact = CalendarFact(
            source_id=source_id,
            fingerprint=fingerprint,
            collection=normalized.collection,
            uid=normalized.uid,
            organizer_raw=normalized.organizer,
            organizer_key=None,
            occurrence_id=normalized.occurrence_id,
            start=start,
            end=end,
            duration_minutes=duration_minutes,
            sequence=int(normalized.sequence or 0),
            revision_time=revision_time,
            received_at=received_at,
            participants=participants,
            record_kind=normalized.record_kind,
        )
        self._sources[source_id] = fact
        self._facts.append(fact)

        organizer_key = self._organizer_resolver(normalized.organizer)
        if organizer_key is None:
            self._pending[source_id] = fact
            return IngestResult(
                source_id=source_id,
                status="pending",
                lesson_id=None,
                fact=fact,
                changed=True,
            )

        fact.organizer_key = organizer_key
        lesson = self._project(fact)
        return IngestResult(
            source_id=source_id,
            status="stored",
            lesson_id=lesson.lesson_id,
            fact=fact,
            changed=True,
        )

    def ingest_ics(
        self,
        raw: str,
        collection: str,
        source_id: Optional[str] = None,
        received_at: Optional[Union[datetime, date, str]] = None,
    ) -> List[IngestResult]:
        try:
            calendars = list(vobject.readComponents(raw, allowQP=True))
        except Exception as error:
            raise ValueError("Invalid calendar content for collection %r" %
                             collection) from error
        results: List[IngestResult] = []
        component_index = 0
        for calendar_index, calendar in enumerate(calendars):
            if hasattr(calendar, "vevent_list"):
                events = list(calendar.vevent_list)
            elif hasattr(calendar, "vevent"):
                events = [calendar.vevent]
            else:
                events = []
            for event_index, event in enumerate(events):
                component_source_id = source_id
                if source_id is None or len(calendars) > 1 or len(events) > 1:
                    component_source_id = "%s-%d-%d" % (
                        source_id or "calendar", calendar_index, event_index)
                record = record_from_vevent(
                    event,
                    collection=collection,
                    source_id=component_source_id,
                    received_at=received_at,
                )
                results.append(self.ingest(record))
                component_index += 1
        if not results:
            raise ValueError("Calendar content in collection %r has no VEVENT" %
                             collection)
        return results

    def resolve_pending(
        self,
        source_id: str,
        organizer: Optional[str] = None,
    ) -> IngestResult:
        fact = self._pending.get(source_id)
        if fact is None:
            if source_id in self._sources:
                raise ValueError("Source %r is not pending" % source_id)
            raise KeyError(source_id)
        organizer_value = organizer if organizer is not None else fact.organizer_raw
        organizer_key = self._organizer_resolver(organizer_value)
        if organizer_key is None:
            raise UnresolvedOrganizerError(
                "Organizer for source %r could not be resolved" % source_id)
        del self._pending[source_id]
        fact.organizer_raw = organizer_value
        fact.organizer_key = organizer_key
        lesson = self._project(fact)
        return IngestResult(
            source_id=source_id,
            status="stored",
            lesson_id=lesson.lesson_id,
            fact=fact,
            changed=True,
        )

    def report(self) -> ArchiveReport:
        views = tuple(
            self._lesson_view(lesson)
            for lesson in sorted(
                self._lessons.values(),
                key=lambda item: (
                    item.start or datetime.max.replace(tzinfo=timezone.utc),
                    item.lesson_id,
                ),
            )
        )
        total_duration = sum(
            lesson.duration_minutes or 0 for lesson in self._lessons.values())
        return ArchiveReport(
            lessons=views,
            pending=tuple(sorted(self._pending.values(), key=lambda fact: fact.source_id)),
            total_duration_minutes=total_duration,
            lesson_count=len(self._lessons),
            source_count=len(self._sources),
            pending_count=len(self._pending),
        )

    def get_lesson(self, lesson_id: str) -> Optional[Lesson]:
        return self._lessons.get(lesson_id)

    def get_fact(self, source_id: str) -> Optional[CalendarFact]:
        return self._sources.get(source_id)

    def observations(self) -> Tuple[CalendarFact, ...]:
        return tuple(self._facts)

    def participant_history(
        self,
        lesson_id: str,
        participant: str,
    ) -> Tuple[ParticipantState, ...]:
        identity = normalize_identity(participant) or participant.lower()
        return tuple(
            state for state in self._history.get(lesson_id, [])
            if state.participant == identity
        )

    def save(self, path: Union[str, Path]) -> None:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format": "radicale-calendar-archive/1",
            "sources": [dataclasses.asdict(fact) for fact in self._facts],
            "pending": list(self._pending.keys()),
            "lessons": [dataclasses.asdict(lesson)
                        for lesson in self._lessons.values()],
            "history": {
                lesson_id: [dataclasses.asdict(state) for state in states]
                for lesson_id, states in self._history.items()
            },
            "source_lesson": dict(self._source_lesson),
        }
        destination.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default),
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: Union[str, Path]) -> "CalendarArchive":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        archive = cls()
        facts: Dict[str, CalendarFact] = {}
        for raw_fact in data.get("sources", []):
            participants = {
                participant: ParticipantState(
                    participant=state["participant"],
                    status=state["status"],
                    revision=int(state["revision"]),
                    revision_time=parse_datetime(state.get("revision_time")),
                    source_id=state["source_id"],
                    collection=state["collection"],
                    occurrence_id=state.get("occurrence_id"),
                )
                for participant, state in raw_fact.get("participants", {}).items()
            }
            fact = CalendarFact(
                source_id=raw_fact["source_id"],
                fingerprint=raw_fact["fingerprint"],
                collection=raw_fact["collection"],
                uid=raw_fact["uid"],
                organizer_raw=raw_fact.get("organizer_raw"),
                organizer_key=raw_fact.get("organizer_key"),
                occurrence_id=raw_fact.get("occurrence_id"),
                start=parse_datetime(raw_fact.get("start")),
                end=parse_datetime(raw_fact.get("end")),
                duration_minutes=raw_fact.get("duration_minutes"),
                sequence=int(raw_fact.get("sequence", 0)),
                revision_time=parse_datetime(raw_fact.get("revision_time")),
                received_at=parse_datetime(raw_fact["received_at"]) or
                datetime.now(timezone.utc),
                participants=participants,
                record_kind=raw_fact.get("record_kind", "event"),
                applied=bool(raw_fact.get("applied", False)),
                ignored_reason=raw_fact.get("ignored_reason"),
                ignored_participants=list(raw_fact.get("ignored_participants", [])),
                lesson_id=raw_fact.get("lesson_id"),
            )
            facts[fact.source_id] = fact
            archive._sources[fact.source_id] = fact
            archive._facts.append(fact)
        for source_id in data.get("pending", []):
            if source_id in facts:
                archive._pending[source_id] = facts[source_id]
        for raw_lesson in data.get("lessons", []):
            participants = {
                participant: ParticipantState(
                    participant=state["participant"],
                    status=state["status"],
                    revision=int(state["revision"]),
                    revision_time=parse_datetime(state.get("revision_time")),
                    source_id=state["source_id"],
                    collection=state["collection"],
                    occurrence_id=state.get("occurrence_id"),
                )
                for participant, state in raw_lesson.get("participants", {}).items()
            }
            relations = []
            for relation in raw_lesson.get("relations", []):
                relations.append(Relation(
                    source_id=relation["source_id"],
                    collection=relation["collection"],
                    occurrence=relation["occurrence"],
                    occurrence_id=relation.get("occurrence_id"),
                    received_at=parse_datetime(relation["received_at"]) or
                    datetime.now(timezone.utc),
                ))
            lesson = Lesson(
                lesson_id=raw_lesson["lesson_id"],
                organizer_key=raw_lesson["organizer_key"],
                uid=raw_lesson["uid"],
                occurrence_id=raw_lesson["occurrence_id"],
                collections=list(raw_lesson.get("collections", [])),
                start=parse_datetime(raw_lesson.get("start")),
                end=parse_datetime(raw_lesson.get("end")),
                duration_minutes=raw_lesson.get("duration_minutes"),
                version_sequence=int(raw_lesson.get("version_sequence", 0)),
                version_time=parse_datetime(raw_lesson.get("version_time")),
                participants=participants,
                source_ids=list(raw_lesson.get("source_ids", [])),
                relations=relations,
                created_at=parse_datetime(raw_lesson["created_at"]) or
                datetime.now(timezone.utc),
                updated_at=parse_datetime(raw_lesson["updated_at"]) or
                datetime.now(timezone.utc),
            )
            archive._lessons[lesson.lesson_id] = lesson
        for lesson_id, states in data.get("history", {}).items():
            archive._history[lesson_id] = [
                ParticipantState(
                    participant=state["participant"],
                    status=state["status"],
                    revision=int(state["revision"]),
                    revision_time=parse_datetime(state.get("revision_time")),
                    source_id=state["source_id"],
                    collection=state["collection"],
                    occurrence_id=state.get("occurrence_id"),
                )
                for state in states
            ]
        archive._source_lesson.update(data.get("source_lesson", {}))
        return archive

    def _normalize_record(
        self,
        record: Union[IncomingCalendarRecord, Mapping[str, Any]],
    ) -> IncomingCalendarRecord:
        if isinstance(record, IncomingCalendarRecord):
            return record
        if not isinstance(record, Mapping):
            raise TypeError("Calendar record must be a mapping or "
                            "IncomingCalendarRecord")

        def value(*names: str) -> Any:
            for name in names:
                if name in record and record[name] is not None:
                    return record[name]
            return None

        participants = value("participants", "attendees") or {}
        return IncomingCalendarRecord(
            collection=str(value("collection", "source_collection",
                                 "collection_path")),
            uid=str(value("uid")),
            source_id=value("source_id", "id", "record_id"),
            organizer=value("organizer", "organizer_id"),
            start=value("start", "dtstart"),
            end=value("end", "dtend"),
            duration_minutes=value("duration_minutes"),
            duration=value("duration"),
            occurrence_id=value("occurrence_id", "recurrence_id"),
            sequence=int(value("sequence") or 0),
            revision_time=value("revision_time", "dtstamp", "updated_at"),
            received_at=value("received_at", "collected_at"),
            participants=participants,
            record_kind=str(value("record_kind", "kind") or "event"),
        )

    def _normalize_participants(
        self,
        participants: Mapping[str, Any],
        source_id: str,
        sequence: int,
        revision_time: Optional[datetime],
    ) -> Dict[str, ParticipantState]:
        normalized: Dict[str, ParticipantState] = {}
        for raw_participant, raw_state in participants.items():
            participant = normalize_identity(raw_participant)
            if participant is None:
                continue
            status = ParticipantStatus.NEEDS_ACTION.value
            revision = sequence
            state_time = revision_time
            if isinstance(raw_state, ParticipantState):
                participant = raw_state.participant
                status = raw_state.status
                revision = raw_state.revision
                state_time = raw_state.revision_time
            elif isinstance(raw_state, Mapping):
                status = str(raw_state.get(
                    "status", raw_state.get("partstat", status)))
                revision = int(raw_state.get(
                    "revision", raw_state.get("sequence", sequence)) or 0)
                state_time = parse_datetime(
                    raw_state.get("revision_time", raw_state.get("dtstamp")))
                state_time = state_time or revision_time
            elif isinstance(raw_state, str):
                status = raw_state
            else:
                raise TypeError("Unsupported participant state for %r" %
                                raw_participant)
            normalized[participant] = ParticipantState(
                participant=participant,
                status=status.upper(),
                revision=revision,
                revision_time=state_time,
                source_id=source_id,
                collection="",
                occurrence_id=None,
            )
        return normalized

    def _fingerprint(
        self,
        record: IncomingCalendarRecord,
        start: Optional[datetime],
        end: Optional[datetime],
        duration_minutes: Optional[int],
        participants: Mapping[str, ParticipantState],
    ) -> str:
        record_revision_time = parse_datetime(record.revision_time)
        payload = {
            "collection": record.collection,
            "uid": record.uid,
            "organizer": record.organizer,
            "occurrence_id": record.occurrence_id,
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "duration_minutes": duration_minutes,
            "sequence": int(record.sequence or 0),
            "revision_time": (
                record_revision_time.isoformat()
                if record_revision_time else None),
            "participants": sorted(
                (state.participant, state.status, state.revision)
                for state in participants.values()
            ),
            "record_kind": record.record_kind,
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=_json_default)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _project(self, fact: CalendarFact) -> Lesson:
        occurrence_key = fact.occurrence_id or (
            fact.start.isoformat() if fact.start else "")
        lesson_id = lesson_identity(
            fact.organizer_key or "", fact.uid, occurrence_key)
        lesson = self._lessons.get(lesson_id)
        now = self._clock()
        if lesson is None:
            lesson = Lesson(
                lesson_id=lesson_id,
                organizer_key=fact.organizer_key or "",
                uid=fact.uid,
                occurrence_id=occurrence_key,
                collections=[fact.collection],
                start=fact.start,
                end=fact.end,
                duration_minutes=fact.duration_minutes,
                version_sequence=fact.sequence,
                version_time=fact.revision_time,
                participants={},
                source_ids=[],
                relations=[],
                created_at=now,
                updated_at=now,
            )
            self._lessons[lesson_id] = lesson
            self._history[lesson_id] = []

        if fact.collection not in lesson.collections:
            lesson.collections.append(fact.collection)
        if fact.source_id not in lesson.source_ids:
            lesson.source_ids.append(fact.source_id)
            lesson.relations.append(Relation(
                source_id=fact.source_id,
                collection=fact.collection,
                occurrence=occurrence_key,
                occurrence_id=fact.occurrence_id,
                received_at=fact.received_at,
            ))
        self._source_lesson[fact.source_id] = lesson_id
        fact.lesson_id = lesson_id

        fact_version = logical_version(fact.sequence, fact.revision_time)
        lesson_version = logical_version(
            lesson.version_sequence, lesson.version_time)
        if fact_version < lesson_version:
            fact.applied = False
            fact.ignored_reason = "stale_logical_version"
            return lesson

        fact.applied = True
        fact.ignored_reason = None
        if fact_version >= lesson_version:
            if fact.start is not None:
                lesson.start = fact.start
            if fact.end is not None:
                lesson.end = fact.end
            if fact.duration_minutes is not None:
                lesson.duration_minutes = fact.duration_minutes
            lesson.version_sequence = fact.sequence
            lesson.version_time = fact.revision_time

        for state in fact.participants.values():
            state = dataclasses.replace(
                state,
                collection=fact.collection,
                occurrence_id=fact.occurrence_id,
            )
            existing = lesson.participants.get(state.participant)
            if existing is not None and logical_version(
                    state.revision, state.revision_time) < logical_version(
                    existing.revision, existing.revision_time):
                fact.ignored_participants.append(state.participant)
                continue
            if existing is None or existing.status != state.status:
                lesson.participants[state.participant] = state
                self._history[lesson_id].append(state)
            else:
                lesson.participants[state.participant] = state
        lesson.updated_at = now
        return lesson

    def _lesson_view(self, lesson: Lesson) -> LessonView:
        participants = {
            participant: state.status
            for participant, state in sorted(lesson.participants.items())
        }
        confirmed = tuple(sorted(
            participant for participant, status in participants.items()
            if status == ParticipantStatus.ACCEPTED.value))
        declined = tuple(sorted(
            participant for participant, status in participants.items()
            if status == ParticipantStatus.DECLINED.value))
        return LessonView(
            lesson_id=lesson.lesson_id,
            organizer=lesson.organizer_key,
            uid=lesson.uid,
            occurrence_id=lesson.occurrence_id,
            collections=tuple(lesson.collections),
            start=lesson.start,
            end=lesson.end,
            duration_minutes=lesson.duration_minutes,
            participants=participants,
            confirmed_participants=confirmed,
            declined_participants=declined,
            source_ids=tuple(lesson.source_ids),
            relations=tuple(lesson.relations),
        )


CalendarLedger = CalendarArchive
LessonArchive = CalendarArchive
