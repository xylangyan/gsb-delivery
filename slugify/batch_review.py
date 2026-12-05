"""Opt-in batch short-name reconciliation across two review workstations.

The ordinary :func:`slugify.slugify` entry point and the frozen legacy pipeline
are untouched by this module.  Every review pass here is a real
``slugify(..., algorithm='modern')`` call driven by an :class:`ApprovedConfig`
that records the actual literal replacements, stop words and positive length
cap the intake desk approved.

The planning model is deliberately order-agnostic at the analysis level:

* Each ``(archive, config)`` pair has one deterministic review chain
  ``initial -> name -> ... -> stable`` (or a detected cycle/divergence),
  computed with real slugify calls and cached.
* An archive occupies every node of its chain while it waits at that
  intermediate receipt.  Because workstations may interleave different
  archives and may wait at any step, every combination of chain positions is
  reachable; a joint selection is safe exactly when the chain node sets are
  pairwise disjoint and never touch a signed alias.  This is a set
  intersection check, not an enumeration of workstation permutations.
* The shortest actual conflict replay is extracted with a memoized BFS over
  joint position states; interleavings that reach the same position tuple are
  merged, so all workstation orderings are never unfolded separately.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from itertools import product
from typing import Mapping, Sequence

from .slugify import ReplacementStage, slugify

__all__ = [
    "ApprovedConfig",
    "ArchiveItem",
    "BatchRegistry",
    "ReviewCall",
    "ChainTrace",
    "PlanChoice",
    "OccupancyHit",
    "SelectionAnalysis",
    "ReplayStep",
    "ConflictReplay",
    "PlanResult",
    "review_name",
    "repeat_application",
    "trace_chain",
    "analyze_selection",
    "shortest_conflict_replay",
    "plan_release",
    "cost_of_selection",
]


@dataclass(frozen=True)
class ApprovedConfig:
    """One approved review configuration for an archive.

    ``replacements`` are ordered literal ``(old, new)`` rules; ``stopwords``
    are whole dash-separated tokens removed before post replacements;
    ``max_length`` is the positive emitted-length cap (``0`` means unlimited,
    kept for completeness).  ``license_cost`` is the intake desk's change
    license cost for approving this configuration record; the same record may
    be referenced by many archives and is paid once by a batch plan.
    """

    config_id: str
    replacements: tuple[tuple[str, str], ...] = ()
    stopwords: tuple[str, ...] = ()
    max_length: int = 0
    license_cost: int = 1
    replacement_stage: ReplacementStage = "post"
    separator: str = "-"
    title: str = ""

    def review(self, name: str) -> str:
        """Apply this approved configuration to one receipt short name."""
        return review_name(name, self)


@dataclass(frozen=True)
class ArchiveItem:
    """One archive in the intake batch.

    ``initial`` is the actual initial short name and is occupied from the
    first instant (an archive whose config never moves still occupies it).
    ``option_config_ids`` is the set of configurations approved for this
    archive; the same archive keeps one selected config for its whole chain.
    ``station`` pins the workstation that performs its replay steps.
    """

    item_id: str
    title: str
    initial: str
    option_config_ids: tuple[str, ...]
    station: str = "WS-1"


@dataclass(frozen=True)
class BatchRegistry:
    """The intake desk's record: configuration table, archives, signed aliases."""

    question_id: str
    configs: Mapping[str, ApprovedConfig]
    items: tuple[ArchiveItem, ...]
    signed_aliases: frozenset[str] = frozenset()
    stations: tuple[str, ...] = ("WS-1", "WS-2")

    def config(self, config_id: str) -> ApprovedConfig:
        return self.configs[config_id]

    def item(self, item_id: str) -> ArchiveItem:
        for archive in self.items:
            if archive.item_id == item_id:
                return archive
        raise KeyError(f"unknown archive item: {item_id}")


@dataclass(frozen=True)
class ReviewCall:
    """One real slugify review pass."""

    step: int
    source: str
    output: str


@dataclass(frozen=True)
class ChainTrace:
    """Deterministic repeated-application trace for one item/config pair."""

    item_id: str
    config_id: str
    initial: str
    nodes: tuple[str, ...]
    calls: tuple[ReviewCall, ...]
    status: str  # "stable" | "cycle" | "divergent"
    stable_name: str | None
    cycle_nodes: tuple[str, ...]


@dataclass(frozen=True)
class PlanChoice:
    """The single config an archive follows from its initial name to stable."""

    item_id: str
    config_id: str


