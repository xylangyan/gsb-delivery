"""Quota-aware migration switching and evidence reconciliation.

This module implements the month-end move of several file collection lines to a
new root directory.  It is deliberately backend agnostic: the planner only
 reasons about :class:`MountSpec` slot costs, :class:`LogRange` evidence and
 :class:`CollectionLine` handover junctions, while :class:`MigrationController`
 drives the existing :class:`watchdog.observers.api.BaseObserver` entry point.

The governing rules (GSB1109-PERSONAL-43921) are:

* Watch quota is counted by directories actually attached.  A non-recursive
  watch costs one slot; a recursive watch costs the root plus every
  sub-directory that exists when it is opened.
* When old and new watches cannot coexist inside the quota, the old watch may
  be stopped before the new one starts only if a continuous, verifiable
  regional log chain bridges the exact junction positions.
* Logs are selected by minimum total fee.  A cheap pair of per-region shards
  cannot certify a cross-root move: one selected log range must cover both
  endpoints and carry the unified occurrence identity.
* A final directory listing is a snapshot, not continuity proof: it can never
  rule out a file that appeared, was overwritten and disappeared inside the
  gap.
* Reconciliation deduplicates observations by verifiable evidence event id
  (the identity of the original occurrence), never by path or file name.  A
  rename followed by a different file reusing the vacated name stays two
  distinct events.
* A line without sufficient evidence keeps its original watch running and is
  reported with the concrete gap instead of being switched blind.
* The observer integration is opt-in.  With ``enabled=False`` events are
  dispatched through the original handler path untouched.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from watchdog.events import (
    DirCreatedEvent,
    DirDeletedEvent,
    DirModifiedEvent,
    DirMovedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers.api import BaseObserver, ObservedWatch

__all__ = [
    "ArchiveEvent",
    "CanonicalEvent",
    "CollectionLine",
    "EventLedger",
    "EvidenceGap",
    "EvidenceKind",
    "ExecutionResult",
    "GapReason",
    "LogRange",
    "MigrationController",
    "MigrationDispatchHandler",
    "MigrationPlan",
    "MigrationSpec",
    "MountSpec",
    "Observation",
    "ObservationResult",
    "ObserverBackend",
    "PlanStep",
    "PositionClock",
    "RecordingBackend",
    "RepositoryEvent",
    "StepKind",
    "SwitchMode",
    "TakeoverCredential",
    "TransferEdge",
    "WatchBackend",
    "WatchLifecycleRecord",
    "count_attached_directories",
    "plan_migration",
    "run_controlled_migration",
]


class EvidenceKind(StrEnum):
    """What a queried log range actually proves."""

    CONTINUOUS_LOG = "continuous_log"
    REPLAY = "replay"
    DIRECTORY_LISTING = "directory_listing"


class SwitchMode(StrEnum):
    """How a line crosses its handover junction."""

    LIVE_OVERLAP = "live_overlap"
    LOG_BRIDGE = "log_bridge"
    RETAIN = "retain"


class StepKind(StrEnum):
    FETCH_LOG = "fetch_log"
    STOP_WATCH = "stop_watch"
    START_WATCH = "start_watch"
    VERIFY_TAKEOVER = "verify_takeover"
    RETAIN_LINE = "retain_line"


class GapReason(StrEnum):
    NO_CONTINUOUS_COVERAGE = "no_continuous_coverage"
    CROSS_REGION_MOVE_UNCORRELATED = "cross_region_move_uncorrelated"
    POSITION_OUTSIDE_CHAIN = "position_outside_chain"
    SNAPSHOT_ONLY = "snapshot_only"
    OLD_WATCH_NOT_MOUNTED = "old_watch_not_mounted"


def count_attached_directories(path: str | os.PathLike[str], *, recursive: bool) -> int:
    """Return the number of quota slots a watch on ``path`` would attach.

    A non-recursive watch attaches exactly the watched directory.  A recursive
    watch attaches one watch per directory in the tree at activation time,
    matching the per-directory watches created by native backends.
    """

    root = os.fspath(path)
    if not os.path.isdir(root):
        raise FileNotFoundError(f"watch root is not an existing directory: {root!r}")
    if not recursive:
        return 1
    total = 1
    for _dirpath, dirnames, _filenames in os.walk(root):
        total += len(dirnames)
    return total


def _norm_path(path: str | bytes | os.PathLike[str]) -> str:
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    return os.path.normpath(os.path.abspath(os.fspath(path)))


@dataclass(frozen=True)
class MountSpec:
    """A watch position and its quota cost.

    ``slot_cost`` may be supplied explicitly (for planning against declared
    topology); when omitted it is measured from the live directory tree via
    :func:`count_attached_directories`.
    """

    mount_id: str
    path: str
    recursive: bool = False
    slot_cost: int | None = None

    def cost(self) -> int:
        if self.slot_cost is not None:
            if self.slot_cost < 1:
                raise ValueError(f"mount {self.mount_id!r} has invalid slot cost {self.slot_cost}")
            return self.slot_cost
        return count_attached_directories(self.path, recursive=self.recursive)


@dataclass(frozen=True)
class ArchiveEvent:
    """One verifiable occurrence in an archived regional log.

    ``event_id`` is the stable identity of the original event as recorded by
    the archive; reconciliations must deduplicate on it rather than on paths.
    """

    event_id: str
    seq: int
    event_type: str
    src_path: str
    dest_path: str = ""
    is_directory: bool = False
    correlation_id: str | None = None

    def to_watchdog_event(self) -> FileSystemEvent:
        if self.event_type == "moved":
            event: FileSystemEvent = (
                DirMovedEvent(self.src_path, self.dest_path)
                if self.is_directory
                else FileMovedEvent(self.src_path, self.dest_path)
            )
        elif self.event_type == "created":
            event = DirCreatedEvent(self.src_path) if self.is_directory else FileCreatedEvent(self.src_path)
        elif self.event_type == "deleted":
            event = DirDeletedEvent(self.src_path) if self.is_directory else FileDeletedEvent(self.src_path)
        elif self.event_type == "modified":
            event = DirModifiedEvent(self.src_path) if self.is_directory else FileModifiedEvent(self.src_path)
        else:
            event = FileCreatedEvent(self.src_path)
        if self.is_directory:
            event.is_directory = True
        event.canonical_event_id = self.event_id  # type: ignore[attr-defined]
        event.evidence_ids = (self.event_id,)  # type: ignore[attr-defined]
        return event


@dataclass(frozen=True)
class LogRange:
    """A queryable archived log range for one or more regions.

    ``kind=DIRECTORY_LISTING`` ranges are final snapshots and never provide
    continuity proof.  For log ranges, ``chain_complete`` states that the
    ordered ``events`` form an unbroken verifiable chain over
    ``[seq_start, seq_end]``.  ``cost`` is the fee charged for fetching the
    range (each range is paid once even if several lines use it).
    """

    range_id: str
    regions: tuple[str, ...]
    cost: int
    kind: EvidenceKind = EvidenceKind.CONTINUOUS_LOG
    events: tuple[ArchiveEvent, ...] = ()
    chain_complete: bool = True
    seq_start: int | None = None
    seq_end: int | None = None
    listing_entries: tuple[str, ...] = ()
    description: str = ""

    def __post_init__(self) -> None:
        if self.cost < 0:
            raise ValueError(f"log range {self.range_id!r} has negative cost")
        if self.kind == EvidenceKind.DIRECTORY_LISTING:
            object.__setattr__(self, "chain_complete", False)

    @property
    def continuous(self) -> bool:
        return self.kind != EvidenceKind.DIRECTORY_LISTING and self.chain_complete

    def covers_region(self, region: str) -> bool:
        return region in self.regions

    def carries_move(self, edge: TransferEdge) -> bool:
        for event in self.events:
            if event.event_id == edge.event_id:
                return True
            if (
                edge.correlation_id is not None
                and event.correlation_id == edge.correlation_id
                and event.dest_path
                and event.src_path
            ):
                return True
        return False


@dataclass(frozen=True)
class TransferEdge:
    """A cross-region move that must be accounted for on both sides.

    A log bridge certifies the edge only when one continuous range covers both
    endpoint regions and carries the unified occurrence (``event_id`` or a
    linked two-sided record with the shared ``correlation_id``).
    """

    edge_id: str
    line_id: str
    source_region: str
    destination_region: str
    event_id: str
    correlation_id: str | None = None


@dataclass(frozen=True)
class CollectionLine:
    """One file collection line moving from ``old_mount`` to ``new_mount``."""

    line_id: str
    name: str
    old_mount: MountSpec
    new_mount: MountSpec
    old_region: str
    new_region: str
    bridge_interval: tuple[int, int] | None = None
    transfer_edges: tuple[TransferEdge, ...] = ()


@dataclass(frozen=True)
class MigrationSpec:
    """Complete planning input: topology, quota, active mounts and log catalog."""

    capacity: int
    lines: tuple[CollectionLine, ...]
    logs: tuple[LogRange, ...]
    initial_active: tuple[str, ...] = ()
    name: str = "collection-root-migration"

    def mounts_by_id(self) -> dict[str, MountSpec]:
        mounts: dict[str, MountSpec] = {}
        for line in self.lines:
            mounts[line.old_mount.mount_id] = line.old_mount
            mounts[line.new_mount.mount_id] = line.new_mount
        return mounts

    def logs_by_id(self) -> dict[str, LogRange]:
        return {log.range_id: log for log in self.logs}

    def validate(self) -> None:
        if self.capacity < 1:
            raise ValueError("capacity must be a positive slot count")
        mounts = self.mounts_by_id()
        for mount_id in self.initial_active:
            if mount_id not in mounts:
                raise ValueError(f"initial_active references unknown mount {mount_id!r}")
        active_usage = sum(mounts[mount_id].cost() for mount_id in self.initial_active)
        if active_usage > self.capacity:
            raise ValueError(f"initial active mounts need {active_usage} slots but capacity is {self.capacity}")
        log_ids = [log.range_id for log in self.logs]
        if len(set(log_ids)) != len(log_ids):
            raise ValueError("log range ids must be unique")
        for line in self.lines:
            for edge in line.transfer_edges:
                if edge.line_id != line.line_id:
                    raise ValueError(f"transfer edge {edge.edge_id!r} belongs to another line")


@dataclass(frozen=True)
class EvidenceGap:
    """A concrete reason a line's junction cannot be certified."""

    line_id: str
    reason: GapReason
    detail: str
    regions: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "reason": str(self.reason),
            "detail": self.detail,
            "regions": list(self.regions),
            "missing": list(self.missing),
        }


