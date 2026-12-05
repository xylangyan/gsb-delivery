"""Tests for the shared level-dictionary mapping solver and RDS plumbing."""

from __future__ import annotations

import hashlib
import json

import pytest
import rdata

from factor_mapping import (
    Candidate,
    ColumnSpec,
    LevelApproval,
    MappingUnsatisfiableError,
    read_factor_column,
    reconcile,
    solve_mapping,
)
from factor_mapping import scenarios
from factor_mapping.factory import write_factor_rds
from factor_mapping.rds_reader import read_columns
from factor_mapping.runner import (
    OUT_DIR,
    hash_file,
    main,
    verify_manifest,
)
from factor_mapping.scenarios import (
    ALIAS_FEE,
    CHEAP_L2_FEE,
    COL1,
    COL2,
    COL3,
    COL4,
    base_approvals,
    blocking_col3_approvals,
    build_fixtures,
    open_col3_approvals,
    unordered_col4_approvals,
)


@pytest.fixture(scope="module")
def fixtures():
    return build_fixtures()


def approval(
    column: str, level: str, candidates: list[tuple[str, int]]
) -> LevelApproval:
    return LevelApproval(
        column=column,
        original_level=level,
        candidates=tuple(
            Candidate(new_level=name, fee=fee) for name, fee in candidates
        ),
    )


def test_roundtrip_preserves_ordered_and_na(tmp_path):
    path = tmp_path / "f.rds"
    write_factor_rds(
        path,
        ["S", "M", None, "L", "S"],
        ["S", "M", "L"],
        ordered=True,
    )
    categorical = rdata.read_rds(str(path))
    assert categorical.ordered is True
    assert list(categorical.categories) == ["S", "M", "L"]
    assert list(categorical.codes) == [0, 1, -1, 2, 0]

    spec = read_factor_column(path, name=COL1)
    assert spec.ordered is True
    assert spec.levels == ("S", "M", "L")
    assert spec.na_count == 1
    assert spec.observed == frozenset({"S", "M", "L"})
    assert spec.length == 5


def test_roundtrip_unordered(tmp_path):
    path = tmp_path / "u.rds"
    write_factor_rds(
        path, ["a", None, "b"], ["a", "b"], ordered=False
    )
    spec = read_factor_column(path, name="u")
    assert spec.ordered is False
    assert spec.na_count == 1
    assert spec.observed == frozenset({"a", "b"})


def test_scenario_a_free_only_merge_is_cyclic(fixtures):
    columns = read_columns(
        {COL1: fixtures[f"{COL1}_short"], COL2: fixtures[COL2]}
    )
    # Each column alone splits into free m/l items without conflict.
    col1_only = solve_mapping(
        [next(column for column in columns if column.name == COL1)],
        [item for item in base_approvals() if item.column == COL1],
    )
    col2_only = solve_mapping(
        [next(column for column in columns if column.name == COL2)],
        [item for item in base_approvals() if item.column == COL2],
    )
    assert col1_only.total_fee == 0 and col2_only.total_fee == 0

    # Together, free merging demands m before l and l before m at once.
    with pytest.raises(MappingUnsatisfiableError) as excinfo:
        solve_mapping(
            columns, base_approvals(allow_l2=False, allow_m2=False)
        )
    message = str(excinfo.value)
    assert "contradictory" in message
    assert "l" in message and "m" in message


def test_scenario_a_cheapest_full_catalogue_splits_medium(fixtures):
    columns = read_columns(
        {COL1: fixtures[f"{COL1}_short"], COL2: fixtures[COL2]}
    )
    result = solve_mapping(columns, base_approvals())
    # Both single-alias splits cost ALIAS_FEE; approval candidate order
    # prefers keeping Large on its first candidate l, so Medium pays m2.
    assert result.total_fee == ALIAS_FEE
    assert result.mapping[COL2]["Large"] == "l"
    assert result.mapping[COL2]["Medium"] == "m2"
    assert result.dictionary == ("s", "m", "l", "m2")


