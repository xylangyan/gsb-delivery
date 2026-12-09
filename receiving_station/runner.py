"""pypeln inspection pipeline for the receiving station.

The runner turns every declared stage of the prepared work orders into a
:class:`~receiving_station.sources.StageTask` and runs the whole DAG through a
**finite** ``pypeln.thread.map`` stage (the same execution mode exercised by
pypeln's own mixture tests).  Tasks are emitted in topological order; before a
stage runs it waits on completion gates for its declared predecessors, so the
work-order internal precedence (``先后条件``) is honoured even when stages
complete out of wall-clock order.

Execution and settlement happen inside the pypeln worker: the cabinet runs the
real inspection (per-source serialization), the receipt is submitted to the
:class:`~receiving_station.station.ReceivingStation` (thread-safe), and the
stage's gate is opened once the stage is durably confirmed.  A collector thread
drains the pypeln output and records :class:`ReceiptResult` objects for the
orchestrator / tests.

Cancellation is state scoped: ``ReceivingStation.cancel_order`` only marks the
order withdrawn.  The pipeline is never globally stopped by a cancel, so an
in-flight task on another cabinet finishes and settles; a receipt produced by
A's slow third stage after the withdrawal is classified by the station as
``late_after_withdrawal``.

For the ordinary batch stream (where the input order must keep its meaning)
:func:`process_orders_ordered` runs whole orders through
``pypeln.thread.map`` and finishes with ``pypeln.thread.ordered``, returning
outcomes in the original input order.
"""

from __future__ import annotations

import threading
import time
import typing as tp

import pypeln as pl

from .domain import (
    OrderStatus,
    Receipt,
    ReceiptDisposition,
    ReceiptResult,
    WorkOrder,
    coerce_order,
)
from .sources import SourceCabinet, StageTask, execute_task
from .station import ReceivingStation

T = tp.TypeVar("T")


def wait_until(
    predicate: tp.Callable[[], T],
    timeout: float = 5.0,
    interval: float = 0.01,
    *,
    expected: tp.Any = True,
) -> T:
    """Poll ``predicate`` until it returns a truthy/``expected`` value or timeout."""
    deadline = time.monotonic() + timeout
    last: tp.Any = None
    while time.monotonic() < deadline:
        last = predicate()
        if expected is True:
            if last:
                return last
        elif last == expected:
            return last
        time.sleep(interval)
    last = predicate()
    if expected is True:
        if last:
            return last
    elif last == expected:
        return last
    raise TimeoutError(f"condition not met within {timeout}s (last={last!r})")


