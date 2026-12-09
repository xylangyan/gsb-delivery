"""Acceptance tests for GSB1109-PERSONAL-62400.

These tests encode every behaviour in the task statement:

* independent work-order settlement with per-item stage order and true sources;
* B (two receipts) is delivered while slow A (three stages, missing the third)
  is still open;
* cancelling A scopes the withdrawal to A: confirmed receipts stay durable,
  post-withdrawal old receipts get a separate ``late_after_withdrawal`` state,
  and another cabinet's order still completes;
* stable ids + idempotent replay / resend (confirmed stages are never re-run);
* each source/cabinet accepts tasks sequentially (max concurrency 1);
* the formal active window is capped at 128 and withdrawal frees the slot;
* source stalls / subscriber disconnects do not block other orders;
* history growth by 10x stays file-backed with flat quiescent Python heap;
* the ordinary pypeln ordered stream keeps input order.
"""

from __future__ import annotations

import gc
import json
import threading
import time
from pathlib import Path

import pytest

import pypeln as pl

from receiving_station import (
    MAX_ACTIVE_ORDERS,
    ActiveWindowFull,
    HistoryStore,
    PipelineRunner,
    Receipt,
    ReceiptDisposition,
    ReceivingStation,
    SourceCabinet,
    WorkOrder,
    process_orders_ordered,
    run_canonical_demo,
    run_growth_probe,
)
from receiving_station.domain import OrderStatus


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def station(tmp_path: Path) -> ReceivingStation:
    st = ReceivingStation(history_path=str(tmp_path / "station.db"))
    yield st
    st.close()


def make_order(order_id: str, stages: list[str], *, item_id: str | None = None,
               sources: dict[str, str] | None = None) -> WorkOrder:
    specs = []
    for i, stage_id in enumerate(stages):
        spec = {"stage_id": stage_id}
        if sources and stage_id in sources:
            spec["source_id"] = sources[stage_id]
        specs.append(spec)
    return WorkOrder.create(order_id, specs, item_id=item_id)


def receipt(order_id: str, stage_id: str, source_id: str, *, item_id: str | None = None,
            receipt_id: str | None = None, valid: bool = True) -> Receipt:
    item = item_id or order_id
    return Receipt.create(
        receipt_id=receipt_id or f"RC-{order_id}-{item}-{stage_id}",
        order_id=order_id,
        stage_id=stage_id,
        source_id=source_id,
        item_id=item,
        valid=valid,
    )


def settle_synchronously(st: ReceivingStation, order: WorkOrder, source_for) -> list:
    """Register an order and feed one valid receipt per declared stage in order."""
    st.register(order)
    results = []
    for item, stage in order.ordered_chain():
        source_id = stage.source_id or source_for(order.order_id, stage.stage_id)
        results.append(st.submit_receipt(
            receipt(order.order_id, stage.stage_id, source_id, item_id=item.item_id)
        ))
    return results


def wait_for(predicate, timeout: float = 5.0, interval: float = 0.01):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s (last={last!r})")


# ---------------------------------------------------------------------------
# 1. Domain / identity / coercion
# ---------------------------------------------------------------------------


def test_chinese_key_dict_inputs_and_stable_ids():
    order = WorkOrder.coerce({
        "工单": "A",
        "阶段": [
            {"阶段号": "1", "来源": "CAB-A1"},
            {"阶段号": "2", "来源柜": "CAB-A2"},
            {"阶段号": "3", "来源柜": "CAB-A3"},
        ],
    })
    assert order.order_id == "A"
    assert [s.stage_id for s in order.items[0].stages] == ["1", "2", "3"]
    # Default internal precedence is the declared chain.
    assert order.items[0].stages[1].depends_on == ("1",)
    assert order.items[0].stages[2].depends_on == ("2",)
    assert order.items[0].stages[2].source_id == "CAB-A3"

    r = Receipt.coerce({
        "回条号": "R-1", "工单": "A", "件号": "A", "阶段号": "3",
        "真实来源": "CAB-A3", "有效": "true",
    })
    assert (r.receipt_id, r.order_id, r.stage_id, r.source_id) == ("R-1", "A", "3", "CAB-A3")
    assert r.valid is True


