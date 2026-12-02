import json

import numpy as np
import pytest
import shapely
from shapely import geometry

from topojson import Topology
from topojson.core.dissolve import dissolve
from topojson.ops import delta_encoding
from topojson.utils import serialize_as_geojson


def grid_topology(transform=None):
    """A 3 by 3 grid of unit parcels. The center parcel is 乙, the other eight are
    甲, and a detached 甲 square northeast of the grid touches it only at the
    corner point (3, 3). Every unit edge is one original arc; the four edges of
    the center parcel are therefore arcs 5, 6, 16 and 19."""
    arcs = []
    for y in range(3):
        for x in range(4):
            arcs.append([[x, y], [x, y + 1]])  # vertical arc 4*y + x
    for y in range(4):
        for x in range(3):
            arcs.append([[x, y], [x + 1, y]])  # horizontal arc 12 + 3*y + x
    arcs += [
        [[3, 3], [4, 3]],
        [[4, 3], [4, 4]],
        [[4, 4], [3, 4]],
        [[3, 4], [3, 3]],
    ]

    def vertical(x, y):
        return 4 * y + x

    def horizontal(x, y):
        return 12 + 3 * y + x

    def cell(i, j):
        return [
            horizontal(i, j),
            vertical(i + 1, j),
            ~horizontal(i, j + 1),
            ~vertical(i, j),
        ]

    geoms = []
    for j in range(3):
        for i in range(3):
            use = "乙" if (i, j) == (1, 1) else "甲"
            geoms.append(
                {"type": "Polygon", "arcs": [cell(i, j)], "properties": {"use": use}}
            )
    geoms.append(
        {"type": "Polygon", "arcs": [[24, 25, 26, 27]], "properties": {"use": "甲"}}
    )

    topo = {
        "type": "Topology",
        "arcs": arcs,
        "objects": {"parcels": {"type": "GeometryCollection", "geometries": geoms}},
    }
    if transform is not None:
        topo["arcs"] = delta_encoding([np.asarray(arc) for arc in arcs])
        topo["transform"] = transform
    return topo


SEAM_ARCS = {5, 6, 16, 19}


def arc_id(ref):
    """The arc index of a signed TopoJSON arc reference (reverse is bitwise not)."""
    return ref if ref >= 0 else ~ref


def regions_of(result):
    return {
        geom["id"]: geom for geom in result["objects"]["regions"]["geometries"]
    }


def as_shapely(result, object_name):
    fc = serialize_as_geojson(
        dict(result, arcs=result["arcs"]), validate=False, objectname=object_name
    )
    return [
        shapely.geometry.shape(feature["geometry"]) for feature in fc["features"]
    ]


def test_dissolve_grid_faces_and_hole():
    result = dissolve(grid_topology(), key="use", object_name="parcels")
    jia, yi = regions_of(result)["甲"], regions_of(result)["乙"]

    # 甲 has two faces: the big face around the center and the detached square
    assert jia["type"] == "MultiPolygon"
    big_face, small_face = jia["arcs"]
    assert len(big_face) == 2  # exterior and one unit hole
    assert len(small_face) == 1  # the corner-only square has no hole
    assert yi["type"] == "Polygon" and len(yi["arcs"]) == 1

    # the hole is bounded by the four original center edges
    assert {arc_id(ref) for ref in big_face[1]} == SEAM_ARCS

    shapes = as_shapely(result, "regions")
    jia_shape = next(shape for shape in shapes if shape.geom_type == "MultiPolygon")
    big, small = jia_shape.geoms
    assert big.is_valid and small.is_valid
    assert shapely.area(big) == 8 and shapely.area(small) == 1
    assert len(big.interiors) == 1
    assert shapely.area(shapely.Polygon(big.interiors[0])) == 1


def test_dissolve_keeps_original_arcs_and_direction():
    source = grid_topology()
    result = dissolve(source, key="use", object_name="parcels")

    # arcs are untouched, so every reference stays valid
    assert result["arcs"] == source["arcs"]
    assert result["arcs"] is not source["arcs"]
    max_arc = len(source["arcs"]) - 1
    for geom in result["objects"]["regions"]["geometries"]:
        polygons = geom["arcs"] if geom["type"] == "MultiPolygon" else [geom["arcs"]]
        for polygon in polygons:
            for ring in polygon:
                for ref in ring:
                    assert 0 <= arc_id(ref) <= max_arc

    # the hole of 甲 and the exterior of 乙 use the same four arcs, in opposite
    # directions, keeping the references of the original rings
    jia_hole = regions_of(result)["甲"]["arcs"][0][1]
    yi_exterior = regions_of(result)["乙"]["arcs"][0]
    assert {arc_id(ref) for ref in jia_hole} == SEAM_ARCS
    assert {arc_id(ref) for ref in yi_exterior} == SEAM_ARCS
    assert {~ref for ref in jia_hole} == set(yi_exterior)


