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

import json
from pathlib import Path
from typing import List, Optional, Tuple

import pytest

from radicale.calendar_archive import (CalendarArchive, IngestResult,
                                       ParticipantStatus, normalize_identity)

ORGANIZER = "organizer@example.com"
OTHER_ORGANIZER = "other-organizer@example.com"
ALICE = "alice@example.com"
BOB = "bob@example.com"
MISSING_ORGANIZER = "missing-organizer@example.com"
SHARED_UID = "shared-lesson-uid"


def event_ics(
    *,
    uid: str = SHARED_UID,
    organizer: Optional[str] = "mailto:%s" % ORGANIZER,
    start: str = "20261212T090000Z",
    end: str = "20261212T100000Z",
    dtstamp: str = "20261201T000000Z",
    sequence: int = 1,
    summary: str = "Instructor lesson",
    attendees: Tuple[Tuple[str, str, str], ...] = (),
) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//GSB1109//Calendar Archive//EN",
        "BEGIN:VEVENT",
        "UID:%s" % uid,
        "DTSTAMP:%s" % dtstamp,
        "DTSTART:%s" % start,
        "DTEND:%s" % end,
        "SEQUENCE:%d" % sequence,
        "SUMMARY:%s" % summary,
    ]
    if organizer is not None:
        lines.append("ORGANIZER:%s" % organizer)
    for email, partstat, common_name in attendees:
        lines.append(
            "ATTENDEE;CN=%s;PARTSTAT=%s;RSVP=TRUE:mailto:%s"
            % (common_name, partstat, email))
    lines.extend(["END:VEVENT", "END:VCALENDAR"])
    return "\r\n".join(lines) + "\r\n"


def resolving_archive() -> CalendarArchive:
    def resolve_organizer(value: Optional[str]) -> Optional[str]:
        identity = normalize_identity(value)
        if identity == MISSING_ORGANIZER:
            return None
        return identity

    return CalendarArchive(organizer_resolver=resolve_organizer)


def feed_story(archive: CalendarArchive) -> List[IngestResult]:
    master = event_ics(
        attendees=(
            (ALICE, ParticipantStatus.ACCEPTED.value, "Alice"),
            (BOB, ParticipantStatus.ACCEPTED.value, "Bob"),
        ),
    )
    alice_copy = event_ics(
        dtstamp="20261201T000100Z",
        attendees=((ALICE, ParticipantStatus.ACCEPTED.value, "Alice"),),
        summary="Alice copy",
    )
    bob_copy = event_ics(
        dtstamp="20261201T000200Z",
        attendees=((BOB, ParticipantStatus.ACCEPTED.value, "Bob"),),
        summary="Bob copy",
    )
    bob_decline = event_ics(
        dtstamp="20261210T120000Z",
        sequence=2,
        attendees=((BOB, ParticipantStatus.DECLINED.value, "Bob"),),
        summary="Bob decline",
    )
    stale_bob_copy = event_ics(
        dtstamp="20261201T000200Z",
        attendees=((BOB, ParticipantStatus.ACCEPTED.value, "Bob"),),
        summary="Late stale Bob copy",
    )
    other_organizer_event = event_ics(
        organizer="mailto:%s" % OTHER_ORGANIZER,
        start="20261212T110000Z",
        end="20261212T113000Z",
        dtstamp="20261201T000300Z",
        summary="Other organizer event",
    )
    alice_unresolved_copy = event_ics(
        organizer="mailto:%s" % MISSING_ORGANIZER,
        dtstamp="20261202T000000Z",
        attendees=((ALICE, ParticipantStatus.ACCEPTED.value, "Alice"),),
        summary="Alice unresolved organizer copy",
    )

    results = [
        archive.ingest_ics(master, "instructor/calendar",
                           source_id="lesson-master")[0],
        archive.ingest_ics(alice_copy, "students/alice/calendar",
                           source_id="alice-copy")[0],
        archive.ingest_ics(bob_copy, "students/bob/calendar",
                           source_id="bob-copy")[0],
        archive.ingest_ics(bob_decline, "students/bob/calendar",
                           source_id="bob-decline")[0],
        archive.ingest_ics(stale_bob_copy, "students/bob/calendar",
                           source_id="bob-old-late")[0],
        archive.ingest_ics(other_organizer_event,
                           "other-organizer/calendar",
                           source_id="other-organizer-event")[0],
        archive.ingest_ics(alice_unresolved_copy,
                           "students/alice/phone",
                           source_id="alice-unknown-copy")[0],
    ]
    return results


def lesson_by_organizer_uid(report, organizer: str, uid: str):
    matches = [
        lesson for lesson in report.lessons
        if lesson.organizer == organizer and lesson.uid == uid
    ]
    assert len(matches) == 1
    return matches[0]


