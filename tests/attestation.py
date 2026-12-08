from datetime import datetime, timedelta, timezone

import pytest

from ics import Calendar
from ics.attestation import (
    AlarmRef,
    AttestationEngine,
    IncrementalLimitExceeded,
    Sign,
)

UTC = timezone.utc


def _calendar(ics: str) -> Calendar:
    return Calendar("\r\n".join(line.strip() for line in ics.strip().splitlines()))


RECURRING = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:ev@test
DTSTART:20240101T090000Z
DTEND:20240101T093000Z
RRULE:FREQ=MINUTELY;INTERVAL=10;COUNT=4
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:start
TRIGGER:-PT1M
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:end
TRIGGER;RELATED=END:-PT5M
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:absolute
TRIGGER;VALUE=DATE-TIME:20240101T083000Z
END:VALARM
END:VEVENT
END:VCALENDAR
"""


def _engine(tolerance_minutes=6):
    event = _calendar(RECURRING).events[0]
    return AttestationEngine([event], tolerance=timedelta(minutes=tolerance_minutes)), event


def test_recurrence_expansion_and_origins():
    engine, _ = _engine()
    assert len(engine.occurrences) == 4
    assert [occ.sequence for occ in engine.occurrences] == [1, 2, 3, 4]
    assert all(occ.origin == "RRULE" for occ in engine.occurrences)
    begins = [occ.begin for occ in engine.occurrences]
    assert begins == sorted(begins)


def test_relative_and_absolute_alarms():
    engine, event = _engine()
    anchors = {}
    for firing in engine.firings:
        anchors[firing.ref.anchor] = anchors.get(firing.ref.anchor, 0) + 1
    assert anchors == {"START": 4, "END": 4, "ABSOLUTE": 1}
    start_ref = engine.build_ref(event, 0)
    end_ref = engine.build_ref(event, 1)
    assert start_ref.anchor == "START" and end_ref.anchor == "END"
    first = engine.occurrences[0]
    end_firing = next(
        firing
        for firing in engine.firings
        if firing.ref.anchor == "END" and firing.sequence == 1
    )
    assert end_firing.time == first.end - timedelta(minutes=5)


def test_rdate_exdate_and_sequence_numbering():
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:rd@test
DTSTART:20240101T090000
DTEND:20240101T093000
RRULE:FREQ=DAILY;COUNT=3
RDATE:20240105T090000
EXDATE:20240102T090000
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:a
TRIGGER:-PT10M
END:VALARM
END:VEVENT
END:VCALENDAR
"""
    engine = AttestationEngine(_calendar(ics).events)
    occurrences = [
        (occ.origin, occ.begin.strftime("%Y-%m-%d"))
        for occ in engine.occurrences
    ]
    assert occurrences == [
        ("RRULE", "2024-01-01"),
        ("RRULE", "2024-01-03"),
        ("RDATE", "2024-01-05"),
    ]


def test_alarm_repeat_chain():
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:rep@test
DTSTART:20240101T090000Z
DTEND:20240101T100000Z
RRULE:FREQ=DAILY;COUNT=2
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:snooze
TRIGGER:-PT10M
REPEAT:3
DURATION:PT5M
END:VALARM
END:VEVENT
END:VCALENDAR
"""
    engine = AttestationEngine(_calendar(ics).events)
    assert len(engine.firings) == 8  # 2 occurrences x (REPEAT 3 + 1)
    first = [firing for firing in engine.firings if firing.sequence == 1]
    assert [firing.ref.repeat_index for firing in first] == [0, 1, 2, 3]
    base = datetime(2024, 1, 1, 8, 50, tzinfo=UTC)
    assert [firing.time for firing in first] == [
        base + timedelta(minutes=5 * index) for index in range(4)
    ]


def test_dst_same_local_time_stays_distinct():
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VTIMEZONE
TZID:America/New_York
BEGIN:DAYLIGHT
DTSTART:19700308T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU
TZOFFSETFROM:-0500
TZOFFSETTO:-0400
TZNAME:EDT
END:DAYLIGHT
BEGIN:STANDARD
DTSTART:19701101T020000
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU
TZOFFSETFROM:-0400
TZOFFSETTO:-0500
TZNAME:EST
END:STANDARD
END:VTIMEZONE
BEGIN:VEVENT
UID:dst@test
DTSTART;TZID=America/New_York:20241102T013000
DTEND;TZID=America/New_York:20241102T020000
RRULE:FREQ=DAILY;COUNT=3
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:a
TRIGGER:PT0S
END:VALARM
END:VEVENT
END:VCALENDAR
"""
    engine = AttestationEngine(_calendar(ics).events)
    local_wall = {occ.begin.strftime("%H:%M") for occ in engine.occurrences}
    assert local_wall == {"01:30"}  # identical wall clock ...
    utc_instants = {occ.begin.astimezone(UTC) for occ in engine.occurrences}
    assert len(utc_instants) == 3  # ... but three distinct real instants


