"""Deterministic scripted run of the GSB1109-PERSONAL-63317 incident.

Timeline (all synchronization is gate/poll based, no wall-clock sleeps):

1. North opens; N0 is confirmed and stored once.
2. N1's header is already in the archive (已落档); its detail call blocks
   and N1 holds one of the two global in-flight slots.
3. South opens; ready S1 and S2 are confirmed in turn through the spare
   slot without waiting for N1.  The true peak reaches two.
4. North connection drops: only the north subscription receives a
   connection-scoped cancellation receipt and N1 episode #1 closes as
   interrupted; south keeps running.
5. North reopens and the upstream replays N0 + unfinished N1: N0 is
   deduplicated (no second record), N1 reuses its persisted header and only
   fetches the missing details, then is confirmed as recovered.
6. Confirmed S2 is re-read from the archive at that moment; the unrelated
   north reconnect never reruns S2.
7. Teardown cancels the remaining subscriptions with correctly scoped
   receipts; an isolated bounded-load check proves the peak never grows
   with load.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .archive import IdempotentArchive
from .coordinator import PatrolCoordinator
from .gateway import (
    BlockedDetails,
    ReadyDetails,
    ScriptedInspectionGateway,
)
from .ledger import ReceiptLedger
from .model import (
    MAX_PENDING_EVENTS,
    NORTH,
    SOUTH,
    ConfirmationStatus,
    DetailRow,
    InspectionHeader,
    ReceiptKind,
)
from .report import build_report, write_report

DEFAULT_REPORT_PATH = "inspection_patrol_report.json"


async def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
    interval: float = 0.002,
    message: str = "condition was not met before timeout",
) -> None:
    """Poll a synchronous predicate on the event loop."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if predicate():
            return
        if loop.time() >= deadline:
            raise AssertionError(message)
        await asyncio.sleep(interval)


def _build_scripted_world() -> tuple[
    IdempotentArchive, ScriptedInspectionGateway, dict[str, InspectionHeader]
]:
    n0_header = InspectionHeader(
        "N0",
        "北区 N0 巡检表头",
        ("巡检单号", "区域", "点位", "检查项", "状态"),
    )
    n1_header = InspectionHeader(
        "N1",
        "北区 N1 巡检表头（断连前已落档）",
        ("巡检单号", "区域", "点位", "检查项", "状态", "复核人"),
    )
    s1_header = InspectionHeader(
        "S1",
        "南区 S1 巡检表头",
        ("巡检单号", "区域", "点位", "检查项", "状态"),
    )
    s2_header = InspectionHeader(
        "S2",
        "南区 S2 巡检表头",
        ("巡检单号", "区域", "点位", "检查项", "状态", "采样值"),
    )
    headers = {"N0": n0_header, "N1": n1_header, "S1": s1_header, "S2": s2_header}

    n0_rows = [
        DetailRow(1, ("N0-01", "北区", "北门闸机", "外观", "正常")),
        DetailRow(2, ("N0-02", "北区", "配电房", "温度", "正常")),
    ]
    n1_missing_rows = [
        DetailRow(1, ("N1-01", "北区", "一号货架", "液位", "待复核")),
        DetailRow(2, ("N1-02", "北区", "二号货架", "压力", "正常")),
        DetailRow(3, ("N1-03", "北区", "冷库机组", "电流", "偏高")),
    ]
    s1_rows = [
        DetailRow(1, ("S1-01", "南区", "东门围挡", "完整性", "正常")),
        DetailRow(2, ("S1-02", "南区", "泵房", "振动", "正常")),
    ]
    s2_rows = [
        DetailRow(1, ("S2-01", "南区", "分拣线 A", "节拍", "达标")),
        DetailRow(2, ("S2-02", "南区", "分拣线 B", "节拍", "达标")),
        DetailRow(3, ("S2-03", "南区", "打包台", "称重", "正常")),
    ]

    archive = IdempotentArchive()
    # N1's header is already filed before this run starts.
    archive.save_header(n1_header, source="preexisting_archive")

    gateway = ScriptedInspectionGateway(
        headers,
        {
            "N0": [ReadyDetails(n0_rows)],
            # First N1 detail call blocks and is failed by the north drop;
            # the recovery call after reopen returns the missing rows.
            "N1": [BlockedDetails(), ReadyDetails(n1_missing_rows)],
            "S1": [ReadyDetails(s1_rows)],
            "S2": [ReadyDetails(s2_rows)],
        },
    )
    return archive, gateway, headers