def test_explicit_precedence_and_multi_item_delivery_order(station):
    order = WorkOrder.coerce({
        "order_id": "D",
        "items": [
            {"item_id": "D-件1", "stages": [
                {"stage_id": "a", "depends_on": []},
                {"stage_id": "b", "depends_on": ["a"]},
            ]},
            {"item_id": "D-件2", "stages": [
                {"stage_id": "a", "depends_on": []},
                {"stage_id": "b", "depends_on": ["a"]},
            ]},
        ],
    })
    st = station
    st.register(order)
    # Feed in a deliberately interleaved order; completion is set-based but the
    # delivery trace must preserve each item's declared stage order.
    st.submit_receipt(receipt("D", "b", "S2", item_id="D-件2"))
    assert st.get_order("D").status is OrderStatus.IN_PROGRESS
    st.submit_receipt(receipt("D", "a", "S1", item_id="D-件2"))
    st.submit_receipt(receipt("D", "b", "S2", item_id="D-件1"))
    result = st.submit_receipt(receipt("D", "a", "S1", item_id="D-件1"))
    assert result.delivery is not None
    trace = result.delivery.trace()
    assert [(row["item_id"], row["stage_id"]) for row in trace] == [
        ("D-件1", "a"), ("D-件1", "b"),
        ("D-件2", "a"), ("D-件2", "b"),
    ]
    assert {row["source_id"] for row in trace} == {"S1", "S2"}
    assert st.get_delivery("D")["delivery_id"] == "OUT-D"


# ---------------------------------------------------------------------------
# 2. The core A/B narrative (synchronous settlement)
# ---------------------------------------------------------------------------


def test_b_delivered_as_soon_as_two_receipts_arrive_while_a_waits_for_third(station):
    st = station
    order_a = make_order("A", ["1", "2", "3"], sources={"1": "CAB-A1", "2": "CAB-A2", "3": "CAB-SLOW"})
    order_b = make_order("B", ["1", "2"], sources={"1": "CAB-B", "2": "CAB-B"})
    st.register(order_a)
    st.register(order_b)

    # A: first two confirmed, slow third still missing.
    r_a1 = st.submit_receipt(receipt("A", "1", "CAB-A1"))
    r_a2 = st.submit_receipt(receipt("A", "2", "CAB-A2"))
    assert r_a1.disposition is ReceiptDisposition.APPLIED
    assert r_a2.disposition is ReceiptDisposition.APPLIED
    view_a = st.get_order("A")
    assert view_a.status is OrderStatus.IN_PROGRESS
    assert [s for _, s in view_a.missing_keys] == ["3"]
    assert st.get_delivery("A") is None

    # B: both valid receipts arrive -> must be delivered immediately.
    r_b1 = st.submit_receipt(receipt("B", "1", "CAB-B"))
    r_b2 = st.submit_receipt(receipt("B", "2", "CAB-B"))
    assert r_b1.disposition is ReceiptDisposition.APPLIED
    assert r_b2.disposition is ReceiptDisposition.APPLIED
    assert r_b2.delivery is not None and r_b2.delivery.order_id == "B"
    assert r_b2.delivery.stage_count == 2
    b_view = st.get_order("B")
    assert b_view.status is OrderStatus.DELIVERED
    assert st.active_order_ids() == ["A"]  # B left the active window

    # The B delivery keeps the true source of each stage (same cabinet twice).
    b_delivery = st.get_delivery("B")
    assert [row["source_id"] for row in b_delivery["trace"]] == ["CAB-B", "CAB-B"]
    assert [row["receipt_id"] for row in b_delivery["trace"]] == [
        "RC-B-B-1", "RC-B-B-2",
    ]


