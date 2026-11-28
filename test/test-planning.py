"""Tests for the offline harvest planner."""

import json
from pathlib import Path

import pytest

from demos.planning.monthly import monthly_sheet, shared_package_sheet
from demos.planning.two_slot import two_slot_sheet
from pygbif.planning import CollectionSheet, HarvestPlanner, Ledger, Package, Quotas, Requirement, ReviewAnnouncement, Station
from pygbif.planning.model import SheetError
from pygbif.planning.scenarios import ScenarioSpace
from pygbif.planning.solver import Infeasible


def _packages(plan):
    return [(request.package, request.day) for request in plan.next_requests]


def test_two_slot_first_request_must_cover_both_replies():
    plan = HarvestPlanner(two_slot_sheet()).solve()

    assert plan.feasible
    assert plan.worst_case_requests == 2
    assert plan.worst_case_rows == 5
    assert _packages(plan) == [("H", 1)]
    assert {report.condition["station"] for report in plan.scenarios} == {"north", "south"}
    by_reply = {
        report.condition["station"]: ([r.package for r in report.requests], report.rows)
        for report in plan.scenarios
    }
    assert by_reply["north"] == (["H", "N"], 5)
    assert by_reply["south"] == (["H", "S"], 5)


def test_known_control_sheets_choose_different_first_request():
    north = HarvestPlanner(two_slot_sheet({"station": "north"})).solve()
    south = HarvestPlanner(two_slot_sheet({"station": "south"})).solve()

    assert _packages(north) == [("A", 1)]
    assert _packages(south) == [("B", 1)]
    assert north.worst_case_rows == 3
    assert south.worst_case_rows == 3


def test_ledger_continuation_never_reissues_and_keeps_other_branch():
    sheet = two_slot_sheet()
    plan = HarvestPlanner(sheet).solve()
    ledger = Ledger(sheet_name=sheet.name)
    for request in plan.next_requests:
        ledger.record_request(request)
    ledger.advance(2)
    ledger.reveal("station", "north", 2)

    continued = HarvestPlanner(sheet).solve(ledger=ledger)

    assert continued.feasible
    assert _packages(continued) == [("N", 2)]
    assert ledger.issued_packages.isdisjoint(
        request.package for request in continued.next_requests
    )
    assert continued.worst_case_rows == 5


def test_handoff_keeps_unresolved_branch_and_next_actions():
    sheet = monthly_sheet()
    plan = HarvestPlanner(sheet).solve()
    ledger = Ledger(sheet_name=sheet.name)
    for request in plan.next_requests:
        ledger.record_request(request)
    ledger.advance(8)
    ledger.reveal("st-03", "north", 8)

    snapshot = ledger.handoff(sheet, HarvestPlanner(sheet))

    assert snapshot["feasible"]
    assert "st-03" not in snapshot["unresolved_stations"]
    assert snapshot["reply_conditions"]["st-03"] == "north"
    assert [r["package"] for r in snapshot["next_requests"]] == ["north-st-03"]
    assert not set(ledger.issued_packages) & {r["package"] for r in snapshot["next_requests"]}


def test_shared_package_is_requested_once_and_billed_per_row():
    plan = HarvestPlanner(shared_package_sheet()).solve()

    assert plan.feasible
    assert plan.worst_case_requests == 1
    assert plan.worst_case_rows == 4
    assert _packages(plan) == [("shared", 2)]
    for report in plan.scenarios:
        assert [r.package for r in report.requests].count("shared") == 1


def test_monthly_sheet_avoids_full_product_and_stays_feasible():
    sheet = monthly_sheet()
    space = ScenarioSpace(sheet)

    assert space.global_scenario_count == 2**22
    assert space.max_component_scenarios == 2
    assert len(space.components) == 22

    plan = HarvestPlanner(sheet).solve()
    assert plan.feasible
    assert plan.worst_case_requests == 48
    assert plan.worst_case_rows == 96
    assert all(report.satisfied for report in plan.scenarios)
    assert len(plan.next_requests) == 24


def test_announcement_keeps_adjacent_stations_in_lockstep():
    sheet = monthly_sheet()
    plan = HarvestPlanner(sheet).solve()
    first = next(report for report in plan.scenarios if "st-01" in report.condition)

    assert first.condition["st-01"] == first.condition["st-02"]


def test_daily_and_batch_quotas_are_reported_when_infeasible():
    sheet = two_slot_sheet()
    tight = CollectionSheet(
        stations=sheet.stations,
        packages=sheet.packages,
        quotas=Quotas(max_requests=1, max_rows=5),
        known_replies={},
        current_day=1,
        horizon=3,
        name="tight",
    )
    plan = HarvestPlanner(tight).solve()

    assert not plan.feasible
    assert plan.diagnostics