def test_floating_and_aware_never_match():
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:float@test
DTSTART:20240101T090000
DTEND:20240101T093000
RRULE:FREQ=DAILY;COUNT=2
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:a
TRIGGER:-PT10M
END:VALARM
END:VEVENT
BEGIN:VEVENT
UID:aware@test
DTSTART:20240101T090000Z
DTEND:20240101T093000Z
RRULE:FREQ=DAILY;COUNT=2
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:a
TRIGGER:-PT10M
END:VALARM
END:VEVENT
END:VCALENDAR
"""
    engine = AttestationEngine(_calendar(ics).events)
    float_ref = next(ref for ref in engine._firings_by_ref if ref.event_uid == "float@test")
    aware_ref = next(ref for ref in engine._firings_by_ref if ref.event_uid == "aware@test")
    float_time = engine.firings[engine._firings_by_ref[float_ref][0]].time
    aware_time = engine.firings[engine._firings_by_ref[aware_ref][0]].time
    float_token = engine._build_tokens([Sign("F", {float_ref: float_time})])[0]
    aware_token = engine._build_tokens([Sign("Z", {aware_ref: aware_time})])[0]
    assert set(float_token.candidates).isdisjoint(aware_token.candidates)
    assert all(engine.occurrences[i].floating for i in float_token.candidates)
    assert all(not engine.occurrences[i].floating for i in aware_token.candidates)


def test_single_candidate_is_forced():
    engine, event = _engine()
    ref = engine.build_ref(event, 0)
    firing = next(f for f in engine.firings if f.sequence == 1 and f.ref.anchor == "START")
    result = engine.reconcile([Sign("S1", {ref: firing.time})])
    assert result.feasible
    assert [occ.sequence for occ in result.forced] == [1]
    witness = result.legal_assignment()
    assert set(witness) == {f"S1:{ref}"}
    assigned_firing, assigned_occ = next(iter(witness.values()))
    assert assigned_occ.sequence == 1
    assert assigned_firing.sequence == 1


def test_alternating_cycle_is_ambiguous_not_forced():
    engine, event = _engine()
    ref = engine.build_ref(event, 0)
    firings = [f for f in engine.firings if f.ref.anchor == "START"]
    t1, t2 = firings[0].time, firings[1].time
    # Each sign can explain either of the first two occurrences.
    sign_a = Sign("A", {ref: t1 + timedelta(minutes=4)})
    sign_b = Sign("B", {ref: t2 - timedelta(minutes=4)})
    result = engine.reconcile([sign_a, sign_b])
    assert result.feasible
    assert result.forced == ()
    assert {occ.sequence for occ, _ in result.ambiguous} == {1, 2}
    explaining = {signs for _, signs in result.ambiguous}
    assert explaining == {("A", "B")}


def test_hall_forced_alongside_ambiguous_pair():
    engine, event = _engine()
    ref = engine.build_ref(event, 0)
    firings = [f for f in engine.firings if f.ref.anchor == "START"]
    t1, t2, t3 = firings[0].time, firings[1].time, firings[2].time
    sign_a = Sign("A", {ref: t1 + timedelta(minutes=4)})  # occs {1, 2}
    sign_b = Sign("B", {ref: t2 - timedelta(minutes=4)})  # occs {1, 2}
    sign_c = Sign("C", {ref: t3})                          # occ {3}
    result = engine.reconcile([sign_a, sign_b, sign_c])
    assert result.feasible
    assert [occ.sequence for occ in result.forced] == [3]
    assert {occ.sequence for occ, _ in result.ambiguous} == {1, 2}


def test_two_signs_one_occurrence_is_conflict():
    engine, event = _engine()
    ref = engine.build_ref(event, 0)
    firing = next(f for f in engine.firings if f.sequence == 1 and f.ref.anchor == "START")
    result = engine.reconcile(
        [Sign("X", {ref: firing.time}), Sign("Y", {ref: firing.time})]
    )
    assert not result.feasible
    assert result.legal_assignment() is None
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert conflict.sign_ids == ("X", "Y")
    assert conflict.occurrence_labels == ("ev@test#{1}",)
    assert conflict.firing_labels  # concrete alarm that oversubscribes


def test_unknown_alarm_reference_rejected():
    engine, _ = _engine()
    bogus = AlarmRef("ev@test", 99, 0, "START")
    with pytest.raises(KeyError):
        engine.reconcile([Sign("S", {bogus: datetime(2024, 1, 1, tzinfo=UTC)})])


def test_late_sign_gives_independent_equivalent_result():
    engine, event = _engine()
    ref = engine.build_ref(event, 0)
    firings = [f for f in engine.firings if f.ref.anchor == "START"]
    t1, t2, t3 = firings[0].time, firings[1].time, firings[2].time
    base_signs = [
        Sign("A", {ref: t1 + timedelta(minutes=4)}),
        Sign("B", {ref: t2 - timedelta(minutes=4)}),
        Sign("C", {ref: t3}),
    ]
    original = engine.reconcile(base_signs)
    late = Sign("LATE", {ref: firings[3].time})
    updated = original.with_change(base_signs, added=late)
    full = engine.reconcile(base_signs + [late])

    assert updated.feasible == full.feasible
    assert {occ.sequence for occ in updated.forced} == {
        occ.sequence for occ in full.forced
    }
    assert {occ.sequence for occ, _ in updated.ambiguous} == {
        occ.sequence for occ, _ in full.ambiguous
    }
    # The previously issued result is immutable and still verifies.
    assert original.feasible
    assert [occ.sequence for occ in original.forced] == [3]
    assert "LATE" not in original.sign_ids
    assert updated.reused_components >= 1 and updated.resolved_components == 1


def test_rollback_restores_prior_verdict():
    engine, event = _engine()
    ref = engine.build_ref(event, 0)
    firings = [f for f in engine.firings if f.ref.anchor == "START"]
    base_signs = [
        Sign("A", {ref: firings[0].time + timedelta(minutes=4)}),
        Sign("B", {ref: firings[1].time - timedelta(minutes=4)}),
        Sign("C", {ref: firings[2].time}),
    ]
    late = Sign("LATE", {ref: firings[3].time})
    with_late = engine.reconcile(base_signs).with_change(base_signs, added=late)
    rolled_back = with_late.with_change(base_signs + [late], withdrawn="LATE")
    full = engine.reconcile(base_signs)
    assert rolled_back.sign_ids == ("A", "B", "C")
    assert {occ.sequence for occ in rolled_back.forced} == {
        occ.sequence for occ in full.forced
    }
    assert rolled_back.localized


def test_strict_mode_raises_when_change_not_localizable():
    # A wide tolerance joins every occurrence into one dense component, so a
    # single sign change forces the whole component to be re-solved.
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:dense@test
DTSTART:20240101T090000Z
DTEND:20240101T090500Z
RRULE:FREQ=MINUTELY;COUNT=60
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:a
TRIGGER:PT0S
END:VALARM
END:VEVENT
END:VCALENDAR
"""
    engine = AttestationEngine(
        _calendar(ics).events, tolerance=timedelta(minutes=30)
    )
    ref = next(iter(engine._firings_by_ref))
    signs = [
        Sign(f"S{i}", {ref: engine.firings[i].time})
        for i in range(len(engine.firings))
    ]
    result = engine.reconcile(signs)
    assert result.resolved_components == 1
    with pytest.raises(IncrementalLimitExceeded):
        result.with_change(signs, withdrawn="S10", strict=True)
    # Non-strict still returns a correct, fully recomputed result.
    relaxed = result.with_change(signs, withdrawn="S10")
    assert relaxed.feasible and relaxed.localized is False