@dataclass(frozen=True)
class PlanStep:
    order: int
    kind: StepKind
    line_id: str | None = None
    mount_id: str | None = None
    log_range_id: str | None = None
    mode: SwitchMode | None = None
    slots_before: int = 0
    slots_after: int = 0
    detail: str = ""
    evidence_refs: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "order": self.order,
            "kind": str(self.kind),
            "line_id": self.line_id,
            "mount_id": self.mount_id,
            "log_range_id": self.log_range_id,
            "mode": str(self.mode) if self.mode is not None else None,
            "slots_before": self.slots_before,
            "slots_after": self.slots_after,
            "detail": self.detail,
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass
class WatchLifecycleRecord:
    """The position at which a watch actually started receiving or stopped."""

    mount_id: str
    line_id: str | None
    path: str
    recursive: bool
    slot_cost: int
    phase: str
    position_seq: int
    position_event_id: str | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "mount_id": self.mount_id,
            "line_id": self.line_id,
            "path": self.path,
            "recursive": self.recursive,
            "slot_cost": self.slot_cost,
            "phase": self.phase,
            "position_seq": self.position_seq,
            "position_event_id": self.position_event_id,
            "note": self.note,
        }


@dataclass
class TakeoverCredential:
    """Per-line proof that coverage was continuous across the handover."""

    line_id: str
    mode: SwitchMode
    certified: bool
    log_range_ids: tuple[str, ...] = ()
    bridge_event_ids: tuple[str, ...] = ()
    transfer_event_ids: tuple[str, ...] = ()
    accounted_event_ids: tuple[str, ...] = ()
    old_stop: WatchLifecycleRecord | None = None
    new_start: WatchLifecycleRecord | None = None
    gap: EvidenceGap | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_id": self.line_id,
            "mode": str(self.mode),
            "certified": self.certified,
            "log_range_ids": list(self.log_range_ids),
            "bridge_event_ids": list(self.bridge_event_ids),
            "transfer_event_ids": list(self.transfer_event_ids),
            "accounted_event_ids": list(self.accounted_event_ids),
            "old_stop": self.old_stop.to_dict() if self.old_stop is not None else None,
            "new_start": self.new_start.to_dict() if self.new_start is not None else None,
            "gap": self.gap.to_dict() if self.gap is not None else None,
        }


