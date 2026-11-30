"""Tests for the intake-order driven triangulation."""

import copy
import json

import pytest

from cjio import cityjson, intake


def real(vertex):
    return tuple(vertex)


def build_model():
    vertices = [
        [0, 0, 0],
        [4, 0, 0],
        [4, 4, 0],
        [0, 4, 0],
        [1, 1, 0],
        [3, 1, 0],
        [3, 3, 0],
        [1, 3, 0],
        [0, 8, 0],
        [4, 8, 0],
        [0, 0, -2],
        [4, 0, -2],
        [4, 4, -2],
        [0, 4, -2],
        [1, 1, -2],
        [3, 1, -2],
        [3, 3, -2],
        [1, 3, -2],
        [4, 0, -3],
        [4, 4, -3],
        [0, 4, -3],
        [0, 0, -3],
        # a south wall that topologically shares the roof's y=0 edge
        [0, 0, 2],
        [4, 0, 2],
        [4, 4, 2],
        [0, 4, 2],
        # a purely coincidental face: it repeats the (2,4) position with its own
        # vertices and does not share any edge with the roof
        [2, 4, 3],
        [3, 4, 3],
        [3, 6, 3],
        [2, 6, 3],
    ]
    uv = [
        [0.0, 1.0],
        [1.0, 1.0],
        [0.0, 0.0],
        [1.0, 0.0],
        [0.2, 0.2],
        [0.8, 0.2],
        [0.8, 0.8],
        [0.2, 0.8],
        [0.0, 0.0],
        [1.0, 1.0],
        [0.0, 0.0],
        [1.0, 0.0],
        [0.0, 1.0],
        [1.0, 1.0],
        [0.4, 0.4],
        [0.6, 0.4],
        [0.6, 0.6],
        [0.4, 0.6],
        [0.0, 1.0],
        [0.0, 0.0],
        [1.0, 1.0],
        [1.0, 0.0],
    ]

    outer_shell = [
        [[0, 1, 2, 3], [4, 5, 6, 7]],
        [[3, 2, 9, 8]],
        [[1, 0, 22, 23]],
    ]
    inner_shell = [
        [[10, 11, 12, 13], [14, 15, 16, 17]],
        [[18, 19, 20, 21]],
    ]

    roof_day = [[[0, 0, 1, 2, 3]], [[0, 4, 5, 6, 7]]]
    roof_night = [[[1, 10, 11, 12, 13]], [[1, 14, 15, 16, 17]]]
    north_day = [[0, 18, 19, 8, 9]]
    north_night = [[None]]

    def wall(index):
        return [[index, 10, 11, 12, 13]]

    south_day = [[0, 0, 1, 2, 3]]
    south_night = [[1, 10, 11, 12, 13]]
    outer_day = [roof_day, north_day, south_day]
    outer_night = [roof_night, north_night, south_night]
    inner_day = [roof_day, wall(0)]
    inner_night = [roof_night, [[1, 10, 11, 12, 13]]]

    model = {
        "type": "CityJSON",
        "version": "2.0",
        "CityObjects": {
            "building-1": {
                "type": "BuildingPart",
                "geometry": [
                    {
                        "type": "Solid",
                        "lod": "2",
                        "boundaries": [
                            copy.deepcopy(outer_shell),
                            copy.deepcopy(inner_shell),
                        ],
                        "semantics": {
                            "surfaces": [
                                {"type": "RoofSurface"},
                                {"type": "GroundSurface"},
                            ],
                            "values": [[0, 0, 0], [0, 1]],
                        },
                        "material": {
                            "outer": {"values": [[0, 0, 0], [1, 1]]},
                            "inner": {"values": [[1, 1, 0], [0, 0]]},
                        },
                        "texture": {
                            "day": {"values": [outer_day, inner_day]},
                            "night": {"values": [outer_night, inner_night]},
                        },
                    },
                    {
                        "type": "Solid",
                        "lod": "1",
                        "boundaries": [copy.deepcopy(outer_shell)],
                        "semantics": {
                            "surfaces": [{"type": "RoofSurface"}],
                            "values": [[0, 0, 0]],
                        },
                    },
                ],
            },
            "decoy": {
                "type": "BuildingPart",
                "geometry": [
                    {
                        "type": "MultiSurface",
                        "lod": "2",
                        "boundaries": [[[24, 25, 27, 26]]],
                    }
                ],
            },
        },
        "vertices": vertices,
        "appearance": {
            "textures": [
                {"type": "PNG", "image": "day.png"},
                {"type": "PNG", "image": "night.png"},
            ],
            "vertices-texture": uv,
            "materials": [{"name": "outer"}, {"name": "inner"}],
        },
    }
    return cityjson.CityJSON(j=model)