def test_dissolve_patrol_table():
    result = dissolve(grid_topology(), key="use", object_name="parcels")
    patrols = result["objects"]["patrols"]["geometries"]
    assert len(patrols) == 1
    patrol = patrols[0]
    assert patrol["properties"]["groups"] == ["甲", "乙"]

    borders = patrol["properties"]["borders"]
    assert len(borders) == 4
    assert {border["arc"] for border in borders} == SEAM_ARCS
    assert all(border["length"] == 1 for border in borders)
    for border in borders:
        ref_a, ref_b = border["references"]
        assert arc_id(ref_a) == arc_id(ref_b) == border["arc"]
        assert ref_a == ~ref_b  # the two sides walk the arc in opposite directions

    # the patrol geometry itself references the same arc of each border
    assert {line[0] for line in patrol["arcs"]} == {
        border["references"][0] for border in borders
    }

    # edges shared by two 甲 parcels and corner contact do not make a border
    assert all(border["arc"] not in (24, 25, 26, 27) for border in borders)
    lines = as_shapely(result, "patrols")[0]
    assert len(lines.geoms) == 4


def test_dissolve_transform_lengths_and_references():
    transform = {"scale": [2.0, 1.0], "translate": [0.0, 0.0]}
    source = grid_topology(transform=transform)
    result = dissolve(source, key="use", object_name="parcels")

    # the transform and the delta-encoded arcs are passed on unchanged
    assert result["transform"] == transform
    assert result["arcs"] == source["arcs"]

    borders = result["objects"]["patrols"]["geometries"][0]["properties"]["borders"]
    lengths = {border["arc"]: border["length"] for border in borders}
    # vertical seams keep length 1, horizontal seams are twice as long in the world
    assert lengths[5] == lengths[6] == 1
    assert lengths[16] == lengths[19] == 2
    assert {border["arc"] for border in borders} == SEAM_ARCS
    assert {ref for border in borders for ref in border["references"]} == {
        5,
        -6,
        -7,
        6,
        -17,
        16,
        19,
        -20,
    }

    shapes = as_shapely(result, "regions")
    jia = next(shape for shape in shapes if shape.geom_type == "MultiPolygon")
    big, small = jia.geoms
    assert shapely.area(shapely.Polygon(big.interiors[0])) == 2
    assert shapely.area(small) == 2


def test_dissolve_merges_multipolygon_parts_on_shared_edges():
    # two 甲 squares sharing an edge, a third 甲 square touching at a point only,
    # and a 乙 square sharing another edge
    arcs = [
        [[0, 0], [1, 0]],
        [[1, 0], [1, 1]],
        [[1, 1], [0, 1]],
        [[0, 1], [0, 0]],
        [[1, 0], [2, 0]],
        [[2, 0], [2, 1]],
        [[2, 1], [1, 1]],
        [[2, 1], [3, 1]],
        [[3, 1], [3, 2]],
        [[3, 2], [2, 2]],
        [[2, 2], [2, 1]],
        [[0, 0], [0, -1]],
        [[0, -1], [1, -1]],
        [[1, -1], [1, 0]],
    ]
    geoms = [
        {
            "type": "MultiPolygon",
            "arcs": [
                [[0, 1, 2, 3], [4, 5, 6, ~1]],
                [[7, 8, 9, 10]],
            ],
            "properties": {"use": "甲"},
        },
        {
            "type": "Polygon",
            "arcs": [[11, 12, 13, ~0]],
            "properties": {"use": "乙"},
        },
    ]
    topo = {
        "type": "Topology",
        "arcs": arcs,
        "objects": {"parcels": {"type": "GeometryCollection", "geometries": geoms}},
    }
    result = dissolve(topo, key="use", object_name="parcels")
    jia = regions_of(result)["甲"]

    # the edge-sharing parts become one face without a seam, the point-touching
    # part stays a second face
    assert jia["type"] == "MultiPolygon" and len(jia["arcs"]) == 2
    merged_face = jia["arcs"][0]
    assert len(merged_face) == 1
    assert 1 not in [arc_id(ref) for ref in merged_face[0]]  # the shared seam is gone

    shapes = as_shapely(result, "regions")
    jia_shape = next(shape for shape in shapes if shape.geom_type == "MultiPolygon")
    assert len(jia_shape.geoms) == 2
    assert all(shape.is_valid for shape in shapes)
    assert shapely.area(jia_shape) == 3

    # 甲 and 乙 share exactly the bottom edge of the first square (arc 0)
    borders = result["objects"]["patrols"]["geometries"][0]["properties"]["borders"]
    assert [border["arc"] for border in borders] == [0]


