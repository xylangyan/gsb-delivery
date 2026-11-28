"""Robust, contingent harvest planning.

The planner solves a finite-horizon minimax problem over review outcomes.

* A request may only be issued once the replies that authorise it have been
  received.  Pending replies are revealed at the start of their review day,
  before any request is issued that day.
* Every possible continuation must still meet all remaining deadlines within
  the request and row quotas.  The objectives are lexicographic:

  1. lowest worst-case total number of requests,
  2. then lowest worst-case total number of billed rows,
  3. then the earliest issuance (as a stable tie-break).

The plan is built per connected component of stations; components are
independent, so a 24-station sheet never expands its full ``2**24`` reply
product.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .model import CollectionSheet, Package, SheetError
from .scenarios import Component, ScenarioSpace, TooManyScenarios

INF = 10**9


def _add(left: Tuple[int, int, int], right: Tuple[int, int, int]) -> Tuple[int, int, int]:
    return (left[0] + right[0], left[1] + right[1], left[2] + right[2])


def _max_score(
    left: Tuple[int, int, int], right: Tuple[int, int, int]
) -> Tuple[int, int, int]:
    return (
        max(left[0], right[0]),
        max(left[1], right[1]),
        max(left[2], right[2]),
    )


ZERO = (0, 0, 0)


@dataclass(frozen=True)
class PlannedRequest:
    package: str
    day: int
    predicate: Any
    format: str
    rows: int
    fields: Tuple[str, ...] = ()
    stations: Tuple[str, ...] = ()
    reason: str = ""

    def download_args(self) -> Dict[str, Any]:
        return {"predicate": self.predicate, "format": self.format}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "package": self.package,
            "day": self.day,
            "predicate": self.predicate,
            "format": self.format,
            "rows": self.rows,
            "fields": list(self.fields),
            "stations": list(self.stations),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PlanStep:
    day: int
    packages: Tuple[str, ...]
    condition: Mapping[str, str]
    requests: Tuple[PlannedRequest, ...]
    row_cost: int
    component: str = ""
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "day": self.day,
            "packages": list(self.packages),
            "condition": dict(self.condition),
            "requests": [r.to_dict() for r in self.requests],
            "row_cost": self.row_cost,
            "component": self.component,
            "note": self.note,
        }


@dataclass(frozen=True)
class ScenarioReport:
    replies: Mapping[str, str]
    requests: Tuple[PlannedRequest, ...]
    rows: int
    satisfied: bool
    component: str = ""
    condition: Mapping[str, str] = field(default_factory=dict)
    missing: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "component": self.component,
            "replies": dict(self.replies),
            "condition": dict(self.condition),
            "requests": [r.to_dict() for r in self.requests],
            "rows": self.rows,
            "satisfied": self.satisfied,
            "missing": list(self.missing),
        }


@dataclass
class Plan:
    sheet: CollectionSheet
    steps: Tuple[PlanStep, ...] = ()
    scenarios: Tuple[ScenarioReport, ...] = ()
    next_requests: Tuple[PlannedRequest, ...] = ()
    worst_case_requests: int = 0
    worst_case_rows: int = 0
    feasible: bool = True
    diagnostics: Tuple[str, ...] = ()
    component_summary: Tuple[Mapping[str, Any], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "feasible": self.feasible,
            "worst_case_requests": self.worst_case_requests,
            "worst_case_rows": self.worst_case_rows,
            "next_requests": [r.to_dict() for r in self.next_requests],
            "steps": [s.to_dict() for s in self.steps],
            "scenarios": [s.to_dict() for s in self.scenarios],
            "diagnostics": list(self.diagnostics),
            "components": list(self.component_summary),
        }


class Infeasible(SheetError):
    """Raised when no policy can guarantee every permitted reply."""

    def __init__(self, message: str, plan: Optional[Plan] = None) -> None:
        super().__init__(message)
        self.plan = plan


@dataclass(frozen=True)
class _PolicyNode:
    day: int
    action: Tuple[str, ...]
    children: Tuple[Tuple[Tuple[Tuple[str, str], ...], "_PolicyNode"], ...] = ()
    leaf: bool = False


def _walk(
    node: _PolicyNode,
    condition: Mapping[str, str],
    requests: Tuple[PlannedRequest, ...],
    rows: int,
    steps: List[PlanStep],
    leads: List[Tuple[Mapping[str, str], Tuple[PlannedRequest, ...], int, bool]],
    packages: Mapping[str, Package],
    component: str,
) -> None:
    new_requests = requests
    new_rows = rows
    if node.action:
        made = tuple(
            PlannedRequest(
                package=pid,
                day=node.day,
                predicate=packages[pid].predicate,
                format=packages[pid].format,
                rows=packages[pid].row_cost,
                fields=tuple(sorted(packages[pid].fields)),
                stations=tuple(sorted(packages[pid].stations)),
                reason=packages[pid].label,
            )
            for pid in node.action
        )
        step_rows = sum(request.rows for request in made)
        steps.append(
            PlanStep(
                day=node.day,
                packages=node.action,
                condition=dict(condition),
                requests=made,
                row_cost=step_rows,
                component=component,
            )
        )
        new_requests = requests + made
        new_rows = rows + step_rows
    if node.leaf or not node.children:
        leads.append((dict(condition), new_requests, new_rows, node.leaf))
        return
    for revealed, child in node.children:
        child_condition = dict(condition)
        child_condition.update(dict(revealed))
        _walk(
            child,
            child_condition,
            new_requests,
            new_rows,
            steps,
            leads,
            packages,
            component,
        )


@dataclass(frozen=True)
class _Candidate:
    requests: int
    rows: int
    profile: Tuple[int, ...]
    policy: _PolicyNode
    component: str = ""
    stations: Tuple[str, ...] = ()


def _better(candidate: Tuple[int, int, int], best: Tuple[int, int, int]) -> bool:
    return candidate < best


def _earliest_action(node: _PolicyNode, current_day: int) -> Tuple[int, Tuple[str, ...]]:
    """First request set every pending branch agrees on, with its real day."""

    if node.day < current_day:
        if node.leaf or not node.children:
            return (INF, tuple())
        candidates = [
            _earliest_action(child, current_day) for _, child in node.children
        ]
        candidates = [item for item in candidates if item[1]]
        if not candidates:
            return (INF, tuple())
        days = {item[0] for item in candidates}
        actions = {item[1] for item in candidates}
        if len(days) == 1 and len(actions) == 1:
            return candidates[0]
        return min(candidates)

    if node.action:
        return (node.day, tuple(node.action))
    if node.leaf or not node.children:
        return (INF, tuple())
    candidates = [_earliest_action(child, current_day) for _, child in node.children]
    candidates = [item for item in candidates if item[1]]
    if not candidates:
        return (INF, tuple())
    actions = {item[1] for item in candidates}
    days = {item[0] for item in candidates}
    if len(actions) == 1 and len(days) == 1:
        return candidates[0]
    return (INF, tuple())


def _profile(node: _PolicyNode, horizon: int, current_day: int) -> Tuple[int, ...]:
    width = max(1, horizon - current_day + 1)
    counts: List[int] = [0] * width

    def visit(n: _PolicyNode) -> None:
        if n.action:
            index = min(width - 1, max(0, n.day - current_day))
            counts[index] = max(counts[index], len(n.action))
        for _, child in n.children:
            visit(child)

    visit(node)
    return tuple(counts)


def _dominates(left: _Candidate, right: _Candidate) -> bool:
    if left.requests > right.requests or left.rows > right.rows:
        return False
    return all(a <= b for a, b in zip(left.profile, right.profile))


def _prune(candidates: Iterable[_Candidate]) -> List[_Candidate]:
    ordered = sorted(candidates, key=lambda c: (c.requests, c.rows, c.profile))
    kept: List[_Candidate] = []
    for candidate in ordered:
        if any(_dominates(existing, candidate) for existing in kept):
            continue
        kept = [existing for existing in kept if not _dominates(candidate, existing)]
        kept.append(candidate)
    return kept


class _ComponentSolver:
    def __init__(
        self,
        sheet: CollectionSheet,
        component: Component,
        day_cap: Optional[int] = None,
    ) -> None:
        self.sheet = sheet
        self.component = component
        self.day_cap = day_cap
        self.packages = {
            pid: sheet.packages[pid]
            for pid in component.package_ids
            if pid in sheet.packages
        }
        self.already_issued = {
            pid: day for pid, day in sheet.issued.items() if pid in self.packages
        }
        self.issuable = tuple(
            sorted(pid for pid in self.packages if pid not in self.already_issued)
        )
        self.groups = component.groups
        self.stations = {
            sid: sheet.stations[sid]
            for sid in component.stations
            if sid in sheet.stations
        }
        self.requirements = [
            req for station in self.stations.values() for req in station.requirements
        ]
        self.initial_known = self._initial_known()
        self.horizon = max(
            [sheet.horizon]
            + [max(sheet.current_day, group.review_day) for group in self.groups]
        )
        self._memo: Dict[Tuple[Any, ...], Tuple[Tuple[int, int, int], Optional[_PolicyNode]]] = {}

    def _initial_known(self) -> Tuple[Optional[str], ...]:
        known = self.sheet.effective_known()
        values: List[Optional[str]] = []
        for group in self.groups:
            present = {known[s] for s in group.stations if s in known}
            if len(present) > 1:
                raise SheetError(f"conflicting known replies for group {group.id!r}")
            values.append(present.pop() if present else None)
        return tuple(values)

    def _known_map(self, known: Tuple[Optional[str], ...]) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for group, value in zip(self.groups, known):
            if value is not None:
                for station in group.stations:
                    out[station] = value
        return out

    def _reveal_day(self, index: int) -> int:
        return max(self.groups[index].review_day, self.sheet.current_day)

    def _authorized(self, pid: str, known_map: Mapping[str, str], day: int) -> bool:
        return self.packages[pid].authorized(known_map, day, self.stations)

    def _package_relevant(self, pkg: Package, day: int) -> bool:
        for req in self.requirements:
            for station_id in pkg.stations:
                station = self.stations.get(station_id)
                if station is None:
                    continue
                for outcome in station.outcomes:
                    if req.outcomes is not None and outcome not in req.outcomes:
                        continue
                    if pkg.covers(req, outcome, day):
                        return True
        return False

    def _actions(
        self,
        day: int,
        known: Tuple[Optional[str], ...],
        issued: Mapping[str, int],
        remaining: int,
    ) -> List[Tuple[str, ...]]:
        known_map = self._known_map(known)
        candidates = [
            pid
            for pid in self.issuable
            if pid not in issued
            and self._authorized(pid, known_map, day)
            and self._package_relevant(self.packages[pid], day)
        ]
        cap = remaining
        if self.day_cap is not None:
            cap = min(cap, self.day_cap)
        cap = min(cap, len(candidates))
        actions: List[Tuple[str, ...]] = [tuple()]
        if cap == 0:
            return actions
        for size in range(1, cap + 1):
            for combo in itertools.combinations(candidates, size):
                actions.append(tuple(sorted(combo)))
        return actions

    def _pending_reveals(
        self, day: int, known: Tuple[Optional[str], ...]
    ) -> Optional[List[Tuple[Tuple[Tuple[str, str], ...], Tuple[Optional[str], ...]]]]:
        indexes = []
        domains = []
        for index, group in enumerate(self.groups):
            if known[index] is None and self._reveal_day(index) <= day:
                indexes.append(index)
                domains.append(group.domain)
        if not indexes:
            return None
        children = []
        for values in itertools.product(*domains):
            updated = list(known)
            revealed = []
            for index, value in zip(indexes, values):
                updated[index] = value
                for station_id in self.groups[index].stations:
                    revealed.append((station_id, value))
            children.append((tuple(revealed), tuple(updated)))
        return children

    def _requirements_met(
        self,
        known: Tuple[Optional[str], ...],
        issued: Mapping[str, int],
    ) -> Tuple[bool, Tuple[str, ...]]:
        known_map = self._known_map(known)
        missing = []
        for station in self.stations.values():
            outcome = known_map.get(station.id)
            if outcome is None:
                return False, (f"{station.id}: reply unknown",)
            for req in station.requirements:
                if not req.applies_to(outcome):
                    continue
                ok = False
                for pid, day in issued.items():
                    pkg = self.packages.get(pid)
                    if pkg is not None and pkg.covers(req, outcome, day):
                        ok = True
                        break
                if not ok:
                    missing.append(
                        f"{station.id}:{req.label or ','.join(sorted(req.rows))}"
                        f"/{req.field}/day{req.deadline}"
                    )
        return not missing, tuple(missing)

    def solve(
        self,
        day: int,
        known: Tuple[Optional[str], ...],
        issued: Mapping[str, int],
        remaining: int,
    ) -> Tuple[Tuple[int, int, int], Optional[_PolicyNode]]:
        key = (day, known, tuple(sorted(issued.items())), remaining)
        cached = self._memo.get(key)
        if cached is not None:
            return cached

        if day > self.horizon:
            ok, _missing = self._requirements_met(known, issued)
            if ok:
                result: Tuple[Tuple[int, int, int], Optional[_PolicyNode]] = (
                    ZERO,
                    _PolicyNode(day=day, action=(), leaf=True),
                )
            else:
                result = ((INF, INF, INF), None)
            self._memo[key] = result
            return result

        pending = self._pending_reveals(day, known)
        if pending is not None:
            worst = ZERO
            children = []
            feasible = True
            for revealed, updated_known in pending:
                score, node = self.solve(day, updated_known, issued, remaining)
                if node is None:
                    feasible = False
                    break
                worst = _max_score(worst, score)
                children.append((revealed, node))
            if not feasible:
                result = ((INF, INF, INF), None)
            else:
                result = (worst, _PolicyNode(day=day, action=(), children=tuple(children)))
            self._memo[key] = result
            return result

        best_score = (INF, INF, INF)
        best_node: Optional[_PolicyNode] = None
        for action in self._actions(day, known, issued, remaining):
            new_issued = dict(issued)
            for pid in action:
                new_issued[pid] = day
            action_rows = sum(self.packages[pid].row_cost for pid in action)
            score, node = self.solve(day + 1, known, new_issued, remaining - len(action))
            if node is None:
                continue
            delay = len(action) * (day - self.sheet.current_day)
            candidate_score = (
                len(action) + score[0],
                action_rows + score[1],
                delay + score[2],
            )
            if _better(candidate_score, best_score):
                best_score = candidate_score
                best_node = _PolicyNode(
                    day=day, action=action, children=((tuple(), node),)
                )

        result = (best_score, best_node)
        self._memo[key] = result
        return result

    def best_policy(self, budget: int) -> Tuple[Tuple[int, int, int], Optional[_PolicyNode]]:
        return self.solve(
            self.sheet.current_day,
            self.initial_known,
            dict(self.already_issued),
            budget,
        )


class HarvestPlanner:
    """Turn a collection sheet into a robust contingent download plan."""

    def __init__(
        self,
        sheet: CollectionSheet,
        scenario_limit: int = 65536,
        component_scenario_limit: int = 4096,
    ) -> None:
        self.sheet = sheet
        self.space = ScenarioSpace(sheet)
        self.scenario_limit = scenario_limit
        self.component_scenario_limit = component_scenario_limit
        self._check_scenarios()

    def _check_scenarios(self) -> None:
        for component in self.space.components:
            if component.scenario_count > self.component_scenario_limit:
                raise TooManyScenarios(
                    f"component {component.id!r} has {component.scenario_count} "
                    f"review combinations; split the announcement or raise the limit"
                )

    def _request_budget(self) -> int:
        if self.sheet.quotas.max_requests is not None:
            return int(self.sheet.quotas.max_requests)
        return max(1, sum(len(component.package_ids) for component in self.space.components))

    def _component_candidates(
        self, component: Component
    ) -> Tuple[List[_Candidate], List[str]]:
        solver = _ComponentSolver(self.sheet, component, self.sheet.quotas.default_per_day)
        candidates: List[_Candidate] = []
        diagnostics: List[str] = []
        budget = min(self._request_budget(), len(solver.issuable))
        seen = set()
        for allowance in range(0, budget + 1):
            score, policy = solver.best_policy(allowance)
            if policy is None:
                continue
            requests, rows, _delay = score
            if self.sheet.quotas.max_rows is not None and rows > self.sheet.quotas.max_rows:
                continue
            profile = _profile(policy, self.sheet.horizon, self.sheet.current_day)
            key = (requests, rows, profile)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                _Candidate(
                    requests=requests,
                    rows=rows,
                    profile=profile,
                    policy=policy,
                    component=component.id,
                    stations=component.stations,
                )
            )
        if not candidates:
            diagnostics.append(self._component_reason(component, solver))
        return _prune(candidates), diagnostics

    def _component_reason(self, component: Component, solver: _ComponentSolver) -> str:
        base = f"component {component.id!r} ({','.join(component.stations)})"
        probe = _ComponentSolver(self.sheet, component, self.sheet.quotas.default_per_day)
        relaxed, relaxed_policy = probe.best_policy(len(probe.issuable))
        if relaxed_policy is not None:
            return (
                f"{base} needs {relaxed[1]} rows, above the batch row quota "
                f"of {self.sheet.quotas.max_rows}"
            )
        for allowance in range(0, len(probe.issuable) + 1):
            score, policy = probe.best_policy(allowance)
            if policy is not None:
                return (
                    f"{base} cannot stay within {allowance} requests; it needs "
                    f"{score[0]}"
                )
        missing = self._earliest_deadline_probe(solver)
        if missing:
            return f"{base} cannot meet {missing} even with every permitted package"
        return f"{base} has no authorised package that covers its requirements"

    def _earliest_deadline_probe(self, solver: _ComponentSolver) -> str:
        for requirement in sorted(
            solver.requirements, key=lambda req: (req.deadline, req.station)
        ):
            for outcome in solver.stations[requirement.station].outcomes:
                if not requirement.applies_to(outcome):
                    continue
                candidates = [
                    (pid, day)
                    for pid, day in solver.already_issued.items()
                    if solver.packages[pid].covers(requirement, outcome, day)
                ]
                for pid in solver.issuable:
                    package = solver.packages[pid]
                    if not package.serves(requirement.station, outcome):
                        continue
                    if requirement.field not in package.fields:
                        continue
                    if not requirement.rows.issubset(package.rows):
                        continue
                    if package.earliest_day(solver.stations, {requirement.station: outcome}) > requirement.deadline:
                        continue
                    candidates.append((pid, requirement.deadline))
                if not candidates:
                    return (
                        f"{requirement.station}'s {requirement.field} for rows "
                        f"{','.join(sorted(requirement.rows))} by day "
                        f"{requirement.deadline} ({outcome})"
                    )
        return ""

    def solve(
        self,
        ledger: Optional[Any] = None,
        known: Optional[Mapping[str, str]] = None,
        day: Optional[int] = None,
    ) -> Plan:
        sheet = self.sheet
        if known or day is not None:
            sheet = sheet.with_replies(known or {}, current_day=day)
        if ledger is not None and getattr(ledger, "issued", None):
            sheet = self._apply_ledger(sheet, ledger)
        elif ledger is not None:
            sheet = sheet.with_replies(ledger.replies, current_day=ledger.current_day_for(sheet))
        planner = HarvestPlanner(
            sheet,
            scenario_limit=self.scenario_limit,
            component_scenario_limit=self.component_scenario_limit,
        )
        return planner._solve_clean()

    def _apply_ledger(self, sheet: CollectionSheet, ledger: Any) -> CollectionSheet:
        attached = dict(sheet.issued)
        for record in ledger.issued:
            attached.setdefault(record.package, record.day)
        return CollectionSheet(
            stations=sheet.stations,
            packages=sheet.packages,
            quotas=ledger.remaining(sheet.quotas),
            announcements=sheet.announcements,
            known_replies=dict(sheet.known_replies, **ledger.replies),
            issued=attached,
            current_day=ledger.current_day_for(sheet),
            horizon=sheet.horizon,
            name=sheet.name,
            source=sheet.source,
        )

    def _solve_clean(self) -> Plan:
        sheet = self.sheet
        candidate_sets: List[List[_Candidate]] = []
        diagnostics: List[str] = []
        for component in self.space.components:
            candidates, notes = self._component_candidates(component)
            diagnostics.extend(notes)
            candidate_sets.append(candidates)

        if any(not candidates for candidates in candidate_sets):
            return self._infeasible_plan(tuple(diagnostics))

        combination, profile, requests, rows = self._combine(candidate_sets)
        if combination is None:
            diagnostics.extend(self._quota_diagnostics(candidate_sets))
            return self._infeasible_plan(tuple(diagnostics))

        attached = [
            PlannedRequest(
                package=pid,
                day=day,
                predicate=sheet.packages[pid].predicate,
                format=sheet.packages[pid].format,
                rows=sheet.packages[pid].row_cost,
                fields=tuple(sorted(sheet.packages[pid].fields)),
                stations=tuple(sorted(sheet.packages[pid].stations)),
                reason=sheet.packages[pid].label,
            )
            for pid, day in sorted(sheet.issued.items())
            if pid in sheet.packages
        ]
        attached_rows = sum(request.rows for request in attached)

        steps: List[PlanStep] = []
        scenarios: List[ScenarioReport] = []
        initial_replies = sheet.effective_known()
        for candidate in combination:
            leads: List[
                Tuple[Mapping[str, str], Tuple[PlannedRequest, ...], int, bool]
            ] = []
            _walk(
                candidate.policy,
                dict(initial_replies),
                tuple(),
                0,
                steps,
                leads,
                sheet.packages,
                candidate.component,
            )
            for condition, made, made_rows, complete in leads:
                all_requests = tuple(attached) + made
                missing = self._missing_for_scenario(
                    condition, all_requests, candidate.stations
                )
                scenarios.append(
                    ScenarioReport(
                        replies=dict(condition),
                        requests=all_requests,
                        rows=made_rows + attached_rows,
                        satisfied=complete and not missing,
                        component=candidate.component,
                        condition=dict(condition),
                        missing=missing,
                    )
                )

        steps.sort(key=lambda s: (s.day, s.component, tuple(sorted(s.condition.items()))))
        scenarios.sort(
            key=lambda s: (s.component, tuple(sorted(s.condition.items())))
        )

        next_requests: List[PlannedRequest] = []
        for candidate in combination:
            action_day, action = _earliest_action(candidate.policy, sheet.current_day)
            for pid in action:
                next_requests.append(
                    PlannedRequest(
                        package=pid,
                        day=action_day,
                        predicate=sheet.packages[pid].predicate,
                        format=sheet.packages[pid].format,
                        rows=sheet.packages[pid].row_cost,
                        fields=tuple(sorted(sheet.packages[pid].fields)),
                        stations=tuple(sorted(sheet.packages[pid].stations)),
                        reason=sheet.packages[pid].label,
                    )
                )
        next_requests.sort(key=lambda r: r.package)

        feasible = all(report.satisfied for report in scenarios)
        if not feasible:
            diagnostics.extend(self._unsatisfied_diagnostics(scenarios))
        return Plan(
            sheet=sheet,
            steps=tuple(steps),
            scenarios=tuple(scenarios),
            next_requests=tuple(next_requests),
            worst_case_requests=requests + len(attached),
            worst_case_rows=rows + attached_rows,
            feasible=feasible,
            diagnostics=tuple(diagnostics),
            component_summary=tuple(self.space.summary()["components"]),
        )

    def _combine(
        self, candidate_sets: Sequence[Sequence[_Candidate]]
    ) -> Tuple[Optional[List[_Candidate]], Tuple[int, ...], int, int]:
        current_day = self.sheet.current_day
        horizon = self.sheet.horizon
        width = max(1, horizon - current_day + 1)
        caps = [
            self.sheet.quotas.day_cap(day)
            if self.sheet.quotas.day_cap(day) is not None
            else INF
            for day in range(current_day, horizon + 1)
        ]
        if len(caps) < width:
            caps.extend([INF] * (width - len(caps)))

        issued_profile = [0] * width
        for day in self.sheet.issued.values():
            index = day - current_day
            if 0 <= index < width:
                issued_profile[index] += 1
        frontier: Dict[Tuple[int, Tuple[int, ...]], Tuple[int, List[_Candidate]]] = {
            (0, tuple(issued_profile)): (0, [])
        }

        for candidates in candidate_sets:
            updated: Dict[Tuple[int, Tuple[int, ...]], Tuple[int, List[_Candidate]]] = {}
            for (requests_used, profile), (rows_used, chosen) in frontier.items():
                for candidate in candidates:
                    new_requests = requests_used + candidate.requests
                    if (
                        self.sheet.quotas.max_requests is not None
                        and new_requests > self.sheet.quotas.max_requests
                    ):
                        continue
                    new_rows = rows_used + candidate.rows
                    if (
                        self.sheet.quotas.max_rows is not None
                        and new_rows > self.sheet.quotas.max_rows
                    ):
                        continue
                    new_profile = tuple(
                        a + b for a, b in zip(profile, candidate.profile)
                    )
                    if any(value > cap for value, cap in zip(new_profile, caps)):
                        continue
                    key = (new_requests, new_profile)
                    previous = updated.get(key)
                    if previous is None or new_rows < previous[0]:
                        updated[key] = (new_rows, chosen + [candidate])
            if not updated:
                return None, tuple(), INF, INF
            frontier = self._prune_frontier(updated)
            if not frontier:
                return None, tuple(), INF, INF

        best_key = min(frontier, key=lambda k: (k[0], frontier[k][0]))
        rows, chosen = frontier[best_key]
        return chosen, best_key[1], best_key[0], rows

    def _prune_frontier(
        self,
        frontier: Dict[Tuple[int, Tuple[int, ...]], Tuple[int, List[_Candidate]]],
    ) -> Dict[Tuple[int, Tuple[int, ...]], Tuple[int, List[_Candidate]]]:
        items = sorted(frontier.items(), key=lambda item: (item[0][0], item[1][0]))
        kept: Dict[Tuple[int, Tuple[int, ...]], Tuple[int, List[_Candidate]]] = {}
        kept_index: List[Tuple[int, Tuple[int, ...], int]] = []
        for key, value in items:
            requests_used, profile = key
            rows_used = value[0]
            if any(
                other_requests <= requests_used
                and other_rows <= rows_used
                and all(a <= b for a, b in zip(other_profile, profile))
                for other_requests, other_profile, other_rows in kept_index
            ):
                continue
            kept[key] = value
            kept_index.append((requests_used, profile, rows_used))
        if len(kept) > 20000:
            trimmed = sorted(kept.items(), key=lambda item: (item[0][0], item[1][0]))
            kept = dict(trimmed[:20000])
        return kept

    def _missing_for_scenario(
        self,
        replies: Mapping[str, str],
        requests: Sequence[PlannedRequest],
        stations: Sequence[str],
    ) -> Tuple[str, ...]:
        known = dict(replies)
        for group in self.space.groups:
            values = {known[s] for s in group.stations if s in known}
            if len(values) == 1:
                value = values.pop()
                for station in group.stations:
                    known.setdefault(station, value)
        missing = []
        for station_id in stations:
            station = self.sheet.stations[station_id]
            outcome = known.get(station.id)
            if outcome is None:
                missing.append(f"{station.id}: reply unknown")
                continue
            for req in station.requirements:
                if not req.applies_to(outcome):
                    continue
                ok = any(
                    self.sheet.packages[request.package].covers(
                        req, outcome, request.day
                    )
                    for request in requests
                    if request.package in self.sheet.packages
                )
                if not ok:
                    missing.append(
                        f"{station.id}:{req.label or ','.join(sorted(req.rows))}"
                        f"/{req.field}/day{req.deadline}"
                    )
        return tuple(missing)

    def _quota_diagnostics(
        self, candidate_sets: Sequence[Sequence[_Candidate]]
    ) -> List[str]:
        notes = []
        if self.sheet.quotas.max_requests is not None:
            minima = [min(c.requests for c in candidates) for candidates in candidate_sets]
            notes.append(
                f"minimum worst-case requests across components is {sum(minima)}; "
                f"batch request quota is {self.sheet.quotas.max_requests}"
            )
        if self.sheet.quotas.max_rows is not None:
            row_minima = [min(c.rows for c in candidates) for candidates in candidate_sets]
            notes.append(
                f"minimum worst-case rows across components is {sum(row_minima)}; "
                f"batch row quota is {self.sheet.quotas.max_rows}"
            )
        for day in range(self.sheet.current_day, self.sheet.horizon + 1):
            cap = self.sheet.quotas.day_cap(day)
            if cap is None:
                continue
            demand = 0
            for candidates in candidate_sets:
                demand += min(
                    (c.profile[day - self.sheet.current_day]
                     for c in candidates
                     if day - self.sheet.current_day < len(c.profile)),
                    default=0,
                )
            if demand > cap:
                notes.append(
                    f"day {day} needs at least {demand} requests across components; "
                    f"the day cap is {cap}"
                )
        return notes

    def _unsatisfied_diagnostics(
        self, scenarios: Sequence[ScenarioReport]
    ) -> List[str]:
        notes = []
        for report in scenarios:
            if report.satisfied or report.missing:
                continue
            if report.requests:
                notes.append(
                    f"component {report.component!r} reaches the horizon without "
                    f"all replies revealed under {dict(report.condition)}"
                )
            else:
                notes.append(
                    f"component {report.component!r} cannot issue any authorised "
                    "request for the remaining replies"
                )
        return notes

    def _infeasible_plan(self, diagnostics: Tuple[str, ...]) -> Plan:
        return Plan(
            sheet=self.sheet,
            feasible=False,
            diagnostics=diagnostics,
            component_summary=tuple(self.space.summary()["components"]),
        )

    def next_actions(
        self,
        ledger: Optional[Any] = None,
        known: Optional[Mapping[str, str]] = None,
        day: Optional[int] = None,
    ) -> Tuple[PlannedRequest, ...]:
        plan = self.solve(ledger=ledger, known=known, day=day)
        if not plan.feasible:
            raise Infeasible(
                "; ".join(plan.diagnostics) or "no feasible contingent plan",
                plan,
            )
        return plan.next_requests
