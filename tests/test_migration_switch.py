"""Acceptance tests for the quota-aware migration switch subsystem.

The scenarios below encode every rule in GSB1109-PERSONAL-43921:

* slot accounting by actually attached directories and the cap-2 / cost-2
  example where old-before-new overlap is impossible;
* minimum-fee log selection, the two cheap per-region shards that cannot
  correlate a cross-root move, and the spanning continuous log that can;
* rename-then-name-reuse deduplication by verifiable event identity;
* final directory listings being insufficient continuity proof;
* retaining the original line with concrete gaps when evidence is lacking;
* a three-line ordered rollout with shared log fees;
* acceptance through the existing watchdog observer entry with controllable
  events, plus untouched original dispatch when the feature is disabled.
"""

from __future__ import annotations

import json
import os
import threading
from typing import TYPE_CHECKING

import pytest

from watchdog.events import (
    FileCreatedEvent,
    FileMovedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.migration import (
    ArchiveEvent,
    CanonicalEvent,
    CollectionLine,
    EventLedger,
    EvidenceKind,
    GapReason,
    LogRange,
    MigrationController,
    MigrationSpec,
    MountSpec,
    ObserverBackend,
    StepKind,
    SwitchMode,
    TransferEdge,
    count_attached_directories,
    plan_migration,
    run_controlled_migration,
)
from watchdog.observers.api import BaseObserver, EventEmitter

if TYPE_CHECKING:
    from pathlib import Path

REG_OLD_A = "region:old-alpha"
REG_NEW = "region:new-root"

OLD_ROOT = "/srv/collect/old-alpha"
NEW_ROOT = "/srv/collect/new-root"


def junction_log(*, cost: int = 3, range_id: str = "LOG-JUNCTION") -> LogRange:
    return LogRange(
        range_id=range_id,
        regions=(REG_OLD_A, REG_NEW),
        cost=cost,
        kind=EvidenceKind.CONTINUOUS_LOG,
        events=(
            ArchiveEvent(
                "EV-REN-100",
                155,
                "moved",
                f"{OLD_ROOT}/name.dat",
                f"{NEW_ROOT}/inbox/name-final.dat",
                is_directory=False,
                correlation_id="rename-100",
            ),
            ArchiveEvent(
                "EV-MV-007",
                170,
                "moved",
                f"{OLD_ROOT}/report-2026-11.csv",
                f"{NEW_ROOT}/inbox/report-2026-11.csv",
                is_directory=False,
                correlation_id="cookie-7",
            ),
            ArchiveEvent(
                "EV-REN-101",
                180,
                "moved",
                f"{OLD_ROOT}/incoming.tmp",
                f"{OLD_ROOT}/name.dat",
                is_directory=False,
                correlation_id="rename-101",
            ),
        ),
        seq_start=95,
        seq_end=205,
        description="continuous regional chain bridging old stop and new start",
    )


def cheap_shards() -> tuple[LogRange, LogRange]:
    old_shard = LogRange(
        "LOG-SHARD-OLD",
        (REG_OLD_A,),
        1,
        EvidenceKind.REPLAY,
        events=(
            ArchiveEvent(
                "EV-MV-OUT-7",
                140,
                "deleted",
                f"{OLD_ROOT}/report-2026-11.csv",
                "",
                is_directory=False,
                correlation_id="cookie-7",
            ),
            ArchiveEvent(
                "EV-REN-OUT-100",
                150,
                "moved",
                f"{OLD_ROOT}/name.dat",
                "",
                is_directory=False,
                correlation_id="rename-100",
            ),
        ),
        seq_start=101,
        seq_end=150,
        description="cheap old-root replay shard",
    )
    new_shard = LogRange(
        "LOG-SHARD-NEW",
        (REG_NEW,),
        1,
        EvidenceKind.REPLAY,
        events=(
            ArchiveEvent(
                "EV-MV-IN-7",
                160,
                "created",
                "",
                f"{NEW_ROOT}/inbox/report-2026-11.csv",
                is_directory=False,
                correlation_id="cookie-7",
            ),
            ArchiveEvent(
                "EV-REN-IN-100",
                161,
                "created",
                "",
                f"{NEW_ROOT}/inbox/name-final.dat",
                is_directory=False,
                correlation_id="rename-100",
            ),
        ),
        seq_start=151,
        seq_end=190,
        description="cheap new-root replay shard",
    )
    return old_shard, new_shard


def listing_log() -> LogRange:
    return LogRange(
        "LOG-LISTING",
        (REG_OLD_A, REG_NEW),
        0,
        EvidenceKind.DIRECTORY_LISTING,
        listing_entries=("name.dat", "name-final.dat", "report-2026-11.csv"),
        description="final directory listing only",
    )


def vignette_line() -> CollectionLine:
    return CollectionLine(
        line_id="L1",
        name="alpha rename-and-reuse line",
        old_mount=MountSpec("old-A", OLD_ROOT, recursive=False, slot_cost=1),
        new_mount=MountSpec("new-root", NEW_ROOT, recursive=True, slot_cost=2),
        old_region=REG_OLD_A,
        new_region=REG_NEW,
        bridge_interval=(100, 200),
        transfer_edges=(
            TransferEdge("MV-007", "L1", REG_OLD_A, REG_NEW, "EV-MV-007", "cookie-7"),
            TransferEdge("RN-100", "L1", REG_OLD_A, REG_NEW, "EV-REN-100", "rename-100"),
        ),
    )


def build_vignette_spec(*, extra_logs: tuple[LogRange, ...] = ()) -> MigrationSpec:
    old_shard, new_shard = cheap_shards()
    return MigrationSpec(
        capacity=2,
        lines=(vignette_line(),),
        logs=(old_shard, new_shard, junction_log(), listing_log(), *extra_logs),
        initial_active=("old-A",),
        name="prompt-vignette",
    )


def build_gap_spec() -> MigrationSpec:
    line = CollectionLine(
        line_id="L-GAP",
        name="unprovable line",
        old_mount=MountSpec("old-gap", "/srv/collect/old-gap", recursive=False, slot_cost=1),
        new_mount=MountSpec("new-gap", "/srv/collect/new-gap", recursive=True, slot_cost=2),
        old_region="region:old-gap",
        new_region="region:new-gap",
        bridge_interval=(50, 90),
        transfer_edges=(TransferEdge("MV-G", "L-GAP", "region:old-gap", "region:new-gap", "EV-MV-G", "cookie-g"),),
    )
    old_replay = LogRange(
        "LOG-GAP-OLD",
        ("region:old-gap",),
        1,
        EvidenceKind.REPLAY,
        events=(
            ArchiveEvent(
                "EV-G-OUT",
                10,
                "deleted",
                "/srv/collect/old-gap/f.csv",
                "",
                is_directory=False,
                correlation_id="cookie-g",
            ),
        ),
        seq_start=1,
        seq_end=60,
    )
    snapshot = LogRange(
        "LOG-GAP-LIST",
        ("region:old-gap", "region:new-gap"),
        0,
        EvidenceKind.DIRECTORY_LISTING,
        listing_entries=("f.csv",),
    )
    return MigrationSpec(
        capacity=2,
        lines=(line,),
        logs=(old_replay, snapshot),
        initial_active=("old-gap",),
        name="gap-case",
    )


def build_three_line_spec() -> MigrationSpec:
    lines = []
    logs: list[LogRange] = []
    for index, line_id in enumerate(("L1", "L2", "L3"), start=1):
        old_region = f"region:old-{line_id}"
        new_region = f"region:new-{line_id}"
        lines.append(
            CollectionLine(
                line_id=line_id,
                name=f"line {line_id}",
                old_mount=MountSpec(f"old-{line_id}", f"/rollout/old/{line_id}", recursive=False, slot_cost=1),
                new_mount=MountSpec(f"new-{line_id}", f"/rollout/new/{line_id}", recursive=False, slot_cost=1),
                old_region=old_region,
                new_region=new_region,
                transfer_edges=(
                    (
                        TransferEdge(
                            f"MV-{line_id}",
                            line_id,
                            old_region,
                            new_region,
                            f"EV-MV-{line_id}",
                            f"cookie-{line_id}",
                        ),
                    )
                    if line_id != "L3"
                    else ()
                ),
            )
        )
        logs.append(
            LogRange(
                f"LOG-SHARD-OLD-{line_id}",
                (old_region,),
                1,
                EvidenceKind.REPLAY,
                events=(ArchiveEvent(f"EV-OLD-{line_id}", 10 * index, "modified", f"/rollout/old/{line_id}/a.dat"),),
                seq_start=1,
                seq_end=100,
            )
        )
        logs.append(
            LogRange(
                f"LOG-SHARD-NEW-{line_id}",
                (new_region,),
                1,
                EvidenceKind.REPLAY,
                events=(ArchiveEvent(f"EV-NEW-{line_id}", 11 * index, "created", "", f"/rollout/new/{line_id}/a.dat"),),
                seq_start=1,
                seq_end=100,
            )
        )
    logs.append(
        LogRange(
            "LOG-SPAN-12",
            ("region:old-L1", "region:new-L1", "region:old-L2", "region:new-L2"),
            3,
            EvidenceKind.CONTINUOUS_LOG,
            events=(
                ArchiveEvent(
                    "EV-MV-L1",
                    201,
                    "moved",
                    "/rollout/old/L1/m.csv",
                    "/rollout/new/L1/m.csv",
                    is_directory=False,
                    correlation_id="cookie-L1",
                ),
                ArchiveEvent(
                    "EV-MV-L2",
                    202,
                    "moved",
                    "/rollout/old/L2/m.csv",
                    "/rollout/new/L2/m.csv",
                    is_directory=False,
                    correlation_id="cookie-L2",
                ),
            ),
            seq_start=1,
            seq_end=300,
        )
    )
    logs.append(
        LogRange(
            "LOG-SPAN-3",
            ("region:old-L3", "region:new-L3"),
            2,
            EvidenceKind.CONTINUOUS_LOG,
            events=(ArchiveEvent("EV-SPAN-L3", 203, "moved", "/rollout/old/L3/m.csv", "/rollout/new/L3/m.csv"),),
            seq_start=1,
            seq_end=300,
        )
    )
    return MigrationSpec(
        capacity=3,
        lines=tuple(lines),
        logs=tuple(logs),
        initial_active=("old-L1", "old-L2", "old-L3"),
        name="three-line-rollout",
    )


class CollectingHandler(FileSystemEventHandler):
    def __init__(self, expected: int = 1) -> None:
        self.events: list[FileSystemEvent] = []
        self._lock = threading.Lock()
        self._expected = expected
        self.received = threading.Event()

    def on_any_event(self, event: FileSystemEvent) -> None:
        with self._lock:
            self.events.append(event)
            if len(self.events) >= self._expected:
                self.received.set()


class IdleEmitter(EventEmitter):
    def queue_events(self, timeout: float) -> None:
        self.stopped_event.wait(timeout)


@pytest.fixture
def controlled_observer():
    observer = BaseObserver(IdleEmitter, timeout=0.05)
    observer.start()
    try:
        yield observer
    finally:
        observer.stop()
        observer.join(5)
        assert not observer.is_alive()


def test_slot_cost_counts_directories_actually_attached(tmp_path: Path) -> None:
    flat = tmp_path / "flat"
    flat.mkdir()
    tree = tmp_path / "tree"
    (tree / "a" / "b").mkdir(parents=True)
    (tree / "c").mkdir()
    assert count_attached_directories(flat, recursive=False) == 1
    assert count_attached_directories(flat, recursive=True) == 1
    assert count_attached_directories(tree, recursive=True) == 1 + 3
    mount = MountSpec("m", str(tree), recursive=True)
    assert mount.cost() == 4
    declared = MountSpec("m2", str(tree), recursive=True, slot_cost=7)
    assert declared.cost() == 7
    missing = MountSpec("m3", str(tmp_path / "nope"), recursive=True)
    with pytest.raises(FileNotFoundError):
        missing.cost()


def test_prompt_example_capacity_forces_stop_before_start() -> None:
    spec = build_vignette_spec()
    plan = plan_migration(spec)

    assert plan.status == "complete"
    assert plan.total_log_cost == 3
    assert plan.selected_log_ids == ("LOG-JUNCTION",)
    kinds = [(step.kind, step.mount_id or step.log_range_id) for step in plan.steps]
    assert kinds == [
        (StepKind.FETCH_LOG, "LOG-JUNCTION"),
        (StepKind.STOP_WATCH, "old-A"),
        (StepKind.START_WATCH, "new-root"),
        (StepKind.VERIFY_TAKEOVER, "new-root"),
    ]
    for step in plan.steps:
        assert step.slots_before <= spec.capacity
        assert step.slots_after <= spec.capacity
    stop_step = plan.steps[1]
    start_step = plan.steps[2]
    assert stop_step.slots_after == 0
    assert start_step.slots_after == 2
    assert all(
        step.log_range_id not in {"LOG-SHARD-OLD", "LOG-SHARD-NEW", "LOG-LISTING"}
        for step in plan.steps
        if step.kind == StepKind.FETCH_LOG
    )

    credential = plan.credentials["L1"]
    assert credential.certified is True
    assert credential.mode == SwitchMode.LOG_BRIDGE
    assert credential.log_range_ids == ("LOG-JUNCTION",)
    assert "EV-REN-100" in credential.bridge_event_ids
    assert "EV-REN-101" in credential.bridge_event_ids
    assert "EV-MV-007" in credential.transfer_event_ids
    assert plan.gaps == []


def test_cheap_two_shards_cannot_correlate_cross_root_move() -> None:
    spec = build_gap_spec()
    plan = plan_migration(spec)
    reasons = {gap.reason for gap in plan.gaps}
    assert GapReason.SNAPSHOT_ONLY in reasons
    assert GapReason.CROSS_REGION_MOVE_UNCORRELATED in reasons

    ledger = EventLedger()
    old_shard, new_shard = cheap_shards()
    ledger.ingest_log(old_shard)
    ledger.ingest_log(new_shard)
    canonical_ids = {event.canonical_id for event in ledger.canonical_events()}
    assert {"EV-MV-OUT-7", "EV-MV-IN-7"} <= canonical_ids
    assert "EV-MV-007" not in canonical_ids
    move_canonicals = [event for event in ledger.canonical_events() if event.correlation_id == "cookie-7"]
    assert len(move_canonicals) == 2
    assert all(not (event.src_path and event.dest_path) for event in move_canonicals)


def test_cheapest_certified_spanning_bundle_wins() -> None:
    lite = junction_log(cost=2, range_id="LOG-JUNCTION-LITE")
    spec = build_vignette_spec(extra_logs=(lite,))
    plan = plan_migration(spec)
    assert plan.status == "complete"
    assert plan.total_log_cost == 2
    assert plan.selected_log_ids == ("LOG-JUNCTION-LITE",)


def test_rename_reuse_deduplicates_by_evidence_identity_not_name() -> None:
    ledger = EventLedger()
    ledger.ingest_log(junction_log())

    renamed = FileMovedEvent(f"{OLD_ROOT}/name.dat", f"{NEW_ROOT}/inbox/name-final.dat")
    renamed.evidence_id = "EV-REN-100"  # type: ignore[attr-defined]
    result = ledger.observe_watch(mount_id="new-root", event=renamed, evidence_id="EV-REN-100")
    assert result.merged is True
    assert result.canonical.canonical_id == "EV-REN-100"
    assert result.canonical.sources() == ["log:LOG-JUNCTION", "watch:new-root"]

    fresh = FileCreatedEvent(f"{NEW_ROOT}/inbox/fresh-20261203.dat")
    ledger.observe_watch(mount_id="new-root", event=fresh)

    canonicals = ledger.canonical_events()
    by_id = {event.canonical_id: event for event in canonicals}
    assert "EV-REN-100" in by_id
    assert "EV-REN-101" in by_id
    reuse = by_id["EV-REN-101"]
    assert reuse.src_path == f"{OLD_ROOT}/incoming.tmp"
    assert reuse.dest_path == f"{OLD_ROOT}/name.dat"
    assert by_id["EV-REN-100"].src_path == f"{OLD_ROOT}/name.dat"

    def basenames(event: CanonicalEvent) -> set[str]:
        return {name for name in (os.path.basename(event.src_path), os.path.basename(event.dest_path)) if name}

    name_buckets: dict[str, list[str]] = {}
    for canonical in canonicals:
        for name in basenames(canonical):
            name_buckets.setdefault(name, []).append(canonical.canonical_id)
    assert name_buckets["name.dat"] == ["EV-REN-100", "EV-REN-101"]
    # A name-keyed dedup keeps only the first occurrence in the reused-name
    # bucket, so the later file reusing the old name would be swallowed.
    assert name_buckets["name.dat"][0] == "EV-REN-100"
    assert name_buckets["name.dat"][1] == "EV-REN-101"

    identity_occurrences = {
        event.canonical_id for event in canonicals if "name.dat" in (event.src_path + event.dest_path)
    }
    assert identity_occurrences == {"EV-REN-100", "EV-REN-101"}

    append_events = ledger.append_events()
    assert [event.event_id for event in append_events] == ["live:new-root:1"]
    assert append_events[0].sources == ("watch:new-root",)


def test_snapshot_listing_alone_retains_line_and_points_at_gap() -> None:
    spec = build_gap_spec()
    plan = plan_migration(spec)
    assert plan.status == "partial"
    assert plan.retained_lines == ("L-GAP",)
    assert [step.kind for step in plan.steps] == [StepKind.RETAIN_LINE]

    controller = MigrationController(spec)
    result = controller.execute(plan)
    backend = controller.backend
    assert hasattr(backend, "stops")
    assert backend.stops == []
    assert [record.phase for record in result.lifecycle] == ["retained"]
    credential = result.credentials["L-GAP"]
    assert credential.certified is False
    assert credential.mode == SwitchMode.RETAIN
    assert credential.gap is not None
    gap_reasons = {gap.reason for gap in plan.gaps}
    assert GapReason.SNAPSHOT_ONLY in gap_reasons
    assert GapReason.CROSS_REGION_MOVE_UNCORRELATED in gap_reasons
    assert any("L-GAP" in gap.line_id and gap.missing for gap in plan.gaps)
    rendered = plan.render_text()
    assert "NOT CERTIFIED" in rendered
    assert "L-GAP" in rendered


def test_three_line_rollout_orders_and_shares_spanning_log() -> None:
    spec = build_three_line_spec()
    plan = plan_migration(spec)

    assert plan.status == "complete"
    assert plan.total_log_cost == 5
    assert set(plan.selected_log_ids) == {"LOG-SPAN-12", "LOG-SPAN-3"}
    fetch_counts: dict[str, int] = {}
    for step in plan.steps:
        assert step.slots_after <= spec.capacity
        if step.kind == StepKind.FETCH_LOG and step.log_range_id is not None:
            fetch_counts[step.log_range_id] = fetch_counts.get(step.log_range_id, 0) + 1
    assert fetch_counts["LOG-SPAN-12"] == 1
    assert fetch_counts["LOG-SPAN-3"] == 1
    assert not any(log_id.startswith("LOG-SHARD") for log_id in plan.selected_log_ids)

    span12_fetch = next(
        index
        for index, step in enumerate(plan.steps)
        if step.kind == StepKind.FETCH_LOG and step.log_range_id == "LOG-SPAN-12"
    )
    first_old_stop = next(
        index for index, step in enumerate(plan.steps) if step.kind == StepKind.STOP_WATCH and step.line_id == "L1"
    )
    assert span12_fetch < first_old_stop

    assert set(plan.credentials["L1"].log_range_ids) == {"LOG-SPAN-12"}
    assert set(plan.credentials["L2"].log_range_ids) == {"LOG-SPAN-12"}
    assert plan.credentials["L3"].log_range_ids == ("LOG-SPAN-3",)
    assert plan.gaps == []

    round_trip = json.loads(plan.to_json())
    assert round_trip["total_log_cost"] == 5
    assert len(round_trip["steps"]) == len(plan.steps)


def test_controlled_execution_produces_credentials_and_append_set() -> None:
    spec = build_vignette_spec()
    renamed = FileMovedEvent(f"{OLD_ROOT}/name.dat", f"{NEW_ROOT}/inbox/name-final.dat")
    renamed.evidence_id = "EV-REN-100"  # type: ignore[attr-defined]
    fresh = FileCreatedEvent(f"{NEW_ROOT}/inbox/after-cutover.dat")

    downstream = CollectingHandler(expected=0)
    plan, result, _controller = run_controlled_migration(
        spec,
        live_events=(("new-root", renamed), ("new-root", fresh)),
        downstream=downstream,
    )

    assert plan.status == "complete"
    credential = result.credentials["L1"]
    assert credential.old_stop is not None
    assert credential.old_stop.phase == "stopped"
    assert credential.new_start is not None
    assert credential.new_start.phase == "started"
    assert credential.old_stop.mount_id == "old-A"
    assert credential.new_start.mount_id == "new-root"
    assert len(result.append_events) == 1
    assert result.append_events[0].event_id == "live:new-root:1"
    assert len(downstream.events) == 2
    forwarded_move = downstream.events[0]
    assert getattr(forwarded_move, "canonical_event_id", None) == "EV-REN-100"
    assert set(getattr(forwarded_move, "observation_sources", ())) == {
        "log:LOG-JUNCTION",
        "watch:new-root",
    }


def test_observer_entry_enabled_reconciles_controllable_events(
    controlled_observer: BaseObserver, tmp_path: Path
) -> None:
    old_dir = tmp_path / "old-alpha"
    new_root = tmp_path / "new-root"
    inbox = new_root / "inbox"
    old_dir.mkdir()
    inbox.mkdir(parents=True)

    spec = MigrationSpec(
        capacity=2,
        lines=(
            CollectionLine(
                "L1",
                "vignette",
                MountSpec("old-A", str(old_dir), recursive=False),
                MountSpec("new-root", str(new_root), recursive=True),
                REG_OLD_A,
                REG_NEW,
                bridge_interval=(100, 200),
                transfer_edges=(TransferEdge("MV-007", "L1", REG_OLD_A, REG_NEW, "EV-MV-007", "cookie-7"),),
            ),
        ),
        logs=(junction_log(),),
        initial_active=("old-A",),
        name="observer-acceptance",
    )
    assert spec.mounts_by_id()["new-root"].cost() == 2
    assert spec.mounts_by_id()["old-A"].cost() == 1

    downstream = CollectingHandler(expected=2)
    controller = MigrationController(
        spec,
        backend=ObserverBackend(controlled_observer),
        downstream=downstream,
        enabled=True,
    )

    old_watch = controlled_observer.schedule(controller.handler, str(old_dir), recursive=False)
    controller.attach_watch("old-A", old_watch)

    plan = plan_migration(spec)
    result = controller.execute(plan)
    assert result.credentials["L1"].certified is True
    new_watch = controller.watch_for("new-root")
    assert new_watch is not None

    rename_event = FileMovedEvent(str(old_dir / "name.dat"), str(inbox / "name-final.dat"))
    rename_event.evidence_id = "EV-REN-100"  # type: ignore[attr-defined]
    fresh_event = FileCreatedEvent(str(inbox / "fresh.dat"))
    controlled_observer.event_queue.put((rename_event, new_watch))
    controlled_observer.event_queue.put((fresh_event, new_watch))

    assert downstream.received.wait(timeout=5)
    assert len(downstream.events) == 2

    canonical_move = downstream.events[0]
    assert getattr(canonical_move, "canonical_event_id", None) == "EV-REN-100"
    assert getattr(canonical_move, "observation_sources", ())[-1] == "watch:new-root"
    assert downstream.events[1].event_type == "created"
    assert downstream.events[1].src_path == str(inbox / "fresh.dat")

    append_ids = [event.event_id for event in controller.ledger.append_events()]
    assert append_ids == ["live:new-root:1"]

    watched_paths = {emitter.watch.path for emitter in controlled_observer.emitters}
    assert str(old_dir) not in watched_paths
    assert str(new_root) in watched_paths


def test_observer_entry_disabled_dispatches_original_events_untouched(
    controlled_observer: BaseObserver, tmp_path: Path
) -> None:
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()

    class RawRecorder(FileSystemEventHandler):
        def __init__(self) -> None:
            self.events: list[FileSystemEvent] = []
            self.received = threading.Event()

        def on_any_event(self, event: FileSystemEvent) -> None:
            self.events.append(event)
            self.received.set()

    recorder = RawRecorder()
    spec = MigrationSpec(
        capacity=1,
        lines=(
            CollectionLine(
                "L0",
                "passthrough",
                MountSpec("old", str(watch_dir), recursive=False, slot_cost=1),
                MountSpec("new", str(watch_dir), recursive=False, slot_cost=1),
                "R0",
                "R0",
            ),
        ),
        logs=(),
        initial_active=("old",),
        name="disabled",
    )
    controller = MigrationController(
        spec,
        backend=ObserverBackend(controlled_observer),
        downstream=recorder,
        enabled=False,
    )
    watch = controlled_observer.schedule(controller.handler, str(watch_dir), recursive=False)

    injected = FileCreatedEvent(str(watch_dir / "plain.txt"))
    injected.marker = "original-dispatch"  # type: ignore[attr-defined]
    controlled_observer.event_queue.put((injected, watch))

    assert recorder.received.wait(timeout=5)
    assert len(recorder.events) == 1
    assert recorder.events[0] is injected
    assert getattr(recorder.events[0], "marker", None) == "original-dispatch"
    assert controller.ledger.canonical_events() == []