@dataclass(frozen=True)
class OccupancyHit:
    """A reachable occupation violation and the minimum advances to reach it."""

    kind: str  # "pair" (two archives same name) | "alias" (signed alias)
    name: str
    depth: int
    item_id_a: str
    node_index_a: int
    item_id_b: str | None = None
    node_index_b: int | None = None


@dataclass(frozen=True)
class SelectionAnalysis:
    """Universal-order verdict for one config selection."""

    choices: tuple[PlanChoice, ...]
    traces: tuple[ChainTrace, ...]
    hits: tuple[OccupancyHit, ...]
    chains_stable: bool
    safe: bool
    min_conflict_depth: int | None


@dataclass(frozen=True)
class ReplayStep:
    """One workstation action in a shortest conflict replay."""

    order: int
    station: str
    item_id: str
    config_id: str
    source: str
    target: str
    position_after: int
    occupied_after: tuple[tuple[str, str], ...]
    collision: bool
    collision_detail: str


@dataclass(frozen=True)
class ConflictReplay:
    """A shortest sequence of workstation passes ending in an occupation clash."""

    depth: int
    hit: OccupancyHit
    steps: tuple[ReplayStep, ...]
    final_occupancy: tuple[tuple[str, str], ...]
    states_explored: int = 0


@dataclass(frozen=True)
class PlanResult:
    """The minimum license-cost jointly releasable selection for a registry."""

    registry: BatchRegistry
    choices: tuple[PlanChoice, ...]
    analysis: SelectionAnalysis
    cost_distinct: int
    cost_per_use: int
    distinct_config_ids: tuple[str, ...]
    assignments_evaluated: int


def review_name(name: str, config: ApprovedConfig) -> str:
    """Run the public modern slugify entry with the config's recorded knobs."""
    return slugify(
        name,
        algorithm="modern",
        replacements=list(config.replacements),
        stopwords=list(config.stopwords),
        max_length=config.max_length,
        replacement_stage=config.replacement_stage,
        separator=config.separator,
    )


def repeat_application(
    initial: str, config: ApprovedConfig, passes: int
) -> tuple[str, ...]:
    """Apply one single configuration repeatedly and return every output."""
    current = initial
    outputs: list[str] = []
    for _ in range(passes):
        current = review_name(current, config)
        outputs.append(current)
    return tuple(outputs)


def trace_chain(
    item_id: str,
    config: ApprovedConfig,
    initial: str,
    max_passes: int = 128,
) -> ChainTrace:
    """Walk the deterministic review chain using real slugify calls.

    A self-loop proves the true stable name.  Revisiting an earlier node that
    is not the current name records a legal cycle (e.g. alpha -> beta ->
    alpha).  Exhausting ``max_passes`` without repetition is reported as
    divergent rather than pretending a stable name exists.
    """
    nodes: list[str] = [initial]
    first_index: dict[str, int] = {initial: 0}
    calls: list[ReviewCall] = []
    current = initial
    status = "divergent"
    stable_name: str | None = None
    cycle_nodes: tuple[str, ...] = ()

    for step in range(max_passes):
        output = review_name(current, config)
        calls.append(ReviewCall(step=step, source=current, output=output))
        if output == current:
            status = "stable"
            stable_name = current
            break
        previous = first_index.get(output)
        if previous is not None:
            status = "cycle"
            cycle_nodes = tuple(nodes[previous:])
            break
        first_index[output] = len(nodes)
        nodes.append(output)
        current = output

    return ChainTrace(
        item_id=item_id,
        config_id=config.config_id,
        initial=initial,
        nodes=tuple(nodes),
        calls=tuple(calls),
        status=status,
        stable_name=stable_name,
        cycle_nodes=cycle_nodes,
    )


def _choice_map(
    choices: Sequence[PlanChoice] | Mapping[str, str],
) -> dict[str, str]:
    if isinstance(choices, Mapping):
        return dict(choices)
    return {choice.item_id: choice.config_id for choice in choices}


def _trace_cache_key(item_id: str, config_id: str) -> tuple[str, str]:
    return (item_id, config_id)


def get_trace(
    registry: BatchRegistry,
    item_id: str,
    config_id: str,
    cache: dict[tuple[str, str], ChainTrace] | None = None,
) -> ChainTrace:
    key = _trace_cache_key(item_id, config_id)
    if cache is not None and key in cache:
        return cache[key]
    trace = trace_chain(item_id, registry.config(config_id), registry.item(item_id).initial)
    if cache is not None:
        cache[key] = trace
    return trace


