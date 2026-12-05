"""Minimum retention planning and ablation evidence."""

from __future__ import annotations

from ._archive import HandoverArchive
from ._engine import (
    candidate_bindings,
    replay_all,
    replay_ticket,
    simulate_ticket,
)
from ._model import (
    AblationRecord,
    Binding,
    BindingId,
    HandoverResult,
    Ticket,
    TicketReplay,
)


class _Planner:
    """Exact, cost-iterative search for the cheapest retention set.

    Retaining a binding is not monotone: a binding on a parent chain can
    shadow an ancestor value and change a previously matching lookup, so
    feasibility is recomputed rather than assumed monotone. The search
    iterates a target cost ``k`` from zero upward and only explores
    retention sets of at most ``k`` bindings. The first ``k`` admitting a
    feasible set is the minimum cost and, because candidates are taken
    in global input order and replay results are memoized, the first
    feasible set found is the required input-order tie-break winner.
    Only bindings at positions a failing ticket actually visits are
    considered, so a shared parent environment is decided once.
    """

    def __init__(self, archive: HandoverArchive) -> None:
        self.archive = archive
        self.ordinals = {
            binding.binding_id: index
            for index, binding in enumerate(archive.droppable_bindings)
        }
        full = archive.baseline_retention()
        self.baselines: dict[str, list] = {
            ticket.ticket_id: simulate_ticket(archive, ticket, full)
            for ticket in archive.tickets
        }
        self.replay_cache: dict[
            tuple[str, frozenset[BindingId]],
            TicketReplay,
        ] = {}

    def _replay(
        self,
        ticket: Ticket,
        retained: frozenset[BindingId],
    ) -> TicketReplay:
        key = (ticket.ticket_id, retained)
        replay = self.replay_cache.get(key)
        if replay is None:
            replay = replay_ticket(
                self.archive,
                ticket,
                retained,
                baseline=self.baselines[ticket.ticket_id],
            )
            self.replay_cache[key] = replay
        return replay

    def _first_failure(
        self,
        chosen: frozenset[BindingId],
    ) -> tuple[Ticket, tuple[Binding, ...]] | None:
        """First failing ticket and its visited, unchosen candidates."""
        for ticket in self.archive.tickets:
            replay = self._replay(ticket, chosen)
            if replay.accepted:
                continue
            candidates = candidate_bindings(
                self.archive, replay, chosen
            )
            return ticket, candidates
        return None

    def _lower_bound(self, chosen: frozenset[BindingId]) -> int:
        """Greedy count of pairwise-disjoint failing candidate sets."""
        covered: set[BindingId] = set(chosen)
        bound = 0
        for ticket in self.archive.tickets:
            replay = self._replay(ticket, chosen)
            if replay.accepted:
                continue
            positions = {
                binding.binding_id
                for binding in candidate_bindings(
                    self.archive, replay, chosen
                )
            }
            if not positions or not positions.isdisjoint(covered):
                continue
            bound += 1
            covered |= positions
        return bound

    def _search(
        self,
        chosen: frozenset[BindingId],
        candidates: tuple[Binding, ...],
        limit: int,
    ) -> frozenset[BindingId] | None:
        if len(chosen) >= limit:
            return chosen if self._first_failure(chosen) is None else None
        if len(chosen) + self._lower_bound(chosen) > limit:
            return None

        # Input-order traversal over candidates, with memoized replays,
        # makes the first feasible set at the minimum limit the
        # lexicographically smallest tie-break winner.
        for binding in candidates:
            next_set = chosen | {binding.binding_id}
            failure = self._first_failure(next_set)
            if failure is None:
                return next_set
            if not failure[1]:
                continue
            deeper = self._search(next_set, failure[1], limit)
            if deeper is not None:
                return deeper
        return None

    def solve(self) -> frozenset[BindingId]:
        """Return the minimum, order-tie-broken retention set."""
        root_failure = self._first_failure(frozenset())
        if root_failure is None:
            return frozenset()

        total = len(self.ordinals)
        for limit in range(1, total + 1):
            found = self._search(
                frozenset(), root_failure[1], limit
            )
            if found is not None:
                return found

        msg = (
            "No retention set can reproduce the unpruned archive; "
            "the review tickets are not jointly satisfiable"
        )
        raise RuntimeError(msg)


def _ablate(
    archive: HandoverArchive,
    retained: frozenset[BindingId],
) -> tuple[AblationRecord, ...]:
    records: list[AblationRecord] = []

    for binding in archive.droppable_bindings:
        if binding.binding_id not in retained:
            continue
        reduced = retained - {binding.binding_id}
        failure: TicketReplay | None = None
        for ticket in archive.tickets:
            replay = replay_ticket(archive, ticket, reduced)
            if not replay.accepted:
                failure = replay
                break
        if failure is None:
            msg = (
                f"Retained binding {binding.binding_id!r} is not "
                "necessary; the minimum-set invariant was violated"
            )
            raise RuntimeError(msg)
        # The attached replay is the failing one produced after the
        # paid binding was removed while every other choice was kept.
        records.append(
            AblationRecord(
                binding=binding.binding_id,
                failed_ticket_id=failure.ticket_id,
                replay=failure,
            )
        )
    return tuple(records)


def plan_handover(archive: HandoverArchive) -> HandoverResult:
    """Plan one shared retention set for every review ticket.

    Args:
        archive: Identity-preserving archive of environments, closures
            and review tickets.

    Returns:
        The minimum-cost retention set, the replay of every ticket and,
        for each paid binding, an ablation replay proving it necessary.
    """
    planner = _Planner(archive)
    retained = planner.solve()
    ordered = tuple(
        binding.binding_id
        for binding in archive.droppable_bindings
        if binding.binding_id in retained
    )
    replays = replay_all(archive, retained)
    ablations = _ablate(archive, retained)

    return HandoverResult(
        retained=ordered,
        cost=len(ordered),
        replays=replays,
        ablations=ablations,
        archive=archive,
    )
