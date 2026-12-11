# BSD 3-Clause License; see https://github.com/scikit-hep/uproot/blob/main/LICENSE

"""Acceptance tests for the GSB1109-PERSONAL-62514 event register (事件册).

All ROOT fixtures are generated locally with Uproot; the tests need no network.
They encode every quantitative rule from the task narrative:

* small roll A(4) -> missing B(3 cells) -> A(4): approval ``value > 1`` gives
  full-book cells 1, 3, 8, 10 bound to 甲/乙/丙/丁 with claim/local/cell
  coordinates and original basket/row provenance;
* the 丙-missing control reports cell 8 missing while cell 10 keeps 丁;
* different basket granularities yield identical logical results;
* width-mismatched main-tree segments are suspended in place and later
  segments do not backfill their positions;
* the routing roll picks 1->R0, 8->R1 (one shared basket) and, when R1 is
  unlicensed, falls back to the priority order L0, L2 (two baskets);
* only baskets containing adopted rows are read, each at most once; decoy
  baskets and unrelated books are never fetched;
* the ordinary ``tree.iterate`` path and JSON/CSV/text reports keep working.
"""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

import uproot
from uproot.eventbook import (
    MATCHED,
    MISSING_CALIBRATION,
    Approval,
    CalibrationRegistry,
    CalibrationSeed,
    CalibrationSourceSpec,
    CalRow,
    CellRecord,
    ClaimSpec,
    CompatibilityGraph,
    EventBook,
    iter_event_batches,
)
from uproot.eventbook_scenarios import (
    BASKET_PROFILES,
    ROUTE_PRIORITY,
    SMALL_CALIBRATIONS,
    _small_claims,
    build_route_roll,
    build_small_roll,
    generate_small_roll_files,
    write_missing_b_placeholder,
    write_route_calibration_books,
)
from uproot.eventbook_scenarios import (
    main as scenario_main,
)


def _assignment_map(result):
    return {item.cell: item for item in result.assignments}


def _reopen_basket_row(
    path: Path, tree: str, branch: str, basket: int, row_in_basket: int
):
    with uproot.open(path) as root_file:
        branch_obj = root_file[tree][branch]
        start, stop = branch_obj.basket_entry_start_stop(basket)
        array = branch_obj.array(
            library="np",
            entry_start=int(start),
            entry_stop=int(stop),
            array_cache=None,
        )
        return np.asarray(array)[row_in_basket]


def test_small_roll_exact_cells_claims_and_provenance(tmp_path):
    result = build_small_roll(tmp_path / "small", "per_row")

    assert result.accepted_cells == [1, 3, 8, 10]
    assert result.approval["kind"] == "gt"
    assert result.approval["threshold"] == 1.0

    claim_tuples = [
        (
            claim.seq,
            claim.label,
            claim.status,
            claim.original_count,
            claim.cell_start,
            claim.cell_stop,
        )
        for claim in result.claims
    ]
    assert claim_tuples == [
        (1, "A", "ok", 4, 0, 4),
        (2, "B", "missing_tree", 3, 4, 7),
        (3, "A", "ok", 4, 7, 11),
    ]

    placeholders = [cell for cell in result.cells if cell.kind == "placeholder"]
    assert [cell.cell for cell in placeholders] == [4, 5, 6]
    assert all(
        cell.claim_seq == 2 and cell.disposition == "missing_tree"
        for cell in placeholders
    )

    by_cell = _assignment_map(result)
    expected = {
        1: ("jia", "甲", 1, 1, 2.0, 0, 0, 0),
        3: ("yi", "乙", 1, 3, 3.0, 1, 0, 1),
        8: ("bing", "丙", 3, 1, 2.0, 2, 0, 2),
        10: ("ding", "丁", 3, 3, 3.0, 3, 0, 3),
    }
    for cell_number, (
        row_id,
        label,
        claim_seq,
        local_row,
        value,
        basket,
        row_in,
        global_row,
    ) in expected.items():
        item = by_cell[cell_number]
        assert item.status == MATCHED
        assert (item.row_id, item.cal_label) == (row_id, label)
        assert (item.claim_seq, item.local_row, item.value) == (
            claim_seq,
            local_row,
            value,
        )
        assert (item.basket, item.row_in_basket, item.global_row) == (
            basket,
            row_in,
            global_row,
        )
        assert item.book == "C"
        assert Path(item.file).name == "cal_small.root"

        fetched_id = _reopen_basket_row(
            Path(item.file), item.tree, "cal_id", basket, row_in
        )
        fetched_label = _reopen_basket_row(
            Path(item.file), item.tree, "label", basket, row_in
        )
        assert str(fetched_id) == row_id
        assert str(fetched_label) == label

    assert len(result.matched) == 4
    assert result.missing == []
    assert len(result.used_basket_keys) == 4


