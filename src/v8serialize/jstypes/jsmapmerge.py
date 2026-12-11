"""Merge [`JSMap`][v8serialize.jstypes.JSMap]s captured in independent runtime snapshots.

When runtime snapshots are reopened across processes, their maps use fresh
object keys: objects that look identical to keys in other snapshots are still
independent originals. This module merges the maps of several snapshots into
one queryable [`MergedSnapshotMap`], sharing keys between snapshots only where
a work order of [`KeyApproval`]s explicitly permits specific cross-snapshot
object pairs to merge. Object keys from the same snapshot never merge, and
object keys that merely look equal never merge — identity is preserved.

A group of originals may share one key in the merged map only when every
cross-snapshot pair is approved and all sources read back the same value:
scalar values must be equal under same-value-zero rules, and values that
reference another registered object key must reference keys that merge into
the same group. Groups that can't agree are reported as [`MergeConflict`]s
and their sources are kept separate — no value is picked arbitrarily.

Compliant merges use the fewest object keys; ties are broken by approval cost
and then by the original work-order order.

Examples
--------
Two snapshots each hold two object keys that reference one another. A work
order approves three cross-snapshot pairs, cheapest first:

>>> from v8serialize.jstypes import JSObject
>>> from v8serialize.jstypes.jsmap import JSMap
>>> from v8serialize.jstypes.jsmapmerge import KeyApproval, merge_snapshot_maps

>>> a1, a2 = JSObject(name="A1"), JSObject(name="A2")
>>> b1, b2 = JSObject(name="B1"), JSObject(name="B2")
>>> approvals = [
...     KeyApproval(a1, b1, cost=1),
...     KeyApproval(a1, b2, cost=2),
...     KeyApproval(a2, b1, cost=3),
... ]
>>> merged = merge_snapshot_maps(
...     {"A": JSMap([(a1, a2), (a2, a1)]), "B": JSMap([(b1, b2), (b2, b1)])},
...     approvals,
... )

The cheapest approved pair (a1, b1) is not merged: fewest keys wins, so the
merged map has exactly two keys — the groups {a1, b2} and {a2, b1} — which
reference each other, just like the originals did:

>>> merged.map
JSMap([(JSObject(name='A1'), JSObject(name='A2')), (JSObject(name='A2'), JSObject(name='A1'))])
>>> merged[a1] is a2 and merged[b2] is a2
True
>>> merged[a2] is a1 and merged[b1] is a1
True

Every original entry can be looked back from the merged keys, and the merged
keys can be located from each snapshot's own objects:

>>> merged.origin_items(a1) == {"A": (a1, a2), "B": (b2, b1)}
True
>>> merged.canonical_key("B", b1) is a2
True

If the snapshots disagree on a value — here a2 reads back 1 while b1 reads
back True — the merge reports conflicts and keeps all four keys independent:

>>> merged = merge_snapshot_maps(
...     {"A": JSMap([(a1, a2), (a2, 1)]), "B": JSMap([(b1, True), (b2, b1)])},
...     approvals,
... )
>>> len(merged)
4
>>> [conflict.reason for conflict in merged.conflicts]
['scalar values differ', 'values mix scalars and object references', 'object references resolve to different merged keys']
"""  # noqa: E501

from __future__ import annotations

from collections.abc import Container, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from v8serialize.jstypes._equality import JSSameValueZero, same_value_zero
from v8serialize.jstypes.jsmap import JSMap
from v8serialize.jstypes.jsundefined import JSUndefinedEnum

if TYPE_CHECKING:
    from _typeshed import SupportsKeysAndGetItem


class SnapshotEntry(NamedTuple):
    """An original `(key, value)` entry read from one source snapshot."""

    snapshot: str
    """The name of the snapshot the entry was read from."""
    key: object
    """The original key in the snapshot's map."""
    value: object
    """The original value in the snapshot's map."""


@dataclass(frozen=True)
class KeyApproval:
    """Work-order permission for two object keys to share a merged key.

    Only object keys from *different* snapshots can be approved. Object keys
    within one snapshot are independent originals and can never merge, and
    scalar keys always merge by same-value-zero equality, so neither can be —
    or needs to be — approved.
    """

    key_a: object
    """An object key registered in one snapshot."""
    key_b: object
    """An object key registered in a different snapshot."""
    cost: float = 0.0
    """The approval's cost. Cheaper approvals win when merges tie on key count."""


