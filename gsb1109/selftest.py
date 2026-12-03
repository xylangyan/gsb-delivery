"""Built-in replay checks based on the worked example in the task prompt.

These assertions are the acceptance oracle supplied by the prompt itself:
the 2025-01-04/05 A/B calendar, the two 6th/7th fixed closures and the four
adoption scenarios, the signed outcome (8th=A, 9th=B -> both drafts), the
cross-region no-common-explanation conflict, the id-order tie-break, and the
cancel-makeup cascade.  Every replay goes through the holidays library's
original ``_get_next_workday``.
"""

from __future__ import annotations

from datetime import date

from .model import normalize_instance
from .replay import replay_region
from .solver import solve_instance


def canonical_solved_instance() -> dict:
    return {
        "title": "GSB1109 prompt worked example (solvable)",
        "year": 2025,
        "regions": [
            {
                "id": "LOCAL",
                "name": "本机原历",
                "year": 2025,
                "weekend": ["sat", "sun"],
                "holidays": [
                    {"id": "A", "date": "2025-01-04", "order": 1, "name": "A"},
                    {"id": "B", "date": "2025-01-05", "order": 2, "name": "B"},
                ],
            }
        ],
        "announcements": [
            {"id": "D1", "order": 1, "kind": "closure", "regions": ["LOCAL"],
             "date": "2025-01-06", "name": "草案一：1月6日固定停办"},
            {"id": "D2", "order": 2, "kind": "closure", "regions": ["LOCAL"],
             "date": "2025-01-07", "name": "草案二：1月7日固定停办"},
        ],
        "checks": [
            {"id": "T1", "region": "LOCAL", "date": "2025-01-08",
             "closed": True, "holder": "A"},
            {"id": "T2", "region": "LOCAL", "date": "2025-01-09",
             "closed": True, "holder": "B"},
        ],
    }


def canonical_conflict_instance() -> dict:
    data = canonical_solved_instance()
    data["title"] = "GSB1109 prompt cross-region conflict"
    data["announcements"][0]["regions"] = ["LOCAL", "OTHER"]
    data["regions"].append({
        "id": "OTHER",
        "name": "另一地区（无周末假日）",
        "year": 2025,
        "weekend": ["sat", "sun"],
        "holidays": [],
    })
    data["checks"].append(
        {"id": "T3", "region": "OTHER", "date": "2025-01-06", "closed": False,
         "note": "签单确认6日营业"})
    return data


def tie_break_instance() -> dict:
    return {
        "regions": [{
            "id": "TIE", "year": 2025, "weekend": ["sat", "sun"],
            "holidays": [
                {"id": "A", "date": "2025-01-04", "order": 1},
                {"id": "B", "date": "2025-01-05", "order": 2},
            ],
        }],
        "announcements": [
            {"id": "E1", "order": 1, "kind": "closure", "regions": ["TIE"],
             "date": "2025-01-06"},
            {"id": "E2", "order": 2, "kind": "closure", "regions": ["TIE"],
             "date": "2025-01-06"},
        ],
        "checks": [
            {"id": "K1", "region": "TIE", "date": "2025-01-07",
             "closed": True, "holder": "A"},
        ],
    }


def cancel_cascade_instance() -> dict:
    return {
        "regions": [{
            "id": "CAN", "year": 2025, "weekend": ["sat", "sun"],
            "holidays": [
                {"id": "C", "date": "2025-01-04", "order": 1},
                {"id": "D", "date": "2025-01-05", "order": 2},
            ],
        }],
        "announcements": [
            {"id": "X1", "order": 1, "kind": "cancel_makeup",
             "regions": ["CAN"], "target": "C"},
        ],
        "checks": [],
    }


def cross_region_positive_instance() -> dict:
    return {
        "regions": [
            {"id": "R1", "year": 2025, "weekend": ["sat", "sun"],
             "holidays": [{"id": "A", "date": "2025-01-04", "order": 1}]},
            {"id": "R2", "year": 2025, "weekend": ["sat", "sun"], "holidays": []},
        ],
        "announcements": [
            {"id": "X", "order": 1, "kind": "closure",
             "regions": ["R1", "R2"], "date": "2025-01-06"},
        ],
        "checks": [
            {"id": "P1", "region": "R1", "date": "2025-01-07",
             "closed": True, "holder": "A"},
            {"id": "P2", "region": "R2", "date": "2025-01-06", "closed": True},
        ],
    }