def test_cancel_a_separates_withdrawal_confirmed_and_late_receipt(station):
    st = station
    st.register(make_order("A", ["1", "2", "3"]))
    st.submit_receipt(receipt("A", "1", "CAB-A1"))
    st.submit_receipt(receipt("A", "2", "CAB-A2"))

    withdrawal = st.cancel_order("A", reason="slow source missing stage 3")
    assert withdrawal.changed and withdrawal.released_slot
    assert withdrawal.status is OrderStatus.WITHDRAWN
    assert [c.stage_id for c in withdrawal.confirmed_stages] == ["1", "2"]
    assert st.active_count == 0  # slot released immediately

    # The old third receipt only arrives after withdrawal.
    late = st.submit_receipt(receipt("A", "3", "CAB-SLOW"))
    assert late.disposition is ReceiptDisposition.LATE_AFTER_WITHDRAWAL
    assert late.order_status is OrderStatus.WITHDRAWN
    assert late.delivery is None

    # State separation in the durable ledger.
    a_view = st.get_order("A")
    assert a_view.status is OrderStatus.WITHDRAWN
    assert st.get_delivery("A") is None
    rows = st.history.receipts_for_order("A")
    by_stage = {r["stage_id"]: r for r in rows}
    assert by_stage["1"]["disposition"] == "applied"
    assert by_stage["2"]["disposition"] == "applied"
    assert by_stage["3"]["disposition"] == "late_after_withdrawal"
    assert len(st.history.confirmed_stages("A")) == 2
    assert st.history.counts()["receipts_late_after_withdrawal"] == 1
    kinds = {e["kind"] for e in st.history.events("A")}
    assert {"order_registered", "receipt_applied", "order_withdrawn",
            "receipt_late_after_withdrawal"} <= kinds

    # Replaying the same late receipt id is an idempotent duplicate.
    again = st.submit_receipt(receipt("A", "3", "CAB-SLOW"))
    assert again.disposition is ReceiptDisposition.DUPLICATE_RECEIPT
    assert st.history.counts()["receipts"] == 3
    assert st.history.counts()["receipts_late_after_withdrawal"] == 1

    # Cancelling twice is idempotent; cancelling an unknown order errors.
    second = st.cancel_order("A")
    assert second.changed is False and second.already_closed is True
    with pytest.raises(Exception):
        st.cancel_order("NOPE")


def test_duplicate_stage_with_new_receipt_id_does_not_reconfirm(station):
    st = station
    st.register(make_order("A", ["1", "2"]))
    first = st.submit_receipt(receipt("A", "1", "S1", receipt_id="R-1"))
    assert first.disposition is ReceiptDisposition.APPLIED
    # Same stage, different stable receipt identity while stage 2 is still open:
    # the stage is already confirmed and is not re-added.
    second = st.submit_receipt(receipt("A", "1", "S1", receipt_id="R-1b"))
    assert second.disposition is ReceiptDisposition.DUPLICATE_STAGE
    assert st.history.counts()["stage_confirmations"] == 1
    assert st.get_order("A").status is OrderStatus.IN_PROGRESS
    # Completing the remaining stage delivers exactly once.
    done = st.submit_receipt(receipt("A", "2", "S2", receipt_id="R-2"))
    assert done.delivery is not None
    assert st.history.counts()["deliveries"] == 1


def test_invalid_receipt_does_not_confirm_then_valid_one_delivers(station):
    st = station
    st.register(make_order("B", ["1", "2"]))
    bad = st.submit_receipt(receipt("B", "1", "S", valid=False, receipt_id="R-BAD"))
    assert bad.disposition is ReceiptDisposition.INVALID
    assert st.get_order("B").status is OrderStatus.REGISTERED
    good1 = st.submit_receipt(receipt("B", "1", "S", receipt_id="R-OK-1"))
    good2 = st.submit_receipt(receipt("B", "2", "S", receipt_id="R-OK-2"))
    assert good1.disposition is ReceiptDisposition.APPLIED
    assert good2.delivery is not None


# ---------------------------------------------------------------------------
# 3. Active window cap (128) and slot release
# ---------------------------------------------------------------------------


