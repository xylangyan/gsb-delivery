"""Joint attribution solver for multiple ordered voyage receipts.

Rules implemented (from the task specification):

* A physical trace (zero-based ordinal in physical read order) can be
  claimed by at most one station across all voyages.
* Within each voyage, the matched physical trace numbers must be strictly
  increasing in signed station order.
* Header conditions are AND-ed; a condition value list is any-of; omitted
  conditions impose no key constraint.  Physical trace ranges are inclusive
  compressed intervals.
* Mandatory stations (``required``) must all be signed in any feasible
  solution.  Optional stations (``allow_missing``) are signed only when a
  globally feasible completion exists.
* The first optimisation objective is to maximise the number of signed
  optional stations.  Among optimal solutions the solver chooses the
  lexicographically earliest SORTED SET of claimed physical trace numbers
  ("物理道号最早的一套"); the receipt voyage/station order supplies the
  increasing-sequence constraints and the deterministic station mapping
  when several assignments share the same optimal set.

The search is an exact branch-and-bound DFS over the small number of receipt
stations.  Candidate values are integer ordinals drawn from the compact
header index and compressed ranges, tried in ascending order; forward
checking and objective/lexicographic pruning keep large repeated-key runs
cheap.  Candidate traces and sample bodies are never materialised as
per-station detail records.
"""

from __future__ import annotations

from typing import Any, Optional

from .model import (Choice, DeadEndEvidence, Receipt, SolveResult, Station,
                    VolumeIndex)


def station_domain(station: Station, volume: VolumeIndex) -> list[int]:
    """Sorted candidate physical ordinals for one station.

    Combines all header conditions (AND, each value list is any-of) with the
    station's inclusive physical ranges.
    """
    header_match: Optional[set[int]] = None
    for key, expected_values in station.conditions:
        matched: set[int] = set()
        for expected in expected_values:
            matched.update(volume.key_ordinals.get((key.label, expected), ()))
        header_match = matched if header_match is None else header_match & matched

    if header_match is None:
        candidates = set(range(volume.num_traces))
    else:
        candidates = header_match

    if station.ranges:
        intervals = station.ranges
        candidates = {
            ordinal for ordinal in candidates
            if any(lo <= ordinal <= hi for lo, hi in intervals)
        }

    return sorted(candidates)


def independent_early_check(receipt: Receipt,
                            domains: dict[int, list[int]]) -> dict[str, Any]:
    """Greedy earliest-trace pass for each voyage on its own.

    This reproduces the navigation teams' standalone "each side can pass by
    taking the earliest available" check, ignoring cross-voyage contention.
    """
    report: dict[str, Any] = {}
    for voyage in receipt.voyages:
        assignments: list[dict[str, Any]] = []
        optional_skipped: list[dict[str, Any]] = []
        last_trace: Optional[int] = None
        stuck: Optional[dict[str, Any]] = None
        for station in voyage.stations:
            legal = [t for t in domains[station.global_index]
                     if last_trace is None or t > last_trace]
            if not legal:
                if station.required:
                    stuck = {
                        "station_id": station.station_id,
                        "station_name": station.station_name,
                        "last_trace_number": last_trace,
                        "candidate_count": len(domains[station.global_index]),
                    }
                    break
                optional_skipped.append({
                    "station_id": station.station_id,
                    "station_name": station.station_name,
                    "last_trace_number": last_trace,
                    "candidate_count": len(domains[station.global_index]),
                })
                continue
            chosen = legal[0]
            assignments.append({
                "station_id": station.station_id,
                "station_name": station.station_name,
                "trace_number": chosen,
            })
            last_trace = chosen
        report[voyage.voyage_id] = {
            "voyage_name": voyage.voyage_name,
            "passes_alone": stuck is None,
            "assignments": assignments,
            "optional_unassignable": optional_skipped,
            "stuck": stuck,
        }
    return report


