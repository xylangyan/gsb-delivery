"""Tests for the survey cross-check inspection package.

Run with the repository virtualenv from the workspace root::

    .venv/bin/pytest surveyinspect -q

The canonical spec assertions live in :mod:`surveyinspect.selfcheck`; this file
adds exact-boundary, unit, scaling/unit-conversion, complexity and product
tests.
"""

from __future__ import annotations

import json
import time
from fractions import Fraction
from pathlib import Path

import pytest

from surveyinspect import scenarios as sc
from surveyinspect.area import inspect_point, inspect_window
from surveyinspect.artifacts import run_demo
from surveyinspect.catalog import RtreeCatalog
from surveyinspect.cli import main as cli_main
from surveyinspect.geometry import Rect, make_point
from surveyinspect.matching import (
    enumerate_k_matchings,
    maximum_matching,
    replaced_pair_count,
)
from surveyinspect.model import Ledger, Order, Permission, Revocation
from surveyinspect.route import Route, plan_route
from surveyinspect.selfcheck import run_self_checks


def test_self_check_suite_is_green() -> None:
    results = run_self_checks()
    failures = [r for r in results if not r.ok]
    assert not failures, "\n".join(f"{r.name}: {r.detail}" for r in failures)
    assert len(results) >= 21


def test_cli_verify_and_route_exit_codes(capsys) -> None:
    assert cli_main(["verify"]) == 0
    assert cli_main(["route", "--scenario", "c"]) == 0
    assert cli_main(["route", "--scenario", "blocked"]) == 0
    out = capsys.readouterr().out
    assert "可走通" in out or "走不通" in out


# ---------------------------------------------------------------------------
# Matching primitives
# ---------------------------------------------------------------------------


def test_kuhn_deterministic_canonical_two_groups() -> None:
    edges = {
        ("A1", "B1"),
        ("A1", "B2"),
        ("A2", "B1"),
    }
    size, matching = maximum_matching(edges)
    assert size == 2
    assert matching == (("A1", "B2"), ("A2", "B1"))


def test_enumerate_k_matchings_complete_bipartite() -> None:
    edges = {("A1", "B1"), ("A1", "B2"), ("A2", "B1"), ("A2", "B2")}
    perfect = enumerate_k_matchings(edges, 2)
    assert set(perfect) == {
        (("A1", "B1"), ("A2", "B2")),
        (("A1", "B2"), ("A2", "B1")),
    }
    assert enumerate_k_matchings(edges, 1) == tuple((edge,) for edge in sorted(edges))
    assert (
        replaced_pair_count(
            (("A1", "B1"), ("A2", "B2")),
            (("A1", "B2"), ("A2", "B1")),
        )
        == 2
    )


# ---------------------------------------------------------------------------
# Scenario 1 details
# ---------------------------------------------------------------------------


def test_s1_exact_area_distribution_and_bands() -> None:
    ledger, window = sc.s1_ledger()
    report = inspect_window(ledger, window, "s1")
    assert {k: int(v) for k, v in report.area_by_groups.items()} == {0: 3, 1: 5, 2: 2}
    assert report.area_of_groups(0) == Fraction(3)
    assert report.merged_bands(0) == [Rect(0, 0, 2, 1), Rect(9, 0, 10, 1)]
    assert report.merged_bands(1) == [Rect(2, 0, 6, 1), Rect(8, 0, 9, 1)]
    assert report.merged_bands(2) == [Rect(6, 0, 8, 1)]
    assert report.canonical_matching_for_groups(2) == (("A1", "B2"), ("A2", "B1"))
    assert report.catalog_stats["order_entries"] == 4
    assert report.catalog_stats["permission_entries"] == 3


@pytest.mark.parametrize(
    "x,expected_groups",
    [
        ("0", 0),  # only A1 covers; no acceptance order yet
        ("1", 0),
        ("2", 1),  # B1 left edge included -> A1-B1
        ("4", 1),  # A2 enters but only B1 on this side... one B
        ("6", 2),  # B2 left edge included -> two groups possible
        ("7", 2),  # before revocation same ledger
        ("8", 1),  # A1 right edge excluded
        ("9", 0),  # B1 right edge excluded; A2-B2 not permitted
    ],
)
def test_s1_half_open_point_table(x: str, expected_groups: int) -> None:
    ledger, window = sc.s1_ledger()
    point_report = inspect_point(
        ledger, make_point(x, sc.MID_Y), window, "s1-point-table"
    )
    assert point_report.inside_window is True
    assert point_report.groups == expected_groups