def test_open_ended_rule_requires_horizon():
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:open@test
DTSTART:20240101T090000Z
DTEND:20240101T093000Z
RRULE:FREQ=DAILY
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:a
TRIGGER:PT0S
END:VALARM
END:VEVENT
END:VCALENDAR
"""
    with pytest.raises(ValueError):
        AttestationEngine(_calendar(ics).events)
    horizon = (
        datetime(2024, 1, 1, tzinfo=UTC),
        datetime(2024, 1, 6, tzinfo=UTC),
    )
    engine = AttestationEngine(_calendar(ics).events, horizon=horizon)
    assert len(engine.occurrences) == 5


def test_naive_horizon_aligns_mixed_floating_and_aware_rules():
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:float@test
DTSTART:20240101T090000
RRULE:FREQ=DAILY;COUNT=3
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:x
TRIGGER:PT0S
END:VALARM
END:VEVENT
BEGIN:VEVENT
UID:aware@test
DTSTART:20240101T090000Z
RRULE:FREQ=DAILY;COUNT=3
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:y
TRIGGER:PT0S
END:VALARM
END:VEVENT
END:VCALENDAR
"""
    horizon = (datetime(2024, 1, 1), datetime(2024, 1, 2, 12))
    engine = AttestationEngine(_calendar(ics).events, horizon=horizon)
    counts = {}
    for occurrence in engine.occurrences:
        counts[occurrence.event_uid] = counts.get(occurrence.event_uid, 0) + 1
    assert counts == {"float@test": 2, "aware@test": 2}