def make_order():
    roof = {"object": "building-1", "geometry": 0, "shell": 0, "face": 0}
    return {
        "lod": "2",
        "faces": [
            roof,
            {"object": "building-1", "geometry": 0, "shell": 1, "face": 0},
        ],
        "seams": [{"face": roof, "segment": [[2, 0, 0], [2, 4, 0]]}],
        "locked": [
            {"object": "building-1", "geometry": 0, "shell": 0, "face": 1}
        ],
    }


def outer_shell(cm):
    return cm.j["CityObjects"]["building-1"]["geometry"][0]["boundaries"][0]


def inner_shell(cm):
    return cm.j["CityObjects"]["building-1"]["geometry"][0]["boundaries"][1]


def coordinates(cm, face):
    return [real(cm.j["vertices"][index]) for index in face[0]]


def polygon_area(points):
    total = 0.0
    for index, point in enumerate(points):
        nxt = points[(index + 1) % len(points)]
        total += point[0] * nxt[1] - nxt[0] * point[1]
    return abs(total) * 0.5


def triangle_area(triangle):
    return polygon_area(list(triangle))


def north_area(cm):
    return polygon_area(coordinates(cm, outer_shell(cm)[1]))


def test_first_submission_locks_roof_and_completes_inner():
    cm = build_model()
    report = intake.run_intake(cm, make_order())

    processed = set(report["processed"])
    assert ("building-1", 0, 1, 0) in processed
    assert ("building-1", 0, 0, 0) not in processed

    # the roof and the south wall that shares its y=0 edge both wait for the
    # locked north neighbour; no face of that edge is delivered yet
    pending = intake.pending_faces(cm)
    assert {entry["face"] for entry in pending} == {
        "building-1|0|0|0",
        "building-1|0|0|2",
    }
    for item in pending:
        assert item["unlock"] == ["building-1|0|0|1"]
    item = next(entry for entry in pending if entry["face"] == "building-1|0|0|0")
    points = [tuple(entry["point"]) for entry in item["edge"] if "point" in entry]
    assert (2.0, 4.0, 0.0) in points
    assert (2.0, 4.0, 0.0) in [tuple(point) for point in item["points"]]

    # the inner shell face was completed and is still a triangulation of the
    # original face through the ledger
    assert len(inner_shell(cm)) > 1
    found = intake.intake_lookup(cm, (0.5, 0.5, -2.0))
    assert found
    assert all(item["face"][2] == 1 for item in found)

    # the roof and the north/south neighbours stay exactly as they were
    assert len(outer_shell(cm)) == 3
    assert coordinates(cm, outer_shell(cm)[0]) == [
        (0.0, 0.0, 0.0),
        (4.0, 0.0, 0.0),
        (4.0, 4.0, 0.0),
        (0.0, 4.0, 0.0),
    ]
    assert coordinates(cm, outer_shell(cm)[1]) == [
        (0.0, 4.0, 0.0),
        (4.0, 4.0, 0.0),
        (4.0, 8.0, 0.0),
        (0.0, 8.0, 0.0),
    ]
    assert north_area(cm) == pytest.approx(16.0)


def test_reopen_unlock_and_resubmit():
    cm = build_model()
    intake.run_intake(cm, make_order())

    reopened = cityjson.CityJSON(j=json.loads(json.dumps(cm.j)))
    status = intake.intake_status(reopened)
    assert status["lod"] == "2"
    assert status["faces"]["building-1|0|1|0"]["status"] == "done"
    assert status["pending"]["building-1|0|0|0"]["unlock"] == [
        "building-1|0|0|1"
    ]
    assert status["pending"]["building-1|0|0|2"]["unlock"] == [
        "building-1|0|0|1"
    ]

    # before the unlock the order must not change the locked faces
    before = copy.deepcopy(reopened.j["CityObjects"]["building-1"]["geometry"][0])
    intake.run_intake(reopened, make_order())
    assert (
        reopened.j["CityObjects"]["building-1"]["geometry"][0]["boundaries"][0]
        == before["boundaries"][0]
    )

    assert reopened.unlock_intake_face("building-1:0:0:1")
    report = intake.run_intake(reopened, make_order())
    processed = set(report["processed"])
    assert ("building-1", 0, 0, 0) in processed
    assert ("building-1", 0, 0, 1) in processed
    assert report["pending"] == []

    # the earlier inner face is still addressable by its original position
    found = reopened.intake_lookup((0.0, 0.0, -2.0))
    assert found
    assert all(item["face"] == ("building-1", 0, 1, 0) for item in found)

    # only one copy of each triangle survives a save/reload
    text = json.dumps(reopened.j)
    again = cityjson.CityJSON(j=json.loads(text))
    ledger = intake.intake_status(again)
    assert set(ledger["faces"]) == {
        "building-1|0|0|0",
        "building-1|0|0|1",
        "building-1|0|0|2",
        "building-1|0|1|0",
    }
    assert len(ledger["pending"]) == 0


