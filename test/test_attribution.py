"""Acceptance tests for GSB1109-PERSONAL-60129 trace attribution.

These tests encode the worked examples from the task statement and the
review protocol:

* 4 traces crossline 10,11,12,11 -> 甲 claims 0,3 ; 乙 claims 1,2.
* A fifth trace with crossline 12 -> 乙's last station picks the earliest
  set, i.e. trace 2 (trace 4 remains an admissible alternative).
* Restricting 甲's second station to traces before ordinal 2 ([0,1]) ->
  甲 takes 0,1 and 乙 is forced onto 3,4.
* Optional stations are maximised first; a blocked optional is reported.
* Mandatory contention / ordering failures name the stuck station with
  concrete evidence.
* Selected traces are re-read through the frozen Segpy physical-order API
  and the recorded offsets/sample ranges are verified.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from segpy.reader import create_reader

from trace_attribution import (parse_receipt_document, reconcile_manifest,
                               run_attribution, scan_volume, solve)
from trace_attribution.cli import main as cli_main
from trace_attribution.fixtures import (LONG_CROSSLINES, LONG_INLINE,
                                        LONG_SAMPLES_PER_TRACE, SMALL_INLINE,
                                        SMALL_SAMPLES_PER_TRACE,
                                        small_sample_value, write_segy_volume)
from trace_attribution.sheet import parse_condition_key

REPO_ROOT = Path(__file__).resolve().parents[1]
TASK_SHEETS = REPO_ROOT / "task" / "sheets"
TASK_DATA = REPO_ROOT / "task" / "data"


# ---------------------------------------------------------------------------
# Receipt builders matching the narrative scenarios
# ---------------------------------------------------------------------------

def joint_receipt(crossline_max_range: int = 3,
                  jia_s2_ranges=None,
                  yi_s2_optional: bool = False,
                  extra_yi_stations=None):
    jia_s2 = {
        "station_id": "jia-s2-xl11",
        "conditions": {"inline_number": SMALL_INLINE, "crossline_number": 11},
        "trace_ranges": [[0, jia_s2_ranges[1]] if jia_s2_ranges else [0, crossline_max_range]],
        "required": True,
    }
    if jia_s2_ranges is not None:
        jia_s2["trace_ranges"] = [list(jia_s2_ranges)]
    yi_s2 = {
        "station_id": "yi-s2-xl12",
        "conditions": {"inline_number": SMALL_INLINE, "crossline_number": 12},
        "trace_ranges": [[0, crossline_max_range]],
        "required": not yi_s2_optional,
    }
    yi_stations = [
        {"station_id": "yi-s1-xl11",
         "conditions": {"inline_number": SMALL_INLINE, "crossline_number": 11},
         "trace_ranges": [[0, crossline_max_range]], "required": True},
        yi_s2,
    ]
    if extra_yi_stations:
        yi_stations.extend(extra_yi_stations)
    return {
        "schema": "gsb-trace-attribution/receipt/v1",
        "voyages": [
            {"voyage_id": "jia", "voyage_name": "甲", "stations": [
                {"station_id": "jia-s1-xl10",
                 "conditions": {"inline_number": SMALL_INLINE, "crossline_number": 10},
                 "trace_ranges": [[0, crossline_max_range]], "required": True},
                jia_s2]},
            {"voyage_id": "yi", "voyage_name": "乙", "stations": yi_stations},
        ],
    }


def conflict_unique10_receipt():
    return {"voyages": [
        {"voyage_id": "jia", "stations": [
            {"station_id": "jia-s1-xl10",
             "conditions": {"crossline_number": 10}, "trace_ranges": [[0, 3]],
             "required": True},
            {"station_id": "jia-s2-xl11",
             "conditions": {"crossline_number": 11}, "trace_ranges": [[0, 3]],
             "required": True}]},
        {"voyage_id": "yi", "stations": [
            {"station_id": "yi-s1-xl10",
             "conditions": {"crossline_number": 10}, "trace_ranges": [[0, 3]],
             "required": True}]},
    ]}


def order_conflict_receipt():
    return {"voyages": [
        {"voyage_id": "jia", "stations": [
            {"station_id": "jia-s1-xl12-t4",
             "conditions": {"crossline_number": 12}, "trace_ranges": [[4, 4]],
             "required": True},
            {"station_id": "jia-s2-xl11-early",
             "conditions": {"crossline_number": 11}, "trace_ranges": [[0, 4]],
             "required": True}]},
    ]}


def long_receipt():
    return {"voyages": [
        {"voyage_id": "jia", "stations": [
            {"station_id": "j1", "conditions": {"crossline_number": 100},
             "trace_ranges": [[0, 29]], "required": True},
            {"station_id": "j2", "conditions": {"crossline_number": 101},
             "trace_ranges": [[30, 129]], "required": True},
            {"station_id": "j3", "conditions": {"crossline_number": 102},
             "trace_ranges": [[130, 229]], "required": False}]},
        {"voyage_id": "yi", "stations": [
            {"station_id": "y1", "conditions": {"crossline_number": 101},
             "trace_ranges": [[30, 129]], "required": True},
            {"station_id": "y2", "conditions": {"crossline_number": 102},
             "trace_ranges": [[130, 229]], "required": True},
            {"station_id": "y3", "conditions": {"crossline_number": 101},
             "trace_ranges": [[230, 299]], "required": False}]},
    ]}


def solve_dict(segy_path, document):
    receipt = parse_receipt_document(document)
    volume = scan_volume(segy_path, receipt=receipt)
    result = solve(receipt, volume)
    return receipt, volume, result


def assignments_by_station(receipt, result):
    return {station.station_id: result.choices.get(station.global_index)
            for station in receipt.stations_flat}


# ---------------------------------------------------------------------------
# Frozen Segpy physical-order reading of the fixtures
# ---------------------------------------------------------------------------

def test_fixture_is_readable_by_frozen_segpy_in_physical_order(tmp_path):
    path = write_segy_volume(tmp_path / "small4.segy", (10, 11, 12, 11),
                             SMALL_INLINE, SMALL_SAMPLES_PER_TRACE,
                             sample_value=small_sample_value)
    with path.open("rb") as fh:
        reader = create_reader(fh, cache_directory=None)
        assert reader.num_traces() == 4
        ordinals = list(reader.trace_indexes())
        assert ordinals == [0, 1, 2, 3]
        crosslines = [reader.trace_header(t).crossline_number for t in ordinals]
        assert crosslines == [10, 11, 12, 11]
        offsets = reader._trace_offset_catalog
        assert [offsets[t] for t in range(4)] == [3600, 3856, 4112, 4368]
        for t in range(4):
            samples = list(reader.trace_samples(t))
            assert samples == [small_sample_value(t, j)
                               for j in range(SMALL_SAMPLES_PER_TRACE)]


# ---------------------------------------------------------------------------
# Narrative acceptance cases
# ---------------------------------------------------------------------------

def test_joint4_canonical_split(tmp_path):
    path = write_segy_volume(tmp_path / "small4.segy", (10, 11, 12, 11),
                             SMALL_INLINE, sample_value=small_sample_value)
    receipt, _volume, result = solve_dict(path, joint_receipt(crossline_max_range=3))
    assert result.feasible
    by_station = assignments_by_station(receipt, result)
    assert by_station["jia-s1-xl10"] == 0
    assert by_station["jia-s2-xl11"] == 3
    assert by_station["yi-s1-xl11"] == 1
    assert by_station["yi-s2-xl12"] == 2
    assert sorted(result.choices.values()) == [0, 1, 2, 3]


def test_joint5_earliest_set_picks_trace_two(tmp_path):
    path = write_segy_volume(tmp_path / "small5.segy", (10, 11, 12, 11, 12),
                             SMALL_INLINE, sample_value=small_sample_value)
    receipt, volume, result = solve_dict(path, joint_receipt(crossline_max_range=4))
    assert result.feasible
    by_station = assignments_by_station(receipt, result)
    assert (by_station["jia-s1-xl10"], by_station["jia-s2-xl11"]) == (0, 3)
    assert (by_station["yi-s1-xl11"], by_station["yi-s2-xl12"]) == (1, 2)
    assert by_station["yi-s2-xl12"] != 4  # trace 4 stays the admissible alternative
    assert set(result.choices.values()) == {0, 1, 2, 3}
    assert 4 in [t.ordinal for t in volume.traces if t.ordinal not in result.choices]


def test_restricted_jia_second_station_forces_yi_34(tmp_path):
    path = write_segy_volume(tmp_path / "small5.segy", (10, 11, 12, 11, 12),
                             SMALL_INLINE, sample_value=small_sample_value)
    doc = joint_receipt(crossline_max_range=4, jia_s2_ranges=(0, 1))
    receipt, _volume, result = solve_dict(path, doc)
    assert result.feasible
    by_station = assignments_by_station(receipt, result)
    assert (by_station["jia-s1-xl10"], by_station["jia-s2-xl11"]) == (0, 1)
    assert (by_station["yi-s1-xl11"], by_station["yi-s2-xl12"]) == (3, 4)
    assert 2 not in result.choices.values()


def test_optional_station_is_maximised_and_takes_earliest(tmp_path):
    path = write_segy_volume(tmp_path / "small5.segy", (10, 11, 12, 11, 12),
                             SMALL_INLINE, sample_value=small_sample_value)
    doc = joint_receipt(crossline_max_range=4, yi_s2_optional=True)
    receipt, _volume, result = solve_dict(path, doc)
    assert result.feasible
    assert result.optional_total == 1
    assert result.optional_signed == 1
    by_station = assignments_by_station(receipt, result)
    assert by_station["yi-s2-xl12"] == 2


def test_blocked_optional_is_skipped_with_evidence(tmp_path):
    path = write_segy_volume(tmp_path / "small4.segy", (10, 11, 12, 11),
                             SMALL_INLINE, sample_value=small_sample_value)
    extra = [{
        "station_id": "yi-s3-xl12-optional",
        "conditions": {"crossline_number": 12},
        "trace_ranges": [[0, 3]],
        "required": False,
    }]
    receipt, _volume, result = solve_dict(
        path, joint_receipt(crossline_max_range=3, extra_yi_stations=extra))
    assert result.feasible
    assert result.optional_total == 1
    assert result.optional_signed == 0
    by_station = assignments_by_station(receipt, result)
    assert by_station["yi-s3-xl12-optional"] is None
    skipped_index = receipt.stations_flat[-1].global_index
    reason = result.skipped_reasons[skipped_index]
    assert reason["candidate_count"] == 1
    assert reason["candidates"][0]["trace_number"] == 2
    assert any(blocker["type"] == "contention"
               for blocker in reason["candidates"][0]["blockers"])


def test_conflict_names_stuck_station_and_contention_evidence(tmp_path):
    path = write_segy_volume(tmp_path / "small4.segy", (10, 11, 12, 11),
                             SMALL_INLINE, sample_value=small_sample_value)
    receipt, _volume, result = solve_dict(path, conflict_unique10_receipt())
    assert not result.feasible
    dead_end = result.dead_end
    assert dead_end is not None
    assert (dead_end.voyage_id, dead_end.station_id) == ("yi", "yi-s1-xl10")
    assert dead_end.candidate_count == 1
    candidate = dead_end.candidates[0]
    assert candidate["trace_number"] == 0
    assert candidate["blockers"][0]["type"] == "contention"
    assert candidate["blockers"][0]["claimed_by_station"] == "jia-s1-xl10"
    # Each voyage alone passes with earliest picks (the narrative premise).
    assert result.independent_early["jia"]["passes_alone"] is True
    assert result.independent_early["yi"]["passes_alone"] is True


def test_order_conflict_names_order_evidence(tmp_path):
    path = write_segy_volume(tmp_path / "small5.segy", (10, 11, 12, 11, 12),
                             SMALL_INLINE, sample_value=small_sample_value)
    receipt, _volume, result = solve_dict(path, order_conflict_receipt())
    assert not result.feasible
    dead_end = result.dead_end
    assert dead_end is not None
    assert dead_end.station_id == "jia-s2-xl11-early"
    blocker_types = {
        blocker["type"]
        for candidate in dead_end.candidates if candidate["blocked"]
        for blocker in candidate["blockers"]
    }
    assert "order" in blocker_types
    assert {c["trace_number"] for c in dead_end.candidates} == {1, 3}


def test_long_repeated_runs_with_compressed_ranges(tmp_path):
    path = write_segy_volume(tmp_path / "long.segy", LONG_CROSSLINES, LONG_INLINE,
                             samples_per_trace=LONG_SAMPLES_PER_TRACE,
                             sample_value=lambda t, j: t * LONG_SAMPLES_PER_TRACE + j + 1)
    receipt, volume, result = solve_dict(path, long_receipt())
    assert volume.num_traces == 300
    assert result.feasible
    assert result.optional_signed == 2
    by_station = assignments_by_station(receipt, result)
    assert [by_station[s] for s in ("j1", "j2", "j3")] == [0, 30, 130]
    assert [by_station[s] for s in ("y1", "y2", "y3")] == [31, 131, 230]
    domains = result.domains
    assert len(domains[receipt.stations_flat[0].global_index]) == 30
    assert len(domains[receipt.stations_flat[1].global_index]) == 100
    assert len(domains[receipt.stations_flat[5].global_index]) == 70
    # Every claim is a distinct physical trace and every voyage sequence rises.
    claimed = list(result.choices.values())
    assert len(claimed) == len(set(claimed))
    for voyage in receipt.voyages:
        sequence = [result.choices[st.global_index] for st in voyage.stations
                    if st.global_index in result.choices]
        assert all(left < right for left, right in zip(sequence, sequence[1:]))


# ---------------------------------------------------------------------------
# Sheet semantics: omitted conditions, value lists, byte-slice keys
# ---------------------------------------------------------------------------

def test_omitted_conditions_and_any_of_values(tmp_path):
    path = write_segy_volume(tmp_path / "dup.segy", (7, 8, 7), 9001, samples_per_trace=4)
    document = {"voyages": [
        {"voyage_id": "v", "stations": [
            {"station_id": "first-no-conditions", "conditions": {},
             "trace_ranges": [[0, 2]], "required": True},
            {"station_id": "second-any-of",
             "conditions": {"crossline_number": [7, 8]},
             "trace_ranges": [[0, 2]], "required": True},
        ]}]}
    receipt, _volume, result = solve_dict(path, document)
    by_station = assignments_by_station(receipt, result)
    assert by_station["first-no-conditions"] == 0
    # Trace 0 is taken; the second station's earliest remaining candidate is 1.
    assert by_station["second-any-of"] == 1


def test_byte_slice_condition_key_matches_standard_inline_bytes(tmp_path):
    path = write_segy_volume(tmp_path / "byte.segy", (10, 11), SMALL_INLINE,
                             samples_per_trace=4)
    key = parse_condition_key("bytes[188:192]")
    volume = scan_volume(path, extra_keys=[key])
    assert all(trace.key_values["bytes[188:192]"] == SMALL_INLINE
               for trace in volume.traces)
    with pytest.raises(Exception):
        parse_condition_key("bytes[0:3]")  # width 3 is not a supported integer width
    with pytest.raises(Exception):
        parse_condition_key("not_a_header_key")


# ---------------------------------------------------------------------------
# Manifest + reconciliation protocol
# ---------------------------------------------------------------------------

def test_manifest_references_and_segpy_reconciliation(tmp_path):
    path = write_segy_volume(tmp_path / "small4.segy", (10, 11, 12, 11),
                             SMALL_INLINE, sample_value=small_sample_value)
    receipt = parse_receipt_document(joint_receipt(crossline_max_range=3))
    manifest = run_attribution(path, receipt)
    assert manifest["status"] == "complete"
    assert manifest["trace_claim_check"]["one_physical_trace_claimed_once"] is True

    by_station = {row["station_id"]: row for row in manifest["stations"]}
    assert by_station["jia-s2-xl11"]["trace_number"] == 3
    assert by_station["jia-s2-xl11"]["trace_header_offset"] == 4368
    sample = by_station["jia-s2-xl11"]["sample_range"]
    assert sample["sample_byte_offset_start"] == 4368 + 240
    assert sample["sample_byte_offset_end"] == 4368 + 240 + 8 * 2

    report = reconcile_manifest(path, manifest)
    assert report["all_checks_passed"] is True
    assert report["selected_trace_numbers"] == [0, 1, 2, 3]
    for trace_report in report["traces"]:
        assert trace_report["passed"] is True
        raw = path.read_bytes()
        start = trace_report["sample_range"][0]
        end = trace_report["sample_range"][1]
        assert trace_report["sample_bytes_sha256"] == hashlib.sha256(
            raw[start:end]).hexdigest()


def test_cli_attribute_writes_json_csv_and_reconciliation(tmp_path):
    segy = write_segy_volume(tmp_path / "small4.segy", (10, 11, 12, 11),
                             SMALL_INLINE, sample_value=small_sample_value)
    sheet = tmp_path / "sheet.json"
    document = joint_receipt(crossline_max_range=3)
    document["volume"] = str(segy)
    sheet.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    manifest_out = tmp_path / "out" / "m.json"
    csv_out = tmp_path / "out" / "m.csv"
    rc = cli_main(["attribute", "--sheet", str(sheet),
                   "--out", str(manifest_out), "--csv", str(csv_out),
                   "--reconcile"])
    assert rc == 0
    assert manifest_out.exists() and csv_out.exists()
    manifest = json.loads(manifest_out.read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["reconciliation"]["all_checks_passed"] is True
    assert (tmp_path / "out" / "m.reconciliation.json").exists()
    csv_text = csv_out.read_text(encoding="utf-8")
    assert "jia-s2-xl11" in csv_text and ",3,4368," in csv_text.replace(" ", "")


def test_cli_conflict_returns_blocked_exit_code(tmp_path):
    sheet = TASK_SHEETS / "sheet_conflict_unique10.json"
    segy = TASK_DATA / "small4.segy"
    if not sheet.exists() or not segy.exists():
        pytest.skip("committed task fixtures not present")
    out = tmp_path / "conflict.json"
    rc = cli_main(["attribute", "--segy", str(segy), "--sheet", str(sheet),
                   "--out", str(out), "--no-csv"])
    assert rc == 3
    manifest = json.loads(out.read_text(encoding="utf-8"))
    assert manifest["status"] == "infeasible"
    assert manifest["diagnostics"]["dead_end"]["stuck_station_id"] == "yi-s1-xl10"


# ---------------------------------------------------------------------------
# Shipped task scenarios (the files delivered with the workspace)
# ---------------------------------------------------------------------------

COMMITTED_EXPECTATIONS = {
    "sheet_joint4.json": {"jia": [0, 3], "yi": [1, 2]},
    "sheet_joint5.json": {"jia": [0, 3], "yi": [1, 2]},
    "sheet_restricted5.json": {"jia": [0, 1], "yi": [3, 4]},
    "sheet_optional5.json": {"jia": [0, 3], "yi": [1, 2]},
    "sheet_long.json": {"jia": [0, 30, 130], "yi": [31, 131, 230]},
}


@pytest.mark.parametrize("sheet_name,expected",
                         list(COMMITTED_EXPECTATIONS.items()))
def test_committed_scenario_sheets(sheet_name, expected):
    sheet_path = TASK_SHEETS / sheet_name
    if not sheet_path.exists():
        pytest.skip("task sheet missing: {}".format(sheet_name))
    receipt = parse_receipt_document(json.loads(sheet_path.read_text("utf-8")))
    segy_path = (sheet_path.parent / receipt.volume_hint).resolve()
    if not segy_path.exists():
        pytest.skip("task volume missing: {}".format(segy_path))
    volume = scan_volume(segy_path, receipt=receipt)
    result = solve(receipt, volume)
    assert result.feasible
    for voyage_id, expected_sequence in expected.items():
        voyage = next(v for v in receipt.voyages if v.voyage_id == voyage_id)
        got = [result.choices[st.global_index] for st in voyage.stations
               if st.global_index in result.choices]
        assert got == expected_sequence


@pytest.mark.parametrize("sheet_name", [
    "sheet_conflict_unique10.json",
    "sheet_order_conflict5.json",
    "sheet_optional_blocked4.json",
])
def test_committed_diagnostic_scenarios(sheet_name):
    sheet_path = TASK_SHEETS / sheet_name
    if not sheet_path.exists():
        pytest.skip("task sheet missing: {}".format(sheet_name))
    receipt = parse_receipt_document(json.loads(sheet_path.read_text("utf-8")))
    segy_path = (sheet_path.parent / receipt.volume_hint).resolve()
    volume = scan_volume(segy_path, receipt=receipt)
    result = solve(receipt, volume)
    if sheet_name == "sheet_optional_blocked4.json":
        assert result.feasible
        assert result.optional_signed == 0
        assert len(result.skipped_optional) == 1
    else:
        assert not result.feasible
        assert result.dead_end is not None
        assert result.dead_end.candidate_count >= 1
