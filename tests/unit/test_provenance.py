"""Tests for :mod:`apischema.provenance`.

The sample models the assembly-order (装配单) scenario from the task:

* a flattened detail (``detail`` with ``metadata=flatten``) whose inner
  ``tag`` is aliased to the output key ``stamp``;
* an external computed method ``compute_stamp``, also registered as
  ``stamp`` and explicitly ordered *after* the flattened detail;
* an ordinary aliased field (``orderCode``) and distinct side columns
  produced by the flatten (``bayNo`` / ``lineNo``);
* two sub-records sharing the same detail object, which must be traced by
  their real complete paths without merging provenance;
* one serialization that raises exactly like the plain ``serialize`` call,
  whose tracker record must stay isolated from previous runs.
"""

import json
from dataclasses import dataclass, field
from typing import Optional

import pytest

from apischema import alias, order, serialize, serialized, tracked_serialize
from apischema.metadata import flatten
from apischema.provenance import (
    ProvenanceTracker,
    parse_output_path,
    render_output_path,
    serialize_with_provenance,
)


class CountingStamp:
    """Countable local callable backing the computed ``stamp`` method."""

    def __init__(self, value: Optional[int] = 8) -> None:
        self.value = value
        self.calls = 0

    def __call__(self, order: object) -> Optional[int]:
        self.calls += 1
        return self.value


@dataclass
class StampDetail:
    """The flattened internal detail; its ``tag`` is emitted as ``stamp``."""

    tag: int = field(metadata=alias("stamp"))
    bay: str = field(metadata=alias("bayNo"))
    line: str = field(metadata=alias("lineNo"))


@dataclass
class AssemblyOrder:
    """An assembly order with a flattened detail and a computed stamp."""

    order_code: str = field(metadata=alias("orderCode"))
    detail: StampDetail = field(metadata=flatten)

    def __post_init__(self) -> None:
        self.stamp_counter = CountingStamp(8)

    @serialized(alias="stamp", order=order(after="detail"))
    def compute_stamp(self) -> Optional[int]:
        return self.stamp_counter(self)


@dataclass
class AssemblySheet:
    """A sheet containing two assembly-order sub-records."""

    sheet_code: str = field(metadata=alias("sheetCode"))
    orders: list[AssemblyOrder]


@dataclass
class BrokenOrder:
    """A model whose computed stamp always fails during serialization."""

    code: int

    fail_calls = 0  # plain class attribute, intentionally not a dataclass field

    @serialized
    def stamp(self) -> int:
        BrokenOrder.fail_calls += 1
        raise RuntimeError("original serialization boom")


def test_equal_stamp_method_wins_and_detail_has_overwrite_evidence() -> None:
    detail = StampDetail(tag=8, bay="B-1", line="L-7")
    order = AssemblyOrder(order_code="AO-1", detail=detail)

    dump = tracked_serialize(AssemblyOrder, order)

    assert dump.data == {
        "orderCode": "AO-1",
        "stamp": 8,
        "bayNo": "B-1",
        "lineNo": "L-7",
    }
    # The computed method is visited exactly once by the single serialization.
    assert order.stamp_counter.calls == 1

    column = dump.provenance["stamp"]
    assert column.winner is not None
    assert column.winner.source.kind == "serialized_method"
    assert column.winner.source.owner == "AssemblyOrder"
    assert column.winner.source.member == "compute_stamp"
    assert column.winner.source.alias == "stamp"
    assert column.winner.source.path == ()
    assert column.winner.source.location == "compute_stamp()"
    assert column.winner.value == 8

    tag_write = next(write for write in column.writes if write.source.member == "tag")
    assert tag_write.source.kind == "field"
    assert tag_write.source.owner == "StampDetail"
    assert tag_write.source.path == ("detail",)
    assert tag_write.source.location == "detail.tag"
    assert tag_write.source.alias == "stamp"
    assert tag_write.source.via_flatten is True
    assert tag_write.value == 8
    # The detail wrote 8 first and was replaced by the later computed writer.
    assert tag_write.superseded_by is column.winner
    assert column.winner.replaces is tag_write
    assert column.overwritten == [tag_write]
    assert column.omitted == []
    # Configured order: the flattened detail precedes the explicitly ordered
    # computed method (the output key keeps the first insertion position too).
    assert [write.source.member for write in column.writes] == [
        "tag",
        "compute_stamp",
    ]

    # The companion record is a plain JSON-serializable document.
    payload = dump.provenance.to_dict()
    json.dumps(payload, ensure_ascii=False)
    assert (
        payload["columns"]["stamp"]["winner"]["source"]["location"] == "compute_stamp()"
    )
    assert payload["columns"]["stamp"]["overwritten"] == [tag_write.seq]


