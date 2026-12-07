"""Exact minimum-volume partition of registered groups.

A volume is a subset of whole groups whose combined messages pass
:func:`grib_delivery.constraints.check_volume`. The objective is the minimum
number of volumes (set partition). The solver is an exact memoized anchor
DFS with a canonical deterministic tie-break; it evaluates every group
subset for the audit manifest when the group count is small.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Optional

from .constraints import build_group_of, check_group_internal, check_volume
from .inventory import Batch
from .model import (
    IndivisibleGroupConflict,
    GroupSpec,
    MessageInfo,
    VolumeCheck,
)


@dataclass
class PlannedVolume:
    index: int
    group_ids: tuple[str, ...]
    group_indices: tuple[int, ...]
    messages: list[MessageInfo]
    check: VolumeCheck


@dataclass
class Plan:
    batch_id: str
    group_ids: tuple[str, ...]
    volumes: list[PlannedVolume]
    subset_checks: dict[int, VolumeCheck] = field(default_factory=dict)
    all_subsets_evaluated: bool = False

    @property
    def volume_count(self) -> int:
        return len(self.volumes)

    def partition_group_ids(self) -> list[list[str]]:
        return [list(volume.group_ids) for volume in self.volumes]


class Planner:
    def __init__(self, batch: Batch, *, audit_all_subsets: Optional[bool] = None):
        self.batch = batch
        self.groups: tuple[GroupSpec, ...] = batch.registry.groups
        self.group_ids = tuple(group.id for group in self.groups)
        self.n = len(self.groups)
        self.group_messages: list[list[MessageInfo]] = [
            batch.group_messages(group) for group in self.groups
        ]
        self.group_of = build_group_of(
            ((group.id, messages) for group, messages in zip(self.groups, self.group_messages))
        )
        if audit_all_subsets is None:
            audit_all_subsets = self.n <= 16
        self.audit_all_subsets = audit_all_subsets
        self._check_cache: dict[int, VolumeCheck] = {}

    def _preflight_groups(self) -> None:
        for index, (group, messages) in enumerate(zip(self.groups, self.group_messages)):
            fatal = check_group_internal(group.id, messages)
            if fatal:
                raise IndivisibleGroupConflict(group.id, fatal)

    def check_mask(self, mask: int) -> VolumeCheck:
        cached = self._check_cache.get(mask)
        if cached is not None:
            return cached
        messages: list[MessageInfo] = []
        for index in range(self.n):
            if mask & (1 << index):
                messages.extend(self.group_messages[index])
        check = check_volume(messages, group_of=self.group_of)
        self._check_cache[mask] = check
        return check

    def evaluate_all_subsets(self) -> dict[int, VolumeCheck]:
        for mask in range(1, 1 << self.n):
            self.check_mask(mask)
        return dict(self._check_cache)

    def solve(self) -> Plan:
        self._preflight_groups()

        if self.audit_all_subsets:
            self.evaluate_all_subsets()

        full_mask = (1 << self.n) - 1
        memo: dict[int, tuple[tuple[int, ...], ...]] = {}

        def best_partition(remaining: int) -> tuple[tuple[int, ...], ...]:
            if remaining == 0:
                return ()
            if remaining in memo:
                return memo[remaining]

            anchor_bit = remaining & -remaining
            anchor_index = anchor_bit.bit_length() - 1
            best: Optional[tuple[tuple[int, ...], ...]] = None
            best_key: Optional[tuple[int, tuple[tuple[int, ...], ...]]] = None

            sub = remaining
            while sub:
                if sub & anchor_bit and self.check_mask(sub).ok:
                    tail = best_partition(remaining ^ sub)
                    candidate = (tuple(sorted(_bits(sub))),) + tail
                    canonical = tuple(sorted(tuple(sorted(bin_bits)) for bin_bits in candidate))
                    key = (len(candidate), canonical)
                    if best_key is None or key < best_key:
                        best_key = key
                        best = candidate
                sub = (sub - 1) & remaining

            if best is None:  # pragma: no cover - singleton groups are always valid
                raise RuntimeError("no feasible partition found")
            memo[remaining] = best
            return best

        partition_masks = best_partition(full_mask)

        volumes: list[PlannedVolume] = []
        for volume_index, bin_indices in enumerate(partition_masks, start=1):
            mask = sum(1 << i for i in bin_indices)
            check = self.check_mask(mask)
            messages: list[MessageInfo] = []
            group_ids: list[str] = []
            for group_index in sorted(bin_indices):
                group_ids.append(self.group_ids[group_index])
                messages.extend(self.group_messages[group_index])
            volumes.append(
                PlannedVolume(
                    index=volume_index,
                    group_ids=tuple(group_ids),
                    group_indices=tuple(sorted(bin_indices)),
                    messages=messages,
                    check=check,
                )
            )
        volumes.sort(key=lambda volume: min(volume.group_indices))
        for new_index, volume in enumerate(volumes, start=1):
            volume.index = new_index

        return Plan(
            batch_id=self.batch.registry.batch_id,
            group_ids=self.group_ids,
            volumes=volumes,
            subset_checks=dict(self._check_cache) if self.audit_all_subsets else {},
            all_subsets_evaluated=self.audit_all_subsets,
        )


def _bits(mask: int) -> list[int]:
    indices = []
    while mask:
        bit = mask & -mask
        indices.append(bit.bit_length() - 1)
        mask ^= bit
    return indices


def plan_partition(batch: Batch, *, audit_all_subsets: Optional[bool] = None) -> Plan:
    """Resolve the exact minimum-volume plan for a resolved batch."""
    return Planner(batch, audit_all_subsets=audit_all_subsets).solve()