def test_dissolve_keeps_original_layer_and_is_standard_topojson():
    source = grid_topology()
    result = dissolve(source, key="use", object_name="parcels")

    # the input object is still there, unchanged and independently readable
    assert json.loads(json.dumps(result["objects"]["parcels"])) == source["objects"][
        "parcels"
    ]
    original = serialize_as_geojson(
        dict(result, arcs=result["arcs"]), validate=False, objectname="parcels"
    )
    assert len(original["features"]) == 10

    # plain JSON readers can open it and the library can parse it back
    text = json.dumps(result)
    parsed = Topology(json.loads(text), object_name="parcels")
    assert set(parsed.output["objects"]) == {"parcels", "regions", "patrols"}
    for object_name in ("regions", "patrols"):
        fc = serialize_as_geojson(
            parsed._copy_output(), validate=False, objectname=object_name
        )
        assert fc["type"] == "FeatureCollection"


def test_dissolve_output_is_plain_json_with_bbox():
    # the Topology parser stores the bbox with numpy scalars; the dissolved
    # topology must still be writable with the standard library json module
    topo = Topology(grid_topology(), object_name="parcels")
    result = topo.dissolve(key="use").output
    assert all(isinstance(value, float) for value in result["bbox"])
    json.loads(json.dumps(result))


def test_dissolve_topology_method_and_inplace():
    topo = Topology(grid_topology(), object_name="parcels")
    result = topo.dissolve(key="use")
    assert isinstance(result, Topology) and result is not topo
    assert "regions" not in topo.output["objects"]
    assert "regions" in result.output["objects"]

    assert topo.dissolve(key="use", inplace=True) is None
    assert "regions" in topo.output["objects"]
    assert "patrols" in topo.output["objects"]


def test_dissolve_validates_input():
    topo = grid_topology()
    with pytest.raises(ValueError, match="TopoJSON topology"):
        dissolve({"type": "FeatureCollection"}, key="use")
    with pytest.raises(ValueError, match="must not exist yet"):
        dissolve(topo, key="use", region_name="parcels")
    with pytest.raises(KeyError):
        dissolve(topo, key="use", object_name="missing")

    point_topo = {
        "type": "Topology",
        "arcs": [],
        "objects": {
            "parcels": {
                "type": "GeometryCollection",
                "geometries": [
                    {"type": "Point", "coordinates": [0, 0]},
                ],
            }
        },
    }
    with pytest.raises(TypeError, match="polygons"):
        dissolve(point_topo, object_name="parcels")

    no_key = {
        "type": "Topology",
        "arcs": [[[0, 0], [1, 0]]],
        "objects": {
            "parcels": {
                "type": "GeometryCollection",
                "geometries": [{"type": "Polygon", "arcs": [[0]]}],
            }
        },
    }
    with pytest.raises(ValueError, match="use"):
        dissolve(no_key, key="use", object_name="parcels")


def test_dissolve_single_group_removes_all_seams():
    # a 2 by 2 grid that all belongs to one group becomes one face, with the
    # internal cross removed and no patrol border at all
    arcs = []
    for y in range(2):
        for x in range(3):
            arcs.append([[x, y], [x, y + 1]])  # vertical arc 3*y + x
    for y in range(3):
        for x in range(2):
            arcs.append([[x, y], [x + 1, y]])  # horizontal arc 6 + 2*y + x

    def vertical(x, y):
        return 3 * y + x

    def horizontal(x, y):
        return 6 + 2 * y + x

    def cell(i, j):
        return [
            horizontal(i, j),
            vertical(i + 1, j),
            ~horizontal(i, j + 1),
            ~vertical(i, j),
        ]

    geoms = [
        {"type": "Polygon", "arcs": [cell(i, j)], "properties": {"use": "甲"}}
        for j in range(2)
        for i in range(2)
    ]
    topo = {
        "type": "Topology",
        "arcs": arcs,
        "objects": {"parcels": {"type": "GeometryCollection", "geometries": geoms}},
    }
    result = dissolve(topo, key="use", object_name="parcels")
    regions = result["objects"]["regions"]["geometries"]
    assert len(regions) == 1
    assert regions[0]["type"] == "Polygon" and len(regions[0]["arcs"]) == 1
    assert result["objects"]["patrols"]["geometries"] == []

    used = {arc_id(ref) for ring in regions[0]["arcs"] for ref in ring}
    assert {1, 4, 8, 9} not in used  # the internal cross
    assert used == {0, 2, 3, 5, 6, 7, 10, 11}  # only the outer boundary
    assert shapely.area(as_shapely(result, "regions")[0]) == 4