@dataclass
class RepositoryEvent:
    """A canonical occurrence that must be appended to the event warehouse."""

    event_id: str
    event_type: str
    src_path: str
    dest_path: str
    correlation_id: str | None
    sources: tuple[str, ...]
    append_required: bool
    append_reason: str
    archive_recorded: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "src_path": self.src_path,
            "dest_path": self.dest_path,
            "correlation_id": self.correlation_id,
            "sources": list(self.sources),
            "append_required": self.append_required,
            "append_reason": self.append_reason,
            "archive_recorded": self.archive_recorded,
        }


@dataclass
class MigrationPlan:
    name: str
    status: str
    total_log_cost: int
    selected_log_ids: tuple[str, ...]
    steps: list[PlanStep]
    credentials: dict[str, TakeoverCredential]
    gaps: list[EvidenceGap]
    retained_lines: tuple[str, ...]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "total_log_cost": self.total_log_cost,
            "selected_log_ids": list(self.selected_log_ids),
            "steps": [step.to_dict() for step in self.steps],
            "credentials": {line_id: cred.to_dict() for line_id, cred in self.credentials.items()},
            "gaps": [gap.to_dict() for gap in self.gaps],
            "retained_lines": list(self.retained_lines),
            "notes": self.notes,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def render_text(self) -> str:
        lines: list[str] = []
        lines.append(f"Migration plan: {self.name}")
        lines.append(
            f"Status: {self.status} | log fee total: {self.total_log_cost} | "
            f"logs: {', '.join(self.selected_log_ids) or '(none)'}"
        )
        if self.retained_lines:
            lines.append(f"Retained original lines: {', '.join(self.retained_lines)}")
        lines.append("")
        lines.append("Ordered executable steps (slots used after each action):")
        for step in self.steps:
            target = step.mount_id or step.log_range_id or step.line_id or ""
            lines.append(
                f"  {step.order:>2}. [{step.kind!s:<18}] {target:<16} "
                f"slots {step.slots_before}->{step.slots_after}  {step.detail}"
            )
        lines.append("")
        lines.append("Takeover credentials:")
        for line_id, cred in self.credentials.items():
            verdict = "CERTIFIED" if cred.certified else "NOT CERTIFIED"
            lines.append(f"  - {line_id}: {verdict} mode={cred.mode} logs={list(cred.log_range_ids)}")
            if cred.old_stop is not None:
                lines.append(
                    f"      old stop  @seq {cred.old_stop.position_seq} "
                    f"({cred.old_stop.mount_id}, {cred.old_stop.position_event_id})"
                )
            if cred.new_start is not None:
                lines.append(
                    f"      new start @seq {cred.new_start.position_seq} "
                    f"({cred.new_start.mount_id}, {cred.new_start.position_event_id})"
                )
            if cred.bridge_event_ids:
                lines.append(f"      bridge chain: {', '.join(cred.bridge_event_ids)}")
            if cred.gap is not None:
                lines.append(f"      GAP [{cred.gap.reason}]: {cred.gap.detail}")
        if self.gaps:
            lines.append("")
            lines.append("Evidence gaps:")
            lines.extend(f"  - {gap.line_id} {gap.reason}: {gap.detail}" for gap in self.gaps)
        return "\n".join(lines)


class PositionClock:
    """Monotonic sequence used to stamp watch lifecycle positions."""

    def __init__(self, start: int = 0) -> None:
        self._value = start

    def tick(self) -> int:
        self._value += 1
        return self._value

    @property
    def value(self) -> int:
        return self._value


def certify_bridge(
    line: CollectionLine,
    bundle: frozenset[str],
    logs_by_id: dict[str, LogRange],
) -> list[EvidenceGap]:
    """Return the evidence gaps that make ``bundle`` insufficient for ``line``."""

    gaps: list[EvidenceGap] = []
    selected = [logs_by_id[range_id] for range_id in sorted(bundle) if range_id in logs_by_id]
    continuous = [log for log in selected if log.continuous]

    required_regions = {line.old_region, line.new_region}
    for edge in line.transfer_edges:
        required_regions.add(edge.source_region)
        required_regions.add(edge.destination_region)

    for region in sorted(required_regions):
        if not any(log.covers_region(region) for log in continuous):
            snapshot_only = [
                log.range_id
                for log in selected
                if log.kind == EvidenceKind.DIRECTORY_LISTING and log.covers_region(region)
            ]
            if snapshot_only:
                gaps.append(
                    EvidenceGap(
                        line_id=line.line_id,
                        reason=GapReason.SNAPSHOT_ONLY,
                        detail=(
                            f"region {region!r} is only covered by final directory listing(s) "
                            f"{snapshot_only}; a listing cannot prove that no transient file was "
                            "created, overwritten and removed during the junction"
                        ),
                        regions=(region,),
                        missing=(f"continuous-log-chain:{region}",),
                    )
                )
            else:
                gaps.append(
                    EvidenceGap(
                        line_id=line.line_id,
                        reason=GapReason.NO_CONTINUOUS_COVERAGE,
                        detail=f"no continuous verifiable log range in the bundle covers region {region!r}",
                        regions=(region,),
                        missing=(f"continuous-log-chain:{region}",),
                    )
                )

    for edge in line.transfer_edges:
        spanning = [
            log
            for log in continuous
            if log.covers_region(edge.source_region)
            and log.covers_region(edge.destination_region)
            and log.carries_move(edge)
        ]
        if not spanning:
            shard_ids = [
                log.range_id
                for log in continuous
                if log.covers_region(edge.source_region) != log.covers_region(edge.destination_region)
            ]
            gaps.append(
                EvidenceGap(
                    line_id=line.line_id,
                    reason=GapReason.CROSS_REGION_MOVE_UNCORRELATED,
                    detail=(
                        f"cross-root move {edge.edge_id} ({edge.event_id}) from "
                        f"{edge.source_region!r} to {edge.destination_region!r} has no single "
                        "continuous log covering both endpoints with the unified occurrence; "
                        f"per-region shards {shard_ids or 'none'} show at most one side each"
                    ),
                    regions=(edge.source_region, edge.destination_region),
                    missing=(f"spanning-continuous-log:{edge.edge_id}", f"unified-event:{edge.event_id}"),
                )
            )

    if line.bridge_interval is not None:
        lower, upper = line.bridge_interval
        bridges_interval = any(
            log.seq_start is not None and log.seq_end is not None and log.seq_start <= lower and log.seq_end >= upper
            for log in continuous
        )
        if continuous and not bridges_interval:
            gaps.append(
                EvidenceGap(
                    line_id=line.line_id,
                    reason=GapReason.POSITION_OUTSIDE_CHAIN,
                    detail=(f"no selected continuous chain spans the declared junction positions [{lower}, {upper}]"),
                    missing=(f"chain-bounds:[{lower},{upper}]",),
                )
            )

    return gaps


