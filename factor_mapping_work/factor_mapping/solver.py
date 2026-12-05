"""Select the cheapest legal mapping and the shared dictionary order.

Hard constraints
----------------
* Different original levels inside one column must map to different new
  items (injectivity). Synonymous levels of different columns may share an
  item or use separate aliases.
* For an ordered column every pair of consecutive old levels induces an
  ordering edge between the selected items. The shared dictionary must be a
  common topological order of every such edge. A self-edge (both old levels
  map to the same item) is dropped.
* Levels that never occur are still variables: they keep their candidates,
  injectivity and ordering edges. NAs are not categories and never take an
  item.
* Unordered columns only have to satisfy injectivity; they induce no edge.

Optimisation
------------
Minimum total fee first. Equal fees are broken by the tuple of chosen
candidate indices in original approval order, then by the lexicographically
earliest dictionary item sequence. The dictionary itself is free; its
earliest valid order is the min-heap Kahn topological order.

The search reasons about one variable per original level using only the
candidate catalogue and the compressed column descriptions. Individual
factor rows are never expanded, regardless of factor length.
"""

from __future__ import annotations

import heapq
from collections import defaultdict

from .model import (
    Assignment,
    Candidate,
    ColumnSpec,
    LevelApproval,
    MappingResult,
    MappingUnsatisfiableError,
)


def solve_mapping(
    columns: list[ColumnSpec],
    approvals: list[LevelApproval],
) -> MappingResult:
    """Find the optimal mapping and its induced shared dictionary.

    Args:
        columns: Compressed descriptions of the frozen RDS factor columns.
        approvals: Finite approved candidate catalogue per original level.

    Returns:
        The optimal :class:`MappingResult`.

    Raises:
        MappingUnsatisfiableError: If no assignment satisfies the hard
            constraints. The message explains whether the cause is a
            missing catalogue entry, an injectivity conflict or an
            ordering cycle.
    """
    column_by_name = {column.name: column for column in columns}
    candidates: dict[tuple[str, str], tuple[Candidate, ...]] = {}

    for approval in approvals:
        if approval.column not in column_by_name:
            msg = f"approval references unknown column {approval.column!r}"
            raise MappingUnsatisfiableError(msg)
        known_levels = column_by_name[approval.column].levels
        if approval.original_level not in known_levels:
            msg = (
                f"approval references unknown original level "
                f"{approval.original_level!r} in column {approval.column!r}"
            )
            raise MappingUnsatisfiableError(msg)
        if not approval.candidates:
            msg = (
                f"column {approval.column!r} level "
                f"{approval.original_level!r} has no approved candidate"
            )
            raise MappingUnsatisfiableError(msg)
        candidates[(approval.column, approval.original_level)] = (
            approval.candidates
        )

    ordered_columns = sorted(columns, key=lambda column: column.name)
    variables: list[tuple[str, str]] = [
        (column.name, level)
        for column in ordered_columns
        for level in column.levels
    ]

    for variable in variables:
        if variable not in candidates:
            msg = (
                f"column {variable[0]!r} level {variable[1]!r} is missing "
                "from the approval table"
            )
            raise MappingUnsatisfiableError(msg)

    suffix_min_fee = [0] * (len(variables) + 1)
    for index in range(len(variables) - 1, -1, -1):
        cheapest = min(
            candidate.fee
            for candidate in candidates[variables[index]]
        )
        suffix_min_fee[index] = suffix_min_fee[index + 1] + cheapest

    adjacency: dict[str, set[str]] = defaultdict(set)
    used_items: dict[str, set[str]] = defaultdict(set)
    selected: dict[tuple[str, str], Candidate] = {}
    selected_index: dict[tuple[str, str], int] = {}
    last_item: dict[str, str] = {}
    best: tuple[tuple, MappingResult] | None = None

    def reaches(source: str, target: str) -> bool:
        stack = [source]
        seen: set[str] = set()
        while stack:
            node = stack.pop()
            if node == target:
                return True
            if node in seen:
                continue
            seen.add(node)
            stack.extend(adjacency[node])
        return False

    def record(fee_total: int) -> None:
        nonlocal best
        nodes = {candidate.new_level for candidate in selected.values()}
        edges = {
            (source, target)
            for source, targets in adjacency.items()
            for target in targets
            if source in nodes and target in nodes
        }
        dictionary = _lexicographic_topological_order(nodes, edges)
        index_tuple = tuple(
            selected_index[variable] for variable in variables
        )
        result = _build_result(
            ordered_columns,
            variables,
            selected,
            selected_index,
            dictionary,
            edges,
            fee_total,
        )
        key = (fee_total, index_tuple, dictionary)
        if best is None or key < best[0]:
            best = (key, result)

    def search(index: int, fee_total: int) -> None:
        nonlocal best
        if best is not None and fee_total + suffix_min_fee[index] > best[0][0]:
            return
        if index == len(variables):
            record(fee_total)
            return

        column_name, original_level = variables[index]
        ordered = column_by_name[column_name].ordered
        previous_item = last_item.get(column_name)

        for candidate_index, candidate in enumerate(
            candidates[(column_name, original_level)]
        ):
            new_level = candidate.new_level
            if new_level in used_items[column_name]:
                continue

            added_edge = False
            if (
                ordered
                and previous_item is not None
                and previous_item != new_level
            ):
                if reaches(new_level, previous_item):
                    continue
                if new_level not in adjacency[previous_item]:
                    adjacency[previous_item].add(new_level)
                    added_edge = True

            used_items[column_name].add(new_level)
            last_item[column_name] = new_level
            selected[(column_name, original_level)] = candidate
            selected_index[(column_name, original_level)] = candidate_index

            search(index + 1, fee_total + candidate.fee)

            del selected[(column_name, original_level)]
            del selected_index[(column_name, original_level)]
            used_items[column_name].remove(new_level)
            if previous_item is not None:
                last_item[column_name] = previous_item
            else:
                del last_item[column_name]
            if added_edge:
                adjacency[previous_item].remove(new_level)

    search(0, 0)

    if best is None:
        raise MappingUnsatisfiableError(
            _explain_failure(ordered_columns, variables, candidates)
        )

    return best[1]