def analyze_selection(
    registry: BatchRegistry,
    choices: Sequence[PlanChoice] | Mapping[str, str],
    cache: dict[tuple[str, str], ChainTrace] | None = None,
) -> SelectionAnalysis:
    """Verify a selection under every allowed interleaving.

    Reachability of any combination of chain positions means safety is decided
    by disjoint chain node sets plus signed-alias exclusion; no order
    enumeration is performed here.
    """
    choice_map = _choice_map(choices)
    ordered_choices = tuple(
        PlanChoice(item.item_id, choice_map[item.item_id]) for item in registry.items
    )
    traces = tuple(
        get_trace(registry, item.item_id, choice_map[item.item_id], cache)
        for item in registry.items
    )

    hits: list[OccupancyHit] = []
    for trace in traces:
        for index, name in enumerate(trace.nodes):
            if name in registry.signed_aliases:
                hits.append(
                    OccupancyHit(
                        kind="alias",
                        name=name,
                        depth=index,
                        item_id_a=trace.item_id,
                        node_index_a=index,
                    )
                )

    for left in range(len(traces)):
        trace_a = traces[left]
        index_a = {name: i for i, name in enumerate(trace_a.nodes)}
        for right in range(left + 1, len(traces)):
            trace_b = traces[right]
            index_b = {name: i for i, name in enumerate(trace_b.nodes)}
            for name, pos_a in index_a.items():
                pos_b = index_b.get(name)
                if pos_b is not None:
                    hits.append(
                        OccupancyHit(
                            kind="pair",
                            name=name,
                            depth=pos_a + pos_b,
                            item_id_a=trace_a.item_id,
                            node_index_a=pos_a,
                            item_id_b=trace_b.item_id,
                            node_index_b=pos_b,
                        )
                    )

    hits.sort(key=lambda hit: (hit.depth, hit.kind, hit.name, hit.item_id_a))
    chains_stable = all(trace.status == "stable" for trace in traces)
    safe = chains_stable and not hits
    min_depth = hits[0].depth if hits else None
    return SelectionAnalysis(
        choices=ordered_choices,
        traces=traces,
        hits=tuple(hits),
        chains_stable=chains_stable,
        safe=safe,
        min_conflict_depth=min_depth,
    )


def _collision_at(
    registry: BatchRegistry,
    traces: Sequence[ChainTrace],
    state: Sequence[int],
) -> OccupancyHit | None:
    occupied: list[tuple[str, str, int]] = []
    for i, position in enumerate(state):
        trace = traces[i]
        name = trace.nodes[position]
        occupied.append((registry.items[i].item_id, name, position))
        if name in registry.signed_aliases:
            return OccupancyHit(
                kind="alias",
                name=name,
                depth=sum(state),
                item_id_a=registry.items[i].item_id,
                node_index_a=position,
            )
    seen: dict[str, list[tuple[str, int]]] = {}
    for item_id, name, position in occupied:
        seen.setdefault(name, []).append((item_id, position))
    for name, occupants in seen.items():
        if len(occupants) > 1:
            (item_a, pos_a), (item_b, pos_b) = occupants[0], occupants[1]
            return OccupancyHit(
                kind="pair",
                name=name,
                depth=sum(state),
                item_id_a=item_a,
                node_index_a=pos_a,
                item_id_b=item_b,
                node_index_b=pos_b,
            )
    return None