def test_second_use_of_same_detail_none_toggle_and_exclude_none() -> None:
    detail = StampDetail(tag=8, bay="B-1", line="L-7")
    first = AssemblyOrder(order_code="AO-1", detail=detail)
    first_dump = tracked_serialize(AssemblyOrder, first)
    assert first_dump.provenance["stamp"].winner.source.member == "compute_stamp"

    # The second order reuses the very same detail object.
    second = AssemblyOrder(order_code="AO-2", detail=detail)
    second.stamp_counter.value = None

    # With exclude_none enabled, the method's None candidate is omitted and
    # the flattened detail's 8 becomes the final stamp.
    excluded = tracked_serialize(AssemblyOrder, second, exclude_none=True)
    assert excluded.data == {
        "orderCode": "AO-2",
        "stamp": 8,
        "bayNo": "B-1",
        "lineNo": "L-7",
    }
    column = excluded.provenance["stamp"]
    assert column.winner is not None
    assert column.winner.source.kind == "field"
    assert column.winner.source.location == "detail.tag"
    assert column.winner.value == 8
    assert column.winner.superseded_by is None

    omitted = column.omitted
    assert len(omitted) == 1
    missing = omitted[0]
    assert missing.source.kind == "serialized_method"
    assert missing.source.member == "compute_stamp"
    assert missing.source.location == "compute_stamp()"
    assert missing.status == "skipped"
    assert missing.reason == "exclude_none"
    assert missing.has_value is True
    assert missing.value is None
    # Candidate order is still the configured order; the skipped candidate
    # remains registered in the record.
    assert [write.source.member for write in column.writes] == [
        "tag",
        "compute_stamp",
    ]
    # A skipped method is still accessed exactly once (no extra tracing calls).
    assert second.stamp_counter.calls == 1
    assert excluded.provenance.options["exclude_none"] is True

    # Turn exclude_none off: the method's null is written and wins, and the
    # record explicitly names the method as the source of null.
    included = tracked_serialize(AssemblyOrder, second, exclude_none=False)
    assert included.data == {
        "orderCode": "AO-2",
        "stamp": None,
        "bayNo": "B-1",
        "lineNo": "L-7",
    }
    null_column = included.provenance["stamp"]
    assert null_column.winner is not None
    assert null_column.winner.source.kind == "serialized_method"
    assert null_column.winner.source.member == "compute_stamp"
    assert null_column.winner.value is None
    tag_write = next(
        write for write in null_column.writes if write.source.member == "tag"
    )
    assert tag_write.value == 8
    assert tag_write.superseded_by is null_column.winner
    assert null_column.omitted == []
    assert included.provenance.options["exclude_none"] is False
    # One access per serialization: two runs -> two calls total.
    assert second.stamp_counter.calls == 2