def _bridge_candidates(line: CollectionLine, logs: tuple[LogRange, ...]) -> list[frozenset[str]]:
    """All log subsets that certify the line's bridge, smallest first."""

    log_ids = [log.range_id for log in logs]
    logs_by_id = {log.range_id: log for log in logs}
    certified: list[frozenset[str]] = []
    for mask in range(1 << len(log_ids)):
        bundle = frozenset(log_ids[index] for index in range(len(log_ids)) if mask & (1 << index))
        if bundle and not certify_bridge(line, bundle, logs_by_id):
            certified.append(bundle)
    certified.sort(key=lambda bundle: (sum(logs_by_id[rid].cost for rid in bundle), len(bundle), sorted(bundle)))
    return certified


@dataclass
class _SearchState:
    active: dict[str, int]
    fetched: set[str]
    done: set[str]
    retained: set[str]
    steps: list[PlanStep]
    cost: int
    credentials: dict[str, TakeoverCredential]


def _usage(active: dict[str, int]) -> int:
    return sum(active.values())


def plan_migration(spec: MigrationSpec) -> MigrationPlan:
    """Return the minimum-fee executable switch order for ``spec``.

    The search is exhaustive over line orders and per-line strategies
    (live overlap, certified log bridge, or retain-with-gap).  Every mount
    start is checked against ``spec.capacity`` using actual slot costs.  Cost
    is the sum of distinct fetched log ranges, so a spanning log shared by
    several lines is paid once.
    """

    spec.validate()
    mounts = spec.mounts_by_id()
    logs_by_id = spec.logs_by_id()
    candidates_by_line = {line.line_id: _bridge_candidates(line, spec.logs) for line in spec.lines}

    initial_active: dict[str, int] = {}
    for mount_id in spec.initial_active:
        initial_active[mount_id] = mounts[mount_id].cost()

    best: tuple[int, int, int, int, tuple[str, ...], _SearchState] | None = None

    def step_signature(steps: list[PlanStep]) -> tuple[str, ...]:
        return tuple(f"{step.kind}:{step.line_id}:{step.mount_id}:{step.log_range_id}" for step in steps)

    def consider(state: _SearchState) -> None:
        nonlocal best
        signature = step_signature(state.steps)
        # Completing every line dominates fee: retention is the fallback for
        # evidence that cannot be obtained, never a cheaper way to skip a move.
        # Among equal-fee orders prefer minimal per-line credential bundles so
        # each takeover credential names exactly the evidence certifying it;
        # sharing a range across lines still charges the fee only once.
        bundle_memberships = sum(
            len(credential.log_range_ids)
            for credential in state.credentials.values()
            if credential.certified and credential.mode == SwitchMode.LOG_BRIDGE
        )
        key = (
            len(state.retained),
            state.cost,
            bundle_memberships,
            len(state.steps),
            signature,
        )
        if best is None or key < best[:5]:
            best = (key[0], key[1], key[2], key[3], key[4], state)

    def search(state: _SearchState, pending: list[CollectionLine]) -> None:
        if not pending:
            consider(state)
            return
        if best is not None:
            best_retained, best_cost = best[0], best[1]
            retained_count = len(state.retained)
            if retained_count > best_retained or (retained_count == best_retained and state.cost > best_cost):
                return

        for index, line in enumerate(pending):
            remaining = pending[:index] + pending[index + 1 :]
            old_id = line.old_mount.mount_id
            new_id = line.new_mount.mount_id
            old_cost = line.old_mount.cost()
            new_cost = line.new_mount.cost()

            # Strategy 0: retain the original line; its old watch stays mounted.
            retain_step = PlanStep(
                order=len(state.steps) + 1,
                kind=StepKind.RETAIN_LINE,
                line_id=line.line_id,
                mount_id=old_id,
                slots_before=_usage(state.active),
                slots_after=_usage(state.active),
                detail=(
                    "insufficient continuous evidence and no quota-feasible overlap; "
                    "original collection line stays in service"
                ),
            )
            retained_cred = TakeoverCredential(
                line_id=line.line_id,
                mode=SwitchMode.RETAIN,
                certified=False,
                gap=EvidenceGap(
                    line_id=line.line_id,
                    reason=GapReason.NO_CONTINUOUS_COVERAGE,
                    detail="no certifiable switch strategy found by planner",
                ),
            )
            retain_state = _SearchState(
                active=dict(state.active),
                fetched=set(state.fetched),
                done=set(state.done),
                retained=state.retained | {line.line_id},
                steps=[*state.steps, retain_step],
                cost=state.cost,
                credentials={**state.credentials, line.line_id: retained_cred},
            )
            search(retain_state, remaining)

            if old_id not in state.active or new_id == old_id:
                continue

            # Strategy 1: live overlap (old and new watches coexist in quota).
            # A quota failure here only rules out overlap; the bridge strategy
            # below must still be considered, so this is a guard, not continue.
            overlap_quota_ok = new_id in state.active or _usage(state.active) + new_cost <= spec.capacity
            if overlap_quota_ok:
                overlap_active = dict(state.active)
                overlap_steps: list[PlanStep] = []
                usage_before = _usage(overlap_active)
                if new_id not in overlap_active:
                    overlap_active[new_id] = new_cost
                    overlap_steps.append(
                        PlanStep(
                            order=len(state.steps) + 1 + len(overlap_steps),
                            kind=StepKind.START_WATCH,
                            line_id=line.line_id,
                            mount_id=new_id,
                            mode=SwitchMode.LIVE_OVERLAP,
                            slots_before=usage_before,
                            slots_after=_usage(overlap_active),
                            detail=f"open takeover watch {line.new_mount.path!r} (cost {new_cost}) alongside old watch",
                        )
                    )
                overlap_steps.append(
                    PlanStep(
                        order=len(state.steps) + 1 + len(overlap_steps),
                        kind=StepKind.VERIFY_TAKEOVER,
                        line_id=line.line_id,
                        mount_id=new_id,
                        mode=SwitchMode.LIVE_OVERLAP,
                        slots_before=_usage(overlap_active),
                        slots_after=_usage(overlap_active),
                        detail=(
                            "new watch is receiving; overlap covers the junction and "
                            "moves are correlated by the observer"
                        ),
                    )
                )
                stop_before = _usage(overlap_active)
                overlap_active.pop(old_id, None)
                overlap_steps.append(
                    PlanStep(
                        order=len(state.steps) + 1 + len(overlap_steps),
                        kind=StepKind.STOP_WATCH,
                        line_id=line.line_id,
                        mount_id=old_id,
                        mode=SwitchMode.LIVE_OVERLAP,
                        slots_before=stop_before,
                        slots_after=_usage(overlap_active),
                        detail=f"overlap verified; stop old watch {line.old_mount.path!r} (cost {old_cost})",
                    )
                )
                overlap_cred = TakeoverCredential(
                    line_id=line.line_id,
                    mode=SwitchMode.LIVE_OVERLAP,
                    certified=True,
                )
                overlap_state = _SearchState(
                    active=overlap_active,
                    fetched=set(state.fetched),
                    done=state.done | {line.line_id},
                    retained=set(state.retained),
                    steps=[*state.steps, *overlap_steps],
                    cost=state.cost,
                    credentials={**state.credentials, line.line_id: overlap_cred},
                )
                search(overlap_state, remaining)

            # Strategy 2: stop old, bridge the gap with a certified log bundle, start new.
            for bundle in candidates_by_line[line.line_id]:
                bridge_active = dict(state.active)
                bridge_fetched = set(state.fetched)
                bridge_steps: list[PlanStep] = []
                added_cost = 0
                for range_id in sorted(bundle):
                    if range_id not in bridge_fetched:
                        log = logs_by_id[range_id]
                        bridge_fetched.add(range_id)
                        added_cost += log.cost
                        bridge_steps.append(
                            PlanStep(
                                order=len(state.steps) + 1 + len(bridge_steps),
                                kind=StepKind.FETCH_LOG,
                                line_id=line.line_id,
                                log_range_id=range_id,
                                slots_before=_usage(bridge_active),
                                slots_after=_usage(bridge_active),
                                detail=f"fetch {log.kind.value} range covering {list(log.regions)} (fee {log.cost})",
                                evidence_refs=(range_id,),
                            )
                        )
                stop_before = _usage(bridge_active)
                bridge_active.pop(old_id, None)
                bridge_steps.append(
                    PlanStep(
                        order=len(state.steps) + 1 + len(bridge_steps),
                        kind=StepKind.STOP_WATCH,
                        line_id=line.line_id,
                        mount_id=old_id,
                        mode=SwitchMode.LOG_BRIDGE,
                        slots_before=stop_before,
                        slots_after=_usage(bridge_active),
                        detail="stop old watch at its recorded receive/stop position; log chain covers the junction",
                    )
                )
                if new_id not in bridge_active:
                    start_before = _usage(bridge_active)
                    if start_before + new_cost > spec.capacity:
                        continue
                    bridge_active[new_id] = new_cost
                    bridge_steps.append(
                        PlanStep(
                            order=len(state.steps) + 1 + len(bridge_steps),
                            kind=StepKind.START_WATCH,
                            line_id=line.line_id,
                            mount_id=new_id,
                            mode=SwitchMode.LOG_BRIDGE,
                            slots_before=start_before,
                            slots_after=_usage(bridge_active),
                            detail=(
                                f"open takeover watch {line.new_mount.path!r} (cost {new_cost}) after junction evidence"
                            ),
                        )
                    )
                bridge_steps.append(
                    PlanStep(
                        order=len(state.steps) + 1 + len(bridge_steps),
                        kind=StepKind.VERIFY_TAKEOVER,
                        line_id=line.line_id,
                        mount_id=new_id,
                        mode=SwitchMode.LOG_BRIDGE,
                        slots_before=_usage(bridge_active),
                        slots_after=_usage(bridge_active),
                        detail="confirm new watch receives from its start position; credential bound to bridge chain",
                        evidence_refs=tuple(sorted(bundle)),
                    )
                )
                bridge_event_ids = tuple(
                    event.event_id
                    for range_id in sorted(bundle)
                    for event in logs_by_id[range_id].events
                    if logs_by_id[range_id].continuous
                )
                transfer_ids = tuple(edge.event_id for edge in line.transfer_edges)
                accounted = tuple(dict.fromkeys(bridge_event_ids + transfer_ids))
                bridge_cred = TakeoverCredential(
                    line_id=line.line_id,
                    mode=SwitchMode.LOG_BRIDGE,
                    certified=True,
                    log_range_ids=tuple(sorted(bundle)),
                    bridge_event_ids=bridge_event_ids,
                    transfer_event_ids=transfer_ids,
                    accounted_event_ids=accounted,
                )
                bridge_state = _SearchState(
                    active=bridge_active,
                    fetched=bridge_fetched,
                    done=state.done | {line.line_id},
                    retained=set(state.retained),
                    steps=[*state.steps, *bridge_steps],
                    cost=state.cost + added_cost,
                    credentials={**state.credentials, line.line_id: bridge_cred},
                )
                search(bridge_state, remaining)

    initial_state = _SearchState(
        active=dict(initial_active),
        fetched=set(),
        done=set(),
        retained=set(),
        steps=[],
        cost=0,
        credentials={},
    )
    search(initial_state, list(spec.lines))

    if best is None:  # pragma: no cover - retention always yields a solution
        raise RuntimeError("planner failed to produce any switch order")

    _retained_count, _cost, _memberships, _step_count, _signature, final_state = best
    steps = [
        PlanStep(
            order=index + 1,
            kind=step.kind,
            line_id=step.line_id,
            mount_id=step.mount_id,
            log_range_id=step.log_range_id,
            mode=step.mode,
            slots_before=step.slots_before,
            slots_after=step.slots_after,
            detail=step.detail,
            evidence_refs=step.evidence_refs,
        )
        for index, step in enumerate(final_state.steps)
    ]

    all_gaps: list[EvidenceGap] = []
    all_log_ids = frozenset(logs_by_id)
    for line in spec.lines:
        cred = final_state.credentials.get(line.line_id)
        if cred is None:
            continue
        if cred.mode == SwitchMode.RETAIN or not cred.certified:
            # Certify against the whole catalog: even fetching every range
            # cannot prove the junction, so report the exact missing proof.
            concrete = certify_bridge(line, all_log_ids, logs_by_id)
            if concrete:
                cred.gap = concrete[0]
                all_gaps.extend(concrete)
            elif cred.gap is not None:
                all_gaps.append(cred.gap)
        elif cred.mode == SwitchMode.LOG_BRIDGE:
            all_gaps.extend(certify_bridge(line, frozenset(cred.log_range_ids), logs_by_id))

    selected_logs = tuple(sorted(final_state.fetched))
    retained = tuple(sorted(final_state.retained))
    complete = not retained and all(cred.certified for cred in final_state.credentials.values())
    notes = [
        "Slot costs are measured from directories actually attached at activation.",
        "Fetching a log range is charged once; ranges shared by several lines amortize the fee.",
        "Directory listings are never accepted as continuity proof.",
    ]
    return MigrationPlan(
        name=spec.name,
        status="complete" if complete else "partial",
        total_log_cost=final_state.cost,
        selected_log_ids=selected_logs,
        steps=steps,
        credentials=dict(final_state.credentials),
        gaps=all_gaps,
        retained_lines=retained,
        notes=notes,
    )


