"""
Point and multi-object regressions:

* a topology with several objects keeps one shared coordinate table, so a Point
  or MultiPoint in every object is resolved and the file can be reopened;
* Point, MultiPoint, lines and nested GeometryCollections are interpreted on one
  quantization grid, after building, after ``topoquantize``/``toposimplify`` and
  after reading a saved topology back;
* equal coordinates in different features stay separate features.
"""

import io
import json

import numpy as np
import pytest
from shapely import geometry

import topojson
from topojson.ops import arc_coordinates


GRID = {"scale": [1.0, 1.0], "translate": [0.0, 0.0]}


def feature_collection(geoms):
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"id": i},
                "geometry": geometry.mapping(geom),
            }
            for i, geom in enumerate(geoms)
        ],
    }


def geojson_features(topo, object_name=0):
    text = topo.to_geojson(object_name=object_name)
    return {f["properties"]["id"]: f["geometry"] for f in json.loads(text)["features"]}


def test_nested_point_collection_roundtrip_and_reopen():
    data = feature_collection(
        [
            geometry.Point(5, 2),
            geometry.GeometryCollection(
                [
                    geometry.MultiPoint([(5, 2), (6, 2)]),
                    geometry.LineString([(5, 2), (7, 2)]),
                    geometry.GeometryCollection([geometry.Point(8, 8)]),
                ]
            ),
        ]
    )
    topo = topojson.Topology(data, prequantize=GRID)

    # the serialized topology no longer carries the internal coordinate table
    saved = topo.to_dict()
    assert "coordinates" not in saved
    geoms = geojson_features(topo)
    assert geoms[0] == {"type": "Point", "coordinates": [5.0, 2.0]}
    nested = geoms[1]["geometries"]
    assert nested[0] == {
        "type": "MultiPoint",
        "coordinates": [[5.0, 2.0], [6.0, 2.0]],
    }
    assert nested[1] == {
        "type": "LineString",
        "coordinates": [[5.0, 2.0], [7.0, 2.0]],
    }
    assert nested[2] == {
        "type": "GeometryCollection",
        "geometries": [{"type": "Point", "coordinates": [8.0, 8.0]}],
    }

    # reopening gives the same result, and querying repeatedly changes nothing
    reopened = topojson.Topology.read_json(io.StringIO(topo.to_json()))
    assert geojson_features(reopened) == geoms
    assert geojson_features(reopened) == geoms


def test_unquantized_points_still_read():
    data = feature_collection(
        [
            geometry.Point(0.5, 0.5),
            geometry.MultiPoint([(0.5, 0.5), (1.5, 1.5)]),
            geometry.LineString([(0.0, 0.0), (2.0, 2.0)]),
        ]
    )
    topo = topojson.Topology(data, prequantize=False)
    reopened = topojson.Topology.read_json(io.StringIO(topo.to_json()))
    geoms = geojson_features(reopened)
    assert geoms[0] == {"type": "Point", "coordinates": [0.5, 0.5]}
    assert geoms[1] == {
        "type": "MultiPoint",
        "coordinates": [[0.5, 0.5], [1.5, 1.5]],
    }


def test_topoquantize_moves_points_to_the_same_grid_as_lines():
    data = feature_collection(
        [
            geometry.Point(3, 2),
            geometry.Point(5, 2),
            geometry.LineString([(3, 2), (9, 2)]),
        ]
    )
    topo = topojson.Topology(data, prequantize=GRID)

    # a saved batch is reopened and drawn on a coarser grid
    def draw(scale):
        reopened = topojson.Topology.read_json(io.StringIO(topo.to_json()))
        grid = {"scale": [float(scale), 1.0], "translate": [0.0, 0.0]}
        return geojson_features(reopened.topoquantize(grid))

    scale3 = draw(3)
    assert scale3[0]["coordinates"] == [3.0, 2.0]
    assert scale3[1]["coordinates"] == [6.0, 2.0]
    # the line keeps its own original vertex, distinct from the points
    assert scale3[2]["coordinates"][0] == [3.0, 2.0]

    scale4 = draw(4)
    assert scale4[0]["coordinates"] == [4.0, 2.0]

    # an approval moves only the first point; the second point and the line stay
    approved = feature_collection(
        [
            geometry.Point(8, 2),
            geometry.Point(5, 2),
            geometry.LineString([(3, 2), (9, 2)]),
        ]
    )
    topo2 = topojson.Topology(approved, prequantize=GRID)
    reopened2 = topojson.Topology.read_json(io.StringIO(topo2.to_json()))
    grid3 = {"scale": [3.0, 1.0], "translate": [0.0, 0.0]}
    out = geojson_features(reopened2.topoquantize(grid3))
    assert out[0]["coordinates"] == [9.0, 2.0]
    assert out[1]["coordinates"] == [6.0, 2.0]
    assert out[2]["coordinates"][0] == [3.0, 2.0]


def test_points_only_topology_quantizes():
    topo = topojson.Topology(
        feature_collection([geometry.Point(3, 2), geometry.Point(6, 2)]),
        prequantize=GRID,
    )
    grid3 = {"scale": [3.0, 1.0], "translate": [0.0, 0.0]}
    quantized = topo.topoquantize(grid3)
    geoms = geojson_features(quantized)
    assert geoms[0]["coordinates"] == [3.0, 2.0]
    assert geoms[1]["coordinates"] == [6.0, 2.0]

    # in place and chained re-quantization stay on the grid
    topo.topoquantize(grid3, inplace=True)
    assert geojson_features(topo)[0]["coordinates"] == [3.0, 2.0]
    back = topo.topoquantize(GRID)
    assert geojson_features(back)[1]["coordinates"] == [6.0, 2.0]