def test_event_without_alarms_is_indexed_but_yields_no_firings():
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:silent@test
DTSTART:20240101T090000Z
DTEND:20240101T100000Z
RRULE:FREQ=DAILY;COUNT=2
END:VEVENT
END:VCALENDAR
"""
    engine = AttestationEngine(_calendar(ics).events)
    assert len(engine.occurrences) == 2
    assert engine.firings == []
    assert engine.reconcile([]).feasible

def test_scale_contract_isolated_components():
    # 30-minute spacing with a 5-minute tolerance makes every half-hour window
    # its own component, so one sign change re-solves a single component.
    ics = """
BEGIN:VCALENDAR
VERSION:2.0
PRODID:test
BEGIN:VEVENT
UID:big@test
DTSTART:20240101T000000Z
DTEND:20240101T000030Z
RRULE:FREQ=MINUTELY;INTERVAL=30;COUNT=4000
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:a
TRIGGER:PT0S
END:VALARM
END:VEVENT
END:VCALENDAR
"""
    engine = AttestationEngine(
        _calendar(ics).events, tolerance=timedelta(minutes=5)
    )
    event = engine.occurrences  # ensure index built
    ref = next(iter(engine._firings_by_ref))
    signs = [
        Sign(f"S{i}", {ref: engine.firings[i].time})
        for i in range(0, len(engine.firings), 2)
    ]
    full = engine.reconcile(signs)
    assert full.feasible
    late = Sign("LATE", {ref: engine.firings[1].time})
    updated = full.with_change(signs, added=late)
    assert updated.localized
    assert updated.incremental_edge_share < 0.5
    assert engine.memory_estimate() < 96 * 1024 * 1024
