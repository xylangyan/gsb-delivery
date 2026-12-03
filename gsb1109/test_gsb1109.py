"""Pytest coverage for the GSB1109 archive solver."""

from datetime import date

import pytest

from gsb1109.model import normalize_instance
from gsb1109.replay import replay_region
from gsb1109.solver import build_components, solve_instance
from gsb1109.selftest import (
    canonical_conflict_instance,
    canonical_solved_instance,
    cancel_cascade_instance,
    cross_region_positive_instance,
    run_selftest,
    tie_break_instance,
)


def test_prompt_example_four_scenarios_match_statement():
    instance = normalize_instance(canonical_solved_instance())
    region = instance.regions["LOCAL"]
    expectations = {
        frozenset(): ("2025-01-06", "2025-01-07"),
        frozenset({"D1"}): ("2025-01-07", "2025-01-08"),
        frozenset({"D2"}): ("2025-01-06", "2025-01-08"),
        frozenset({"D1", "D2"}): ("2025-01-08", "2025-01-09"),
    }
    for selected, (a_day, b_day) in expectations.items():
        replay = replay_region(region, selected, instance=instance)
        assert replay.makeup_of["A"] == date.fromisoformat(a_day)
        assert replay.makeup_of["B"] == date.fromisoformat(b_day)


def test_canonical_solution_selects_both_drafts():
    result = solve_instance(normalize_instance(canonical_solved_instance()))
    assert result.feasible
    assert result.selected_ids == ["D1", "D2"]
    assert all(check["passed"] for check in result.check_results)
    replay = result.region_replays["LOCAL"]
    assert replay.makeup_of["A"] == date(2025, 1, 8)
    assert replay.makeup_of["B"] == date(2025, 1, 9)


def test_cross_region_conflict_has_evidence():
    result = solve_instance(normalize_instance(canonical_conflict_instance()))
    assert not result.feasible
    kinds = {evidence["type"] for evidence in result.conflicts}
    assert "cross_region_atomic_conflict" in kinds
    evidence = next(e for e in result.conflicts
                    if e["type"] == "cross_region_atomic_conflict")
    assert evidence["forced_announcement"] == "D1"
    assert evidence["violated_region"] == "OTHER"


def test_tie_break_picks_earliest_announcement_order():
    result = solve_instance(normalize_instance(tie_break_instance()))
    assert result.feasible
    assert result.selected_ids == ["E1"]


def test_cancel_makeup_keeps_original_and_shifts_chain():
    instance = normalize_instance(cancel_cascade_instance())
    replay = replay_region(instance.regions["CAN"], frozenset({"X1"}), instance=instance)
    assert "C" in replay.cancelled
    assert "C" not in replay.makeup_of
    assert replay.makeup_of["D"] == date(2025, 1, 6)
    assert any(e.kind == "original" and e.eid == "C" for e in replay.entries)


def test_cross_region_announcement_is_atomic_and_satisfies_both():
    result = solve_instance(normalize_instance(cross_region_positive_instance()))
    assert result.feasible
    assert result.selected_ids == ["X"]
    assert result.region_replays["R2"].is_closed(date(2025, 1, 6))


def test_components_split_disjoint_groups():
    raw = {
        "regions": [
            {"id": "R1", "year": 2025, "holidays": [{"id": "H1", "date": "2025-01-04", "order": 1}]},
            {"id": "R2", "year": 2025, "holidays": [{"id": "H2", "date": "2025-02-01", "order": 1}]},
        ],
        "announcements": [
            {"id": "A1", "order": 1, "kind": "closure", "regions": ["R1"], "date": "2025-01-07"},
            {"id": "B1", "order": 2, "kind": "closure", "regions": ["R2"], "date": "2025-02-04"},
        ],
        "checks": [
            {"region": "R1", "date": "2025-01-07", "closed": True},
            {"region": "R2", "date": "2025-02-04", "closed": True},
        ],
    }
    instance = normalize_instance(raw)
    components, fixed_checks, fixed_regions = build_components(instance)
    assert len(components) == 2
    result = solve_instance(instance)
    assert result.feasible
    assert result.selected_ids == ["A1", "B1"]


def test_selftest_passes():
    assert run_selftest() == []


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
