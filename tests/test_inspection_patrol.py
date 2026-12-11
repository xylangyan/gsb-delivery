"""Tests for the north/south GraphQL inspection patrol reconciliation.

These tests encode every invariant from GSB1109-PERSONAL-63317:
idempotent N0 replay, persisted N1 header reuse, bounded global in-flight
peak of two, independent south confirmation, subscription-scoped
cancellation receipts and S2 direct reread without rerun.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from inspection_patrol import (
    MAX_PENDING_EVENTS,
    NORTH,
    SOUTH,
    AdmissionGate,
    BlockedDetails,
    IdempotentArchive,
    PatrolCoordinator,
    ReadyDetails,
    ReceiptLedger,
    ScriptedInspectionGateway,
    run_bounded_load_check,
    run_scripted_scenario,
    wait_until,
)
from inspection_patrol.model import (
    ConfirmationStatus,
    DetailRow,
    InspectionHeader,
    ReceiptKind,
)

pytestmark = pytest.mark.anyio


async def test_scripted_scenario_report_locks_every_requirement(
    tmp_path,
) -> None:
    report_path = tmp_path / "inspection_report.json"
    report = await run_scripted_scenario(output_path=report_path, run_load_check=True)

    assert report_path.exists()
    persisted = json.loads(report_path.read_text(encoding="utf-8"))
    assert persisted["scenario"] == report["scenario"]

    checks = report["requirement_checks"]
    assert checks, "requirement checks must be populated"
    failed = {
        name: check["evidence"] for name, check in checks.items() if not check["passed"]
    }
    assert not failed, f"requirement checks failed: {failed}"

    peak = report["peak_in_flight"]
    assert peak["true_peak"] == MAX_PENDING_EVENTS == 2
    assert peak["sweep_from_start_end_receipts"] == 2
    assert peak["observed_high_water"] == 2
    assert peak["within_limit"] is True

    # N0 is stored exactly once even though the upstream replays it.
    n0_records = [
        record
        for record in report["archive"]["records"].values()
        if record["event_id"] == "N0"
    ]
    assert len(n0_records) == 1
    assert (
        sum(
            1
            for entry in report["archive"]["write_log"]
            if entry.get("kind") == "record" and entry.get("event_id") == "N0"
        )
        == 1
    )
    n0_statuses = [
        item["status"] for item in report["confirmations"] if item["event_id"] == "N0"
    ]
    assert n0_statuses == [
        ConfirmationStatus.STORED.value,
        ConfirmationStatus.DUPLICATE_REPLAY.value,
    ]

    # N1 header was persisted beforehand and is never requested again.
    assert "N1" in report["archive"]["headers"]
    assert "N1" not in report["upstream_requests"]["header"]
    assert report["upstream_requests"]["details"].count("N1") == 2
    assert len(report["archive"]["records"]["N1"]["rows"]) == 3
    n1_statuses = [
        item["status"] for item in report["confirmations"] if item["event_id"] == "N1"
    ]
    assert n1_statuses == [ConfirmationStatus.CONFIRMED_RECOVERED.value]

    # South confirms while N1 is blocked; S2 is reread, not rerun.
    assert report["upstream_requests"]["details"].count("S2") == 1
    assert [item["event_id"] for item in report["rereads"]] == ["S2"]
    s2_statuses = [
        item["status"] for item in report["confirmations"] if item["event_id"] == "S2"
    ]
    assert s2_statuses == [
        ConfirmationStatus.STORED.value,
        ConfirmationStatus.REREAD.value,
    ]

    # Every episode has a matching start/end receipt.
    starts = [r for r in report["receipts"] if r["kind"] == ReceiptKind.START.value]
    ends = [r for r in report["receipts"] if r["kind"] == ReceiptKind.END.value]
    assert len(starts) == len(ends) == 5
    pairs = {(r["event_id"], r["episode"]) for r in ends}
    assert pairs == {("N0", 1), ("N1", 1), ("N1", 2), ("S1", 1), ("S2", 1)}

    # The connection-loss cancellation is scoped to north and names N1.
    loss_receipts = [
        r for r in report["cancellation_receipts"] if r["reason"] == "connection_lost"
    ]
    assert len(loss_receipts) == 1
    loss = loss_receipts[0]
    assert loss["subscription_id"] == NORTH
    assert loss["zone"] == "北区"
    assert loss["affected"] == ["N1"]
    assert all(
        r["subscription_id"] != SOUTH
        for r in report["cancellation_receipts"]
        if r["seq"] < loss["seq"]
    )
    assert any(
        r["subscription_id"] == SOUTH and r["reason"] == "shutdown"
        for r in report["cancellation_receipts"]
    )

    load = report["load_check"]
    assert load["passed"] is True
    assert load["completed_confirmations"] == load["total_events"]
    assert load["peak_in_flight"] <= 2


async def test_cancelling_north_only_emits_scoped_receipt_and_south_continues() -> None:
    n1_header = InspectionHeader("N1", "北区 N1 表头", ("id",))
    s1_header = InspectionHeader("S1", "南区 S1 表头", ("id",))
    archive = IdempotentArchive()
    archive.save_header(n1_header)
    archive.save_header(s1_header)
    gateway = ScriptedInspectionGateway(
        headers={"N1": n1_header, "S1": s1_header},
        details={
            "N1": [BlockedDetails()],
            "S1": [ReadyDetails([DetailRow(1, ("south-row", "ok"))])],
        },
    )
    coordinator = PatrolCoordinator(archive, gateway, max_pending=2)

    north_channel = gateway.open_channel(NORTH, ["N1"])
    south_channel = gateway.open_channel(SOUTH, ["S1"])
    north_task = coordinator.start_subscription(NORTH, north_channel)
    south_task = coordinator.start_subscription(SOUTH, south_channel)

    try:
        await wait_until(
            lambda: (
                coordinator.ledger.is_open("N1#1")
                and "N1" in gateway.pending_blocked_events()
            ),
            message="N1 did not become blocked in flight",
        )
        await wait_until(
            lambda: any(
                item.event_id == "S1" and item.status == ConfirmationStatus.STORED.value
                for item in coordinator.confirmations
            ),
            message="S1 was not confirmed through the spare slot",
        )

        await coordinator.cancel_subscription(NORTH, reason="connection_reset")

        cancellations = [
            receipt
            for receipt in coordinator.ledger.receipts
            if receipt.kind == ReceiptKind.CANCELLATION.value
        ]
        assert len(cancellations) == 1
        assert cancellations[0].subscription_id == NORTH
        assert cancellations[0].reason == "connection_reset"
        assert cancellations[0].affected == ["N1"]
        assert not south_task.done(), "south subscription must keep running"
        assert coordinator.ledger.current_in_flight == 0
        assert not coordinator.ledger.is_open("N1#1")

        await coordinator.cancel_subscription(SOUTH, reason="operator_stop")
        south_cancellations = [
            receipt
            for receipt in coordinator.ledger.receipts
            if receipt.kind == ReceiptKind.CANCELLATION.value
            and receipt.subscription_id == SOUTH
        ]
        assert len(south_cancellations) == 1
        assert south_cancellations[0].reason == "operator_stop"
    finally:
        blocked_future = gateway._details["N1"][0].future  # noqa: SLF001
        if blocked_future is not None and not blocked_future.done():
            blocked_future.cancel()
        if not north_task.done():
            north_task.cancel()
        if not south_task.done():
            south_task.cancel()


async def test_replayed_confirmed_event_is_deduplicated_without_episode() -> None:
    header = InspectionHeader("N0", "N0 header", ("id",))
    archive = IdempotentArchive()
    archive.save_header(header)
    archive.store_confirmed(
        event_id="N0",
        subscription_id=NORTH,
        header=header,
        rows=[DetailRow(1, ("row", "ok"))],
        confirmed_seq=1,
        confirmation_status=ConfirmationStatus.STORED.value,
    )
    gateway = ScriptedInspectionGateway(
        headers={"N0": header},
        details={"N0": [ReadyDetails([DetailRow(1, ("row", "ok"))])]},
    )
    coordinator = PatrolCoordinator(archive, gateway)

    before_writes = len(archive.write_log)
    channel = gateway.open_channel(NORTH, ["N0"])
    task = coordinator.start_subscription(NORTH, channel)
    await wait_until(
        lambda: any(
            item.status == ConfirmationStatus.DUPLICATE_REPLAY.value
            for item in coordinator.confirmations
        ),
        message="duplicate replay confirmation missing",
    )
    await coordinator.shutdown()

    assert len(archive.write_log) == before_writes
    assert archive.record_write_count("N0") == 1
    assert gateway.header_requests == []
    assert gateway.detail_requests == []
    assert not coordinator.ledger.intervals
    assert task.done()


async def test_reread_confirmed_record_uses_archive_only() -> None:
    header = InspectionHeader("S2", "S2 header", ("id",))
    archive = IdempotentArchive()
    archive.save_header(header)
    record, created = archive.store_confirmed(
        event_id="S2",
        subscription_id=SOUTH,
        header=header,
        rows=[DetailRow(1, ("s2", "ok"))],
        confirmed_seq=3,
        confirmation_status=ConfirmationStatus.STORED.value,
    )
    assert created is True
    gateway = ScriptedInspectionGateway(
        headers={"S2": header},
        details={"S2": [ReadyDetails([DetailRow(1, ("s2", "ok"))])]},
    )
    coordinator = PatrolCoordinator(archive, gateway)

    reread = await coordinator.reread_confirmed("S2")
    assert reread is record
    assert gateway.header_requests == []
    assert gateway.detail_requests == []
    assert coordinator.reread_results == [
        {
            "event_id": "S2",
            "subscription_id": SOUTH,
            "zone": SOUTH,
            "rows": 1,
            "confirmation_status": ConfirmationStatus.STORED.value,
        }
    ]
    with pytest.raises(KeyError):
        await coordinator.reread_confirmed("MISSING")


def test_peak_sweep_recomputes_true_concurrency_from_receipts() -> None:
    intervals = [
        {"event_id": "A", "start_seq": 1, "end_seq": 4},
        {"event_id": "B", "start_seq": 2, "end_seq": 6},
        {"event_id": "C", "start_seq": 3, "end_seq": 5},
    ]
    assert ReceiptLedger.peak_from_intervals(intervals) == 3
    assert ReceiptLedger.peak_from_intervals([]) == 0

    ledger = ReceiptLedger(max_pending=2)
    first = ledger.open_episode(event_id="N1", subscription_id=NORTH, episode=1)
    second = ledger.open_episode(event_id="S1", subscription_id=SOUTH, episode=1)
    assert first.in_flight == 1
    assert second.in_flight == 2
    with pytest.raises(RuntimeError):
        ledger.open_episode(event_id="X", subscription_id=SOUTH, episode=1)
    ledger.close_episode("N1#1", "interrupted")
    ledger.close_episode("S1#1", "confirmed")
    assert ledger.receipt_peak() == 2


async def test_admission_gate_keeps_active_at_cap_under_contention() -> None:
    gate = AdmissionGate(limit=2)
    active = 0
    observed_peak = 0

    async def worker() -> None:
        nonlocal active, observed_peak
        async with gate.admit():
            active += 1
            observed_peak = max(observed_peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(worker() for _ in range(12)))
    assert observed_peak == 2
    assert gate.peak_active == 2
    assert gate.peak_waiting >= 1
    assert gate.active == 0


async def test_bounded_load_check_never_exceeds_two_in_flight() -> None:
    load = await run_bounded_load_check(channel_count=4, events_per_channel=8, limit=2)
    assert load["passed"] is True
    assert load["total_events"] == 32
    assert load["completed_confirmations"] == 32
    assert load["peak_in_flight"] <= 2
    assert load["sweep_peak"] <= 2
    assert load["gate_active_high_water"] <= 2
    assert load["queue_waiting_high_water"] >= 1