def test_dissolve_empty_object():
    topo = {
        "type": "Topology",
        "arcs": [],
        "objects": {"parcels": {"type": "GeometryCollection", "geometries": []}},
    }
    result = dissolve(topo, object_name="parcels")
    assert result["objects"]["regions"]["geometries"] == []
    assert result["objects"]["patrols"]["geometries"] == []


def test_dissolve_flattened_multipolygon_and_same_direction_arcs():
    # older topojson files flatten the rings of a MultiPolygon; two disjoint
    # squares of one group stay two faces of one region
    arcs = [
        [[0, 0], [1, 0]],
        [[1, 0], [1, 1]],
        [[1, 1], [0, 1]],
        [[0, 1], [0, 0]],
        [[2, 0], [3, 0]],
        [[3, 0], [3, 1]],
        [[3, 1], [2, 1]],
        [[2, 1], [2, 0]],
    ]
    topo = {
        "type": "Topology",
        "arcs": arcs,
        "objects": {
            "parcels": {
                "type": "GeometryCollection",
                "geometries": [
                    {
                        "type": "MultiPolygon",
                        "arcs": [[0, 1, 2, 3], [4, 5, 6, 7]],
                        "properties": {"use": "甲"},
                    }
                ],
            }
        },
    }
    result = dissolve(topo, key="use", object_name="parcels")
    region = result["objects"]["regions"]["geometries"][0]
    assert region["type"] == "MultiPolygon" and len(region["arcs"]) == 2

    # two polygons walking one arc in the same direction overlap or are duplicated
    bad = {
        "type": "Topology",
        "arcs": [[[0, 0], [1, 0]], [[1, 0], [1, 1]], [[1, 1], [0, 0]]],
        "objects": {
            "parcels": {
                "type": "GeometryCollection",
                "geometries": [
                    {"type": "Polygon", "arcs": [[0, 1, 2]], "properties": {"use": "甲"}},
                    {"type": "Polygon", "arcs": [[0, 1, 2]], "properties": {"use": "乙"}},
                ],
            }
        },
    }
    with pytest.raises(ValueError, match="same direction"):
        dissolve(bad, key="use", object_name="parcels")


def test_dissolve_accepts_feature_collection():
    arcs = [
        [[0, 0], [1, 0]],
        [[1, 0], [1, 1]],
        [[1, 1], [0, 1]],
        [[0, 1], [0, 0]],
        [[1, 0], [2, 0]],
        [[2, 0], [2, 1]],
        [[2, 1], [1, 1]],
    ]
    topo = {
        "type": "Topology",
        "arcs": arcs,
        "objects": {
            "parcels": {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": "a",
                        "geometry": {"type": "Polygon", "arcs": [[0, 1, 2, 3]]},
                    },
                    {
                        "type": "Feature",
                        "id": "b",
                        "geometry": {"type": "Polygon", "arcs": [[4, 5, 6, ~1]]},
                    },
                ],
            }
        },
    }
    result = dissolve(topo, object_name="parcels")
    assert [
        geom["id"] for geom in result["objects"]["regions"]["geometries"]
    ] == ["a", "b"]
    border = result["objects"]["patrols"]["geometries"][0]["properties"]["borders"]
    assert [item["arc"] for item in border] == [1]
    # the input objects are copied, never edited in place
    assert "id" not in topo["objects"]["parcels"]["features"][0]["geometry"]


def test_dissolve_groups_by_id_by_default():
    arcs = [
        [[0, 0], [1, 0]],
        [[1, 0], [1, 1]],
        [[1, 1], [0, 1]],
        [[0, 1], [0, 0]],
        [[1, 0], [2, 0]],
        [[2, 0], [2, 1]],
        [[2, 1], [1, 1]],
    ]
    geoms = [
        {"type": "Polygon", "arcs": [[0, 1, 2, 3]], "id": "a"},
        {"type": "Polygon", "arcs": [[4, 5, 6, ~1]], "id": "b"},
    ]
    topo = {
        "type": "Topology",
        "arcs": arcs,
        "objects": {"parcels": {"type": "GeometryCollection", "geometries": geoms}},
    }
    result = dissolve(topo, object_name="parcels")
    assert [geom["id"] for geom in result["objects"]["regions"]["geometries"]] == [
        "a",
        "b",
    ]
    # distinct ids sharing an edge make a patrol border, not a merge
    borders = result["objects"]["patrols"]["geometries"][0]["properties"]["borders"]
    assert [border["arc"] for border in borders] == [1]
    assert geometry.box(0, 0, 2, 1).equals(
        shapely.unary_union(as_shapely(result, "regions"))
    )
