import datetime

import pytest

from pyexcel_ods3 import save_data
from pyexcel_ods3.reconcile import (
    ORDER_DS,
    ORDER_SD,
    Batch,
    BatchEvent,
    IntakeReconciler,
    ReconcileError,
    Ticket,
    build_witnesses,
    parse_duration_text,
    reconcile,
    verify_source_cells,
    write_witness_table,
)

DAY = datetime.date(2026, 12, 5)
NEXT_DAY = datetime.date(2026, 12, 6)


def _fixture(path):
    """Emulate the old exporter: two time cells, same ODS type."""
    rows = [
        ["order_id", "first_cell", "second_cell"],
        ["A", datetime.time(1, 0), datetime.timedelta(hours=2)],
        ["B", datetime.time(0, 0), datetime.timedelta(hours=2)],
        ["A2", datetime.time(1, 0), datetime.timedelta(hours=2)],
        ["C", datetime.time(23, 0), datetime.timedelta(hours=2)],
        ["D", datetime.time(0, 30), datetime.timedelta(hours=1)],
        ["X", datetime.time(5, 0), datetime.timedelta(hours=1)],
    ]
    save_data(str(path), {"orders": rows})
    return str(path)


def _ticket(order_id, **overrides):
    values = dict(
        order_id=order_id,
        workday=DAY,
        machine="M1",
        first_cell=1,
        second_cell=2,
        layouts=(ORDER_SD, ORDER_DS),
    )
    values.update(overrides)
    return Ticket(**values)