def test_seam_only_in_solid_parts():
    cm = build_model()
    intake.run_intake(cm, make_order())
    cm.unlock_intake_face("building-1:0:0:1")
    intake.run_intake(cm, make_order())

    faces = outer_shell(cm)
    roof_faces = faces[:12]
    north_faces = faces[12:15]
    wall_faces = faces[15:]

    # the seam only appears in the solid bands y=0..1 and y=3..4; a roof
    # triangle never spans the hole's band 1..3
    for face in roof_faces:
        ys = [point[1] for point in coordinates(cm, face)]
        assert not (
            any(1.0 < y < 3.0 for y in ys)
            and any(y < 1.0 or y > 3.0 for y in ys)
        )

    # no triangle centroid lies inside the hole
    for face in roof_faces:
        points = coordinates(cm, face)
        center = (
            sum(point[0] for point in points) / 3.0,
            sum(point[1] for point in points) / 3.0,
        )
        assert not (1.0 < center[0] < 3.0 and 1.0 < center[1] < 3.0)

    left = [
        face
        for face in roof_faces
        if max(point[0] for point in coordinates(cm, face)) <= 2.0 + 1e-9
    ]
    right = [
        face
        for face in roof_faces
        if min(point[0] for point in coordinates(cm, face)) >= 2.0 - 1e-9
    ]
    assert sum(
        triangle_area(coordinates(cm, face)) for face in left
    ) == pytest.approx(6.0)
    assert sum(
        triangle_area(coordinates(cm, face)) for face in right
    ) == pytest.approx(6.0)

    # the north neighbour shares the y=4 edge and is split at the same point
    assert len(north_faces) == 3
    for face in north_faces:
        assert len(face[0]) == 3
    assert any(
        coordinates(cm, face)[2] == (2.0, 4.0, 0.0) for face in north_faces
    )

    # the south wall shares the y=0 edge; it is split at (2,0,0) as well
    assert len(wall_faces) == 3
    for face in wall_faces:
        assert len(face[0]) == 3
    assert any(
        coordinates(cm, face)[2] == (2.0, 0.0, 0.0) for face in wall_faces
    )
    assert len(
        cm.j["CityObjects"]["decoy"]["geometry"][0]["boundaries"]
    ) == 1
    assert cm.j["CityObjects"]["decoy"]["geometry"][0]["boundaries"][0][0] == [
        24,
        25,
        27,
        26,
    ]


def test_uv_and_provenance_at_shared_point():
    cm = build_model()
    intake.run_intake(cm, make_order())
    cm.unlock_intake_face("building-1:0:0:1")
    intake.run_intake(cm, make_order())

    point = (2.0, 4.0, 0.0)
    found = [item for item in intake.intake_lookup(cm, point) if item["face"][2] == 0]

    roof = [item for item in found if item["face"][3] == 0]
    north = [item for item in found if item["face"][3] == 1]
    assert roof and north

    roof_day = []
    roof_night = []
    for item in roof:
        index = item["triangle"].index(list(point))
        roof_day.append(item["uv"]["day"][index])
        roof_night.append(item["uv"]["night"][index])
    assert any(
        value == pytest.approx([0.5, 0.0]) for value in roof_day
    )
    assert any(
        value == pytest.approx([0.5, 1.0]) for value in roof_night
    )

    north_index = north[0]["triangle"].index(list(point))
    assert north[0]["uv"]["day"][north_index] == pytest.approx([0.0, 0.5])
    assert north[0]["uv"]["night"][north_index] is None

    # every corner can be traced back to its own face, and every textured
    # corner to an original corner or an edge of that same face
    for item in found:
        assert item["face"] == ("building-1", 0, 0, item["face"][3])
        for corner in item["corners"]:
            for name, info in corner["textures"].items():
                source = info["source"]
                assert source["kind"] in ("vertex", "edge")
                if source["kind"] == "edge":
                    assert len(source["edge"]) == 2


