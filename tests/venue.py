from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pytest

from ics import (
    Calendar,
    Conflict,
    Occupancy,
    Ruling,
    VenueLedger,
    VenueReport,
    parse_documents,
    render_document,
    render_ruling,
)
from ics.venue import (
    APPROVED,
    AWAITING_RULING,
    INCOMPLETE,
    PRECONDITION_FAILED,
    UNCONTESTED,
    Move,
    Predecessor,
    SwitchLine,
    VersionRef,
)

TZ = "Asia/Shanghai"
HALLS = {"T17": "北厅", "L5": "西厅", "E8": "东厅", "F2": "南厅", "G6": "小厅"}


def _stamp(hour: int, minute: int = 0) -> str:
    return f"20261126T{hour:02d}{minute:02d}00"


def _event(uid: str, begin: str, end: str, hall: str) -> str:
    return (
        "BEGIN:VEVENT\n"
        f"UID:{uid}\n"
        f"DTSTART;TZID={TZ}:{begin}\n"
        f"DTEND;TZID={TZ}:{end}\n"
        f"LOCATION:{hall}\n"
        f"SUMMARY:{uid}\n"
        "END:VEVENT\n"
    )


def registration_ics() -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:front-desk"]
    for uid, hall in HALLS.items():
        lines.append(_event(uid, _stamp(9), _stamp(12), hall).rstrip("\n"))
    lines.append(_event("N3", _stamp(10, 15), _stamp(10, 30), "北厅").rstrip("\n"))
    lines.append("END:VCALENDAR")
    return "\n".join(lines) + "\n"


def _move_event(uid: str, begin: str, end: str, hall: str,
                predecessor: Optional[Tuple[Optional[str], Optional[str]]] = None
                ) -> str:
    out = ["BEGIN:VEVENT", f"UID:{uid}",
           f"DTSTART;TZID={TZ}:{begin}", f"DTEND;TZID={TZ}:{end}",
           f"LOCATION:{hall}"]
    if predecessor is not None:
        document, version = predecessor
        params = []
        if document is not None:
            params.append(f"DOCUMENT={document}")
        if version is not None:
            params.append(f"VERSION={version}")
        head = ";".join(params)
        out.append(f"X-VENUE-PREDECESSOR{(';' + head) if head else ''}:")
    out.append("END:VEVENT")
    return "\n".join(out) + "\n"


def document_ics(document: str, kind: str, window: Tuple[str, str],
                 moves: List[Tuple[str, str]],
                 predecessors: Optional[Dict[str, Tuple[Optional[str],
                                                         Optional[str]]]] = None
                 ) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:swap-desk",
             f"X-VENUE-DOCUMENT;DOCUMENT={document};VERSION=1;KIND={kind}:"]
    for uid, hall in moves:
        predecessor = None if predecessors is None else predecessors.get(uid)
        lines.append(_move_event(
            uid, window[0], window[1], hall, predecessor).rstrip("\n"))
    lines.append("END:VCALENDAR")
    return "\n".join(lines) + "\n"