def test_two_sub_records_trace_full_paths_without_merging_shared_detail() -> None:
    shared_detail = StampDetail(tag=8, bay="B-1", line="L-7")
    order_a = AssemblyOrder(order_code="AO-A", detail=shared_detail)
    order_b = AssemblyOrder(order_code="AO-B", detail=shared_detail)
    order_b.stamp_counter.value = None

    dump = tracked_serialize(
        AssemblySheet,
        AssemblySheet(sheet_code="SHEET-1", orders=[order_a, order_b]),
        exclude_none=True,
    )

    assert dump.data == {
        "sheetCode": "SHEET-1",
        "orders": [
            {"orderCode": "AO-A", "stamp": 8, "bayNo": "B-1", "lineNo": "L-7"},
            {"orderCode": "AO-B", "stamp": 8, "bayNo": "B-1", "lineNo": "L-7"},
        ],
    }

    record = dump.provenance
    stamp_a = record[("orders", 0, "stamp")]
    stamp_b = record[("orders", 1, "stamp")]
    assert stamp_a is not stamp_b
    assert stamp_a.output_path == ("orders", 0, "stamp")
    assert stamp_b.output_path == ("orders", 1, "stamp")
    assert stamp_a.key == "orders[0].stamp"
    assert stamp_b.key == "orders[1].stamp"

    # First sub-record: computed method (8) wins over the shared detail tag.
    assert stamp_a.winner.source.location == "orders[0].compute_stamp()"
    tag_a = next(write for write in stamp_a.writes if write.source.member == "tag")
    assert tag_a.source.path == ("orders", 0, "detail")
    assert tag_a.source.location == "orders[0].detail.tag"
    assert tag_a.superseded_by is stamp_a.winner

    # Second sub-record: method returns None and is excluded, so its own
    # occurrence of the shared detail tag wins at the second full path.
    assert stamp_b.winner.source.location == "orders[1].detail.tag"
    tag_b = next(write for write in stamp_b.writes if write.source.member == "tag")
    assert tag_b.source.path == ("orders", 1, "detail")
    assert tag_b.source.location == "orders[1].detail.tag"
    assert tag_b.superseded_by is None
    assert len(stamp_b.omitted) == 1
    assert stamp_b.omitted[0].source.location == "orders[1].compute_stamp()"
    assert stamp_b.omitted[0].reason == "exclude_none"

    # Ordinary aliased field and the distinct flattened side columns are all
    # traced by their real complete paths for both sub-records.
    assert record[("sheetCode",)].winner.source.location == "sheet_code"
    assert record[("orders", 0, "orderCode")].winner.source.location == (
        "orders[0].order_code"
    )
    for index in (0, 1):
        bay = record[("orders", index, "bayNo")]
        line = record[("orders", index, "lineNo")]
        assert bay.winner.source.location == f"orders[{index}].detail.bay"
        assert line.winner.source.location == f"orders[{index}].detail.line"
        assert bay.winner.value == "B-1"
        assert line.winner.value == "L-7"

    # String-path lookup and the JSON companion document use rendered paths.
    assert record["orders[0].stamp"] is stamp_a
    assert record.get_column("orders[1].stamp") is stamp_b
    payload = record.to_dict()
    assert payload["columns"]["orders[0].stamp"]["winner"]["source"]["location"] == (
        "orders[0].compute_stamp()"
    )
    assert payload["columns"]["orders[1].stamp"]["winner"]["source"]["location"] == (
        "orders[1].detail.tag"
    )
    json.dumps(payload, ensure_ascii=False)

    # The twice-shared detail object yields two distinct tag events at two
    # paths; provenance is never merged by object identity.
    tag_events = [
        write
        for column in record.columns.values()
        for write in column.writes
        if write.source.member == "tag"
    ]
    assert len(tag_events) == 2
    assert {write.source.location for write in tag_events} == {
        "orders[0].detail.tag",
        "orders[1].detail.tag",
    }

    # Each sub-record's countable method is visited exactly once.
    assert order_a.stamp_counter.calls == 1
    assert order_b.stamp_counter.calls == 1


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"exclude_none": True},
        {"exclude_none": False},
    ],
)
def test_tracked_dictionary_matches_plain_serialize_and_call_counts(options) -> None:
    plain_order = AssemblyOrder("AO-1", StampDetail(8, "B", "L"))
    tracked_order = AssemblyOrder("AO-1", StampDetail(8, "B", "L"))
    plain_none = AssemblyOrder("AO-N", StampDetail(8, "B", "L"))
    tracked_none = AssemblyOrder("AO-N", StampDetail(8, "B", "L"))
    plain_none.stamp_counter.value = None
    tracked_none.stamp_counter.value = None

    assert tracked_serialize(AssemblyOrder, tracked_order, **options).data == (
        serialize(AssemblyOrder, plain_order, **options)
    )
    assert tracked_serialize(AssemblyOrder, tracked_none, **options).data == (
        serialize(AssemblyOrder, plain_none, **options)
    )

    assert plain_order.stamp_counter.calls == 1
    assert tracked_order.stamp_counter.calls == 1
    assert plain_none.stamp_counter.calls == 1
    assert tracked_none.stamp_counter.calls == 1


