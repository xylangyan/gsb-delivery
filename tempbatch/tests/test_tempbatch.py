"""Tests for the tempbatch solver, renderer and Pint re-read checker."""

from fractions import Fraction
from itertools import product

import pytest

from tempbatch.model import Batch, FormatSpec
from tempbatch.render import parse_manifest, render_manifest, verify
from tempbatch.rounding import format_fixed
from tempbatch.scenarios import (
    scenario_missing_and_kelvin,
    scenario_reordered_signed,
    scenario_small_sample,
    scenario_third_station_infeasible,
)
from tempbatch.solve import Infeasible, precheck, solve

ABS = [("degC", 0), ("degC", 2), ("degF", 1)]
CELL_TOL = Fraction(7, 100)
VOUCHER_TOL = Fraction(1, 1000)


def test_half_even_rounding_and_fixed_zeros():
    assert format_fixed(Fraction(1, 2), 0) == "0"
    assert format_fixed(Fraction(3, 2), 0) == "2"
    assert format_fixed(Fraction(5, 2), 0) == "2"
    assert format_fixed(Fraction(25, 100), 1) == "0.2"
    assert format_fixed(Fraction(35, 100), 1) == "0.4"
    assert format_fixed(Fraction(0), 2) == "0.00"
    assert format_fixed(None, 2) == "NA"
    assert format_fixed(Fraction(-15, 100), 1) == "-0.2"  # -0.15 -> even digit 2
    assert format_fixed(Fraction(-25, 100), 1) == "-0.2"  # -0.25 -> even digit 2


def test_small_sample_matches_prompt_tokens():
    batch, _ = scenario_small_sample()
    solution = solve(batch)
    assert "R r1 0.04 0.06 0.02" in solution.manifest
    assert solution.assignment["A"].unit == "degC"
    assert solution.assignment["A"].places == 2
    assert solution.assignment["D"].unit == "delta_degC"
    report = verify(batch, solution.manifest)
    assert report.ok
    assert report.reread["A"]["r1"] == pytest.approx(0.04)
    assert report.reread["D"]["r1"] == pytest.approx(0.02)


def test_small_sample_is_global_minimum_by_brute_force():
    batch, _ = scenario_small_sample()
    feasible, failures = _prefilter(batch)
    assert not failures
    expected = _brute_force_minimum(batch, feasible)
    solution = solve(batch)
    assert solution.byte_cost == expected.byte_cost
    assert solution.manifest == expected.manifest


def test_third_station_mutex_diagnosis():
    batch, _ = scenario_third_station_infeasible()
    # Each column passes its own cells: no single-cell failure.
    preview = precheck(batch)
    assert all(count > 0 for count in preview["feasible_counts"].values())
    with pytest.raises(Infeasible) as exc_info:
        solve(batch)
    assert not exc_info.value.cell_failures
    assert set(exc_info.value.voucher_failures) == {"v1", "v2"}


def test_reordered_vouchers_keep_samples_and_sign():
    batch, _ = scenario_reordered_signed()
    solution = solve(batch)
    assert "R r1 0.04 0.06 0.02" in solution.manifest
    assert "R r2 0.31 0.29 -0.02" in solution.manifest
    report = verify(batch, solution.manifest)
    assert report.ok
    assert report.reread["D"]["r1"] == pytest.approx(0.02)
    assert report.reread["D"]["r2"] == pytest.approx(-0.02)


def test_missing_origin_and_kelvin_column():
    batch, _ = scenario_missing_and_kelvin()
    solution = solve(batch)
    assert "R r2 0.05 NA NA" in solution.manifest
    report = verify(batch, solution.manifest)
    assert report.ok
    assert report.reread["K"]["r2"] is None
    parsed = parse_manifest(solution.manifest)
    assert parsed.records["r2"]["K"] == "NA"


def test_shared_format_definition_written_once():
    catalog = {}
    batch = Batch()
    batch.add_column("A", [("degC", 2)], {"r1": Fraction(1, 100)}, CELL_TOL,
                     catalog=catalog)
    batch.add_column("B", [("degC", 2)], {"r1": Fraction(2, 100)}, CELL_TOL,
                     catalog=catalog)
    solution = solve(batch)
    assert solution.manifest.count("F ") == 1
    assert solution.manifest.count("degC 2") == 1
    report = verify(batch, solution.manifest)
    assert report.ok


def test_cell_tolerance_failure_is_reported_by_origin():
    batch = Batch()
    batch.add_column(
        "A", [("degC", 0)], {"r1": Fraction(4, 100)},
        Fraction(1, 1000),  # 0.04 rounds to 0 at 0 places, error 0.04 > tol
    )
    with pytest.raises(Infeasible) as exc_info:
        solve(batch)
    assert exc_info.value.cell_failures == {"A": ["r1"]}


def test_tie_break_uses_column_work_order():
    # Two formats render the same token length and share header cost; the
    # first candidate in the column's work order must win.
    batch = Batch()
    batch.add_column(
        "A",
        [("degC", 0), ("kelvin", 0)],
        {"r1": Fraction(0)},
        CELL_TOL,
    )
    solution = solve(batch)
    assert solution.choices["A"].index == 0