def ruling_ics(name: str, items: List[Tuple[str, str]],
               approved: List[str]) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:arbitration",
             "BEGIN:VEVENT", f"UID:{name}"]
    for document, version in items:
        lines.append(
            f"X-VENUE-ITEM;DOCUMENT={document};VERSION={version}:")
    for document in approved:
        lines.append(f"X-VENUE-APPROVE:{document}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\n".join(lines) + "\n"


S1_ICS = document_ics(
    "S1", "DIRECT", (_stamp(10), _stamp(11)),
    [("T17", "西厅"), ("L5", "北厅")])
H1_ICS = document_ics(
    "H1", "TAKEOVER", (_stamp(10, 15), _stamp(10, 30)),
    [("T17", "东厅"), ("E8", "西厅")],
    predecessors={"T17": ("S1", "1"), "E8": (None, None)})
P1_ICS = document_ics(
    "P1", "DIRECT", (_stamp(10, 40), _stamp(10, 50)),
    [("T17", "东厅"), ("E8", "西厅")])
Q1_ICS = document_ics(
    "Q1", "DIRECT", (_stamp(10, 45), _stamp(10, 55)),
    [("E8", "南厅"), ("F2", "东厅")])
R1_ICS = document_ics(
    "R1", "DIRECT", (_stamp(10, 52), _stamp(10, 54)),
    [("F2", "小厅"), ("G6", "南厅")])
RULING_ICS = ruling_ics(
    "RULING-3", [("S1", "1"), ("P1", "1"), ("Q1", "1")], ["S1", "Q1"])


def _at(hour: int, minute: int = 0) -> datetime:
    from dateutil.tz import gettz

    return datetime(2026, 11, 26, hour, minute, tzinfo=gettz(TZ))


def _hall_map(report: VenueReport) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = {}
    for occupancy in report.occupancies:
        result.setdefault(occupancy.hall, []).append(occupancy.uid)
    return {hall: sorted(uids) for hall, uids in result.items()}


def _conflict_halls(report: VenueReport) -> Dict[str, List[str]]:
    return {
        conflict.hall: sorted(key.uid for key in conflict.occupants)
        for conflict in report.conflicts
    }


def build_ledger(*, reverse_order: bool = False) -> VenueLedger:
    ledger = VenueLedger()
    ledger.import_ics(registration_ics(), source="front-desk")

    def submit(bundle):
        docs, rulings = parse_documents(bundle)
        for line in docs:
            ledger.submit_line(line)
        for ruling in rulings:
            ledger.submit_ruling(ruling)

    batch_one = [S1_ICS, H1_ICS]
    batch_two = [P1_ICS, Q1_ICS]
    if reverse_order:
        batch_one = list(reversed(batch_one))
        batch_two = list(reversed(batch_two))
    for bundle in batch_one:
        submit(bundle)
    ledger.seal_batch()
    for bundle in batch_two:
        submit(bundle)
    ledger.seal_batch()
    submit(RULING_ICS if not reverse_order else RULING_ICS)
    ledger.seal_batch()
    submit(R1_ICS)
    ledger.seal_batch()
    return ledger


@pytest.fixture
def ledger() -> VenueLedger:
    return build_ledger()


def test_registrations_identified_by_source_and_uid() -> None:
    ledger = VenueLedger()
    registrations = ledger.import_ics(registration_ics(), source="front-desk")
    assert {reg.uid for reg in registrations} == set(HALLS) | {"N3"}
    by_uid = {reg.uid: reg for reg in registrations}
    assert by_uid["T17"].hall == "北厅"
    assert by_uid["T17"].key.source == "front-desk"
    assert by_uid["N3"].begin == _at(10, 15)
    assert by_uid["N3"].end == _at(10, 30)


def test_batch_one_state(ledger: VenueLedger) -> None:
    report = ledger.query(_at(10, 20), batch=ledger.batch(0))
    assert _hall_map(report)["东厅"] == ["T17"]
    assert _hall_map(report)["西厅"] == ["E8"]
    assert _conflict_halls(report) == {"北厅": ["L5", "N3"]}
    verdicts = {verdict.document: verdict for verdict in report.evidence}
    assert verdicts["S1"].effective
    assert verdicts["H1"].effective
    conflict = report.conflicts[0]
    assert conflict.begin == _at(10, 20)
    assert conflict.end == _at(10, 30)


def test_batch_two_holds_the_whole_connected_group(ledger: VenueLedger) -> None:
    report = ledger.query(_at(10, 20), batch=ledger.batch(1))
    halls = _hall_map(report)
    assert halls["北厅"] == ["N3", "T17"]
    assert halls["西厅"] == ["L5"]
    assert halls["东厅"] == ["E8"]
    assert _conflict_halls(report) == {"北厅": ["N3", "T17"]}
    verdicts = {verdict.document: verdict for verdict in report.evidence}
    for document in ("S1", "P1", "Q1"):
        assert not verdicts[document].effective
        assert verdicts[document].code == AWAITING_RULING
    assert verdicts["H1"].code == PRECONDITION_FAILED
    group = next(group for group in report.groups
                 if {member.document for member in group.members}
                 == {"S1", "P1", "Q1"})
    assert group.ruling is None


def test_batch_three_ruling_activates_s1_and_q1(ledger: VenueLedger) -> None:
    view = ledger.batch(2)
    report_1020 = ledger.query(_at(10, 20), batch=view)
    assert _hall_map(report_1020)["东厅"] == ["T17"]
    assert _hall_map(report_1020)["西厅"] == ["E8"]
    assert _conflict_halls(report_1020) == {"北厅": ["L5", "N3"]}

    report_1047 = ledger.query(_at(10, 47), batch=view)
    halls = _hall_map(report_1047)
    assert halls["西厅"] == ["T17"]
    assert halls["北厅"] == ["L5"]
    assert halls["南厅"] == ["E8"]
    assert halls["东厅"] == ["F2"]
    assert halls["小厅"] == ["G6"]
    assert report_1047.conflicts == ()
    verdicts = {verdict.document: verdict
                for verdict in view.verdicts}
    assert verdicts["S1"].code == APPROVED
    assert verdicts["Q1"].code == APPROVED
    assert verdicts["P1"].code == "REJECTED"
    assert verdicts["H1"].effective
    ruling = next(group for group in report_1047.groups if group.ruling)
    assert ruling.approved == ("Q1", "S1")
    assert {member.document for member in ruling.members} == {"S1", "P1", "Q1"}


def test_batch_four_r1_invalidates_the_old_ruling(ledger: VenueLedger) -> None:
    view = ledger.batch(3)
    report = ledger.query(_at(10, 20), batch=view)
    halls = _hall_map(report)
    assert halls["北厅"] == ["N3", "T17"]
    assert halls["西厅"] == ["L5"]
    assert halls["东厅"] == ["E8"]
    assert _conflict_halls(report) == {"北厅": ["N3", "T17"]}

    narrow = ledger.query(_at(10, 15), _at(10, 30), hall="北厅", batch=view)
    assert _conflict_halls(narrow) == {"北厅": ["N3", "T17"]}
    documents = {verdict.document: verdict for verdict in narrow.evidence}
    assert "R1" in documents
    assert not documents["R1"].effective
    assert documents["H1"].code == PRECONDITION_FAILED
    assert "expected S1@1" in documents["H1"].detail
    group = next(group for group in narrow.groups
                 if {member.document for member in group.members}
                 == {"S1", "P1", "Q1", "R1"})
    assert "RULING-3" in group.stale_rulings
    assert group.ruling is None


def test_historical_batches_remain_queryable(ledger: VenueLedger) -> None:
    first = ledger.query(_at(10, 20), batch=ledger.batch(0))
    second = ledger.query(_at(10, 20), batch=ledger.batch(1))
    third = ledger.query(_at(10, 20), batch=ledger.batch(2))
    fourth = ledger.query(_at(10, 20), batch=ledger.batch(3))
    assert _conflict_halls(first) == {"北厅": ["L5", "N3"]}
    assert _conflict_halls(second) == {"北厅": ["N3", "T17"]}
    assert _conflict_halls(third) == {"北厅": ["L5", "N3"]}
    assert _conflict_halls(fourth) == {"北厅": ["N3", "T17"]}
    assert [view.index for view in ledger.batches] == [0, 1, 2, 3]
    assert len(ledger.batch(0).lines) == 2
    assert len(ledger.batch(3).lines) == 5
    assert len(ledger.batch(2).rulings) == 1


def test_import_order_does_not_change_results() -> None:
    reversed_ledger = build_ledger(reverse_order=True)
    canonical = build_ledger()
    for index in range(4):
        left = reversed_ledger.query(_at(10, 20), batch=reversed_ledger.batch(index))
        right = canonical.query(_at(10, 20), batch=canonical.batch(index))
        assert _hall_map(left) == _hall_map(right)
        assert _conflict_halls(left) == _conflict_halls(right)
        assert ({(v.document, v.code) for v in left.evidence}
                == {(v.document, v.code) for v in right.evidence})


def test_single_hall_matches_full_venue_query(ledger: VenueLedger) -> None:
    view = ledger.batch(2)
    full = ledger.query(_at(9), _at(12), batch=view)
    for hall in HALLS.values():
        single = ledger.query(_at(9), _at(12), hall=hall, batch=view)
        assert {(oc.uid, oc.begin, oc.end) for oc in single.occupancies} == {
            (oc.uid, oc.begin, oc.end)
            for oc in full.occupancies if oc.hall == hall
        }
        assert {c.begin for c in single.conflicts} == {
            c.begin for c in full.conflicts if c.hall == hall
        }


def _normalize_windows(occupancies: List[Occupancy]) -> List[Tuple]:
    per_uid: Dict[str, List[Occupancy]] = {}
    for occupancy in occupancies:
        per_uid.setdefault(occupancy.uid, []).append(occupancy)
    normalized = []
    for uid, slices in per_uid.items():
        slices.sort(key=lambda item: (item.begin, item.end))
        merged: List[Tuple] = []
        for occupancy in slices:
            record = (uid, occupancy.hall, occupancy.begin, occupancy.end)
            if (merged and merged[-1][1] == occupancy.hall
                    and merged[-1][3] == occupancy.begin):
                merged[-1] = (uid, occupancy.hall, merged[-1][2], occupancy.end)
            else:
                merged.append(record)
        normalized.extend(merged)
    return sorted(normalized)


def test_split_windows_reconstruct_the_same_occupancy(ledger: VenueLedger) -> None:
    view = ledger.batch(2)
    whole = ledger.query(_at(9), _at(12), batch=view)
    cuts = [_at(9), _at(10), _at(10, 30), _at(11), _at(12)]
    pieces: List[Occupancy] = []
    for begin, end in zip(cuts, cuts[1:]):
        pieces.extend(ledger.query(begin, end, batch=view).occupancies)
    assert _normalize_windows(list(whole.occupancies)) == _normalize_windows(pieces)

    whole_conflicts = sorted(
        (c.hall, c.begin, c.end, tuple(k.uid for k in c.occupants))
        for c in whole.conflicts)
    split_conflicts = []
    for begin, end in zip(cuts, cuts[1:]):
        split_conflicts.extend(
            (c.hall, c.begin, c.end, tuple(k.uid for k in c.occupants))
            for c in ledger.query(begin, end, batch=view).conflicts)
    assert whole_conflicts == sorted(split_conflicts)


def test_half_open_window_excludes_end_instant(ledger: VenueLedger) -> None:
    view = ledger.batch(0)
    inside = ledger.query(_at(10, 15), _at(10, 30), hall="北厅", batch=view)
    assert any(isinstance(c, Conflict) for c in inside.conflicts)
    at_end = ledger.query(_at(10, 30), hall="北厅", batch=view)
    assert all("N3" not in (key.uid for key in c.occupants)
               for c in at_end.conflicts)


def test_incomplete_document_does_not_compete() -> None:
    ledger = VenueLedger()
    ledger.import_ics(registration_ics(), source="front-desk")
    broken = SwitchLine.direct(
        "B1", "1", _at(10), _at(11),
        [Move("T17", ""), Move("L5", "北厅")], complete=False)
    ledger.submit_line(broken)
    view = ledger.seal_batch()
    verdict = view.verdict("B1")
    assert verdict.code == INCOMPLETE
    report = ledger.query(_at(10, 20), batch=view)
    assert _hall_map(report)["北厅"] == ["N3", "T17"]


def test_takeover_requires_whole_window_coverage() -> None:
    ledger = VenueLedger()
    ledger.import_ics(registration_ics(), source="front-desk")
    s1 = SwitchLine.direct(
        "S1", "1", _at(10, 15), _at(10, 25),
        [Move("T17", "西厅"), Move("L5", "北厅")])
    h1 = SwitchLine.takeover(
        "H1", "1", _at(10, 15), _at(10, 30),
        [Move("T17", "东厅")],
        [Predecessor("T17", "S1", "1")])
    ledger.submit_line(s1)
    ledger.submit_line(h1)
    view = ledger.seal_batch()
    assert view.verdict("S1").code == UNCONTESTED
    verdict = view.verdict("H1")
    assert verdict.code == PRECONDITION_FAILED
    assert "whole window" in verdict.detail


def test_takeover_can_build_on_a_confirmed_swap(ledger: VenueLedger) -> None:
    view = ledger.batch(2)
    h1 = view.verdict("H1")
    assert h1.effective
    line = view.line("H1")
    assert line.kind == "TAKEOVER"
    predecessor = line.predecessors[0]
    assert predecessor.ref == VersionRef("S1", "1")


def test_identical_target_hall_still_conflicts() -> None:
    ledger = VenueLedger()
    ledger.import_ics(registration_ics(), source="front-desk")
    ledger.submit_line(SwitchLine.direct(
        "A1", "1", _at(10, 40), _at(10, 50),
        [Move("T17", "西厅"), Move("L5", "北厅")]))
    ledger.submit_line(SwitchLine.direct(
        "A2", "1", _at(10, 45), _at(10, 55),
        [Move("T17", "西厅"), Move("L5", "北厅")]))
    view = ledger.seal_batch()
    assert {view.verdict(doc).code for doc in ("A1", "A2")} == {AWAITING_RULING}
    group = view.groups[0]
    assert {member.document for member in group.members} == {"A1", "A2"}


def test_ruling_version_signature_must_match() -> None:
    ledger = VenueLedger()
    ledger.import_ics(registration_ics(), source="front-desk")
    ledger.submit_line(SwitchLine.direct(
        "A1", "1", _at(10, 40), _at(10, 50), [Move("T17", "西厅")]))
    ledger.submit_line(SwitchLine.direct(
        "A2", "1", _at(10, 45), _at(10, 55), [Move("T17", "东厅")]))
    ledger.submit_ruling(Ruling.create(
        "OLD", [("A1", "0"), ("A2", "1")], ["A1"]))
    view = ledger.seal_batch()
    assert {view.verdict(doc).code for doc in ("A1", "A2")} == {AWAITING_RULING}
    group = view.groups[0]
    assert "OLD" in group.stale_rulings


def test_document_and_ruling_ics_round_trip() -> None:
    lines, rulings = parse_documents(S1_ICS)
    assert len(lines) == 1
    line = lines[0]
    assert line.document == "S1"
    assert line.window == (_at(10), _at(11))
    assert {(move.uid, move.hall) for move in line.moves} == {
        ("T17", "西厅"), ("L5", "北厅")}
    rendered, rendered_rulings = parse_documents(render_document(line))
    assert rendered[0].ref == line.ref
    assert rendered[0].window == line.window

    _, parsed_rulings = parse_documents(RULING_ICS)
    ruling = parsed_rulings[0]
    assert ruling.approved == frozenset({"S1", "Q1"})
    assert {item.document for item in ruling.items} == {"S1", "P1", "Q1"}
    again = parse_documents(render_ruling(ruling))[1][0]
    assert again.signature == ruling.signature
    assert again.approved == ruling.approved


def test_timeline_venue_entry_point() -> None:
    calendar = Calendar(imports=registration_ics())
    report = calendar.timeline.venue_query(_at(10, 20))
    assert _conflict_halls(report) == {"北厅": ["N3", "T17"]}
    ledger = calendar.timeline.venue_ledger(source="front-desk")
    docs, _ = parse_documents(S1_ICS)
    ledger.submit_line(docs[0])
    ledger.seal_batch()
    report = calendar.timeline.venue_query(_at(10, 20), ledger=ledger)
    assert _hall_map(report)["西厅"] == ["T17"]
    # the ordinary calendar timeline keeps working unchanged
    assert {event.uid for event in calendar.timeline.at(_at(10, 20))} == {
        "T17", "L5", "E8", "F2", "G6", "N3"}


def test_naive_datetime_registrations_are_rejected() -> None:
    ledger = VenueLedger()
    ics_text = (
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:x\n"
        "BEGIN:VEVENT\nUID:NAIVE\n"
        "DTSTART:20261126T100000\nDTEND:20261126T110000\n"
        "LOCATION:北厅\nEND:VEVENT\nEND:VCALENDAR\n")
    ledger.import_ics(ics_text)
    assert ledger.ignored_events[0][1] == "NAIVE"
    assert "timezone" in ledger.ignored_events[0][2]
