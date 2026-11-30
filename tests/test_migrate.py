import ujson

import fsspec
import pytest

from kerchunk.df import refs_to_dataframe
from kerchunk.migrate import inventory, load_migration_map, migrate_refs

# the two legacy objects hold identical content; only their approved
# migration positions differ
CONTENT = bytes(range(32))


@pytest.fixture
def legacy(tmp_path):
    """Three small binary files: two legacy objects, one consolidated object"""
    old_a = tmp_path / "old_a.bin"
    old_b = tmp_path / "old_b.bin"
    big = tmp_path / "big.bin"
    old_a.write_bytes(CONTENT)
    old_b.write_bytes(CONTENT)
    buf = bytearray(128)
    buf[0:16] = CONTENT[0:16]  # old_a[0:16)  lands at big@0
    buf[16:32] = CONTENT[16:32]  # old_a[16:32) lands at big@16 (adjacent: folds)
    buf[48:64] = CONTENT[0:16]  # old_b[0:16)  lands at big@48
    buf[96:112] = CONTENT[16:32]  # old_b[16:32) lands at big@96 (not adjacent)
    big.write_bytes(bytes(buf))
    return tmp_path


def make_rules(legacy):
    old_a = str(legacy / "old_a.bin")
    old_b = str(legacy / "old_b.bin")
    big = str(legacy / "big.bin")
    return [
        {
            "id": "am-1",
            "old_path": old_a,
            "old_start": 0,
            "old_end": 16,
            "new_path": big,
            "new_offset": 0,
            "mode": "direct",
        },
        {
            "id": "am-2",
            "old_path": old_a,
            "old_start": 16,
            "old_end": 32,
            "new_path": big,
            "new_offset": 16,
            "mode": "direct",
        },
        {
            "id": "am-3",
            "old_path": old_b,
            "old_start": 0,
            "old_end": 16,
            "new_path": big,
            "new_offset": 48,
            "mode": "direct",
        },
        {
            "id": "am-4",
            "old_path": old_b,
            "old_start": 16,
            "old_end": 32,
            "new_path": big,
            "new_offset": 96,
            "mode": "direct",
        },
        {
            "id": "am-5",
            "old_path": "legacy/retired.bin",
            "old_start": 0,
            "old_end": 8,
            "mode": "keep",
        },
    ]


def make_refs(legacy):
    old_a = str(legacy / "old_a.bin")
    old_b = str(legacy / "old_b.bin")
    refs = {
        # same content, contiguous new positions -> folds into one reference
        "x/0": [old_a, 0, 32],
        # same content, non-adjacent new positions -> cannot fold
        "y/0": [old_b, 0, 32],
        # already inlined in the directory -> never touched
        "meta/0": '{"a": 1}',
        # explicitly declared no-handover -> linked as-is
        "w/0": ["legacy/retired.bin", 0, 8],
        # path merely looks similar to a declared one -> not migrated
        "v/0": ["legacy/retired.bin.bak", 0, 8],
        # whole-file reference -> size unknown, read-only audit
        "whole/0": [old_a],
        ".zgroup": '{"zarr_format": 2}',
    }
    for var in ["x", "y", "meta", "w", "v", "whole"]:
        refs[f"{var}/.zarray"] = ujson.dumps(
            {"shape": [1], "chunks": [1], "filters": [], "compressor": None}
        )
    return refs


def test_inventory_actions(legacy):
    report = inventory(make_refs(legacy), make_rules(legacy))
    assert report["x/0"]["action"] == "converted"
    assert report["y/0"]["action"] == "unresolved"
    assert report["meta/0"]["action"] == "inline"
    assert report["w/0"]["action"] == "kept"
    assert report["v/0"]["action"] == "unresolved"
    assert report["whole/0"]["action"] == "unknown_size"


def test_folded_reference_is_single_segment(legacy):
    big = str(legacy / "big.bin")
    report = inventory(make_refs(legacy), make_rules(legacy))
    conclusion = report["x/0"]
    assert conclusion["replacement"] == [big, 0, 32]
    assert conclusion["folded_from"] == 2


