"""End-to-end coverage handoff behavior through the Stream state manager."""

from __future__ import annotations

import typing as t

from singer_sdk.helpers._coverage import (
    CoverageHandoff,
    CoverageReceipt,
    ScanRange,
    read_partition_coverage,
    write_partition_coverage,
    PartitionCoverage,
    ResidualScanRange,
)
from singer_sdk.streams._state import StreamStateManager

if t.TYPE_CHECKING:
    from singer_sdk.helpers.types import TapState

A = {"country": "A"}
B = {"country": "B"}
R1_ANNUAL = {"region": "R1", "contract_type": "annual"}
R1_RENEWAL = {"region": "R1", "contract_type": "renewal"}
UPDATED_AT = "updated_at"
T_1700 = "2026-12-03T17:00:00Z"
T_1800 = "2026-12-03T18:00:00Z"


def _manager(tap_state: TapState) -> StreamStateManager:
    return StreamStateManager(
        stream_name="contracts",
        tap_state=tap_state,
        state_partitioning_keys=("region", "contract_type"),
    )


def _planned_state() -> TapState:
    receipts = (
        CoverageReceipt(
            source_context=A,
            targets=(R1_ANNUAL, R1_RENEWAL),
            replication_key=UPDATED_AT,
            fully_scanned=(ScanRange(start=None, end=T_1800, include_end=True),),
            confirmed_keys={T_1800: ("contract-1", "contract-2")},
            boundary_complete=False,
            categories=("annual",),
        ),
        CoverageReceipt(
            source_context=B,
            targets=(R1_RENEWAL,),
            replication_key=UPDATED_AT,
            fully_scanned=(ScanRange(start=None, end=T_1700, include_end=True),),
            categories=("renewal",),
        ),
    )
    stream_state: dict = {"partitions": [{"context": A}, {"context": B}]}
    CoverageHandoff(stream_name="contracts", receipts=receipts).apply(stream_state)
    return {"bookmarks": {"contracts": stream_state}}


def test_context_state_exposes_residual_ranges() -> None:
    """Reading a planned partition surfaces its local ranges."""
    tap_state = _planned_state()
    manager = _manager(tap_state)

    state = manager.get_context_state(R1_RENEWAL)
    assert state["replication_key"] == UPDATED_AT
    assert state["replication_key_value"] == T_1800
    ranges = manager.scan_ranges(R1_RENEWAL)
    assert any(rng.reason == "backfill" for rng in ranges)
    assert manager.is_state_non_resumable(R1_RENEWAL)


def test_unscheduled_partition_has_no_plan() -> None:
    """An unrelated new partition must not inherit another partition's plan."""
    tap_state = _planned_state()
    manager = _manager(tap_state)
    state = manager.get_context_state({"region": "R9", "contract_type": "annual"})
    assert "replication_key_value" not in state
    assert manager.coverage_plan({"region": "R9"}) is None


def test_clear_ranges_persists_consumption() -> None:
    """Finalizing a partition removes its local ranges from stored state."""
    tap_state = _planned_state()
    manager = _manager(tap_state)

    manager.clear_scan_ranges(R1_RENEWAL)

    coverage = read_partition_coverage(
        tap_state["bookmarks"]["contracts"],
        R1_RENEWAL,
    )
    assert coverage is not None
    assert coverage.residual_ranges == ()
    assert manager.scan_ranges(R1_RENEWAL) == ()


def test_persist_partition_state_keeps_one_cursor() -> None:
    """Bookmarks advance the plan cursor without storing per-update bookmarks."""
    tap_state = _planned_state()
    manager = _manager(tap_state)
    state = manager.get_context_state(R1_ANNUAL)
    state["replication_key_value"] = T_1800

    manager.persist_partition_state()

    coverage = read_partition_coverage(
        tap_state["bookmarks"]["contracts"],
        R1_ANNUAL,
    )
    assert coverage is not None
    assert coverage.replication_key_value == T_1800
    assert len(tap_state["bookmarks"]["contracts"]["partitions"]) == 4


def test_plan_contains_filters_fully_proven_boundary() -> None:
    """The plan's containment rule is stable across a stored round trip."""
    plan = PartitionCoverage(
        context=R1_ANNUAL,
        replication_key=UPDATED_AT,
        replication_key_value=T_1800,
        boundary_complete=False,
        residual_ranges=(
            ResidualScanRange(
                start=T_1800,
                include_start=True,
                confirmed_keys=("contract-1", "contract-2"),
            ),
        ),
        confirmed_keys={T_1800: ("contract-1", "contract-2")},
    )
    stream_state: dict = {}
    write_partition_coverage(stream_state, plan)
    restored = read_partition_coverage(stream_state, R1_ANNUAL)
    assert restored is not None
    assert not restored.contains({"id": "contract-1", UPDATED_AT: T_1800}, ("id",))
    assert restored.contains({"id": "contract-9", UPDATED_AT: T_1800}, ("id",))