@dataclass
class Observation:
    source: str
    observed_seq: int
    evidence_id: str | None
    event: FileSystemEvent | None = None


@dataclass
class CanonicalEvent:
    canonical_id: str
    event_type: str
    src_path: str
    dest_path: str
    is_directory: bool
    correlation_id: str | None
    archive_recorded: bool
    observations: list[Observation] = field(default_factory=list)
    primary_event: FileSystemEvent | None = None

    def add_observation(self, observation: Observation) -> bool:
        for existing in self.observations:
            if existing.source == observation.source and existing.evidence_id == observation.evidence_id:
                return False
        self.observations.append(observation)
        if observation.event is not None:
            self.primary_event = observation.event
        return True

    def sources(self) -> list[str]:
        return [observation.source for observation in self.observations]

    def forward_event(self) -> FileSystemEvent:
        if self.primary_event is not None:
            event = self.primary_event
        else:
            prototype = ArchiveEvent(
                event_id=self.canonical_id,
                seq=0,
                event_type=self.event_type,
                src_path=self.src_path,
                dest_path=self.dest_path,
                is_directory=self.is_directory,
                correlation_id=self.correlation_id,
            )
            event = prototype.to_watchdog_event()
        event.canonical_event_id = self.canonical_id  # type: ignore[attr-defined]
        event.evidence_ids = tuple(obs.evidence_id for obs in self.observations if obs.evidence_id)  # type: ignore[attr-defined]
        event.observation_sources = tuple(self.sources())  # type: ignore[attr-defined]
        return event


