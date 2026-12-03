"""Exact minimum-announcement selection with the archive tie-break.

The global choice is a binary decision per numbered announcement, and an
announcement is atomic across every region it applies to.  The search is
decomposed along announcement/region coupling so that unrelated candidate
groups are never cross-multiplied and replayed as full calendars:

* announcements sharing a region are unioned into one component (this also
  joins the two regions of a cross-region announcement);
* components are independent: each component's regions and checks are solved
  separately; the global minimum is the union of the component minima and the
  global id-order tie-break follows from each component's lexicographically
  earliest minimum set;
* inside a component, cardinalities are tested ascending and subsets are
  enumerated in announcement-id order, so the first feasible subset is the
  minimum-cardinality, id-order-earliest answer.

If a component has no feasible subset, :func:`diagnose_conflicts` replays the
best-effort selections and emits date/source contradiction evidence.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .model import Announcement, Check, Instance
from .replay import RegionReplay, evaluate_check, replay_region


class _DSU:
    def __init__(self, n: int):
        self.parent = list(range(n))
        self.size = [1] * n

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.size[ra] < self.size[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        self.size[ra] += self.size[rb]


@dataclass
class ComponentSolution:
    component_index: int
    announcement_indices: tuple[int, ...]
    region_ids: tuple[str, ...]
    selected_indices: tuple[int, ...]
    selected_ids: tuple[str, ...]
    check_results: list[dict[str, Any]] = field(default_factory=list)
    replays: dict[str, RegionReplay] = field(default_factory=dict)


@dataclass
class SolveResult:
    feasible: bool
    selected_ids: list[str]
    components: list[ComponentSolution]
    check_results: list[dict[str, Any]]
    region_replays: dict[str, RegionReplay]
    conflicts: list[dict[str, Any]]
    tie_break_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "ok" if self.feasible else "conflict",
            "minimum_announcement_count": len(self.selected_ids),
            "selected_announcements": list(self.selected_ids),
            "tie_break": self.tie_break_note,
            "checks": self.check_results,
            "regions": {rid: replay.to_dict() for rid, replay in self.region_replays.items()},
            "conflicts": self.conflicts,
        }


def build_components(instance: Instance) -> list[dict[str, Any]]:
    announcements = instance.announcements
    n = len(announcements)
    dsu = _DSU(n)

    region_to_indices: dict[str, list[int]] = {}
    for i, announcement in enumerate(announcements):
        for rid in announcement.regions:
            region_to_indices.setdefault(rid, []).append(i)
    for indices in region_to_indices.values():
        for idx in indices[1:]:
            dsu.union(indices[0], idx)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(dsu.find(i), []).append(i)

    components: list[dict[str, Any]] = []
    for comp_index, indices in enumerate(sorted(groups.values(), key=lambda g: min(g))):
        indices = tuple(sorted(indices, key=lambda i: (announcements[i].order, announcements[i].aid)))
        region_ids = tuple(sorted({
            rid for i in indices for rid in announcements[i].regions
            if rid in instance.regions
        }))
        check_ids = [c for c in instance.checks if c.rid in region_ids]
        components.append({
            "index": comp_index,
            "indices": indices,
            "ids": tuple(announcements[i].aid for i in indices),
            "regions": region_ids,
            "checks": check_ids,
        })

    covered_checks = {id(c) for comp in components for c in comp["checks"]}
    fixed_checks = [c for c in instance.checks if id(c) not in covered_checks]
    fixed_regions = tuple(sorted({c.rid for c in fixed_checks if c.rid in instance.regions}))
    return components, fixed_checks, fixed_regions


def _evaluate_selection(
    instance: Instance,
    region_ids: tuple[str, ...],
    selected_ids: frozenset[str],
    checks: list[Check],
    cache: dict[tuple[str, frozenset[str]], RegionReplay] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, RegionReplay]]:
    replays: dict[str, RegionReplay] = {}
    results: list[dict[str, Any]] = []
    for rid in region_ids:
        if rid not in instance.regions:
            continue
        region = instance.regions[rid]
        key = (rid, selected_ids)
        if cache is not None and key in cache:
            replay = cache[key]
        else:
            replay = replay_region(region, selected_ids, instance=instance)
            if cache is not None:
                cache[key] = replay
        replays[rid] = replay
    for check in checks:
        if check.rid not in instance.regions:
            results.append({
                "cid": check.cid,
                "region": check.rid,
                "date": check.date.isoformat(),
                "expected_closed": check.closed,
                "expected_holder": check.holder,
                "actual_closed": None,
                "actual_holder": None,
                "closed_reason": "unknown-region",
                "status_ok": False,
                "holder_ok": False,
                "passed": False,
                "error": f"check references unknown region {check.rid!r}",
            })
            continue
        replay = replays[check.rid]
        results.append(evaluate_check(check, replay))
    return results, replays


def _subset_feasible(
    instance: Instance,
    component: dict[str, Any],
    combo_indices: tuple[int, ...],
    cache: dict[tuple[str, frozenset[str]], RegionReplay],
) -> tuple[bool, list[dict[str, Any]], dict[str, RegionReplay]]:
    announcements = instance.announcements
    selected_ids = frozenset(announcements[i].aid for i in combo_indices)
    results, replays = _evaluate_selection(
        instance, component["regions"], selected_ids, component["checks"], cache)
    return all(r["passed"] for r in results), results, replays


def solve_component(
    instance: Instance,
    component: dict[str, Any],
    cache: dict[tuple[str, frozenset[str]], RegionReplay],
) -> ComponentSolution | None:
    indices = component["indices"]
    n = len(indices)

    for size in range(n + 1):
        for combo in itertools.combinations(range(n), size):
            combo_indices = tuple(indices[pos] for pos in combo)
            feasible, results, replays = _subset_feasible(
                instance, component, combo_indices, cache)
            if feasible:
                selected_ids = tuple(instance.announcements[i].aid for i in combo_indices)
                return ComponentSolution(
                    component_index=component["index"],
                    announcement_indices=combo_indices,
                    region_ids=component["regions"],
                    selected_indices=combo_indices,
                    selected_ids=selected_ids,
                    check_results=results,
                    replays=replays,
                )
    return None


def _max_satisfaction_selection(
    instance: Instance,
    component: dict[str, Any],
    cache: dict[tuple[str, frozenset[str]], RegionReplay],
) -> tuple[tuple[int, ...], list[dict[str, Any]], dict[str, RegionReplay]]:
    indices = component["indices"]
    n = len(indices)
    best: tuple[int, ...] = ()
    best_score = -1
    best_results: list[dict[str, Any]] = []
    best_replays: dict[str, RegionReplay] = {}
    for size in range(n + 1):
        for combo in itertools.combinations(range(n), size):
            combo_indices = tuple(indices[pos] for pos in combo)
            _, results, replays = _subset_feasible(instance, component, combo_indices, cache)
            score = sum(r["passed"] for r in results)
            if score > best_score:
                best_score = score
                best = combo_indices
                best_results = results
                best_replays = replays
    return best, best_results, best_replays


def diagnose_conflicts(
    instance: Instance,
    components: list[dict[str, Any]],
    fixed_checks: list[Check],
    fixed_regions: tuple[str, ...],
    cache: dict[tuple[str, frozenset[str]], RegionReplay] | None = None,
) -> list[dict[str, Any]]:
    if cache is None:
        cache = {}
    evidence: list[dict[str, Any]] = []

    for component in components:
        solution = solve_component(instance, component, cache)
        if solution is not None:
            continue
        best_indices, results, replays = _max_satisfaction_selection(instance, component, cache)
        best_ids = [instance.announcements[i].aid for i in best_indices]
        for result in results:
            if result["passed"]:
                continue
            evidence.append({
                "type": "check_conflict",
                "component": component["ids"],
                "selection_attempt": best_ids,
                "check": {
                    "cid": result["cid"],
                    "region": result["region"],
                    "date": result["date"],
                    "expected_closed": result["expected_closed"],
                    "expected_holder": result["expected_holder"],
                },
                "actual": {
                    "closed": result["actual_closed"],
                    "holder": result["actual_holder"],
                    "state_source": result["closed_reason"],
                },
                "replayed_entries": [
                    entry.to_dict() if hasattr(entry, "to_dict") else entry
                    for entry in replays[result["region"]].entries_on(
                        date.fromisoformat(result["date"]))
                ],
                "message": (
                    f"签单 {result['region']} {result['date']} 要求 "
                    f"{'停办' if result['expected_closed'] else '营业'}"
                    + (f"且归属原假日 {result['expected_holder']}" if result["expected_holder"] else "")
                    + f"；在候选组合 {best_ids or '空集'} 下实际为 "
                    f"{'停办' if result['actual_closed'] else '营业'}（来源：{result['closed_reason']}），"
                    "该公告组不存在能同时满足全部已核条件的整条采用方案。"
                ),
            })

    fixed_results, fixed_replays = _evaluate_selection(
        instance, fixed_regions, frozenset(), fixed_checks, cache)
    for result in fixed_results:
        if result["passed"]:
            continue
        evidence.append({
            "type": "baseline_check_conflict",
            "check": {
                "cid": result["cid"],
                "region": result["region"],
                "date": result["date"],
                "expected_closed": result["expected_closed"],
                "expected_holder": result["expected_holder"],
            },
            "actual": {
                "closed": result["actual_closed"],
                "holder": result["actual_holder"],
                "state_source": result["closed_reason"],
            },
            "message": (
                f"无公告可影响的签单项 {result['region']} {result['date']} 与源历口径相冲："
                f"要求 {'停办' if result['expected_closed'] else '营业'}，"
                f"实际 {'停办' if result['actual_closed'] else '营业'}（{result['closed_reason']}）。"
            ),
        })

    evidence.extend(_cross_region_forced_conflict(instance, components, cache))
    return evidence


def _cross_region_forced_conflict(
    instance: Instance,
    components: list[dict[str, Any]],
    cache: dict[tuple[str, frozenset[str]], RegionReplay],
) -> list[dict[str, Any]]:
    """Detect the canonical cross-region atomicity contradiction.

    If one connected component is infeasible only because a cross-region
    announcement is forced by one region's checks but violates another
    region's check, record the forced chain as source evidence.
    """
    evidence: list[dict[str, Any]] = []
    for component in components:
        if solve_component(instance, component, cache) is not None:
            continue
        region_checks: dict[str, list[Check]] = {}
        for check in component["checks"]:
            region_checks.setdefault(check.rid, []).append(check)

        local_min: dict[str, tuple[tuple[str, ...], list[dict[str, Any]]]] = {}
        for rid, checks in region_checks.items():
            region = instance.regions[rid]
            local_component = {
                "indices": tuple(
                    i for i, a in enumerate(instance.announcements)
                    if rid in a.regions
                ),
                "regions": (rid,),
                "checks": checks,
                "ids": tuple(instance.announcements[i].aid for i in (
                    i for i, a in enumerate(instance.announcements) if rid in a.regions)),
                "index": -1,
            }
            solution = solve_component(instance, local_component, cache)
            if solution is not None:
                local_min[rid] = (solution.selected_ids, solution.check_results)

        for rid, (forced_ids, _results) in local_min.items():
            cross = [
                aid for aid in forced_ids
                if any(rid_other != rid for rid_other in instance.announcement_by_id()[aid].regions)
            ]
            for aid in cross:
                announcement = instance.announcement_by_id()[aid]
                for other_rid in announcement.regions:
                    if other_rid == rid or other_rid not in region_checks:
                        continue
                    selected = frozenset(forced_ids)
                    replay = replay_region(instance.regions[other_rid], selected, instance=instance)
                    for check in region_checks[other_rid]:
                        result = evaluate_check(check, replay)
                        if not result["passed"]:
                            evidence.append({
                                "type": "cross_region_atomic_conflict",
                                "forced_announcement": aid,
                                "forced_by_region": rid,
                                "forced_minimum_selection": list(forced_ids),
                                "violated_region": other_rid,
                                "check": {
                                    "cid": result["cid"],
                                    "date": result["date"],
                                    "expected_closed": result["expected_closed"],
                                    "expected_holder": result["expected_holder"],
                                },
                                "actual": {
                                    "closed": result["actual_closed"],
                                    "holder": result["actual_holder"],
                                    "state_source": result["closed_reason"],
                                },
                                "message": (
                                    f"公告 {aid} 同时适用于 {rid} 与 {other_rid}，必须整条采用或整条不采用；"
                                    f"{rid} 的已核条件要求最少采用 {list(forced_ids)}（含 {aid}），"
                                    f"但 {other_rid} 签单在 {result['date']} 要求 "
                                    f"{'停办' if result['expected_closed'] else '营业'}，"
                                    f"采用 {aid} 后该日实际为 "
                                    f"{'停办' if result['actual_closed'] else '营业'}（{result['closed_reason']}），"
                                    "两份签单没有共同解释。"
                                ),
                            })
    return evidence


def solve_instance(instance: Instance) -> SolveResult:
    components, fixed_checks, fixed_regions = build_components(instance)
    cache: dict[tuple[str, frozenset[str]], RegionReplay] = {}

    component_solutions: list[ComponentSolution] = []
    conflicts: list[dict[str, Any]] = []
    all_check_results: list[dict[str, Any]] = []
    region_replays: dict[str, RegionReplay] = {}

    feasible = True
    selected_ids: list[str] = []

    for component in components:
        solution = solve_component(instance, component, cache)
        if solution is None:
            feasible = False
            _best_indices, best_results, best_replays = _max_satisfaction_selection(
                instance, component, cache)
            all_check_results.extend(best_results)
            region_replays.update(best_replays)
            continue
        component_solutions.append(solution)
        selected_ids.extend(solution.selected_ids)
        all_check_results.extend(solution.check_results)
        region_replays.update(solution.replays)

    fixed_results, fixed_replays = _evaluate_selection(
        instance, fixed_regions, frozenset(), fixed_checks, cache)
    all_check_results.extend(fixed_results)
    region_replays.update(fixed_replays)
    if not all(r["passed"] for r in fixed_results):
        feasible = False

    selected_ids.sort(key=lambda aid: (instance.announcement_by_id()[aid].order, aid))

    if not feasible:
        conflicts = diagnose_conflicts(instance, components, fixed_checks, fixed_regions, cache)
        note = "No announcement set satisfies every signed check; conflict evidence produced."
        return SolveResult(
            feasible=False,
            selected_ids=[],
            components=component_solutions,
            check_results=all_check_results,
            region_replays=region_replays,
            conflicts=conflicts,
            tie_break_note=note,
        )

    tie_note = (
        "Minimum cardinality first; among equal-size solutions the tuple with the "
        "earliest announcement ids in archive numbering order is selected."
    )
    return SolveResult(
        feasible=True,
        selected_ids=selected_ids,
        components=component_solutions,
        check_results=all_check_results,
        region_replays=region_replays,
        conflicts=[],
        tie_break_note=tie_note,
    )
