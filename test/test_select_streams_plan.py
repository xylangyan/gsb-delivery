import xml.etree.ElementTree as ET

import pytest
from xdf_fixtures import volume

import pyxdf
import pyxdf.pyxdf


def _files(tmp_path, *raw_volumes):
    paths = []
    for index, raw in enumerate(raw_volumes, start=1):
        path = tmp_path / f"volume-{index}.xdf"
        path.write_bytes(raw)
        paths.append(path)
    return paths


def _load_ids(path, query):
    streams, _ = pyxdf.load_xdf(path, select_streams=query)
    return [stream["info"]["stream_id"] for stream in streams]


def _sample_volumes(tmp_path):
    first = volume(
        (4, {"name": "Probe", "type": "EEG"}),
        (5, {"name": "Other", "type": "EEG"}),
    )
    second = volume(
        (4, {"name": "Probe", "type": "Markers"}),
        (6, {"name": "Probe", "type": "EEG"}),
    )
    return _files(tmp_path, first, second)


def test_one_query_works_for_both_volumes(tmp_path, monkeypatch):
    first, second = _sample_volumes(tmp_path)

    def forbidden_sample_read(*args, **kwargs):
        raise AssertionError("samples must not be read while planning")

    monkeypatch.setattr(pyxdf.pyxdf, "_read_chunk3", forbidden_sample_read)
    plan = pyxdf.preview_select_streams(
        [first, second],
        approved=[{4: True}, {6: True}],
        forbidden=[{5: True}, {4: True}],
        fields=["name", "type"],
    )

    assert plan.feasible
    assert plan.entry_count == 1
    assert plan.fields == ["name", "type"]
    assert list(plan) == [{"name": "Probe", "type": "EEG"}]
    assert plan.matches == [{4: [0], 5: []}, {4: [], 6: [0]}]
    assert _load_ids(first, plan) == [4]
    assert _load_ids(second, plan) == [6]

    approved = {
        (record["volume"], record["stream_id"]) for record in plan.approved_matches
    }
    assert approved == {(0, 4), (1, 6)}
    for record in plan.approved_matches:
        assert record["matches"] == [0]
        assert record["conditions"] == [{"name": "Probe", "type": "EEG"}]


def test_per_volume_queries_cannot_be_concatenated(tmp_path):
    first, second = _sample_volumes(tmp_path)

    name_query = [{"name": "Probe"}]
    type_query = [{"type": "EEG"}]
    # The exact-name query selects both the approved and the forbidden stream in
    # volume 2, and the exact-type query does the same in volume 1.
    assert _load_ids(first, name_query) == [4]
    assert _load_ids(second, name_query) == [4, 6]
    assert _load_ids(first, type_query) == [4, 5]
    assert _load_ids(second, type_query) == [6]
    assert _load_ids(first, name_query + type_query) == [4, 5]
    assert _load_ids(second, name_query + type_query) == [4, 6]

    plan = pyxdf.preview_select_streams(
        [first, second],
        approved=[{4: True}, {6: True}],
        forbidden=[{5: True}, {4: True}],
        fields=["name", "type"],
    )
    assert list(plan) == [{"name": "Probe", "type": "EEG"}]


def test_identical_allowed_headers_are_reported_not_merged(tmp_path):
    first = volume(
        (4, {"name": "Probe", "type": "EEG"}),
        (5, {"name": "Other", "type": "EEG"}),
    )
    second = volume(
        (4, {"name": "Probe", "type": "Markers"}),
        (6, {"name": "Probe", "type": "EEG"}),
    )
    third = volume((4, {"name": "Probe", "type": "EEG"}))
    paths = _files(tmp_path, first, second, third)

    plan = pyxdf.preview_select_streams(
        paths,
        approved=[{4: True}, {6: True}, {}],
        forbidden=[{5: True}, {4: True}, {4: True}],
        fields=["name", "type"],
    )
    assert not plan.feasible
    assert plan.query is None
    assert plan.select_streams is None
    assert plan.conflicts

    pairs = {
        (
            conflict["approved"]["volume"],
            conflict["approved"]["stream_id"],
            conflict["forbidden"]["volume"],
            conflict["forbidden"]["stream_id"],
        )
        for conflict in plan.conflicts
    }
    assert (0, 4, 2, 4) in pairs
    assert (1, 6, 2, 4) in pairs
    for conflict in plan.conflicts:
        assert conflict["fields"] == ("name", "type")
        assert conflict["values"] == {"name": "Probe", "type": "EEG"}
        assert conflict["approved"]["header"]["name"] == "Probe"
        assert conflict["forbidden"]["header"]["stream_id"] == 4
        # Stream ID 4 in volume 1 and volume 3 are two different real headers.
        assert conflict["approved"]["volume"] != conflict["forbidden"]["volume"]


def test_common_query_is_not_assembled_from_per_volume_optima(tmp_path):
    first = volume(
        (1, {"name": "Probe", "type": "Markers"}),
        (2, {"name": "Other", "type": "EEG"}),
    )
    second = volume(
        (1, {"name": "Other", "type": "Probe"}),
        (2, {"name": "Probe", "type": "Markers"}),
    )
    paths = _files(tmp_path, first, second)

    # Volume-local answers differ, but one shared query selects both approved IDs.
    plan = pyxdf.preview_select_streams(
        paths,
        approved=[{1: True}, {2: True}],
        fields=["name", "type"],
    )
    assert plan.feasible
    assert _load_ids(paths[0], plan) == [1]
    assert _load_ids(paths[1], plan) == [2]
    assert plan.fields == ["name"]
    assert list(plan) == [{"name": "Probe"}]


