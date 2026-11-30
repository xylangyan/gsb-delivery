from datetime import datetime, timedelta
from urllib.parse import urlparse

from ics import (
    Attendee,
    Calendar,
    Event,
    MissingRelation,
    TentativeSlot,
    add_leave_relation,
    attendance_report,
)
from ics.attendance import AttendanceStatus, classify_event, relation_targets

DAY = datetime(2026, 12, 1)
WINDOW_START = DAY.replace(hour=8)
WINDOW_END = DAY.replace(hour=12)
ALICE = "alice@example.com"
BOB = "bob@example.com"


def at(hour, minute=0):
    return DAY.replace(hour=hour, minute=minute)


def make_event(uid, begin, end, status, person=ALICE, attendees=None):
    if attendees is None:
        attendees = [person]
    return Event(
        uid=uid,
        summary=uid,
        begin=begin,
        end=end,
        status=status,
        attendees=[Attendee(urlparse("mailto:" + who)) for who in attendees],
    )


def make_leave(uid, begin, end, targets, person=ALICE, reltype="LEAVE"):
    leave = make_event(uid, begin, end, None, person=person)
    for target in targets:
        add_leave_relation(leave, target, reltype)
    return leave


def worksheet_events(leave_targets):
    """The scenario from the attendance reconciliation specification."""
    confirmed_one = make_event("shift-a", at(9), at(10), "CONFIRMED")
    confirmed_two = make_event("shift-b", at(9, 30), at(10, 30), "CONFIRMED")
    leave = make_leave("leave-1", at(9, 45), at(10), leave_targets)
    tentative = make_event("hold-1", at(10, 30), at(11), "TENTATIVE")
    return [confirmed_one, confirmed_two, leave, tentative]


def segment_bounds(result):
    return [
        (segment.begin.strftime("%H:%M"), segment.end.strftime("%H:%M"))
        for segment in result.timeline()
    ]


def test_leave_retracting_one_confirmation_keeps_other_coverage():
    report = attendance_report(worksheet_events(["shift-a"]), WINDOW_START, WINDOW_END)
    result = report.for_person(ALICE)

    assert result.total_minutes == 90
    assert segment_bounds(result) == [("09:00", "10:30")]
    assert [event.uid for event in result.segments[0].evidence] == [
        "shift-a",
        "shift-b",
    ]


def test_leave_retracting_both_confirmations_leaves_uncovered_gap():
    report = attendance_report(
        worksheet_events(["shift-a", "shift-b"]), WINDOW_START, WINDOW_END
    )
    result = report.for_person(ALICE)

    assert result.total_minutes == 75
    assert segment_bounds(result) == [("09:00", "09:45"), ("10:00", "10:30")]
    assert [event.uid for event in result.segments[1].evidence] == ["shift-b"]


def test_deductions_record_leave_target_and_concrete_timespan():
    report = attendance_report(
        worksheet_events(["shift-a", "shift-b"]), WINDOW_START, WINDOW_END
    )
    deductions = report.for_person(ALICE).deductions

    assert {deduction.target_uid for deduction in deductions} == {
        "shift-a",
        "shift-b",
    }
    assert {deduction.leave.uid for deduction in deductions} == {"leave-1"}
    assert all(deduction.duration == timedelta(minutes=15) for deduction in deductions)
    assert deductions[0].timespan.begin_time == at(9, 45)
    assert deductions[0].timespan.end_time == at(10)


def test_tentative_slots_are_listed_but_never_counted():
    report = attendance_report(worksheet_events(["shift-a"]), WINDOW_START, WINDOW_END)
    result = report.for_person(ALICE)

    assert len(result.tentative) == 1
    slot = result.tentative[0]
    assert isinstance(slot, TentativeSlot)
    assert slot.event.uid == "hold-1"
    assert slot.begin == at(10, 30)
    assert slot.end == at(11)
    assert slot.duration == timedelta(minutes=30)
    # the tentative slot adds nothing to the accounted presence
    assert result.total_minutes == 90


def test_leave_targeting_nonexistent_event_is_reported_not_applied():
    report = attendance_report(worksheet_events(["ghost-uid"]), WINDOW_START, WINDOW_END)
    result = report.for_person(ALICE)

    assert result.total_minutes == 90
    assert result.deductions == ()
    missing = result.missing_relations
    assert len(missing) == 1
    assert isinstance(missing[0], MissingRelation)
    assert missing[0].leave.uid == "leave-1"
    assert missing[0].target_uid == "ghost-uid"
    assert missing[0].reason


def test_report_level_missing_relations_aggregate_all_persons():
    events = worksheet_events(["ghost-uid"])
    events.append(
        make_leave(
            "leave-bob",
            at(9),
            at(9, 30),
            ["also-missing"],
            person=BOB,
        )
    )
    report = attendance_report(events, WINDOW_START, WINDOW_END)

    assert {relation.target_uid for relation in report.missing_relations} == {
        "ghost-uid",
        "also-missing",
    }


