"""Directed polyline route planning with fixed group count and handovers.

The route is split into exact rational atoms:

* one *point atom* for every critical parameter (route vertex and every
  rectangle boundary line crossed by the route);
* one *interval atom* for each open stretch between consecutive critical
  parameters, anchored at its exact rational midpoint (legality is constant
  there).

Point atoms preserve half-open boundary semantics (for example ``x = 6`` is
not inside ``C = [4, 6)``).

A planning graph is built over ``(atom, whole K-matching)`` states:

* a travel edge keeps the same matching while moving to the next atom, and is
  allowed only when that matching is legal in the destination atom (so every
  unchanged held pair is legal at every point traversed between handovers);
* a handover edge connects two legal matchings at the same atom that differ by
  exactly one replaced group (shared ``K-1`` pairs).  Arbitrary chains of such
  edges at one atom model several consecutive handovers at the same position.

BFS from the actually consumed initial pairing yields an executable sequence
of switch positions and old/new whole groupings.  If no state at the route end
is reachable, the first atom with no reachable grouping identifies the range
from which no continuable actual pairing exists.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from .geometry import Edge, Point, Q, Rect, midpoint
from .matching import (
    Matching,
    enumerate_k_matchings,
    is_matching,
    one_group_replacement_neighbours,
)
from .model import Ledger


@dataclass(frozen=True)
class Route:
    """A directed polyline with a required fixed group count and start pairs."""

    vertices: list[Point]
    required_groups: int
    initial_matching: Matching
    target_matching: Matching | None = None
    name: str = "route"

    def __post_init__(self) -> None:
        if len(self.vertices) < 2:
            raise ValueError("route needs at least two vertices")
        if self.required_groups < 1:
            raise ValueError("required_groups must be positive")
        if not is_matching(self.initial_matching):
            raise ValueError("initial matching reuses an original order")
        if len(self.initial_matching) != self.required_groups:
            raise ValueError("initial matching size does not match required_groups")
        if self.target_matching is not None and not is_matching(self.target_matching):
            raise ValueError("target matching reuses an original order")


@dataclass(frozen=True)
class Atom:
    index: int
    kind: str  # "point" | "interval"
    position: Point
    seg_index: int
    t: Q
    span: tuple[Point, Point] | None
    active_edges: tuple[Edge, ...]
    legal_matchings: tuple[Matching, ...]


@dataclass(frozen=True)
class Switch:
    seq: int
    atom_index: int
    position: Point
    atom_kind: str
    before: Matching
    after: Matching
    replaced_out: Edge
    replaced_in: Edge
    before_legal: bool
    after_legal: bool


@dataclass
class RoutePlan:
    scenario: str | None
    route: Route
    status: str  # "reachable" | "blocked" | "invalid_start"
    atoms: list[Atom]
    switches: list[Switch] = field(default_factory=list)
    final_matching: Matching | None = None
    reachable_matchings: list[tuple[int, tuple[Matching, ...]]] = field(
        default_factory=list
    )
    blocked_atom_index: int | None = None
    dead_suffix: list[Point] | None = None
    diagnosis: dict | None = None
    verification_problems: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        from .report import jsonable

        return jsonable(self)


def _segment_point(p: Point, q: Point, t: Q) -> Point:
    return (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)


def _critical_parameters(p: Point, q: Point, regions: list[Rect]) -> list[Q]:
    """Exact parameters t in [0,1] where the segment crosses a region edge."""
    px, py = p
    dx = q[0] - px
    dy = q[1] - py
    values: set[Q] = {Fraction(0), Fraction(1)}
    for rect in regions:
        for boundary in (rect.x0, rect.x1):
            if dx != 0:
                t = (boundary - px) / dx
                if 0 <= t <= 1:
                    values.add(t)
        for boundary in (rect.y0, rect.y1):
            if dy != 0:
                t = (boundary - py) / dy
                if 0 <= t <= 1:
                    values.add(t)
    return sorted(values)


def _route_regions(ledger: Ledger) -> list[Rect]:
    regions: list[Rect] = [order.rect for order in ledger.orders.values()]
    for permission in ledger.permissions:
        if permission.region is not None:
            regions.append(permission.region)
    regions.extend(revocation.region for revocation in ledger.revocations)
    return regions


def build_atoms(ledger: Ledger, route: Route) -> list[Atom]:
    """Partition the directed route into ordered exact atoms."""
    regions = _route_regions(ledger)
    descriptors: list[tuple[str, Point, int, Q, tuple[Point, Point] | None]] = []

    for seg_index, (p, q) in enumerate(zip(route.vertices, route.vertices[1:])):
        crits = _critical_parameters(p, q, regions)
        descriptors.append(
            ("point", _segment_point(p, q, crits[0]), seg_index, crits[0], None)
        )
        for lo, hi in zip(crits, crits[1:]):
            anchor_t = midpoint(lo, hi)
            descriptors.append(
                (
                    "interval",
                    _segment_point(p, q, anchor_t),
                    seg_index,
                    anchor_t,
                    (_segment_point(p, q, lo), _segment_point(p, q, hi)),
                )
            )
            descriptors.append(("point", _segment_point(p, q, hi), seg_index, hi, None))

    # The point at a segment end and the point at the next segment start are
    # the same junction: keep one point atom (the later descriptor is dropped
    # by the consecutive-position dedupe below).
    deduped: list[tuple[str, Point, int, Q, tuple[Point, Point] | None]] = []
    for descriptor in descriptors:
        kind, position = descriptor[0], descriptor[1]
        if (
            kind == "point"
            and deduped
            and deduped[-1][0] == "point"
            and deduped[-1][1] == position
        ):
            continue
        deduped.append(descriptor)

    atoms: list[Atom] = []
    for index, (kind, position, seg_index, t, span) in enumerate(deduped):
        edges = ledger.active_edges(position)
        matchings = enumerate_k_matchings(edges, route.required_groups)
        atoms.append(
            Atom(
                index=index,
                kind=kind,
                position=position,
                seg_index=seg_index,
                t=t,
                span=span,
                active_edges=tuple(sorted(edges)),
                legal_matchings=matchings,
            )
        )
    return atoms


def route_suffix_points(route: Route, atom: Atom) -> list[Point]:
    """Remaining directed polyline starting at the blocked atom position."""
    points = [atom.position]
    seg_index = atom.seg_index
    p = route.vertices[seg_index]
    q = route.vertices[seg_index + 1]
    if atom.t < 1:
        end = _segment_point(p, q, Fraction(1))
        if end != points[-1]:
            points.append(end)
        next_vertex = seg_index + 2
    else:
        next_vertex = seg_index + 2
    for vertex in route.vertices[next_vertex:]:
        if vertex != points[-1]:
            points.append(vertex)
    return points


def _verify_plan(
    route: Route,
    atoms: list[Atom],
    switches: list[Switch],
    final_matching: Matching | None,
) -> list[str]:
    problems: list[str] = []
    atom_by_index = {atom.index: atom for atom in atoms}
    legal_sets = [set(atom.legal_matchings) for atom in atoms]

    def assert_held_along(
        start_atom: int, end_atom: int, held: Matching, label: str
    ) -> None:
        for atom_index in range(start_atom, end_atom + 1):
            if held not in legal_sets[atom_index]:
                problems.append(
                    f"{label}: held grouping {held} is not legal at atom "
                    f"#{atom_index} position {atoms[atom_index].position}"
                )

    if switches:
        if route.initial_matching != switches[0].before:
            problems.append("first switch before-matching differs from start pairs")

        current = route.initial_matching
        previous_atom = 0
        for switch in switches:
            atom = atom_by_index[switch.atom_index]
            if switch.before != current:
                problems.append(
                    f"switch {switch.seq}: before does not follow previous state"
                )
            # The unchanged grouping is carried through every atom between the
            # previous handover position and this one (inclusive of endpoints).
            assert_held_along(
                previous_atom,
                switch.atom_index,
                current,
                f"before switch #{switch.seq}",
            )
            if switch.before not in legal_sets[switch.atom_index]:
                problems.append(
                    f"switch {switch.seq}: old grouping illegal at position"
                )
            if switch.after not in legal_sets[switch.atom_index]:
                problems.append(
                    f"switch {switch.seq}: new grouping illegal at position"
                )
            if replaced_pair_count_local(switch.before, switch.after) != 1:
                problems.append(f"switch {switch.seq}: replaces more than one group")
            if switch.position != atom.position:
                problems.append(f"switch {switch.seq}: position mismatch")
            if switch.atom_index < previous_atom:
                problems.append(f"switch {switch.seq}: moves backwards along route")
            current = switch.after
            previous_atom = switch.atom_index

        if final_matching != current:
            problems.append("final matching does not equal last switch after-state")
        assert_held_along(
            previous_atom, len(atoms) - 1, current, "after last switch to route end"
        )
    else:
        if final_matching != route.initial_matching:
            problems.append("no switches but final matching differs from start")
        assert_held_along(
            0, len(atoms) - 1, route.initial_matching, "start pairing along whole route"
        )

    if final_matching is not None and atoms:
        if final_matching not in legal_sets[-1]:
            problems.append("final matching is not legal at the route endpoint")
        if (
            route.target_matching is not None
            and final_matching != route.target_matching
        ):
            problems.append("final matching does not match requested target")
    return problems


def replaced_pair_count_local(before: Matching, after: Matching) -> int:
    return len(set(before) ^ set(after)) // 2


def plan_route(
    ledger: Ledger,
    route: Route,
    scenario: str | None = None,
) -> RoutePlan:
    atoms = build_atoms(ledger, route)
    legal_sets = [set(atom.legal_matchings) for atom in atoms]
    handover_graphs = [
        one_group_replacement_neighbours(atom.legal_matchings) for atom in atoms
    ]

    start = route.initial_matching
    if not atoms or start not in legal_sets[0]:
        reason = "起点实际领用的配对在起点位置不合法（矩形/许可边界或单张原单重复）"
        return RoutePlan(
            scenario=scenario,
            route=route,
            status="invalid_start",
            atoms=atoms,
            diagnosis={
                "message": reason,
                "start_position": atoms[0].position if atoms else None,
            },
        )

    # BFS over (atom_index, matching).  Parent actions reconstruct the exact
    # executable handover chain.  The full graph is explored so the product can
    # show every reachable grouping at every atom (needed for the blocked
    # diagnosis as well).
    start_node = (0, start)
    parent: dict[tuple[int, Matching], tuple[tuple[int, Matching], tuple] | None] = {
        start_node: None
    }
    discovery_order: list[tuple[int, Matching]] = [start_node]
    queue: list[tuple[int, Matching]] = [start_node]
    head = 0

    while head < len(queue):
        node = queue[head]
        head += 1
        ai, matching = node

        # 1) handovers at this exact position (one group replaced each).
        for neighbour in handover_graphs[ai].get(matching, ()):
            next_node = (ai, neighbour)
            if next_node in parent:
                continue
            out_edge = next(edge for edge in matching if edge not in neighbour)
            in_edge = next(edge for edge in neighbour if edge not in matching)
            parent[next_node] = (
                node,
                ("switch", ai, matching, neighbour, out_edge, in_edge),
            )
            queue.append(next_node)
            discovery_order.append(next_node)

        # 2) travel to the next atom with the held grouping unchanged.
        if ai + 1 < len(atoms):
            carried = matching
            if carried in legal_sets[ai + 1]:
                next_node = (ai + 1, carried)
                if next_node not in parent:
                    parent[next_node] = (node, ("travel", ai, ai + 1, carried))
                    queue.append(next_node)
                    discovery_order.append(next_node)

    end_nodes = [node for node in discovery_order if node[0] == len(atoms) - 1]
    goal_node: tuple[int, Matching] | None = None
    if route.target_matching is not None:
        target_node = (len(atoms) - 1, route.target_matching)
        if target_node in parent:
            goal_node = target_node
    if goal_node is None and end_nodes:
        goal_node = end_nodes[0]

    reachable_by_atom: dict[int, set[Matching]] = {}
    for ai, matching in parent:
        reachable_by_atom.setdefault(ai, set()).add(matching)

    reachable_list = [
        (ai, tuple(sorted(reachable_by_atom.get(ai, set()))))
        for ai in range(len(atoms))
    ]

    if goal_node is None:
        blocked_index = next(
            (ai for ai in range(len(atoms)) if ai not in reachable_by_atom),
            None,
        )
        blocked_atom = atoms[blocked_index] if blocked_index is not None else None
        all_complete = all(bool(atom.legal_matchings) for atom in atoms)
        suffix = route_suffix_points(route, blocked_atom) if blocked_atom else None
        last_index = (
            (blocked_index - 1) if blocked_index is not None else len(atoms) - 1
        )
        last_matchings = tuple(sorted(reachable_by_atom.get(last_index, set())))
        diagnosis = {
            "all_atoms_have_individual_k_matchings": all_complete,
            "first_unreachable_atom_index": blocked_index,
            "blocked_atom_kind": blocked_atom.kind if blocked_atom else None,
            "blocked_position": blocked_atom.position if blocked_atom else None,
            "dead_suffix": suffix,
            "last_reachable_atom_index": last_index,
            "last_reachable_matchings": list(last_matchings),
            "message": (
                "路线各点都能单独配齐固定组数，但不存在从起点实有配对出发、"
                "每次只换一组且沿途持续合法的交接链；从首个不可达原子对应的"
                "位置起，沿路线到终点没有可继续的实有配对。"
                if all_complete
                else "路线上存在无法配齐固定组数的原子。"
            ),
        }
        return RoutePlan(
            scenario=scenario,
            route=route,
            status="blocked",
            atoms=atoms,
            reachable_matchings=reachable_list,
            blocked_atom_index=blocked_index,
            dead_suffix=suffix,
            diagnosis=diagnosis,
        )

    # Reconstruct chronological actions.
    actions: list[tuple] = []
    cursor = goal_node
    while parent[cursor] is not None:
        previous, action = parent[cursor]  # type: ignore[misc]
        actions.append(action)
        cursor = previous
    actions.reverse()

    switches: list[Switch] = []
    seq = 0
    final_matching: Matching = start
    for action in actions:
        if action[0] != "switch":
            continue
        _, ai, before, after, out_edge, in_edge = action
        seq += 1
        atom = atoms[ai]
        switches.append(
            Switch(
                seq=seq,
                atom_index=ai,
                position=atom.position,
                atom_kind=atom.kind,
                before=before,
                after=after,
                replaced_out=out_edge,
                replaced_in=in_edge,
                before_legal=before in legal_sets[ai],
                after_legal=after in legal_sets[ai],
            )
        )
        final_matching = after

    problems = _verify_plan(route, atoms, switches, final_matching)
    return RoutePlan(
        scenario=scenario,
        route=route,
        status="reachable",
        atoms=atoms,
        switches=switches,
        final_matching=final_matching,
        reachable_matchings=reachable_list,
        verification_problems=problems,
    )