def test_bing_missing_control_only_cell_8_reports_missing(tmp_path):
    result = build_small_roll(tmp_path / "control", "per_row", missing_bing=True)

    assert result.accepted_cells == [1, 3, 8, 10]
    by_cell = _assignment_map(result)

    assert by_cell[8].status == MISSING_CALIBRATION
    assert by_cell[8].row_id == "bing"
    assert by_cell[8].detail is not None

    assert [
        cell for cell in result.accepted_cells if by_cell[cell].status == MATCHED
    ] == [1, 3, 10]
    assert by_cell[10].status == MATCHED
    assert (by_cell[10].row_id, by_cell[10].cal_label) == ("ding", "丁")
    assert by_cell[10].global_row == 2
    assert by_cell[10].basket == 2

    fetched = _reopen_basket_row(Path(by_cell[10].file), "cal", "cal_id", 2, 0)
    assert str(fetched) == "ding"

    json_blob = json.loads(
        result.write_json(tmp_path / "control.json").read_text(encoding="utf-8")
    )
    assert json_blob["summary"]["missing_calibrations"] == 1
    assert json_blob["summary"]["matched_calibrations"] == 3


@pytest.mark.parametrize("profile", BASKET_PROFILES)
def test_different_basket_sizes_give_same_logical_result(tmp_path, profile):
    results = {
        name: build_small_roll(tmp_path / name, name) for name in BASKET_PROFILES
    }
    reference = results["per_row"]

    def logical(result):
        return [
            (
                item.cell,
                item.claim_seq,
                item.local_row,
                item.value,
                item.row_id,
                item.cal_label,
                item.global_row,
            )
            for item in result.assignments
        ]

    for name, result in results.items():
        assert result.accepted_cells == reference.accepted_cells == [1, 3, 8, 10]
        assert logical(result) == logical(reference)
        for item in result.matched:
            fetched_id = _reopen_basket_row(
                Path(item.file), item.tree, "cal_id", item.basket, item.row_in_basket
            )
            assert str(fetched_id) == item.row_id


def test_duplicate_physical_file_is_claimed_twice_with_distinct_positions(tmp_path):
    files = generate_small_roll_files(tmp_path / "dup", "per_row")
    claims = _small_claims(files)
    claims[1].source = write_missing_b_placeholder(tmp_path / "b_placeholder.root")
    registry = CalibrationRegistry(
        [
            CalibrationSeed(row["row_id"], "C", index)
            for index, row in enumerate(SMALL_CALIBRATIONS)
        ]
    )
    result = EventBook(
        "duplicate",
        claims,
        Approval.greater_than(1),
        calibration_sources=[CalibrationSourceSpec("C", files.calibration, "cal")],
        registry=registry,
        graph=CompatibilityGraph(
            routing={1: ["jia"], 3: ["yi"], 8: ["bing"], 10: ["ding"]},
            priority=["jia", "yi", "bing", "ding"],
            max_issues=4,
        ),
    ).build()

    first_a = result.claims[0]
    second_a = result.claims[2]
    assert first_a.source == second_a.source == str(files.events_a)
    assert first_a.seq == 1 and second_a.seq == 3
    assert first_a.cell_start == 0 and first_a.cell_stop == 4
    assert second_a.cell_start == 7 and second_a.cell_stop == 11
    assert [
        cell.cell
        for cell in result.cells
        if cell.claim_seq == 1 and cell.local_row is not None
    ][:2] == [0, 1]
    assert [
        cell.cell
        for cell in result.cells
        if cell.claim_seq == 3 and cell.local_row is not None
    ][:2] == [7, 8]