class PipelineRunner:
    """Runs a finite topological stage DAG through a pypeln thread pipeline."""

    def __init__(
        self,
        station: ReceivingStation,
        sources: tp.Optional[tp.Iterable[SourceCabinet]] = None,
        *,
        workers: tp.Optional[int] = None,
        gate_timeout: tp.Optional[float] = None,
        name: str = "receiving-inspection",
    ) -> None:
        self.station = station
        self.name = name
        self.gate_timeout = gate_timeout
        self.sources: dict[str, SourceCabinet] = {}
        for cabinet in sources or ():
            self.add_source(cabinet)
        self.default_source = SourceCabinet("default", handler=lambda _task: None)
        self._workers_override = workers

        self._tasks: list[StageTask] = []
        self._task_keys: set[str] = set()
        self._gates: dict[tuple[str, str, str], threading.Event] = {}
        self._gates_lock = threading.Lock()

        self._collector: tp.Optional[threading.Thread] = None
        self._stage: tp.Optional[pl.thread.Stage] = None
        self._started = False
        self._closed = False
        self.pipeline_error: tp.Optional[BaseException] = None

        self.results: list[ReceiptResult] = []
        self.deliveries: list = []
        self.late_receipts: list[ReceiptResult] = []

    # -- source registry ------------------------------------------------------

    def add_source(self, cabinet: SourceCabinet) -> SourceCabinet:
        self.sources[cabinet.source_id] = cabinet
        return cabinet

    # -- preparation: build the topological task DAG --------------------------

    def add_order(
        self,
        order: tp.Union[WorkOrder, tp.Mapping[str, tp.Any], str],
        *,
        register: bool = True,
    ) -> WorkOrder:
        """Register (optionally) an order and append all its stage tasks.

        Tasks are appended in declared order; call :meth:`start` after adding
        every order the pipeline should run.
        """
        work_order = self.station.get_work_order(order) if isinstance(order, str) else coerce_order(order)
        if isinstance(order, str) and work_order is None:
            work_order = coerce_order(order)
        if register:
            self.station.register(work_order)

        chain = list(work_order.ordered_chain())
        # Topological level: roots (no unmet predecessor inside the item) first.
        # The declared depends_on chain is already linear by default; explicit
        # edges are honoured through the gates at execution time.
        for sequence, (item, stage) in enumerate(chain):
            key = (work_order.order_id, item.item_id, stage.stage_id)
            task_key = f"{work_order.order_id}/{item.item_id}/{stage.stage_id}"
            if task_key in self._task_keys:
                continue
            # A resend of an order whose stage was already confirmed must not
            # re-run the inspection (已确认的阶段不会因同一工单重发再办).
            if self.station.is_stage_confirmed(work_order.order_id, item.item_id, stage.stage_id):
                continue
            self._task_keys.add(task_key)
            with self._gates_lock:
                self._gates.setdefault(key, threading.Event())
            task = StageTask.for_stage(
                work_order.order_id,
                item.item_id,
                stage,
                sequence=sequence,
                source_id=stage.source_id,
            )
            self._tasks.append(task)
        return work_order

    def add_orders(
        self, orders: tp.Iterable[tp.Union[WorkOrder, tp.Mapping[str, tp.Any], str]], *, register: bool = True
    ) -> list[WorkOrder]:
        return [self.add_order(order, register=register) for order in orders]

    @property
    def task_count(self) -> int:
        return len(self._tasks)

    # -- pipeline execution ---------------------------------------------------

    def start(self) -> "PipelineRunner":
        if self._started:
            return self
        self._started = True
        workers = self._workers_override or max(8, min(256, max(1, len(self._tasks))))
        # A finite list is the canonical pypeln input; each task's function
        # blocks on predecessor gates when needed.
        self._stage = pl.thread.map(self._execute_task, list(self._tasks), workers=workers)
        self._collector = threading.Thread(
            target=self._collect, name=f"{self.name}-collector", daemon=True
        )
        self._collector.start()
        return self

    def _gate_for(self, order_id: str, item_id: str, stage_id: str) -> threading.Event:
        key = (order_id, item_id, stage_id)
        with self._gates_lock:
            event = self._gates.get(key)
            if event is None:
                event = threading.Event()
                self._gates[key] = event
            return event

    def _wait_predecessors(self, task: StageTask) -> None:
        stage = task.stage
        predecessors = stage.depends_on or ()
        for dep_stage_id in predecessors:
            gate = self._gate_for(task.order_id, task.item_id, dep_stage_id)
            if self.gate_timeout is None:
                gate.wait()
            elif not gate.wait(timeout=self.gate_timeout):
                raise TimeoutError(
                    f"precedence gate {task.order_id}/{task.item_id}/{dep_stage_id} "
                    f"not confirmed before {task.stage_id}"
                )

    def _execute_task(self, task: StageTask) -> ReceiptResult:
        existing = self.station.stage_confirmation(task.order_id, task.item_id, task.stage_id)
        if existing is not None:
            # Already confirmed (e.g. concurrent/resend path): never re-run.
            receipt = Receipt.create(
                receipt_id=existing.receipt_id,
                order_id=task.order_id,
                item_id=task.item_id,
                stage_id=task.stage_id,
                source_id=existing.source_id,
                seq=existing.sequence,
                arrived_at=existing.confirmed_at,
            )
            view = self.station.get_order(task.order_id)
            return ReceiptResult(
                receipt=receipt,
                disposition=ReceiptDisposition.DUPLICATE_STAGE,
                order_status=view.status if view else None,
                confirmed=list(view.confirmed.values()) if view else [existing],
                missing=view.missing_keys if view else [],
                delivery=None,
                detail="stage already confirmed; skipped re-execution",
            )
        self._wait_predecessors(task)
        receipt = execute_task(task, self.sources, self.default_source)
        result = self.station.submit_receipt(receipt)
        # Open this stage's gate once the durable confirmation exists.
        if self.station.is_stage_confirmed(task.order_id, task.item_id, task.stage_id):
            self._gate_for(task.order_id, task.item_id, task.stage_id).set()
        return result

    def _collect(self) -> None:
        assert self._stage is not None
        try:
            for result in self._stage:
                self.results.append(result)
                if result.delivery is not None:
                    self.deliveries.append(result.delivery)
                if result.disposition is ReceiptDisposition.LATE_AFTER_WITHDRAWAL:
                    self.late_receipts.append(result)
        except BaseException as exc:  # surfaced via pipeline_error / join
            self.pipeline_error = exc

    # -- orchestration helpers ------------------------------------------------

    def wait_delivery(self, order_id: str, timeout: float = 5.0) -> tp.Optional[object]:
        return wait_until(lambda: self.station.get_delivery(order_id), timeout=timeout)

    def wait_order_status(self, order_id: str, status: OrderStatus, timeout: float = 5.0) -> object:
        return wait_until(
            lambda: (view := self.station.get_order(order_id)) is not None and view.status is status,
            timeout=timeout,
        )

    def wait_late(self, order_id: str, timeout: float = 5.0) -> ReceiptResult:
        def found() -> tp.Optional[ReceiptResult]:
            for result in self.late_receipts:
                if result.receipt.order_id == order_id:
                    return result
            return None

        return wait_until(found, timeout=timeout)

    def wait_settled(self, order_ids: tp.Iterable[str], timeout: float = 10.0) -> None:
        ids = list(order_ids)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(
                (view := self.station.get_order(oid)) is not None
                and view.status in (OrderStatus.DELIVERED, OrderStatus.WITHDRAWN)
                for oid in ids
            ):
                return
            time.sleep(0.01)
        pending = {
            oid: (self.station.get_order(oid).status.value if self.station.get_order(oid) else None)
            for oid in ids
        }
        raise TimeoutError(f"orders not settled within {timeout}s: {pending}")

    def wait_drained(self, timeout: float = 10.0) -> None:
        """Wait until the collector has consumed every pipeline result."""
        deadline = time.monotonic() + timeout
        expected = len(self._tasks)
        while time.monotonic() < deadline:
            if self.pipeline_error is not None:
                raise self.pipeline_error
            if len(self.results) >= expected and (self._collector is None or not self._collector.is_alive()):
                return
            time.sleep(0.01)
        raise TimeoutError(
            f"pipeline did not drain: results={len(self.results)}/{expected} "
            f"collector_alive={self._collector.is_alive() if self._collector else None} "
            f"error={self.pipeline_error!r}"
        )

    def close(self, timeout: float = 5.0) -> None:
        if self._closed:
            return
        self._closed = True
        if self._collector is not None:
            self._collector.join(timeout=timeout)

    def __enter__(self) -> "PipelineRunner":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Ordinary ordered batch stream