def test_candidate_values_are_shared_across_volumes_and_typed(tmp_path):
    first = volume(
        (
            1,
            {
                "name": "Probe",
                "type": "EEG",
                "channel_count": "8",
                "nominal_srate": "250",
            },
        )
    )
    second = volume(
        (
            2,
            {
                "name": "Probe",
                "type": "EEG",
                "channel_count": "8",
                "nominal_srate": "250",
            },
        )
    )
    paths = _files(tmp_path, first, second)
    plan = pyxdf.preview_select_streams(paths, [{1: True}, {2: True}], {})

    probe = next(v for v in plan.values["name"] if v["value"] == "Probe")
    assert probe["count"] == 2
    assert {(s["volume"], s["stream_id"]) for s in probe["sources"]} == {
        (0, 1),
        (1, 2),
    }
    assert plan.values["channel_count"][0]["value"] == 8
    assert plan.values["channel_count"][0]["count"] == 2
    assert plan.values["nominal_srate"][0]["value"] == 250.0
    assert plan.values["nominal_srate"][0]["count"] == 2

    # The public query has one occurrence of each field, no matter how many
    # headers share the value.
    assert plan.fields == ["name"]
    assert plan.entry_count == 1


def test_unreviewed_scope_is_explicit(tmp_path):
    raw = volume(
        (1, {"name": "Probe", "type": "EEG"}),
        (2, {"name": "Probe", "type": "EEG"}),
    )
    (path,) = _files(tmp_path, raw)

    allowed = pyxdf.preview_select_streams(
        path, approved={1: True}, unreviewed="allow", fields=["name"]
    )
    assert list(allowed) == [{"name": "Probe"}]
    assert allowed.matches == [{1: [0], 2: [0]}]

    denied = pyxdf.preview_select_streams(
        path, approved={1: True}, unreviewed="deny", fields=["name"]
    )
    assert not denied.feasible
    assert denied.query is None


def test_unreviewed_streams_do_not_create_query_entries(tmp_path):
    raw = volume(
        (1, {"name": "Probe", "type": "EEG"}),
        (2, {"name": "Probe", "type": "EEG"}),
        (3, {"name": "Other", "type": "EEG"}),
    )
    (path,) = _files(tmp_path, raw)
    plan = pyxdf.preview_select_streams(path, approved={1: True}, fields=["name"])
    assert plan.entry_count == 1
    assert list(plan) == [{"name": "Probe"}]
    assert not plan.conflicts


def test_headers_are_read_without_samples(tmp_path):
    desc = ET.Element("desc")
    manufacturer = ET.SubElement(desc, "manufacturer")
    manufacturer.text = "Acme"
    raw = volume(
        (
            7,
            {
                "name": "Probe",
                "type": "EEG",
                "source_id": "source-7",
                "hostname": "lab-pc",
                "channel_count": "4",
                "nominal_srate": "100",
                "desc": desc,
            },
        ),
        with_samples=True,
    )
    (path,) = _files(tmp_path, raw)
    headers = pyxdf.pyxdf.resolve_stream_headers(path)
    assert headers == [
        {
            "stream_id": 7,
            "name": "Probe",
            "type": "EEG",
            "source_id": "source-7",
            "created_at": None,
            "uid": None,
            "session_id": None,
            "hostname": "lab-pc",
            "channel_count": 4,
            "channel_format": "float32",
            "nominal_srate": 100.0,
        }
    ]


def test_field_restriction_and_invalid_inputs(tmp_path):
    first, second = _sample_volumes(tmp_path)
    with pytest.raises(ValueError, match="Unsupported candidate field"):
        pyxdf.preview_select_streams(
            [first, second],
            approved=[{4: True}, {6: True}],
            forbidden=[{5: True}, {4: True}],
            fields=["stream_id"],
        )
    with pytest.raises(ValueError, match="one table per volume"):
        pyxdf.preview_select_streams(
            [first, second],
            approved=[{4: True}, {6: True}, {7: True}],
        )
    with pytest.raises(ValueError, match="not present"):
        pyxdf.preview_select_streams(first, approved={99: True})


def test_alias_entry_points(tmp_path):
    first, second = _sample_volumes(tmp_path)
    plan = pyxdf.plan_select_streams(
        [first, second],
        approved=[{4: True}, {6: True}],
        forbidden=[{5: True}, {4: True}],
        fields=["name", "type"],
    )
    query = pyxdf.build_select_streams(
        [first, second],
        approved=[{4: True}, {6: True}],
        forbidden=[{5: True}, {4: True}],
        fields=["name", "type"],
    )
    assert query == [{"name": "Probe", "type": "EEG"}]
    assert plan.query == query
    assert _load_ids(first, query) == [4]
    assert _load_ids(second, query) == [6]


def test_duplicate_candidate_fields_are_rejected(tmp_path):
    raw = volume((1, {"name": "Probe", "type": "EEG"}))
    (path,) = _files(tmp_path, raw)
    with pytest.raises(ValueError):
        pyxdf.preview_select_streams(
            path, approved={1: True}, forbidden={}, fields=["name", "name"]
        )