@dataclass(frozen=True)
class MergeConflict:
    """Source entries that could not share a key or value in the merged map.

    The conflicting sources are preserved in [`origins`]; the merged map keeps
    them as independent entries rather than picking one value arbitrarily.
    """

    origins: tuple[SnapshotEntry, ...]
    """Every original entry involved in the conflict, in snapshot order."""
    reason: str
    """Why the entries could not share a merged key."""

    @property
    def snapshots(self) -> tuple[str, ...]:
        """The snapshots the conflicting entries were read from."""
        return tuple(origin.snapshot for origin in self.origins)

    @property
    def keys(self) -> tuple[object, ...]:
        """The original keys of the conflicting entries."""
        return tuple(origin.key for origin in self.origins)

    @property
    def values(self) -> tuple[object, ...]:
        """The original values of the conflicting entries."""
        return tuple(origin.value for origin in self.origins)


_SCALAR_TYPES: Final = (bool, int, float, str, bytes, JSUndefinedEnum, type(None))


def _is_scalar(value: object) -> bool:
    """Check whether a value compares by same-value-zero rather than identity.

    Mirrors the value-based cases of [`same_value_zero`].
    """
    return isinstance(value, _SCALAR_TYPES)


# A _NodeId identifies one original object key: the same_value_zero() surrogate
# of the object, which is identity-based for non-scalars.
_NodeId = JSSameValueZero

# A value signature identifies what one map entry's value resolves to during a
# merge: ("scalar", surrogate) for same-value-zero-comparable values (including
# objects that aren't registered keys, which compare by identity) or
# ("ref", node id) for references to another registered object key.
_Signature = tuple[str, _NodeId]

_SCALAR: Final = "scalar"
_REF: Final = "ref"

# Objective ordering for candidate partitions: fewest merged keys, then
# cheapest total approval cost, then earliest work-order orders.
_Objective = tuple[int, float, tuple[int, ...]]

_EXCLUDED: Final = object()
"""Sentinel value for groups that conflicted out of the merged map."""


def _value_signature(value: object, node_ids: Container[_NodeId]) -> _Signature:
    if _is_scalar(value):
        return (_SCALAR, same_value_zero(value))
    surrogate = same_value_zero(value)
    if surrogate in node_ids:
        return (_REF, surrogate)
    return (_SCALAR, surrogate)


def _conflict_reason(signatures: Iterable[_Signature]) -> str:
    kinds = {kind for kind, _target in signatures}
    if len(kinds) > 1:
        return "values mix scalars and object references"
    if kinds == {_SCALAR}:
        return "scalar values differ"
    return "object references resolve to different merged keys"


@dataclass
class _ParsedSnapshot:
    jsmap: JSMap[Any, Any]
    entries: list[tuple[object, object]]
    index_of: dict[JSSameValueZero, int]


def _parse_snapshot(
    jsmap: JSMap[Any, Any]
    | SupportsKeysAndGetItem[Any, Any]
    | Iterable[tuple[Any, Any]],
) -> _ParsedSnapshot:
    if not isinstance(jsmap, JSMap):
        jsmap = JSMap(jsmap)
    entries = list(jsmap.items())
    index_of = {
        same_value_zero(key): index for index, (key, _value) in enumerate(entries)
    }
    return _ParsedSnapshot(jsmap=jsmap, entries=entries, index_of=index_of)


@dataclass
class _ComponentContext:
    """Everything needed to merge one connected component of object keys."""

    nodes: list[_NodeId]
    """Node ids in canonical order (snapshot order, then entry order)."""
    coverage: dict[_NodeId, tuple[str, ...]]
    """The snapshots each node's object is a key in, in snapshot order."""
    keys: dict[_NodeId, dict[str, object]]
    values: dict[_NodeId, dict[str, object]]
    signatures: dict[_NodeId, dict[str, _Signature]]
    edges: dict[_NodeId, dict[_NodeId, tuple[float, int]]]
    """Approved pairs within the component, as (cost, work-order order)."""