def test_segments_are_split_at_real_overlap_boundaries():
    # one confirmed block with a leave cutting a hole in its middle
    confirmed = make_event("shift", at(9), at(12), "CONFIRMED")
    leave = make_leave("leave", at(10), at(11), ["shift"])
    report = attendance_report([confirmed, leave], WINDOW_START, WINDOW_END)
    result = report.for_person(ALICE)

    assert segment_bounds(result) == [("09:00", "10:00"), ("11:00", "12:00")]
    assert result.total_minutes == 120
    # chronological timeline reading keeps working
    assert result.timeline() == sorted(result.segments, key=lambda item: item.begin)


def test_overlapping_confirmations_count_union_not_sum():
    events = [
        make_event("one", at(9), at(10), "CONFIRMED"),
        make_event("two", at(9), at(10), "CONFIRMED"),
    ]
    report = attendance_report(events, WINDOW_START, WINDOW_END)
    assert report.for_person(ALICE).total_minutes == 60


def test_window_clips_presence_and_deductions():
    confirmed = make_event("shift", at(9), at(12), "CONFIRMED")
    leave = make_leave("leave", at(10), at(11), ["shift"])
    report = attendance_report(
        [confirmed, leave], at(10, 30), at(13)
    )
    result = report.for_person(ALICE)

    assert segment_bounds(result) == [("11:00", "12:00")]
    assert result.deductions[0].timespan.begin_time == at(10, 30)
    assert result.deductions[0].timespan.end_time == at(11)


def test_leave_without_intersection_is_missing_evidence():
    confirmed = make_event("shift", at(14), at(15), "CONFIRMED")
    leave = make_leave("leave", at(9), at(10), ["shift"])
    report = attendance_report(
        [confirmed, leave], WINDOW_START, DAY.replace(hour=16)
    )
    result = report.for_person(ALICE)

    assert result.total_minutes == 60
    assert result.deductions == ()
    assert result.missing_relations[0].target_uid == "shift"
    assert "never intersects" in result.missing_relations[0].reason


def test_leave_referencing_tentative_event_is_missing_evidence():
    tentative = make_event("hold", at(9), at(10), "TENTATIVE")
    leave = make_leave("leave", at(9), at(10), ["hold"])
    report = attendance_report([tentative, leave], WINDOW_START, WINDOW_END)
    result = report.for_person(ALICE)

    assert result.total_minutes == 0
    assert result.segments == ()
    assert [slot.event.uid for slot in result.tentative] == ["hold"]
    assert result.missing_relations[0].target_uid == "hold"


def test_person_filter_accepts_mailto_form_and_isolates_persons():
    events = [
        make_event("a-shift", at(9), at(10), "CONFIRMED", person=ALICE),
        make_event("b-shift", at(9), at(11), "CONFIRMED", person=BOB),
    ]
    report = attendance_report(
        events, WINDOW_START, WINDOW_END, person="mailto:" + BOB
    )

    assert len(report.persons) == 1
    assert report.persons[0].person == BOB
    assert report.persons[0].total_minutes == 120
    assert report.for_person(ALICE) is None


def test_multi_person_report_is_grouped_per_attendee():
    events = [
        make_event("a-shift", at(9), at(10), "CONFIRMED", person=ALICE),
        make_event("b-shift", at(9), at(11), "CONFIRMED", person=BOB),
    ]
    report = attendance_report(events, WINDOW_START, WINDOW_END)

    assert [result.person for result in report] == [ALICE, BOB]
    assert report.for_person(ALICE).total_minutes == 60
    assert report.for_person(BOB).total_minutes == 120


def test_event_with_several_attendees_counts_for_each():
    shared = make_event(
        "shared",
        at(9),
        at(10),
        "CONFIRMED",
        attendees=[ALICE, BOB],
    )
    report = attendance_report([shared], WINDOW_START, WINDOW_END)
    assert {result.person for result in report} == {ALICE, BOB}
    assert all(result.total_minutes == 60 for result in report)


def test_classify_event_rules():
    confirmed = make_event("c", at(9), at(10), "CONFIRMED")
    tentative = make_event("t", at(9), at(10), "TENTATIVE")
    leave = make_leave("l", at(9), at(10), ["c"])
    cancelled_leave = make_leave("x", at(9), at(10), ["c"])
    cancelled_leave.status = "CANCELLED"

    assert classify_event(confirmed) == AttendanceStatus.CONFIRMED
    assert classify_event(tentative) == AttendanceStatus.TENTATIVE
    assert classify_event(leave) == AttendanceStatus.LEAVE
    assert classify_event(cancelled_leave) == AttendanceStatus.IGNORED

    # a confirmed event stays presence evidence even when it relates elsewhere
    confirmed_with_relation = make_event("cr", at(9), at(10), "CONFIRMED")
    add_leave_relation(confirmed_with_relation, "other")
    assert classify_event(confirmed_with_relation) == AttendanceStatus.CONFIRMED