def test_width_mismatch_segment_suspended_and_positions_kept(tmp_path):
    good_path = tmp_path / "good.root"
    bad_width_path = tmp_path / "bad_width.root"
    later_path = tmp_path / "later.root"

    with uproot.recreate(good_path) as output:
        output.mktree("events", {"value": np.asarray([2.0], dtype=np.float64)})
    with uproot.recreate(bad_width_path) as output:
        output.mktree(
            "events",
            {"value": np.asarray([[1.0, 1.0], [2.0, 2.0]], dtype=np.float64)},
        )
    with uproot.recreate(later_path) as output:
        output.mktree("events", {"value": np.asarray([3.0], dtype=np.float64)})

    claims = [
        ClaimSpec(label="G", source=good_path, tree="events", original_count=1),
        ClaimSpec(
            label="W",
            source=bad_width_path,
            tree="events",
            original_count=2,
            expected_width=1,
        ),
        ClaimSpec(label="C", source=later_path, tree="events", original_count=1),
    ]
    result = EventBook("width", claims, Approval.greater_than(1)).build()

    assert result.accepted_cells == [0, 3]
    assert [
        (claim.seq, claim.status, claim.cell_start, claim.cell_stop)
        for claim in result.claims
    ] == [
        (1, "ok", 0, 1),
        (2, "width_mismatch", 1, 3),
        (3, "ok", 3, 4),
    ]
    suspended = [cell for cell in result.cells if cell.claim_seq == 2]
    assert [cell.cell for cell in suspended] == [1, 2]
    assert all(
        cell.kind == "placeholder" and cell.disposition == "width_mismatch"
        for cell in suspended
    )
    assert all(cell.local_row is None for cell in suspended)
    later_cell = next(cell for cell in result.cells if cell.claim_seq == 3)
    assert later_cell.cell == 3 and later_cell.value == 3.0 and later_cell.is_accepted


def test_route_one_basket_plan_and_strict_read_set(tmp_path):
    files, result = build_route_roll(tmp_path / "shared", r1_permitted=True)
    by_cell = _assignment_map(result)

    assert result.accepted_cells == [1, 8]
    assert {cell: item.row_id for cell, item in by_cell.items()} == {1: "R0", 8: "R1"}
    assert (
        by_cell[1].basket == 0
        and by_cell[1].row_in_basket == 0
        and by_cell[1].global_row == 0
    )
    assert (
        by_cell[8].basket == 0
        and by_cell[8].row_in_basket == 1
        and by_cell[8].global_row == 1
    )
    assert result.used_basket_keys == [("R", str(files.cal_right), "cal", 0)]

    trace = result.trace
    assert trace is not None
    fetched = {
        (record.branch, record.basket): record
        for record in trace.fetch_records.values()
        if record.book == "R"
    }
    assert set(fetched) == {("cal_id", 0), ("label", 0), ("cal_value", 0)}
    assert all(record.fetch_count == 1 for record in fetched.values())

    with uproot.open(files.cal_right) as root_file:
        branch_ranges = {
            branch_name: trace.basket_byte_ranges(root_file["cal"][branch_name])
            for branch_name in ("cal_id", "label", "cal_value")
        }
    basket_zero_ranges = {ranges[0] for ranges in branch_ranges.values()}
    basket_one_ranges = {ranges[1] for ranges in branch_ranges.values()}
    recorded_ranges = [
        (start, stop) for book, start, stop in trace.chunk_reads if book == "R"
    ]
    assert len(recorded_ranges) == 3
    assert all(range_pair in basket_zero_ranges for range_pair in recorded_ranges)
    assert all(range_pair not in basket_one_ranges for range_pair in recorded_ranges)
    assert len(recorded_ranges) == len(set(recorded_ranges))

    assert [book for book, _start, _stop in trace.chunk_reads] == ["R", "R", "R"]
    json_blob = json.dumps(result.to_dict(), ensure_ascii=False)
    assert "cal_decoy.root" not in json_blob
    assert "cal_left.root" not in json_blob
    assert "L9" not in json_blob
    assert "R9" not in json_blob