async def run_bounded_load_check(
    *,
    channel_count: int = 8,
    events_per_channel: int = 12,
    limit: int = MAX_PENDING_EVENTS,
) -> dict[str, Any]:
    """Prove that arbitrarily large load never inflates the real peak."""
    total_events = channel_count * events_per_channel
    blocked_id = "L000"
    archive = IdempotentArchive()
    headers: dict[str, InspectionHeader] = {}
    details: dict[str, list[Any]] = {}
    for index in range(total_events):
        event_id = f"L{index:03d}"
        headers[event_id] = InspectionHeader(
            event_id, f"负载巡检表头 {index}", ("序号", "结果")
        )
        if event_id == blocked_id:
            details[event_id] = [BlockedDetails()]
        else:
            details[event_id] = [ReadyDetails([DetailRow(1, ("load-row", "ok"))])]

    gateway = ScriptedInspectionGateway(headers, details)
    coordinator = PatrolCoordinator(archive, gateway, max_pending=limit)

    for channel_index in range(channel_count):
        start = channel_index * events_per_channel
        event_ids = [
            f"L{index:03d}" for index in range(start, start + events_per_channel)
        ]
        channel = gateway.open_channel(f"load-{channel_index}", event_ids)
        coordinator.start_subscription(f"load-{channel_index}", channel)

    await wait_until(
        lambda: coordinator.ledger.is_open(f"{blocked_id}#1"),
        timeout=10.0,
        message="blocked load event was never admitted",
    )
    # The blocked event is first on channel 0; its 11 successors queue behind
    # it, while the other 7 channels (84 events) drain through one free slot.
    expected_before_release = total_events - events_per_channel
    await wait_until(
        lambda: len(coordinator.confirmations) == expected_before_release,
        timeout=30.0,
        message=(
            "load drain stalled: "
            f"{len(coordinator.confirmations)} != {expected_before_release}"
        ),
    )

    peak_while_blocked = coordinator.ledger.observed_peak
    gateway.resolve_blocked(blocked_id, [DetailRow(1, ("recovered-after-load", "ok"))])
    await wait_until(
        lambda: len(coordinator.confirmations) == total_events,
        timeout=30.0,
        message="not all load events were confirmed after releasing the block",
    )
    await asyncio.sleep(0)

    sweep_peak = ReceiptLedger.peak_from_intervals(coordinator.ledger.intervals)
    result = {
        "total_events": total_events,
        "channels": channel_count,
        "events_per_channel": events_per_channel,
        "completed_confirmations": len(coordinator.confirmations),
        "peak_while_blocked": peak_while_blocked,
        "peak_in_flight": coordinator.ledger.observed_peak,
        "sweep_peak": sweep_peak,
        "gate_active_high_water": coordinator.gate.peak_active,
        "queue_waiting_high_water": coordinator.gate.peak_waiting,
        "limit": limit,
        "blocked_event": blocked_id,
        "passed": (
            len(coordinator.confirmations) == total_events
            and coordinator.ledger.observed_peak <= limit
            and sweep_peak <= limit
            and coordinator.gate.peak_active <= limit
        ),
    }
    await coordinator.shutdown()
    return result


def _check(
    checks: dict[str, dict[str, Any]],
    name: str,
    passed: bool,
    evidence: str,
) -> None:
    checks[name] = {"passed": bool(passed), "evidence": evidence}