def test_active_window_hard_cap_128_and_withdrawal_frees_slot(station):
    st = station
    for i in range(MAX_ACTIVE_ORDERS):
        result = st.register(WorkOrder.create(f"WO-{i:04d}", ["s1", "s2"]))
        assert result.kind.value == "created"
    assert st.active_count == MAX_ACTIVE_ORDERS

    with pytest.raises(ActiveWindowFull) as excinfo:
        st.register(WorkOrder.create("WO-OVERFLOW", ["s1"]))
    assert excinfo.value.limit == MAX_ACTIVE_ORDERS
    assert excinfo.value.active_count == MAX_ACTIVE_ORDERS

    # Withdraw a CONFIRMED order (its first stage is in; the second is still
    # missing) so it stays active until the explicit withdrawal. The slot frees
    # immediately even though a late receipt for the missing stage may arrive.
    st.submit_receipt(receipt("WO-0000", "s1", "SRC"))
    assert st.get_order("WO-0000").status is OrderStatus.IN_PROGRESS
    withdrawal = st.cancel_order("WO-0000")
    assert withdrawal.changed and withdrawal.released_slot
    assert st.active_count == MAX_ACTIVE_ORDERS - 1
    replacement = st.register(WorkOrder.create("WO-0000-REPL", ["s1"]))
    assert replacement.kind.value == "created"
    assert st.active_count == MAX_ACTIVE_ORDERS

    late = st.submit_receipt(receipt("WO-0000", "s2", "SRC", receipt_id="LATE-WO0"))
    assert late.disposition is ReceiptDisposition.LATE_AFTER_WITHDRAWAL
    assert st.active_count == MAX_ACTIVE_ORDERS  # late receipt does not reoccupy
    assert st.get_order("WO-0000").status is OrderStatus.WITHDRAWN


def test_small_configurable_cap(station):
    st2 = ReceivingStation(max_active_orders=2, history=station.history)
    st2.register(WorkOrder.create("X1", ["a"]))
    st2.register(WorkOrder.create("X2", ["a"]))
    with pytest.raises(ActiveWindowFull):
        st2.register(WorkOrder.create("X3", ["a"]))
    st2.cancel_order("X1")
    st2.register(WorkOrder.create("X3", ["a"]))
    assert st2.active_count == 2


# ---------------------------------------------------------------------------
# 4. pypeln runner: serialization, isolation, resend idempotency
# ---------------------------------------------------------------------------


class ConcurrencyProbe(SourceCabinet):
    """Cabinet whose handler measures actual handler-level overlap."""

    def __init__(self, source_id: str, delay: float = 0.01):
        super().__init__(source_id, handler=self._handle, delay=0.0)
        self.delay = delay
        self._active = 0
        self.handler_max_concurrency = 0
        self._hlock = threading.Lock()
        self.started = threading.Event()

    def _handle(self, task):
        with self._hlock:
            self._active += 1
            self.handler_max_concurrency = max(self.handler_max_concurrency, self._active)
            if task.stage_id == "gate":
                self.started.set()
        time.sleep(self.delay)
        with self._hlock:
            self._active -= 1
        return None


def test_each_source_serializes_tasks_even_under_pypeln_workers(station):
    shared = ConcurrencyProbe("SHARED", delay=0.01)
    sources = [shared, SourceCabinet("FAST", lambda task: None, delay=0.002)]
    runner = PipelineRunner(station, sources, workers=12)
    orders = [make_order(f"O{i}", ["1", "2"], sources={"1": "SHARED", "2": "SHARED"})
              for i in range(6)]
    runner.add_orders(orders)
    runner.start()
    try:
        runner.wait_drained(timeout=15)
    finally:
        runner.close()

    assert runner.pipeline_error is None
    assert len(runner.results) == 12
    assert shared.run_count == 12
    assert shared.max_concurrency == 1          # cabinet lock serialization
    assert shared.handler_max_concurrency == 1  # handler bodies never overlap
    # Every order delivered with the true shared source on both stages.
    for i in range(6):
        delivery = station.get_delivery(f"O{i}")
        assert delivery is not None
        assert all(row["source_id"] == "SHARED" for row in delivery["trace"])