def test_native_old_cells_are_indistinguishable(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    assert intake.sheet.time_texts("A", 1, 2) == (
        "PT01H00M00S", "PT02H00M00S", 1
    )
    assert parse_duration_text("PT01H00M00S") == 3600
    assert parse_duration_text("PT02H00M00S") == 7200


def test_alone_ambiguous_with_b_confirmed(tmp_path):
    path = _fixture(tmp_path / "old.ods")

    alone = IntakeReconciler(path, header_row=0)
    alone.audit([_ticket("A")])
    result = alone.lookup("A")
    assert result.status == "ambiguous"
    assert not result.unique
    assert {
        (item.start_offset, item.end_offset)
        for item in result.candidates
    } == {(3600, 10800), (7200, 10800)}
    layouts = {item.layout for item in result.candidates}
    assert layouts == {ORDER_SD, ORDER_DS}

    joint = IntakeReconciler(path, header_row=0)
    joint.audit(
        [
            _ticket("A"),
            _ticket("B", layouts=(ORDER_SD,), fixed_layout=ORDER_SD),
        ]
    )
    a = joint.lookup("A")
    b = joint.lookup("B")
    assert b.unique
    assert (b.candidates[0].start_offset, b.candidates[0].end_offset) == (
        0, 7200
    )
    assert a.unique
    assert (a.candidates[0].start_offset, a.candidates[0].end_offset) == (
        7200, 10800
    )
    assert a.candidates[0].layout == ORDER_DS
    assert a.candidates[0].start == b.candidates[0].end


def test_genuine_pre_two_conflict_does_not_move_b(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    intake.audit(
        [
            _ticket("B", layouts=(ORDER_SD,), fixed_layout=ORDER_SD),
            _ticket(
                "A2",
                start_range=(datetime.time(0, 0), datetime.time(1, 30)),
            ),
        ]
    )
    b = intake.lookup("B")
    a2 = intake.lookup("A2")
    assert b.status == "resolved"
    assert b.candidates[0].machine == "M1"
    assert (b.candidates[0].start_offset, b.candidates[0].end_offset) == (
        0, 7200
    )
    assert a2.status == "conflict"
    assert a2.conflicts_with == ("B",)
    assert not a2.candidates


def test_cross_midnight_checked_with_next_day_machine_work(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    intake.audit(
        [
            _ticket(
                "C",
                start_range=(datetime.time(23, 0), datetime.time(23, 0)),
            ),
            _ticket("D", workday=NEXT_DAY),
        ]
    )
    c = intake.lookup("C")
    d = intake.lookup("D")
    assert c.unique
    assert c.candidates[0].end.date() == NEXT_DAY
    assert c.candidates[0].end.hour == 1
    assert d.unique
    assert (d.candidates[0].start_offset, d.candidates[0].end_offset) == (
        3600, 5400
    )
    assert d.candidates[0].start == c.candidates[0].end

    alone = IntakeReconciler(path, header_row=0)
    alone.audit([_ticket("D", workday=NEXT_DAY)])
    assert alone.lookup("D").status == "ambiguous"


def test_cross_midnight_real_overlap_is_reported(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    intake.audit(
        [
            _ticket(
                "C",
                start_range=(datetime.time(23, 0), datetime.time(23, 0)),
            ),
            _ticket(
                "D",
                workday=NEXT_DAY,
                fixed_layout=ORDER_SD,
            ),
        ]
    )
    c = intake.lookup("C")
    d = intake.lookup("D")
    assert c.unique
    assert d.status == "conflict"
    assert d.conflicts_with == ("C",)


def test_ambiguity_produces_two_batch_witnesses(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    intake.audit([_ticket("A")])
    witnesses = build_witnesses(
        intake._tickets,
        intake.all_results(),
        target_order_id="A",
        limit=2,
    )
    assert len(witnesses) == 2
    intervals = {
        witness.target_interval() for witness in witnesses
    }
    assert len(intervals) == 2

    artefacts = []
    for index, witness in enumerate(witnesses, start=1):
        target = tmp_path / ("w%d.ods" % index)
        artefact = write_witness_table(
            str(target),
            witness,
            source=intake.sheet,
            tickets=intake._tickets,
        )
        artefacts.append(artefact)
        assert artefact["read_back"][0]["order_id"] == "A"
        assert artefact["read_back"][0]["source_row"] == 1
    written_start = {
        item["text"]
        for artefact in artefacts
        for item in artefact["written_time_cells"]
        if item["column"] == "start_time"
    }
    assert written_start == {"PT01H00M00S", "PT02H00M00S"}
    for index, artefact in enumerate(artefacts, start=1):
        expected = witnesses[index - 1].target_interval()[0]
        written = [
            item["text"]
            for item in artefact["written_time_cells"]
            if item["row"] == 1 and item["column"] == "start_time"
        ][0]
        assert written == "PT%02dH00M00S" % expected.hour
    for artefact in artefacts:
        for check in artefact["source_checks"]:
            assert check["cells"]["first"]["text"] == "PT01H00M00S"
            assert check["cells"]["second"]["text"] == "PT02H00M00S"
            assert check["source_row"] == 1
    assert intake.sheet.read_count == 1


def test_unique_and_conflict_witnesses_roundtrip(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    intake.audit(
        [
            _ticket("A"),
            _ticket("B", layouts=(ORDER_SD,), fixed_layout=ORDER_SD),
        ]
    )
    witnesses = build_witnesses(
        intake._tickets,
        intake.all_results(),
        target_order_id="A",
    )
    assert len(witnesses) == 1
    artefact = write_witness_table(
        str(tmp_path / "joint.ods"),
        witnesses[0],
        source=intake.sheet,
        tickets=intake._tickets,
    )
    assert artefact["read_back"][0]["duration_seconds"] == 3600
    assert artefact["read_back"][1]["duration_seconds"] == 7200
    written = {
        item["column"]: item["text"]
        for item in artefact["written_time_cells"]
        if item["row"] == 1
    }
    assert written["start_time"] == "PT02H00M00S"
    assert written["duration"] == "PT01H00M00S"

    conflict = IntakeReconciler(path, header_row=0)
    conflict.audit(
        [
            _ticket("B", layouts=(ORDER_SD,), fixed_layout=ORDER_SD),
            _ticket(
                "A2",
                start_range=(datetime.time(0, 0), datetime.time(1, 30)),
            ),
        ]
    )
    assert build_witnesses(
        conflict._tickets, conflict.all_results(), target_order_id="A2"
    ) == []


def test_duplicate_seconds_are_resolved_by_row_not_value(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    intake.audit(
        [
            _ticket("A"),
            _ticket("A2", workday=NEXT_DAY),
        ]
    )
    assert intake.lookup("A").status == "ambiguous"
    assert intake.lookup("A").source_row == 1
    assert intake.lookup("A2").status == "ambiguous"
    assert intake.lookup("A2").source_row == 3
    assert intake.lookup("A").candidates[0].start.date() == DAY
    assert intake.lookup("A2").candidates[0].start.date() == NEXT_DAY
    checks = intake.verify_source_unchanged()
    assert [item["order_id"] for item in checks] == ["A", "A2"]
    assert [item["source_row"] for item in checks] == [1, 3]
    for check in checks:
        assert check["cells"]["first"]["text"] == "PT01H00M00S"
        assert check["cells"]["second"]["text"] == "PT02H00M00S"


def test_shared_template_forces_one_column_order():
    tickets = [
        _ticket(
            "A",
            machine="M1",
            template_key="T",
            cells={1: "PT01H00M00S", 2: "PT02H00M00S"},
        ),
        _ticket(
            "B",
            machine="M2",
            template_key="T",
            cells={1: "PT00H00M00S", 2: "PT02H00M00S"},
        ),
    ]
    results = reconcile(Batch(tickets=tickets))
    assert results["A"].unique
    assert results["B"].unique
    assert results["A"].candidates[0].layout == ORDER_SD
    assert results["B"].candidates[0].layout == ORDER_SD


def test_no_shared_order_is_template_conflict():
    tickets = [
        _ticket(
            "A",
            template_key="T",
            cells={1: "PT01H00M00S", 2: "PT02H00M00S"},
        ),
        _ticket(
            "C",
            template_key="T",
            cells={1: "PT25H00M00S", 2: "PT02H00M00S"},
        ),
    ]
    results = reconcile(Batch(tickets=tickets))
    assert results["A"].status == "conflict"
    assert results["C"].status == "conflict"


def test_external_event_cannot_be_relocated():
    tickets = [
        _ticket(
            "A",
            cells={1: "PT01H00M00S", 2: "PT02H00M00S"},
        )
    ]
    event = BatchEvent(
        machine="M1",
        start=datetime.datetime(2026, 12, 5, 1, 30),
        end=datetime.datetime(2026, 12, 5, 1, 45),
        label="hand-over",
    )
    results = reconcile(Batch(tickets=tickets, events=[event]))
    assert results["A"].unique
    assert (results["A"].candidates[0].start_offset,
            results["A"].candidates[0].end_offset) == (7200, 10800)
    assert results["A"].candidates[0].layout == ORDER_DS


def test_large_batch_reads_once_and_witness_is_scoped(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    tickets = [
        _ticket("A"),
        _ticket("B", layouts=(ORDER_SD,), fixed_layout=ORDER_SD),
        _ticket("X", machine="M2", layouts=(ORDER_SD,), fixed_layout=ORDER_SD),
    ]
    intake.audit(tickets)
    assert intake.sheet.read_count == 1
    results = intake.all_results()
    assert results["A"].unique
    assert results["B"].unique
    assert results["X"].unique

    witnesses = build_witnesses(
        intake._tickets,
        results,
        target_order_id="A",
        max_tickets=2,
    )
    assert len(witnesses) == 1
    assert witnesses[0].scoped
    assert {item.order_id for item in witnesses[0].assignments} == {"A", "B"}
    assert intake.sheet.read_count == 1
    assert intake.lookup("X").source_row == 6


def test_malformed_or_impossible_source_is_not_zeroed():
    with pytest.raises(ValueError):
        parse_duration_text("PT1H2M")
    with pytest.raises(ValueError):
        parse_duration_text("PT01H60M00S")
    ticket = _ticket(
        "A", cells={1: "PT01H00M00S", 2: "PT00H00M00S"}
    )
    one_way = reconcile(Batch(tickets=[ticket]))["A"]
    assert one_way.status == "resolved"
    assert one_way.candidates[0].layout == ORDER_DS
    assert one_way.candidates[0].duration_seconds == 3600

    no_way = _ticket(
        "A",
        cells={1: "PT25H00M00S", 2: "PT02H00M00S"},
        layouts=(ORDER_DS,),
        fixed_layout=ORDER_DS,
    )
    assert reconcile(Batch(tickets=[no_way]))["A"].status == "conflict"


def test_end_window_can_describe_post_midnight_finish(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    intake.audit(
        [
            _ticket(
                "C",
                start_range=("23:00", "23:00"),
                end_range=("01:00", "01:00"),
            )
        ]
    )
    c = intake.lookup("C")
    assert c.unique
    assert c.candidates[0].start.hour == 23
    assert c.candidates[0].end.date() == NEXT_DAY
    assert c.candidates[0].end.hour == 1


def test_source_provenance_is_per_interval(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    intake.audit([_ticket("A")])
    payload = intake.lookup("A").as_json()
    assert len(payload["intervals"]) == 2
    for interval in payload["intervals"]:
        assert interval["source"]["order_id"] == "A"
        assert interval["source"]["source_row"] == 1
        assert interval["source"]["physical_cells"] == {
            "first": "PT01H00M00S",
            "second": "PT02H00M00S",
        }
    starts = {item["start_clock"] for item in payload["intervals"]}
    assert starts == {"01:00", "02:00"}


def test_source_lookup_wrong_order_id_fails(tmp_path):
    path = _fixture(tmp_path / "old.ods")
    intake = IntakeReconciler(path, header_row=0)
    with pytest.raises(KeyError):
        intake.audit([_ticket("not-in-old-table")])