def test_split_reports_minimal_unresolved_range(legacy):
    report = inventory(make_refs(legacy), make_rules(legacy))
    conclusion = report["y/0"]
    assert conclusion["action"] == "unresolved"
    # two equal runs: the first is directly issuable, only the second
    # (minimal) half of the original reference is reported
    assert conclusion["unresolved"] == [
        {
            "start": 16,
            "end": 32,
            "reason": "split",
            "detail": "lands in a different object or non-adjacent offset than the main run",
        }
    ]


def test_unmapped_lookalike_path(legacy):
    report = inventory(make_refs(legacy), make_rules(legacy))
    conclusion = report["v/0"]
    assert [u["reason"] for u in conclusion["unresolved"]] == ["unmapped"]
    assert conclusion["unresolved"][0]["start"] == 0
    assert conclusion["unresolved"][0]["end"] == 8


def test_converted_bytes_match_old_position(legacy):
    refs = make_refs(legacy)
    new_refs, report = migrate_refs(refs, make_rules(legacy))
    old_fs = fsspec.filesystem("reference", fo=refs)
    new_fs = fsspec.filesystem("reference", fo=new_refs)
    # only the foldable reference was rewritten
    assert report["x/0"]["action"] == "converted"
    assert report["y/0"]["action"] == "unresolved"
    # bytes read through the new single-segment reference equal the old ones
    assert new_fs.cat("x/0") == old_fs.cat("x/0") == CONTENT
    # untouched keys still resolve through the original locations
    assert new_fs.cat("y/0") == CONTENT


def test_input_refs_not_modified(legacy):
    refs = make_refs(legacy)
    snapshot = ujson.loads(ujson.dumps(refs))
    migrate_refs(refs, make_rules(legacy))
    assert refs == snapshot


def test_inline_and_kept_left_untouched(legacy):
    refs = make_refs(legacy)
    new_refs, _ = migrate_refs(refs, make_rules(legacy))
    assert new_refs["refs"]["meta/0"] == '{"a": 1}'
    assert new_refs["refs"]["w/0"] == ["legacy/retired.bin", 0, 8]


def test_conflicting_approvals_are_distinguished(legacy):
    old_a = str(legacy / "old_a.bin")
    big = str(legacy / "big.bin")
    rules = [
        {
            "id": "am-1",
            "old_path": old_a,
            "old_start": 0,
            "old_end": 16,
            "new_path": big,
            "new_offset": 0,
            "mode": "direct",
        },
        {
            "id": "am-1b",
            "old_path": old_a,
            "old_start": 0,
            "old_end": 16,
            "new_path": big,
            "new_offset": 64,
            "mode": "direct",
        },
    ]
    report = inventory({"z/0": [old_a, 0, 16]}, rules)
    conclusion = report["z/0"]
    assert conclusion["action"] == "unresolved"
    (problem,) = conclusion["unresolved"]
    assert problem["reason"] == "conflict"
    assert (problem["start"], problem["end"]) == (0, 16)
    # the reader can tell the two inconsistent approvals apart
    assert {d["id"] for d in problem["detail"]} == {"am-1", "am-1b"}
    assert {d["new_offset"] for d in problem["detail"]} == {0, 64}


def test_conflicting_modes_are_distinguished(legacy):
    old_a = str(legacy / "old_a.bin")
    big = str(legacy / "big.bin")
    rules = make_rules(legacy)[:1] + [
        {
            "id": "am-1c",
            "old_path": old_a,
            "old_start": 0,
            "old_end": 16,
            "new_path": big,
            "new_offset": 0,
            "mode": "materialize",
        }
    ]
    report = inventory({"z/0": [old_a, 0, 16]}, rules)
    (problem,) = report["z/0"]["unresolved"]
    assert problem["reason"] == "conflict"
    assert {d["mode"] for d in problem["detail"]} == {"direct", "materialize"}