@dataclass
class _GroupResult:
    key: object
    """The canonical merged key: the earliest snapshot's original."""
    value: object
    """The canonical merged value (_EXCLUDED when the group conflicted out)."""
    members: tuple[SnapshotEntry, ...]
    excluded: bool


@dataclass
class _ComponentResult:
    groups: tuple[_GroupResult, ...]
    conflicts: tuple[MergeConflict, ...]
    group_of_node: dict[_NodeId, _GroupResult]
    canonical_of_node: dict[_NodeId, object]


def _group_items(
    ctx: _ComponentContext, group: Iterable[_NodeId]
) -> list[tuple[_NodeId, str, object, object]]:
    members = set(group)
    return [
        (node, snapshot, ctx.keys[node][snapshot], ctx.values[node][snapshot])
        for node in ctx.nodes
        if node in members
        for snapshot in ctx.coverage[node]
    ]


def _objective(ctx: _ComponentContext, groups: list[list[_NodeId]]) -> _Objective:
    cost = 0.0
    orders: list[int] = []
    for group in groups:
        for index, node in enumerate(group):
            for other in group[index + 1 :]:
                edge_cost, edge_order = ctx.edges[node][other]
                cost += edge_cost
                orders.append(edge_order)
    return (len(groups), cost, tuple(sorted(orders)))


def _candidate_partitions(
    ctx: _ComponentContext,
) -> list[tuple[_Objective, tuple[frozenset[_NodeId], ...]]]:
    """Enumerate every partition into approved, snapshot-disjoint groups."""
    candidates: list[tuple[_Objective, tuple[frozenset[_NodeId], ...]]] = []
    groups: list[list[_NodeId]] = []
    group_snapshots: list[set[str]] = []

    def visit(index: int) -> None:
        if index == len(ctx.nodes):
            candidates.append(
                (_objective(ctx, groups), tuple(frozenset(group) for group in groups))
            )
            return
        node = ctx.nodes[index]
        snapshots = set(ctx.coverage[node])
        for group, covered in zip(groups, group_snapshots, strict=True):
            if not snapshots.isdisjoint(covered):
                continue
            if all(ctx.edges.get(node, {}).get(other) is not None for other in group):
                group.append(node)
                covered |= snapshots
                visit(index + 1)
                covered -= snapshots
                group.pop()
        groups.append([node])
        group_snapshots.append(set(snapshots))
        visit(index + 1)
        groups.pop()
        group_snapshots.pop()

    visit(0)
    return candidates


def _resolve(signature: _Signature, group_of: dict[_NodeId, int]) -> tuple[str, object]:
    kind, target = signature
    if kind == _REF:
        return (_REF, group_of[target])
    return signature


def _check_partition(
    ctx: _ComponentContext, partition: tuple[frozenset[_NodeId], ...]
) -> tuple[list[MergeConflict], dict[int, MergeConflict]]:
    """Check that each group's sources read back the same value.

    Returns the conflicts that invalidate multi-node groups (which another
    partition could avoid) and the hard conflicts of single-node groups (which
    no partition can avoid, so the key is excluded from the merged map).
    """
    group_of = {node: index for index, group in enumerate(partition) for node in group}
    invalid: list[MergeConflict] = []
    hard: dict[int, MergeConflict] = {}
    for index, group in enumerate(partition):
        items = _group_items(ctx, group)
        signatures = [
            ctx.signatures[node][snapshot] for node, snapshot, _key, _value in items
        ]
        resolved = [_resolve(signature, group_of) for signature in signatures]
        if all(item == resolved[0] for item in resolved[1:]):
            continue
        conflict = MergeConflict(
            origins=tuple(
                SnapshotEntry(snapshot, key, value)
                for _node, snapshot, key, value in items
            ),
            reason=_conflict_reason(signatures),
        )
        if len(group) == 1:
            hard[index] = conflict
        else:
            invalid.append(conflict)
    return invalid, hard