def test_s1_point_x9_rtree_closed_candidates_exact_filter() -> None:
    ledger, window = sc.s1_ledger()
    point_report = inspect_point(ledger, make_point(9, "1/2"), window)
    # Rtree closed boxes still return B1 whose right edge is exactly x=9.
    assert "B1" in point_report.rtree_order_candidates
    assert point_report.coverage["B1"] is False
    assert point_report.groups == 0
    assert point_report.matching == ()


def test_revocation_area_and_boundary_edges() -> None:
    ledger, window = sc.s1_ledger(revoked=True)
    report = inspect_window(ledger, window, "s1-revoked")
    assert {k: int(v) for k, v in report.area_by_groups.items()} == {0: 3, 1: 6, 2: 1}
    assert report.merged_bands(2) == [Rect(6, 0, 7, 1)]

    at_7 = inspect_point(ledger, make_point(7, "1/2"), window)
    assert at_7.groups == 1
    assert ("A1", "B2") not in at_7.active_edges  # revocation left-closed

    at_8 = inspect_point(ledger, make_point(8, "1/2"), window)
    assert at_8.groups == 1
    assert at_8.coverage["A1"] is False  # order right-open

    at_6 = inspect_point(ledger, make_point(6, "1/2"), window)
    assert at_6.groups == 2
    assert at_6.matching == (("A1", "B2"), ("A2", "B1"))


# ---------------------------------------------------------------------------
# Route scenarios
# ---------------------------------------------------------------------------


def test_blocked_route_diagnoses_x7_suffix() -> None:
    ledger, window, route = sc.route_ledger(with_backup_c=False)
    plan = plan_route(ledger, route, "route-blocked")
    assert plan.status == "blocked"
    assert plan.verification_problems == []
    assert plan.blocked_atom_index is not None
    assert plan.diagnosis is not None
    blocked_atom = plan.atoms[plan.blocked_atom_index]
    assert blocked_atom.position == make_point(7, "1/2")
    assert plan.dead_suffix == [make_point(7, "1/2"), make_point(9, "1/2")]
    assert plan.diagnosis["all_atoms_have_individual_k_matchings"] is True
    # Every atom individually has a legal two-group matching.
    assert all(atom.legal_matchings for atom in plan.atoms)
    # The atom at x=7 only admits the cross grouping, unreachable from start.
    assert set(blocked_atom.legal_matchings) == {(("A1", "B2"), ("A2", "B1"))}


def test_c_route_three_switch_chain_at_x4() -> None:
    ledger, window, route = sc.route_ledger(with_backup_c=True)
    plan = plan_route(ledger, route, "route-c")
    assert plan.status == "reachable"
    assert plan.verification_problems == []
    assert plan.final_matching == sc.EXPECTED_TWO_GROUP_MATCHING
    assert len(plan.switches) == 3
    assert [s.position for s in plan.switches] == [make_point(4, "1/2")] * 3
    assert [(s.replaced_out, s.replaced_in) for s in plan.switches] == [
        (("A1", "B1"), ("C", "B1")),
        (("A2", "B2"), ("A1", "B2")),
        (("C", "B1"), ("A2", "B1")),
    ]
    assert all(s.before_legal and s.after_legal for s in plan.switches)
    # Full schedule replay: unchanged pairs stay legal on every crossed atom.
    # The built-in verifier already enforces this; assert its report is clean.
    assert plan.atoms[4].kind == "point"
    assert plan.atoms[4].position == make_point(4, "1/2")


def test_c_cannot_be_borrowed_at_excluded_right_endpoint() -> None:
    ledger, window, _ = sc.route_ledger(with_backup_c=True)
    at_6 = inspect_point(ledger, make_point(6, "1/2"), window)
    assert at_6.coverage["C"] is False
    assert ("C", "B1") not in at_6.active_edges
    assert at_6.groups == 2
    at_4 = inspect_point(ledger, make_point(4, "1/2"), window)
    assert at_4.coverage["C"] is True
    assert ("C", "B1") in at_4.active_edges


