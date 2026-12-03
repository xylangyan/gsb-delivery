"""Tests for local, group-aware archival merging (cjio.archive)."""

import copy
import json
import os

import pytest
from click.testing import CliRunner

from cjio import archive, cityjson
from cjio import cjio as cjio_cli


def _model(vertices, cityobjects):
    return {
        "type": "CityJSON",
        "version": "1.1",
        "CityObjects": cityobjects,
        "vertices": vertices,
        "transform": {"scale": [0.001, 0.001, 0.001], "translate": [100, 100, 0]},
    }


def _leaf():
    return {
        "type": "GenericCityObject",
        "geometry": [
            {"type": "MultiSurface", "lod": "1", "boundaries": [[[0, 1, 2]]]}
        ],
    }


def _archive_a():
    return _model(
        [[0, 0, 0], [1, 0, 0], [1, 1, 0]],
        {
            "p": {"type": "CityObjectGroup", "members": ["q"]},
            "q": {"type": "CityObjectGroup", "members": ["a"]},
            "a": _leaf(),
        },
    )


def _archive_b():
    return _model(
        [[10, 0, 0], [11, 0, 0], [11, 1, 0]],
        {
            "q": {"type": "CityObjectGroup", "members": ["p"]},
            "p": {"type": "CityObjectGroup", "members": ["b"]},
            "b": _leaf(),
        },
    )


def _permits():
    return [
        {"groups": [("A", "p"), ("B", "p")], "fee": 1},
        {"groups": [("A", "q"), ("B", "q")], "fee": 3},
    ]


def _xyz(cm, oid):
    co = cm.j["CityObjects"][oid]
    vertices = cm.j["vertices"]
    transform = cm.j["transform"]
    points = []
    for face in co["geometry"][0]["boundaries"][0]:
        for ring in face:
            v = vertices[ring]
            points.append(
                tuple(
                    round(v[i] * transform["scale"][i] + transform["translate"][i], 6)
                    for i in range(3)
                )
            )
    return points


def test_both_pairs_close_a_cycle_so_only_q_is_merged():
    result = archive.merge_groups(
        [("A", _archive_a()), ("B", _archive_b())],
        permits=_permits(),
        compress_digits=3,
    )
    assert result.review_cost == 1
    assert len(result.adopted) == 1
    assert result.adopted[0]["left"] == ("A", "q")
    assert result.adopted[0]["right"] == ("B", "q")

    p_a = result.lookup_relation(("A", "p"), ("A", "q"))
    q = result.lookup_relation(("A", "q"), ("A", "a"))[0]
    assert p_a == ("p", "q")
    children = result.j["CityObjects"][q]["children"]
    assert set(children) == {"a", "p__B"}

    assert result.lookup_relation(("B", "q"), ("B", "p")) == ("q", "p__B")
    assert result.lookup_relation(("B", "p"), ("B", "b")) == ("p__B", "b")
    assert result.j["CityObjects"]["a"]["parents"] == ["q"]
    assert result.j["CityObjects"]["b"]["parents"] == ["p__B"]

    # -- no group cycles and every end point is a real output object
    edges = {}
    for oid, co in result.j["CityObjects"].items():
        for cid in co.get("children", []):
            edges[(oid, cid)] = True
    assert archive._find_cycle(edges) is None
    for relation, endpoints in result.relation_map.items():
        for out_id in endpoints:
            assert out_id in result.j["CityObjects"]


def test_cycle_error_names_relations_and_choices():
    with pytest.raises(archive.GroupCycleError) as exc:
        archive.merge_groups(
            [("A", _archive_a()), ("B", _archive_b())],
            permits=_permits(),
            require_all=True,
            compress_digits=3,
        )
    message = str(exc.value)
    assert "A:p -> A:q" in message
    assert "B:q -> B:p" in message
    assert "A:p + B:p" in message
    assert "A:q + B:q" in message


def test_cancelled_relation_allows_both_pairs():
    result = archive.merge_groups(
        [("A", _archive_a()), ("B", _archive_b())],
        permits=_permits(),
        cancelled=[("B", "q", "p")],
        compress_digits=3,
    )
    assert result.review_cost == 0
    assert len(result.adopted) == 2
    assert result.lookup_relation(("B", "p"), ("B", "b")) == ("p", "b")
    assert result.j["CityObjects"]["p"]["children"] == ["q", "b"]
    assert result.j["CityObjects"]["q"]["children"] == ["a"]
    with pytest.raises(KeyError):
        result.lookup_relation(("B", "q"), ("B", "p"))


def test_geometry_survives_the_shift():
    result = archive.merge_groups(
        [("A", _archive_a()), ("B", _archive_b())],
        permits=_permits(),
        compress_digits=3,
    )
    cm = result.cityjson()
    assert _xyz(cm, "a") == [(100.0, 100.0, 0.0), (100.001, 100.0, 0.0), (100.001, 100.001, 0.0)]
    assert _xyz(cm, "b") == [(100.01, 100.0, 0.0), (100.011, 100.0, 0.0), (100.011, 100.001, 0.0)]


def test_cityjson_method_and_regular_merge_untouched():
    a = cityjson.CityJSON(j=_archive_a())
    result = a.merge_groups([cityjson.CityJSON(j=_archive_b())], permits=_permits())
    assert result.review_cost == 1
    assert a.j is result.j

    regular = cityjson.CityJSON(j=_archive_a())
    regular.merge([cityjson.CityJSON(j=_archive_b())])
    # -- the old merge still conflates identifiers by name
    assert "q" in regular.j["CityObjects"]
    assert len(regular.j["vertices"]) == 6


def test_cli_merge_groups(tmp_path):
    a_path = tmp_path / "A.city.json"
    b_path = tmp_path / "B.city.json"
    out_path = tmp_path / "out.city.json"
    a_path.write_text(json.dumps(_archive_a()))
    b_path.write_text(json.dumps(_archive_b()))

    runner = CliRunner()
    result = runner.invoke(
        cjio_cli.cli,
        [
            str(a_path),
            "merge_groups",
            str(b_path),
            "--pair",
            "A:p=B:p@1",
            "--pair",
            "A:q=B:q@3",
            "save",
            str(out_path),
        ],
    )
    assert result.exit_code == 0, result.output
    saved = json.loads(out_path.read_text())
    assert saved["CityObjects"]["q"]["children"] == ["a", "p__B"]
    assert saved["CityObjects"]["p"]["children"] == ["q"]