def _build_result(
    ctx: _ComponentContext,
    partition: tuple[frozenset[_NodeId], ...],
    hard_conflicts: dict[int, MergeConflict],
    conflicts: tuple[MergeConflict, ...],
) -> _ComponentResult:
    canonical_of_node: dict[_NodeId, object] = {}
    for group in partition:
        canonical_key = _group_items(ctx, group)[0][2]
        for node in group:
            canonical_of_node[node] = canonical_key
    groups: list[_GroupResult] = []
    group_of_node: dict[_NodeId, _GroupResult] = {}
    for index, group in enumerate(partition):
        items = _group_items(ctx, group)
        excluded = index in hard_conflicts
        if excluded:
            value: object = _EXCLUDED
        else:
            kind, target = ctx.signatures[items[0][0]][items[0][1]]
            value = items[0][3] if kind == _SCALAR else canonical_of_node[target]
        group_result = _GroupResult(
            key=items[0][2],
            value=value,
            members=tuple(
                SnapshotEntry(snapshot, key, value)
                for _node, snapshot, key, value in items
            ),
            excluded=excluded,
        )
        groups.append(group_result)
        for node in group:
            group_of_node[node] = group_result
    return _ComponentResult(
        groups=tuple(groups),
        conflicts=conflicts,
        group_of_node=group_of_node,
        canonical_of_node=canonical_of_node,
    )


def _component_fingerprint(ctx: _ComponentContext) -> object:
    """Return a hashable fingerprint of everything a component merge needs."""
    return (
        frozenset((node, ctx.coverage[node]) for node in ctx.nodes),
        frozenset(
            (node, other, cost, order)
            for node in ctx.nodes
            for other, (cost, order) in ctx.edges.get(node, {}).items()
        ),
        frozenset(
            (node, snapshot, signature)
            for node in ctx.nodes
            for snapshot, signature in ctx.signatures[node].items()
        ),
    )


def _resolve_value(
    value: object,
    canonical_of_node: Mapping[_NodeId, object],
    node_ids: Container[_NodeId],
) -> tuple[str, object]:
    kind, target = _value_signature(value, node_ids)
    if kind == _REF:
        return (_REF, same_value_zero(canonical_of_node[target]))
    return (_SCALAR, target)


class MergedSnapshotMap(Mapping[object, object]):
    """A merged, queryable view over the maps of several runtime snapshots.

    Behaves as a read-only [`Mapping`][collections.abc.Mapping] of the merged
    entries. Lookups accept the canonical merged keys as well as any original
    object key from a source snapshot — originals resolve to their merged key.
    Scalar keys keep their usual same-value-zero meaning.

    Use [`canonical_key()`] to locate the merged key for one snapshot's key,
    and [`origin_items()`] to look back the original entries behind a merged
    key. Keys whose sources conflict are not shared; see [`conflicts`].
    """

    __slots__ = (
        "_map",
        "_snapshots",
        "_conflicts",
        "_origins",
        "_canonical_by_snapshot",
        "_canonical_by_object",
        "_components",
    )

    def __init__(
        self,
        *,
        map: JSMap[object, object],
        snapshots: tuple[str, ...],
        conflicts: tuple[MergeConflict, ...],
        origins: dict[JSSameValueZero, dict[str, tuple[object, object]]],
        canonical_by_snapshot: dict[str, dict[JSSameValueZero, object]],
        canonical_by_object: dict[JSSameValueZero, object],
        components: tuple[_ComponentResult, ...],
    ) -> None:
        self._map = map
        self._snapshots = snapshots
        self._conflicts = conflicts
        self._origins = origins
        self._canonical_by_snapshot = canonical_by_snapshot
        self._canonical_by_object = canonical_by_object
        self._components = components

    @property
    def map(self) -> JSMap[object, object]:
        """The merged entries as a [`JSMap`][v8serialize.jstypes.JSMap]."""
        return self._map

    @property
    def snapshots(self) -> tuple[str, ...]:
        """The names of the merged snapshots, in merge order."""
        return self._snapshots

    @property
    def conflicts(self) -> tuple[MergeConflict, ...]:
        """Conflicts reported while merging, cheapest rejected merges first."""
        return self._conflicts

    def __getitem__(self, key: object) -> object:
        if not _is_scalar(key):
            key = self._canonical_by_object.get(same_value_zero(key), key)
        return self._map[key]

    def __iter__(self) -> Iterator[object]:
        return iter(self._map)

    def __len__(self) -> int:
        return len(self._map)

    def canonical_key(self, snapshot: str, key: object) -> object:
        """Locate the merged map key for one snapshot's original key.

        Raises `KeyError` if the snapshot or key is unknown, or if the key's
        sources conflicted and were kept out of the merged map.
        """
        try:
            return self._canonical_by_snapshot[snapshot][same_value_zero(key)]
        except KeyError:
            raise KeyError(
                f"no merged key for key {key!r} in snapshot {snapshot!r}"
            ) from None

    def origin_items(self, key: object) -> dict[str, tuple[object, object]]:
        """Look back every original `(key, value)` entry behind a merged key.

        Accepts a canonical merged key or any original object key. Returns a
        dict mapping each source snapshot to its own `(key, value)` pair, with
        the original references intact.
        """
        surrogate = same_value_zero(key)
        if not _is_scalar(key):
            surrogate = same_value_zero(self._canonical_by_object.get(surrogate, key))
        try:
            return dict(self._origins[surrogate])
        except KeyError:
            raise KeyError(f"no merged origins for key {key!r}") from None

    def origin_keys(self, key: object) -> dict[str, object]:
        """Look back the original key each snapshot used for a merged key."""
        return {
            snapshot: original_key
            for snapshot, (original_key, _value) in self.origin_items(key).items()
        }

    def origin_key(self, snapshot: str, key: object) -> object:
        """Look back one snapshot's original key for a merged key."""
        return self.origin_items(key)[snapshot][0]

    def origin_value(self, snapshot: str, key: object) -> object:
        """Look back one snapshot's original value for a merged key."""
        return self.origin_items(key)[snapshot][1]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, MergedSnapshotMap):
            return self._map == other._map and self._conflicts == other._conflicts
        if isinstance(other, Mapping):
            return self._map == other
        return NotImplemented

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}({self._map!r}, "
            f"snapshots={self._snapshots!r}, conflicts={self._conflicts!r})"
        )