def test_l_shaped_polyline_schedule_is_verifiable() -> None:
    window = Rect(0, 0, 10, 2)
    ledger = Ledger()
    for oid in ("A1", "A2", "B1", "B2"):
        side = "A" if oid.startswith("A") else "B"
        ledger.add_order(Order(oid, side, window))
    ledger.add_permission(Permission("A1", "B1", Rect(0, 0, 7, 2)))
    ledger.add_permission(Permission("A2", "B2", Rect(0, 0, 7, 2)))
    ledger.add_permission(Permission("A1", "B2", Rect(3, 0, 10, 2)))
    ledger.add_permission(Permission("A2", "B1", Rect(3, 0, 10, 2)))
    ledger.add_order(Order("C", "A", Rect(4, 0, 6, 2)))
    ledger.add_permission(Permission("C", "B1", Rect(4, 0, 6, 2)))
    route = Route(
        vertices=[make_point(0, 1), make_point(4, 1), make_point(4, "3/2")],
        required_groups=2,
        initial_matching=(("A1", "B1"), ("A2", "B2")),
        target_matching=(("A1", "B2"), ("A2", "B1")),
    )
    plan = plan_route(ledger, route, "l-shape")
    assert plan.status == "reachable"
    assert plan.verification_problems == []
    assert plan.final_matching == sc.EXPECTED_TWO_GROUP_MATCHING
    assert [(s.replaced_out, s.replaced_in) for s in plan.switches] == [
        (("A1", "B1"), ("C", "B1")),
        (("A2", "B2"), ("A1", "B2")),
        (("C", "B1"), ("A2", "B1")),
    ]
    corner = make_point(4, 1)
    assert (
        sum(
            1 for atom in plan.atoms if atom.kind == "point" and atom.position == corner
        )
        == 1
    )  # the bend is one shared atom, not duplicated


# ---------------------------------------------------------------------------
# Unit scaling / coordinate magnitude independence
# ---------------------------------------------------------------------------


def _scale_ledger(ledger: Ledger, factor: Fraction) -> tuple[Ledger, Rect]:
    def sr(rect: Rect) -> Rect:
        return Rect(
            rect.x0 * factor, rect.y0 * factor, rect.x1 * factor, rect.y1 * factor
        )

    scaled = Ledger()
    for oid, order in ledger.orders.items():
        scaled.add_order(Order(oid, order.side, sr(order.rect), order.note))
    for permission in ledger.permissions:
        scaled.add_permission(
            Permission(
                permission.construction,
                permission.acceptance,
                sr(permission.region) if permission.region is not None else None,
                permission.note,
            )
        )
    for revocation in ledger.revocations:
        scaled.add_revocation(
            Revocation(
                revocation.construction,
                revocation.acceptance,
                sr(revocation.region),
                revocation.note,
            )
        )
    return scaled, sr(sc.s1_ledger()[1])


@pytest.mark.parametrize("factor", [Fraction(7), Fraction(1, 2), Fraction(1000)])
def test_area_and_bands_scale_exactly_with_units(factor: Fraction) -> None:
    source, source_window = sc.s1_ledger(revoked=True)
    scaled, scaled_window = _scale_ledger(source, factor)
    report = inspect_window(scaled, scaled_window, "scaled")
    expected_areas = {
        groups: area * factor * factor
        for groups, area in sc.EXPECTED_S1_REVOKED_AREAS.items()
    }
    assert report.area_by_groups == expected_areas
    band2 = report.merged_bands(2)
    assert len(band2) == 1
    assert band2[0] == Rect(6 * factor, 0, 7 * factor, 1 * factor)
    assert report.canonical_matching_for_groups(2) == (("A1", "B2"), ("A2", "B1"))
    point = inspect_point(
        scaled, make_point(9 * factor, Fraction(1, 2) * factor), scaled_window
    )
    assert point.groups == 0