def _candidate_blockers(station: Station, candidate: int,
                        used_owner: dict[int, tuple[str, str]],
                        last_by_voyage: dict[str, int]) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    owner = used_owner.get(candidate)
    if owner is not None:
        voyage_id, station_id = owner
        blockers.append({
            "type": "contention",
            "trace_number": candidate,
            "claimed_by_voyage": voyage_id,
            "claimed_by_station": station_id,
            "detail": "physical trace {} is already claimed by {}/{}".format(
                candidate, voyage_id, station_id),
        })
    previous = last_by_voyage.get(station.voyage_id)
    if previous is not None and candidate <= previous:
        blockers.append({
            "type": "order",
            "trace_number": candidate,
            "previous_trace_number": previous,
            "requires": "matched trace must be strictly greater than {}".format(previous),
            "detail": ("trace {} is not after the voyage's previous matched trace {}"
                       .format(candidate, previous)),
        })
    return blockers


def _greedy_dead_end(receipt: Receipt,
                     domains: dict[int, list[int]]) -> Optional[DeadEndEvidence]:
    """Earliest-prefix contention probe over mandatory stations.

    Follows the receipt order assigning each mandatory station the earliest
    candidate compatible with the prefix; the first dead end is reported with
    per-candidate contention/order evidence.  Optional stations are skipped in
    this probe because they may always be omitted and therefore cannot block
    mandatory delivery.
    """
    mandatory = [st for st in receipt.stations_flat if st.required]
    used_owner: dict[int, tuple[str, str]] = {}
    last_by_voyage: dict[str, int] = {}
    prefix: list[dict[str, Any]] = []

    for station in mandatory:
        legal: list[int] = []
        for candidate in domains[station.global_index]:
            if candidate in used_owner:
                continue
            previous = last_by_voyage.get(station.voyage_id)
            if previous is not None and candidate <= previous:
                continue
            legal.append(candidate)

        if not legal:
            candidate_evidence = []
            for candidate in domains[station.global_index]:
                blockers = _candidate_blockers(
                    station, candidate, used_owner, last_by_voyage)
                candidate_evidence.append({
                    "trace_number": candidate,
                    "blockers": blockers,
                    "blocked": bool(blockers),
                })
            return DeadEndEvidence(
                voyage_id=station.voyage_id,
                voyage_name=station.voyage_name,
                station_id=station.station_id,
                station_name=station.station_name,
                station_global_index=station.global_index,
                candidate_count=len(domains[station.global_index]),
                prefix=list(prefix),
                candidates=candidate_evidence,
                empty_domain=len(domains[station.global_index]) == 0,
            )

        chosen = legal[0]
        used_owner[chosen] = (station.voyage_id, station.station_id)
        last_by_voyage[station.voyage_id] = chosen
        prefix.append({
            "voyage_id": station.voyage_id,
            "station_id": station.station_id,
            "trace_number": chosen,
        })

    return None


def _empty_domain_evidence(receipt: Receipt,
                           volume: VolumeIndex,
                           domains: dict[int, list[int]]) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    for station in receipt.stations_flat:
        if domains[station.global_index]:
            continue
        key_observations: list[dict[str, Any]] = []
        for key, expected_values in station.conditions:
            in_ranges = [
                trace for trace in volume.traces
                if not station.ranges or any(
                    lo <= trace.ordinal <= hi for lo, hi in station.ranges)
            ]
            observed: dict[int, int] = {}
            for trace in in_ranges:
                value = trace.key_values.get(key.label)
                observed[value] = observed.get(value, 0) + 1
            sample = sorted(observed.items())[:12]
            key_observations.append({
                "key": key.label,
                "expected_values": list(expected_values),
                "values_observed_in_ranges": [
                    {"value": value, "trace_count": count} for value, count in sample
                ],
                "distinct_value_count": len(observed),
            })
        evidence.append({
            "voyage_id": station.voyage_id,
            "station_id": station.station_id,
            "station_name": station.station_name,
            "required": station.required,
            "ranges": [[lo, hi] for lo, hi in station.ranges],
            "header_evidence": key_observations,
        })
    return evidence


