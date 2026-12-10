"""Bipartite matching over cross-check pairings.

Each independent review group is one edge between a construction order and an
acceptance order; one original order may appear in at most one group at the same
position.  Hence the maximum number of independent groups is a maximum
bipartite matching size.

Coordinates do not matter here: the caller supplies the exact legal edge set
for one atomic cell or route atom.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from .geometry import Edge

Matching = tuple[Edge, ...]


def canonical_matching(edges: Iterable[Edge]) -> Matching:
    """Return a matching as a sorted tuple of canonical ``(a, b)`` edges."""
    return tuple(sorted(edges))


def maximum_matching(edges: Iterable[Edge]) -> tuple[int, Matching]:
    """Deterministic maximum bipartite matching (Kuhn augmenting DFS).

    Left nodes and neighbour lists are visited in sorted id order.  With the
    worked ledger this deterministic tie-break yields the canonical two-group
    solution ``(A1, B2), (A2, B1)`` on the ``[6, 8)`` band.
    """
    edge_set = set(edges)
    adjacency: dict[str, list[str]] = {}
    for a, b in edge_set:
        adjacency.setdefault(a, []).append(b)
    for neighbours in adjacency.values():
        neighbours.sort()

    matched_acceptance: dict[str, str] = {}

    def augment(construction: str, seen: set[str]) -> bool:
        for acceptance in adjacency.get(construction, ()):  # sorted
            if acceptance in seen:
                continue
            seen.add(acceptance)
            previous = matched_acceptance.get(acceptance)
            if previous is None or augment(previous, seen):
                matched_acceptance[acceptance] = construction
                return True
        return False

    for construction in sorted(adjacency):
        augment(construction, set())

    matching = tuple(
        sorted(
            (construction, acceptance)
            for acceptance, construction in matched_acceptance.items()
        )
    )
    return len(matching), matching


def is_matching(matching: Sequence[Edge]) -> bool:
    seen_a: set[str] = set()
    seen_b: set[str] = set()
    for a, b in matching:
        if a in seen_a or b in seen_b:
            return False
        seen_a.add(a)
        seen_b.add(b)
    return True


def enumerate_k_matchings(edges: Iterable[Edge], k: int) -> tuple[Matching, ...]:
    """Enumerate every size-``k`` matching among ``edges``.

    Results are canonical sorted tuples, deduplicated.  The route planner needs
    the *complete* set of legal fixed-size groupings, not only one maximum
    matching.
    """
    if k < 0:
        raise ValueError("k must be non-negative")
    ordered_edges = sorted(set(edges))
    results: list[Matching] = []
    chosen: list[Edge] = []
    used_a: set[str] = set()
    used_b: set[str] = set()

    def search(start: int) -> None:
        if len(chosen) == k:
            results.append(tuple(chosen))
            return
        remaining_needed = k - len(chosen)
        for index in range(start, len(ordered_edges)):
            if len(ordered_edges) - index < remaining_needed:
                break
            a, b = ordered_edges[index]
            if a in used_a or b in used_b:
                continue
            used_a.add(a)
            used_b.add(b)
            chosen.append((a, b))
            search(index + 1)
            chosen.pop()
            used_a.remove(a)
            used_b.remove(b)

    search(0)
    return tuple(sorted(results))


def replaced_pair_count(before: Matching, after: Matching) -> int:
    """Number of groups replaced between two whole groupings.

    A handover replaces exactly one group iff the two matchings share ``k-1``
    pairs, i.e. their symmetric difference has two edges.
    """
    return len(set(before) ^ set(after)) // 2


def one_group_replacement_neighbours(
    matchings: Sequence[Matching],
) -> dict[Matching, list[Matching]]:
    """Undirected handover graph: edges connect groupings differing by one pair."""
    graph: dict[Matching, list[Matching]] = {m: [] for m in matchings}
    ordered = list(matchings)
    for i, left in enumerate(ordered):
        for right in ordered[i + 1 :]:
            if replaced_pair_count(left, right) == 1:
                graph[left].append(right)
                graph[right].append(left)
    for neighbours in graph.values():
        neighbours.sort()
    return graph