def test_story_reconciles_duplicates_collisions_and_history(
        tmp_path: Path) -> None:
    archive = resolving_archive()
    first_results = feed_story(archive)

    assert [result.status for result in first_results] == [
        "stored", "stored", "stored", "stored", "stored", "stored", "pending"]

    report = archive.report()
    assert report.lesson_count == 2
    assert report.source_count == 7
    assert report.pending_count == 1
    assert report.total_duration_minutes == 90

    first_lesson = lesson_by_organizer_uid(
        report, ORGANIZER, SHARED_UID)
    other_lesson = lesson_by_organizer_uid(
        report, OTHER_ORGANIZER, SHARED_UID)

    assert first_lesson.duration_minutes == 60
    assert other_lesson.duration_minutes == 30
    assert first_lesson.confirmed_participants == (ALICE,)
    assert first_lesson.participants[BOB] == ParticipantStatus.DECLINED.value
    assert first_lesson.declined_participants == (BOB,)
    assert first_lesson.collections == (
        "instructor/calendar",
        "students/alice/calendar",
        "students/bob/calendar",
    )
    assert first_lesson.source_ids == (
        "lesson-master",
        "alice-copy",
        "bob-copy",
        "bob-decline",
        "bob-old-late",
    )
    assert [relation.collection for relation in first_lesson.relations] == [
        "instructor/calendar",
        "students/alice/calendar",
        "students/bob/calendar",
        "students/bob/calendar",
        "students/bob/calendar",
    ]
    assert {relation.occurrence for relation in first_lesson.relations} == {
        "2026-12-12T09:00:00+00:00"}
    assert all(relation.occurrence_id is None
               for relation in first_lesson.relations)
    assert other_lesson.relations[0].occurrence == (
        "2026-12-12T11:00:00+00:00")

    bob_history = archive.participant_history(first_lesson.lesson_id, BOB)
    assert [state.status for state in bob_history] == [
        ParticipantStatus.ACCEPTED.value,
        ParticipantStatus.DECLINED.value,
    ]
    assert bob_history[0].source_id == "lesson-master"
    assert bob_history[1].source_id == "bob-decline"

    stale_fact = archive.get_fact("bob-old-late")
    assert stale_fact is not None
    assert stale_fact.applied is False
    assert stale_fact.ignored_reason == "stale_logical_version"

    pending = report.pending[0]
    assert pending.source_id == "alice-unknown-copy"
    assert pending.collection == "students/alice/phone"
    assert pending.organizer_key is None
    assert any(lesson.lesson_id == pending.lesson_id
               for lesson in report.lessons) is False

    replay_results = feed_story(archive)
    assert all(result.duplicate for result in replay_results)
    replay_report = archive.report()
    assert replay_report.source_count == 7
    assert replay_report.lesson_count == 2
    assert replay_report.total_duration_minutes == 90
    replayed_first = lesson_by_organizer_uid(
        replay_report, ORGANIZER, SHARED_UID)
    assert replayed_first.confirmed_participants == (ALICE,)
    assert dict(replayed_first.participants) == {
        ALICE: ParticipantStatus.ACCEPTED.value,
        BOB: ParticipantStatus.DECLINED.value,
    }
    assert len(archive.observations()) == 7

    resolved = archive.resolve_pending(
        "alice-unknown-copy",
        organizer="mailto:%s" % ORGANIZER,
    )
    assert resolved.status == "stored"
    resolved_report = archive.report()
    assert resolved_report.pending_count == 0
    assert resolved_report.total_duration_minutes == 90
    resolved_first = lesson_by_organizer_uid(
        resolved_report, ORGANIZER, SHARED_UID)
    assert resolved_first.confirmed_participants == (ALICE,)
    assert len(resolved_first.source_ids) == 6

    archive_path = tmp_path / "calendar-archive.json"
    archive.save(archive_path)
    serialized = json.loads(archive_path.read_text(encoding="utf-8"))
    assert serialized["format"] == "radicale-calendar-archive/1"

    loaded = CalendarArchive.load(archive_path)
    loaded_report = loaded.report()
    assert loaded_report.total_duration_minutes == 90
    loaded_first = lesson_by_organizer_uid(
        loaded_report, ORGANIZER, SHARED_UID)
    assert loaded_first.confirmed_participants == (ALICE,)
    assert [state.status for state in loaded.participant_history(
        loaded_first.lesson_id, BOB)] == [
            ParticipantStatus.ACCEPTED.value,
            ParticipantStatus.DECLINED.value,
        ]


def test_same_raw_delivery_is_idempotent() -> None:
    archive = CalendarArchive()
    raw = event_ics(
        attendees=((ALICE, ParticipantStatus.ACCEPTED.value, "Alice"),))

    first = archive.ingest_ics(raw, "calendar", source_id=None)[0]
    second = archive.ingest_ics(raw, "calendar", source_id=None)[0]

    assert first.status == "stored"
    assert second.status == "duplicate"
    assert first.source_id == second.source_id
    report = archive.report()
    assert report.lesson_count == 1
    assert report.total_duration_minutes == 60
    assert report.lessons[0].confirmed_participants == (ALICE,)
    assert len(archive.observations()) == 1


def test_unresolved_pending_cannot_be_resolved_twice() -> None:
    archive = resolving_archive()
    result = archive.ingest_ics(
        event_ics(organizer="mailto:%s" % MISSING_ORGANIZER),
        "calendar",
        source_id="missing-organizer-copy",
    )[0]
    assert result.status == "pending"

    with pytest.raises(ValueError, match="could not be resolved"):
        archive.resolve_pending("missing-organizer-copy")

    resolved = archive.resolve_pending(
        "missing-organizer-copy",
        organizer="mailto:%s" % ORGANIZER,
    )
    assert resolved.status == "stored"
    with pytest.raises(ValueError, match="is not pending"):
        archive.resolve_pending("missing-organizer-copy")