def test_toposimplify_keeps_points_on_the_line_grid():
    data = feature_collection(
        [
            geometry.Point(3, 2),
            geometry.LineString([(0, 0), (3, 2), (6, 2)]),
        ]
    )
    topo = topojson.Topology(data, prequantize=GRID)
    reopened = topojson.Topology.read_json(io.StringIO(topo.to_json()))
    simplified = reopened.toposimplify(0.5)

    # points and arcs are decoded with the same transform, so the point (3, 2)
    # is re-quantized and dequantized consistently with the new grid
    transform = simplified.output["transform"]
    expected = (
        np.round((np.array([3, 2]) - transform["translate"]) / transform["scale"])
        * transform["scale"]
        + transform["translate"]
    ).tolist()
    assert geojson_features(simplified)[0]["coordinates"] == expected
    arc_vertices = np.concatenate(
        arc_coordinates(simplified.output["arcs"], simplified.output["transform"])
    ).tolist()
    assert expected in arc_vertices


def test_equal_coordinates_keep_distinct_features_across_two_grids():
    data = feature_collection(
        [
            geometry.LineString([(5, 2), (9, 2)]),
            geometry.Point(3, 2),
            geometry.Point(7, 2),
            geometry.Point(5, 2),
        ]
    )
    grid_a = {"scale": [4.0, 1.0], "translate": [0.0, 0.0]}
    grid_b = {"scale": [4.0, 1.0], "translate": [2.0, 0.0]}

    def cells(grid):
        topo = topojson.Topology(data, prequantize=grid)
        reopened = topojson.Topology.read_json(io.StringIO(topo.to_json()))
        obj = reopened.output["objects"]["data"]["geometries"]
        out = {}
        for feat in obj:
            if feat["type"] == "Point":
                out[feat["properties"]["id"]] = tuple(feat["coordinates"])
            else:
                out[feat["properties"]["id"]] = tuple(
                    reopened.output["arcs"][abs(feat["arcs"][0])][0]
                )
        return out

    cells_a, cells_b = cells(grid_a), cells(grid_b)
    # (3, 2) is co-cellular with the line vertex on grid A only, (7, 2) on B only
    assert cells_a[1] == cells_a[0] and cells_b[1] != cells_b[0]
    assert cells_b[2] == cells_b[0] and cells_a[2] != cells_a[0]
    # the true point (5, 2) matches both grids
    assert cells_a[3] == cells_a[0] and cells_b[3] == cells_b[0]

    # two independent tickets at the same coordinate are not merged into one
    tickets = feature_collection(
        [geometry.Point(5, 2), geometry.Point(5, 2)]
    )
    tickets["features"][0]["properties"]["ticket"] = "one"
    tickets["features"][1]["properties"]["ticket"] = "two"
    topo = topojson.Topology(tickets, prequantize=grid_a)
    reopened = topojson.Topology.read_json(io.StringIO(topo.to_json()))
    points = [
        g for g in reopened.output["objects"]["data"]["geometries"]
        if g["type"] == "Point"
    ]
    assert len(points) == 2
    assert [g["coordinates"] for g in points] == [[1, 2], [1, 2]]


def test_two_objects_share_one_coordinate_table():
    geopandas = pytest.importorskip("geopandas")

    meters = geopandas.GeoDataFrame(
        geometry=[
            geometry.Point(3, 2),
            geometry.LineString([(3, 2), (4, 2)]),
        ]
    )
    fills = geopandas.GeoDataFrame(
        geometry=[
            geometry.Point(5, 2),
            geometry.GeometryCollection(
                [
                    geometry.MultiPoint([(5, 2), (6, 2)]),
                    geometry.LineString([(5, 2), (7, 2)]),
                ]
            ),
        ]
    )
    topo = topojson.Topology(
        [meters, fills], object_name=["meters", "fills"], prequantize=GRID
    )

    # one shared table backs the point indices of both objects; equal
    # coordinates of different features stay separate entries, they are not
    # merged into one measurement
    coords = [entry[0] for entry in topo.output["coordinates"]]
    assert coords == [[3, 2], [5, 2], [5, 2], [6, 2]]
    meters_gj = json.loads(topo.to_geojson(object_name="meters"))["features"]
    fills_gj = json.loads(topo.to_geojson(object_name="fills"))["features"]
    assert meters_gj[0]["geometry"]["coordinates"] == [3.0, 2.0]
    nested = fills_gj[1]["geometry"]["geometries"]
    assert nested[0]["coordinates"] == [[5.0, 2.0], [6.0, 2.0]]

    # the saved topology reopens and each object is queryable, in any order
    reopened = topojson.Topology.read_json(io.StringIO(topo.to_json()))
    assert reopened.options.object_name == ["meters", "fills"]
    fills_first = json.loads(
        reopened.to_geojson(object_name="fills")
    )["features"]
    meters_after = json.loads(
        reopened.to_geojson(object_name="meters")
    )["features"]
    assert fills_first[0]["geometry"]["coordinates"] == [5.0, 2.0]
    assert meters_after[0]["geometry"]["coordinates"] == [3.0, 2.0]