def test_bare_related_to_is_not_a_leave():
    from ics.contentline import ContentLine

    # RFC 5545: a RELATED-TO line without RELTYPE means the PARENT relation
    event = make_event("parent-ref", at(9), at(10), None)
    event.extra.append(ContentLine(name="RELATED-TO", value="shift-a"))
    assert classify_event(event) == AttendanceStatus.TENTATIVE

    report = attendance_report(
        [make_event("shift-a", at(9), at(10), "CONFIRMED"), event],
        WINDOW_START,
        WINDOW_END,
    )
    result = report.for_person(ALICE)
    assert result.total_minutes == 60
    assert result.deductions == ()


def test_custom_leave_relation_type_is_configurable():
    vacation = make_event("vac", at(9), at(10), None)
    add_leave_relation(vacation, "shift-a", reltype="VACATION")
    assert classify_event(vacation) == AttendanceStatus.TENTATIVE
    assert (
        classify_event(vacation, leave_relation_types=("VACATION",))
        == AttendanceStatus.LEAVE
    )


def test_relation_targets_and_add_leave_relation_round_trip():
    leave = make_leave("leave", at(9), at(10), ["a", "b"])
    assert relation_targets(leave) == ["a", "b"]

    calendar = Calendar(events=[leave])
    reparsed = Calendar(calendar.serialize())
    reparsed_leave = reparsed.events[0]
    assert relation_targets(reparsed_leave) == ["a", "b"]
    assert reparsed_leave.extra["RELATED-TO"][0].params["RELTYPE"] == ["LEAVE"]


def test_timeline_attendance_entry_point():
    calendar = Calendar(events=worksheet_events(["shift-a", "shift-b"]))
    report = calendar.timeline.attendance(WINDOW_START, WINDOW_END, person=ALICE)

    result = report.for_person(ALICE)
    assert result.total_minutes == 75
    assert report.window.begin_time == WINDOW_START
    assert report.window.get_effective_end() == WINDOW_END


ICS_TEXT = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:worksheet-test
BEGIN:VEVENT
UID:shift-a
DTSTART:20261201T090000
DTEND:20261201T100000
STATUS:CONFIRMED
ATTENDEE:mailto:alice@example.com
END:VEVENT
BEGIN:VEVENT
UID:shift-b
DTSTART:20261201T093000
DTEND:20261201T103000
STATUS:CONFIRMED
ATTENDEE:mailto:alice@example.com
END:VEVENT
BEGIN:VEVENT
UID:leave-1
DTSTART:20261201T094500
DTEND:20261201T100000
ATTENDEE:mailto:alice@example.com
RELATED-TO;RELTYPE=LEAVE:shift-a
END:VEVENT
BEGIN:VEVENT
UID:hold-1
DTSTART:20261201T103000
DTEND:20261201T110000
STATUS:TENTATIVE
ATTENDEE:mailto:alice@example.com
END:VEVENT
END:VCALENDAR
"""


def test_full_ics_parse_reconciliation():
    calendar = Calendar(ICS_TEXT)
    report = calendar.timeline.attendance(WINDOW_START, WINDOW_END)
    result = report.for_person(ALICE)

    assert result.total_minutes == 90
    assert segment_bounds(result) == [("09:00", "10:30")]
    assert [deduction.target_uid for deduction in result.deductions] == ["shift-a"]
    assert [slot.event.uid for slot in result.tentative] == ["hold-1"]


def test_events_outside_window_are_ignored_completely():
    events = [
        make_event("early", at(6), at(7), "CONFIRMED"),
        make_event("late", at(13), at(14), "CONFIRMED"),
    ]
    report = attendance_report(events, WINDOW_START, WINDOW_END)
    assert len(report) == 0


def test_leave_cannot_retract_another_persons_confirmation():
    bob_shift = make_event("b-shift", at(9), at(10), "CONFIRMED", person=BOB)
    alice_leave = make_leave("a-leave", at(9), at(10), ["b-shift"], person=ALICE)
    report = attendance_report([bob_shift, alice_leave], WINDOW_START, WINDOW_END)

    alice = report.for_person(ALICE)
    assert alice.total_minutes == 0
    assert alice.deductions == ()
    assert alice.missing_relations[0].target_uid == "b-shift"
    # Bob's presence is untouched by Alice's leave
    assert report.for_person(BOB).total_minutes == 60