def test_route_r1_without_license_uses_priority_left_baskets(tmp_path):
    files, result = build_route_roll(tmp_path / "no_r1", r1_permitted=False)
    by_cell = _assignment_map(result)

    assert result.accepted_cells == [1, 8]
    assert {cell: item.row_id for cell, item in by_cell.items()} == {1: "L0", 8: "L2"}
    assert result.used_basket_keys == [
        ("L", str(files.cal_left), "cal", 0),
        ("L", str(files.cal_left), "cal", 1),
    ]

    trace = result.trace
    assert trace is not None
    fetch_keys = {
        (record.book, record.branch, record.basket)
        for record in trace.fetch_records.values()
    }
    assert fetch_keys == {
        ("L", "cal_id", 0),
        ("L", "label", 0),
        ("L", "cal_value", 0),
        ("L", "cal_id", 1),
        ("L", "label", 1),
        ("L", "cal_value", 1),
    }
    assert all(record.fetch_count == 1 for record in trace.fetch_records.values())
    assert [book for book, _s, _e in trace.chunk_reads] == ["L"] * 6

    source_spec = CalibrationSourceSpec("R", files.cal_right, permitted_ids=["R0"])
    assert source_spec.is_permitted("R0") is True
    assert source_spec.is_permitted("R1") is False

    for cell_number, row_id in ((1, "L0"), (8, "L2")):
        item = by_cell[cell_number]
        fetched = _reopen_basket_row(
            Path(item.file), "cal", "cal_id", item.basket, item.row_in_basket
        )
        assert str(fetched) == row_id


def _cell(cell_number: int) -> CellRecord:
    return CellRecord(
        cell=cell_number,
        claim_seq=1,
        claim_label="E",
        local_row=cell_number,
        original_count=2,
        kind="event",
        disposition="accepted",
        value=2.0,
    )


def _cal_row(row_id: str, basket: int, *, permitted: bool = True) -> CalRow:
    return CalRow(
        row_id=row_id,
        book="B",
        file="cal.root",
        tree="cal",
        global_row=basket,
        basket=basket,
        row_in_basket=0,
        permitted=permitted,
    )


def test_optimizer_enforces_one_physical_row_one_match():
    book = EventBook(
        "unit",
        [],
        Approval.greater_than(1),
        graph=CompatibilityGraph(routing={}, priority=[], max_issues=2),
    )
    rows = {"X": _cal_row("X", 0), "Y": _cal_row("Y", 1)}
    routing = {1: ["X", "Y"], 2: ["X"]}
    plan = book._optimize([_cell(1), _cell(2)], routing, rows)
    assert plan == {1: "Y", 2: "X"}


def test_optimizer_prefers_shared_basket_then_priority():
    book = EventBook(
        "unit",
        [],
        Approval.greater_than(1),
        graph=CompatibilityGraph(routing={}, priority=["P", "Q"], max_issues=2),
    )
    rows = {
        "X": _cal_row("X", 0),
        "Y": _cal_row("Y", 0),
        "Z": _cal_row("Z", 1),
    }
    routing = {1: ["X", "Y"], 2: ["Y", "Z"]}
    plan = book._optimize([_cell(1), _cell(2)], routing, rows)
    assert plan == {1: "X", 2: "Y"}

    rows["Y"].permitted = False
    plan = book._optimize([_cell(1), _cell(2)], routing, rows)
    assert plan == {1: "X", 2: "Z"}


def test_legacy_iterate_path_and_catalog_match(tmp_path):
    files = generate_small_roll_files(tmp_path / "iter", "per_row")

    plain_batches = list(
        uproot.open(files.events_a)["events"].iterate(
            expressions=["value"], library="np", step_size=2
        )
    )
    plain_values = np.concatenate([batch["value"] for batch in plain_batches])
    assert plain_values.tolist() == [0.0, 2.0, 0.0, 3.0]

    helper_batches = list(
        iter_event_batches(
            uproot.open(files.events_a)["events"],
            value_branch="value",
            key_branch="cal_key",
            options_branch=None,
            step_size=2,
        )
    )
    helper_values = np.concatenate([batch["value"] for batch in helper_batches])
    assert helper_values.tolist() == [0.0, 2.0, 0.0, 3.0]
    assert helper_batches[0]["_entry_start"] == 0
    assert helper_batches[1]["_entry_start"] == 2

    claims = [replace(spec, read_mode="iterate") for spec in _small_claims(files)]
    registry = CalibrationRegistry(
        [
            CalibrationSeed(row["row_id"], "C", index)
            for index, row in enumerate(SMALL_CALIBRATIONS)
        ]
    )
    iterate_result = EventBook(
        "small-iterate",
        claims,
        Approval.greater_than(1),
        calibration_sources=[CalibrationSourceSpec("C", files.calibration, "cal")],
        registry=registry,
        graph=CompatibilityGraph(
            routing={1: ["jia"], 3: ["yi"], 8: ["bing"], 10: ["ding"]},
            priority=["jia", "yi", "bing", "ding"],
            max_issues=4,
        ),
    ).build()
    assert iterate_result.accepted_cells == [1, 3, 8, 10]
    assert [item.row_id for item in iterate_result.matched] == [
        "jia",
        "yi",
        "bing",
        "ding",
    ]

    book = EventBook(
        "catalog",
        [],
        Approval.greater_than(1),
        calibration_sources=[
            CalibrationSourceSpec("L", tmp_path / "route" / "cal_left.root", "cal"),
            CalibrationSourceSpec("R", tmp_path / "route" / "cal_right.root", "cal"),
        ],
    )
    route_files, _route_result = build_route_roll(tmp_path / "route")
    book.calibration_sources = [
        CalibrationSourceSpec("L", route_files.cal_left, "cal"),
        CalibrationSourceSpec("R", route_files.cal_right, "cal"),
    ]
    catalog = book.catalog_from_iterate()
    by_id = {row.row_id: row for row in catalog}
    assert [
        (row.row_id, row.basket, row.row_in_basket, row.global_row) for row in catalog
    ] == [
        ("L0", 0, 0, 0),
        ("L2", 1, 0, 1),
        ("L9", 2, 0, 2),
        ("R0", 0, 0, 0),
        ("R1", 0, 1, 1),
        ("R9", 1, 0, 2),
    ]
    assert by_id["R0"].cal_value == 3.3
    assert by_id["R1"].label == "R1"


