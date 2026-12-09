"""大批补账的增量性能与内存上限。

场景：多门店 × 费用类的已签大批原票先整批入账，随后交错提交少量更正。
要求更正完成耗时 p95 低于每次重办整批的 40%，进程新增峰值内存 < 128 MiB。
"""

from __future__ import annotations

import statistics
import time
import tracemalloc
from decimal import Decimal as D

from settlement import LedgerService
from settlement.ionio import load_one
from tests.settlement_factories import line_text, request_text, voucher_text

STORES = [f"S{i:02d}" for i in range(20)]
CATEGORIES = [f"C{j:02d}" for j in range(10)]
BATCH_LINES = 2000
CORRECTIONS = 40
CORRECTION_SIZE = 5
MEMORY_LIMIT_MIB = 128


def _account(line_no: int) -> tuple[str, str]:
    return STORES[line_no % len(STORES)], CATEGORIES[(line_no // len(STORES)) % len(CATEGORIES)]


def _build_batch_service(tmp_path) -> LedgerService:
    service = LedgerService(tmp_path)
    rows = []
    for line_no in range(BATCH_LINES):
        store, category = _account(line_no)
        rows.append({
            "line_id": f"B{line_no:05d}",
            "store": store,
            "category": category,
            "approved": None,
            "actual": "1.00",
        })
    service.ingest_voucher(voucher_text("VBIG", rows))
    opening = {
        (store, category): D("1000.00")
        for store in STORES for category in CATEGORIES
    }
    service.set_opening_balances("2026-11", opening)

    required = [
        line_text(f"B{line_no:05d}", *_account(line_no), "1.00", voucher_id="VBIG")
        for line_no in range(BATCH_LINES)
    ]
    full_request = request_text("RBIG", required)
    service.submit_backfill(full_request)
    return service


def test_correction_p95_under_forty_percent_of_full_reprocess(tmp_path):
    service = _build_batch_service(tmp_path)
    full_request = request_text("RBIG", [
        line_text(f"B{line_no:05d}", *_account(line_no), "1.00", voucher_id="VBIG")
        for line_no in range(BATCH_LINES)
    ])

    # 基线：在一个全新服务上重办整批的耗时。
    baseline_service = LedgerService(tmp_path / "baseline")
    baseline_service.ingest_voucher(service.get_voucher_payload("VBIG"))
    baseline_service.set_opening_balances(
        "2026-11",
        {(store, category): D("1000.00") for store in STORES for category in CATEGORIES},
    )
    start = time.perf_counter()
    baseline_service.submit_backfill(full_request)
    full_elapsed = time.perf_counter() - start

    durations: list[float] = []
    for correction_no in range(CORRECTIONS):
        base_id = correction_no * CORRECTION_SIZE
        lines = []
        for offset in range(CORRECTION_SIZE):
            line_no = (base_id + offset) % BATCH_LINES
            store, category = _account(line_no)
            corrects = f"B{line_no:05d}" if offset == 0 else None
            lines.append(line_text(
                f"K{correction_no:03d}-{offset}",
                store, category, "0.10",
                voucher_id="VBIG",
                fee="0.20",
                corrects=corrects,
            ))
        text = request_text(f"RK{correction_no:03d}", lines)
        start = time.perf_counter()
        result = service.submit_backfill(text)
        durations.append(time.perf_counter() - start)
        assert result["status"] == "PLAN_OK"

    p95 = statistics.quantiles(durations, n=20, method="inclusive")[18]
    assert service.version == BATCH_LINES + CORRECTIONS * CORRECTION_SIZE
    assert p95 < 0.4 * full_elapsed, (
        f"更正 p95={p95:.4f}s 超过整批重办 {full_elapsed:.4f}s 的四成"
    )


def test_incremental_peak_memory_under_128_mib(tmp_path):
    tracemalloc.start()
    try:
        service = _build_batch_service(tmp_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < MEMORY_LIMIT_MIB * 1024 * 1024
    assert len(service.history()) == BATCH_LINES


def test_wal_replay_is_streaming_and_keeps_offsets(tmp_path):
    service = _build_batch_service(tmp_path)
    service.store.close()

    from settlement.store import EventStore

    store = EventStore(tmp_path)
    frame_offsets = []
    event_count = 0
    for offset, value in store.iter_frames():
        frame_offsets.append(offset)
        event_count += len(value) if isinstance(value, list) else 1

    # 大批过账以组提交帧落盘，帧数远小于事件数，但每个事件都能重放。
    assert event_count > BATCH_LINES
    assert frame_offsets[0] == 0
    assert frame_offsets == sorted(frame_offsets)
    assert len(frame_offsets) == len(set(frame_offsets))
    replayed = list(store.replay())
    assert len(replayed) == event_count


def test_big_batch_result_remains_queryable_after_restart(tmp_path):
    service = _build_batch_service(tmp_path)
    service.create_snapshot()
    restarted = LedgerService(tmp_path)

    assert len(restarted.history()) == BATCH_LINES
    store, category = _account(7)
    lines_per_account = BATCH_LINES // (len(STORES) * len(CATEGORIES))
    expected = D("1000.00") - D(str(lines_per_account))
    assert restarted.get_balance(store, category) == expected
    assert restarted.get_request("RBIG").status.value == "PLAN_OK"