def test_route_chain_maps_under_unit_scaling() -> None:
    ledger, _, route = sc.route_ledger(with_backup_c=True)
    for factor, switch_x, switch_y in [
        (Fraction(1000), Fraction(4000), Fraction(500)),
        (Fraction(1, 10), Fraction(2, 5), Fraction(1, 20)),
    ]:
        scaled_ledger, _ = _scale_ledger(ledger, factor)
        scaled_route = Route(
            vertices=[(v[0] * factor, v[1] * factor) for v in route.vertices],
            required_groups=2,
            initial_matching=route.initial_matching,
            target_matching=route.target_matching,
        )
        plan = plan_route(scaled_ledger, scaled_route, f"scaled-{factor}")
        assert plan.status == "reachable"
        assert plan.verification_problems == []
        assert [s.position for s in plan.switches] == [
            make_point(switch_x, switch_y)
        ] * 3
        assert [(s.replaced_out, s.replaced_in) for s in plan.switches] == [
            (("A1", "B1"), ("C", "B1")),
            (("A2", "B2"), ("A1", "B2")),
            (("C", "B1"), ("A2", "B1")),
        ]


def test_work_does_not_grow_with_integer_coordinate_magnitude() -> None:
    magnitude = 10**8
    ledger = Ledger()
    specs = [
        ("A1", "A", (0, 0, 8 * magnitude, 1)),
        ("A2", "A", (4 * magnitude, 0, 10 * magnitude, 1)),
        ("B1", "B", (2 * magnitude, 0, 9 * magnitude, 1)),
        ("B2", "B", (6 * magnitude, 0, 10 * magnitude, 1)),
    ]
    for oid, side, bounds in specs:
        ledger.add_order(Order(oid, side, Rect(*bounds)))
    ledger.add_permission(Permission("A1", "B1"))
    ledger.add_permission(Permission("A1", "B2"))
    ledger.add_permission(Permission("A2", "B1"))
    window = Rect(0, 0, 10 * magnitude, 1)

    started = time.perf_counter()
    report = inspect_window(ledger, window, "huge-coordinates")
    elapsed = time.perf_counter() - started

    assert report.xs == [
        0,
        2 * magnitude,
        4 * magnitude,
        6 * magnitude,
        8 * magnitude,
        9 * magnitude,
        10 * magnitude,
    ]
    assert len(report.cells) == 6
    assert {k: int(v / magnitude) for k, v in report.area_by_groups.items()} == {
        0: 3,
        1: 5,
        2: 2,
    }
    assert elapsed < 2.0, f"arrangement took {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# Rtree entry is real and products are inspectable
# ---------------------------------------------------------------------------


def test_rtree_catalog_uses_index_entries_and_queries() -> None:
    ledger, window = sc.s1_ledger()
    catalog = RtreeCatalog(ledger, window)
    assert catalog.stats() == {
        "order_entries": 4,
        "permission_entries": 3,
        "revocation_entries": 0,
    }
    assert set(catalog.order_ids_intersecting(Rect(0, 0, 3, 1))) == {"A1", "B1"}
    assert set(catalog.order_ids_at(make_point(9, "1/2"))) == {"A2", "B1", "B2"}
    edges = catalog.active_edges_at(make_point(6, "1/2"))
    assert ("A1", "B2") in edges and ("A2", "B1") in edges


def test_demo_writes_json_products_with_pair_boundaries(tmp_path: Path) -> None:
    paths = run_demo(tmp_path)
    names = {path.name for path in paths}
    assert {
        "s1_areas.json",
        "s1_revoked_areas.json",
        "route_blocked.json",
        "route_c_handover.json",
        "summary.md",
    } <= names

    route_payload = json.loads((tmp_path / "route_c_handover.json").read_text())
    assert route_payload["status"] == "reachable"
    assert len(route_payload["switches"]) == 3
    assert "C|B1" in route_payload["pair_registry"]
    c_pair = route_payload["pair_registry"]["C|B1"]
    assert c_pair["permission_regions"][0]["x0"] == "4"
    assert c_pair["permission_regions"][0]["x1"] == "6"
    blocked = json.loads((tmp_path / "route_blocked.json").read_text())
    assert blocked["status"] == "blocked"
    assert blocked["dead_suffix"] == [["7", "1/2"], ["9", "1/2"]]

    s1 = json.loads((tmp_path / "s1_areas.json").read_text())
    assert s1["area_by_groups"] == {"0": "3", "1": "5", "2": "2"}