class SnapshotMapMerger:
    """Incrementally merge the maps of independently reopened runtime snapshots.

    Snapshots and approvals can be registered once and re-merged as sources
    change. Merge results for components of object keys that are unrelated to
    a change are reused from the merger's cache — only affected components are
    re-evaluated, and snapshots that didn't change are never re-read. When
    nothing changed, [`merge()`] returns the same result object.

    Examples
    --------
    >>> from v8serialize.jstypes import JSObject
    >>> from v8serialize.jstypes.jsmap import JSMap
    >>> from v8serialize.jstypes.jsmapmerge import SnapshotMapMerger

    >>> a1, a2 = JSObject(name="A1"), JSObject(name="A2")
    >>> b1, b2 = JSObject(name="B1"), JSObject(name="B2")
    >>> merger = SnapshotMapMerger()
    >>> merger.set_snapshot("A", JSMap([(a1, a2), (a2, a1)]))
    >>> merger.set_snapshot("B", JSMap([(b1, b2), (b2, b1)]))
    >>> merger.approve(a1, b2)
    >>> merger.approve(a2, b1)
    >>> merged = merger.merge()
    >>> merged.map
    JSMap([(JSObject(name='A1'), JSObject(name='A2')), (JSObject(name='A2'), JSObject(name='A1'))])
    >>> merger.merge() is merged
    True
    """  # noqa: E501

    def __init__(self) -> None:
        self._parsed: dict[str, _ParsedSnapshot] = {}
        self._approvals: list[KeyApproval] = []
        self._version = 0
        self._merged_version = -1
        self._last_result: MergedSnapshotMap | None = None
        self._component_cache: dict[object, _ComponentResult] = {}
        self._component_evaluation_count = 0

    @property
    def snapshots(self) -> tuple[str, ...]:
        """The names of the registered snapshots, in registration order."""
        return tuple(self._parsed)

    @property
    def approvals(self) -> tuple[KeyApproval, ...]:
        """The registered work-order approvals, in work-order order."""
        return tuple(self._approvals)

    @property
    def component_evaluation_count(self) -> int:
        """How many component merges have actually been computed.

        Unchanged components are served from the merger's cache, so this only
        grows when a snapshot or approval change affects a component — not
        with the number of unrelated object pools.
        """
        return self._component_evaluation_count

    def set_snapshot(
        self,
        name: str,
        jsmap: JSMap[Any, Any]
        | SupportsKeysAndGetItem[Any, Any]
        | Iterable[tuple[Any, Any]],
    ) -> None:
        """Register or replace one snapshot's map under `name`."""
        self._parsed[name] = _parse_snapshot(jsmap)
        self._version += 1

    def remove_snapshot(self, name: str) -> None:
        """Remove a previously registered snapshot."""
        del self._parsed[name]
        self._version += 1

    def approve(self, key_a: object, key_b: object, *, cost: float = 0.0) -> None:
        """Add a work-order approval for two cross-snapshot object keys.

        Approvals are applied in registration order when merges tie. The
        approval is validated against the registered snapshots when merging;
        approvals whose objects aren't registered snapshot keys (any more)
        simply don't apply.
        """
        if cost < 0:
            raise ValueError(f"approval cost must be >= 0, got {cost!r}")
        self._approvals.append(KeyApproval(key_a, key_b, cost))
        self._version += 1

    def merge(self) -> MergedSnapshotMap:
        """Merge the registered snapshots into one queryable map.

        Returns the cached result object if nothing changed since the last
        merge.
        """
        if self._last_result is not None and self._merged_version == self._version:
            return self._last_result
        result = self._merge()
        self._last_result = result
        self._merged_version = self._version
        return result

    def _merge(self) -> MergedSnapshotMap:
        snapshot_order = tuple(self._parsed)
        snapshot_index = {name: index for index, name in enumerate(snapshot_order)}

        coverage: dict[_NodeId, list[str]] = {}
        keys: dict[_NodeId, dict[str, object]] = {}
        values: dict[_NodeId, dict[str, object]] = {}
        scalars: dict[JSSameValueZero, dict[str, tuple[object, object]]] = {}
        for snapshot in snapshot_order:
            for key, value in self._parsed[snapshot].entries:
                surrogate = same_value_zero(key)
                if _is_scalar(key):
                    scalars.setdefault(surrogate, {})[snapshot] = (key, value)
                else:
                    coverage.setdefault(surrogate, []).append(snapshot)
                    keys.setdefault(surrogate, {})[snapshot] = key
                    values.setdefault(surrogate, {})[snapshot] = value

        node_ids = frozenset(keys)

        signatures: dict[_NodeId, dict[str, _Signature]] = {}
        ref_edges: dict[_NodeId, set[_NodeId]] = {}
        for node, snapshot_values in values.items():
            for snapshot, value in snapshot_values.items():
                signature = _value_signature(value, node_ids)
                signatures.setdefault(node, {})[snapshot] = signature
                if signature[0] == _REF:
                    ref_edges.setdefault(node, set()).add(signature[1])
                    ref_edges.setdefault(signature[1], set()).add(node)

        edges = self._approval_edges(coverage)

        components = _connected_components(
            node_ids,
            (
                (node, other)
                for pairs in (edges, ref_edges)
                for node, others in pairs.items()
                for other in others
            ),
        )

        def node_sort_key(node: _NodeId) -> tuple[int, int]:
            return min(
                (snapshot_index[snapshot], self._parsed[snapshot].index_of[node])
                for snapshot in coverage[node]
            )

        contexts = []
        for members in components:
            member_set = set(members)
            nodes = sorted(members, key=node_sort_key)
            contexts.append(
                _ComponentContext(
                    nodes=nodes,
                    coverage={
                        node: tuple(
                            sorted(coverage[node], key=snapshot_index.__getitem__)
                        )
                        for node in nodes
                    },
                    keys={node: keys[node] for node in nodes},
                    values={node: values[node] for node in nodes},
                    signatures={node: signatures[node] for node in nodes},
                    edges={
                        node: {
                            other: edge
                            for other, edge in edges.get(node, {}).items()
                            if other in member_set
                        }
                        for node in nodes
                    },
                )
            )
        contexts.sort(key=lambda ctx: node_sort_key(ctx.nodes[0]))

        results = []
        for ctx in contexts:
            fingerprint = _component_fingerprint(ctx)
            result = self._component_cache.get(fingerprint)
            if result is None:
                result = self._evaluate_component(ctx)
                self._component_cache[fingerprint] = result
            results.append(result)

        return self._assemble(snapshot_order, scalars, results, node_ids)

    def _approval_edges(
        self, coverage: Mapping[_NodeId, list[str]]
    ) -> dict[_NodeId, dict[_NodeId, tuple[float, int]]]:
        edges: dict[_NodeId, dict[_NodeId, tuple[float, int]]] = {}
        for order, approval in enumerate(self._approvals):
            key_a, key_b = approval.key_a, approval.key_b
            if _is_scalar(key_a) or _is_scalar(key_b):
                raise ValueError(
                    "approvals apply to object keys, not same-value-zero "
                    f"scalars: {key_a!r}, {key_b!r}"
                )
            node_a, node_b = same_value_zero(key_a), same_value_zero(key_b)
            if node_a == node_b:
                raise ValueError(
                    f"approval keys must be two different objects: {key_a!r}"
                )
            if node_a not in coverage or node_b not in coverage:
                # Approvals for objects that aren't registered keys simply
                # don't apply — snapshots may come and go under a static work
                # order.
                continue
            shared = sorted(set(coverage[node_a]) & set(coverage[node_b]))
            if shared:
                raise ValueError(
                    "approval objects are independent keys in the same "
                    f"snapshot(s) {shared!r} and can never merge: "
                    f"{key_a!r}, {key_b!r}"
                )
            candidate = (approval.cost, order)
            existing = edges.get(node_a, {}).get(node_b)
            if existing is None or candidate < existing:
                edges.setdefault(node_a, {})[node_b] = candidate
                edges.setdefault(node_b, {})[node_a] = candidate
        return edges

    def _evaluate_component(self, ctx: _ComponentContext) -> _ComponentResult:
        self._component_evaluation_count += 1
        candidates = _candidate_partitions(ctx)
        candidates.sort(key=lambda candidate: candidate[0])
        conflicts: list[MergeConflict] = []
        seen: set[frozenset[tuple[str, JSSameValueZero]]] = set()

        def record(conflict: MergeConflict) -> None:
            conflict_key = frozenset(
                (origin.snapshot, same_value_zero(origin.key))
                for origin in conflict.origins
            )
            if conflict_key not in seen:
                seen.add(conflict_key)
                conflicts.append(conflict)

        for _objective, partition in candidates:
            invalid, hard = _check_partition(ctx, partition)
            for conflict in invalid:
                record(conflict)
            if invalid:
                continue
            for conflict in hard.values():
                record(conflict)
            return _build_result(ctx, partition, hard, tuple(conflicts))
        raise AssertionError(  # pragma: no cover
            "the all-singletons partition is always value-compatible"
        )

    def _assemble(
        self,
        snapshot_order: tuple[str, ...],
        scalars: Mapping[JSSameValueZero, Mapping[str, tuple[object, object]]],
        results: list[_ComponentResult],
        node_ids: Container[_NodeId],
    ) -> MergedSnapshotMap:
        group_of_node: dict[_NodeId, _GroupResult] = {}
        canonical_of_node: dict[_NodeId, object] = {}
        conflicts: list[MergeConflict] = []
        for result in results:
            group_of_node.update(result.group_of_node)
            canonical_of_node.update(result.canonical_of_node)
            conflicts.extend(result.conflicts)

        # Scalar keys are shared when every snapshot's value for the key
        # resolves to the same thing; otherwise the key is kept out of the
        # merged map and reported as a conflict.
        scalar_canonical: dict[JSSameValueZero, tuple[object, object, bool]] = {}
        for surrogate, per_snapshot in scalars.items():
            entries = [
                (snapshot, per_snapshot[snapshot])
                for snapshot in snapshot_order
                if snapshot in per_snapshot
            ]
            resolved = [
                _resolve_value(value, canonical_of_node, node_ids)
                for _snapshot, (_key, value) in entries
            ]
            if all(item == resolved[0] for item in resolved[1:]):
                kind, target = _value_signature(entries[0][1][1], node_ids)
                canonical_value = (
                    entries[0][1][1] if kind == _SCALAR else canonical_of_node[target]
                )
                scalar_canonical[surrogate] = (entries[0][1][0], canonical_value, False)
            else:
                scalar_canonical[surrogate] = (entries[0][1][0], None, True)
                conflicts.append(
                    MergeConflict(
                        origins=tuple(
                            SnapshotEntry(snapshot, key, value)
                            for snapshot, (key, value) in entries
                        ),
                        reason=_conflict_reason(
                            _value_signature(value, node_ids)
                            for _snapshot, (_key, value) in entries
                        ),
                    )
                )

        merged: JSMap[object, object] = JSMap()
        origins: dict[JSSameValueZero, dict[str, tuple[object, object]]] = {}
        canonical_by_snapshot: dict[str, dict[JSSameValueZero, object]] = {
            snapshot: {} for snapshot in snapshot_order
        }
        canonical_by_object: dict[JSSameValueZero, object] = {}
        emitted: set[JSSameValueZero] = set()

        for snapshot in snapshot_order:
            for key, _value in self._parsed[snapshot].entries:
                surrogate = same_value_zero(key)
                if _is_scalar(key):
                    canonical_key, canonical_value, excluded = scalar_canonical[
                        surrogate
                    ]
                    if excluded:
                        continue
                    members = [
                        SnapshotEntry(other, *scalars[surrogate][other])
                        for other in snapshot_order
                        if other in scalars[surrogate]
                    ]
                else:
                    group = group_of_node[surrogate]
                    if group.excluded:
                        continue
                    canonical_key, canonical_value = group.key, group.value
                    members = list(group.members)
                    canonical_by_object[surrogate] = canonical_key
                canonical_by_snapshot[snapshot][surrogate] = canonical_key
                canonical_surrogate = same_value_zero(canonical_key)
                if canonical_surrogate in emitted:
                    continue
                emitted.add(canonical_surrogate)
                merged[canonical_key] = canonical_value
                origins[canonical_surrogate] = {
                    member.snapshot: (member.key, member.value) for member in members
                }

        return MergedSnapshotMap(
            map=merged,
            snapshots=snapshot_order,
            conflicts=tuple(conflicts),
            origins=origins,
            canonical_by_snapshot=canonical_by_snapshot,
            canonical_by_object=canonical_by_object,
            components=tuple(results),
        )


