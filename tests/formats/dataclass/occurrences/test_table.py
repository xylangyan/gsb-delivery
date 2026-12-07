from decimal import Decimal

from tests.fixtures.occurrence import SmallOrder
from xsdata.formats.dataclass.occurrences import (
    MISSING,
    OccurrenceState,
    get_occurrence_table,
    render_state_table,
    set_occurrence_value,
)
from xsdata.formats.dataclass.parsers import OccurrenceXmlParser

ROUNDS_XML = (
    '<smallOrder xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    "<code>S</code>"
    "<code>S</code>"
    '<measure xsi:nil="true"/>'
    "<code>S</code>"
    "<measure>0</measure>"
    "</smallOrder>"
)


def test_rows_address_occurrences_by_sequence_and_index() -> None:
    table = get_occurrence_table(
        OccurrenceXmlParser().from_string(ROUNDS_XML, SmallOrder)
    )
    assert table is not None

    rows = table.rows()
    assert [row["occurrence"] for row in rows[:3]] == ["1:0", "1:1", "1:2"]
    assert [row["anchor_value"] for row in rows[:3]] == ["S", "S", "S"]
    assert [row["states"]["measure"] for row in rows[:3]] == [
        "missing",
        "nil",
        "value",
    ]
    assert rows[1]["state_keys"] == {
        "1:1:code": "value",
        "1:1:measure": "nil",
        "1:1:note": "missing",
    }
    assert [row["measure"] for row in rows[:3]] == [MISSING, None, Decimal(0)]


def test_snapshot_and_live_rows_separate_parse_from_edits() -> None:
    order = OccurrenceXmlParser().from_string(ROUNDS_XML, SmallOrder)
    table = get_occurrence_table(order)
    assert table is not None

    set_occurrence_value(order, 1, "measure", Decimal(4))

    assert table.snapshot()[1]["states"]["measure"] == "nil"
    assert table.snapshot()[1]["measure"] is None
    assert table.live_rows()[1]["states"]["measure"] == "value"
    assert table.live_rows()[1]["measure"] == Decimal(4)


def test_flat_rows_expose_every_column_state() -> None:
    table = get_occurrence_table(
        OccurrenceXmlParser().from_string(ROUNDS_XML, SmallOrder)
    )
    assert table is not None

    rows = table.flat_rows()
    assert [
        (row["occurrence"], row["column"], row["state"]) for row in rows
    ] == [
        ("1:0", "code", "value"),
        ("1:0", "measure", "missing"),
        ("1:0", "note", "missing"),
        ("1:1", "code", "value"),
        ("1:1", "measure", "nil"),
        ("1:1", "note", "missing"),
        ("1:2", "code", "value"),
        ("1:2", "measure", "value"),
        ("1:2", "note", "missing"),
    ]


def test_render_state_table_marks_unattributed_rows() -> None:
    order = OccurrenceXmlParser().from_string(
        "<smallOrder><measure>4</measure><code>S</code></smallOrder>",
        SmallOrder,
    )
    table = get_occurrence_table(order)
    assert table is not None

    markdown = render_state_table(table)
    lines = markdown.splitlines()
    assert "cannot_assign" in lines[0]
    assert "unattributed@4" in lines[-1]
    assert lines[-1].endswith("| no |")
    assert table.orphans[0].cannot_assign is True
    assert table.orphans[0].state == OccurrenceState.VALUE.value


def test_mark_missing_and_state_at_helpers() -> None:
    order = OccurrenceXmlParser().from_string(ROUNDS_XML, SmallOrder)
    table = get_occurrence_table(order)
    assert table is not None

    table.mark_missing(1, "measure", order)
    assert table.live_value(order, table[1], "measure") is MISSING
    assert order.measure[1] is MISSING
    assert table[1].state("measure") == OccurrenceState.NIL