def test_scenario_b_only_large_splits_when_l2_cheaper(fixtures):
    columns = read_columns(
        {COL1: fixtures[f"{COL1}_short"], COL2: fixtures[COL2]}
    )
    result = solve_mapping(
        columns,
        base_approvals(l2_fee=CHEAP_L2_FEE, m2_fee=ALIAS_FEE),
    )
    assert result.mapping[COL2]["Large"] == "l2"
    assert result.mapping[COL2]["Medium"] == "m"
    assert result.mapping[COL1] == {"S": "s", "M": "m", "L": "l"}
    assert result.total_fee == CHEAP_L2_FEE
    # Edges: col1 s<m<l ; col2 s<l2, l2<m. Min-heap Kahn order:
    # s is unique source; then l2; then m; then l.
    assert result.dictionary == ("s", "l2", "m", "l")


def test_scenario_c_medium_split_when_large_forced_shared(fixtures):
    columns = read_columns(
        {COL1: fixtures[f"{COL1}_short"], COL2: fixtures[COL2]}
    )
    result = solve_mapping(
        columns,
        base_approvals(
            l2_fee=CHEAP_L2_FEE,
            m2_fee=ALIAS_FEE,
            allow_l2=False,
        ),
    )
    assert result.mapping[COL2]["Large"] == "l"
    assert result.mapping[COL2]["Medium"] == "m2"
    assert result.total_fee == ALIAS_FEE
    # col2 order s < l < m2 combined with col1 s < m < l.
    assert result.positions["s"] == 0
    assert result.positions["m"] < result.positions["l"]
    assert result.positions["l"] < result.positions["m2"]


def test_scenario_d_both_forced_shared_has_no_solution(fixtures):
    columns = read_columns(
        {COL1: fixtures[f"{COL1}_short"], COL2: fixtures[COL2]}
    )
    with pytest.raises(MappingUnsatisfiableError):
        solve_mapping(
            columns, base_approvals(allow_l2=False, allow_m2=False)
        )


def test_scenario_e_blocking_unseen_level_forces_other_split(fixtures):
    columns = read_columns(
        {
            COL1: fixtures[f"{COL1}_short"],
            COL2: fixtures[COL2],
            COL3: fixtures[f"{COL3}_blocking"],
        }
    )
    approvals = (
        base_approvals(l2_fee=CHEAP_L2_FEE, m2_fee=ALIAS_FEE)
        + blocking_col3_approvals()
    )
    result = solve_mapping(columns, approvals)
    # col3 unseen levels l2 and xl survive as dictionary items.
    assert "l2" in result.dictionary
    assert "xl" in result.dictionary
    # The m -> l2 edge from col3 forbids Large -> l2 under col2's
    # l2 -> m edge, so Large must stay on l and Medium pays for m2.
    assert result.mapping[COL2]["Large"] == "l"
    assert result.mapping[COL2]["Medium"] == "m2"
    assert result.total_fee == ALIAS_FEE
    # Explicit real dictionary order required by the constraints.
    assert result.positions["m"] < result.positions["l2"]
    assert result.positions["l2"] < result.positions["xl"]
    # Every unseen col3 level still has an assignment.
    unseen = {
        assignment.original_level
        for assignment in result.assignments
        if assignment.column == COL3 and not assignment.observed
    }
    assert unseen == {"l2", "xl"}


def test_scenario_e0_open_unseen_does_not_block(fixtures):
    columns = read_columns(
        {
            COL1: fixtures[f"{COL1}_short"],
            COL2: fixtures[COL2],
            COL3: fixtures[f"{COL3}_open"],
        }
    )
    approvals = (
        base_approvals(l2_fee=CHEAP_L2_FEE, m2_fee=ALIAS_FEE)
        + open_col3_approvals()
    )
    result = solve_mapping(columns, approvals)
    assert result.mapping[COL2]["Large"] == "l2"
    assert "xl" in result.dictionary
    assert result.total_fee == CHEAP_L2_FEE