def _connected_components(
    nodes: Iterable[_NodeId], edges: Iterable[tuple[_NodeId, _NodeId]]
) -> list[list[_NodeId]]:
    parent = {node: node for node in nodes}

    def find(node: _NodeId) -> _NodeId:
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:
            parent[node], node = root, parent[node]
        return root

    for node_a, node_b in edges:
        parent[find(node_a)] = find(node_b)

    components: dict[_NodeId, list[_NodeId]] = {}
    for node in nodes:
        components.setdefault(find(node), []).append(node)
    return list(components.values())


def merge_snapshot_maps(
    snapshots: Mapping[
        str,
        JSMap[Any, Any] | SupportsKeysAndGetItem[Any, Any] | Iterable[tuple[Any, Any]],
    ],
    approvals: Iterable[
        KeyApproval | tuple[object, object] | tuple[object, object, float]
    ] = (),
) -> MergedSnapshotMap:
    """Merge the maps of several runtime snapshots into one queryable map.

    Parameters
    ----------
    snapshots
        The snapshot maps to merge, as a mapping of snapshot name to `JSMap`
        (or anything a `JSMap` can be built from). Names define the order
        used for canonical keys and merged entry order.
    approvals
        The work order of approved cross-snapshot object key pairs, as
        [`KeyApproval`]s or `(key_a, key_b[, cost])` tuples, cheapest intent
        first.

    Returns
    -------
    :
        The [`MergedSnapshotMap`] for the snapshots.

    See Also
    --------
    [`SnapshotMapMerger`] : the incremental equivalent for changing sources.
    """
    merger = SnapshotMapMerger()
    for name, jsmap in snapshots.items():
        merger.set_snapshot(name, jsmap)
    for approval in approvals:
        if isinstance(approval, KeyApproval):
            merger.approve(approval.key_a, approval.key_b, cost=approval.cost)
        else:
            key_a, key_b, *rest = approval
            merger.approve(key_a, key_b, cost=rest[0] if rest else 0.0)
    return merger.merge()
