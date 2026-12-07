"""Replay and audit frozen CharsetMatch comparison receipts.

Nothing in this module re-scores a payload.  Candidates are rebuilt from the
exact chaos/coherence ratios recorded when they were registered, then the
frozen ``CharsetMatch`` pairwise rules decide every relationship.

A receipt joins another receipt's evidence only when both declare the same
``identity``.  Two receipts that merely decode to the same text remain
independent candidates with independent comparison scores.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from .models import CharsetMatch, CharsetMatches
from .utils import iana_name


@dataclass(frozen=True)
class CandidateRecord:
    """One registered receipt, kept exactly as it was received.

    ``identity`` is supplied only when the receipt is known to alias the same
    original candidate.  Without it, a receipt stays an independent original
    even if its decoded text happens to match another receipt.
    """

    registration: str
    encoding: str
    chaos: float
    coherence: float
    identity: str | None = None

    @property
    def canonical_encoding(self) -> str:
        return iana_name(self.encoding, False)

    @property
    def candidate_identity(self) -> str:
        return self.identity if self.identity is not None else self.registration


@dataclass(frozen=True)
class CandidateGroup:
    """All receipts that declare one candidate identity, sharing one evidence."""

    identity: str
    evidence: CandidateRecord
    registrations: tuple[str, ...]
    encodings: tuple[str, ...]
    evidence_conflict: bool

    @property
    def canonical_encoding(self) -> str:
        return self.evidence.canonical_encoding


@dataclass(frozen=True)
class PairVerdict:
    """Both directional answers of the frozen comparator for one pair."""

    left: str
    right: str
    left_encoding: str
    right_encoding: str
    left_before_right: bool
    right_before_left: bool

    @property
    def winner(self) -> str | None:
        if self.left_before_right:
            return self.left
        if self.right_before_left:
            return self.right
        return None

    @property
    def is_tie(self) -> bool:
        """Neither direction holds, so the pair may be reported as tied."""
        return not self.left_before_right and not self.right_before_left

    def render(self) -> str:
        if self.is_tie:
            relation = "tie"
        elif self.left_before_right:
            relation = "{} < {}".format(self.left, self.right)
        else:
            relation = "{} < {}".format(self.right, self.left)
        return "{} ({}) vs {} ({}): {} [<:{} >:{}]".format(
            self.left,
            self.left_encoding,
            self.right,
            self.right_encoding,
            relation,
            self.left_before_right,
            self.right_before_left,
        )


@dataclass(frozen=True)
class CycleEdge:
    """One strict edge of a contradictory loop, with its two answers."""

    source: str
    target: str
    source_before_target: bool
    target_before_source: bool

    def render(self) -> str:
        return "{} < {}: {} (reverse {}: {})".format(
            self.source,
            self.target,
            self.source_before_target,
            self.target,
            self.target_before_source,
        )


@dataclass
class AuditReport:
    """Strict relations, ties, and (if any) the witnessed contradiction."""

    registrations: tuple[str, ...]
    groups: dict[str, CandidateGroup]
    verdicts: tuple[PairVerdict, ...]
    strict_edges: dict[str, tuple[str, ...]]
    ties: tuple[tuple[str, str], ...]
    cycle: tuple[CycleEdge, ...] | None
    order: tuple[str, ...] | None

    @property
    def is_consistent(self) -> bool:
        return self.order is not None

    def render(self) -> str:
        lines = ["candidates:"]
        for identity in self.registrations:
            group = self.groups[identity]
            alias = (
                " aliases={}".format(",".join(group.registrations))
                if len(group.registrations) > 1
                else ""
            )
            conflict = " conflicting-evidence" if group.evidence_conflict else ""
            lines.append(
                "  {} ({}){}{}".format(
                    identity, group.canonical_encoding, alias, conflict
                )
            )
        lines.append("pairs:")
        lines.extend("  " + verdict.render() for verdict in self.verdicts)
        lines.append(
            "ties: "
            + (
                ", ".join("{}={}".format(left, right) for left, right in self.ties)
                or "none"
            )
        )
        if self.cycle is None:
            lines.append("cycle: none")
            lines.append("order: " + (", ".join(self.order) if self.order else "none"))
        else:
            lines.append(
                "cycle: "
                + " -> ".join(
                    [edge.source for edge in self.cycle] + [self.cycle[0].source]
                )
            )
            lines.extend("  " + edge.render() for edge in self.cycle)
        return "\n".join(lines)


def _registration_key(registration: str) -> tuple[int, str]:
    """Sort like the recorded registration numbers, not like intake order."""
    digits = ""
    for char in registration:
        if char.isdigit():
            digits += char
    if digits:
        return (int(digits), registration)
    return (10**9, registration)


def group_records(records: Iterable[CandidateRecord]) -> list[CandidateGroup]:
    """Group receipts by declared identity, preserving first registration."""
    members: dict[str, list[CandidateRecord]] = {}
    order: list[str] = []
    for record in records:
        identity = record.candidate_identity
        if identity not in members:
            members[identity] = []
            order.append(identity)
        members[identity].append(record)

    groups: list[CandidateGroup] = []
    for identity in order:
        entries = members[identity]
        evidence = entries[0]
        conflict = any(
            (entry.chaos, entry.coherence) != (evidence.chaos, evidence.coherence)
            for entry in entries[1:]
        )
        groups.append(
            CandidateGroup(
                identity=identity,
                evidence=evidence,
                registrations=tuple(entry.registration for entry in entries),
                encodings=tuple(entry.canonical_encoding for entry in entries),
                evidence_conflict=conflict,
            )
        )
    return groups


def _group_registration_key(group: CandidateGroup) -> tuple[int, str]:
    return min(
        (_registration_key(registration) for registration in group.registrations)
    )


def build_match(
    record: CandidateRecord,
    payload: bytes,
    decoded: str | None = None,
) -> CharsetMatch:
    """Materialise a registered candidate without involving the detector."""
    return CharsetMatch(
        payload,
        record.canonical_encoding,
        record.chaos,
        False,
        [("English", record.coherence)],
        decoded_payload=decoded,
    )


def build_matches(
    records: Iterable[CandidateRecord],
    payload: bytes,
    decoded: str | None = None,
) -> dict[str, CharsetMatch]:
    """One original CharsetMatch instance per candidate identity."""
    return {
        group.identity: build_match(group.evidence, payload, decoded)
        for group in group_records(records)
    }


def pair_verdict(
    left: str, right: str, left_match: CharsetMatch, right_match: CharsetMatch
) -> PairVerdict:
    """Keyed wrapper around the frozen comparator."""
    return PairVerdict(
        left=left,
        right=right,
        left_encoding=left_match.encoding,
        right_encoding=right_match.encoding,
        left_before_right=left_match < right_match,
        right_before_left=right_match < left_match,
    )


def pairwise_verdicts(
    matches: Mapping[str, CharsetMatch], order: Iterable[str]
) -> list[PairVerdict]:
    """Every unordered pair of the supplied candidate identities."""
    identities = list(order)
    return [
        pair_verdict(left, right, matches[left], matches[right])
        for left, right in itertools.combinations(identities, 2)
    ]


def strict_edges(
    verdicts: Iterable[PairVerdict],
    order: Iterable[str],
) -> dict[str, tuple[str, ...]]:
    """Edges of the strict relation: ``a -> b`` means frozen ``a < b``."""
    identities = list(order)
    edges: dict[str, set[str]] = {identity: set() for identity in identities}
    for verdict in verdicts:
        if verdict.left_before_right:
            edges[verdict.left].add(verdict.right)
        if verdict.right_before_left:
            edges[verdict.right].add(verdict.left)
    return {
        identity: tuple(target for target in identities if target in edges[identity])
        for identity in identities
    }


def find_cycle(
    edges: Mapping[str, Iterable[str]],
    order: tuple[str, ...],
) -> list[str] | None:
    """Return one loop as ``start, ..., start`` using candidate order."""
    for start in order:
        stack: list[tuple[str, list[str]]] = [(start, [start])]
        while stack:
            node, path = stack.pop()
            for successor in order:
                if successor not in edges.get(node, ()):
                    continue
                if successor == start and len(path) > 1:
                    return path + [start]
                if successor not in path:
                    stack.append((successor, path + [successor]))
    return None


def topological_order(
    edges: Mapping[str, Iterable[str]],
    order: tuple[str, ...],
    groups: Mapping[str, CandidateGroup] | None = None,
) -> tuple[str, ...] | None:
    """Kahn ordering; ready ties follow the lowest recorded registration."""
    indegree = {identity: 0 for identity in order}
    for targets in edges.values():
        for target in targets:
            if target in indegree:
                indegree[target] += 1

    def key(identity: str) -> tuple[int, str]:
        if groups is not None and identity in groups:
            return _group_registration_key(groups[identity])
        return _registration_key(identity)

    result: list[str] = []
    remaining = set(order)
    while remaining:
        ready = [
            identity
            for identity in order
            if identity in remaining and indegree[identity] == 0
        ]
        if not ready:
            return None
        chosen = min(ready, key=key)
        result.append(chosen)
        remaining.remove(chosen)
        for target in edges.get(chosen, ()):
            if target in remaining:
                indegree[target] -= 1
    return tuple(result)


def audit(
    records: Iterable[CandidateRecord],
    payload: bytes,
    decoded: str | None = None,
    registration_order: Iterable[str] | None = None,
) -> AuditReport:
    """Audit one independent source without letting another source interfere."""
    groups = group_records(records)
    if registration_order is not None:
        requested = list(registration_order)
        position = {registration: index for index, registration in enumerate(requested)}
        groups.sort(
            key=lambda group: min(
                position.get(registration, len(requested))
                for registration in group.registrations
            )
        )
    else:
        groups.sort(key=_group_registration_key)

    ordered_groups = {group.identity: group for group in groups}
    order = tuple(ordered_groups)
    matches = {
        group.identity: build_match(group.evidence, payload, decoded)
        for group in groups
    }

    verdicts = tuple(pairwise_verdicts(matches, order))
    edges = strict_edges(verdicts, order)
    cycle = find_cycle(edges, order)
    cycle_edges = None
    if cycle is not None:
        cycle_edges = tuple(
            CycleEdge(
                source=source,
                target=target,
                source_before_target=matches[source] < matches[target],
                target_before_source=matches[target] < matches[source],
            )
            for source, target in zip(cycle, cycle[1:])
        )

    return AuditReport(
        registrations=order,
        groups=ordered_groups,
        verdicts=verdicts,
        strict_edges=edges,
        ties=tuple(
            (verdict.left, verdict.right) for verdict in verdicts if verdict.is_tie
        ),
        cycle=cycle_edges,
        order=(
            None
            if cycle_edges is not None
            else topological_order(edges, order, ordered_groups)
        ),
    )


def audit_sources(
    sources: Mapping[str, tuple[Iterable[CandidateRecord], bytes, str | None]],
) -> dict[str, AuditReport]:
    """Audit every independent source, even when an earlier one contradicts."""
    return {
        name: audit(records, payload, decoded)
        for name, (records, payload, decoded) in sources.items()
    }


def replay_appends(
    records: Iterable[CandidateRecord],
    payload: bytes,
    decoded: str | None = None,
) -> tuple[CharsetMatches, dict[str, CharsetMatch]]:
    """Replay live intake order through the frozen ``CharsetMatches.append``."""
    container = CharsetMatches()
    originals: dict[str, CharsetMatch] = {}
    for record in records:
        match = build_match(record, payload, decoded)
        originals[record.registration] = match
        container.append(match)
    return container, originals


def lookup(container: CharsetMatches, encoding: str) -> CharsetMatch | None:
    """The frozen by-encoding handoff, or ``None`` when the name is absent."""
    canonical = iana_name(encoding, False)
    for match in container:
        if canonical in match.could_be_from_charset:
            return match
    return None


def _is_original(entry: CharsetMatch, original: CharsetMatch) -> bool:
    """True when ``entry`` stands for ``original`` directly or as its submatch."""
    return entry is original or original in entry.submatch


def signature_holds(
    container: CharsetMatches,
    query: str,
    registration: str,
    originals: Mapping[str, CharsetMatch],
) -> bool:
    """A signed query still resolves to the same original registration."""
    original = originals.get(registration)
    if original is None:
        return False
    representative = lookup(container, query)
    if representative is None:
        return False
    return _is_original(representative, original)


def retained_records(
    records: Mapping[str, CandidateRecord],
    registrations: Iterable[str],
    container: CharsetMatches,
    originals: Mapping[str, CharsetMatch] | None = None,
    deferred: Iterable[str] = (),
) -> list[CandidateRecord]:
    """Originals that survived the release, including ones folded as submatches.

    When ``originals`` is supplied, the exact registered CharsetMatch must still
    be present or be a submatch, so an encoding alias answered by a different
    original does not count as this original being retained.  A registration in
    ``deferred`` is absent even when another registered original shares its
    encoding name.
    """
    deferred_set = set(deferred)
    retained: list[CandidateRecord] = []
    for registration in registrations:
        if registration in deferred_set:
            continue
        record = records[registration]
        if originals is not None and registration in originals:
            original = originals[registration]
            if any(
                match is original or original in match.submatch for match in container
            ):
                retained.append(record)
            continue
        if lookup(container, record.canonical_encoding) is not None:
            retained.append(record)
    return retained


@dataclass
class ReleasePlan:
    """A minimal deferral list, the kept originals, and their audited order."""

    deferred: tuple[str, ...]
    cost: int
    retained: tuple[str, ...]
    order: tuple[str, ...]
    report: AuditReport
    container: CharsetMatches
    originals: dict[str, CharsetMatch]
    records: dict[str, CandidateRecord] = field(default_factory=dict)

    def render(self) -> str:
        best = self.container.best()
        lines = [
            "deferred: " + (", ".join(self.deferred) or "none"),
            "cost: {}".format(self.cost),
            "retained: " + ", ".join(self.retained),
            "released best: " + (best.encoding if best else "none"),
            "released lookups:",
        ]
        for registration in self.retained:
            query = self.records[registration].canonical_encoding
            representative = lookup(self.container, query)
            lines.append(
                "  {} -> {}".format(
                    query,
                    (
                        "{} ({})".format(
                            representative.encoding,
                            ", ".join(representative.could_be_from_charset),
                        )
                        if representative
                        else "KeyError"
                    ),
                )
            )
        return "\n".join(lines)


class ReleasePlanNotFound(Exception):
    """No deferral keeps every signed registration and removes every cycle."""

    def __init__(
        self,
        signed: Mapping[str, str],
        residual_cycle: tuple[CycleEdge, ...] | None,
    ):
        self.signed = dict(signed)
        self.residual_cycle = residual_cycle
        details = ", ".join(
            "{}->{}".format(query, registration)
            for query, registration in signed.items()
        )
        loop = ""
        if residual_cycle:
            loop = " irreducible loop: " + " -> ".join(
                [edge.source for edge in residual_cycle] + [residual_cycle[0].source]
            )
        super().__init__(
            "No release plan preserves signed lookups ({}){}".format(details, loop)
        )


def select_release(
    records: Mapping[str, CandidateRecord],
    intake_order: Iterable[str],
    costs: Mapping[str, int],
    payload: bytes,
    signed: Mapping[str, str],
    decoded: str | None = None,
) -> ReleasePlan:
    """Choose the cheapest valid deferral, tie-broken by registration order.

    ``signed`` maps an encoding query to the registration whose original entry
    must still be the one returned by ``CharsetMatches.__getitem__``.
    """
    order = tuple(intake_order)
    signed = dict(signed)

    baseline, baseline_originals = replay_appends(
        (records[registration] for registration in order), payload, decoded
    )
    for query, registration in signed.items():
        if not signature_holds(baseline, query, registration, baseline_originals):
            raise ValueError(
                "Signed lookup '{}' does not return registration '{}' in the "
                "original release".format(query, registration)
            )

    best_key: tuple[int, tuple[tuple[int, str], ...]] | None = None
    best_plan: ReleasePlan | None = None

    for count in range(len(order) + 1):
        for deferred in itertools.combinations(order, count):
            remaining = tuple(
                registration for registration in order if registration not in deferred
            )
            container, originals = replay_appends(
                (records[registration] for registration in remaining),
                payload,
                decoded,
            )

            signed_ok = True
            for query, registration in signed.items():
                if not signature_holds(container, query, registration, originals):
                    signed_ok = False
                    break
            if not signed_ok:
                continue

            kept = retained_records(records, remaining, container, originals, deferred)
            if len(kept) != len(remaining):
                continue

            report = audit(
                kept,
                payload,
                decoded,
                registration_order=[record.registration for record in kept],
            )
            if not report.is_consistent:
                continue

            cost = sum(costs[registration] for registration in deferred)
            key = (
                cost,
                tuple(_registration_key(registration) for registration in deferred),
            )
            if best_key is None or key < best_key:
                best_key = key
                best_plan = ReleasePlan(
                    deferred=tuple(sorted(deferred, key=_registration_key)),
                    cost=cost,
                    retained=tuple(record.registration for record in kept),
                    order=report.order,  # type: ignore[arg-type]
                    report=report,
                    container=container,
                    originals=originals,
                    records=dict(records),
                )

    if best_plan is None:
        report = audit(
            [records[registration] for registration in order],
            payload,
            decoded,
        )
        raise ReleasePlanNotFound(signed, report.cycle)
    return best_plan
