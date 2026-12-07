# Sequence occurrence sample

This sample demonstrates the opt-in occurrence-aware XML mode for a repeated
group that has no wrapper element per round. All columns of the group share the
same `sequence` ordinal, the `code` column is the anchor and the `measure`
column is nillable.

| Round | Code | Measurement |
| --- | --- | --- |
| 0 | S | absent |
| 1 | S | explicit `xsi:nil` |
| 2 | S | value `0` |

The two identical `S` codes are not unique keys; the rounds are addressed by the
real occurrence ordinal `1:0`, `1:1` and `1:2`.

## Files

- `small_order.py`: minimal dataclass with `anchor=True`
- `original.xml`: input with absent, nil and value rounds
- `edited.xml`: output after changing round `1` from nil to `4`
- `state_table.md`: original parse states
- `edited_table.md`: states after the edit
- `note.xml` / `note_table.md`: a note before the measurement in one round
- `orphan.xml` / `orphan_table.md`: a measurement without an anchor

## Run

```python
>>> from decimal import Decimal
>>> from xsdata.formats.dataclass.occurrences import (
...     get_occurrence_table,
...     set_occurrence_value,
... )
>>> from xsdata.formats.dataclass.parsers import OccurrenceXmlParser
>>> from xsdata.formats.dataclass.serializers import OccurrenceXmlSerializer
>>> from xsdata.formats.dataclass.serializers.config import SerializerConfig
>>> from samples.occurrence.small_order import SmallOrder
>>>
>>> from pathlib import Path
>>> order = OccurrenceXmlParser().from_path(
...     Path("samples/occurrence/original.xml"), SmallOrder
... )
>>> print(get_occurrence_table(order).to_markdown())
| occurrence | anchor | code | measure | note | cannot_assign |
| --- | --- | --- | --- | --- | --- |
| 1:0 | code=S | S | - | - | yes |
| 1:1 | code=S | S | <nil> | - | yes |
| 1:2 | code=S | S | 0 | - | yes |
>>> set_occurrence_value(order, 1, "measure", Decimal(4))
>>> serializer = OccurrenceXmlSerializer(
...     config=SerializerConfig(xml_declaration=False)
... )
>>> print(serializer.render(order))
<smallOrder><code>S</code><code>S</code><measure>4</measure><code>S</code><measure>0</measure></smallOrder>
>>> print(get_occurrence_table(order).to_markdown(live=True))
| occurrence | anchor | code | measure | note | cannot_assign |
| --- | --- | --- | --- | --- | --- |
| 1:0 | code=S | S | - | - | yes |
| 1:1 | code=S | S | 4 | - | yes |
| 1:2 | code=S | S | 0 | - | yes |
```

The default `XmlParser` and `XmlSerializer` keep their previous behavior. They
only switch to this mode when `preserve_occurrences=True` is set or when the
dedicated occurrence classes are used.