@dataclass
class ObservationResult:
    canonical: CanonicalEvent
    merged: bool
    duplicate: bool


class EventLedger:
    """Identity-based reconciliation of archive records and live watch events."""

    def __init__(self, clock: PositionClock | None = None) -> None:
        self._clock = clock or PositionClock()
        self._by_id: dict[str, CanonicalEvent] = {}
        self._order: list[str] = []
        self._fingerprints: dict[tuple[str, str, str, bool], list[str]] = {}
        self._correlations: dict[str, str] = {}
        self._live_counter = 0

    def _index(self, canonical: CanonicalEvent) -> None:
        fingerprint = (
            canonical.event_type,
            _norm_path(canonical.src_path),
            _norm_path(canonical.dest_path) if canonical.dest_path else "",
            canonical.is_directory,
        )
        self._fingerprints.setdefault(fingerprint, []).append(canonical.canonical_id)
        if canonical.correlation_id:
            self._correlations.setdefault(canonical.correlation_id, canonical.canonical_id)

    def ingest_log(self, log: LogRange) -> list[CanonicalEvent]:
        ingested: list[CanonicalEvent] = []
        source = f"log:{log.range_id}"
        for archive_event in sorted(log.events, key=lambda item: item.seq):
            observation = Observation(
                source=source,
                observed_seq=archive_event.seq,
                evidence_id=archive_event.event_id,
                event=archive_event.to_watchdog_event(),
            )
            existing = self._by_id.get(archive_event.event_id)
            if existing is not None:
                existing.add_observation(observation)
                continue
            canonical = CanonicalEvent(
                canonical_id=archive_event.event_id,
                event_type=archive_event.event_type,
                src_path=archive_event.src_path,
                dest_path=archive_event.dest_path,
                is_directory=archive_event.is_directory,
                correlation_id=archive_event.correlation_id,
                archive_recorded=True,
                primary_event=observation.event,
            )
            canonical.add_observation(observation)
            self._by_id[canonical.canonical_id] = canonical
            self._order.append(canonical.canonical_id)
            self._index(canonical)
            ingested.append(canonical)
        return ingested

    def observe_watch(
        self,
        *,
        mount_id: str | None,
        event: FileSystemEvent,
        evidence_id: str | None = None,
        correlation_id: str | None = None,
    ) -> ObservationResult:
        source = f"watch:{mount_id or 'unknown'}"
        seq = self._clock.tick()
        event_type = event.event_type
        src_path = os.fsdecode(event.src_path)
        dest_path = os.fsdecode(event.dest_path) if event.dest_path else ""
        is_directory = bool(event.is_directory)
        explicit_correlation = correlation_id or getattr(event, "correlation_id", None)

        if evidence_id is not None:
            existing = self._by_id.get(evidence_id)
            if existing is not None:
                duplicate = not existing.add_observation(
                    Observation(source=source, observed_seq=seq, evidence_id=evidence_id, event=event)
                )
                return ObservationResult(existing, merged=True, duplicate=duplicate)
            canonical = CanonicalEvent(
                canonical_id=evidence_id,
                event_type=event_type,
                src_path=src_path,
                dest_path=dest_path,
                is_directory=is_directory,
                correlation_id=explicit_correlation,
                archive_recorded=False,
                primary_event=event,
            )
            canonical.add_observation(
                Observation(source=source, observed_seq=seq, evidence_id=evidence_id, event=event)
            )
            self._by_id[evidence_id] = canonical
            self._order.append(evidence_id)
            self._index(canonical)
            return ObservationResult(canonical, merged=False, duplicate=False)

        fingerprint = (event_type, _norm_path(src_path), _norm_path(dest_path) if dest_path else "", is_directory)
        candidates = [
            self._by_id[canonical_id]
            for canonical_id in self._fingerprints.get(fingerprint, [])
            if self._by_id[canonical_id].archive_recorded
        ]
        if explicit_correlation and explicit_correlation in self._correlations:
            linked = self._by_id[self._correlations[explicit_correlation]]
            if linked.archive_recorded and linked not in candidates:
                candidates.append(linked)
        if len(candidates) == 1:
            canonical = candidates[0]
            duplicate = not canonical.add_observation(
                Observation(source=source, observed_seq=seq, evidence_id=canonical.canonical_id, event=event)
            )
            return ObservationResult(canonical, merged=True, duplicate=duplicate)

        self._live_counter += 1
        live_id = f"live:{mount_id or 'watch'}:{self._live_counter}"
        canonical = CanonicalEvent(
            canonical_id=live_id,
            event_type=event_type,
            src_path=src_path,
            dest_path=dest_path,
            is_directory=is_directory,
            correlation_id=explicit_correlation,
            archive_recorded=False,
            primary_event=event,
        )
        canonical.add_observation(Observation(source=source, observed_seq=seq, evidence_id=None, event=event))
        self._by_id[live_id] = canonical
        self._order.append(live_id)
        self._index(canonical)
        return ObservationResult(canonical, merged=False, duplicate=False)

    def canonical_events(self) -> list[CanonicalEvent]:
        return [self._by_id[canonical_id] for canonical_id in self._order]

    def append_events(self) -> list[RepositoryEvent]:
        result: list[RepositoryEvent] = []
        for canonical in self.canonical_events():
            if canonical.archive_recorded:
                continue
            result.append(
                RepositoryEvent(
                    event_id=canonical.canonical_id,
                    event_type=canonical.event_type,
                    src_path=canonical.src_path,
                    dest_path=canonical.dest_path,
                    correlation_id=canonical.correlation_id,
                    sources=tuple(canonical.sources()),
                    append_required=True,
                    append_reason="new occurrence observed by the takeover watch after the archived chain horizon",
                    archive_recorded=False,
                )
            )
        return result

    def change_manifest(self) -> list[RepositoryEvent]:
        return [
            RepositoryEvent(
                event_id=canonical.canonical_id,
                event_type=canonical.event_type,
                src_path=canonical.src_path,
                dest_path=canonical.dest_path,
                correlation_id=canonical.correlation_id,
                sources=tuple(canonical.sources()),
                append_required=not canonical.archive_recorded,
                append_reason=(
                    "already present in fetched archive range"
                    if canonical.archive_recorded
                    else "new live occurrence requiring append"
                ),
                archive_recorded=canonical.archive_recorded,
            )
            for canonical in self.canonical_events()
        ]