def test_report_json_csv_and_cli_artifacts(tmp_path):
    out_dir = tmp_path / "reports"
    _files, result = build_route_roll(tmp_path / "route", r1_permitted=True)

    json_path = result.write_json(out_dir / "route.json")
    csv_path = result.write_csv(out_dir / "route.csv")
    text = result.report_text()

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["accepted_cells"] == [1, 8]
    assert payload["summary"]["used_baskets"] == 1
    assert "格 1: 领件#1 本地行 1 测值=2.0 -> R0(R0)" in text
    assert "格 8:" in text and "R1(R1)" in text

    with csv_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [
        (row["cell"], row["row_id"], row["status"], row["basket"]) for row in rows
    ] == [
        ("1", "R0", MATCHED, "0"),
        ("8", "R1", MATCHED, "0"),
    ]

    cli_out = tmp_path / "cli-out"
    exit_code = scenario_main(["--out", str(cli_out)])
    assert exit_code == 0
    manifest = json.loads((cli_out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["small_accepted_cells"] == [1, 3, 8, 10]
    assert manifest["route_plan"] == {"1": "R0", "8": "R1"}
    assert manifest["route_priority_plan"] == {"1": "L0", "8": "L2"}
    assert (cli_out / "small_register.csv").exists()
    assert (cli_out / "route_priority_register.txt").exists()


def test_approval_interval_boundaries():
    approval = Approval.between(1.5, 2.5)
    assert approval.accepts(1.5)
    assert approval.accepts(2.5)
    assert approval.accepts(2.0)
    assert not approval.accepts(1.4999)
    assert not approval.accepts(2.5001)
    assert not approval.accepts(None)
    assert not approval.accepts("not-a-number")

    strict = Approval.between(1.5, 2.5, inclusive=False)
    assert not strict.accepts(1.5)
    assert strict.accepts(2.0)


def test_unavailable_calibration_book_only_degrades_its_candidates(tmp_path):
    files = write_route_calibration_books(tmp_path / "route")
    claims = [
        ClaimSpec(label="E", source=files.events, tree="events", original_count=10)
    ]
    sources = [
        CalibrationSourceSpec("L", files.cal_left, "cal"),
        CalibrationSourceSpec(
            "R", tmp_path / "does_not_exist" / "cal_right.root", "cal"
        ),
    ]
    registry = CalibrationRegistry(
        [
            CalibrationSeed("L0", "L", 0),
            CalibrationSeed("L2", "L", 1),
            CalibrationSeed("R0", "R", 0),
            CalibrationSeed("R1", "R", 1),
        ]
    )
    result = EventBook(
        "missing-book",
        claims,
        Approval.between(1.5, 2.5),
        calibration_sources=sources,
        registry=registry,
        graph=CompatibilityGraph(
            routing={1: ["L0", "R0"], 8: ["L2", "R0", "R1"]},
            priority=list(ROUTE_PRIORITY),
            max_issues=2,
        ),
    ).build()

    assert result.accepted_cells == [1, 8]
    by_cell = _assignment_map(result)
    assert {cell: item.row_id for cell, item in by_cell.items()} == {1: "L0", 8: "L2"}
    assert all(item.status == MATCHED for item in result.assignments)
    assert any("calibration book 'R'" in note for note in result.notes)


def test_unlocatable_calibration_row_affects_only_its_cell(tmp_path):
    files = write_route_calibration_books(tmp_path / "route")
    claims = [
        ClaimSpec(label="E", source=files.events, tree="events", original_count=10)
    ]
    sources = [
        CalibrationSourceSpec("L", files.cal_left, "cal"),
        CalibrationSourceSpec("R", files.cal_right, "cal"),
    ]
    registry = CalibrationRegistry(
        [
            CalibrationSeed("L0", "L", 0),
            CalibrationSeed("L2", "L", 99),
            CalibrationSeed("R0", "R", 0),
            CalibrationSeed("R1", "R", 1),
        ]
    )
    result = EventBook(
        "bad-seed",
        claims,
        Approval.between(1.5, 2.5),
        calibration_sources=sources,
        registry=registry,
        graph=CompatibilityGraph(
            routing={1: ["L0", "R0"], 8: ["L2", "R0", "R1"]},
            priority=list(ROUTE_PRIORITY),
            max_issues=2,
        ),
    ).build()

    by_cell = _assignment_map(result)
    assert by_cell[1].status == MATCHED
    assert by_cell[1].row_id == "R0"
    assert by_cell[8].status == MATCHED
    assert by_cell[8].row_id == "R1"
    assert any("L2" in note and "could not be located" in note for note in result.notes)
    assert len(result.matched) == 2
    assert result.missing == []


def test_neighbor_rows_in_adopted_basket_are_read_but_not_counted(tmp_path):
    event_path = tmp_path / "one_event.root"
    cal_path = tmp_path / "one_basket_cal.root"

    with uproot.recreate(event_path) as output:
        output.mktree("events", {"value": np.asarray([2.0], dtype=np.float64)})

    with uproot.recreate(cal_path) as output:
        # All three calibration rows live in a single TBasket (one extend).
        output.mktree(
            "cal",
            {
                "cal_id": np.asarray(["A0", "A1", "NEIGHBOR"], dtype=str),
                "label": np.asarray(["甲", "乙", "邻"], dtype=str),
                "cal_value": np.asarray([1.0, 2.0, 3.0], dtype=np.float64),
            },
        )

    result = EventBook(
        "neighbor-basket",
        [ClaimSpec(label="E", source=event_path, tree="events", original_count=1)],
        Approval.between(1.5, 2.5),
        calibration_sources=[CalibrationSourceSpec("C", cal_path, "cal")],
        registry=CalibrationRegistry([CalibrationSeed("A0", "C", 0)]),
        graph=CompatibilityGraph(routing={0: ["A0"]}, priority=["A0"]),
    ).build()

    assert result.accepted_cells == [0]
    assert len(result.matched) == 1
    matched = result.matched[0]
    assert matched.row_id == "A0"
    assert matched.cal_label == "甲"
    assert (matched.basket, matched.row_in_basket, matched.global_row) == (0, 0, 0)

    with uproot.open(cal_path) as root_file:
        id_branch = root_file["cal"]["cal_id"]
        assert id_branch.num_baskets == 1
        basket_ids = np.asarray(
            id_branch.array(library="np", entry_start=0, entry_stop=3, array_cache=None)
        )
        assert basket_ids.tolist() == ["A0", "A1", "NEIGHBOR"]

    trace = result.trace
    assert trace is not None
    id_fetches = [
        record
        for record in trace.fetch_records.values()
        if record.book == "C" and record.branch == "cal_id"
    ]
    assert len(id_fetches) == 1
    assert id_fetches[0].fetch_count == 1
    id_range = id_fetches[0].requested_ranges[0]
    raw_c_ranges = [
        (start, stop) for book, start, stop in trace.chunk_reads if book == "C"
    ]
    assert raw_c_ranges.count(id_range) == 1
    assert len(raw_c_ranges) == len(set(raw_c_ranges))
    serialized = json.dumps(result.to_dict(), ensure_ascii=False)
    assert "NEIGHBOR" not in serialized
    assert all(item.row_id != "NEIGHBOR" for item in result.assignments)
