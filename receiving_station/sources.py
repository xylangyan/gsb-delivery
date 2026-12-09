"""Source cabinets (来源 / 柜) that actually perform inspection stages.

Each source accepts stage tasks **strictly one at a time**
(``各来源只能顺序接一次``): :meth:`SourceCabinet.process` holds a per-cabinet
serialization lock for the whole handler invocation, so even when pypeln runs
many worker threads, tasks routed to the same cabinet never overlap.  Different
cabinets use independent locks and run concurrently -- a slow cabinet holding
A's third stage therefore cannot stop another cabinet working on C.

The receipt produced by a cabinet is always attributed to that cabinet's stable
``source_id`` (the real source), never to the dispatcher.
"""

from __future__ import annotations

import dataclasses
import threading
import time
import typing as tp

from .domain import Receipt, StageSpec, default_receipt_id


@dataclasses.dataclass(frozen=True)
class StageTask:
    """A single stage execution dispatched through the pypeln inspection flow."""

    order_id: str
    item_id: str
    stage: StageSpec
    sequence: int
    receipt_id: str
    source_id: tp.Optional[str] = None
    attempts: int = 0

    @property
    def stage_id(self) -> str:
        return self.stage.stage_id

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.order_id, self.item_id, self.stage.stage_id)

    @property
    def stage_key(self) -> tuple[str, str]:
        return (self.item_id, self.stage.stage_id)

    def with_attempt(self, attempts: int) -> "StageTask":
        return dataclasses.replace(self, attempts=attempts)

    @classmethod
    def for_stage(
        cls,
        order_id: str,
        item_id: str,
        stage: StageSpec,
        sequence: int,
        *,
        receipt_id: tp.Optional[str] = None,
        source_id: tp.Optional[str] = None,
        attempts: int = 0,
    ) -> "StageTask":
        return cls(
            order_id=order_id,
            item_id=item_id,
            stage=stage,
            sequence=sequence,
            receipt_id=receipt_id or default_receipt_id(order_id, item_id, stage.stage_id),
            source_id=source_id or stage.source_id,
            attempts=attempts,
        )


StageHandler = tp.Callable[[StageTask], tp.Any]


class SourceCabinet:
    """A named source/cabinet with sequential acceptance and run instrumentation."""

    def __init__(
        self,
        source_id: str,
        handler: tp.Optional[StageHandler] = None,
        *,
        delay: float = 0.0,
        name: tp.Optional[str] = None,
        clock: tp.Callable[[], float] = time.time,
        on_start: tp.Optional[tp.Callable[["SourceCabinet", StageTask], None]] = None,
        on_end: tp.Optional[tp.Callable[["SourceCabinet", StageTask, tp.Any], None]] = None,
    ) -> None:
        if not source_id:
            raise ValueError("source_id must be a non-empty stable string")
        self.source_id = str(source_id)
        self.name = name or self.source_id
        self.handler = handler
        self.delay = float(delay)
        self.clock = clock
        self.on_start = on_start
        self.on_end = on_end

        self._serial = threading.Lock()
        self._stats_lock = threading.Lock()
        self._run_count = 0
        self._current_concurrency = 0
        self.max_concurrency = 0
        self.runs: list[dict[str, tp.Any]] = []
        self._busy = threading.Event()

    # -- observability --------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._busy.is_set()

    @property
    def run_count(self) -> int:
        with self._stats_lock:
            return self._run_count

    def snapshot(self) -> dict[str, tp.Any]:
        with self._stats_lock:
            return {
                "source_id": self.source_id,
                "name": self.name,
                "run_count": self._run_count,
                "max_concurrency": self.max_concurrency,
                "current_concurrency": self._current_concurrency,
                "busy": self._busy.is_set(),
                "runs": list(self.runs),
            }

    # -- execution ------------------------------------------------------------

    def process(self, task: StageTask) -> Receipt:
        """Execute ``task`` sequentially on this cabinet and return a Receipt.

        The serialization lock is held for the whole handler call, guaranteeing
        one accepted task at a time per source.
        """
        with self._serial:
            with self._stats_lock:
                self._run_count += 1
                run_index = self._run_count
                self._current_concurrency += 1
                self.max_concurrency = max(self.max_concurrency, self._current_concurrency)
            self._busy.set()
            started_at = self.clock()
            outcome: tp.Any = None
            error: tp.Optional[BaseException] = None
            try:
                if self.delay:
                    time.sleep(self.delay)
                if self.on_start is not None:
                    self.on_start(self, task)
                if self.handler is not None:
                    outcome = self.handler(task)
                else:
                    outcome = None
                receipt = self._normalize(task, outcome)
                return receipt
            except BaseException as exc:  # isolate source failures
                error = exc
                return Receipt.create(
                    receipt_id=task.receipt_id,
                    order_id=task.order_id,
                    stage_id=task.stage_id,
                    source_id=self.source_id,
                    item_id=task.item_id,
                    valid=False,
                    seq=task.sequence,
                    payload={"error": f"{type(exc).__name__}: {exc}"},
                    arrived_at=self.clock(),
                )
            finally:
                finished_at = self.clock()
                with self._stats_lock:
                    self._current_concurrency -= 1
                    self.runs.append(
                        {
                            "run_index": run_index,
                            "order_id": task.order_id,
                            "item_id": task.item_id,
                            "stage_id": task.stage_id,
                            "receipt_id": task.receipt_id,
                            "attempts": task.attempts,
                            "started_at": started_at,
                            "finished_at": finished_at,
                            "duration": finished_at - started_at,
                            "error": f"{type(error).__name__}: {error}" if error else None,
                        }
                    )
                self._busy.clear()
                if self.on_end is not None:
                    try:
                        self.on_end(self, task, outcome if error is None else error)
                    except Exception:
                        pass

    def _normalize(self, task: StageTask, outcome: tp.Any) -> Receipt:
        if isinstance(outcome, Receipt):
            receipt = outcome
        elif isinstance(outcome, tp.Mapping):
            receipt = Receipt.coerce(outcome)
        else:
            receipt = Receipt.create(
                receipt_id=task.receipt_id,
                order_id=task.order_id,
                stage_id=task.stage_id,
                source_id=self.source_id,
                item_id=task.item_id,
                seq=task.sequence,
                payload={"value": outcome} if outcome is not None else {},
                arrived_at=self.clock(),
            )
        # The executing cabinet is the true source; never trust a claimed one.
        if receipt.source_id != self.source_id or receipt.receipt_id != task.receipt_id:
            receipt = dataclasses.replace(
                receipt,
                source_id=self.source_id,
                receipt_id=receipt.receipt_id or task.receipt_id,
                order_id=task.order_id,
                item_id=task.item_id,
                stage_id=task.stage_id,
                arrived_at=receipt.arrived_at or self.clock(),
            )
        return receipt


def execute_task(
    task: StageTask,
    sources: tp.Mapping[str, SourceCabinet],
    default_source: tp.Optional[SourceCabinet] = None,
) -> Receipt:
    """Route a stage task to its declared cabinet (or the default) and run it."""
    source_id = task.source_id or task.stage.source_id
    cabinet: tp.Optional[SourceCabinet] = None
    if source_id is not None:
        cabinet = sources.get(source_id)
    if cabinet is None:
        cabinet = default_source or sources.get("default")
    if cabinet is None:
        raise KeyError(
            f"no source cabinet for {task.key}: declared source={source_id!r}, "
            f"known={sorted(sources)}"
        )
    return cabinet.process(task)
