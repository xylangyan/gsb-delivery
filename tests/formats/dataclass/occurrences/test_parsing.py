from decimal import Decimal

from tests.fixtures.occurrence import SmallOrder
from xsdata.formats.dataclass.occurrences import (
    MISSING,
    OccurrenceState,
    get_occurrence_table,
)
from xsdata.formats.dataclass.parsers import OccurrenceXmlParser, XmlParser
from xsdata.formats.dataclass.parsers.bases import RecordParser
from xsdata.formats.dataclass.parsers.config import ParserConfig
from xsdata.formats.dataclass.parsers.handlers import XmlEventHandler
from xsdata.models.enums import EventType


def test_three_rounds_preserve_original_states() -> None:
    xml = (
        '<smallOrder xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        "<code>S</code>"
        "<code>S</code>"
        '<measure xsi:nil="true"/>'
        "<code>S</code>"
        "<measure>0</measure>"
        "</smallOrder>"
    )

    order = OccurrenceXmlParser().from_string(xml, SmallOrder)
    table = get_occurrence_table(order)

    assert table is not None
    assert len(table) == 3
    assert [record.index for record in table] == [0, 1, 2]
    assert [record.anchor_value for record in table] == ["S", "S", "S"]
    assert [record.state("measure") for record in table] == [
        OccurrenceState.MISSING,
        OccurrenceState.NIL,
        OccurrenceState.VALUE,
    ]
    assert [record["measure"] for record in table] == [MISSING, None, Decimal(0)]
    assert order.measure == [MISSING, None, Decimal(0)]


def test_repeated_display_code_is_not_a_unique_key() -> None:
    table = get_occurrence_table(
        OccurrenceXmlParser().from_string(
            "<smallOrder><code>S</code><code>S</code><code>S</code></smallOrder>",
            SmallOrder,
        )
    )

    assert table is not None
    assert [record.index for record in table] == [0, 1, 2]
    assert {record.anchor_value for record in table} == {"S"}
    assert table[1].index == 1
    assert table[2].index == 2


def test_native_parser_child_events_match_rounds() -> None:
    parser = RecordParser(
        handler=XmlEventHandler,
        config=ParserConfig(preserve_occurrences=True),
    )
    parser.from_string(
        '<smallOrder xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        "<code>S</code>"
        "<code>S</code>"
        '<measure xsi:nil="true"/>'
        "<code>S</code>"
        "<measure>0</measure>"
        "</smallOrder>",
        SmallOrder,
    )

    child_events = [
        event
        for event in parser.events
        if event[0] in (EventType.START, EventType.END)
        and event[1] in {"code", "measure"}
    ]
    assert child_events == [
        ("start", "code", {}, {"xsi": "http://www.w3.org/2001/XMLSchema-instance"}),
        ("end", "code", "S", None),
        ("start", "code", {}, {"xsi": "http://www.w3.org/2001/XMLSchema-instance"}),
        ("end", "code", "S", None),
        (
            "start",
            "measure",
            {"{http://www.w3.org/2001/XMLSchema-instance}nil": "true"},
            {"xsi": "http://www.w3.org/2001/XMLSchema-instance"},
        ),
        ("end", "measure", None, None),
        ("start", "code", {}, {"xsi": "http://www.w3.org/2001/XMLSchema-instance"}),
        ("end", "code", "S", None),
        ("start", "measure", {}, {"xsi": "http://www.w3.org/2001/XMLSchema-instance"}),
        ("end", "measure", "0", None),
    ]


def test_default_parser_is_unchanged() -> None:
    order = XmlParser().from_string(
        "<smallOrder><code>S</code><code>S</code></smallOrder>", SmallOrder
    )

    assert order.code == ["S", "S"]
    assert order.measure == []
    assert order.note == []
    assert get_occurrence_table(order) is None


def test_note_before_measure_stays_in_its_round() -> None:
    xml = (
        "<smallOrder>"
        "<code>S</code>"
        "<note>first round</note>"
        "<measure>5</measure>"
        "<code>S</code>"
        "<code>S</code>"
        "<measure>0</measure>"
        "</smallOrder>"
    )

    table = get_occurrence_table(OccurrenceXmlParser().from_string(xml, SmallOrder))
    assert table is not None
    assert table[0].order == ["code", "note", "measure"]
    assert table[0]["note"] == "first round"
    assert table[1]["note"] is MISSING
    assert table[2]["note"] is MISSING


def test_measure_without_anchor_is_unattributed() -> None:
    xml = (
        "<smallOrder>"
        "<measure>4</measure>"
        "<code>S</code>"
        "<measure>0</measure>"
        "</smallOrder>"
    )

    table = get_occurrence_table(OccurrenceXmlParser().from_string(xml, SmallOrder))
    assert table is not None
    assert len(table) == 1
    assert len(table.orphans) == 1

    orphan = table.orphans[0]
    assert orphan.name == "measure"
    assert orphan.value == Decimal(4)
    assert orphan.state == "value"
    assert orphan.reason == "no-anchor"
    assert orphan.cannot_assign is True
    assert table.to_markdown().splitlines()[-1].endswith("| no |")


def test_interleaved_groups_use_their_own_latest_anchor() -> None:
    from tests.fixtures.occurrence import MultiGroup

    xml = (
        '<multiGroup xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        "<code>S</code>"
        "<code>S</code>"
        '<measure xsi:nil="true"/>'
        "<tag>T</tag>"
        "<other>9</other>"
        "<code>S</code>"
        "<measure>0</measure>"
        "</multiGroup>"
    )

    group = get_occurrence_table(
        OccurrenceXmlParser().from_string(xml, MultiGroup)
    )
    assert group is not None
    assert len(group) == 4
    assert [record.index for record in group.records(1)] == [0, 1, 2]
    assert [record.index for record in group.records(2)] == [0]
    assert group.records(2)[0]["other"] == 9
    assert group.records(1)[1]["measure"] is None
    assert group.records(1)[2]["measure"] == 0
    assert "measure" not in group.records(2)[0].parsed_values
