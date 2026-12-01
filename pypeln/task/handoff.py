"""
Optional handoff view (交接视图) for the :mod:`pypeln.task` asynchronous backend.

A regular :func:`pypeln.task.flat_map` stage flattens every source order into a
stream of detail rows. The downstream receiver only sees the flattened values,
so it cannot distinguish between:

* a valid order that contains zero recyclable rows (a completion receipt with
  no sub-rows);
* an order whose reader handed over its first row and then failed (a failure
  receipt that names the sub-row already handed downstream);
* an order whose second row is already sitting in the output queue while the
  consumer closed the iteration after the first row (the order must **not** be
  marked complete in the handoff account).

``HandoffLedger`` is an opt-in book-keeping view that observes the real
handoff boundary:

* the producer side reports the stable original order id and the original
  line number of every row the order reader emits;
* the consumer side records a row only when the stage actually yields it to
  the caller (a real downstream handoff, not merely an enqueue into a queue);
* terminal :class:`OrderReceipt` objects classify each original order as
  ``completed``, ``failed`` or ``cancelled``.

The ledger is attempt aware. Re-processing the same order after a failure with
the same stable ``(order_id, line_no)`` identities opens a new attempt while
the identity history is kept, so a redo can reconcile already delivered rows
against newly received ones.

The module is intentionally dependency free (only the standard library and
:mod:`pypeln.utils`) so it can be used with any stage-like object.
"""

from __future__ import annotations

import asyncio
import threading
import typing as tp
from dataclasses import dataclass, field

from pypeln import utils as pypeln_utils

T = tp.TypeVar("T")

# ---------------------------------------------------------------------------
# Statuses
# ---------------------------------------------------------------------------


class HandoffStatus:
    """Terminal/non-terminal statuses of an original order in the handoff view."""

    PENDING = "pending"
    """Order has been seen but its handoff outcome is not settled yet."""

    COMPLETED = "completed"
    """The order reader exhausted and every produced row was handed downstream."""

    FAILED = "failed"
    """The order reader raised after producing some rows; delivered rows are kept."""

    CANCELLED = "cancelled"
    """The consuming iteration was closed/cancelled before every row was handed."""


PENDING = HandoffStatus.PENDING
COMPLETED = HandoffStatus.COMPLETED
FAILED = HandoffStatus.FAILED
CANCELLED = HandoffStatus.CANCELLED

TERMINAL_STATUSES = frozenset({COMPLETED, FAILED, CANCELLED})

_ORDER_ID_KEYS = (
    "order_id",
    "orderId",
    "original_order_id",
    "order_no",
    "order_number",
    "oid",
    "id",
)

_LINE_NO_KEYS = (
    "line_no",
    "lineNo",
    "original_line_no",
    "line_number",
    "line",
    "row_no",
    "row_number",
    "seq",
)


# ---------------------------------------------------------------------------
# Data records
# ---------------------------------------------------------------------------


@dataclass
class RowHandoff:
    """A single detail row observed at the handoff boundary."""

    order_id: tp.Any
    """Stable original order identifier."""

    line_no: tp.Any
    """Original line number of the row within its order."""

    value: tp.Any = None
    """The flattened row value handed downstream."""

    index: tp.Optional[tp.Tuple[int, ...]] = None
    """Pypeln ``Element.index`` provenance tuple, when available."""

    attempt: int = 1
    """Redo attempt in which this handoff was observed."""

    seq: int = 0
    """Global delivery sequence across the whole ledger."""

    state: str = "delivered"
    """``"produced"`` (emitted by the reader) or ``"delivered"`` (consumed)."""

    @property
    def identity(self) -> tp.Tuple[tp.Any, tp.Any]:
        """Stable ``(order_id, line_no)`` identity used for reconciliation."""
        return (self.order_id, self.line_no)

    def to_dict(self) -> tp.Dict[str, tp.Any]:
        return {
            "order_id": self.order_id,
            "line_no": self.line_no,
            "index": list(self.index) if self.index is not None else None,
            "attempt": self.attempt,
            "seq": self.seq,
            "state": self.state,
        }


