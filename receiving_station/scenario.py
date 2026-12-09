"""Canonical end-to-end scenario from the task statement.

The scenario reproduces every narrative fact with deterministic synchronization
(no long blind sleeps):

* order ``A`` is approved for three stages; its third stage runs on the slow
  cabinet ``CAB-A3`` whose handler blocks on ``a3_gate`` until the choreography
  releases it -- A stays short of the third receipt;
* order ``B`` needs two stages on ``CAB-B``; both valid receipts arrive and B is
  delivered while A is still missing stage 3 (the failure the naive coupled
  implementation gets wrong);
* order ``C`` belongs to another cabinet (``CAB-C``) whose stage blocks on
  ``c_gate``; cancelling A must not stop C -- after the withdrawal, releasing
  ``c_gate`` still yields C's delivery;
* releasing ``a3_gate`` after the cancellation produces A's old third receipt,
  which the station records as ``late_after_withdrawal`` without reactivating A.

``run_canonical_demo`` prepares the topological DAG and runs it through the
real pypeln :class:`~receiving_station.runner.PipelineRunner`, writes
``report.json`` / ``report.md`` plus the SQLite history into ``out_dir`` and
returns the report.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import threading
import time
import typing as tp

from .domain import (
    MAX_ACTIVE_ORDERS,
    OrderStatus,
    ReceiptDisposition,
    WorkOrder,
)
from .history import HistoryStore
from .runner import PipelineRunner, wait_until
from .sources import SourceCabinet
from .station import ReceivingStation

DEFAULT_REPORT_DIR = "receiving_station_report"


@dataclasses.dataclass
class CanonicalScenario:
    station: ReceivingStation
    runner: PipelineRunner
    store: HistoryStore
    sources: dict[str, SourceCabinet]
    gates: dict[str, threading.Event]
    started: dict[str, threading.Event]
    out_dir: pathlib.Path
    orders: dict[str, WorkOrder] = dataclasses.field(default_factory=dict)

    def release(self, gate: str) -> None:
        self.gates[gate].set()

    def close(self) -> None:
        try:
            self.runner.close(timeout=10)
        finally:
            self.station.close()


def _build_orders() -> dict[str, WorkOrder]:
    order_a = WorkOrder.create(
        "A",
        [
            {"stage_id": "1", "name": "初检", "source_id": "CAB-A1"},
            {"stage_id": "2", "name": "复检", "source_id": "CAB-A2"},
            {"stage_id": "3", "name": "慢来源第三道检验", "source_id": "CAB-A3"},
        ],
        title="A 工单：获准三道",
        metadata={"narrative": "A 获准三道，慢来源还缺第三道"},
    )
    order_b = WorkOrder.create(
        "B",
        [
            {"stage_id": "1", "name": "第一道检验", "source_id": "CAB-B"},
            {"stage_id": "2", "name": "第二道检验", "source_id": "CAB-B"},
        ],
        title="B 工单：只需两道",
        metadata={"narrative": "B 只需两道，两张有效回条都到了"},
    )
    order_c = WorkOrder.create(
        "C",
        [
            {"stage_id": "1", "name": "另一柜检验", "source_id": "CAB-C"},
        ],
        title="C 工单：另一个柜本来能办的件",
        metadata={"narrative": "取消 A 时，另一个柜本来能办的件也停了（错误实现）"},
    )
    return {"A": order_a, "B": order_b, "C": order_c}


def build_canonical_scenario(
    out_dir: tp.Union[str, pathlib.Path, None] = None,
    *,
    history_path: tp.Optional[str] = None,
    max_active_orders: int = MAX_ACTIVE_ORDERS,
    start: bool = False,
) -> CanonicalScenario:
    out = pathlib.Path(out_dir or DEFAULT_REPORT_DIR)
    out.mkdir(parents=True, exist_ok=True)
    db_path = history_path or str(out / "station-history.db")
    if history_path is None:
        # The canonical demo is a self-contained deterministic run; reset the
        # artifact ledger so re-running ``solve.py`` in the same directory starts
        # from the A/B/C fixture rather than replaying a previous run.
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(db_path + suffix)
            except OSError:
                pass
    store = HistoryStore(db_path)
    station = ReceivingStation(history=store, max_active_orders=max_active_orders)

    gates = {name: threading.Event() for name in ("a3_gate", "c_gate")}
    started = {name: threading.Event() for name in ("a3_started", "c_started")}

    def a3_handler(task) -> None:
        started["a3_started"].set()
        gates["a3_gate"].wait(timeout=20.0)
        return None  # cabinet normalizes to the stable RC-A-A-3 receipt

    def c_handler(task) -> None:
        started["c_started"].set()
        gates["c_gate"].wait(timeout=20.0)
        return None

    sources = {
        "CAB-A1": SourceCabinet("CAB-A1", lambda task: None, delay=0.005, name="A-第一道柜"),
        "CAB-A2": SourceCabinet("CAB-A2", lambda task: None, delay=0.005, name="A-第二道柜"),
        "CAB-A3": SourceCabinet("CAB-A3", a3_handler, name="慢来源柜（A 第三道）"),
        "CAB-B": SourceCabinet("CAB-B", lambda task: None, delay=0.005, name="B 柜（顺序接两道）"),
        "CAB-C": SourceCabinet("CAB-C", c_handler, name="另一个柜"),
    }

    runner = PipelineRunner(station, sources.values(), name="canonical-receiving")
    orders = _build_orders()
    runner.add_orders(list(orders.values()), register=True)

    scenario = CanonicalScenario(
        station=station,
        runner=runner,
        store=store,
        sources=sources,
        gates=gates,
        started=started,
        out_dir=out,
        orders=orders,
    )
    if start:
        runner.start()
    return scenario


def _order_fact(scenario: CanonicalScenario, order_id: str) -> dict[str, tp.Any]:
    station = scenario.station
    view = station.get_order(order_id)
    delivery = station.get_delivery(order_id)
    receipts = scenario.store.receipts_for_order(order_id)
    return {
        "order_id": order_id,
        "status": view.status.value if view else None,
        "confirmed": [c.to_dict() for c in (view.confirmed.values() if view else [])],
        "missing": [{"item_id": i, "stage_id": s} for i, s in (view.missing_keys if view else [])],
        "delivery": delivery,
        "receipts": receipts,
    }


def run_canonical_demo(
    out_dir: tp.Union[str, pathlib.Path, None] = None,
    *,
    timeout: float = 15.0,
    write_files: bool = True,
) -> dict[str, tp.Any]:
    """Execute the full A/B/C choreography and return the evidence report."""
    scenario = build_canonical_scenario(out_dir)
    station = scenario.station
    runner = scenario.runner
    markers: dict[str, float] = {}
    violations: list[str] = []
    active_before_cancel: list[str] = []
    active_after_cancel: list[str] = []

    runner.start()
    try:
        # --- B must settle from its two valid receipts while A is incomplete.
        b_delivery = runner.wait_delivery("B", timeout=timeout)
        markers["b_delivered_monotonic"] = time.monotonic()

        # A's first two stages confirmed and the slow third task has started.
        def a_two_confirmed() -> bool:
            view = station.get_order("A")
            return view is not None and len(view.confirmed) == 2

        wait_until(a_two_confirmed, timeout=timeout)
        wait_until(scenario.started["a3_started"].is_set, timeout=timeout)
        wait_until(scenario.started["c_started"].is_set, timeout=timeout)
        markers["gated_tasks_started_monotonic"] = time.monotonic()

        a_before = _order_fact(scenario, "A")
        c_before = _order_fact(scenario, "C")
        active_before_cancel = station.active_order_ids()
        if a_before["status"] != OrderStatus.IN_PROGRESS.value or [m["stage_id"] for m in a_before["missing"]] != ["3"]:
            violations.append(
                f"A should be in_progress missing stage 3, got {a_before['status']} missing={a_before['missing']}"
            )
        if b_delivery is None or b_delivery["order_id"] != "B" or b_delivery["stage_count"] != 2:
            violations.append("B should have a 2-stage delivery")
        if "B" in active_before_cancel:
            violations.append("delivered B must leave the active window")
        if set(active_before_cancel) != {"A", "C"}:
            violations.append(f"active window before cancel should be [A,C], got {active_before_cancel}")

        # --- Cancel A: slot released immediately; C is unaffected.
        withdrawal = station.cancel_order("A", reason="慢来源第三道长期未到，用户撤回 A")
        markers["a_cancelled_monotonic"] = time.monotonic()
        active_after_cancel = station.active_order_ids()
        if not withdrawal.changed or not withdrawal.released_slot:
            violations.append("cancel A should change state and release the slot")
        if active_after_cancel != ["C"]:
            violations.append(f"after cancelling A only C should remain active, got {active_after_cancel}")

        # --- The other cabinet's item completes after the cancellation.
        scenario.release("c_gate")
        c_delivery = runner.wait_delivery("C", timeout=timeout)
        markers["c_delivered_after_cancel_monotonic"] = time.monotonic()
        if c_delivery is None or c_delivery["order_id"] != "C":
            violations.append("C (another cabinet) must still deliver after A cancellation")
        if markers["c_delivered_after_cancel_monotonic"] < markers["a_cancelled_monotonic"]:
            violations.append("C delivery should happen after A cancellation in this choreography")

        # --- The old third receipt arrives after withdrawal: separated state.
        scenario.release("a3_gate")
        late = runner.wait_late("A", timeout=timeout)
        markers["a_late_receipt_monotonic"] = time.monotonic()
        if late.disposition is not ReceiptDisposition.LATE_AFTER_WITHDRAWAL:
            violations.append(
                f"A's post-withdrawal receipt must be late_after_withdrawal, got {late.disposition}"
            )
        if late.receipt.receipt_id != "RC-A-A-3" or late.receipt.source_id != "CAB-A3":
            violations.append(
                f"late A3 receipt identity/source wrong: {late.receipt.receipt_id}/{late.receipt.source_id}"
            )

        wait_until(
            lambda: scenario.store.counts()["receipts_late_after_withdrawal"] >= 1,
            timeout=timeout,
        )
        try:
            runner.wait_drained(timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - record and report
            violations.append(f"pipeline did not drain cleanly: {exc!r}")
            if runner.pipeline_error is not None:
                violations.append(f"pipeline error: {runner.pipeline_error!r}")
    finally:
        scenario.close()

    # --- Collect final facts after shutdown.
    report = {
        "schema": "gsb1109-receiving-station-canonical/v1",
        "question_id": "GSB1109-PERSONAL-62400",
        "generated_at": time.time(),
        "markers_monotonic": markers,
        "violations": violations,
        "success": not violations,
        "active_window_limit": MAX_ACTIVE_ORDERS,
        "active_window": {
            "before_cancel": active_before_cancel,
            "after_cancel": active_after_cancel,
            "final": station.active_order_ids(),
        },
        "orders": {oid: _order_fact(scenario, oid) for oid in ("A", "B", "C")},
        "source_serialization": {
            sid: cabinet.snapshot() for sid, cabinet in scenario.sources.items()
        },
        "history_counts": scenario.store.counts(),
        "runner": {
            "tasks": runner.task_count,
            "results": len(runner.results),
            "deliveries": [d.to_dict() if hasattr(d, "to_dict") else d for d in runner.deliveries],
            "late_receipts": [r.to_dict() for r in runner.late_receipts],
            "pipeline_error": repr(runner.pipeline_error) if runner.pipeline_error else None,
        },
        "requirements_evidence": {
            "B_delivered_with_both_receipts_before_A_stage3": station.get_delivery("B") is not None,
            "A_withdrawn_state_separated_from_confirmed": (
                station.get_order("A").status is OrderStatus.WITHDRAWN
                and len(scenario.store.confirmed_stages("A")) == 2
            ),
            "late_old_receipt_classified_separately": scenario.store.counts()[
                "receipts_late_after_withdrawal"
            ]
            == 1,
            "C_completed_on_other_cabinet_after_A_cancel": station.get_delivery("C") is not None,
            "cancel_A_released_active_slot": station.active_count == 0,
            "source_max_concurrency_never_above_one": all(
                snap["max_concurrency"] <= 1
                for snap in (cabinet.snapshot() for cabinet in scenario.sources.values())
            ),
        },
    }

    if write_files:
        _write_report_files(scenario.out_dir, report)
    scenario.store.close()
    return report


def _write_report_files(out_dir: pathlib.Path, report: dict[str, tp.Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    lines = [
        "# 收件站 pypeln 检验编排 ·  canonical A/B/C 演示报告",
        "",
        f"- schema: `{report['schema']}`",
        f"- success: **{report['success']}**",
        f"- active window limit: {report['active_window_limit']}",
        f"- active before cancel: `{report['active_window']['before_cancel']}`",
        f"- active after cancel: `{report['active_window']['after_cancel']}`",
        f"- final active: `{report['active_window']['final']}`",
        "",
        "## 工单结清事实",
        "",
        "| 工单 | 终态 | 已确认阶段 | 缺失 | 出件 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for oid, fact in report["orders"].items():
        confirmed = ",".join(c["stage_id"] for c in fact["confirmed"]) or "-"
        missing = ",".join(m["stage_id"] for m in fact["missing"]) or "-"
        delivery = "YES" if fact["delivery"] else "NO"
        lines.append(
            f"| {oid} | `{fact['status']}` | {confirmed} | {missing} | {delivery} |"
        )
    lines += [
        "",
        "## 关键验收",
        "",
    ]
    for key, value in report["requirements_evidence"].items():
        lines.append(f"- `{key}`: **{value}**")
    lines += [
        "",
        "## 来源顺序接一次（max_concurrency 必须为 1）",
        "",
        "| 来源 | 执行次数 | 最大并发 |",
        "| --- | --- | --- |",
    ]
    for sid, snap in report["source_serialization"].items():
        lines.append(f"| {sid} | {snap['run_count']} | {snap['max_concurrency']} |")
    lines += [
        "",
        "## 历史台账计数",
        "",
        "```json",
        json.dumps(report["history_counts"], ensure_ascii=False, indent=2),
        "```",
        "",
        f"完整证据：`{out_dir / 'report.json'}`；SQLite 台账：`{out_dir / 'station-history.db'}`。",
        "",
    ]
    (out_dir / "report.md").write_text("\n".join(lines), encoding="utf-8")