def test_slow_source_stall_does_not_block_other_order(station):
    slow_gate = threading.Event()
    slow_started = threading.Event()

    def slow_handler(task):
        slow_started.set()
        slow_gate.wait(timeout=10)
        return None

    slow = SourceCabinet("SLOW-A2", slow_handler)
    fast = SourceCabinet("FAST-B", lambda task: None, delay=0.002)
    runner = PipelineRunner(station, [slow, fast], workers=8)
    order_a = make_order("A", ["1", "2"], sources={"1": "FAST-B", "2": "SLOW-A2"})
    order_b = make_order("B", ["1"], sources={"1": "FAST-B"})
    runner.add_orders([order_a, order_b])
    runner.start()
    try:
        # B settles from real confirmations while A's slow stage is stalled.
        assert runner.wait_delivery("B", timeout=5) is not None
        assert wait_for(slow_started.is_set, timeout=5)
        view_a = station.get_order("A")
        assert len(view_a.confirmed) == 1
        assert station.get_delivery("A") is None

        slow_gate.set()
        assert runner.wait_delivery("A", timeout=5) is not None
        runner.wait_drained(timeout=5)
    finally:
        slow_gate.set()  # never leave a handler blocked
        runner.close()

    assert runner.pipeline_error is None
    a_delivery = station.get_delivery("A")
    assert [row["source_id"] for row in a_delivery["trace"]] == ["FAST-B", "SLOW-A2"]


def test_cancel_scopes_to_order_and_other_cabinet_continues(station):
    c_gate = threading.Event()
    c_started = threading.Event()
    a3_gate = threading.Event()
    a3_started = threading.Event()

    def c_handler(task):
        c_started.set()
        c_gate.wait(timeout=10)
        return None

    def a3_handler(task):
        a3_started.set()
        a3_gate.wait(timeout=10)
        return None

    sources = [
        SourceCabinet("CAB-A1", lambda t: None, delay=0.002),
        SourceCabinet("CAB-A2", lambda t: None, delay=0.002),
        SourceCabinet("CAB-A3", a3_handler),
        SourceCabinet("CAB-C", c_handler),
    ]
    runner = PipelineRunner(station, sources, workers=8)
    runner.add_orders([
        make_order("A", ["1", "2", "3"],
                   sources={"1": "CAB-A1", "2": "CAB-A2", "3": "CAB-A3"}),
        make_order("C", ["1"], sources={"1": "CAB-C"}),
    ])
    runner.start()
    try:
        wait_for(a3_started.is_set, timeout=5)
        wait_for(c_started.is_set, timeout=5)
        wait_for(lambda: len(station.get_order("A").confirmed) == 2, timeout=5)

        station.cancel_order("A", reason="withdraw A")
        assert station.active_order_ids() == ["C"]

        # The other cabinet's item completes after the cancellation.
        c_gate.set()
        assert runner.wait_delivery("C", timeout=5) is not None
        assert station.active_order_ids() == []

        # A's old third receipt lands late and stays separated.
        a3_gate.set()
        late = runner.wait_late("A", timeout=5)
        assert late.disposition is ReceiptDisposition.LATE_AFTER_WITHDRAWAL
        runner.wait_drained(timeout=5)
    finally:
        c_gate.set()
        a3_gate.set()
        runner.close()

    assert runner.pipeline_error is None
    assert station.get_order("A").status is OrderStatus.WITHDRAWN
    assert station.get_delivery("A") is None
    assert station.get_delivery("C") is not None
    assert station.history.counts()["receipts_late_after_withdrawal"] == 1


def test_resend_same_order_does_not_reexecute_confirmed_stages(tmp_path):
    db = str(tmp_path / "resend.db")
    store = HistoryStore(db)
    st = ReceivingStation(history=store)
    runs: list[str] = []

    def counting_handler(task):
        runs.append(f"{task.order_id}:{task.stage_id}:{task.source_id}")
        return None

    sources = [SourceCabinet("CAB-X", counting_handler)]
    order = make_order("A", ["1", "2"], sources={"1": "CAB-X", "2": "CAB-X"})

    runner1 = PipelineRunner(st, sources, workers=4)
    runner1.add_order(order)
    runner1.start()
    runner1.wait_drained(timeout=10)
    runner1.close()
    assert st.get_delivery("A") is not None
    first_runs = list(runs)
    assert sorted(first_runs) == ["A:1:CAB-X", "A:2:CAB-X"]

    # Re-send the identical work order through a fresh runner: registration is
    # a replay and every confirmed stage is skipped before touching a cabinet.
    runner2 = PipelineRunner(st, sources, workers=4)
    kind = runner2.add_order(WorkOrder.coerce(order.to_dict()))
    assert kind.order_id == "A"
    assert runner2.task_count == 0
    runner2.start()
    runner2.wait_drained(timeout=5)
    runner2.close()

    assert runs == first_runs  # no re-execution
    assert store.counts()["stage_confirmations"] == 2
    st.close()