def test_materials_semantics_and_textures_follow_the_source_face():
    cm = build_model()
    intake.run_intake(cm, make_order())
    cm.unlock_intake_face("building-1:0:0:1")
    intake.run_intake(cm, make_order())

    geometry = cm.j["CityObjects"]["building-1"]["geometry"][0]
    faces = geometry["boundaries"]
    semantics = geometry["semantics"]["values"]
    material = geometry["material"]
    assert len(semantics[0]) == len(faces[0])
    assert len(semantics[1]) == len(faces[1])
    assert len(material["outer"]["values"][0]) == len(faces[0])
    assert len(material["inner"]["values"][0]) == len(faces[0])
    assert len(geometry["texture"]["day"]["values"][0]) == len(faces[0])
    assert len(geometry["texture"]["night"]["values"][0]) == len(faces[0])

    # roof triangles stay roof, inner roof triangles stay roof, floor stays floor
    assert all(value == 0 for value in semantics[0])
    assert semantics[1][0] == 0
    assert semantics[1][-1] == 1
    assert all(value == 0 for value in semantics[1][1:-1])

    # material and texture records must line up with every face, including the
    # untouched polygons, so a plain CityJSON reader sees the right material
    # and semantics on every triangle of the result
    for shell_index in (0, 1):
        for index, face in enumerate(faces[shell_index]):
            assert isinstance(material["outer"]["values"][shell_index][index], int)
            assert isinstance(material["inner"]["values"][shell_index][index], int)
            assert len(geometry["texture"]["day"]["values"][shell_index][index]) == 1
            assert len(geometry["texture"]["night"]["values"][shell_index][index]) == 1
            if len(face) >= 1:
                values = geometry["texture"]["day"]["values"][shell_index][index][0]
                assert values[0] is None or len(values) == 1 + len(face[0])

    # the north neighbour keeps its own material and has no night texture
    for index in range(12, 15):
        assert material["outer"]["values"][0][index] == 0
        assert material["inner"]["values"][0][index] == 1
        assert geometry["texture"]["night"]["values"][0][index] == [[None]]


def test_lod_one_geometry_is_delivered_unchanged():
    cm = build_model()
    lod1_before = copy.deepcopy(
        cm.j["CityObjects"]["building-1"]["geometry"][1]["boundaries"]
    )
    intake.run_intake(cm, make_order())
    cm.unlock_intake_face("building-1:0:0:1")
    intake.run_intake(cm, make_order())
    assert (
        cm.j["CityObjects"]["building-1"]["geometry"][1]["boundaries"]
        == lod1_before
    )


def test_face_references_accept_strings_and_tuples():
    assert intake.face_key("a:0:1:2") == ("a", 0, 1, 2)
    assert intake.face_key("a:0:2") == ("a", 0, None, 2)
    assert intake.face_key(["a", 0, 1, 2]) == ("a", 0, 1, 2)
    assert intake.face_key({"id": "a", "geometry": 0, "face": 1}) == (
        "a",
        0,
        None,
        1,
    )


def test_orders_can_be_loaded_from_a_file(tmp_path):
    cm = build_model()
    path = tmp_path / "order.json"
    path.write_text(json.dumps(make_order()))
    report = intake.run_intake(cm, str(path))
    assert report["lod"] == "2"
    assert report["pending"]


def test_cli_intake_roundtrip(tmp_path):
    from click.testing import CliRunner
    from cjio import cjio

    model_path = tmp_path / "model.city.json"
    order_path = tmp_path / "order.json"
    model_path.write_text(json.dumps(build_model().j))
    order_path.write_text(json.dumps(make_order()))

    runner = CliRunner()
    first = tmp_path / "first.city.json"
    result = runner.invoke(
        cjio.cli,
        args=[
            str(model_path),
            "intake",
            "--report",
            str(order_path),
            "save",
            str(first),
        ],
    )
    assert result.exit_code == 0, result.output
    assert first.exists()

    status = runner.invoke(
        cjio.cli, args=[str(first), "intake_status"]
    )
    assert status.exit_code == 0
    payload = json.loads(status.output[status.output.index("{") :])
    assert payload["pending"]
    reported = [
        point
        for entry in payload["pending"]
        for point in entry.get("points", [])
    ]
    assert [2.0, 4.0, 0.0] in reported

    second = tmp_path / "second.city.json"
    result = runner.invoke(
        cjio.cli,
        args=[
            str(first),
            "intake",
            "--unlock",
            "building-1:0:0:1",
            str(order_path),
            "save",
            str(second),
        ],
    )
    assert result.exit_code == 0, result.output

    lookup = runner.invoke(
        cjio.cli, args=[str(second), "intake_lookup", "2", "4", "0"]
    )
    assert lookup.exit_code == 0
    payload = json.loads(lookup.output[lookup.output.index("[") :])
    faces = {item["face"]["shell"] for item in payload}
    assert faces == {0}
