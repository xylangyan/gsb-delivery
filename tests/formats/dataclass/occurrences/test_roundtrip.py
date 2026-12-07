from decimal import Decimal

from tests.fixtures.occurrence import SmallOrder
from xsdata.formats.dataclass.occurrences import (
    get_occurrence_table,
    set_occurrence_value,
)
from xsdata.formats.dataclass.parsers import OccurrenceXmlParser, XmlParser
from xsdata.formats.dataclass.parsers.config import ParserConfig
from xsdata.formats.dataclass.serializers import (
    OccurrenceXmlSerializer,
    XmlSerializer,
)
from xsdata.formats.dataclass.serializers.config import SerializerConfig

ROUNDS_XML = (
    '<smallOrder xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    "<code>S</code>"
    "<code>S</code>"
    '<measure xsi:nil="true"/>'
    "<code>S</code>"
    "<measure>0</measure>"
    "</smallOrder>"
)
EDITED_XML = (
    "<smallOrder>"
    "<code>S</code>"
    "<code>S</code>"
    "<measure>4</measure>"
    "<code>S</code>"
    "<measure>0</measure>"
    "</smallOrder>"
)
NO_DECLARATION = SerializerConfig(xml_declaration=False)


def test_rerender_keeps_missing_nil_and_value_rounds() -> None:
    order = OccurrenceXmlParser().from_string(ROUNDS_XML, SmallOrder)
    serializer = OccurrenceXmlSerializer(config=NO_DECLARATION)

    assert serializer.render(order) == (
        "<smallOrder>"
        "<code>S</code>"
        "<code>S</code>"
        '<measure xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:nil="true"/>'
        "<code>S</code>"
        "<measure>0</measure>"
        "</smallOrder>"
    )


def test_edit_by_real_occurrence_ordinal() -> None:
    order = OccurrenceXmlParser().from_string(ROUNDS_XML, SmallOrder)
    table = get_occurrence_table(order)
    assert table is not None

    set_occurrence_value(order, 1, "measure", Decimal(4))

    assert table[1]["measure"] is None
    assert table.live_value(order, table[1], "measure") == Decimal(4)
    assert table[1].state("measure").value == "nil"

    serializer = OccurrenceXmlSerializer(config=NO_DECLARATION)
    assert serializer.render(order) == EDITED_XML
    assert [record.anchor_value for record in table] == ["S", "S", "S"]


def test_direct_list_edit_preserves_other_rounds() -> None:
    order = OccurrenceXmlParser().from_string(ROUNDS_XML, SmallOrder)
    order.measure[1] = Decimal(4)

    serializer = OccurrenceXmlSerializer(config=NO_DECLARATION)
    assert serializer.render(order) == EDITED_XML


def test_mark_occurrence_missing() -> None:
    order = OccurrenceXmlParser().from_string(EDITED_XML, SmallOrder)
    table = get_occurrence_table(order)
    assert table is not None

    set_occurrence_value(order, 0, "measure", None)
    assert OccurrenceXmlSerializer(config=NO_DECLARATION).render(order) == (
        "<smallOrder>"
        "<code>S</code>"
        '<measure xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:nil="true"/>'
        "<code>S</code>"
        "<measure>4</measure>"
        "<code>S</code>"
        "<measure>0</measure>"
        "</smallOrder>"
    )


def test_note_keeps_its_round_position() -> None:
    order = OccurrenceXmlParser().from_string(
        "<smallOrder>"
        "<code>S</code>"
        "<note>first round</note>"
        "<measure>5</measure>"
        "<code>S</code>"
        "<code>S</code>"
        "<measure>0</measure>"
        "</smallOrder>",
        SmallOrder,
    )
    serializer = OccurrenceXmlSerializer(config=NO_DECLARATION)

    assert serializer.render(order) == (
        "<smallOrder>"
        "<code>S</code>"
        "<note>first round</note>"
        "<measure>5</measure>"
        "<code>S</code>"
        "<code>S</code>"
        "<measure>0</measure>"
        "</smallOrder>"
    )


def test_orphan_measure_is_not_emitted() -> None:
    order = OccurrenceXmlParser().from_string(
        "<smallOrder><measure>4</measure><code>S</code><measure>0</measure>"
        "</smallOrder>",
        SmallOrder,
    )
    serializer = OccurrenceXmlSerializer(config=NO_DECLARATION)

    assert serializer.render(order) == (
        "<smallOrder><code>S</code><measure>0</measure></smallOrder>"
    )


def test_plain_config_keeps_default_serializer_behavior() -> None:
    order = XmlParser().from_string(EDITED_XML, SmallOrder)

    assert XmlSerializer(config=NO_DECLARATION).render(order) == (
        "<smallOrder>"
        "<code>S</code>"
        "<measure>4</measure>"
        "<code>S</code>"
        "<measure>0</measure>"
        "<code>S</code>"
        "</smallOrder>"
    )


def test_config_flag_enables_occurrence_mode() -> None:
    order = XmlParser(
        config=ParserConfig(preserve_occurrences=True)
    ).from_string(ROUNDS_XML, SmallOrder)
    serializer = XmlSerializer(
        config=SerializerConfig(xml_declaration=False, preserve_occurrences=True)
    )

    assert OccurrenceXmlSerializer(config=NO_DECLARATION).render(order) == (
        serializer.render(order)
    )


def test_appended_anchor_does_not_shift_existing_occurrences() -> None:
    order = OccurrenceXmlParser().from_string(ROUNDS_XML, SmallOrder)
    order.code.append("S")

    assert OccurrenceXmlSerializer(config=NO_DECLARATION).render(order) == (
        "<smallOrder>"
        "<code>S</code>"
        "<code>S</code>"
        '<measure xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:nil="true"/>'
        "<code>S</code>"
        "<measure>0</measure>"
        "<code>S</code>"
        "</smallOrder>"
    )
