import json

import geopandas
import pytest
from shapely import geometry

import topojson

# fixed grid: quantized coordinates are the input coordinates
GRID = {"scale": [1.0, 1.0], "translate": [0.0, 0.0]}
JIA, YI = "甲", "乙"


def layer(lines, ids):
    return geopandas.GeoDataFrame(
        {"name": [str(i) for i in ids]}, geometry=lines, index=ids
    )


def survey():
    """Two survey layers on a fixed grid. Both have a line with parcel number 7
    on the survey line x=0..x=4, drawn in opposite directions, so they share a
    single arc."""
    jia = layer([geometry.LineString([(0, 0), (4, 0)])], [7])
    yi = layer([geometry.LineString([(4, 0), (0, 0)])], [7])
    return topojson.Topology([jia, yi], object_name=[JIA, YI], prequantize=GRID)


def yi_with_local_line():
    """Layer 乙 with an extra line partially overlapping x=1..x=3."""
    return layer(
        [geometry.LineString([(4, 0), (0, 0)]), geometry.LineString([(1, 0), (3, 0)])],
        [7, 8],
    )


def yi_plain():
    return layer([geometry.LineString([(4, 0), (0, 0)])], [7])


def jia_detour():
    """Layer 甲 with the middle of its 7 rerouted over y=1."""
    return layer(
        [geometry.LineString([(0, 0), (1, 0), (1, 1), (3, 1), (3, 0), (4, 0)])], [7]
    )


def work_orders(topo):
    # a reversed interval on 乙's 7: from x=3 back to x=1
    yi = topo.work_order(7, 0, 1.0, 3.0, object_name=YI)
    # a longer reversed interval on 甲's 7: from x=3.5 back to x=0.5
    jia = topo.work_order(7, 0, 0.5, 3.5, object_name=JIA)
    return jia, yi


def test_layers_keep_their_own_parcel_numbers():
    topo = survey()
    assert [g["id"] for g in topo.output["objects"][JIA]["geometries"]] == [7]
    assert [g["id"] for g in topo.output["objects"][YI]["geometries"]] == [7]
    # the two lines share a single arc
    assert len(topo.output["arcs"]) == 1
    # and each layer has its own source hashes for sync
    assert set(topo._source_hashes) == {JIA, YI}


def test_sync_one_layer_does_not_touch_the_other():
    topo = survey()
    topo.sync(yi_with_local_line(), object_name=YI)
    assert topo.last_sync == {"added": 1, "removed": 0, "changed": 0, "unchanged": 1}
    # 甲's 7 is still the straight survey line
    assert [g["id"] for g in topo.output["objects"][JIA]["geometries"]] == [7]
    assert (
        topo.to_gdf(object_name=JIA)
        .geometry[7]
        .equals(geometry.LineString([(0, 0), (4, 0)]))
    )


def test_work_order_records_directed_interval():
    topo = survey()
    _, yi = work_orders(topo)
    assert yi["object"] == YI
    assert yi["id"] == 7
    assert yi["arc"] == 0
    # the directed path, from x=3 back to x=1
    assert yi["path"] == [[3.0, 0.0], [1.0, 0.0]]
    # JSON-serializable, to be stored next to the TopoJSON file
    assert json.loads(json.dumps(yi)) == yi


def test_work_order_found_after_split(tmp_path):
    topo = survey()
    jia_order, yi_order = work_orders(topo)
    topo.sync(yi_with_local_line(), object_name=YI)
    # the shared arc is cut at the junctions x=1 and x=3
    assert len(topo.output["arcs"]) == 3

    res = topo.resolve_work_order(yi_order)
    assert res["status"] == "resolved"
    assert res["coordinates"] == yi_order["path"]
    # exactly the middle piece, not extended
    assert res["fragments"] == [{"arc": 1, "offsets": [0.0, 2.0]}]

    # 甲's longer interval spans the three pieces, in path order
    res = topo.resolve_work_order(jia_order)
    assert res["status"] == "resolved"
    assert geometry.LineString(res["coordinates"]).equals(
        geometry.LineString(jia_order["path"])
    )
    # stitched in path order: from x=3.5 back to x=0.5
    assert res["coordinates"][0] == [3.5, 0.0]
    assert res["coordinates"][-1] == [0.5, 0.0]
    assert [f["arc"] for f in res["fragments"]] == [0, 1, 2]

    # resolving does not recompute or change the topology
    assert len(topo.output["arcs"]) == 3


def test_work_order_found_after_merge(tmp_path):
    topo = survey()
    _, yi_order = work_orders(topo)
    topo.sync(yi_with_local_line(), object_name=YI)
    topo.to_json(tmp_path / "state.json", state=True)

    # reopen the saved file and withdraw the local line: the pieces merge
    topo = topojson.Topology.read_json(tmp_path / "state.json")
    topo.sync(yi_plain(), object_name=YI)
    assert topo.last_sync == {"added": 0, "removed": 1, "changed": 0, "unchanged": 1}
    assert len(topo.output["arcs"]) == 1

    res = topo.resolve_work_order(yi_order)
    assert res["status"] == "resolved"
    assert res["coordinates"] == yi_order["path"]
    # merged into the whole arc x=0..x=4, but not extended to its ends
    assert res["fragments"] == [{"arc": 0, "offsets": [1.0, 3.0]}]