def test_materialize_only_range(legacy):
    old_a = str(legacy / "old_a.bin")
    rules = make_rules(legacy)
    rules[1] = dict(rules[1], mode="materialize")
    report = inventory({"x/0": [old_a, 0, 32]}, rules)
    conclusion = report["x/0"]
    assert conclusion["action"] == "unresolved"
    assert conclusion["unresolved"] == [
        {"start": 16, "end": 32, "reason": "materialize", "detail": ["am-2"]}
    ]


def test_gap_between_mappings(legacy):
    old_a = str(legacy / "old_a.bin")
    rules = make_rules(legacy)
    rules[1] = dict(rules[1], old_start=20)  # hole at [16, 20)
    report = inventory({"x/0": [old_a, 0, 32]}, rules)
    conclusion = report["x/0"]
    assert conclusion["action"] == "unresolved"
    assert [
        (u["start"], u["end"], u["reason"]) for u in conclusion["unresolved"]
    ] == [(16, 20, "gap")]


def test_split_across_different_objects(legacy, tmp_path):
    old_a = str(legacy / "old_a.bin")
    other = tmp_path / "other.bin"
    other.write_bytes(bytes(64))
    rules = make_rules(legacy)
    rules[1] = dict(rules[1], new_path=str(other), new_offset=0)
    report = inventory({"x/0": [old_a, 0, 32]}, rules)
    conclusion = report["x/0"]
    assert conclusion["action"] == "unresolved"
    assert [
        (u["start"], u["end"], u["reason"]) for u in conclusion["unresolved"]
    ] == [(16, 32, "split")]


def test_load_migration_map_from_json(legacy, tmp_path):
    path = tmp_path / "map.json"
    path.write_text(ujson.dumps({"mappings": make_rules(legacy)}))
    rules = load_migration_map(str(path))
    assert len(rules) == 5
    assert rules[0].old_end == 16
    report = inventory(make_refs(legacy), rules)
    assert report["x/0"]["action"] == "converted"


def _parquet_refs(refs, root):
    refs_to_dataframe(refs, str(root))
    mapper = fsspec.implementations.reference.LazyReferenceMapper(
        str(root), fsspec.filesystem("file")
    )
    return {k: mapper[k] for k in mapper}


def test_inventory_handles_parquet_scalar_types(legacy):
    # values read back from the parquet route carry numpy scalars and
    # bytes; conclusions must be identical to the plain JSON ones
    import numpy as np

    refs = make_refs(legacy)
    rules = make_rules(legacy)
    expected = inventory(refs, rules)

    np_refs = {}
    for k, v in refs.items():
        if isinstance(v, list):
            np_refs[k] = [v[0]] + [np.int64(x) for x in v[1:]]
        else:
            np_refs[k] = v.encode()
    np_report = inventory(np_refs, rules)
    for key in expected:
        assert np_report[key]["action"] == expected[key]["action"]
        assert np_report[key].get("unresolved") == expected[key].get("unresolved")
        assert [str(x) for x in np_report[key].get("replacement", [])] == [
            str(x) for x in expected[key].get("replacement", [])
        ]


def test_json_and_parquet_inventory_agree(legacy, tmp_path):
    pytest.importorskip("fastparquet")
    refs = make_refs(legacy)
    rules = make_rules(legacy)

    json_path = tmp_path / "refs.json"
    json_path.write_text(ujson.dumps({"version": 1, "refs": refs}))
    with fsspec.open(str(json_path), "rt") as f:
        json_refs = ujson.load(f)
    json_report = inventory(json_refs, rules)

    pq_refs = _parquet_refs(refs, tmp_path / "refs.parq")
    pq_report = inventory(pq_refs, rules)

    assert set(pq_report) == set(json_report)
    for key in json_report:
        assert pq_report[key]["action"] == json_report[key]["action"]
        assert pq_report[key].get("unresolved") == json_report[key].get("unresolved")
        assert pq_report[key].get("replacement") == json_report[key].get("replacement")
