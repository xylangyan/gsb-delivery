"""Tests for the GSB1109 GRIB group-to-volume delivery planner.

Run from the repository root with the project virtualenv:

    .venv/bin/python -m pytest tests/test_grib_delivery.py -v
"""

from __future__ import annotations

import json
from pathlib import Path

import eccodes
import numpy as np
import pytest

from grib_delivery.constraints import check_volume
from grib_delivery.example import (
    DEFAULT_TEMPLATE,
    SCENARIOS,
    build_received_grib,
    run_scenario,
)
from grib_delivery.inventory import (
    load_registry,
    read_message_block,
    resolve_registry,
    scan_source,
)
from grib_delivery.model import IndivisibleGroupConflict
from grib_delivery.pipeline import run_delivery
from grib_delivery.planner import plan_partition
from grib_delivery.verify import verify_manifest_file, verify_volume

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _registry_for(received: Path, tag: str, directory: Path) -> Path:
    registry_path = directory / "groups.json"
    registry_path.write_text(
        json.dumps(
            {
                "batch_id": f"test-{tag}",
                "groups": [
                    {"id": "A", "source": received.name, "messages": [1, 2]},
                    {"id": "B", "source": received.name, "messages": [3, 4]},
                    {"id": "C", "source": received.name, "messages": [5]},
                    {"id": "D", "source": received.name, "messages": [6]},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return registry_path


@pytest.mark.parametrize("tag", ["12h", "6h", "6h_missing_c"])
def test_prescribed_scenarios_produce_minimum_volumes(tmp_path: Path, tag: str) -> None:
    outcome = run_scenario(tag, output_root=tmp_path)
    config = SCENARIOS[tag]

    assert outcome.ok, [a for a in outcome.assertions if not a["ok"]]
    assert outcome.result.plan.volume_count == config["expected_volumes"]
    assert outcome.result.plan.partition_group_ids() == config["expected_partition"]
    assert outcome.result.passed is True

    for volume in outcome.result.plan.volumes:
        assert (outcome.directory / volume_filename(volume)).exists()

    manifest = json.loads(outcome.result.manifest_path.read_text(encoding="utf-8"))
    assert manifest["planning"]["minimum_volume_count"] == config["expected_volumes"]
    assert manifest["verification"]["passed"] is True
    assert manifest["verification"]["coverage"]["ok"] is True


def test_twelve_hour_bcd_fills_full_rectangle_with_message_numbers(tmp_path: Path) -> None:
    outcome = run_scenario("12h", output_root=tmp_path)
    manifest = json.loads(outcome.result.manifest_path.read_text(encoding="utf-8"))
    volumes = {volume["file"]: volume for volume in manifest["volumes"]}

    a_volume = next(v for v in manifest["volumes"] if v["groups"] == ["A"])
    bcd_volume = next(v for v in manifest["volumes"] if v["groups"] == ["B", "C", "D"])

    a_map = {
        (entry["time_iso"], entry["step_label"]): entry["original_message_number"]
        for entry in a_volume["entries"]
    }
    assert a_map == {
        ("2026-01-01T00:00:00", "0h"): 1,
        ("2026-01-01T12:00:00", "0h"): 2,
    }

    bcd_map = {
        (entry["time_iso"], entry["step_label"]): entry["original_message_number"]
        for entry in bcd_volume["entries"]
    }
    assert bcd_map == {
        ("2026-01-01T00:00:00", "0h"): 6,   # D: second (t0,s0) original
        ("2026-01-01T00:00:00", "6h"): 5,   # C: (t0,s1)
        ("2026-01-01T12:00:00", "0h"): 3,   # B: (t1,s0)
        ("2026-01-01T12:00:00", "6h"): 4,   # B: (t1,s1)
    }
    assert bcd_volume["axes"]["valid_time_dims"] == ["time", "step"]
    assert len(volumes) == 2


def test_six_hour_collision_is_only_valid_time_conflict_for_bcd(tmp_path: Path) -> None:
    received = tmp_path / "received_6h.grib"
    build_received_grib(received, spacing_hours=6, all_missing_c=False)
    registry_path = _registry_for(received, "6h", tmp_path)
    batch = resolve_registry(load_registry(registry_path))
    plan = plan_partition(batch)

    assert plan.partition_group_ids() == [["A"], ["B"], ["C", "D"]]

    masks = {group_id: 1 << index for index, group_id in enumerate(plan.group_ids)}
    a_c_check = plan.subset_checks[masks["A"] | masks["C"]]
    assert "phantom_cell" in a_c_check.violation_kinds()
    assert any(
        cell == (1767247200, 21600) for cell in a_c_check.phantom_cells
    )  # missing (t1=06:00, s1=6h)

    bcd_check = plan.subset_checks[masks["B"] | masks["C"] | masks["D"]]
    assert bcd_check.violation_kinds() == ["valid_time_collision"]
    collision = bcd_check.violations[0].detail["collisions"][0]
    assert collision["valid_time"] == "2026-01-01T06:00:00"
    numbers = sorted(field["original_message_number"] for field in collision["fields"])
    assert numbers == [3, 5]  # B (t1,s0) and C (t0,s1)


def test_twelve_hour_ac_merge_has_only_the_phantom_t1s1_hole(tmp_path: Path) -> None:
    received = tmp_path / "received_12h.grib"
    build_received_grib(received, spacing_hours=12, all_missing_c=False)
    registry_path = _registry_for(received, "12h", tmp_path)
    batch = resolve_registry(load_registry(registry_path))
    plan = plan_partition(batch)

    masks = {group_id: 1 << index for index, group_id in enumerate(plan.group_ids)}
    ac_check = plan.subset_checks[masks["A"] | masks["C"]]
    assert ac_check.violation_kinds() == ["phantom_cell"]
    assert ac_check.phantom_cells == [(1767268800, 21600)]  # (t1=12:00, s1=6h)


def test_all_missing_c_keeps_original_number_and_reads_nan(tmp_path: Path) -> None:
    outcome = run_scenario("6h_missing_c", output_root=tmp_path)
    assert outcome.ok

    manifest = json.loads(outcome.result.manifest_path.read_text(encoding="utf-8"))
    cd_volume = next(v for v in manifest["volumes"] if v["groups"] == ["C", "D"])
    c_entry = next(e for e in cd_volume["entries"] if e["group_id"] == "C")
    assert c_entry["original_message_number"] == 5
    assert c_entry["all_missing"] is True
    assert c_entry["number_of_missing"] == c_entry["number_of_points"]

    cd_report = next(r for r in outcome.result.verification["volume_reports"]
                     if r["volume"].endswith(cd_volume["file"]))
    xarray_check = next(c for c in cd_report["checks"]
                        if c["name"] == "xarray_cfgrib_open_load_and_missing_fields")
    missing_evidence = xarray_check["detail"]["all_missing_fields_still_present_and_read_nan"]
    assert missing_evidence == [
        {"group_id": "C", "original_message_number": 5, "all_values_nan_as_read_by_cfgrib": True}
    ]


def test_indivisible_group_with_two_same_header_messages_aborts(tmp_path: Path) -> None:
    duplicate_source = tmp_path / "dup_group.grib"
    template_gid = eccodes.codes_grib_new_from_file(open(DEFAULT_TEMPLATE, "rb"))
    try:
        with open(duplicate_source, "wb") as out:
            for _ in range(2):
                gid = eccodes.codes_clone(template_gid)
                eccodes.codes_set(gid, "dataDate", 20260101)
                eccodes.codes_set(gid, "dataTime", 0)
                eccodes.codes_set(gid, "endStep", 0)
                eccodes.codes_set(gid, "stepUnits", 1)
                eccodes.codes_write(gid, out)
                eccodes.codes_release(gid)
    finally:
        eccodes.codes_release(template_gid)

    registry_path = tmp_path / "groups.json"
    registry_path.write_text(
        json.dumps({"batch_id": "dup", "groups": [
            {"id": "G", "source": duplicate_source.name, "messages": [1, 2]}
        ]}),
        encoding="utf-8",
    )

    with pytest.raises(IndivisibleGroupConflict) as exc_info:
        run_delivery(registry_path=registry_path, output_dir=tmp_path / "out")

    conflict = exc_info.value
    assert conflict.group_id == "G"
    duplicate_violation = next(v for v in conflict.violations if v.kind == "duplicate_coordinate")
    numbers = sorted(
        ref["original_message_number"] for ref in duplicate_violation.refs
    )
    assert numbers == [1, 2]

    assert not list((tmp_path / "out").glob("vol-*.grib")) if (tmp_path / "out").exists() else True


def test_verifier_detects_phantom_volume_built_from_a_plus_c(tmp_path: Path) -> None:
    received = tmp_path / "received_12h.grib"
    build_received_grib(received, spacing_hours=12, all_missing_c=False)
    infos = {info.number: info for info in scan_source(received)}

    phantom_path = tmp_path / "phantom_A_C.grib"
    with open(phantom_path, "wb") as out:
        for number in (1, 2, 5):  # A0, A1, C -> 3 of the 2x2 cells
            info = infos[number]
            out.write(read_message_block(info.source_path, info.offset, info.length))

    entries = []
    for number, group_id in ((1, "A"), (2, "A"), (5, "C")):
        info = infos[number]
        entries.append(
            {
                "group_id": group_id,
                "source": info.source_label,
                "source_file": info.source_name,
                "original_message_number": number,
                "sha256": info.sha256,
                "time_seconds": info.time_s,
                "step_seconds": info.step_s,
                "valid_seconds": info.valid_s,
                "all_missing": info.all_missing,
            }
        )

    report = verify_volume(phantom_path, entries)
    assert report["passed"] is False
    phantom_check = next(c for c in report["checks"] if c["name"] == "no_phantom_cartesian_slots")
    assert phantom_check["ok"] is False
    assert phantom_check["detail"]["phantom_cells"] == [
        {"time": "2026-01-01T12:00:00", "step_seconds": 21600}
    ]


def test_manifest_cli_verify_roundtrip(tmp_path: Path) -> None:
    outcome = run_scenario("12h", output_root=tmp_path)
    report = verify_manifest_file(outcome.result.manifest_path)
    assert report["passed"] is True
    assert report["coverage"]["ok"] is True


def test_check_volume_rejects_family_mix(tmp_path: Path) -> None:
    received = tmp_path / "received_12h.grib"
    build_received_grib(received, spacing_hours=12, all_missing_c=False)
    infos = scan_source(received)
    other_template = Path(__file__).resolve().parent / "sample-data" / "regular_ll_sfc.grib"
    other_infos = scan_source(other_template)
    check = check_volume([infos[0], other_infos[0]], check_family=True)
    assert "family_mismatch" in check.violation_kinds()


def volume_filename(volume) -> str:
    from grib_delivery.writer import volume_filename as _filename

    return _filename(volume)