# ---------------------------------------------------------------------------
# 5. User disconnect / subscriber isolation
# ---------------------------------------------------------------------------


def test_subscriber_disconnect_does_not_block_settlement(station):
    q = station.subscribe()
    try:
        station.register(make_order("B", ["1", "2"]))
        station.submit_receipt(receipt("B", "1", "S"))
        station.submit_receipt(receipt("B", "2", "S"))

        delivery_event = None
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                message = q.get(timeout=0.1)
            except Exception:
                continue
            if message["kind"] == "delivery" and message["payload"].order_id == "B":
                delivery_event = message
                break
        assert delivery_event is not None
    finally:
        station.unsubscribe(q)

    # After the subscriber disconnects, another order still settles from real
    # confirmations through the durable ledger.
    station.register(make_order("C", ["1"]))
    result = station.submit_receipt(receipt("C", "1", "CAB-C"))
    assert result.delivery is not None
    assert station.get_delivery("C") is not None


def test_bounded_slow_subscriber_does_not_block_station(station):
    q = station.subscribe(maxsize=1)
    # Fill the bounded queue and never drain it.
    station.register(make_order("D", ["1", "2", "3"]))
    for stage in ["1", "2", "3"]:
        station.submit_receipt(receipt("D", stage, "S"))
    assert station.get_delivery("D") is not None  # settlement unaffected
    station.unsubscribe(q)


# ---------------------------------------------------------------------------
# 6. Persistence / recovery
# ---------------------------------------------------------------------------


def test_history_persistence_and_recovery_reopen(tmp_path):
    db = str(tmp_path / "persist.db")
    store1 = HistoryStore(db)
    st1 = ReceivingStation(history=store1)
    st1.register(make_order("A", ["1", "2", "3"]))
    st1.submit_receipt(receipt("A", "1", "S1"))
    st1.submit_receipt(receipt("A", "2", "S2"))
    st1.close()  # station does not own the externally passed store
    store1.close()

    store2 = HistoryStore(db)
    st2 = ReceivingStation(history=store2)
    try:
        view = st2.get_order("A")
        assert view is not None and view.status is OrderStatus.IN_PROGRESS
        assert [c.stage_id for c in view.confirmed.values()] == ["1", "2"]
        result = st2.submit_receipt(receipt("A", "3", "S3"))
        assert result.delivery is not None
        assert [r["source_id"] for r in result.delivery.trace()] == ["S1", "S2", "S3"]

        # Re-sending a delivered order after reopen is a closed replay.
        reg = st2.register(make_order("A", ["1", "2", "3"]))
        assert reg.kind.value == "replay_closed"
        assert st2.active_count == 0
    finally:
        st2.close()
        store2.close()


# ---------------------------------------------------------------------------
# 7. Ordered ordinary pypeln stream semantics
# ---------------------------------------------------------------------------


def test_ordinary_ordered_stream_preserves_input_order(station):
    orders = [make_order(f"O{i:02d}", ["1", "2", "3"]) for i in range(20)]
    sources = [SourceCabinet("S", lambda task: time.sleep(0.002) or None)]
    views = process_orders_ordered(orders, station, sources, workers=4, ordered=True)
    assert [v.order_id for v in views] == [f"O{i:02d}" for i in range(20)]
    assert all(v.status is OrderStatus.DELIVERED for v in views)
    assert station.history.counts()["deliveries"] == 20

    # Running the same ordinary stream again does not re-run confirmed stages.
    run_count_before = sources[0].run_count
    views2 = process_orders_ordered(orders, station, sources, workers=4, ordered=True)
    assert [v.order_id for v in views2] == [f"O{i:02d}" for i in range(20)]
    assert sources[0].run_count == run_count_before


