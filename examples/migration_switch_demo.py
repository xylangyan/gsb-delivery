#!/usr/bin/env python3
"""Runnable end-to-end demonstration for watchdog.migration (GSB1109-43921).

The script builds the concrete month-end input described by the task card,
asks the planner for the minimum-fee executable switch order, executes it
against the deterministic recording backend with controllable events, and
prints the three deliverables:

1. the lowest-cost executable switch sequence;
2. per-line takeover credentials (stop/start positions + bridge chain);
3. the canonical repository events that actually need appending.

The real ``watchdog.observers`` entry path (threaded Observer + queue
dispatch) is covered by ``tests/test_migration_switch.py``; this script keeps
the scenario deterministic and dependency-free.

Run with the project virtualenv::

    .venv/bin/python examples/migration_switch_demo.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from watchdog.events import FileCreatedEvent, FileMovedEvent
from watchdog.migration import (
    ArchiveEvent,
    CollectionLine,
    EvidenceKind,
    LogRange,
    MigrationSpec,
    MountSpec,
    TransferEdge,
    plan_migration,
    run_controlled_migration,
)

# ruff: noqa: T201

OLD_A = "/srv/collect/old-alpha"
NEW_ROOT = "/srv/collect/new-root"
REG_OLD_A = "region:old-alpha"
REG_NEW = "region:new-root"


def flagship_spec() -> MigrationSpec:
    """The exact cap-2 vignette plus every evidence edge case in the card."""

    old_shard = LogRange(
        "LOG-SHARD-OLD",
        (REG_OLD_A,),
        cost=1,
        kind=EvidenceKind.REPLAY,
        events=(
            ArchiveEvent(
                "EV-MV-OUT-7",
                140,
                "deleted",
                f"{OLD_A}/report-2026-11.csv",
                correlation_id="cookie-7",
            ),
            ArchiveEvent(
                "EV-REN-OUT-100",
                150,
                "moved",
                f"{OLD_A}/name.dat",
                correlation_id="rename-100",
            ),
        ),
        seq_start=101,
        seq_end=150,
        description="cheap old-root replay shard (one side of the cross-root move)",
    )
    new_shard = LogRange(
        "LOG-SHARD-NEW",
        (REG_NEW,),
        cost=1,
        kind=EvidenceKind.REPLAY,
        events=(
            ArchiveEvent(
                "EV-MV-IN-7",
                160,
                "created",
                "",
                f"{NEW_ROOT}/inbox/report-2026-11.csv",
                correlation_id="cookie-7",
            ),
            ArchiveEvent(
                "EV-REN-IN-100",
                161,
                "created",
                "",
                f"{NEW_ROOT}/inbox/name-final.dat",
                correlation_id="rename-100",
            ),
        ),
        seq_start=151,
        seq_end=190,
        description="cheap new-root replay shard (other side, no shared proof)",
    )
    junction = LogRange(
        "LOG-JUNCTION",
        (REG_OLD_A, REG_NEW),
        cost=3,
        kind=EvidenceKind.CONTINUOUS_LOG,
        events=(
            ArchiveEvent(
                "EV-REN-100",
                155,
                "moved",
                f"{OLD_A}/name.dat",
                f"{NEW_ROOT}/inbox/name-final.dat",
                correlation_id="rename-100",
            ),
            ArchiveEvent(
                "EV-MV-007",
                170,
                "moved",
                f"{OLD_A}/report-2026-11.csv",
                f"{NEW_ROOT}/inbox/report-2026-11.csv",
                correlation_id="cookie-7",
            ),
            ArchiveEvent(
                "EV-REN-101",
                180,
                "moved",
                f"{OLD_A}/incoming.tmp",
                f"{OLD_A}/name.dat",
                correlation_id="rename-101",
            ),
        ),
        seq_start=95,
        seq_end=205,
        description="continuous regional chain covering the old-stop/new-start junction",
    )
    listing = LogRange(
        "LOG-LISTING",
        (REG_OLD_A, REG_NEW),
        cost=0,
        kind=EvidenceKind.DIRECTORY_LISTING,
        listing_entries=("name.dat", "name-final.dat", "report-2026-11.csv"),
        description="final directory listing only; no continuity proof",
    )
    line = CollectionLine(
        line_id="L1-alpha",
        name="alpha: rename/reuse + cross-root transfer",
        old_mount=MountSpec("watch-old-alpha", OLD_A, recursive=False, slot_cost=1),
        new_mount=MountSpec("watch-new-root", NEW_ROOT, recursive=True, slot_cost=2),
        old_region=REG_OLD_A,
        new_region=REG_NEW,
        bridge_interval=(100, 200),
        transfer_edges=(
            TransferEdge("MV-007", "L1-alpha", REG_OLD_A, REG_NEW, "EV-MV-007", "cookie-7"),
            TransferEdge("RN-100", "L1-alpha", REG_OLD_A, REG_NEW, "EV-REN-100", "rename-100"),
        ),
    )
    return MigrationSpec(
        capacity=2,
        lines=(line,),
        logs=(old_shard, new_shard, junction, listing),
        initial_active=("watch-old-alpha",),
        name="prompt-flagship-cap2",
    )


def gap_spec() -> MigrationSpec:
    line = CollectionLine(
        line_id="L2-gamma",
        name="gamma: only a one-region replay and a final listing",
        old_mount=MountSpec("watch-old-gamma", "/srv/collect/old-gamma", recursive=False, slot_cost=1),
        new_mount=MountSpec("watch-new-gamma", "/srv/collect/new-gamma", recursive=True, slot_cost=2),
        old_region="region:old-gamma",
        new_region="region:new-gamma",
        bridge_interval=(50, 90),
        transfer_edges=(
            TransferEdge("MV-G", "L2-gamma", "region:old-gamma", "region:new-gamma", "EV-MV-G", "cookie-g"),
        ),
    )
    return MigrationSpec(
        capacity=2,
        lines=(line,),
        logs=(
            LogRange(
                "LOG-GAMMA-OLD",
                ("region:old-gamma",),
                cost=1,
                kind=EvidenceKind.REPLAY,
                events=(
                    ArchiveEvent(
                        "EV-G-OUT",
                        10,
                        "deleted",
                        "/srv/collect/old-gamma/staging.csv",
                        correlation_id="cookie-g",
                    ),
                ),
                seq_start=1,
                seq_end=60,
            ),
            LogRange(
                "LOG-GAMMA-LIST",
                ("region:old-gamma", "region:new-gamma"),
                cost=0,
                kind=EvidenceKind.DIRECTORY_LISTING,
                listing_entries=("staging.csv",),
            ),
        ),
        initial_active=("watch-old-gamma",),
        name="gap-retention",
    )


def three_line_spec() -> MigrationSpec:
    lines: list[CollectionLine] = []
    logs: list[LogRange] = []
    for index, line_id in enumerate(("L1", "L2", "L3"), start=1):
        old_region = f"region:old-{line_id}"
        new_region = f"region:new-{line_id}"
        lines.append(
            CollectionLine(
                line_id=line_id,
                name=f"collection line {line_id}",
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
                cost=1,
                kind=EvidenceKind.REPLAY,
                events=(ArchiveEvent(f"EV-OLD-{line_id}", 10 * index, "modified", f"/rollout/old/{line_id}/a.dat"),),
                seq_start=1,
                seq_end=100,
            )
        )
        logs.append(
            LogRange(
                f"LOG-SHARD-NEW-{line_id}",
                (new_region,),
                cost=1,
                kind=EvidenceKind.REPLAY,
                events=(ArchiveEvent(f"EV-NEW-{line_id}", 11 * index, "created", "", f"/rollout/new/{line_id}/a.dat"),),
                seq_start=1,
                seq_end=100,
            )
        )
    logs.append(
        LogRange(
            "LOG-SPAN-12",
            ("region:old-L1", "region:new-L1", "region:old-L2", "region:new-L2"),
            cost=3,
            kind=EvidenceKind.CONTINUOUS_LOG,
            events=(
                ArchiveEvent(
                    "EV-MV-L1",
                    201,
                    "moved",
                    "/rollout/old/L1/m.csv",
                    "/rollout/new/L1/m.csv",
                    correlation_id="cookie-L1",
                ),
                ArchiveEvent(
                    "EV-MV-L2",
                    202,
                    "moved",
                    "/rollout/old/L2/m.csv",
                    "/rollout/new/L2/m.csv",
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
            cost=2,
            kind=EvidenceKind.CONTINUOUS_LOG,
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


def print_section(title: str) -> None:
    print()
    print("=" * 78)
    print(title)
    print("=" * 78)


def main() -> int:
    print_section("CASE 1 · FLAGSHIP CAP-2 HANDOVER (rename reuse + cross-root move)")
    spec = flagship_spec()
    rename_seen_by_new_watch = FileMovedEvent(f"{OLD_A}/name.dat", f"{NEW_ROOT}/inbox/name-final.dat")
    rename_seen_by_new_watch.evidence_id = "EV-REN-100"
    post_cutover = FileCreatedEvent(f"{NEW_ROOT}/inbox/after-cutover-20261203.dat")

    plan, result, _controller = run_controlled_migration(
        spec,
        live_events=(
            ("watch-new-root", rename_seen_by_new_watch),
            ("watch-new-root", post_cutover),
        ),
    )
    print(plan.render_text())
    cred = result.credentials["L1-alpha"]
    print()
    print("Per-line takeover credential (resolved at execution):")
    print(json.dumps(cred.to_dict(), ensure_ascii=False, indent=2))
    print()
    print("Repository events that genuinely need appending after this change:")
    for event in result.append_events:
        print(f"  + {event.event_id} [{event.event_type}] {event.src_path} -> {event.dest_path}")
        print(f"      sources={event.sources} reason={event.append_reason}")
    print("Reconciled occurrence count (identity ledger, duplicates merged):", len(result.canonical_events))
    for canonical in result.canonical_events:
        print(f"  - {canonical.canonical_id:<14} sources={canonical.sources()}")

    print_section("CASE 2 · INSUFFICIENT EVIDENCE -> ORIGINAL LINE RETAINS SERVICE")
    gap_plan = plan_migration(gap_spec())
    print(gap_plan.render_text())

    print_section("CASE 3 · THREE-LINE MONTH-END ROLLOUT (shared spanning logs)")
    rollout = plan_migration(three_line_spec())
    print(rollout.render_text())
    print()
    print("JSON plan (machine-readable):")
    print(rollout.to_json())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