def test_infeasible_plan_points_at_deadline_before_next_request():
    station = Station(
        id="station",
        outcomes=("north",),
        review_day=3,
        requirements=(
            Requirement("station", frozenset(["2"]), "decimalLatitude", 3, "obs-2"),
        ),
        post_packages={"north": ("A",)},
    )
    packages = {
        "A": Package(
            id="A",
            predicate={"type": "in", "key": "OCCURRENCE_ID", "values": ["obs-2"]},
            format="DWCA",
            rows=frozenset(["2"]),
            fields=frozenset(["decimalLatitude"]),
            stations=frozenset(["station"]),
            release={"station": frozenset(["north"])},
        )
    }
    late = CollectionSheet(
        stations={"station": station},
        packages=packages,
        quotas=Quotas(max_requests=2, max_rows=5),
        known_replies={"station": "north"},
        current_day=4,
        horizon=4,
        name="late",
    )
    plan = HarvestPlanner(late).solve()

    assert not plan.feasible
    assert not plan.next_requests
    with pytest.raises(Infeasible) as caught:
        HarvestPlanner(late).next_actions()
    assert caught.value.plan is not None


def test_pre_review_package_cannot_slip_past_the_review():
    station = Station(
        id="s",
        outcomes=("north", "south"),
        review_day=2,
        requirements=(
            Requirement("s", frozenset(["2"]), "decimalLatitude", 3, "detail"),
        ),
        pre_packages=("H",),
        post_packages={"north": ("N",), "south": ("N",)},
    )
    packages = {
        "H": Package(
            id="H",
            predicate={},
            format="DWCA",
            rows=frozenset(["1", "2"]),
            fields=frozenset(["decimalLatitude"]),
            stations=frozenset(["s"]),
            pre_stations=frozenset(["s"]),
        ),
        "N": Package(
            id="N",
            predicate={},
            format="DWCA",
            rows=frozenset(["2"]),
            fields=frozenset(["decimalLatitude"]),
            stations=frozenset(["s"]),
            release={"s": frozenset(["north", "south"])},
        ),
    }
    late = CollectionSheet(
        stations={"s": station},
        packages=packages,
        quotas=Quotas(max_requests=1, max_rows=2),
        known_replies={"s": "north"},
        current_day=3,
        horizon=3,
        name="late-pre",
    )
    plan = HarvestPlanner(late).solve()

    assert plan.feasible
    assert _packages(plan) == [("N", 3)]


def test_impossible_day_cap_is_reported_before_issuing():
    sheet = monthly_sheet()
    throttled = CollectionSheet(
        stations=sheet.stations,
        packages=sheet.packages,
        quotas=Quotas(max_requests=60, max_rows=150, default_per_day=10),
        announcements=sheet.announcements,
        known_replies={},
        current_day=1,
        horizon=14,
        name="throttled",
    )
    plan = HarvestPlanner(throttled).solve()

    assert not plan.feasible
    assert plan.diagnostics
    assert not plan.next_requests


def test_round_trip_sheet_and_ledger(tmp_path: Path):
    sheet = monthly_sheet()
    payload = sheet.to_dict()
    path = tmp_path / "sheet.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    reloaded = CollectionSheet.load(str(path))
    assert ScenarioSpace(reloaded).summary() == ScenarioSpace(sheet).summary()

    ledger = Ledger(sheet_name=sheet.name)
    ledger_path = tmp_path / "ledger.json"
    ledger.dump(str(ledger_path))
    assert Ledger.load(str(ledger_path)).to_dict() == ledger.to_dict()


def test_conflicting_announcement_replies_are_rejected():
    with pytest.raises(SheetError):
        CollectionSheet(
            stations={
                "a": Station(id="a", outcomes=("north", "south")),
                "b": Station(id="b", outcomes=("north", "south")),
            },
            packages={
                "p": Package(id="p", predicate={}, rows=frozenset(["1"])),
            },
            announcements=(ReviewAnnouncement("ab", ("a", "b")),),
            known_replies={"a": "north", "b": "south"},
        )


def test_download_args_are_ready_for_occurrences_download():
    plan = HarvestPlanner(two_slot_sheet()).solve()
    args = plan.next_requests[0].download_args()

    assert args["format"] == "DWCA"
    assert args["predicate"]["key"] == "OCCURRENCE_ID"
    assert set(args["predicate"]["values"]) == {"obs-1", "obs-4"}