class WatchBackend(Protocol):
    def start(self, mount: MountSpec, handler: FileSystemEventHandler) -> ObservedWatch | Any: ...

    def stop(self, mount: MountSpec, watch: ObservedWatch | Any | None) -> None: ...


class ObserverBackend:
    """Drive watches through the existing watchdog :class:`BaseObserver` entry."""

    def __init__(self, observer: BaseObserver) -> None:
        self.observer = observer

    def start(self, mount: MountSpec, handler: FileSystemEventHandler) -> ObservedWatch:
        return self.observer.schedule(handler, mount.path, recursive=mount.recursive)

    def stop(self, mount: MountSpec, watch: ObservedWatch | None) -> None:
        if watch is not None:
            self.observer.unschedule(watch)


class RecordingBackend:
    """Deterministic backend for planning acceptance without OS threads."""

    def __init__(self) -> None:
        self.starts: list[tuple[MountSpec, FileSystemEventHandler]] = []
        self.stops: list[MountSpec] = []
        self.watches: dict[str, ObservedWatch] = {}

    def start(self, mount: MountSpec, handler: FileSystemEventHandler) -> ObservedWatch:
        watch = ObservedWatch(mount.path, recursive=mount.recursive)
        self.starts.append((mount, handler))
        self.watches[mount.mount_id] = watch
        return watch

    def stop(self, mount: MountSpec, watch: ObservedWatch | None) -> None:
        self.stops.append(mount)
        self.watches.pop(mount.mount_id, None)


class MigrationDispatchHandler(FileSystemEventHandler):
    """Observer handler that either reconciles or dispatches the original way."""

    def __init__(
        self,
        controller: MigrationController,
        downstream: FileSystemEventHandler | None = None,
    ) -> None:
        self._controller = controller
        self._downstream = downstream

    def dispatch(self, event: FileSystemEvent) -> None:
        if not self._controller.enabled:
            if self._downstream is not None:
                self._downstream.dispatch(event)
            else:
                super().dispatch(event)
            return
        result = self._controller.on_watch_event(event)
        if self._downstream is not None:
            self._downstream.dispatch(result.canonical.forward_event())