def solve(receipt: Receipt, volume: VolumeIndex) -> SolveResult:
    """Solve the joint attribution problem for ``receipt`` on ``volume``."""
    domains = {
        station.global_index: station_domain(station, volume)
        for station in receipt.stations_flat
    }
    independent = independent_early_check(receipt, domains)
    empty_domains = _empty_domain_evidence(receipt, volume, domains)

    stations = receipt.stations_flat
    voyage_ids = receipt.voyage_ids
    voyage_position = {voyage_id: index for index, voyage_id in enumerate(voyage_ids)}
    mandatory_total = sum(1 for st in stations if st.required)
    optional_total = sum(1 for st in stations if not st.required)

    # Best leaf: (optional_signed, sorted claimed trace set, receipt choices).
    # Primary objective is max optional signings; the tie-break is the
    # lexicographically earliest SORTED SET of claimed physical traces
    # ("物理道号最早的一套"), which is the criterion that reproduces the
    # worked joint-signing examples (e.g. 甲 0,3 / 乙 1,2 rather than the
    # per-station greedy 甲 0,1 / 乙 3,4).  When several assignments realise
    # the same optimal set, the first receipt-order ascending DFS leaf wins,
    # giving a deterministic station-to-trace mapping.
    best: Optional[tuple[int, tuple[int, ...], tuple[Choice, ...]]] = None
    nodes_visited = 0
    node_budget = 2_000_000

    def min_legal_candidate(station: Station, used: frozenset[int],
                            lasts: tuple[Optional[int], ...]) -> Optional[int]:
        voyage_index = voyage_position[station.voyage_id]
        previous = lasts[voyage_index]
        for candidate in domains[station.global_index]:
            if candidate in used:
                continue
            if previous is not None and candidate <= previous:
                continue
            return candidate
        return None

    def forward_check_fails(pos: int, used: frozenset[int],
                            lasts: tuple[Optional[int], ...]) -> bool:
        """Necessary-condition check for every remaining mandatory station."""
        for future in stations[pos:]:
            if not future.required:
                continue
            if min_legal_candidate(future, used, lasts) is None:
                return True
        return False

    def set_lower_bound(pos: int, used: frozenset[int],
                        lasts: tuple[Optional[int], ...],
                        optional_signed: int, best_count: int,
                        best_set_length: int) -> Optional[tuple[int, ...]]:
        """Lexicographic lower bound on the final sorted claim set.

        Uses each remaining station's smallest currently-legal candidate;
        future ordering/contention can only move real choices upward, so the
        bound is never larger than a realizable optimal-tie completion.
        """
        needed_optional = best_count - optional_signed
        remaining = stations[pos:]
        remaining_optional = sum(1 for later in remaining if not later.required)
        if needed_optional < 0 or needed_optional > remaining_optional:
            return None

        future_values: list[int] = []
        optional_minima: list[int] = []
        for future in remaining:
            minimum = min_legal_candidate(future, used, lasts)
            if future.required:
                if minimum is None:
                    return None
                future_values.append(minimum)
            elif minimum is not None:
                optional_minima.append(minimum)

        optional_minima.sort()
        if len(optional_minima) < needed_optional:
            return None
        future_values.extend(optional_minima[:needed_optional])

        bound = tuple(sorted(tuple(sorted(used)) + tuple(future_values)))
        if len(bound) != best_set_length:
            return None
        return bound

    def dfs(pos: int,
            used: frozenset[int],
            lasts: tuple[Optional[int], ...],
            optional_signed: int,
            choices: tuple[Choice, ...]) -> None:
        nonlocal best, nodes_visited
        nodes_visited += 1
        if nodes_visited > node_budget:
            raise RuntimeError(
                "attribution search exceeded node budget {}; narrow the receipt "
                "ranges/conditions".format(node_budget))

        if pos == len(stations):
            claim_set = tuple(sorted(used))
            if best is None or (-optional_signed, claim_set) < (
                    -best[0], best[1]):
                best = (optional_signed, claim_set, choices)
            return

        if forward_check_fails(pos, used, lasts):
            return

        remaining_optional = sum(
            1 for later in stations[pos:] if not later.required)
        upper_bound_count = optional_signed + remaining_optional

        if best is not None:
            best_count = best[0]
            if upper_bound_count < best_count:
                return
            if upper_bound_count == best_count:
                bound = set_lower_bound(
                    pos, used, lasts, optional_signed, best_count, len(best[1]))
                if bound is not None and bound > best[1]:
                    return

        station = stations[pos]
        voyage_index = voyage_position[station.voyage_id]
        previous = lasts[voyage_index]

        assignable: list[int] = []
        for trace_number in domains[station.global_index]:
            if trace_number in used:
                continue
            if previous is not None and trace_number <= previous:
                continue
            assignable.append(trace_number)

        # Assign branches first in ascending physical order (finds the
        # max-optional earliest-set solution quickly); skip branch last.
        for trace_number in assignable:
            next_used = used | frozenset((trace_number,))
            next_lasts = (
                lasts[:voyage_index]
                + (trace_number,)
                + lasts[voyage_index + 1:]
            )
            dfs(pos + 1, next_used, next_lasts,
                optional_signed + (0 if station.required else 1),
                choices + (Choice(pos, trace_number),))

        if not station.required:
            dfs(pos + 1, used, lasts, optional_signed,
                choices + (Choice(pos, None),))

    dfs(0, frozenset(), tuple(None for _ in voyage_ids), 0, ())

    if best is None:
        dead_end = _greedy_dead_end(receipt, domains)
        return SolveResult(
            feasible=False,
            choices={},
            skipped_optional=[st.global_index for st in stations if not st.required],
            mandatory_total=mandatory_total,
            mandatory_signed=0,
            optional_total=optional_total,
            optional_signed=0,
            domains=domains,
            independent_early=independent,
            dead_end=dead_end,
            empty_domain_stations=empty_domains,
            skipped_reasons={},
        )

    best_count, best_claim_set, best_choices = best
    choices: dict[int, int] = {}
    skipped_optional: list[int] = []
    for choice in best_choices:
        if choice.trace_number is None:
            skipped_optional.append(choice.global_index)
        else:
            choices[choice.global_index] = choice.trace_number

    mandatory_signed = sum(
        1 for st in stations if st.required and st.global_index in choices)
    optional_signed = optional_total - len(skipped_optional)
    skipped_reasons = _skipped_optional_reasons(receipt, domains, choices)

    return SolveResult(
        feasible=True,
        choices=choices,
        skipped_optional=skipped_optional,
        mandatory_total=mandatory_total,
        mandatory_signed=mandatory_signed,
        optional_total=optional_total,
        optional_signed=optional_signed,
        domains=domains,
        independent_early=independent,
        dead_end=None,
        empty_domain_stations=empty_domains,
        skipped_reasons=skipped_reasons,
    )