def _lexicographic_topological_order(
    nodes: set[str],
    edges: set[tuple[str, str]],
) -> tuple[str, ...]:
    indegree = {node: 0 for node in nodes}
    outgoing: dict[str, list[str]] = {node: [] for node in nodes}
    for source, target in edges:
        outgoing[source].append(target)
        indegree[target] += 1

    heap = [node for node, degree in indegree.items() if degree == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        node = heapq.heappop(heap)
        order.append(node)
        for neighbour in sorted(outgoing[node]):
            indegree[neighbour] -= 1
            if indegree[neighbour] == 0:
                heapq.heappush(heap, neighbour)

    if len(order) != len(nodes):
        msg = "ordering constraints contain a cycle"
        raise MappingUnsatisfiableError(msg)
    return tuple(order)


def _build_result(
    ordered_columns: list[ColumnSpec],
    variables: list[tuple[str, str]],
    selected: dict[tuple[str, str], Candidate],
    selected_index: dict[tuple[str, str], int],
    dictionary: tuple[str, ...],
    edges: set[tuple[str, str]],
    fee_total: int,
) -> MappingResult:
    observed_by_column = {
        column.name: column.observed for column in ordered_columns
    }
    assignments = tuple(
        Assignment(
            column=column_name,
            original_level=original_level,
            new_level=selected[(column_name, original_level)].new_level,
            fee=selected[(column_name, original_level)].fee,
            candidate_index=selected_index[(column_name, original_level)],
            observed=original_level in observed_by_column[column_name],
        )
        for column_name, original_level in variables
    )
    mapping: dict[str, dict[str, str]] = defaultdict(dict)
    for assignment in assignments:
        mapping[assignment.column][assignment.original_level] = (
            assignment.new_level
        )
    positions = {level: position for position, level in enumerate(dictionary)}
    return MappingResult(
        assignments=assignments,
        mapping=dict(mapping),
        dictionary=dictionary,
        positions=positions,
        ordering_edges=tuple(sorted(edges)),
        total_fee=fee_total,
    )


def _explain_failure(
    ordered_columns: list[ColumnSpec],
    variables: list[tuple[str, str]],
    candidates: dict[tuple[str, str], tuple[Candidate, ...]],
) -> str:
    """Produce a deterministic explanation when no solution exists."""
    injective = _first_injective_assignment(variables, candidates)
    if injective is None:
        blocked: list[str] = []
        for column in ordered_columns:
            column_variables = [
                variable
                for variable in variables
                if variable[0] == column.name
            ]
            if not _has_distinct_representatives(
                column_variables, candidates
            ):
                blocked.append(
                    f"column {column.name!r} cannot give its levels "
                    "distinct items from the approved catalogues"
                )
        return "no feasible mapping: " + "; ".join(blocked)

    adjacency: dict[str, set[str]] = defaultdict(set)
    for column in ordered_columns:
        if not column.ordered:
            continue
        previous: str | None = None
        for level in column.levels:
            item = injective[(column.name, level)].new_level
            if previous is not None and previous != item:
                adjacency[previous].add(item)
            previous = item

    cycle = _find_cycle(adjacency)
    if cycle:
        arrow = " <-> ".join(cycle)
        return (
            "no feasible mapping: ordered columns demand contradictory "
            f"relative orders among shared items ({arrow}); splitting the "
            "shared items into paid aliases is required"
        )
    return "no feasible mapping under the approved candidate catalogues"


def _first_injective_assignment(
    variables: list[tuple[str, str]],
    candidates: dict[tuple[str, str], tuple[Candidate, ...]],
) -> dict[tuple[str, str], Candidate] | None:
    used: dict[str, set[str]] = defaultdict(set)
    chosen: dict[tuple[str, str], Candidate] = {}

    def backtrack(index: int) -> bool:
        if index == len(variables):
            return True
        column_name, _ = variables[index]
        for candidate in candidates[variables[index]]:
            if candidate.new_level in used[column_name]:
                continue
            used[column_name].add(candidate.new_level)
            chosen[variables[index]] = candidate
            if backtrack(index + 1):
                return True
            used[column_name].remove(candidate.new_level)
            del chosen[variables[index]]
        return False

    return dict(chosen) if backtrack(0) else None


def _has_distinct_representatives(
    column_variables: list[tuple[str, str]],
    candidates: dict[tuple[str, str], tuple[Candidate, ...]],
) -> bool:
    used: set[str] = set()

    def match(index: int) -> bool:
        if index == len(column_variables):
            return True
        for candidate in candidates[column_variables[index]]:
            if candidate.new_level in used:
                continue
            used.add(candidate.new_level)
            if match(index + 1):
                return True
            used.remove(candidate.new_level)
        return False

    return match(0)


def _find_cycle(
    adjacency: dict[str, set[str]],
) -> list[str] | None:
    state: dict[str, int] = defaultdict(int)
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for neighbour in sorted(adjacency[node]):
            if state[neighbour] == 0:
                found = visit(neighbour)
                if found is not None:
                    return found
            elif state[neighbour] == 1:
                start = stack.index(neighbour)
                return stack[start:] + [neighbour]
        stack.pop()
        state[node] = 2
        return None

    for node in sorted(adjacency):
        if state[node] == 0:
            found = visit(node)
            if found is not None:
                return found
    return None