def test_pypeln_ordered_stage_still_sorts_index_through_mixed_latency():
    def f(x):
        time.sleep((4 - x) * 0.002)  # reverse latency, non-negative
        return x * 2

    stage = pl.thread.map(f, range(5), workers=5)
    ordered = pl.thread.ordered(stage)
    assert list(ordered) == [0, 2, 4, 6, 8]


def test_constructor_hooks_fire_and_spec_conflict_raises(tmp_path):
    events = []
    st = ReceivingStation(
        history_path=str(tmp_path / "hooks.db"),
        on_register=lambda r: events.append(("register", r.order.order_id, r.kind.value)),
        on_delivery=lambda d: events.append(("delivery", d.order_id)),
        on_late=lambda r: events.append(("late", r.receipt.order_id)),
        on_withdraw=lambda w: events.append(("withdraw", w.order_id)),
    )
    try:
        st.register(make_order("A", ["1", "2", "3"]))
        st.submit_receipt(receipt("A", "1", "S1"))
        st.submit_receipt(receipt("A", "2", "S2"))
        st.cancel_order("A")
        st.submit_receipt(receipt("A", "3", "S3"))
        assert ("register", "A", "created") in events
        assert ("withdraw", "A") in events
        assert ("late", "A") in events

        st.register(make_order("B", ["1"]))
        st.submit_receipt(receipt("B", "1", "S"))
        assert ("delivery", "B") in events

        # Same stable id reused with a different stage specification while the
        # order is active is a hard conflict (closed orders are immutable replay).
        st.register(make_order("C", ["1"]))
        with pytest.raises(Exception):
            st.register(make_order("C", ["1", "2"]))
    finally:
        st.close()


# ---------------------------------------------------------------------------
# 8. Canonical scenario + growth probe (the benchmark's headline cases)
# ---------------------------------------------------------------------------


def test_canonical_demo_report_and_artifacts(tmp_path):
    out = tmp_path / "canonical"
    report = run_canonical_demo(str(out), timeout=20)
    assert report["success"] is True, report["violations"]
    assert report["violations"] == []
    assert (out / "report.json").exists()
    assert (out / "report.md").exists()
    assert (out / "station-history.db").exists()

    evidence = report["requirements_evidence"]
    assert all(evidence.values()), evidence
    assert report["active_window"]["before_cancel"] == ["A", "C"]
    assert report["active_window"]["after_cancel"] == ["C"]
    assert report["history_counts"]["receipts_late_after_withdrawal"] == 1
    assert report["runner"]["tasks"] == 6
    assert report["runner"]["results"] == 6
    assert report["runner"]["pipeline_error"] is None

    # The report JSON is independently parseable and keeps the A/B/C facts.
    saved = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert saved["orders"]["B"]["status"] == "delivered"
    assert saved["orders"]["A"]["status"] == "withdrawn"
    assert saved["orders"]["C"]["status"] == "delivered"


def test_history_growth_tenfold_keeps_heap_flat_and_window_bounded(tmp_path):
    evidence = run_growth_probe(
        base_orders=8, factor=10, stages_per_order=2, out_dir=str(tmp_path / "growth")
    )
    cap = evidence["active_window_cap"]
    assert cap["active_after_fill"] == 128
    assert cap["rejected_129th"] is True
    assert cap["active_after_withdraw"] == 127
    assert cap["active_after_replacement"] == 128
    assert evidence["active_window_during_archive"]["within_cap"] is True
    assert evidence["active_window_during_archive"]["live_count"] == 0

    # 8 base + 8*(10-1) growth = 80 archived orders on top of the 129 cap
    # fixtures; every archived order is settled and evicted.
    counts = evidence["history_counts_grown"]
    assert counts["orders"] == 129 + 80
    assert counts["orders_active"] == 0
    assert counts["receipts_late_after_withdrawal"] >= 7
    assert (tmp_path / "growth" / "growth-evidence.json").exists()

    # Quiescent Python heap must not scale 1:1 with the 10x history growth.
    ratio = evidence["traced_current_growth_ratio"]
    assert ratio < 5.0, ratio
    gc.collect()