def test_work_order_detour_lists_missing(tmp_path):
    topo = survey()
    jia_order, yi_order = work_orders(topo)
    topo.sync(yi_with_local_line(), object_name=YI)
    topo.sync(yi_plain(), object_name=YI)
    topo.sync(jia_detour(), object_name=JIA)
    assert topo.last_sync == {"added": 0, "removed": 0, "changed": 1, "unchanged": 0}

    # 甲's old order: the rerouted middle is truly gone, the ends still connect
    res = topo.resolve_work_order(jia_order)
    assert res["status"] == "partial"
    assert res["coordinates"] == [[3.5, 0.0], [3.0, 0.0], [1.0, 0.0], [0.5, 0.0]]
    assert res["missing"] == [{"offsets": [0.5, 2.5], "path": [[3.0, 0.0], [1.0, 0.0]]}]

    # 乙's old order still finds the original straight path
    res = topo.resolve_work_order(yi_order)
    assert res["status"] == "resolved"
    assert res["coordinates"] == yi_order["path"]


@pytest.mark.parametrize("save_in_between", [False, True])
def test_conclusion_depends_on_the_changed_layer(tmp_path, save_in_between):
    topo = survey()
    jia_order, yi_order = work_orders(topo)
    topo.sync(yi_with_local_line(), object_name=YI)
    topo.sync(yi_plain(), object_name=YI)

    # committing the other (unchanged) layer first changes nothing
    topo.sync(yi_plain(), object_name=YI)
    if save_in_between:
        topo.to_json(tmp_path / "state.json", state=True)
        topo = topojson.Topology.read_json(tmp_path / "state.json")
    topo.sync(jia_detour(), object_name=JIA)

    assert topo.resolve_work_order(jia_order)["status"] == "partial"
    assert topo.resolve_work_order(yi_order)["status"] == "resolved"
    # 乙 still has the straight line, 甲 the detour
    assert (
        topo.to_gdf(object_name=YI)
        .geometry[7]
        .equals(geometry.LineString([(0, 0), (4, 0)]))
    )
    assert (
        not topo.to_gdf(object_name=JIA)
        .geometry[7]
        .equals(geometry.LineString([(0, 0), (4, 0)]))
    )


def test_work_order_missing_when_parcel_lost_boundary():
    topo = survey()
    _, yi_order = work_orders(topo)
    # remove 乙's 7: the arc itself stays in use by 甲 with the same geometry,
    # but the referenced parcel no longer has the boundary
    topo.remove([7], object_name=YI)
    assert len(topo.output["arcs"]) == 1
    res = topo.resolve_work_order(yi_order)
    assert res["status"] == "missing"
    assert res["fragments"] == []
    assert res["missing"][0]["path"] == yi_order["path"]


def test_work_orders_saved_separately(tmp_path):
    topo = survey()
    jia_order, yi_order = work_orders(topo)
    topojson.Topology.dump_work_orders([jia_order, yi_order], tmp_path / "orders.json")
    assert topojson.Topology.load_work_orders(tmp_path / "orders.json") == [
        jia_order,
        yi_order,
    ]

    # the state file stays a plain TopoJSON file
    topo.to_json(tmp_path / "state.json", state=True)
    with open(tmp_path / "state.json") as f:
        plain = topojson.Topology(json.load(f))
    assert len(plain.output["arcs"]) == 1


def test_sync_state_roundtrip_two_layers(tmp_path):
    topo = survey()
    topo.to_json(tmp_path / "state.json", state=True)
    topo = topojson.Topology.read_json(tmp_path / "state.json")
    topo.sync(yi_with_local_line(), object_name=YI)
    assert topo.last_sync == {"added": 1, "removed": 0, "changed": 0, "unchanged": 1}
    topo.sync(jia_detour(), object_name=JIA)
    assert topo.last_sync == {"added": 0, "removed": 0, "changed": 1, "unchanged": 0}
    # both layers still have their own 7
    assert [g["id"] for g in topo.output["objects"][JIA]["geometries"]] == [7]
    assert [g["id"] for g in topo.output["objects"][YI]["geometries"]] == [7, 8]


def test_work_order_errors():
    topo = survey()
    with pytest.raises(KeyError, match="not in object"):
        topo.work_order(99, 0, 0.0, 1.0, object_name=YI)
    with pytest.raises(KeyError, match="not in the topology"):
        topo.work_order(7, 5, 0.0, 1.0, object_name=YI)
    with pytest.raises(ValueError, match="must differ"):
        topo.work_order(7, 0, 1.0, 1.0, object_name=YI)
    with pytest.raises(ValueError, match="within"):
        topo.work_order(7, 0, 0.0, 99.0, object_name=YI)
    with pytest.raises(ValueError, match="object_name"):
        topo.work_order(7, 0, 0.0, 1.0)