def test_tracked_sheet_matches_plain_serialize() -> None:
    plain_orders = [
        AssemblyOrder("O1", StampDetail(8, "B1", "L1")),
        AssemblyOrder("O2", StampDetail(9, "B2", "L2")),
    ]
    tracked_orders = [
        AssemblyOrder("O1", StampDetail(8, "B1", "L1")),
        AssemblyOrder("O2", StampDetail(9, "B2", "L2")),
    ]
    plain_sheet = AssemblySheet("S", plain_orders)
    tracked_sheet = AssemblySheet("S", tracked_orders)

    dump = tracked_serialize(AssemblySheet, tracked_sheet)
    assert dump.data == serialize(AssemblySheet, plain_sheet)

    assert [order.stamp_counter.calls for order in plain_orders] == [1, 1]
    assert [order.stamp_counter.calls for order in tracked_orders] == [1, 1]


def test_tracking_does_not_alter_plain_serialize() -> None:
    # Track first: the shared cached serialization tree must remain usable
    # and produce the usual result when tracing is not requested.
    tracked = tracked_serialize(
        AssemblyOrder, AssemblyOrder("AO", StampDetail(8, "B", "L"))
    )
    plain = serialize(AssemblyOrder, AssemblyOrder("AO", StampDetail(8, "B", "L")))
    assert tracked.data == plain
    assert serialize(
        AssemblyOrder,
        AssemblyOrder("AO", StampDetail(8, "B", "L")),
        exclude_none=True,
    ) == {"orderCode": "AO", "stamp": 8, "bayNo": "B", "lineNo": "L"}


def test_original_serialization_error_propagates_and_record_is_isolated() -> None:
    BrokenOrder.fail_calls = 0
    with pytest.raises(RuntimeError, match="original serialization boom"):
        serialize(BrokenOrder, BrokenOrder(code=7))
    assert BrokenOrder.fail_calls == 1

    BrokenOrder.fail_calls = 0
    tracker = ProvenanceTracker()
    with pytest.raises(RuntimeError, match="original serialization boom"):
        tracked_serialize(BrokenOrder, BrokenOrder(code=7), tracker=tracker)
    # The tracked pass visits the failing method exactly like the plain one.
    assert BrokenOrder.fail_calls == 1
    assert isinstance(tracker.error, RuntimeError)
    assert str(tracker.error) == "original serialization boom"

    failed_record = tracker.build_record()
    # The unsuccessful run owns only its own partial column; it must not borrow
    # any column/provenance from earlier successful tracked runs.
    assert set(failed_record.columns) == {("code",)}
    assert failed_record[("code",)].winner.source.member == "code"
    assert "stamp" not in failed_record

    # A subsequent successful run builds a fresh, complete record.
    ok = tracked_serialize(
        AssemblyOrder, AssemblyOrder("AO-OK", StampDetail(tag=3, bay="B", line="L"))
    )
    assert set(ok.provenance.columns) == {
        ("orderCode",),
        ("stamp",),
        ("bayNo",),
        ("lineNo",),
    }
    assert ok.provenance["stamp"].winner.source.member == "compute_stamp"


def test_public_api_and_path_helpers() -> None:
    import apischema

    assert apischema.tracked_serialize is tracked_serialize
    assert apischema.serialize_with_provenance is serialize_with_provenance

    detail = StampDetail(tag=8, bay="B", line="L")
    data, record = serialize_with_provenance(AssemblyOrder, AssemblyOrder("AO", detail))
    assert data["stamp"] == 8
    assert record["stamp"].final_source is not None
    assert record["stamp"].final_source.member == "compute_stamp"

    assert render_output_path(parse_output_path("orders[0].stamp")) == "orders[0].stamp"
    assert parse_output_path(("a", 1, "b")) == ("a", 1, "b")
    assert render_output_path(("sheetCode",)) == "sheetCode"


def test_single_argument_serialize_style_is_tracked() -> None:
    # ``tracked_serialize(obj)`` mirrors ``serialize(obj)`` dynamic dispatch.
    order = AssemblyOrder("AO", StampDetail(tag=8, bay="B", line="L"))
    dump = tracked_serialize(order)
    assert order.stamp_counter.calls == 1
    assert dump.data == serialize(
        AssemblyOrder("AO", StampDetail(tag=8, bay="B", line="L"))
    )
    assert dump.provenance["stamp"].winner.source.member == "compute_stamp"
    assert dump.provenance["orderCode"].winner.source.location == "order_code"