def test_scenario_f_unordered_column_has_no_ordering_edges(fixtures):
    columns = read_columns(
        {
            COL1: fixtures[f"{COL1}_short"],
            COL2: fixtures[COL2],
            COL4: fixtures[COL4],
        }
    )
    approvals = (
        base_approvals(l2_fee=CHEAP_L2_FEE, m2_fee=ALIAS_FEE)
        + unordered_col4_approvals()
    )
    result = solve_mapping(columns, approvals)
    assert result.total_fee == CHEAP_L2_FEE
    # Identical display strings remain independent original levels.
    assert result.mapping[COL4] == {"S": "s2", "M": "m2"}
    assert not any(
        source in {"s2", "m2"} for source, _ in result.ordering_edges
    )


def test_na_never_occupies_category(fixtures):
    spec = read_factor_column(fixtures[COL2], name=COL2)
    assert spec.na_count == 1
    result = solve_mapping(
        [spec],
        [
            approval(COL2, "small", [("s", 0)]),
            approval(COL2, "Large", [("l", 0)]),
            approval(COL2, "Medium", [("m", 0)]),
        ],
    )
    assert set(result.dictionary) == {"s", "l", "m"}


def test_injectivity_is_required_within_one_column():
    columns = [
        ColumnSpec(
            name="c",
            ordered=False,
            levels=("a", "b"),
            observed=frozenset({"a", "b"}),
            na_count=0,
            length=2,
        )
    ]
    approvals = [
        approval("c", "a", [("x", 0)]),
        approval("c", "b", [("x", 0)]),
    ]
    with pytest.raises(MappingUnsatisfiableError):
        solve_mapping(columns, approvals)


def test_unordered_allows_one_to_one_only():
    columns = [
        ColumnSpec(
            name="c",
            ordered=False,
            levels=("a", "b"),
            observed=frozenset({"a", "b"}),
            na_count=0,
            length=2,
        )
    ]
    approvals = [
        approval("c", "a", [("x", 0), ("y", 0)]),
        approval("c", "b", [("y", 0), ("x", 0)]),
    ]
    result = solve_mapping(columns, approvals)
    # Equal fee: approval candidate order decides, then dictionary name.
    assert result.mapping["c"] == {"a": "x", "b": "y"}


def test_fee_dominates_candidate_and_name_tiebreaks():
    columns = [
        ColumnSpec(
            name="c",
            ordered=False,
            levels=("a",),
            observed=frozenset({"a"}),
            na_count=0,
            length=1,
        )
    ]
    cheap = solve_mapping(
        columns, [approval("c", "a", [("z", 2), ("a", 1)])]
    )
    assert cheap.mapping["c"]["a"] == "a"
    tie = solve_mapping(
        columns, [approval("c", "a", [("z", 1), ("a", 1)])]
    )
    assert tie.mapping["c"]["a"] == "z"


def test_ordered_edges_and_unseen_level_are_kept():
    columns = [
        ColumnSpec(
            name="c",
            ordered=True,
            levels=("a", "b", "c"),
            observed=frozenset({"a", "c"}),
            na_count=0,
            length=2,
        )
    ]
    approvals = [
        approval("c", "a", [("x", 0)]),
        approval("c", "b", [("y", 0)]),
        approval("c", "c", [("z", 0)]),
    ]
    result = solve_mapping(columns, approvals)
    # Injectivity forbids sharing inside one column; all three items kept,
    # including the never-observed b, and the old order fixes x < y < z.
    assert result.mapping["c"] == {"a": "x", "b": "y", "c": "z"}
    assert result.dictionary == ("x", "y", "z")
    assert ("x", "y") in result.ordering_edges
    assert ("y", "z") in result.ordering_edges
    unseen = {
        assignment.original_level
        for assignment in result.assignments
        if not assignment.observed
    }
    assert unseen == {"b"}


