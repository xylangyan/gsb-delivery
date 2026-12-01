"""Tests for the observation-level patrol backfill service."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

import pyorc
from pyorc import BackfillService, BackfillQuery, Condition
from pyorc.backfill import (
    BRANCH_SAME_ELEMENT,
    BRANCH_TOP_LEVEL,
    COMBINE_AND,
    EVIDENCE_MISSING_FIELDS,
    STATE_MATCHED,
    STATE_UNEVALUABLE,
    VERDICT_EMPTY_OBSERVATIONS,
    VERDICT_HIT_TOP_LEVEL,
    VERDICT_MISSING_FIELD_EVIDENCE,
    VERDICT_NO_SAME_ELEMENT_MATCH,
)

from backfill_fixtures import (  # noqa: E402
    CURRENT_SCHEMA,
    write_orc,
    write_patrol_scenario,
    status_branch_query,
    strict_query,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SCRIPT = REPO_ROOT / "examples" / "backfill_patrol_example.py"


@pytest.fixture
def scenario(tmp_path: Path) -> dict[str, Path]:
    return write_patrol_scenario(tmp_path)


def _source(report, name: str):
    return next(source for source in report.sources if Path(source.file).name == name)


def test_scenario_has_at_least_two_stripes(scenario: dict[str, Path]) -> None:
    for path in scenario.values():
        with open(path, "rb") as file_object:
            reader = pyorc.Reader(file_object)
            assert reader.num_of_stripes >= 2


def test_strict_query_delivers_only_same_element_hit_with_position(
    scenario: dict[str, Path],
) -> None:
    report = BackfillService().query(list(scenario.values()), strict_query())

    assert len(report.hits) == 1
    hit = report.hits[0]
    assert Path(hit.file).name == "patrol_current.orc"
    assert hit.parent_id == 1002
    assert hit.parent_index == 1
    assert hit.parent_number == 2
    assert hit.stripe_index == 0
    assert hit.row_group == 0
    assert hit.branch == BRANCH_SAME_ELEMENT
    assert hit.observation_index == 0
    assert hit.observation_number == 1
    assert hit.observation == {"temp": 12, "qc": "pass"}
    assert hit.satisfied == ["temp>10", "qc=='pass'"]


def test_same_element_conjunction_does_not_cross_pair_observations(
    scenario: dict[str, Path],
) -> None:
    report = BackfillService().query([scenario["current"]], strict_query())
    current = _source(report, "patrol_current.orc")

    audit_1001 = next(audit for audit in current.parents if audit.parent_id == 1001)
    assert audit_1001.verdict == VERDICT_NO_SAME_ELEMENT_MATCH
    assert audit_1001.nested_state == "not_matched"
    assert [check.index for check in audit_1001.checks] == [0, 1]
    first, second = audit_1001.checks
    assert first.values == {"temp": 12, "qc": None}
    assert first.matched is False
    assert first.failed == ["qc=='pass'"]
    assert second.values == {"temp": 8, "qc": "pass"}
    assert second.matched is False
    assert second.failed == ["temp>10"]

    audit_1005 = next(audit for audit in current.parents if audit.parent_id == 1005)
    assert audit_1005.verdict == VERDICT_NO_SAME_ELEMENT_MATCH
    assert [check.matched for check in audit_1005.checks] == [False, False]


def test_empty_list_is_audited_as_no_observations(scenario: dict[str, Path]) -> None:
    report = BackfillService().query([scenario["current"]], strict_query())
    current = _source(report, "patrol_current.orc")

    audit_1003 = next(audit for audit in current.parents if audit.parent_id == 1003)
    assert audit_1003.verdict == VERDICT_EMPTY_OBSERVATIONS
    assert audit_1003.observation_count == 0
    assert audit_1003.checks == []
    assert audit_1003.hit_observation_indexes == []
    assert any("empty" in note for note in audit_1003.notes)
    assert current.summary[VERDICT_EMPTY_OBSERVATIONS] == 1


def test_legacy_missing_qc_is_missing_evidence_not_rejection(
    scenario: dict[str, Path],
) -> None:
    report = BackfillService().query([scenario["legacy"]], strict_query())
    legacy = _source(report, "patrol_legacy.orc")

    assert legacy.ok is True
    assert legacy.evidence_status == EVIDENCE_MISSING_FIELDS
    assert legacy.missing_fields == ["observations.qc"]
    assert "qc:string" not in legacy.schema_text
    assert "temp:int" in legacy.schema_text
    assert legacy.hits == []

    audits = {audit.parent_id: audit for audit in legacy.parents}
    assert set(audits) == {2001, 2002, 2003}
    audit_2002 = audits[2002]
    assert audit_2002.verdict == VERDICT_MISSING_FIELD_EVIDENCE
    assert audit_2002.nested_state == STATE_UNEVALUABLE
    assert audit_2002.checks == []
    assert audit_2002.observation_count == 2
    assert audit_2002.observation_snapshots == [{"temp": 12}, {"temp": 9}]
    assert any("treated as rejected" in note for note in audit_2002.notes)
    assert audits[2001].observation_snapshots == [{"temp": 12}, {"temp": 7}]
    assert audits[2003].observation_count == 0


def test_audit_text_distinguishes_empty_list_from_missing_field(
    scenario: dict[str, Path],
) -> None:
    report = BackfillService().query(list(scenario.values()), strict_query())
    text = report.audit_text()
    assert "verdict=empty_observations" in text
    assert "verdict=missing_field_evidence" in text
    assert "MISSING FIELD EVIDENCE" in text
    assert "not a rejection" in text


def test_top_level_branch_delivers_legacy_rows_despite_missing_qc(
    scenario: dict[str, Path],
) -> None:
    report = BackfillService().query(list(scenario.values()), status_branch_query())

    by_key = {(Path(hit.file).name, hit.parent_id): hit for hit in report.hits}
    assert set(by_key) == {
        ("patrol_current.orc", 1002),
        ("patrol_current.orc", 1004),
        ("patrol_legacy.orc", 2001),
        ("patrol_legacy.orc", 2003),
    }
    nested_hit = by_key[("patrol_current.orc", 1002)]
    assert nested_hit.branch == BRANCH_SAME_ELEMENT
    assert nested_hit.observation_index == 0
    for key in (
        ("patrol_current.orc", 1004),
        ("patrol_legacy.orc", 2001),
        ("patrol_legacy.orc", 2003),
    ):
        assert by_key[key].branch == BRANCH_TOP_LEVEL
        assert by_key[key].observation_index is None
        assert by_key[key].satisfied == ["status=='verified'"]

    legacy = _source(report, "patrol_legacy.orc")
    audit_2001 = next(audit for audit in legacy.parents if audit.parent_id == 2001)
    assert audit_2001.top_state == STATE_MATCHED
    assert audit_2001.nested_state == STATE_UNEVALUABLE
    assert audit_2001.verdict == VERDICT_HIT_TOP_LEVEL
    audit_2002 = next(audit for audit in legacy.parents if audit.parent_id == 2002)
    assert audit_2002.verdict == VERDICT_MISSING_FIELD_EVIDENCE

    current = _source(report, "patrol_current.orc")
    audit_1004 = next(audit for audit in current.parents if audit.parent_id == 1004)
    assert audit_1004.verdict == VERDICT_HIT_TOP_LEVEL
    assert audit_1004.nested_state == "not_matched"


def test_positions_are_per_file_parent_counting_positions(
    tmp_path: Path,
) -> None:
    first = write_orc(
        tmp_path / "a.orc",
        CURRENT_SCHEMA,
        [
            (1, "S", "open", "body", [(12, "pass")]),
            (2, "S", "open", "body", [(1, "pass")]),
        ],
        row_index_stride=10000,
    )
    second = write_orc(
        tmp_path / "b.orc",
        CURRENT_SCHEMA,
        [
            (9, "S", "verified", "body", [(20, "fail")]),
            (10, "S", "open", "body", [(15, "pass")]),
        ],
        row_index_stride=10000,
    )
    report = BackfillService().query([first, second], strict_query())
    assert len(report.hits) == 2
    by_file = {Path(hit.file).name: hit for hit in report.hits}
    assert by_file["a.orc"].parent_index == 0
    assert by_file["a.orc"].parent_number == 1
    assert by_file["a.orc"].observation_index == 0
    assert by_file["b.orc"].parent_index == 1
    assert by_file["b.orc"].parent_number == 2
    assert by_file["b.orc"].observation_index == 0


def test_row_group_statistics_pruning_is_sound_and_keeps_hit(tmp_path: Path) -> None:
    path = tmp_path / "groups.orc"
    rows = [
        # group 0 (parents 0-2): temp bounds 1..3 -> temp>10 impossible.
        (0, "open", "b", [(1, "pass")]),
        (1, "open", "b", [(2, "pass")]),
        (2, "open", "b", [(3, "pass")]),
        # group 1 (parents 3-5): temp bounds 4..6 -> pruned by temp stats.
        (3, "open", "b", [(4, "pass")]),
        (4, "open", "b", [(5, "pass")]),
        (5, "open", "b", [(6, "pass")]),
        # group 2 (parents 6-8): only this group has a same-element hit at row 7.
        (6, "open", "b", [(11, "fail")]),
        (7, "open", "b", [(12, "pass")]),
        (8, "open", "b", [(13, "fail")]),
        # group 3 (parents 9-11): temps high but every qc is fail -> qc stats prune.
        (9, "open", "b", [(14, "fail")]),
        (10, "open", "b", [(15, "fail")]),
        (11, "open", "b", [(16, "fail")]),
    ]
    write_orc(
        path,
        "struct<parent_id:int,status:string,body:string,"
        "observations:array<struct<temp:int,qc:string>>>",
        rows,
        batch_size=1024,
        stripe_size=10**9,
        row_index_stride=3,
    )
    with open(path, "rb") as file_object:
        reader = pyorc.Reader(file_object)
        assert reader.num_of_stripes == 1
        element_fields = reader.schema.fields["observations"].type.fields
        temp_id = element_fields["temp"].column_id
        qc_id = element_fields["qc"].column_id
        stripe = reader.read_stripe(0)
        assert len(stripe._statistics(temp_id)) == 4
        assert len(stripe._statistics(qc_id)) == 4

    report = BackfillService().query([path], strict_query())
    source = report.sources[0]
    pruning = source.pruning
    assert pruning is not None
    assert pruning.row_groups_total == 4
    assert pruning.groups_scanned == 1
    assert pruning.groups_skipped == 3
    assert pruning.parents_in_skipped_groups == 9
    decisions = {(scan.group_index, scan.decision) for scan in pruning.groups}
    assert decisions == {
        (0, "skip_stats"),
        (1, "skip_stats"),
        (2, "scan"),
        (3, "skip_stats"),
    }
    skip_reasons = " ".join(
        reason
        for scan in pruning.groups
        if scan.decision == "skip_stats"
        for reason in scan.reasons
    )
    assert "observations.temp" in skip_reasons
    assert "observations.qc" in skip_reasons
    assert pruning.projected_columns == ["parent_id", "observations"]
    assert all("body" not in column for column in pruning.projected_columns)

    assert len(report.hits) == 1
    hit = report.hits[0]
    assert hit.parent_id == 7
    assert hit.parent_index == 7
    assert hit.row_group == 2
    assert hit.observation_index == 0
    assert hit.observation == {"temp": 12, "qc": "pass"}


def test_projection_never_includes_wide_body_column(
    scenario: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory_calls: list[dict] = []
    real_reader = pyorc.Reader

    def recording_factory(file_object, **kwargs):  # type: ignore[no-untyped-def]
        factory_calls.append(kwargs)
        return real_reader(file_object, **kwargs)

    service = BackfillService(reader_factory=recording_factory)
    service.query([scenario["current"]], status_branch_query())

    projection_calls = [call for call in factory_calls if "column_names" in call]
    assert projection_calls, "expected a projected scan Reader"
    for call in projection_calls:
        names = call["column_names"]
        assert "body" not in names
        assert "observations" in names
        assert "status" in names
        assert "parent_id" in names


def test_file_like_bytesio_source_keeps_label_and_hit(
    scenario: dict[str, Path],
) -> None:
    data = scenario["current"].read_bytes()
    report = BackfillService().query(io.BytesIO(data), strict_query())
    assert len(report.hits) == 1
    assert report.hits[0].file == "<stream>"
    assert report.hits[0].parent_id == 1002


def test_missing_source_is_reported_not_raised(tmp_path: Path) -> None:
    good = write_orc(
        tmp_path / "good.orc",
        CURRENT_SCHEMA,
        [(1, "S", "open", "b", [(12, "pass")])],
        row_index_stride=10000,
    )
    missing = tmp_path / "absent.orc"
    report = BackfillService().query([missing, good], strict_query())
    assert len(report.sources) == 2
    bad, ok = report.sources
    assert bad.file == str(missing)
    assert bad.ok is False
    assert bad.errors and "FileNotFoundError" in bad.errors[0]
    assert ok.ok is True
    assert len(report.hits) == 1


def test_combine_and_requires_both_branches(tmp_path: Path) -> None:
    path = write_orc(
        tmp_path / "and.orc",
        CURRENT_SCHEMA,
        [
            (1, "S", "verified", "b", [(12, "pass")]),
            (2, "S", "open", "b", [(12, "pass")]),
            (3, "S", "verified", "b", [(1, "fail")]),
        ],
        row_index_stride=10000,
    )
    query = BackfillQuery(
        same_element=(pyorc.gt("temp", 10), pyorc.eq("qc", "pass")),
        top_level=(pyorc.eq("status", "verified"),),
        combine=COMBINE_AND,
    )
    report = BackfillService().query([path], query)
    assert len(report.hits) == 1
    assert report.hits[0].parent_id == 1
    assert report.hits[0].branch == BRANCH_SAME_ELEMENT


def test_query_and_condition_validation() -> None:
    with pytest.raises(ValueError):
        BackfillQuery()
    with pytest.raises(ValueError):
        BackfillQuery(same_element=(Condition("temp", "gt", 10),), combine="xor")
    with pytest.raises(ValueError):
        Condition("temp", "bogus", 10)
    with pytest.raises(ValueError):
        Condition("", "eq", 1)


def test_report_json_roundtrip_and_text(scenario: dict[str, Path]) -> None:
    report = BackfillService().query(list(scenario.values()), status_branch_query())
    payload = json.loads(report.to_json())
    assert payload["hit_count"] == 4
    assert payload["combine"] == "or"
    assert len(payload["sources"]) == 2
    legacy_payload = next(
        source
        for source in payload["sources"]
        if Path(source["file"]).name == "patrol_legacy.orc"
    )
    assert legacy_payload["missing_fields"] == ["observations.qc"]
    text = report.audit_text()
    assert "Backfill audit" in text
    assert "patrol_current.orc" in text


def test_example_script_end_to_end(tmp_path: Path) -> None:
    data_dir = tmp_path / "example_data"
    result = subprocess.run(
        [sys.executable, str(EXAMPLE_SCRIPT), "--data-dir", str(data_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXAMPLE OK" in result.stdout
    assert (data_dir / "patrol_current.orc").exists()
    assert (data_dir / "patrol_legacy.orc").exists()
    report_path = data_dir / "backfill_audit_report.json"
    assert report_path.exists()
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["strict_same_element"]["hit_count"] == 1
    assert payload["with_top_status_branch"]["hit_count"] == 4


def test_module_exports() -> None:
    for name in (
        "BackfillService",
        "BackfillQuery",
        "BackfillReport",
        "BackfillHit",
        "ParentAudit",
        "SourceReport",
        "Condition",
        "backfill",
        "gt",
        "eq",
        "BRANCH_SAME_ELEMENT",
        "EVIDENCE_MISSING_FIELDS",
    ):
        assert hasattr(pyorc, name), name
