r"""Legacy UUIDv1 material ledgers -> sortable UUIDv6 index.

Material identity is ``(source, row)``: the source database and the original
ledger row.  A UUIDv1 value belongs to that identity; it is not a global
identity.  Two sources may therefore carry the same UUIDv1 bytes for two
different materials.

Only the 14-bit ``clock_seq`` is reassigned.  The timestamp, node, variant,
and, for an explicitly preserved official value, every other field are read
from the actual UUID bytes rather than from a rendered display string.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Iterable, Iterator, Mapping, Optional, Sequence, Tuple, Union

from . import UUID, uuid1_to_uuid6, uuid6_to_uuid1

CLOCK_SEQ_MAX = (1 << 14) - 1
CLOCK_SEQ_COUNT = 1 << 14

MaterialKey = Tuple[str, int]
SeqRange = Tuple[int, int]
RangeSpec = Union[int, SeqRange, Sequence[Union[int, SeqRange]]]

_FULL_MASK = (1 << CLOCK_SEQ_COUNT) - 1


def _key(value: Union[MaterialKey, "LegacyRow"]) -> MaterialKey:
    if isinstance(value, LegacyRow):
        return value.key
    return (str(value[0]), int(value[1]))


def _as_uuid6(value: Union[UUID, uuid.UUID, str]) -> UUID:
    if isinstance(value, UUID):
        parsed = value
    elif isinstance(value, uuid.UUID):
        parsed = UUID(hex=value.hex, is_safe=value.is_safe)
    else:
        parsed = UUID(hex=str(value))
    if parsed.version != 6:
        raise ValueError(f"UUIDv6 required, got version {parsed.version}")
    return parsed


@dataclass(frozen=True)
class LegacyRow:
    """A row in an old material ledger."""

    source: str
    row: int
    uuid1: Union[uuid.UUID, UUID, str]

    @property
    def key(self) -> MaterialKey:
        return (str(self.source), int(self.row))

    @property
    def original(self) -> uuid.UUID:
        value = self.uuid1
        if isinstance(value, uuid.UUID):
            parsed = value
        else:
            parsed = uuid.UUID(hex=str(value))
        if parsed.version != 1:
            raise ValueError(f"{self.key}: UUIDv1 required, got version {parsed.version}")
        return parsed

    @property
    def baseline(self) -> UUID:
        return uuid1_to_uuid6(self.original)

    @property
    def time(self) -> int:
        return self.baseline.time

    @property
    def node(self) -> int:
        return self.baseline.node

    @property
    def clock_seq(self) -> int:
        return self.baseline.clock_seq


@dataclass(frozen=True)
class OfficialEntry:
    """An existing UUIDv6 in the index.

    ``material`` may claim that the value belongs to a legacy material
    identity, in which case the exact value is preserved.  Without a claim,
    the value is an unrelated reservation.
    """

    uuid6: Union[UUID, uuid.UUID, str]
    material: Optional[Union[MaterialKey, LegacyRow]] = None

    @property
    def parsed(self) -> UUID:
        return _as_uuid6(self.uuid6)

    @property
    def key(self) -> Optional[MaterialKey]:
        if self.material is None:
            return None
        return _key(self.material)


@dataclass(frozen=True)
class Reference:
    """A reference row and the legacy material identity it points at."""

    source: str
    row: int
    target: MaterialKey

    @property
    def key(self) -> MaterialKey:
        return (str(self.source), int(self.row))

    @property
    def target_key(self) -> MaterialKey:
        return _key(self.target)


@dataclass(frozen=True)
class Assignment:
    material: MaterialKey
    uuid6: UUID
    clock_seq: int
    changed: bool


@dataclass(frozen=True)
class IndexEntry:
    uuid6: UUID
    materials: Tuple[MaterialKey, ...]
    official: bool


@dataclass(frozen=True)
class Conflict:
    """A contradiction and a concrete set of original ledger rows."""

    material: MaterialKey
    rows: Tuple[MaterialKey, ...]
    detail: str


class MaterialConflictError(ValueError):
    """A contradiction between identity rules and number reservations."""

    def __init__(self, conflict: Conflict) -> None:
        self.conflict = conflict
        self.rows = conflict.rows
        super().__init__(f"{conflict.detail}: material {conflict.material}, rows {conflict.rows}")


class UnsatisfiableConflict(MaterialConflictError):
    """No legal clock sequence can satisfy the constraints."""


class IdentityConflict(MaterialConflictError):
    """An existing identity or official number contradicts the request."""


@dataclass(frozen=True)
class LedgerResult:
    assignments: Mapping[MaterialKey, Assignment]
    entries: Tuple[IndexEntry, ...]
    conflicts: Tuple[Conflict, ...] = ()

    def uuid_for(self, source: str, row: int) -> UUID:
        return self.assignments[(str(source), int(row))].uuid6

    def key_for_uuid(self, value: Union[UUID, uuid.UUID, str]) -> Tuple[MaterialKey, ...]:
        target = _as_uuid6(value)
        for entry in self.entries:
            if entry.uuid6 == target:
                return entry.materials
        raise KeyError(f"no material for {target}")

    def uuid_for_reference(self, reference: Reference) -> UUID:
        return self.assignments[reference.target_key].uuid6

    def uuid1_for(self, source: str, row: int) -> uuid.UUID:
        return uuid6_to_uuid1(self.uuid_for(source, row))

    def sorted_uuids(self) -> Tuple[UUID, ...]:
        return tuple(entry.uuid6 for entry in self.entries)


def _as_mask(spec: Optional[RangeSpec]) -> int:
    if spec is None:
        return _FULL_MASK
    if isinstance(spec, bool):
        raise ValueError(f"invalid clock_seq range specification: {spec!r}")
    if isinstance(spec, int):
        return _single_mask(spec)
    if isinstance(spec, tuple) and len(spec) == 2:
        return _range_mask(int(spec[0]), int(spec[1]))
    if isinstance(spec, range):
        return _range_mask(spec.start, spec.stop - 1, spec.step)
    return _union_mask(list(spec))  # type: ignore[arg-type]


def _single_mask(value: int) -> int:
    if not 0 <= value <= CLOCK_SEQ_MAX:
        raise ValueError(f"clock_seq {value} out of range")
    return 1 << value


def _union_mask(items: Sequence[object]) -> int:
    if not items:
        raise ValueError("empty clock_seq range specification")
    mask = 0
    for item in items:
        if isinstance(item, tuple) and len(item) == 2:
            mask |= _range_mask(int(item[0]), int(item[1]))
        elif isinstance(item, int) and not isinstance(item, bool):
            mask |= _single_mask(int(item))
        else:
            raise ValueError(f"invalid clock_seq range item: {item!r}")
    return mask


def _range_mask(first: int, last: int, step: int = 1) -> int:
    if not 0 <= first <= CLOCK_SEQ_MAX or not 0 <= last <= CLOCK_SEQ_MAX:
        raise ValueError(f"clock_seq range ({first}, {last}) out of range")
    if not 1 <= step <= CLOCK_SEQ_MAX:
        raise ValueError(f"clock_seq range step {step} out of range")
    if first <= last:
        values = range(first, last + 1, step)
    else:
        values = list(range(first, CLOCK_SEQ_COUNT, step)) + list(
            range((last - first) % step, last + 1, step)
        )
    mask = 0
    for value in values:
        mask |= 1 << value
    return mask


def _iter_bits(mask: int) -> Iterator[int]:
    while mask:
        bit = mask & -mask
        yield bit.bit_length() - 1
        mask ^= bit


def _mask_contains(mask: int, value: int) -> bool:
    return bool(mask & (1 << value))


def _same_frame(left: UUID, right: UUID) -> bool:
    return left.time == right.time and left.node == right.node


def _replace_seq(template: UUID, clock_seq: int) -> UUID:
    value = template.int
    value &= ~(0x3FFF << 48)
    value |= (clock_seq & CLOCK_SEQ_MAX) << 48
    return UUID(int=value, version=6)


def _split_group(
    rows: Sequence[LegacyRow],
) -> Tuple[int, int]:
    frames = {(row.time, row.node) for row in rows}
    if len(frames) != 1:
        raise ValueError("a material group must share one time and node")
    return next(iter(frames))


def _seq_candidates(rows: Sequence[LegacyRow], allowed: Mapping[MaterialKey, int]) -> int:
    mask = _FULL_MASK
    for row in rows:
        mask &= allowed.get(row.key, _FULL_MASK)
    return mask


def _min_cost_assignment(costs: Sequence[Sequence[int]]) -> Tuple[int, Optional[list[int]]]:
    """Hungarian algorithm for a rectangular ``n <= m`` cost matrix.

    Returns ``(minimum_cost, row_to_column)``.  ``None`` means no finite
    matching exists.
    """

    n = len(costs)
    if n == 0:
        return 0, []
    m = len(costs[0])
    if m < n:
        return -1, None

    u, v, p, way, inf = _hungarian_potentials(costs, n, m)
    total = 0
    assignment: list[int] = [-1] * n
    for j in range(1, m + 1):
        if p[j]:
            row = p[j] - 1
            assignment[row] = j - 1
            total += costs[row][j - 1]
    if any(value < 0 for value in assignment):
        return -1, None
    return total, assignment


def _hungarian_potentials(
    costs: Sequence[Sequence[int]], n: int, m: int
) -> Tuple[list[int], list[int], list[int], list[int], int]:
    big = max(max(row) for row in costs) + 1
    inf = big * (n + 1) + 1
    u = [0] * (n + 1)
    v = [0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)

    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            row = costs[i0 - 1]
            for j in range(1, m + 1):
                if used[j]:
                    continue
                current = row[j - 1] - u[i0] - v[j]
                if current < minv[j]:
                    minv[j] = current
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        _hungarian_augment(p, way, j0)
    return u, v, p, way, inf


def _hungarian_augment(p: list[int], way: list[int], j0: int) -> None:
    while True:
        j1 = way[j0]
        p[j0] = p[j1]
        j0 = j1
        if j0 == 0:
            break


def _frame_assign(
    groups: Sequence[Sequence[MaterialKey]],
    allowed: Mapping[MaterialKey, int],
    rows_by_key: Mapping[MaterialKey, LegacyRow],
    blocked: Mapping[Tuple[int, int], set[int]],
    ledger_rank: Mapping[MaterialKey, int],
) -> dict[MaterialKey, int]:
    """Assign distinct clock sequences inside one ``(time, node)`` frame.

    The primary objective is the number of original rows whose sequence
    changes.  Ties are resolved by the lexicographic sequence vector in
    original ledger order.  Both objectives are encoded in one integer cost
    and solved with a single minimum-cost matching.
    """

    ordered = sorted(
        groups,
        key=lambda group: min(ledger_rank[key] for key in group),
    )
    frame = _split_group([rows_by_key[key] for key in ordered[0]])
    blocked_seqs = blocked.get(frame, set())
    span = len(ordered) + 2

    columns = _frame_columns(ordered, allowed, blocked_seqs, rows_by_key, span)
    if len(columns) < len(ordered):
        raise _frame_conflict(ordered, rows_by_key,
                              "fewer legal clock_seq values than materials in the frame")

    matrix = _frame_matrix(ordered, columns, allowed, blocked_seqs, rows_by_key)
    infeasible = _frame_infeasible(ordered)

    optimum, assignment = _min_cost_assignment(matrix)
    if assignment is None or optimum >= infeasible:
        raise _frame_conflict(ordered, rows_by_key,
                              "no legal clock_seq remains in the (time, node) frame")

    return {
        ordered[position][0]: columns[column]
        for position, column in enumerate(assignment)
    }


def _frame_conflict(
    ordered: Sequence[Sequence[MaterialKey]],
    rows_by_key: Mapping[MaterialKey, LegacyRow],
    detail: str,
) -> UnsatisfiableConflict:
    rows = tuple(rows_by_key[key].key for group in ordered for key in group)
    return UnsatisfiableConflict(Conflict(ordered[0][0], rows, detail))


def _frame_columns(
    ordered: Sequence[Sequence[MaterialKey]],
    allowed: Mapping[MaterialKey, int],
    blocked_seqs: set[int],
    rows_by_key: Mapping[MaterialKey, LegacyRow],
    span: int,
) -> list[int]:
    columns: set[int] = set()
    common = _FULL_MASK & ~_blocked_mask(blocked_seqs)
    for group in ordered:
        group_mask = _seq_candidates([rows_by_key[key] for key in group], allowed)
        rows = [rows_by_key[key] for key in group]
        legal = _take(_iter_bits(group_mask & ~_blocked_mask(blocked_seqs)), span)
        if not legal:
            raise _frame_conflict(ordered, rows_by_key,
                                  "no legal clock_seq remains in the (time, node) frame")
        columns.update(row.clock_seq for row in rows
                       if _mask_contains(group_mask, row.clock_seq)
                       and row.clock_seq not in blocked_seqs)
        columns.update(legal[:span])
        common &= group_mask

    columns.update(_take(_iter_bits(common), span))
    return sorted(columns)

    # A column must be legal for every group.  Keep as many low-number columns
    # as the frame needs, plus every column that saves an original sequence.
    columns.update(_take(_iter_bits(common), span))
    return sorted(columns)


def _take(values: Iterator[int], limit: int) -> list[int]:
    result = []
    for value in values:
        result.append(value)
        if len(result) >= limit:
            break
    return result


def _frame_matrix(
    ordered: Sequence[Sequence[MaterialKey]],
    columns: Sequence[int],
    allowed: Mapping[MaterialKey, int],
    blocked_seqs: set[int],
    rows_by_key: Mapping[MaterialKey, LegacyRow],
) -> list[list[int]]:
    rank_base = CLOCK_SEQ_COUNT
    rank_unit = rank_base ** len(ordered)
    infeasible = _frame_infeasible(ordered)
    matrix = []
    for position, group in enumerate(ordered):
        rows = [rows_by_key[key] for key in group]
        mask = _seq_candidates(rows, allowed)
        weight = rank_base ** (len(ordered) - 1 - position)
        row_costs = []
        for seq in columns:
            if seq in blocked_seqs or not _mask_contains(mask, seq):
                row_costs.append(infeasible)
            else:
                changes = sum(1 for row in rows if row.clock_seq != seq)
                row_costs.append(changes * rank_unit + seq * weight)
        matrix.append(row_costs)
    return matrix


def _frame_infeasible(ordered: Sequence[Sequence[MaterialKey]]) -> int:
    total_rows = sum(len(group) for group in ordered)
    rank_unit = CLOCK_SEQ_COUNT ** len(ordered)
    return (total_rows + 1) * rank_unit


def _blocked_mask(blocked: set[int]) -> int:
    mask = 0
    for seq in blocked:
        mask |= 1 << seq
    return mask


def _build_groups(
    rows_by_key: Mapping[MaterialKey, Sequence[LegacyRow]],
    merges: Iterable[Sequence[Union[MaterialKey, LegacyRow]]],
) -> list[list[MaterialKey]]:
    parent = {key: key for key in rows_by_key}

    def find(key: MaterialKey) -> MaterialKey:
        root = key
        while parent[root] != root:
            root = parent[root]
        while parent[key] != root:
            parent[key], key = root, parent[key]
        return root

    for group in merges:
        keys = [_key(item) for item in group]
        if not keys:
            continue
        for key in keys:
            parent.setdefault(key, key)
        root = min(find(key) for key in keys)
        for key in keys:
            other = find(key)
            parent[other] = root

    groups: dict[MaterialKey, list[MaterialKey]] = {}
    for key in parent:
        groups.setdefault(find(key), []).append(key)
    return list(groups.values())


def reconcile_materials(
    ledgers: Sequence[Sequence[LegacyRow]],
    clock_seqs: Mapping[MaterialKey, RangeSpec],
    identity_merges: Iterable[Sequence[Union[MaterialKey, LegacyRow]]] = (),
    official: Sequence[OfficialEntry] = (),
) -> LedgerResult:
    r"""Return a UUIDv6 mapping and sorted index for legacy ledgers.

    ``clock_seqs`` gives each material its legal replacement clock sequence.
    An integer is one allowed value; ``(first, last)`` is an inclusive cyclic
    range; a sequence is the union of such integers/ranges.  A missing material
    is unrestricted.

    The solver minimizes the number of original rows whose clock sequence
    changes.  Ties choose the smallest clock sequence, then the earliest ledger
    order.
    """

    rows_by_key, ledger_order = _collect_rows(ledgers)
    masks = {key: _as_mask(clock_seqs.get(key)) for key in rows_by_key}
    groups = _build_groups(rows_by_key, identity_merges)
    official_by_material = _collect_official(official)

    fixed, frame_groups, group_allowed = _resolve_groups(
        groups, rows_by_key, masks, official_by_material
    )
    _assign_frames(groups, frame_groups, group_allowed, rows_by_key,
                   official, fixed, ledger_order)

    assignments: dict[MaterialKey, Assignment] = {}
    for rows in rows_by_key.values():
        key = rows.key
        value = fixed[key]
        assignments[key] = Assignment(
            material=key,
            uuid6=value,
            clock_seq=value.clock_seq,
            changed=value.clock_seq != rows.clock_seq,
        )

    entries = _build_entries(groups, assignments, official)
    return LedgerResult(assignments=assignments, entries=entries)


def _collect_rows(
    ledgers: Sequence[Sequence[LegacyRow]],
) -> Tuple[dict[MaterialKey, LegacyRow], dict[MaterialKey, int]]:
    rows_by_key: dict[MaterialKey, LegacyRow] = {}
    ledger_order: dict[MaterialKey, int] = {}
    for ledger in ledgers:
        for row in ledger:
            key = row.key
            if key in rows_by_key:
                raise ValueError(f"{key}: duplicate original ledger row")
            rows_by_key[key] = row
            ledger_order[key] = len(ledger_order)
    return rows_by_key, ledger_order


def _collect_official(
    official: Sequence[OfficialEntry],
) -> dict[MaterialKey, list[OfficialEntry]]:
    by_material: dict[MaterialKey, list[OfficialEntry]] = {}
    values: set[int] = set()
    for entry in official:
        value = entry.parsed
        if value.int in values:
            raise IdentityConflict(
                Conflict(("<official>", 0), (), "duplicate official UUIDv6")
            )
        values.add(value.int)
        key = entry.key
        if key is not None:
            if key in by_material and by_material[key][0].parsed != value:
                raise IdentityConflict(
                    Conflict(key, (key,), "one material has two different official UUIDv6 values")
                )
            by_material.setdefault(key, [entry])
    return by_material


def _resolve_groups(
    groups: Sequence[Sequence[MaterialKey]],
    rows_by_key: Mapping[MaterialKey, LegacyRow],
    masks: Mapping[MaterialKey, int],
    official_by_material: Mapping[MaterialKey, list[OfficialEntry]],
) -> Tuple[dict[MaterialKey, UUID], dict[Tuple[int, int], list[int]], dict[int, int]]:
    fixed: dict[MaterialKey, UUID] = {}
    frame_groups: dict[Tuple[int, int], list[int]] = {}
    group_allowed: dict[int, int] = {}

    for group_number, group in enumerate(groups):
        rows = [rows_by_key[key] for key in group if key in rows_by_key]
        claimed = [official_by_material[key][0] for key in group if key in official_by_material]
        if claimed:
            _claim_group(group, rows, claimed, masks, fixed)
            continue

        frames = {(row.time, row.node) for row in rows}
        if len(frames) != 1:
            raise IdentityConflict(
                Conflict(group[0], tuple(row.key for row in rows),
                         "merged materials do not share time and node")
            )
        mask = _group_mask(group, masks)
        if not mask:
            raise UnsatisfiableConflict(
                Conflict(group[0], tuple(row.key for row in rows),
                         "merged materials have no common legal clock_seq")
            )
        group_allowed[group_number] = mask
        frame_groups.setdefault(next(iter(frames)), []).append(group_number)

    return fixed, frame_groups, group_allowed


def _claim_group(
    group: Sequence[MaterialKey],
    rows: Sequence[LegacyRow],
    claimed: Sequence[OfficialEntry],
    masks: Mapping[MaterialKey, int],
    fixed: dict[MaterialKey, UUID],
) -> None:
    value = claimed[0].parsed
    if any(item.parsed != value for item in claimed):
        raise IdentityConflict(
            Conflict(group[0], tuple(row.key for row in rows),
                     "merged materials have different official UUIDv6")
        )
    if rows:
        if not _same_frame(value, rows[0].baseline):
            raise IdentityConflict(
                Conflict(group[0], tuple(row.key for row in rows),
                         "official UUIDv6 does not match original time/node")
            )
        if not _mask_contains(_group_mask(group, masks), value.clock_seq):
            raise UnsatisfiableConflict(
                Conflict(group[0], tuple(row.key for row in rows),
                         "official clock_seq lies outside the allowed range")
            )
    fixed[group[0]] = value
    for key in group:
        fixed[key] = value


def _group_mask(group: Sequence[MaterialKey], masks: Mapping[MaterialKey, int]) -> int:
    mask = _FULL_MASK
    for key in group:
        mask &= masks.get(key, _FULL_MASK)
    return mask


def _assign_frames(
    groups: Sequence[Sequence[MaterialKey]],
    frame_groups: Mapping[Tuple[int, int], list[int]],
    group_allowed: Mapping[int, int],
    rows_by_key: Mapping[MaterialKey, LegacyRow],
    official: Sequence[OfficialEntry],
    fixed: dict[MaterialKey, UUID],
    ledger_order: Mapping[MaterialKey, int],
) -> None:
    blocked: dict[Tuple[int, int], set[int]] = {}
    for entry in official:
        value = entry.parsed
        blocked.setdefault((value.time, value.node), set()).add(value.clock_seq)

    for frame, members in frame_groups.items():
        open_members = [
            group_number
            for group_number in members
            if groups[group_number][0] not in fixed
        ]
        if not open_members:
            continue
        reserved = blocked.get(frame, set())
        for group_number in open_members:
            if (group_allowed[group_number] & ~_blocked_mask(reserved)) == 0:
                rows = [rows_by_key[key] for key in groups[group_number]]
                raise UnsatisfiableConflict(
                    Conflict(rows[0].key, tuple(row.key for row in rows),
                             "official UUIDv6 occupies this time/node frame")
                )
        selected = _frame_assign(
            [groups[group_number] for group_number in open_members],
            {key: group_allowed[group_number]
             for group_number in open_members
             for key in groups[group_number]},
            rows_by_key,
            blocked,
            ledger_order,
        )
        for group_number in open_members:
            group = groups[group_number]
            seq = selected[group[0]]
            for member in group:
                fixed[member] = _replace_seq(rows_by_key[member].baseline, seq)


def _build_entries(
    groups: Sequence[Sequence[MaterialKey]],
    assignments: Mapping[MaterialKey, Assignment],
    official: Sequence[OfficialEntry],
) -> Tuple[IndexEntry, ...]:
    entries_by_uuid: dict[int, IndexEntry] = {}
    for entry in official:
        value = entry.parsed
        key = entry.key
        members = (key,) if key is not None else ()
        previous = entries_by_uuid.get(value.int)
        if previous is not None:
            members = previous.materials + members
        entries_by_uuid[value.int] = IndexEntry(value, members, True)

    group_of = {key: group for group in groups for key in group}

    for key, item in assignments.items():
        value = item.uuid6
        previous = entries_by_uuid.get(value.int)
        if previous is None:
            entries_by_uuid[value.int] = IndexEntry(value, (key,), False)
            continue
        if key in previous.materials:
            continue
        same_entity = any(member in group_of[key] for member in previous.materials)
        if same_entity:
            members = tuple(sorted(set(previous.materials + (key,))))
            entries_by_uuid[value.int] = IndexEntry(value, members, previous.official)
            continue
        raise IdentityConflict(
            Conflict(key, (key,),
                     "legacy material collides with an unrelated official UUIDv6")
        )

    return tuple(sorted(entries_by_uuid.values(), key=lambda entry: entry.uuid6.int))


def resolve_reference(
    index: Union[LedgerResult, Mapping[MaterialKey, Assignment]],
    reference: Reference,
) -> UUID:
    r"""Resolve a reference through the source material identity."""
    if isinstance(index, LedgerResult):
        return index.uuid_for_reference(reference)
    return index[reference.target_key].uuid6


def read_back(value: Union[UUID, uuid.UUID, str]) -> uuid.UUID:
    r"""Read the original UUIDv1 fields (time, node, clock_seq) from a v6 value."""
    return uuid6_to_uuid1(_as_uuid6(value))


__all__ = [
    "Assignment",
    "CLOCK_SEQ_COUNT",
    "CLOCK_SEQ_MAX",
    "Conflict",
    "IdentityConflict",
    "IndexEntry",
    "LedgerResult",
    "LegacyRow",
    "MaterialConflictError",
    "MaterialKey",
    "OfficialEntry",
    "RangeSpec",
    "Reference",
    "SeqRange",
    "UnsatisfiableConflict",
    "read_back",
    "reconcile_materials",
    "resolve_reference",
]