# ---------------------------------------------------------------------------


def process_orders_ordered(
    orders: tp.Iterable[tp.Union[WorkOrder, tp.Mapping[str, tp.Any]]],
    station: ReceivingStation,
    sources: tp.Iterable[SourceCabinet] = (),
    *,
    workers: int = 1,
    ordered: bool = True,
    register: bool = True,
) -> list[tp.Any]:
    """Process whole orders through pypeln and preserve the input order.

    Each order's stages run strictly in declared precedence order via the
    per-source cabinets (which themselves serialize).  With ``ordered=True``
    (default) a final ``pypeln.thread.ordered`` stage sorts by the original
    source index, so the returned list has exactly the input stream order --
    the ordinary stream ordering semantics stay intact even when stage work has
    variable latency.
    """
    from .domain import OrderView

    cabinet_map = {cabinet.source_id: cabinet for cabinet in sources}
    default_source = SourceCabinet("default", handler=lambda _task: None)
    order_list = [coerce_order(order) for order in orders]

    def process_one(raw_order: WorkOrder) -> OrderView:
        if register:
            station.register(raw_order)
        sequence = {
            key: index
            for index, key in enumerate(
                (item.item_id, stage.stage_id) for item, stage in raw_order.ordered_chain()
            )
        }
        for item, stage in raw_order.ordered_chain():
            key = (item.item_id, stage.stage_id)
            if station.is_stage_confirmed(raw_order.order_id, item.item_id, stage.stage_id):
                continue
            task = StageTask.for_stage(
                raw_order.order_id,
                item.item_id,
                stage,
                sequence=sequence[key],
                source_id=stage.source_id,
            )
            receipt = execute_task(task, cabinet_map, default_source)
            station.submit_receipt(receipt)
        view = station.get_order(raw_order.order_id)
        assert view is not None
        return view

    stage = pl.thread.map(process_one, order_list, workers=workers)
    if ordered:
        stage = pl.thread.ordered(stage)
    return list(stage)