def shortest_conflict_replay(
    registry: BatchRegistry,
    choices: Sequence[PlanChoice] | Mapping[str, str],
    cache: dict[tuple[str, str], ChainTrace] | None = None,
) -> ConflictReplay | None:
    """BFS the joint position graph for the shortest workstation conflict.

    States are position tuples; advancing one archive by one review pass is
    one edge.  Visited states merge the different interleavings that reach the
    same receipts, so workstation permutations are not unfolded.  Returns
    ``None`` when the selection is conflict-free (and all chains stable).
    """
    choice_map = _choice_map(choices)
    traces = tuple(
        get_trace(registry, item.item_id, choice_map[item.item_id], cache)
        for item in registry.items
    )
    size = len(registry.items)
    max_position = [len(trace.nodes) - 1 for trace in traces]
    start: tuple[int, ...] = (0,) * size

    queue: deque[tuple[tuple[int, ...], tuple[int, ...]]] = deque()
    queue.append((start, ()))
    visited: set[tuple[int, ...]] = {start}

    while queue:
        state, path = queue.popleft()
        hit = _collision_at(registry, traces, state)
        if hit is not None:
            if not path:
                occupancy = tuple(
                    (registry.items[i].item_id, traces[i].nodes[state[i]])
                    for i in range(size)
                )
                return ConflictReplay(
                    depth=0,
                    hit=hit,
                    steps=(),
                    final_occupancy=occupancy,
                    states_explored=len(visited),
                )
            positions = [0] * size
            steps: list[ReplayStep] = []
            for order, action_index in enumerate(path, start=1):
                previous = positions[action_index]
                source = traces[action_index].nodes[previous]
                target = traces[action_index].nodes[previous + 1]
                positions[action_index] = previous + 1
                occupied_after = tuple(
                    (registry.items[i].item_id, traces[i].nodes[positions[i]])
                    for i in range(size)
                )
                step_hit = _collision_at(registry, traces, tuple(positions))
                collision = step_hit is not None
                detail = ""
                if collision and step_hit is not None:
                    if step_hit.kind == "alias":
                        detail = (
                            f"{step_hit.item_id_a} occupies signed alias "
                            f"'{step_hit.name}'"
                        )
                    else:
                        detail = (
                            f"'{step_hit.name}' occupied by "
                            f"{step_hit.item_id_a}@node{step_hit.node_index_a} "
                            f"and {step_hit.item_id_b}@node{step_hit.node_index_b}"
                        )
                archive = registry.items[action_index]
                steps.append(
                    ReplayStep(
                        order=order,
                        station=archive.station,
                        item_id=archive.item_id,
                        config_id=choice_map[archive.item_id],
                        source=source,
                        target=target,
                        position_after=positions[action_index],
                        occupied_after=occupied_after,
                        collision=collision,
                        collision_detail=detail,
                    )
                )
            final_occupancy = tuple(
                (registry.items[i].item_id, traces[i].nodes[state[i]])
                for i in range(size)
            )
            return ConflictReplay(
                depth=len(path),
                hit=hit,
                steps=tuple(steps),
                final_occupancy=final_occupancy,
                states_explored=len(visited),
            )

        for action_index in range(size):
            if state[action_index] >= max_position[action_index]:
                continue
            next_state = list(state)
            next_state[action_index] += 1
            next_tuple = tuple(next_state)
            if next_tuple not in visited:
                visited.add(next_tuple)
                queue.append((next_tuple, path + (action_index,)))

    return None


def cost_of_selection(
    registry: BatchRegistry, choices: Sequence[PlanChoice] | Mapping[str, str]
) -> tuple[int, int, tuple[str, ...]]:
    """Return (distinct-license cost, per-archive usage cost, distinct ids)."""
    choice_map = _choice_map(choices)
    config_ids = [choice_map[item.item_id] for item in registry.items]
    distinct_ids = tuple(sorted(set(config_ids)))
    distinct_cost = sum(registry.configs[cid].license_cost for cid in distinct_ids)
    usage_cost = sum(registry.configs[cid].license_cost for cid in config_ids)
    return distinct_cost, usage_cost, distinct_ids


def plan_release(registry: BatchRegistry) -> PlanResult:
    """Enumerate approved config assignments and return the cheapest safe one.

    Assignments are evaluated by the order-independent set analysis; traces are
    computed once per item/config and shared.  The objective is the sum of
    license costs over the *distinct* selected configuration records (a reused
    approved config is licensed once); ties break on per-archive usage cost and
    then the deterministic choice tuple.  Raises ``ValueError`` if no
    assignment can be jointly released.
    """
    cache: dict[tuple[str, str], ChainTrace] = {}
    for archive in registry.items:
        for config_id in archive.option_config_ids:
            get_trace(registry, archive.item_id, config_id, cache)

    option_lists = [archive.option_config_ids for archive in registry.items]
    best: PlanResult | None = None
    best_key: tuple[int, int, tuple[str, ...]] | None = None
    evaluated = 0

    for combo in product(*option_lists):
        evaluated += 1
        choices = tuple(
            PlanChoice(archive.item_id, config_id)
            for archive, config_id in zip(registry.items, combo)
        )
        analysis = analyze_selection(registry, choices, cache=cache)
        if not analysis.safe:
            continue
        distinct_cost, usage_cost, distinct_ids = cost_of_selection(registry, choices)
        key = (
            distinct_cost,
            usage_cost,
            tuple(f"{choice.item_id}={choice.config_id}" for choice in choices),
        )
        if best_key is None or key < best_key:
            best_key = key
            best = PlanResult(
                registry=registry,
                choices=choices,
                analysis=analysis,
                cost_distinct=distinct_cost,
                cost_per_use=usage_cost,
                distinct_config_ids=distinct_ids,
                assignments_evaluated=evaluated,
            )

    if best is None:
        raise ValueError(
            f"no jointly releasable config selection for batch {registry.question_id}"
        )
    return best