class MigrationController:
    """Runs a :class:`MigrationPlan` against a watch backend and reconciles events."""

    def __init__(
        self,
        spec: MigrationSpec,
        *,
        ledger: EventLedger | None = None,
        backend: WatchBackend | None = None,
        downstream: FileSystemEventHandler | None = None,
        enabled: bool = True,
        clock: PositionClock | None = None,
    ) -> None:
        self.spec = spec
        self.ledger = ledger or EventLedger(clock)
        self.backend: WatchBackend = backend or RecordingBackend()
        self.downstream = downstream
        self.enabled = enabled
        self.handler = MigrationDispatchHandler(self, downstream)
        self.clock = clock or PositionClock()
        self.lifecycle: list[WatchLifecycleRecord] = []
        self._watches: dict[str, ObservedWatch | Any] = {}
        self._mounts = spec.mounts_by_id()

    def attach_watch(self, mount_id: str, watch: ObservedWatch | Any) -> None:
        """Register an already-running watch (e.g. the legacy old watch)."""

        self._watches[mount_id] = watch

    def watch_for(self, mount_id: str) -> ObservedWatch | Any | None:
        return self._watches.get(mount_id)

    def set_enabled(self, *, enabled: bool) -> None:
        self.enabled = enabled

    def _mount_id_for_event(self, event: FileSystemEvent) -> str | None:
        explicit = getattr(event, "migration_mount_id", None)
        if explicit:
            return str(explicit)
        watch_path = getattr(event, "watch_path", None)
        if watch_path:
            normalized = _norm_path(watch_path)
            for mount_id, mount in self._mounts.items():
                if _norm_path(mount.path) == normalized:
                    return mount_id
        return None

    def on_watch_event(self, event: FileSystemEvent) -> ObservationResult:
        mount_id = self._mount_id_for_event(event)
        evidence_id = getattr(event, "evidence_id", None) or getattr(event, "canonical_event_id", None)
        correlation_id = getattr(event, "correlation_id", None)
        return self.ledger.observe_watch(
            mount_id=mount_id,
            event=event,
            evidence_id=str(evidence_id) if evidence_id else None,
            correlation_id=str(correlation_id) if correlation_id else None,
        )

    def _record_lifecycle(
        self,
        step: PlanStep,
        mount: MountSpec,
        phase: str,
        position_event_id: str | None = None,
        note: str = "",
    ) -> WatchLifecycleRecord:
        record = WatchLifecycleRecord(
            mount_id=mount.mount_id,
            line_id=step.line_id,
            path=mount.path,
            recursive=mount.recursive,
            slot_cost=mount.cost(),
            phase=phase,
            position_seq=self.clock.tick(),
            position_event_id=position_event_id,
            note=note,
        )
        self.lifecycle.append(record)
        return record

    def execute(self, plan: MigrationPlan) -> ExecutionResult:
        logs_by_id = self.spec.logs_by_id()
        for step in plan.steps:
            if step.kind == StepKind.FETCH_LOG and step.log_range_id is not None:
                self.ledger.ingest_log(logs_by_id[step.log_range_id])
            elif step.kind == StepKind.START_WATCH and step.mount_id is not None:
                mount = self._mounts[step.mount_id]
                watch = self.backend.start(mount, self.handler)
                self._watches[mount.mount_id] = watch
                credential = plan.credentials.get(step.line_id) if step.line_id else None
                credential_log_ids = credential.log_range_ids if credential is not None else ()
                log_ids = tuple(dict.fromkeys((*step.evidence_refs, *credential_log_ids)))
                continuous = [logs_by_id[rid] for rid in log_ids if rid in logs_by_id]
                last_event_id = None
                events = [event for log in continuous for event in log.events]
                if events:
                    last_event_id = max(events, key=lambda item: item.seq).event_id
                self._record_lifecycle(
                    step,
                    mount,
                    "started",
                    position_event_id=last_event_id,
                    note="watch began receiving at this chain position",
                )
            elif step.kind == StepKind.STOP_WATCH and step.mount_id is not None:
                mount = self._mounts[step.mount_id]
                watch = self._watches.pop(mount.mount_id, None)
                self.backend.stop(mount, watch)
                self._record_lifecycle(step, mount, "stopped", note="watch stopped at its final receive position")
            elif step.kind == StepKind.RETAIN_LINE:
                line = next((item for item in self.spec.lines if item.line_id == step.line_id), None)
                if line is not None:
                    self._record_lifecycle(
                        step,
                        line.old_mount,
                        "retained",
                        note="original collection line kept available because evidence is insufficient",
                    )

        credentials: dict[str, TakeoverCredential] = {}
        for line_id, credential in plan.credentials.items():
            enriched = credential
            line = next((item for item in self.spec.lines if item.line_id == line_id), None)
            if line is not None:
                old_stop = next(
                    (
                        record
                        for record in reversed(self.lifecycle)
                        if record.mount_id == line.old_mount.mount_id and record.phase == "stopped"
                    ),
                    None,
                )
                new_start = next(
                    (
                        record
                        for record in reversed(self.lifecycle)
                        if record.mount_id == line.new_mount.mount_id and record.phase == "started"
                    ),
                    None,
                )
                enriched = TakeoverCredential(
                    line_id=credential.line_id,
                    mode=credential.mode,
                    certified=credential.certified,
                    log_range_ids=credential.log_range_ids,
                    bridge_event_ids=credential.bridge_event_ids,
                    transfer_event_ids=credential.transfer_event_ids,
                    accounted_event_ids=credential.accounted_event_ids,
                    old_stop=old_stop,
                    new_start=new_start,
                    gap=credential.gap,
                )
            credentials[line_id] = enriched

        return ExecutionResult(
            plan=plan,
            credentials=credentials,
            lifecycle=list(self.lifecycle),
            append_events=self.ledger.append_events(),
            canonical_events=self.ledger.canonical_events(),
            manifest=self.ledger.change_manifest(),
        )


@dataclass
class ExecutionResult:
    plan: MigrationPlan
    credentials: dict[str, TakeoverCredential]
    lifecycle: list[WatchLifecycleRecord]
    append_events: list[RepositoryEvent]
    canonical_events: list[CanonicalEvent]
    manifest: list[RepositoryEvent]


def run_controlled_migration(
    spec: MigrationSpec,
    *,
    live_events: tuple[tuple[str | None, FileSystemEvent], ...] = (),
    downstream: FileSystemEventHandler | None = None,
    enabled: bool = True,
) -> tuple[MigrationPlan, ExecutionResult, MigrationController]:
    """Plan and execute with the deterministic recording backend.

    ``live_events`` is a sequence of ``(mount_id, event)`` pairs fed through
    the controller's dispatch entry after the plan steps run.  This is the
    controllable-event acceptance path used by the demo and tests that do not
    need OS threads.
    """

    plan = plan_migration(spec)
    controller = MigrationController(
        spec,
        backend=RecordingBackend(),
        downstream=downstream,
        enabled=enabled,
    )
    result = controller.execute(plan)
    for mount_id, event in live_events:
        if mount_id is not None:
            event.migration_mount_id = mount_id  # type: ignore[attr-defined]
        controller.handler.dispatch(event)
    result = ExecutionResult(
        plan=plan,
        credentials=result.credentials,
        lifecycle=result.lifecycle,
        append_events=controller.ledger.append_events(),
        canonical_events=controller.ledger.canonical_events(),
        manifest=controller.ledger.change_manifest(),
    )
    return plan, result, controller