def _evaluate_requirements(
    coordinator: PatrolCoordinator,
    gateway: ScriptedInspectionGateway,
    archive: IdempotentArchive,
    load_check: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    ledger = coordinator.ledger
    receipts = ledger.receipts
    confirmations = coordinator.confirmations
    checks: dict[str, dict[str, Any]] = {}

    def confs_for(event_id: str) -> list[Any]:
        return [item for item in confirmations if item.event_id == event_id]

    n0_statuses = [item.status for item in confs_for("N0")]
    n1_statuses = [item.status for item in confs_for("N1")]
    s2_statuses = [item.status for item in confs_for("S2")]

    _check(
        checks,
        "two_graphql_subscriptions_separated",
        {NORTH, SOUTH} <= {r.subscription_id for r in receipts}
        and any(c.subscription_id == NORTH for c in confirmations)
        and any(c.subscription_id == SOUTH for c in confirmations),
        "north/north 与 south/south 各自有独立 open 回执、消费任务和确认结果",
    )

    n1_header_persisted = archive.has_header("N1")
    n1_header_not_rerequested = "N1" not in gateway.header_requests
    _check(
        checks,
        "persisted_n1_header_not_requested_on_recovery",
        n1_header_persisted and n1_header_not_rerequested,
        (
            f"归档已有 N1 表头={n1_header_persisted}；"
            f"运行期 header 请求={gateway.header_requests}（不含 N1）"
        ),
    )

    n1_detail_calls = gateway.detail_requests.count("N1")
    n1_record = archive.records.get("N1")
    _check(
        checks,
        "recovery_fills_only_n1_missing_details",
        n1_detail_calls == 2
        and n1_record is not None
        and len(n1_record.rows) == 3
        and ConfirmationStatus.CONFIRMED_RECOVERED.value in n1_statuses,
        (
            f"N1 明细请求次数={n1_detail_calls}（首次阻塞、恢复补项）；"
            f"最终明细行数={len(n1_record.rows) if n1_record else 0}；"
            f"N1 确认状态={n1_statuses}"
        ),
    )

    n0_record_writes = archive.record_write_count("N0")
    n0_records = sum(1 for event_id in archive.records if event_id == "N0")
    _check(
        checks,
        "n0_stored_exactly_once_despite_replay",
        n0_record_writes == 1
        and n0_records == 1
        and n0_statuses
        == [
            ConfirmationStatus.STORED.value,
            ConfirmationStatus.DUPLICATE_REPLAY.value,
        ],
        (
            f"N0 记录写入次数={n0_record_writes}，归档记录数={n0_records}；"
            f"确认序列={n0_statuses}（首次落库 + 重放去重，旧代码重复落库已修复）"
        ),
    )

    sweep_peak = ReceiptLedger.peak_from_intervals(ledger.intervals)
    peak_ok = (
        sweep_peak == MAX_PENDING_EVENTS
        and ledger.observed_peak == MAX_PENDING_EVENTS
        and sweep_peak <= MAX_PENDING_EVENTS
    )
    _check(
        checks,
        "real_inflight_peak_is_two_within_cap",
        peak_ok,
        (
            f"回执区间扫算峰值={sweep_peak}，实时高水位={ledger.observed_peak}，"
            f"全局上限={MAX_PENDING_EVENTS}"
        ),
    )

    n1_first = next(
        interval
        for interval in ledger.intervals
        if interval["event_id"] == "N1" and interval["episode"] == 1
    )
    south_overlap = [
        interval["event_id"]
        for interval in ledger.intervals
        if interval["subscription_id"] == SOUTH
        and interval["start_seq"] < n1_first["end_seq"]
        and interval["end_seq"] > n1_first["start_seq"]
    ]
    s1_confirmed_before_drop = any(
        c.event_id == "S1" and c.status == ConfirmationStatus.STORED.value
        for c in confirmations
    )
    s2_confirmed_before_drop = any(
        c.event_id == "S2" and c.status == ConfirmationStatus.STORED.value
        for c in confirmations
    )
    _check(
        checks,
        "south_items_confirm_independently_while_north_holds_slot",
        bool(south_overlap) and s1_confirmed_before_drop and s2_confirmed_before_drop,
        (
            f"N1#1 在途期间与南区区间重叠的事件={south_overlap}；"
            f"S1/S2 均在北区断连前完成确认={s1_confirmed_before_drop}/"
            f"{s2_confirmed_before_drop}，未等待 N1"
        ),
    )

    cancel_north_loss = next(
        receipt
        for receipt in receipts
        if receipt.kind == ReceiptKind.CANCELLATION.value
        and receipt.subscription_id == NORTH
        and receipt.reason == "connection_lost"
    )
    south_cancellations_before = [
        receipt
        for receipt in receipts
        if receipt.kind == ReceiptKind.CANCELLATION.value
        and receipt.subscription_id == SOUTH
        and receipt.seq < cancel_north_loss.seq
    ]
    south_shutdown = any(
        receipt.kind == ReceiptKind.CANCELLATION.value
        and receipt.subscription_id == SOUTH
        and receipt.reason == "shutdown"
        for receipt in receipts
    )
    _check(
        checks,
        "cancellation_receipt_scoped_to_affected_subscription",
        cancel_north_loss.affected == ["N1"]
        and not south_cancellations_before
        and south_shutdown,
        (
            f"断连取消回执 seq={cancel_north_loss.seq} "
            f"subscription={cancel_north_loss.subscription_id} "
            f"reason={cancel_north_loss.reason} affected={cancel_north_loss.affected}；"
            f"同一时刻无南区取消回执；收尾时南区独立取消回执存在={south_shutdown}"
        ),
    )

    s2_detail_calls = gateway.detail_requests.count("S2")
    s2_reread = any(item["event_id"] == "S2" for item in coordinator.reread_results)
    s2_stored_count = s2_statuses.count(ConfirmationStatus.STORED.value)
    _check(
        checks,
        "confirmed_s2_reread_without_rerun_on_north_reopen",
        s2_reread and s2_detail_calls == 1 and s2_stored_count == 1,
        (
            f"S2 重读回执={s2_reread}；S2 明细请求次数={s2_detail_calls}；"
            f"S2 首次确认次数={s2_stored_count}；确认序列={s2_statuses}"
        ),
    )

    complete_episodes = all(
        any(
            receipt.kind == ReceiptKind.END.value
            and receipt.event_id == interval["event_id"]
            and receipt.episode == interval["episode"]
            for receipt in receipts
        )
        for interval in ledger.intervals
    )
    start_count = sum(1 for r in receipts if r.kind == ReceiptKind.START.value)
    end_count = sum(1 for r in receipts if r.kind == ReceiptKind.END.value)
    _check(
        checks,
        "every_pending_episode_has_start_and_end_receipt",
        complete_episodes and start_count == end_count and start_count >= 5,
        f"start 回执={start_count}，end 回执={end_count}，"
        f"区间数={len(ledger.intervals)}（N0#1、N1#1/#2、S1#1、S2#1）",
    )

    if load_check is not None:
        _check(
            checks,
            "load_does_not_hide_blocking_with_unbounded_inflight",
            bool(load_check.get("passed")),
            (
                f"负载事件={load_check['total_events']}，"
                f"完成={load_check['completed_confirmations']}，"
                f"真实峰值={load_check['peak_in_flight']}，"
                f"闸门活跃高水位={load_check['gate_active_high_water']}，"
                f"排队高水位={load_check['queue_waiting_high_water']}，"
                f"上限={load_check['limit']}"
            ),
        )
    return checks


async def run_scripted_scenario(
    *,
    output_path: str | Path | None = DEFAULT_REPORT_PATH,
    run_load_check: bool = True,
) -> dict[str, Any]:
    """Execute the full incident choreography and return the report."""
    archive, gateway, _headers = _build_scripted_world()
    coordinator = PatrolCoordinator(archive, gateway, max_pending=MAX_PENDING_EVENTS)

    # Phase 1: north healthy — N0 confirmed, N1 header known and details stuck.
    north_channel = gateway.open_channel(NORTH, ["N0", "N1"])
    north_task = coordinator.start_subscription(NORTH, north_channel)
    await wait_until(
        lambda: (
            any(
                item.event_id == "N0" and item.status == ConfirmationStatus.STORED.value
                for item in coordinator.confirmations
            )
            and coordinator.ledger.is_open("N1#1")
            and "N1" in gateway.pending_blocked_events()
        ),
        timeout=10.0,
        message="north initial phase did not reach N1 blocked state",
    )

    # Phase 2: south runs independently while N1 occupies one slot.
    south_channel = gateway.open_channel(SOUTH, ["S1", "S2"])
    south_task = coordinator.start_subscription(SOUTH, south_channel)
    await wait_until(
        lambda: all(
            any(
                item.event_id == event_id
                and item.status == ConfirmationStatus.STORED.value
                for item in coordinator.confirmations
            )
            for event_id in ("S1", "S2")
        ),
        timeout=10.0,
        message="south S1/S2 were not confirmed",
    )
    await asyncio.sleep(0)
    assert not south_task.done(), "south subscription must survive north block"
    assert coordinator.ledger.is_open("N1#1"), "N1 must still be unfinished"
    assert coordinator.ledger.observed_peak == MAX_PENDING_EVENTS

    # Phase 3: north connection drops — scoped cancellation receipt only.
    gateway.drop_connection(NORTH)
    await asyncio.wait_for(north_task, timeout=5.0)
    await wait_until(
        lambda: any(
            receipt.kind == ReceiptKind.CANCELLATION.value
            and receipt.subscription_id == NORTH
            and receipt.reason == "connection_lost"
            for receipt in coordinator.ledger.receipts
        ),
        timeout=5.0,
        message="north connection_lost cancellation receipt missing",
    )
    assert not south_task.done(), "north drop must not cancel south subscription"

    # Phase 4: north reopens; upstream replays N0 and unfinished N1.
    replay_channel = gateway.reopen(NORTH, ["N0", "N1"])
    north_recovery_task = coordinator.start_subscription(NORTH, replay_channel)
    await wait_until(
        lambda: (
            any(
                item.event_id == "N0"
                and item.status == ConfirmationStatus.DUPLICATE_REPLAY.value
                for item in coordinator.confirmations
            )
            and any(
                item.event_id == "N1"
                and item.status == ConfirmationStatus.CONFIRMED_RECOVERED.value
                for item in coordinator.confirmations
            )
        ),
        timeout=10.0,
        message="north recovery did not deduplicate N0 / recover N1 details",
    )
    await asyncio.sleep(0)
    assert north_recovery_task is not None

    # Phase 5: S2 already confirmed — direct reread, no rerun.
    await coordinator.reread_confirmed("S2")

    # Phase 6: teardown with per-subscription shutdown cancellation receipts.
    await coordinator.shutdown()

    load_check = await run_bounded_load_check() if run_load_check else None

    checks = _evaluate_requirements(coordinator, gateway, archive, load_check)
    report = build_report(
        scenario="GSB1109-PERSONAL-63317/north-south-graphql-inspection",
        coordinator=coordinator,
        gateway=gateway,
        load_check=load_check,
        requirement_checks=checks,
    )
    if output_path is not None:
        write_report(output_path, report)
    return report