# Backwards/alternative naming aliases.
RowReceipt = RowHandoff
SubRowReceipt = RowHandoff
HandoffRow = RowHandoff


@dataclass
class OrderReceipt:
    """The handoff receipt (回执) for one original order in one attempt."""

    order_id: tp.Any
    status: str
    attempt: int = 1
    run_id: tp.Optional[str] = None
    rows: tp.List[RowHandoff] = field(default_factory=list)
    """Rows actually handed to the downstream consumer, in delivery order."""

    produced_lines: tp.List[tp.Any] = field(default_factory=list)
    """Original line numbers produced by the order reader, in production order."""

    missing_lines: tp.List[tp.Any] = field(default_factory=list)
    """Line numbers that were produced/queued but never handed downstream."""

    error_type: tp.Optional[str] = None
    error: tp.Optional[str] = None

    @property
    def delivered_line_nos(self) -> tp.List[tp.Any]:
        return [row.line_no for row in self.rows]

    @property
    def delivered_count(self) -> int:
        return len(self.rows)

    @property
    def is_completed(self) -> bool:
        return self.status == HandoffStatus.COMPLETED

    @property
    def is_failed(self) -> bool:
        return self.status == HandoffStatus.FAILED

    @property
    def is_cancelled(self) -> bool:
        return self.status == HandoffStatus.CANCELLED

    @property
    def is_closed(self) -> bool:
        """``True`` if the order has a terminal closing status (结单)."""
        return self.status in TERMINAL_STATUSES

    def to_dict(self) -> tp.Dict[str, tp.Any]:
        return {
            "order_id": self.order_id,
            "status": self.status,
            "attempt": self.attempt,
            "run_id": self.run_id,
            "delivered_line_nos": self.delivered_line_nos,
            "produced_lines": list(self.produced_lines),
            "missing_lines": list(self.missing_lines),
            "error_type": self.error_type,
            "error": self.error,
            "rows": [row.to_dict() for row in self.rows],
        }


Receipt = OrderReceipt
HandoffReceipt = OrderReceipt


@dataclass
class Reconciliation:
    """Cross-attempt reconciliation result for one stable original order."""

    order_id: tp.Any
    attempts: int
    prior_identities: tp.List[tp.Tuple[tp.Any, tp.Any]]
    current_identities: tp.List[tp.Tuple[tp.Any, tp.Any]]
    matched: tp.List[tp.Tuple[tp.Any, tp.Any]]
    """Identities delivered in an earlier attempt and again in the latest one."""

    new_rows: tp.List[tp.Tuple[tp.Any, tp.Any]]
    """Identities received only in the latest (redo) attempt."""

    per_attempt: tp.List[OrderReceipt] = field(default_factory=list)

    @property
    def matched_count(self) -> int:
        return len(self.matched)

    @property
    def new_count(self) -> int:
        return len(self.new_rows)

    def to_dict(self) -> tp.Dict[str, tp.Any]:
        return {
            "order_id": self.order_id,
            "attempts": self.attempts,
            "prior_identities": [list(key) for key in self.prior_identities],
            "current_identities": [list(key) for key in self.current_identities],
            "matched": [list(key) for key in self.matched],
            "new_rows": [list(key) for key in self.new_rows],
        }


# ---------------------------------------------------------------------------
# Internal per-run state
# ---------------------------------------------------------------------------


@dataclass
class _OrderRun:
    order_id: tp.Any
    attempt: int
    run_id: str
    status: str = HandoffStatus.PENDING
    produced: "dict[tp.Any, RowHandoff]" = field(default_factory=dict)
    produced_lines: tp.List[tp.Any] = field(default_factory=list)
    delivered: tp.List[RowHandoff] = field(default_factory=list)
    delivered_keys: "set[tp.Tuple[tp.Any, tp.Any]]" = field(default_factory=set)
    index_map: "dict[tuple, tp.Tuple[tp.Any, tp.Any]]" = field(default_factory=dict)
    source_finished: bool = False
    source_cancelled: bool = False
    source_failed: bool = False
    error_type: tp.Optional[str] = None
    error_repr: tp.Optional[str] = None
    consumer_only: bool = False
    receipt: tp.Optional[OrderReceipt] = None


