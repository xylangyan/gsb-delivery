# Sequence Occurrences

Some protocols describe a repeated group as a flat list of sibling elements,
without a wrapping element per group. All columns of the group share one
`sequence` ordinal in the generated dataclasses.

The default xsdata bindings flatten these columns into independent lists. That
is enough for many documents, but it cannot distinguish an absent element from
an explicit `xsi:nil` element, nor remember where each value originally
appeared. When the receiver has to edit one value by its real occurrence
ordinal and re-emit the document without touching the other occurrences, use
the occurrence-aware mode.

This mode is opt-in:

- `ParserConfig(preserve_occurrences=True)` with the regular `XmlParser`
- `SerializerConfig(preserve_occurrences=True)` with the regular `XmlSerializer`
- or the dedicated `OccurrenceXmlParser` and `OccurrenceXmlSerializer` classes

Without one of these selections, `XmlParser` and `XmlSerializer` keep their
current behaviour.

## Model

Declare `anchor=True` on the mandatory column that starts every occurrence.
Column order, nillability and the anchor selection come from the binding
metadata; they are not inferred from an XSD at runtime.

```python
>>> from dataclasses import dataclass, field
>>> from decimal import Decimal
>>> from typing import Optional
>>>
>>> @dataclass
... class SmallOrder:
...     class Meta:
...         name = "smallOrder"
...
...     code: list[str] = field(
...         default_factory=list,
...         metadata={"type": "Element", "anchor": True, "sequence": 1},
...     )
...     measure: list[Optional[Decimal]] = field(
...         default_factory=list,
...         metadata={"type": "Element", "nillable": True, "sequence": 1},
...     )
...     note: list[Optional[str]] = field(
...         default_factory=list,
...         metadata={"type": "Element", "sequence": 1},
...     )
```

Within occurrence mode the first group column is used as the anchor when no
column declares `anchor=True`.

## Parse

```python
>>> from xsdata.formats.dataclass.parsers import OccurrenceXmlParser
>>>
>>> xml = (
...     '<smallOrder xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
...     "<code>S</code>"
...     "<code>S</code>"
...     '<measure xsi:nil="true"/>'
...     "<code>S</code>"
...     "<measure>0</measure>"
...     "</smallOrder>"
... )
>>> order = OccurrenceXmlParser().from_string(xml, SmallOrder)
>>> order.measure
[MISSING, None, Decimal('0')]
```

Each list is aligned by the real occurrence ordinal. `MISSING` marks an
element that did not appear, `None` marks `xsi:nil` and a value marks actual
content. Absent occurrences are never collapsed into the next one, and two
occurrences with the same display code remain separate occurrences.

## State table

```python
>>> from xsdata.formats.dataclass.occurrences import get_occurrence_table
>>>
>>> table = get_occurrence_table(order)
>>> print(table.to_markdown())
| occurrence | anchor | code | measure | note | cannot_assign |
| --- | --- | --- | --- | --- | --- |
| 1:0 | code=S | S | - | - | yes |
| 1:1 | code=S | S | <nil> | - | yes |
| 1:2 | code=S | S | 0 | - | yes |
```

`table.rows()` returns the same information as dictionaries. Every row is
keyed by `sequence:index`, not by the anchor display value, so identical `S`
codes stay addressable. `table.snapshot()` and `table.live_rows()` contrast the
original parse states with the current edited states. Unattributed values are
marked with `unattributed=True`, `cannot_assign=True` and reason `no-anchor`.

## Edit one occurrence

```python
>>> from xsdata.formats.dataclass.occurrences import set_occurrence_value
>>>
>>> set_occurrence_value(order, 1, "measure", Decimal(4))
>>> print(get_occurrence_table(order).to_markdown(live=True))
| occurrence | anchor | code | measure | note | cannot_assign |
| --- | --- | --- | --- | --- | --- |
| 1:0 | code=S | S | - | - | yes |
| 1:1 | code=S | S | 4 | - | yes |
| 1:2 | code=S | S | 0 | - | yes |
```

An explicit `None` value writes an `xsi:nil` element, and
`table.mark_missing(index, name)` leaves the element out again. Direct edits to
the model lists, e.g. `order.measure[1] = Decimal(4)`, are also honoured.

## Serialize

```python
>>> from xsdata.formats.dataclass.serializers import OccurrenceXmlSerializer
>>> from xsdata.formats.dataclass.serializers.config import SerializerConfig
>>> serializer = OccurrenceXmlSerializer(config=SerializerConfig(xml_declaration=False))
>>> print(serializer.render(order))
<smallOrder><code>S</code><code>S</code><measure>4</measure><code>S</code><measure>0</measure></smallOrder>
```

The first occurrence still emits only its anchor, the second emits the edited
value `4` and the third keeps `0`. An optional column such as `note` keeps the
place where it originally appeared; it is not copied to other occurrences. An
extra measurement element that appears without an anchor is reported as
unattributable and is not invented into any occurrence.
