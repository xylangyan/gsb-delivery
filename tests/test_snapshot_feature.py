"""
Tests for the optional dictionary snapshot / pick-order entry point
(``betterproto.snapshot`` / ``Message.snapshot``).

The main scenario mirrors the warehouse intake story in the task brief:
``by_station["P"]`` and ``checked[0]`` reference the very same ``Reading``
(梁一, explicit count 0), while ``by_station["Q"]`` is a value-equal but
separately constructed object.  Two checkers (甲 omit defaults, 乙 keep
defaults) must see correctly shared / separate dictionary nodes and the
issued snapshots must be stable against later message and reader mutation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

import pytest

import betterproto
from betterproto import (
    Casing,
    OrderResult,
    Pick,
    PickOrder,
    Snapshot,
    SnapshotPathError,
    snapshot,
    snapshot_pydicts,
)
from betterproto.snapshot import PickOrder as PickOrderFromModule


@dataclass
class Reading(betterproto.Message):
    name: str = betterproto.string_field(1)
    count: int = betterproto.int32_field(2)


@dataclass
class Batch(betterproto.Message):
    batch_id: str = betterproto.string_field(1)
    by_station: Dict[str, Reading] = betterproto.map_field(
        2, betterproto.TYPE_STRING, betterproto.TYPE_MESSAGE
    )
    checked: List[Reading] = betterproto.message_field(3)


@dataclass
class RichReading(betterproto.Message):
    station_code: str = betterproto.string_field(1)
    count_value: int = betterproto.int32_field(2)
    tags: List[str] = betterproto.string_field(3)
    buddies: Dict[str, "RichReading"] = betterproto.map_field(
        4, betterproto.TYPE_STRING, betterproto.TYPE_MESSAGE
    )


def make_batch() -> tuple[Batch, Reading, Reading]:
    liang_p = Reading(name="梁一", count=0)
    liang_q = Reading(name="梁一", count=0)  # equal value, distinct object
    batch = Batch(
        batch_id="BATCH-1",
        by_station={"P": liang_p, "Q": liang_q},
        checked=[liang_p],
    )
    return batch, liang_p, liang_q


JIA_PATHS = [("by_station", "P"), ("by_station", "Q"), ("checked", 0)]


def test_prompt_scenario_identity_sharing_and_default_options():
    batch, liang_p, liang_q = make_batch()

    # The two positions really do point at one actual sub-message before issue.
    assert batch.by_station["P"] is liang_p
    assert batch.checked[0] is liang_p
    assert batch.by_station["Q"] is liang_q
    assert liang_q is not liang_p
    assert liang_q == liang_p

    jia = PickOrder(
        picks=[Pick(path) for path in JIA_PATHS],
        include_default_values=False,
        name="jia",
    )
    yi = PickOrder(
        picks=[Pick('by_station["P"]')],
        include_default_values=True,
        name="yi",
    )

    issued = snapshot_pydicts(batch, [jia, yi])
    assert isinstance(issued, Snapshot)
    assert len(issued) == 2
    assert [order.name for order in issued.orders] == ["jia", "yi"]

    jia_result = issued["jia"]
    yi_result = issued["yi"]
    assert isinstance(jia_result, OrderResult)
    assert len(jia_result) == 3
    assert jia_result.labels == [
        'by_station["P"]',
        'by_station["Q"]',
        "checked[0]",
    ]

    jia_p = jia_result[0]
    jia_q = jia_result[1]
    jia_checked0 = jia_result[2]

    # Same actual object + same options -> the very same dictionary node.
    assert jia_p is jia_checked0
    # Value-equal but distinct actual objects -> distinct dictionary nodes.
    assert jia_q is not jia_p
    assert jia_q == jia_p

    # Omit-defaults: explicit count=0 is dropped at all three positions.
    assert jia_p == {"name": "梁一"}
    assert jia_q == {"name": "梁一"}
    assert jia_checked0 == {"name": "梁一"}
    assert "count" not in jia_p
    assert "count" not in jia_q
    assert "count" not in jia_checked0

    # Keep-defaults for 乙 on P -> count=0 is present, in a separate node.
    yi_p = yi_result[0]
    assert yi_p == {"name": "梁一", "count": 0}
    assert yi_p is not jia_p
    assert yi_result['by_station["P"]'] is yi_p


def test_reader_mutation_is_isolated_between_checkers_and_message():
    batch, liang_p, _ = make_batch()
    jia = PickOrder(picks=JIA_PATHS, include_default_values=False, name="jia")
    yi = PickOrder(picks=[("by_station", "P")], include_default_values=True, name="yi")

    issued = snapshot(batch, [jia, yi])
    jia_p = issued[0][0]
    jia_checked0 = issued[0][2]
    yi_p = issued[1][0]

    # 乙 annotates / changes its own count.
    yi_p["count"] = 9
    yi_p["note"] = "yi annotation"

    # 甲's omit-defaults node is untouched and still has no count.
    assert "count" not in jia_p
    assert "note" not in jia_p
    assert jia_p == {"name": "梁一"}
    # The shared 甲 node is visible through both positions (one annotation).
    jia_p["review_mark"] = "annotated-once"
    assert jia_checked0["review_mark"] == "annotated-once"

    # The source message is unaffected by any reader edit.
    assert liang_p.count == 0
    assert liang_p.name == "梁一"
    assert batch.by_station["P"] is batch.checked[0]


def test_message_stays_intact_and_wire_bytes_stable_around_issue():
    batch, _, _ = make_batch()
    assert batch.by_station["P"] is batch.checked[0]
    bytes_before = bytes(batch)

    snapshot_pydicts(
        batch,
        [
            PickOrder(picks=JIA_PATHS, include_default_values=False),
            PickOrder(picks=[("by_station", "P")], include_default_values=True),
        ],
    )

    assert batch.by_station["P"] is batch.checked[0]
    assert bytes(batch) == bytes_before
    assert bytes(batch) == bytes(batch)


def test_resign_after_message_change_reads_new_values_old_snapshot_kept():
    batch, liang_p, _ = make_batch()

    first = snapshot_pydicts(batch, [PickOrder(picks=JIA_PATHS)])
    old_p = first[0][0]
    old_checked0 = first[0][2]
    assert old_p["name"] == "梁一"

    # The real Reading is changed after the first signing.
    liang_p.name = "梁二"
    liang_p.count = 3

    # A fresh application reads the new values.
    second = snapshot_pydicts(batch, [PickOrder(picks=JIA_PATHS)])
    new_p = second[0][0]
    new_checked0 = second[0][2]
    assert new_p == {
        "name": "梁二",
        "count": 3,
    }  # count nonzero kept even without defaults
    assert new_p is new_checked0

    # The old order still follows the original signing.
    assert old_p == {"name": "梁一"}
    assert old_checked0 == {"name": "梁一"}
    assert old_p is old_checked0
    assert old_p is not new_p


def test_snapshot_detached_from_later_container_mutation():
    rich = RichReading(
        station_code="P",
        count_value=0,
        tags=["a", "b"],
        buddies={"x": RichReading(station_code="X", count_value=1)},
    )
    order = PickOrder(picks=[()], include_default_values=True)  # empty path = root
    result = snapshot_pydicts(rich, [order])
    node = result[0][0]

    assert node == {
        "stationCode": "P",
        "countValue": 0,
        "tags": ["a", "b"],
        "buddies": {
            "x": {"stationCode": "X", "countValue": 1, "tags": [], "buddies": {}}
        },
    }

    # Reader mutates its own containers.
    node["tags"].append("reader")
    node["buddies"]["x"]["stationCode"] = "MUT"

    # Source message and its nested messages/maps are untouched.
    assert rich.tags == ["a", "b"]
    assert isinstance(rich.buddies["x"], RichReading)
    assert rich.buddies["x"].station_code == "X"
    assert bytes(rich)  # still serializable after export (map export did not mutate)

    # Later source mutation does not reach the issued snapshot.
    rich.tags.append("source")
    rich.station_code = "P2"
    assert node["tags"] == ["a", "b", "reader"]
    assert node["stationCode"] == "P"


def test_snapshot_nodes_match_native_to_pydict():
    batch, liang_p, liang_q = make_batch()
    order = PickOrder(
        picks=[("by_station", "P"), ("by_station", "Q"), ("checked", 0)],
        casing=Casing.CAMEL,
        include_default_values=True,
    )
    result = snapshot_pydicts(batch, [order])[0]
    assert result[0] == liang_p.to_pydict(Casing.CAMEL, True)
    assert result[1] == liang_q.to_pydict(Casing.CAMEL, True)
    assert result[2] == liang_p.to_pydict(Casing.CAMEL, True)

    snake_order = PickOrder(
        picks=[("by_station", "P")], casing=Casing.SNAKE, include_default_values=False
    )
    snake_node = snapshot_pydicts(batch, [snake_order])[0][0]
    assert snake_node == liang_p.to_pydict(Casing.SNAKE, False)
    assert snake_node == {"name": "梁一"}


def test_path_forms_and_result_lookup():
    batch, _, _ = make_batch()
    order = PickOrder(
        picks=[
            Pick(("by_station", "P")),
            Pick('by_station["Q"]'),
            Pick("checked[0]"),
        ]
    )
    result = snapshot_pydicts(batch, [order])[0]

    assert result[0] is result[2]
    assert result[("by_station", "P")] is result[0]
    assert result['by_station["P"]'] is result[0]
    assert result["checked[0]"] is result[2]
    assert result["by_station['Q']"] is result[1]
    assert result.get("missing") is None
    assert 'by_station["P"]' in result
    assert result.to_dict()["checked[0]"] is result[2]
    assert result.to_list() == list(result)
    # The result behaves as a plain ordered list of nodes.
    assert isinstance(result, list)
    assert [node["name"] for node in result] == ["梁一", "梁一", "梁一"]


def test_casing_option_string_and_callable():
    @dataclass
    class Named(betterproto.Message):
        user_name: str = betterproto.string_field(1)

    message = Named(user_name="ada")

    # Empty path selects the root message so casing applies to its keys.
    camel = snapshot_pydicts(message, [PickOrder([()], casing="camel")])[0][0]
    snake = snapshot_pydicts(message, [PickOrder([()], casing="snake_case")])[0][0]
    pascal = snapshot_pydicts(message, [PickOrder([()], casing="pascal")])[0][0]
    custom = snapshot_pydicts(
        message, [PickOrder([()], casing=lambda name: f"x_{name}")]
    )[0][0]

    assert camel == {"userName": "ada"}
    assert snake == {"user_name": "ada"}
    assert pascal == {"UserName": "ada"}
    assert custom == {"x_user_name": "ada"}


def test_unselected_branches_are_not_exposed():
    batch, _, _ = make_batch()
    batch.by_station["R"] = Reading(name="未选", count=5)
    batch.checked.append(Reading(name="其它", count=6))

    result = snapshot_pydicts(
        batch, [PickOrder(picks=[("by_station", "P")], include_default_values=True)]
    )[0]
    node = result[0]

    assert node == {"name": "梁一", "count": 0}
    serialized = repr(result)
    assert "未选" not in serialized
    assert "其它" not in serialized
    assert "BATCH-1" not in serialized  # root-only field is never expanded


def test_large_batch_many_unselected_and_repeated_shared_reference():
    shared = Reading(name="共享梁一", count=0)
    stations = {"P": shared}
    checked = [shared]
    for index in range(500):
        stations[f"S{index}"] = Reading(name=f"站{index}", count=index)
        checked.append(Reading(name=f"巡检{index}", count=index))
    batch = Batch(batch_id="BIG", by_station=stations, checked=checked)

    paths = [("by_station", "P"), ("checked", 0)]
    paths.extend(("by_station", "P") for _ in range(20))  # same picked node repeated
    order = PickOrder(picks=paths, include_default_values=False)

    import time

    start = time.perf_counter()
    result = snapshot_pydicts(batch, [order])[0]
    elapsed = time.perf_counter() - start

    nodes = list(result)
    assert len(nodes) == 22
    # Every repeated reference to the same actual Reading shares one node.
    assert all(node is nodes[0] for node in nodes)
    assert nodes[0] == {"name": "共享梁一"}
    # Unselected siblings never enter the exported data.
    assert all("站" not in repr(node) and "巡检" not in repr(node) for node in nodes)
    # No per-order recursive copy of the whole batch: the build stays cheap.
    assert elapsed < 5.0

    # Original graph and wire encoding remain intact.
    assert batch.by_station["P"] is batch.checked[0] is shared
    assert len(bytes(batch)) > 0


def test_entry_styles_and_message_method():
    batch, _, _ = make_batch()
    jia = PickOrderFromModule(picks=JIA_PATHS, name="jia")

    # Single explicit order.
    issued = snapshot(batch, jia)
    assert len(issued) == 1 and issued[0][0] is issued[0][2]

    # Variadic orders, including a mapping order spec.
    yi_spec = {
        "paths": [("by_station", "P")],
        "include_default_values": True,
        "name": "yi",
    }
    issued = snapshot_pydicts(batch, jia, yi_spec)
    assert [r.order.name for r in issued] == ["jia", "yi"]
    assert issued["yi"][0] == {"name": "梁一", "count": 0}

    # A list of order specs.
    issued = snapshot_pydicts(batch, [jia, yi_spec])
    assert len(issued) == 2

    # Bare path specs with entry-level options synthesize one order.
    issued = snapshot_pydicts(
        batch, ['by_station["P"]', "checked[0]"], include_default_values=False
    )
    assert len(issued) == 1
    assert issued[0][0] is issued[0][1]

    # Message-bound method and its aliases.
    via_method = batch.snapshot(JIA_PATHS)
    assert via_method[0][0] is via_method[0][2]
    assert type(batch).snapshot_pydicts is type(batch).snapshot
    assert batch.snapshot_pydicts(JIA_PATHS)[0][0] == {"name": "梁一"}
    assert batch.to_snapshot([("by_station", "P")])[0][0] == {"name": "梁一"}

    # Module shim import path.
    from betterproto.pick import PickOrder as ShimPickOrder

    assert ShimPickOrder is PickOrder


def test_snapshot_class_direct_construction_and_by_path():
    batch, _, _ = make_batch()
    order = PickOrder(picks=JIA_PATHS)

    direct = Snapshot(batch, [order])
    assert len(direct) == 1
    result = direct[0]
    assert result[0] is result[2]
    assert result.by_path['by_station["P"]'] is result[0]
    assert result.by_path["checked[0]"] is result[2]

    taken = Snapshot.take(batch, [PickOrder(picks=[("by_station", "P")])])
    assert taken[0][0] == {"name": "梁一"}


def test_same_options_across_orders_are_independent_nodes():
    batch, _, _ = make_batch()
    order_a = PickOrder(picks=[("by_station", "P")], name="A")
    order_b = PickOrder(picks=[("checked", 0)], name="B")

    issued = snapshot_pydicts(batch, [order_a, order_b])
    node_a = issued["A"][0]
    node_b = issued["B"][0]
    assert node_a == node_b == {"name": "梁一"}
    # Sharing is only guaranteed within one order; across orders the graphs are
    # independent snapshots so reader edits cannot cross.
    assert node_a is not node_b
    node_a["tag"] = "A-only"
    assert "tag" not in node_b


def test_path_errors_are_descriptive():
    batch, _, _ = make_batch()
    with pytest.raises(SnapshotPathError):
        snapshot_pydicts(batch, [PickOrder([("does_not_exist",)])])
    with pytest.raises(SnapshotPathError):
        snapshot_pydicts(batch, [PickOrder([("by_station", "missing-key")])])
    with pytest.raises(SnapshotPathError):
        snapshot_pydicts(batch, [PickOrder([("checked", 99)])])
    unterminated = 'by_station["P"'  # missing the closing bracket
    with pytest.raises(SnapshotPathError):
        snapshot_pydicts(batch, [PickOrder([unterminated])])