def test_precheck_scales_without_full_enumeration():
    catalog = {}
    batch = Batch()
    # 36 isolated columns that never appear on any voucher.
    for i in range(36):
        batch.add_column(
            f"I{i}", ABS,
            {"r1": Fraction((i % 9) + 1, 100), "r2": Fraction((i % 7) + 2, 100)},
            CELL_TOL,
            catalog=catalog,
        )
    # One small signed component of four columns.
    batch.add_column("A", ABS, {"r1": Fraction(4, 100)}, CELL_TOL, catalog=catalog)
    batch.add_column("B", ABS, {"r1": Fraction(6, 100)}, CELL_TOL, catalog=catalog)
    batch.add_column(
        "D", [("delta_degC", 0), ("delta_degC", 2)],
        {"r1": Fraction(2, 100)}, CELL_TOL, is_delta=True, catalog=catalog,
    )
    batch.add_voucher("v1", "r1", "B", "A", "D", VOUCHER_TOL)

    preview = precheck(batch)
    assert len(preview["isolated"]) == 36
    assert preview["components"] == [["A", "B", "D"]]

    stats = {}
    solution = solve(batch, stats)
    # Search only walks the 3-column component, never 40-column products.
    assert stats["nodes"] < 40
    assert verify(batch, solution.manifest).ok
    assert len(solution.manifest.encode("ascii")) == solution.byte_cost


def test_brute_force_optimum_on_mixed_isolated_batch():
    catalog = {}
    batch = Batch()
    batch.add_column("A", ABS, {"r1": Fraction(4, 100)}, CELL_TOL, catalog=catalog)
    batch.add_column("B", ABS, {"r1": Fraction(6, 100)}, CELL_TOL, catalog=catalog)
    batch.add_column(
        "D", [("delta_degC", 0), ("delta_degC", 2)],
        {"r1": Fraction(2, 100)}, CELL_TOL, is_delta=True, catalog=catalog,
    )
    batch.add_column("I1", ABS, {"r1": Fraction(12, 100)}, CELL_TOL, catalog=catalog)
    batch.add_column("I2", ABS, {"r1": None}, CELL_TOL, catalog=catalog)
    batch.add_voucher("v1", "r1", "B", "A", "D", VOUCHER_TOL)

    feasible, _ = _prefilter(batch)
    expected = _brute_force_minimum(batch, feasible)
    solution = solve(batch)
    assert solution.byte_cost == expected.byte_cost
    assert solution.assignment == expected.assignment


def test_parse_round_trip_preserves_every_line():
    batch, _ = scenario_small_sample()
    solution = solve(batch)
    parsed = parse_manifest(solution.manifest)
    assert set(parsed.formats) == {spec.fid for spec in solution.assignment.values()}
    assert list(parsed.columns) == list(batch.columns)
    assert parsed.records["r1"]["A"] == "0.04"


def test_affine_maps_match_pint_definitions():
    celsius = FormatSpec.absolute("f", "degC", 2)
    fahrenheit = FormatSpec.absolute("f", "degF", 1)
    kelvin = FormatSpec.absolute("f", "kelvin", 2)
    assert celsius.to_ref(Fraction(0)) == Fraction(0)
    assert fahrenheit.to_ref(Fraction(32)) == Fraction(0)
    assert kelvin.to_ref(Fraction("273.15")) == Fraction(0)
    assert fahrenheit.from_ref(Fraction(100)) == Fraction(212)


def test_zero_place_passes_cell_but_zeros_the_voucher():
    batch, _ = scenario_small_sample()
    from tempbatch.solve import _local_choices, _voucher_ok

    feasible, _ = _local_choices(batch)
    zero_place = {
        cid: next(ch for ch in feasible[cid] if ch.spec.places == 0 and ch.spec.unit == "degC")
        for cid in ("A", "B")
    }
    # Both 0-place tokens are within the 0.07 degC cell tolerance on their own.
    assert zero_place["A"].texts["r1"] == "0"
    assert zero_place["B"].texts["r1"] == "0"
    assignment = {cid: ch.spec for cid, ch in zero_place.items()}
    choices = dict(zero_place)
    assignment["D"] = feasible["D"][0].spec
    choices["D"] = feasible["D"][0]
    voucher = batch.vouchers[0]
    # Re-read absolutes both collapse to zero, so the difference voucher fails.
    assert _voucher_ok(voucher, batch, assignment, choices) is False


def test_pure_isolated_dp_matches_brute_force():
    catalog = {}
    batch = Batch()
    for i in range(6):
        batch.add_column(
            f"I{i}", ABS,
            {"r1": Fraction((i * 3) + 4, 100), "r2": Fraction((i * 2) + 11, 100)},
            CELL_TOL,
            catalog=catalog,
        )
    feasible, _ = _prefilter(batch)
    expected = _brute_force_minimum(batch, feasible)
    solution = solve(batch)
    assert solution.byte_cost == expected.byte_cost
    assert solution.assignment == expected.assignment


def _prefilter(batch):
    from tempbatch.solve import _local_choices

    return _local_choices(batch)


def _brute_force_minimum(batch, feasible):
    from tempbatch.solve import Solution

    cids = list(batch.columns)
    best = None
    for combo in product(*(feasible[cid] for cid in cids)):
        assignment = {cid: choice.spec for cid, choice in zip(cids, combo)}
        choices = {cid: choice for cid, choice in zip(cids, combo)}
        if not _all_vouchers_pass(batch, assignment, choices):
            continue
        manifest = render_manifest(batch, assignment, choices)
        cost = len(manifest.encode("ascii"))
        key = tuple(choice.index for choice in combo)
        if best is None or cost < best[0] or (cost == best[0] and key < best[1]):
            best = (cost, key, manifest, assignment, choices)
    assert best is not None
    return Solution(best[3], best[4], best[2], best[0])


def _all_vouchers_pass(batch, assignment, choices):
    from tempbatch.solve import _voucher_ok

    return all(
        _voucher_ok(voucher, batch, assignment, choices)
        for voucher in batch.vouchers
    )