def run_selftest() -> list[str]:
    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            failures.append(message)

    solved = normalize_instance(canonical_solved_instance())
    local = solved.regions["LOCAL"]

    expected_scenarios = {
        frozenset(): (date(2025, 1, 6), date(2025, 1, 7)),
        frozenset({"D1"}): (date(2025, 1, 7), date(2025, 1, 8)),
        frozenset({"D2"}): (date(2025, 1, 6), date(2025, 1, 8)),
        frozenset({"D1", "D2"}): (date(2025, 1, 8), date(2025, 1, 9)),
    }
    for selected, (expected_a, expected_b) in expected_scenarios.items():
        replay = replay_region(local, selected, instance=solved)
        check(replay.makeup_of.get("A") == expected_a,
              f"scenario {sorted(selected)}: A={replay.makeup_of.get('A')} != {expected_a}")
        check(replay.makeup_of.get("B") == expected_b,
              f"scenario {sorted(selected)}: B={replay.makeup_of.get('B')} != {expected_b}")

    result = solve_instance(solved)
    check(result.feasible, "canonical solved instance should be feasible")
    check(result.selected_ids == ["D1", "D2"],
          f"canonical selection should be ['D1','D2'], got {result.selected_ids}")
    check(all(r["passed"] for r in result.check_results), "all canonical checks should pass")
    final_local = result.region_replays["LOCAL"]
    check(final_local.makeup_of["A"] == date(2025, 1, 8), "final A effective date 2025-01-08")
    check(final_local.makeup_of["B"] == date(2025, 1, 9), "final B effective date 2025-01-09")
    check(final_local.makeup_holder_on(date(2025, 1, 8)) == "A", "Jan 8 holder is A")
    check(final_local.makeup_holder_on(date(2025, 1, 9)) == "B", "Jan 9 holder is B")

    conflict = normalize_instance(canonical_conflict_instance())
    conflict_result = solve_instance(conflict)
    check(not conflict_result.feasible, "cross-region conflict instance must be infeasible")
    cross_evidence = [e for e in conflict_result.conflicts
                      if e["type"] == "cross_region_atomic_conflict"]
    check(bool(cross_evidence), "conflict diagnosis must include cross-region atomic evidence")
    if cross_evidence:
        evidence = cross_evidence[0]
        check(evidence["forced_announcement"] == "D1", "conflict evidence names D1")
        check(evidence["violated_region"] == "OTHER", "conflict evidence names OTHER")
        check(evidence["check"]["date"] == "2025-01-06", "conflict date is 2025-01-06")
        check(evidence["actual"]["closed"] is True, "D1 makes OTHER Jan 6 closed")

    tie = solve_instance(normalize_instance(tie_break_instance()))
    check(tie.feasible and tie.selected_ids == ["E1"],
          f"tie-break should pick E1, got {tie.selected_ids}")

    cancel = normalize_instance(cancel_cascade_instance())
    cancel_replay = replay_region(cancel.regions["CAN"], frozenset({"X1"}), instance=cancel)
    check("C" in cancel_replay.cancelled, "C makeup cancelled")
    check("C" not in cancel_replay.makeup_of, "C has no makeup date")
    check(cancel_replay.makeup_of.get("D") == date(2025, 1, 6),
          f"after C cancellation D should take Jan 6, got {cancel_replay.makeup_of.get('D')}")
    check(any(e.kind == "original" and e.eid == "C" and e.date == date(2025, 1, 4)
              for e in cancel_replay.entries), "cancelled holiday's original day is retained")

    positive_cross = solve_instance(normalize_instance(cross_region_positive_instance()))
    check(positive_cross.feasible and positive_cross.selected_ids == ["X"],
          f"positive cross-region case should select X, got {positive_cross.selected_ids}")
    r2_replay = positive_cross.region_replays["R2"]
    check(r2_replay.is_closed(date(2025, 1, 6)), "R2 Jan 6 closed by shared X")

    return failures
