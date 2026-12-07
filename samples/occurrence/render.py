"""Regenerate the occurrence sample XML and state tables."""

from decimal import Decimal
from pathlib import Path

from samples.occurrence.small_order import SmallOrder
from xsdata.formats.dataclass.occurrences import (
    get_occurrence_table,
    set_occurrence_value,
)
from xsdata.formats.dataclass.parsers import OccurrenceXmlParser
from xsdata.formats.dataclass.serializers import OccurrenceXmlSerializer
from xsdata.formats.dataclass.serializers.config import SerializerConfig

ROOT = Path(__file__).parent


def load(name: str) -> SmallOrder:
    return OccurrenceXmlParser().from_path(ROOT / name, SmallOrder)


def main() -> None:
    serializer = OccurrenceXmlSerializer(config=SerializerConfig(indent="  "))

    order = load("original.xml")
    table = get_occurrence_table(order)
    (ROOT / "state_table.md").write_text(
        "# Original occurrence states\n\n" + table.to_markdown() + "\n"
    )

    set_occurrence_value(order, 1, "measure", Decimal(4))
    (ROOT / "edited.xml").write_text(serializer.render(order))
    (ROOT / "edited_table.md").write_text(
        "# Edited occurrence states\n\n"
        "The second round changed from explicit nil to the value `4`; the first and\n"
        "third rounds kept their original states.\n\n"
        + table.to_markdown(live=True)
        + "\n"
    )

    note = load("note.xml")
    (ROOT / "note_table.md").write_text(
        "# Note appears before the measurement\n\n"
        "The note belongs only to the round where it originally appeared. It is not\n"
        "copied to the later rounds.\n\n"
        + get_occurrence_table(note).to_markdown()
        + "\n"
    )

    orphan = load("orphan.xml")
    (ROOT / "orphan_table.md").write_text(
        "# Measurement without an anchor\n\n"
        "The leading measurement has no preceding anchor. It is kept aside as an\n"
        "unattributed occurrence and is not assigned to any round.\n\n"
        + get_occurrence_table(orphan).to_markdown()
        + "\n"
    )


if __name__ == "__main__":
    main()