# ---------------------------------------------------------------------------
# Ledger / view
# ---------------------------------------------------------------------------


class HandoffLedger:
    """
    The optional handoff account (交接账) / view (交接视图).

    Parameters
    ----------
    order_id:
        How to read the stable original order number from an order object and
        from a detail row. Accepts a attribute/mapping key name (``"order_id"``)
        or a callable ``obj -> id``. When omitted, common attribute names are
        tried (``order_id``, ``orderId``, ...).
    line_no:
        How to read the original line number from a detail row. Same rules as
        ``order_id``. When omitted the common line-number names are tried and
        the pypeln provenance index is used as a last resort.
    run_id:
        Optional identifier for the first pipeline run/attempt.

    The ledger is safe to share between the async task loop thread and a sync
    consumer thread (e.g. ``list(stage)``).
    """

    def __init__(
        self,
        *,
        order_id: tp.Optional[tp.Union[str, tp.Callable[[tp.Any], tp.Any]]] = None,
        line_no: tp.Optional[tp.Union[str, tp.Callable[[tp.Any], tp.Any]]] = None,
        run_id: tp.Optional[str] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._order_id_key = order_id
        self._line_no_key = line_no

        self._attempt = 1
        self._run_seq = 1
        self._run_id = run_id or "run-1"

        # States of the pipeline execution currently being observed.
        self._run_states: tp.List[_OrderRun] = []
        # Every run ever observed, keyed by stable order id (redo history).
        self._all_runs: "dict[tp.Any, tp.List[_OrderRun]]" = {}

        self._seq = 0
        self._closed = False
        self._consumer_cancelled = False
        self._consumer_error: tp.Optional[BaseException] = None

    # -- identity extraction -------------------------------------------------

    @staticmethod
    def _read_key(
        obj: tp.Any,
        key: tp.Optional[tp.Union[str, tp.Callable[[tp.Any], tp.Any]]],
        defaults: tp.Sequence[str],
    ) -> tp.Any:
        if key is not None:
            if callable(key):
                return key(obj)
            if isinstance(key, str):
                if isinstance(obj, tp.Mapping):
                    if key in obj:
                        return obj[key]
                elif hasattr(obj, key):
                    return getattr(obj, key)
        for name in defaults:
            if isinstance(obj, tp.Mapping):
                if name in obj:
                    return obj[name]
            elif hasattr(obj, name):
                return getattr(obj, name)
        return None

    def extract_order_id(self, order: tp.Any) -> tp.Any:
        """Return the stable original order id carried by ``order``/``row``."""
        return self._read_key(order, self._order_id_key, _ORDER_ID_KEYS)

    def extract_line_no(self, row: tp.Any, fallback: tp.Any = None) -> tp.Any:
        """Return the original line number carried by a detail row."""
        line_no = self._read_key(row, self._line_no_key, _LINE_NO_KEYS)
        return line_no if line_no is not None else fallback

    def _resolve_order_id(self, obj: tp.Any) -> tp.Any:
        order_id = self.extract_order_id(obj)
        if order_id is None:
            order_id = f"#order-{id(obj)}"
        return order_id

    # -- attempt / run lifecycle ---------------------------------------------

    def begin_attempt(self, run_id: tp.Optional[str] = None) -> int:
        """
        Start a new redo attempt for a subsequent pipeline run.

        Stable ``(order_id, line_no)`` identities from earlier attempts are
        retained for :meth:`reconcile`. Returns the new attempt number.
        """
        with self._lock:
            self._attempt += 1
            self._run_seq += 1
            self._run_id = run_id or f"run-{self._attempt}"
            self._run_states = []
            self._closed = False
            self._consumer_cancelled = False
            self._consumer_error = None
            return self._attempt

    @property
    def attempt(self) -> int:
        return self._attempt

    @property
    def run_id(self) -> str:
        return self._run_id

    # -- producer-side hooks (called by the task backend) --------------------

    def start_order(self, order: tp.Any) -> tp.Any:
        """Register that an original order is being processed."""
        with self._lock:
            order_id = self._resolve_order_id(order)
            run = _OrderRun(order_id=order_id, attempt=self._attempt, run_id=self._run_id)
            self._run_states.append(run)
            self._all_runs.setdefault(order_id, []).append(run)
            return order_id

    def _find_run(
        self, order_id: tp.Any, index: tp.Optional[tuple] = None
    ) -> tp.Optional[_OrderRun]:
        for run in reversed(self._run_states):
            if run.order_id == order_id:
                return run
        if index is not None:
            for run in self._run_states:
                if index in run.index_map:
                    return run
        return None

    def note_produced(
        self,
        order_id: tp.Any,
        line_no: tp.Any,
        value: tp.Any = None,
        index: tp.Optional[tp.Tuple[int, ...]] = None,
    ) -> None:
        """Record that an order reader emitted a sub-row (before enqueue)."""
        with self._lock:
            run = self._find_run(order_id)
            if run is None:
                # Defensive: production hook without a preceding start_order
                # (e.g. a ledger driven directly by custom instrumentation).
                run = _OrderRun(
                    order_id=order_id,
                    attempt=self._attempt,
                    run_id=self._run_id,
                )
                self._run_states.append(run)
                self._all_runs.setdefault(order_id, []).append(run)

            if line_no is None and index:
                line_no = index[-1]

            record = RowHandoff(
                order_id=order_id,
                line_no=line_no,
                value=value,
                index=tuple(index) if index is not None else None,
                attempt=run.attempt,
                state="produced",
            )
            if line_no not in run.produced:
                run.produced_lines.append(line_no)
            run.produced[line_no] = record
            if index is not None:
                run.index_map[tuple(index)] = (order_id, line_no)

    def note_source_finished(self, order_id: tp.Any) -> None:
        """The order's detail iterator was exhausted."""
        with self._lock:
            run = self._find_run(order_id)
            if run is not None:
                run.source_finished = True

    def note_source_failed(self, order_id: tp.Any, error: BaseException) -> None:
        """The order's detail reader raised after (possibly) emitting rows."""
        with self._lock:
            run = self._find_run(order_id)
            if run is None:
                return
            run.source_failed = True
            run.status = HandoffStatus.FAILED
            run.error_type = type(error).__name__
            run.error_repr = self._format_error(error)

    def note_source_cancelled(self, order_id: tp.Any) -> None:
        """The order's detail reader was cancelled mid-read."""
        with self._lock:
            run = self._find_run(order_id)
            if run is not None:
                run.source_cancelled = True

    # -- consumer-side hook (the real handoff boundary) ----------------------

    def note_delivered_element(self, elem: tp.Any) -> RowHandoff:
        """
        Record a row that was actually yielded to the downstream consumer.

        ``elem`` is the pypeln ``Element(index, value)`` yielded by the stage.
        Identity is taken from the row payload when possible and otherwise
        correlated through the pypeln provenance index registered at
        production time.
        """
        with self._lock:
            value = getattr(elem, "value", elem)
            index = getattr(elem, "index", None)
            index = tuple(index) if index is not None else None

            order_id = self.extract_order_id(value)
            line_no = self.extract_line_no(value, fallback=index[-1] if index else None)

            run = None
            if order_id is not None:
                run = self._find_run(order_id, index=index)
            if run is None and index is not None:
                for candidate in self._run_states:
                    if index in candidate.index_map:
                        run = candidate
                        mapped_order, mapped_line = candidate.index_map[index]
                        if order_id is None:
                            order_id = mapped_order
                        if line_no is None:
                            line_no = mapped_line
                        break

            if order_id is None:
                order_id = f"#row-{self._seq + 1}"
            if line_no is None:
                line_no = index[-1] if index else self._seq + 1

            if run is None:
                # Consumer-only view (stage not created with handoff=): keep a
                # minimal run so the row is still accounted for.
                run = _OrderRun(
                    order_id=order_id,
                    attempt=self._attempt,
                    run_id=self._run_id,
                    consumer_only=True,
                    source_finished=True,
                )
                self._run_states.append(run)
                self._all_runs.setdefault(order_id, []).append(run)

            self._seq += 1
            record = RowHandoff(
                order_id=order_id,
                line_no=line_no,
                value=value,
                index=index,
                attempt=run.attempt,
                seq=self._seq,
                state="delivered",
            )

            key = (order_id, line_no)
            if key not in run.delivered_keys:
                run.delivered.append(record)
                run.delivered_keys.add(key)
            else:
                # Same stable identity handed again within one attempt (e.g. a
                # re-delivery); keep the first handoff record but refresh seq.
                for existing in run.delivered:
                    if existing.identity == key:
                        existing.seq = self._seq
                        break

            if index is not None:
                run.index_map[index] = (order_id, line_no)

            return record

    def note_consumer_exception(self, exc: BaseException) -> None:
        """Observe why the consuming iteration ended (failure/cancellation)."""
        with self._lock:
            if isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                self._consumer_cancelled = True
            else:
                self._consumer_error = exc

    # -- run finalization ----------------------------------------------------

    @staticmethod
    def _format_error(error: BaseException) -> str:
        try:
            return f"{type(error).__name__}: {error}"
        except Exception:  # pragma: no cover - defensive
            return repr(error)

    def _derive_status(self, run: _OrderRun) -> str:
        if run.status in TERMINAL_STATUSES:
            return run.status
        if run.source_failed:
            return HandoffStatus.FAILED
        if run.source_finished and len(run.delivered_keys) >= len(run.produced):
            return HandoffStatus.COMPLETED
        return HandoffStatus.CANCELLED

    def _build_receipt(self, run: _OrderRun) -> OrderReceipt:
        delivered_keys = run.delivered_keys
        missing = [
            line_no
            for line_no in run.produced_lines
            if (run.order_id, line_no) not in delivered_keys
        ]
        return OrderReceipt(
            order_id=run.order_id,
            status=self._derive_status(run),
            attempt=run.attempt,
            run_id=run.run_id,
            rows=list(run.delivered),
            produced_lines=list(run.produced_lines),
            missing_lines=missing,
            error_type=run.error_type,
            error=run.error_repr,
        )

    def close_run(self) -> tp.List[OrderReceipt]:
        """
        Settle every order of the current pipeline run and return its receipts.

        Called by the task stage when the consuming iteration ends (normally,
        with an exception, or when the consumer closes the iterator early).
        """
        with self._lock:
            receipts: tp.List[OrderReceipt] = []
            for run in self._run_states:
                if run.status == HandoffStatus.PENDING:
                    if run.source_failed:
                        run.status = HandoffStatus.FAILED
                    elif run.consumer_only and self._consumer_cancelled:
                        run.status = HandoffStatus.CANCELLED
                    elif (
                        run.source_finished
                        and len(run.delivered_keys) >= len(run.produced)
                    ):
                        run.status = HandoffStatus.COMPLETED
                    else:
                        run.status = HandoffStatus.CANCELLED
                run.receipt = self._build_receipt(run)
                receipts.append(run.receipt)
            self._closed = True
            return receipts

    # -- queries -------------------------------------------------------------

    def receipts(self) -> tp.List[OrderReceipt]:
        """Latest receipt of every original order known to the ledger."""
        with self._lock:
            result: tp.List[OrderReceipt] = []
            for runs in self._all_runs.values():
                latest = runs[-1]
                result.append(latest.receipt or self._build_receipt(latest))
            return result

    def receipt(self, order_id: tp.Any) -> OrderReceipt:
        """Latest receipt for ``order_id`` (its most recent attempt)."""
        with self._lock:
            runs = self._all_runs.get(order_id)
            if not runs:
                raise KeyError(f"No handoff receipt for order {order_id!r}")
            latest = runs[-1]
            return latest.receipt or self._build_receipt(latest)

    def history(self, order_id: tp.Any) -> tp.List[OrderReceipt]:
        """All attempt receipts for ``order_id``, oldest first."""
        with self._lock:
            runs = self._all_runs.get(order_id, [])
            return [run.receipt or self._build_receipt(run) for run in runs]

    def rows(self, order_id: tp.Any) -> tp.List[RowHandoff]:
        """Rows actually handed downstream for the latest attempt of an order."""
        return self.receipt(order_id).rows

    @property
    def completed_orders(self) -> tp.List[OrderReceipt]:
        return [r for r in self.receipts() if r.is_completed]

    @property
    def failed_orders(self) -> tp.List[OrderReceipt]:
        return [r for r in self.receipts() if r.is_failed]

    @property
    def cancelled_orders(self) -> tp.List[OrderReceipt]:
        return [r for r in self.receipts() if r.is_cancelled]

    @property
    def delivered_identities(self) -> tp.Set[tp.Tuple[tp.Any, tp.Any]]:
        """All ``(order_id, line_no)`` identities ever handed downstream."""
        with self._lock:
            identities: tp.Set[tp.Tuple[tp.Any, tp.Any]] = set()
            for runs in self._all_runs.values():
                for run in runs:
                    identities.update(run.delivered_keys)
            return identities

    def reconcile(self, order_id: tp.Any) -> Reconciliation:
        """
        Reconcile a redo of ``order_id`` against its earlier attempts.

        The latest attempt is the current redo; identities delivered in any
        earlier attempt are the prior handoffs. ``matched`` are stable row
        identities present in both, ``new_rows`` are identities received only
        in the redo and can be counted separately.
        """
        with self._lock:
            runs = self._all_runs.get(order_id, [])
            receipts = [run.receipt or self._build_receipt(run) for run in runs]

            if not receipts:
                return Reconciliation(
                    order_id=order_id,
                    attempts=0,
                    prior_identities=[],
                    current_identities=[],
                    matched=[],
                    new_rows=[],
                    per_attempt=[],
                )

            current = receipts[-1]
            current_identities = [
                (order_id, line_no) for line_no in current.delivered_line_nos
            ]
            prior_identities: tp.List[tp.Tuple[tp.Any, tp.Any]] = []
            prior_set: tp.Set[tp.Tuple[tp.Any, tp.Any]] = set()
            for receipt in receipts[:-1]:
                for line_no in receipt.delivered_line_nos:
                    key = (order_id, line_no)
                    if key not in prior_set:
                        prior_set.add(key)
                        prior_identities.append(key)

            current_set = set(current_identities)
            matched: tp.List[tp.Tuple[tp.Any, tp.Any]] = []
            new_rows: tp.List[tp.Tuple[tp.Any, tp.Any]] = []
            seen_current: tp.Set[tp.Tuple[tp.Any, tp.Any]] = set()
            for key in current_identities:
                if key in seen_current:
                    continue
                seen_current.add(key)
                if key in prior_set:
                    matched.append(key)
                else:
                    new_rows.append(key)

            return Reconciliation(
                order_id=order_id,
                attempts=len(receipts),
                prior_identities=prior_identities,
                current_identities=current_identities,
                matched=matched,
                new_rows=new_rows,
                per_attempt=receipts,
            )

    def summary(self) -> tp.Dict[str, int]:
        receipts = self.receipts()
        return {
            "orders": len(receipts),
            "completed": sum(r.is_completed for r in receipts),
            "failed": sum(r.is_failed for r in receipts),
            "cancelled": sum(r.is_cancelled for r in receipts),
            "rows_delivered": sum(r.delivered_count for r in receipts),
        }

    def report(self) -> tp.Dict[str, tp.Any]:
        """JSON-serializable snapshot of the whole handoff view."""
        with self._lock:
            return {
                "attempt": self._attempt,
                "run_id": self._run_id,
                "summary": self.summary(),
                "orders": [receipt.to_dict() for receipt in self.receipts()],
            }

    def __repr__(self) -> str:
        summary = self.summary()
        return (
            "HandoffLedger("
            f"attempt={self._attempt}, orders={summary['orders']}, "
            f"completed={summary['completed']}, failed={summary['failed']}, "
            f"cancelled={summary['cancelled']}, rows_delivered={summary['rows_delivered']})"
        )

    # -- optional consumer-side tap for stages not built with handoff= --------

    async def tap_async_iterable(
        self, aiter: tp.AsyncIterable[T]
    ) -> tp.AsyncIterator[T]:
        """
        Wrap any async iterable/stage and record every yielded row as a
        consumer-side handoff. This is a lighter view than passing
        ``handoff=`` to :func:`pypeln.task.flat_map`; producer lifecycle
        receipts (zero-row orders, reader failures) require the integrated
        hook.
        """
        async for item in aiter:
            self.note_delivered_element(item)
            yield item

    def watch(self, stage: tp.Any) -> tp.AsyncIterator[tp.Any]:
        """Return a tapped async iterator over ``stage`` (see :meth:`tap_async_iterable`)."""
        return self.tap_async_iterable(stage.__aiter__())


# The "view" name emphasizes the read-only projection of the same account;
# both names refer to the same implementation.
HandoffView = HandoffLedger
HandoffTracker = HandoffLedger
HandoffRecorder = HandoffLedger
HandoffBook = HandoffLedger


def handoff_view(
    *,
    order_id: tp.Optional[tp.Union[str, tp.Callable[[tp.Any], tp.Any]]] = None,
    line_no: tp.Optional[tp.Union[str, tp.Callable[[tp.Any], tp.Any]]] = None,
    ledger: tp.Optional[HandoffLedger] = None,
    run_id: tp.Optional[str] = None,
) -> HandoffLedger:
    """
    Create (or return) a :class:`HandoffLedger` / handoff view.

    This is the recommended constructor for the optional handoff view::

        view = pl.task.handoff_view(order_id="order_id", line_no="line_no")
        stage = pl.task.flat_map(read_rows, orders, workers=3, handoff=view)
        async for row in stage:
            ...
        receipts = view.receipts()
    """
    if ledger is not None:
        return ledger
    return HandoffLedger(order_id=order_id, line_no=line_no, run_id=run_id)


def handoff_flat_map(
    f: tp.Callable[..., tp.Any],
    stage: tp.Union[tp.Any, pypeln_utils.Undefined] = pypeln_utils.UNDEFINED,
    *,
    order_id: tp.Optional[tp.Union[str, tp.Callable[[tp.Any], tp.Any]]] = None,
    line_no: tp.Optional[tp.Union[str, tp.Callable[[tp.Any], tp.Any]]] = None,
    ledger: tp.Optional[HandoffLedger] = None,
    **flat_map_kwargs: tp.Any,
) -> tp.Any:
    """
    Convenience wrapper around :func:`pypeln.task.flat_map` that attaches a
    handoff view.

    Returns the configured ``Stage``; the ledger is available as
    ``stage.handoff`` (or pass an existing ``ledger``). All other keyword
    arguments are forwarded to ``flat_map`` (``workers``, ``maxsize``, ...).
    """
    from .api.flat_map import flat_map

    view = handoff_view(order_id=order_id, line_no=line_no, ledger=ledger)
    return flat_map(f, stage, handoff=view, **flat_map_kwargs)
