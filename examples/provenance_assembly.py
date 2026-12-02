"""Provenance companion record for competing ``stamp`` writers.

The story: an assembly order (装配单) carries its station number (台号,
output key ``stamp``) either inside a flattened internal detail (its inner
``tag`` is aliased to ``stamp``) or from an external computed method, which
is configured to run *after* the flattened detail.  When both produce the
same value, archiving still needs to know which source actually won and to
keep the overwrite evidence.

Run it with:

    python examples/provenance_assembly.py

The script uses only :func:`apischema.tracked_serialize`; the dictionary and
the companion record are produced by one ordinary serialization pass, so the
countable computed method is visited exactly as often as by
:func:`apischema.serialize`.
"""

import json
from dataclasses import dataclass, field
from typing import Optional

from apischema import alias, order, serialize, serialized, tracked_serialize
from apischema.metadata import flatten


class CountingStamp:
    """Countable local callable used by the computed ``stamp`` method."""

    def __init__(self, value: Optional[int] = 8) -> None:
        self.value = value
        self.calls = 0

    def __call__(self, order: "AssemblyOrder") -> Optional[int]:
        self.calls += 1
        return self.value


@dataclass
class StampDetail:
    """The flattened detail: its ``tag`` comes out as ``stamp``."""

    tag: int = field(metadata=alias("stamp"))
    bay: str = field(metadata=alias("bayNo"))
    line: str = field(metadata=alias("lineNo"))


@dataclass
class AssemblyOrder:
    order_code: str = field(metadata=alias("orderCode"))
    detail: StampDetail = field(metadata=flatten)

    def __post_init__(self) -> None:
        self.stamp_counter = CountingStamp(8)

    # Registered as the same output key ``stamp`` and explicitly ordered after
    # the flattened ``detail`` candidate.
    @serialized(alias="stamp", order=order(after="detail"))
    def compute_stamp(self) -> Optional[int]:
        return self.stamp_counter(self)


@dataclass
class AssemblySheet:
    sheet_code: str = field(metadata=alias("sheetCode"))
    orders: list[AssemblyOrder]


def show(column) -> None:
    winner = column.winner
    print(
        f"  {column.key}: winner={winner.source.location if winner else None} "
        f"value={winner.value if winner else None}"
    )
    for write in column.writes:
        replaced = (
            f" -> superseded by {write.superseded_by.source.location}"
            if write.superseded_by
            else ""
        )
        skipped = (
            f" [{write.status}: {write.reason}]" if write.status != "written" else ""
        )
        print(f"    - #{write.seq} {write.source.location}{skipped}{replaced}")


def main() -> None:
    detail = StampDetail(tag=8, bay="B-1", line="L-7")

    # 1) Detail tag and computed method both give 8: the later method wins,
    #    and the flattened detail keeps overwrite evidence.
    first = AssemblyOrder(order_code="AO-1", detail=detail)
    dump = tracked_serialize(AssemblyOrder, first)
    assert dump.data == {
        "orderCode": "AO-1",
        "stamp": 8,
        "bayNo": "B-1",
        "lineNo": "L-7",
    }
    assert dump.provenance["stamp"].winner.source.member == "compute_stamp"
    tag_write = next(
        w for w in dump.provenance["stamp"].writes if w.source.member == "tag"
    )
    assert tag_write.superseded_by is dump.provenance["stamp"].winner
    assert first.stamp_counter.calls == 1
    print("1) equal stamp 8, method wins; detail overwritten:")
    show(dump.provenance["stamp"])

    # 2a) Same detail object reused; method returns None with exclude_none:
    #     the omitted method candidate is recorded, the detail wins with 8.
    second = AssemblyOrder(order_code="AO-2", detail=detail)
    second.stamp_counter.value = None
    excluded = tracked_serialize(AssemblyOrder, second, exclude_none=True)
    assert excluded.data["stamp"] == 8
    assert excluded.provenance["stamp"].winner.source.location == "detail.tag"
    omitted = excluded.provenance["stamp"].omitted
    assert len(omitted) == 1 and omitted[0].reason == "exclude_none"
    assert second.stamp_counter.calls == 1
    print("\n2a) method returns None + exclude_none: detail wins, method omitted:")
    show(excluded.provenance["stamp"])

    # 2b) Same object, exclude_none off: null is explicitly sourced to method.
    included = tracked_serialize(AssemblyOrder, second, exclude_none=False)
    assert included.data["stamp"] is None
    assert included.provenance["stamp"].winner.source.location == "compute_stamp()"
    assert included.provenance["stamp"].winner.value is None
    assert second.stamp_counter.calls == 2
    print("\n2b) exclude_none off: null comes from the computed method:")
    show(included.provenance["stamp"])

    # 3) The outer model used as two sub-records sharing the detail object:
    #    full paths keep the two occurrences apart.
    order_a = AssemblyOrder(order_code="AO-A", detail=detail)
    order_b = AssemblyOrder(order_code="AO-B", detail=detail)
    order_b.stamp_counter.value = None
    sheet = AssemblySheet(sheet_code="SHEET-1", orders=[order_a, order_b])
    sheet_dump = tracked_serialize(AssemblySheet, sheet, exclude_none=True)
    assert sheet_dump.data["orders"][0]["stamp"] == 8
    assert sheet_dump.data["orders"][1]["stamp"] == 8
    record = sheet_dump.provenance
    assert (
        record[("orders", 0, "stamp")].winner.source.location
        == "orders[0].compute_stamp()"
    )
    assert (
        record[("orders", 1, "stamp")].winner.source.location == "orders[1].detail.tag"
    )
    assert order_a.stamp_counter.calls == order_b.stamp_counter.calls == 1
    print("\n3) two sub-records sharing one detail, path-separated:")
    for path in (
        ("orders", 0, "stamp"),
        ("orders", 1, "stamp"),
        ("orders", 0, "bayNo"),
        ("orders", 1, "lineNo"),
    ):
        show(record.column(*path))

    print("\nCompanion record (JSON, stamp columns):")
    payload = record.to_dict()
    stamp_columns = {
        key: column
        for key, column in payload["columns"].items()
        if key.endswith("stamp")
    }
    print(json.dumps(stamp_columns, indent=2, ensure_ascii=False))

    # The tracked dictionary is exactly the ordinary serialize output.
    assert dump.data == serialize(
        AssemblyOrder, AssemblyOrder("AO-1", StampDetail(8, "B-1", "L-7"))
    )
    print("\nAll sample assertions passed.")


if __name__ == "__main__":
    main()
