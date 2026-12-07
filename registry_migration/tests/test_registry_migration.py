"""Tests for the dual-reader registry migration tool.

The acceptance scenario from the task statement (A / B / C on
``file:/daily/a`` vs ``file:///daily/a``) is exercised end to end together
with conflict handling, the withdrawal revision, cross-mode sharing,
native SQLite reopening, segment-cache incremental revision and the long
repeated-wording day sheet.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

import registry_migration.engine as engine_module
from registry_migration.archive import parse_archive
from registry_migration.cli import main
from registry_migration.engine import (
    apply_revision,
    build_classified_for_version,
    run_build,
)
from registry_migration.model import ReaderMode, Registration, Segment, VersionState
from registry_migration.reading import equality_signature, group_records, read_url
from registry_migration.report import format_reg_range
from registry_migration.store import IndexStore

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
SMALL_JSONL = DATA / "small_sheet.jsonl"
SMALL_TSV = DATA / "small_sheet.tsv"
WITHDRAW_A = DATA / "revision_withdraw_a.json"
LONG_SHEET = DATA / "long_day_sheet.jsonl"


# ---------------------------------------------------------------------------
# Pure reading semantics (the exact A/B/C acceptance contract)
# ---------------------------------------------------------------------------


def test_whatwg_merges_single_and_triple_slash_file_wording() -> None:
    a = read_url("file:/daily/a", ReaderMode.WHATWG)
    b = read_url("file:///daily/a", ReaderMode.WHATWG)
    assert str(a) == str(b) == "file:///daily/a"
    assert a == b
    assert hash(a) == hash(b)
    assert equality_signature(a) == equality_signature(b)


def test_rfc_keeps_single_and_triple_slash_as_distinct_keys() -> None:
    a = read_url("file:/daily/a", ReaderMode.RFC)
    b = read_url("file:///daily/a", ReaderMode.RFC)
    assert str(a) == "file:/daily/a"
    assert str(b) == "file:///daily/a"
    assert a != b
    assert hash(a) != hash(b)
    assert equality_signature(a) != equality_signature(b)


def test_group_records_small_sheet_v1() -> None:
    records = [
        Registration("A", "file:/daily/a", "DOC-0001", ordinal=1),
        Registration("B", "file:///daily/a", "DOC-0002", ordinal=2),
        Registration("C", "file:///daily/a", "DOC-0002", ordinal=3),
    ]
    whatwg_groups = group_records(records, ReaderMode.WHATWG)
    assert len(whatwg_groups) == 1
    assert [m.reg_id for m in whatwg_groups[0].members] == ["A", "B", "C"]

    rfc_groups = group_records(records, ReaderMode.RFC)
    assert len(rfc_groups) == 2
    by_text = {
        group.view.key_text: [m.reg_id for m in group.members] for group in rfc_groups
    }
    assert by_text == {"file:/daily/a": ["A"], "file:///daily/a": ["B", "C"]}


# ---------------------------------------------------------------------------
# End-to-end build on the shipped A/B/C sheet + withdrawal revision
# ---------------------------------------------------------------------------


@pytest.fixture
def built_out(tmp_path: Path) -> Path:
    outcome = run_build(SMALL_JSONL, [WITHDRAW_A], tmp_path / "deliverables")
    return outcome.outdir


def _open(outdir: Path, mode: ReaderMode) -> IndexStore:
    return IndexStore(outdir / f"{mode.value}_index.sqlite", mode, create=False)


def test_v1_whatwg_is_conflict_with_all_original_numbers(built_out: Path) -> None:
    store = _open(built_out, ReaderMode.WHATWG)
    try:
        groups = store.load_groups("v1")
        assert len(groups) == 1
        group = groups[0]
        assert group["key_text"] == "file:///daily/a"
        assert group["status"] == "conflict"
        assert group["file_no"] is None
        assert group["member_reg_ids"] == ["A", "B", "C"]
        assert group["distinct_file_nos"] == ["DOC-0001", "DOC-0002"]
        conflicts = store.load_conflicts("v1")
        assert len(conflicts) == 1
        conflict = conflicts[0]
        assert conflict["conflict_reg_ids"] == ["A", "B", "C"]
        assert [side["file_no"] for side in conflict["sides"]] == [
            "DOC-0001",
            "DOC-0002",
        ]
        assert conflict["sides"][0]["reg_ids"] == ["A"]
        assert conflict["sides"][1]["reg_ids"] == ["B", "C"]
    finally:
        store.close()


def test_v1_rfc_publishes_two_clean_entries_bc_merged(built_out: Path) -> None:
    store = _open(built_out, ReaderMode.RFC)
    try:
        groups = store.load_groups("v1")
        assert len(groups) == 2
        by_text = {group["key_text"]: group for group in groups}
        a_key = by_text["file:/daily/a"]
        assert a_key["status"] == "clean"
        assert a_key["file_no"] == "DOC-0001"
        assert a_key["member_reg_ids"] == ["A"]
        bc_key = by_text["file:///daily/a"]
        assert bc_key["status"] == "clean"
        assert bc_key["file_no"] == "DOC-0002"
        assert bc_key["member_reg_ids"] == ["B", "C"]
        assert store.load_conflicts("v1") == []
    finally:
        store.close()


def test_v2_after_withdrawing_a_only_delivers_bc(built_out: Path) -> None:
    for mode in (ReaderMode.WHATWG, ReaderMode.RFC):
        store = _open(built_out, mode)
        try:
            groups = store.load_groups("v2")
            assert len(groups) == 1
            group = groups[0]
            assert group["key_text"] == "file:///daily/a"
            assert group["status"] == "clean"
            assert group["file_no"] == "DOC-0002"
            assert group["member_reg_ids"] == ["B", "C"]
            assert store.load_conflicts("v2") == []
            versions = {row["version_id"]: row for row in store.list_versions()}
            assert versions["v1"]["active_count"] == 3
            assert versions["v2"]["active_count"] == 2
            assert versions["v2"]["parent_version_id"] == "v1"
            assert store.current_version_id() == "v2"
        finally:
            store.close()


def test_conflict_and_shared_reports_on_disk(built_out: Path) -> None:
    conflicts_doc = json.loads(
        (built_out / "conflict_originals.json").read_text(encoding="utf-8")
    )
    assert conflicts_doc["primary_conflict_original_reg_ids"] == ["A", "B", "C"]
    v1_whatwg = next(
        version
        for version in conflicts_doc["versions"]
        if version["version_id"] == "v1" and version["mode"] == "whatwg"
    )
    assert v1_whatwg["conflict_count"] == 1
    assert v1_whatwg["conflicts"][0]["conflict_reg_range"] == "A、B、C"
    v2_whatwg = next(
        version
        for version in conflicts_doc["versions"]
        if version["version_id"] == "v2" and version["mode"] == "whatwg"
    )
    assert v2_whatwg["conflict_count"] == 0

    shared = json.loads(
        (built_out / "cross_mode_shared.json").read_text(encoding="utf-8")
    )
    v1 = next(
        version for version in shared["versions"] if version["version_id"] == "v1"
    )
    edges = {
        (edge["whatwg_key_text"], edge["rfc_key_text"]): edge["shared_reg_ids"]
        for edge in v1["correspondence_edges"]
    }
    assert edges[("file:///daily/a", "file:/daily/a")] == ["A"]
    assert edges[("file:///daily/a", "file:///daily/a")] == ["B", "C"]
    mapping = {item["reg_id"]: item for item in v1["reg_mapping"]}
    assert mapping["A"]["grouping_changed"] is True
    assert mapping["B"]["grouping_changed"] is True
    v2 = next(
        version for version in shared["versions"] if version["version_id"] == "v2"
    )
    assert all(item["grouping_changed"] is False for item in v2["reg_mapping"])

    report_text = (built_out / "migration_report.md").read_text(encoding="utf-8")
    assert "冲突原号" in report_text and "file:/daily/a" in report_text
    assert (built_out / "key_ranges_whatwg.csv").exists()
    assert (built_out / "key_ranges_rfc.csv").exists()


def test_sqlite_indexes_are_native_reopenable_and_snapshots_exist(
    built_out: Path,
) -> None:
    for name in ("whatwg_index.sqlite", "rfc_index.sqlite"):
        connection = sqlite3.connect(built_out / name)
        try:
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert {
                "meta",
                "versions",
                "registrations",
                "keys",
                "key_members",
                "entries",
                "conflicts",
                "segment_cache",
            } <= tables
        finally:
            connection.close()
    for mode in ("whatwg", "rfc"):
        for version in ("v1", "v2"):
            snapshot = built_out / "snapshots" / f"{mode}_{version}.sqlite"
            assert snapshot.exists()
            connection = sqlite3.connect(snapshot)
            try:
                assert (
                    connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                )
                count = connection.execute(
                    "SELECT COUNT(*) FROM entries WHERE version_id = ?", (version,)
                ).fetchone()[0]
                assert count >= 1
            finally:
                connection.close()


def test_verify_cli_passes(built_out: Path, capsys: pytest.CaptureFixture[str]) -> None:
    result = main(["verify", "--outdir", str(built_out)])
    output = capsys.readouterr().out
    assert result == 0
    assert "VERIFY OK" in output


def test_query_key_and_shared_cli(
    built_out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        main(
            [
                "query-key",
                "--outdir",
                str(built_out),
                "--mode",
                "whatwg",
                "--key-text",
                "file:///daily/a",
                "--version",
                "v1",
            ]
        )
        == 0
    )
    queried = json.loads(capsys.readouterr().out)
    assert queried["group"]["status"] == "conflict"
    assert queried["conflicts"][0]["conflict_reg_ids"] == ["A", "B", "C"]

    assert main(["shared", "--outdir", str(built_out), "--version", "v1"]) == 0
    shared_output = json.loads(capsys.readouterr().out)
    assert len(shared_output["versions"]) == 1
    assert len(shared_output["versions"][0]["correspondence_edges"]) == 2


# ---------------------------------------------------------------------------
# Format / parsing robustness
# ---------------------------------------------------------------------------


def test_reg_range_formatting() -> None:
    assert format_reg_range(["A", "B", "C"]) == "A、B、C"
    assert format_reg_range([f"R-{i:06d}" for i in range(1, 7)]) == "R-000001..R-000006"
    assert (
        format_reg_range(["R-000001", "R-000002", "R-000009"])
        == "R-000001、R-000002、R-000009"
    )
    assert format_reg_range([]) == ""


def test_tsv_chinese_header_archive_parses_and_builds(tmp_path: Path) -> None:
    out = tmp_path / "tsv_out"
    outcome = run_build(SMALL_TSV, [], out)
    store = IndexStore(
        outcome.index_paths[ReaderMode.WHATWG], ReaderMode.WHATWG, create=False
    )
    try:
        groups = store.load_groups("v1")
        assert len(groups) == 1
        assert groups[0]["member_reg_ids"] == ["A", "B", "C"]
        assert store.load_conflicts("v1")[0]["conflict_reg_ids"] == ["A", "B", "C"]
    finally:
        store.close()
    rfc = IndexStore(outcome.index_paths[ReaderMode.RFC], ReaderMode.RFC, create=False)
    try:
        assert len(rfc.load_groups("v1")) == 2
    finally:
        rfc.close()


def test_ledger_text_with_segment_markers_and_positional_rows(tmp_path: Path) -> None:
    ledger = tmp_path / "day.txt"
    ledger.write_text(
        "日单 2026-12-08\n"
        "===== 段 S01 =====\n"
        "A\tfile:/daily/a\tDOC-0001\n"
        "B\tfile:///daily/a\tDOC-0002\n"
        "----- segment S02 -----\n"
        "C\tfile:///daily/b\tDOC-0003\n"
        "D\tfile:/daily/b\tDOC-0003\n"
        "",
        encoding="utf-8",
    )
    sheet = parse_archive(ledger)
    assert [r.reg_id for r in sheet.records] == ["A", "B", "C", "D"]
    assert {segment.segment_id for segment in sheet.segments} == {"S01", "S02"}
    by_segment = {r.reg_id: r.segment_id for r in sheet.records}
    assert by_segment["A"] == "S01" and by_segment["D"] == "S02"
    groups = group_records(sheet.records, ReaderMode.WHATWG)
    by_key = {
        group.view.key_text: [m.reg_id for m in group.members] for group in groups
    }
    assert by_key["file:///daily/a"] == ["A", "B"]
    assert by_key["file:///daily/b"] == ["C", "D"]


def test_single_space_positional_ledger(tmp_path: Path) -> None:
    ledger = tmp_path / "space.txt"
    ledger.write_text(
        "A file:/daily/a DOC-0001\n"
        "B file:///daily/a DOC-0002\n"
        "C file:///daily/a DOC-0002\n",
        encoding="utf-8",
    )
    sheet = parse_archive(ledger)
    assert [
        (record.reg_id, record.uri_text, record.file_no) for record in sheet.records
    ] == [
        ("A", "file:/daily/a", "DOC-0001"),
        ("B", "file:///daily/a", "DOC-0002"),
        ("C", "file:///daily/a", "DOC-0002"),
    ]
    whatwg = group_records(sheet.records, ReaderMode.WHATWG)
    assert len(whatwg) == 1
    assert [member.reg_id for member in whatwg[0].members] == ["A", "B", "C"]


def test_revision_replace_preserves_old_version(tmp_path: Path) -> None:
    archive = tmp_path / "base.jsonl"
    archive.write_text(
        "\n".join(
            [
                json.dumps(
                    {"reg_id": "R1", "uri_text": "file:/old/x", "file_no": "F-OLD"}
                ),
                json.dumps(
                    {"reg_id": "R2", "uri_text": "file:///old/x", "file_no": "F-OLD"}
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    revision = tmp_path / "rev.json"
    revision.write_text(
        json.dumps(
            {
                "version_id": "v2",
                "label": "替换 R1 字样与编号",
                "replace": [
                    {"reg_id": "R1", "uri_text": "file:///new/y", "file_no": "F-NEW"}
                ],
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    run_build(archive, [revision], out)
    whatwg = IndexStore(out / "whatwg_index.sqlite", ReaderMode.WHATWG, create=False)
    try:
        v1 = {r.reg_id: r for r in whatwg.load_registrations("v1")}
        assert v1["R1"].uri_text == "file:/old/x" and v1["R1"].file_no == "F-OLD"
        v2 = {r.reg_id: r for r in whatwg.load_registrations("v2")}
        assert v2["R1"].uri_text == "file:///new/y" and v2["R1"].file_no == "F-NEW"
        v2_groups = whatwg.load_groups("v2")
        key_texts = {g["key_text"] for g in v2_groups}
        assert "file:///new/y" in key_texts
        assert "file:///old/x" in key_texts
    finally:
        whatwg.close()
    snapshot_v1 = sqlite3.connect(out / "snapshots" / "whatwg_v1.sqlite")
    try:
        old_uri = snapshot_v1.execute(
            "SELECT uri_text FROM registrations WHERE version_id='v1' AND reg_id='R1'"
        ).fetchone()[0]
        assert old_uri == "file:/old/x"
    finally:
        snapshot_v1.close()


def test_revision_unknown_registration_is_rejected(tmp_path: Path) -> None:
    archive = tmp_path / "base.jsonl"
    archive.write_text(
        json.dumps({"reg_id": "A", "uri_text": "file:/a", "file_no": "F1"}) + "\n",
        encoding="utf-8",
    )
    revision = tmp_path / "rev.json"
    revision.write_text(
        json.dumps({"version_id": "v2", "delete": ["GHOST"]}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="unknown registration"):
        run_build(archive, [revision], tmp_path / "out")


# ---------------------------------------------------------------------------
# Incremental segment cache: one cancellation skips unrelated segments
# ---------------------------------------------------------------------------


def _multi_segment_records() -> tuple[list[Registration], list[Segment]]:
    records: list[Registration] = []
    segments: list[Segment] = []
    specs = [
        (
            "seg-a",
            [("A", "file:/daily/a", "DOC-1"), ("A2", "file:///daily/a", "DOC-2")],
        ),
        (
            "seg-b",
            [("B%02d" % i, "file:/daily/b", "DOC-B") for i in range(1, 11)]
            + [("Bx%02d" % i, "file:///daily/b", "DOC-B") for i in range(1, 11)],
        ),
        (
            "seg-c",
            [("C%02d" % i, "file:/daily/c", "DOC-C") for i in range(1, 11)]
            + [("Cx%02d" % i, "file:///daily/c", "DOC-C") for i in range(1, 11)],
        ),
    ]
    ordinal = 0
    for segment_id, rows in specs:
        segment = Segment(segment_id=segment_id, reg_ids=[])
        for reg_id, uri_text, file_no in rows:
            ordinal += 1
            records.append(
                Registration(
                    reg_id=reg_id,
                    uri_text=uri_text,
                    file_no=file_no,
                    segment_id=segment_id,
                    line_no=ordinal,
                    ordinal=ordinal,
                )
            )
            segment.reg_ids.append(reg_id)
        segments.append(segment)
    return records, segments


def test_segment_cache_recomputes_only_touched_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records, segments = _multi_segment_records()
    store = IndexStore(tmp_path / "w.sqlite", ReaderMode.WHATWG, create=True)
    state_v1 = VersionState("v1", "base", None, {r.reg_id: r for r in records})

    original_group_records = engine_module.group_records
    call_count = 0

    def counting_group_records(rows, mode):  # type: ignore[no-untyped-def]
        nonlocal call_count
        call_count += 1
        return original_group_records(rows, mode)

    monkeypatch.setattr(engine_module, "group_records", counting_group_records)

    build_classified_for_version(store, state_v1, segments, ReaderMode.WHATWG)
    assert call_count == len(segments)

    remaining = {
        reg_id: record for reg_id, record in state_v1.records.items() if reg_id != "A"
    }
    state_v2 = VersionState("v2", "withdraw A", "v1", remaining, frozenset({"A"}))
    call_count = 0
    classified = build_classified_for_version(
        store, state_v2, segments, ReaderMode.WHATWG
    )
    assert call_count == 1  # only seg-a changed; seg-b/seg-c served from cache

    key_by_text = {group.view.key_text: group for group in classified}
    a_key = key_by_text["file:///daily/a"]
    assert [m.reg_id for m in a_key.members] == ["A2"]
    assert a_key.status == "clean" and a_key.published_file_no == "DOC-2"
    assert key_by_text["file:///daily/b"].status == "clean"
    assert key_by_text["file:///daily/c"].status == "clean"
    store.close()


def test_apply_revision_integration_multi_segment(tmp_path: Path) -> None:
    records, _ = _multi_segment_records()
    archive = tmp_path / "multi.jsonl"
    archive.write_text(
        "\n".join(
            json.dumps(
                {
                    "reg_id": r.reg_id,
                    "uri_text": r.uri_text,
                    "file_no": r.file_no,
                    "segment_id": r.segment_id,
                }
            )
            for r in records
        )
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "idx"
    run_build(archive, [], out)
    revision = tmp_path / "cancel_a.json"
    revision.write_text(
        json.dumps({"version_id": "v2", "label": "撤 A", "delete": ["A"]}),
        encoding="utf-8",
    )
    result = apply_revision(out, revision)
    assert result["new_version"] == "v2" and result["deleted"] == ["A"]
    assert main(["verify", "--outdir", str(out)]) == 0
    store = IndexStore(out / "whatwg_index.sqlite", ReaderMode.WHATWG, create=False)
    try:
        v2_ids = {r.reg_id for r in store.load_registrations("v2")}
        assert "A" not in v2_ids and "A2" in v2_ids
        assert store.load_conflicts("v1")  # A vs A2 conflict existed in v1
        assert store.load_conflicts("v2") == []
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Long day sheet: repeated identical wording, one pass, every member kept
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not LONG_SHEET.exists(), reason="long day sheet fixture not generated"
)
def test_long_day_sheet_preserves_all_members_and_is_fast(tmp_path: Path) -> None:
    sheet_records = [
        Registration(
            reg_id=item["reg_id"],
            uri_text=item["uri_text"],
            file_no=item["file_no"],
            segment_id=item["segment_id"],
            ordinal=index,
        )
        for index, item in enumerate(
            (
                json.loads(line)
                for line in LONG_SHEET.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ),
            start=1,
        )
    ]
    assert len(sheet_records) == 7200
    assert len({r.segment_id for r in sheet_records}) == 120

    started = time.perf_counter()
    outcome = run_build(LONG_SHEET, [], tmp_path / "long_out")
    elapsed = time.perf_counter() - started
    assert elapsed < 60, f"long sheet build took {elapsed:.1f}s"

    for mode in (ReaderMode.WHATWG, ReaderMode.RFC):
        store = _open(outcome.outdir, mode)
        try:
            groups = store.load_groups("v1")
            assert sum(group["member_count"] for group in groups) == 7200
            if mode is ReaderMode.WHATWG:
                assert len(groups) == 60  # two wording forms merge per day family
                day000 = next(
                    g for g in groups if g["key_text"] == "file:///daily/day-000"
                )
                assert day000["member_count"] == 120
                assert day000["status"] == "conflict"  # injected anomaly
            else:
                assert len(groups) == 120  # forms stay distinct
                rfc_single = next(
                    g for g in groups if g["key_text"] == "file:/daily/day-000"
                )
                assert rfc_single["member_count"] == 60
                assert rfc_single["status"] == "conflict"
        finally:
            store.close()
    assert main(["verify", "--outdir", str(outcome.outdir)]) == 0


# ---------------------------------------------------------------------------
# Boundary guard: the reading path must not join paths or touch network/fs
# ---------------------------------------------------------------------------


def test_reading_module_uses_only_yarl_parsing() -> None:
    source = (ROOT / "registry_migration" / "reading.py").read_text(encoding="utf-8")
    for forbidden in (
        "urljoin(",
        "import urllib",
        "urllib.request",
        "import socket",
        "import requests",
        "import httpx",
        "open(",
        "Path(",
    ):
        assert forbidden not in source, f"reading.py must not use {forbidden}"
    compile(source, "reading.py", "exec")


# ---------------------------------------------------------------------------
# Identity rule: equal printed filename + query never overrides file number
# ---------------------------------------------------------------------------


def test_equal_printed_filename_and_query_with_different_file_no_is_conflict(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "same_print.jsonl"
    identical_wording = "file:///daily/report?row=7"
    archive.write_text(
        "\n".join(
            [
                json.dumps(
                    {"reg_id": "P1", "uri_text": identical_wording, "file_no": "DOC-X"}
                ),
                json.dumps(
                    {"reg_id": "P2", "uri_text": identical_wording, "file_no": "DOC-Y"}
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    run_build(archive, [], out)
    for mode in (ReaderMode.WHATWG, ReaderMode.RFC):
        store = IndexStore(out / f"{mode.value}_index.sqlite", mode, create=False)
        try:
            groups = store.load_groups("v1")
            assert len(groups) == 1
            assert groups[0]["key_text"] == identical_wording
            assert groups[0]["status"] == "conflict"
            assert groups[0]["file_no"] is None
            conflicts = store.load_conflicts("v1")
            assert conflicts[0]["conflict_reg_ids"] == ["P1", "P2"]
            assert conflicts[0]["distinct_file_nos"] == ["DOC-X", "DOC-Y"]
        finally:
            store.close()


# ---------------------------------------------------------------------------
# The shipped deliverables in the workspace must satisfy the A/B/C contract
# ---------------------------------------------------------------------------

SHIPPED = ROOT / "deliverables"


@pytest.mark.skipif(
    not (SHIPPED / "whatwg_index.sqlite").exists(),
    reason="shipped deliverables are not present in this checkout",
)
def test_shipped_deliverables_match_the_small_sheet_contract() -> None:
    whatwg = IndexStore(
        SHIPPED / "whatwg_index.sqlite", ReaderMode.WHATWG, create=False
    )
    rfc = IndexStore(SHIPPED / "rfc_index.sqlite", ReaderMode.RFC, create=False)
    try:
        w_v1 = whatwg.load_groups("v1")
        assert len(w_v1) == 1
        assert w_v1[0]["status"] == "conflict"
        assert w_v1[0]["member_reg_ids"] == ["A", "B", "C"]
        assert whatwg.load_conflicts("v1")[0]["conflict_reg_ids"] == ["A", "B", "C"]

        r_v1 = {group["key_text"]: group for group in rfc.load_groups("v1")}
        assert r_v1["file:/daily/a"]["member_reg_ids"] == ["A"]
        assert r_v1["file:/daily/a"]["file_no"] == "DOC-0001"
        assert r_v1["file:///daily/a"]["member_reg_ids"] == ["B", "C"]
        assert r_v1["file:///daily/a"]["file_no"] == "DOC-0002"

        w_v2 = whatwg.load_groups("v2")
        assert w_v2[0]["status"] == "clean"
        assert w_v2[0]["member_reg_ids"] == ["B", "C"]
        assert rfc.load_groups("v2")[0]["member_reg_ids"] == ["B", "C"]
    finally:
        whatwg.close()
        rfc.close()

    conflict_doc = json.loads(
        (SHIPPED / "conflict_originals.json").read_text(encoding="utf-8")
    )
    assert conflict_doc["primary_conflict_original_reg_ids"] == ["A", "B", "C"]
    shared_doc = json.loads(
        (SHIPPED / "cross_mode_shared.json").read_text(encoding="utf-8")
    )
    v1_shared = next(v for v in shared_doc["versions"] if v["version_id"] == "v1")
    assert {
        tuple(edge["shared_reg_ids"]) for edge in v1_shared["correspondence_edges"]
    } == {
        ("A",),
        ("B", "C"),
    }
    for snapshot in (
        "whatwg_v1.sqlite",
        "whatwg_v2.sqlite",
        "rfc_v1.sqlite",
        "rfc_v2.sqlite",
    ):
        assert (SHIPPED / "snapshots" / snapshot).exists()