def test_cross_column_sharing_is_allowed_without_edges_from_unordered():
    columns = [
        ColumnSpec(
            name="o",
            ordered=True,
            levels=("a", "b"),
            observed=frozenset({"a", "b"}),
            na_count=0,
            length=2,
        ),
        ColumnSpec(
            name="u",
            ordered=False,
            levels=("p", "q"),
            observed=frozenset({"p", "q"}),
            na_count=0,
            length=2,
        ),
    ]
    approvals = [
        approval("o", "a", [("x", 0)]),
        approval("o", "b", [("y", 0)]),
        # Unordered column may reuse the ordered column's items by name.
        approval("u", "p", [("x", 0)]),
        approval("u", "q", [("y", 0)]),
    ]
    result = solve_mapping(columns, approvals)
    assert result.mapping["u"] == {"p": "x", "q": "y"}
    assert result.dictionary == ("x", "y")
    assert result.ordering_edges == (("x", "y"),)


def test_missing_approval_is_rejected():
    columns = [
        ColumnSpec(
            name="c",
            ordered=False,
            levels=("a", "b"),
            observed=frozenset({"a"}),
            na_count=0,
            length=1,
        )
    ]
    with pytest.raises(MappingUnsatisfiableError):
        solve_mapping(columns, [approval("c", "a", [("x", 0)])])


def test_reconcile_reports_levels_and_na(fixtures):
    audit = reconcile(fixtures[COL2])
    assert audit["ordered"] is True
    assert audit["levels"] == ["small", "Large", "Medium"]
    assert audit["counts"]["<NA>"] == 1
    assert audit["counts"]["small"] == 2


def test_long_factor_uses_compressed_description(fixtures):
    long_spec = read_factor_column(fixtures[f"{COL1}_long"], name=COL1)
    assert long_spec.length == 24000
    assert long_spec.na_count == 100
    assert long_spec.levels == ("S", "M", "L")
    result = solve_mapping(
        [long_spec],
        [item for item in base_approvals() if item.column == COL1],
    )
    assert result.mapping[COL1] == {"S": "s", "M": "m", "L": "l"}
    assert result.total_fee == 0


def test_fixture_manifest_freeze_and_tamper_detection(fixtures):
    from factor_mapping.runner import write_manifest

    manifest_path = write_manifest(fixtures)
    verify_manifest(fixtures)
    target = fixtures[COL2]
    original = target.read_bytes()
    try:
        target.write_bytes(original + b" ")
        with pytest.raises(RuntimeError):
            verify_manifest(fixtures)
    finally:
        target.write_bytes(original)
    verify_manifest(fixtures)
    assert manifest_path.exists()


def test_runner_end_to_end(fixtures):
    main()
    outcomes = json.loads((OUT_DIR / "outcomes.json").read_text())
    table = outcomes["scenarios"]
    assert table["A_free_tiers"]["feasible"] is True
    assert table["A_free_tiers"]["free_only_feasible"] is False
    assert table["B_cheap_l2"]["total_fee"] == CHEAP_L2_FEE
    assert table["C_large_forced_shared"]["total_fee"] == ALIAS_FEE
    assert table["D_both_forced_shared"]["feasible"] is False
    assert table["E_unseen_blocks_cheap_split"]["total_fee"] == ALIAS_FEE
    assert table["long_factor"]["same_mapping_as_short"] is True
    assert (OUT_DIR / "reconcile.json").exists()
    for name in scenarios.SCENARIOS:
        assert (OUT_DIR / f"{name}.txt").exists()


def test_fixture_hashes_are_stable(fixtures):
    digests = {key: hash_file(path) for key, path in fixtures.items()}
    rebuilt = build_fixtures()
    for key, path in rebuilt.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digests[key]