def _skipped_optional_reasons(receipt: Receipt,
                              domains: dict[int, list[int]],
                              choices: dict[int, int]) -> dict[int, dict[str, Any]]:
    """Explain why each optional station was left unsigned in the optimum."""
    reasons: dict[int, dict[str, Any]] = {}
    owner: dict[int, tuple[str, str]] = {
        choices[st.global_index]: (st.voyage_id, st.station_id)
        for st in receipt.stations_flat if st.global_index in choices
    }
    by_voyage: dict[str, list[Station]] = {}
    for station in receipt.stations_flat:
        by_voyage.setdefault(station.voyage_id, []).append(station)

    for station in receipt.stations_flat:
        if station.required or station.global_index in choices:
            continue

        previous: Optional[int] = None
        following: Optional[int] = None
        for sibling in by_voyage[station.voyage_id]:
            if sibling.global_index == station.global_index:
                break
            if sibling.global_index in choices:
                previous = choices[sibling.global_index]
        for sibling in by_voyage[station.voyage_id]:
            if sibling.global_index <= station.global_index:
                continue
            if sibling.global_index in choices:
                following = choices[sibling.global_index]
                break

        blocker_seed = {station.voyage_id: previous} if previous is not None else {}
        candidate_blockers = []
        for candidate in domains[station.global_index]:
            blockers = _candidate_blockers(station, candidate, owner, blocker_seed)
            if following is not None and candidate >= following:
                blockers.append({
                    "type": "order",
                    "trace_number": candidate,
                    "following_trace_number": following,
                    "requires": "matched trace must be strictly less than {}".format(following),
                    "detail": ("trace {} is not before the voyage's next matched trace {}"
                               .format(candidate, following)),
                })
            candidate_blockers.append({
                "trace_number": candidate,
                "blockers": blockers,
                "blocked": bool(blockers),
            })

        reasons[station.global_index] = {
            "reason": "no_feasible_signing_under_max_optional_objective",
            "candidate_count": len(domains[station.global_index]),
            "previous_trace_number": previous,
            "following_trace_number": following,
            "candidates": candidate_blockers,
        }
    return reasons
