"""Independent per-work-order settlement core.

The :class:`ReceivingStation` is the heart of the receiving station.  It owns:

* a **bounded hot active window** (default 128 formal work orders); every
  registered order lives in memory only while ``registered`` / ``in_progress``;
  delivery or withdrawal evicts it immediately and it moves to the durable
  :class:`~receiving_station.history.HistoryStore`;
* the **state separation** demanded by the scenario: a withdrawal
  (``withdrawn``), the receipts confirmed before it (``applied`` stage links),
  and old receipts arriving afterwards (``late_after_withdrawal``) are distinct
  dispositions and never resurrect a withdrawn order;
* **stable-identity idempotency**: replay of the same receipt id is a duplicate
  and re-sending the same work order neither consumes a new slot nor re-runs
  confirmed stages;
* **per-order completion**: an order is delivered exactly once when every
  declared stage of every item has a real confirmed receipt, with the item /
  stage order and the true source of each confirmation preserved in the
  delivery trace.

Concurrency: every public mutation takes the station re-entrant lock; the
SQLite ledger has its own lock.  Hook calls and subscriber fan-out are
isolated per observer (exceptions are swallowed, bounded queues use
put_nowait) so a slow or disconnected observer cannot block settlement.
"""

from __future__ import annotations

import dataclasses
import json
import queue
import threading
import time
import typing as tp

from .domain import (
    ACTIVE_STATUSES,
    MAX_ACTIVE_ORDERS,
    ActiveWindowFull,
    DeliveredItem,
    Delivery,
    OrderStatus,
    OrderView,
    Receipt,
    ReceiptDisposition,
    ReceiptResult,
    RegistrationKind,
    RegistrationResult,
    StageConfirmation,
    StationError,
    UnknownOrderError,
    WithdrawalResult,
    WorkOrder,
    coerce_order,
    coerce_receipt,
)
from .history import HistoryStore

Hook = tp.Callable[..., None]


@dataclasses.dataclass
class _OrderState:
    order: WorkOrder
    status: OrderStatus
    created_at: float
    updated_at: float
    sequence_index: dict[tuple[str, str], int]
    confirmed: dict[tuple[str, str], StageConfirmation] = dataclasses.field(default_factory=dict)
    delivery_id: tp.Optional[str] = None


class ReceivingStation:
    def __init__(
        self,
        max_active_orders: int = MAX_ACTIVE_ORDERS,
        *,
        history: tp.Optional[HistoryStore] = None,
        history_path: tp.Optional[str] = None,
        clock: tp.Callable[[], float] = time.time,
        on_register: tp.Optional[Hook] = None,
        on_receipt: tp.Optional[Hook] = None,
        on_delivery: tp.Optional[Hook] = None,
        on_withdraw: tp.Optional[Hook] = None,
        on_late: tp.Optional[Hook] = None,
    ) -> None:
        if int(max_active_orders) < 1:
            raise ValueError("max_active_orders must be >= 1")
        self.max_active_orders = int(max_active_orders)
        self.clock = clock
        self._owns_history = history is None
        if history is not None:
            self.history = history
        elif history_path is not None:
            self.history = HistoryStore(history_path, clock=clock)
        else:
            self.history = HistoryStore.temporary(clock=clock)

        self._lock = threading.RLock()
        self._active: dict[str, _OrderState] = {}
        self._subscribers: list["queue.Queue[dict[str, tp.Any]]"] = []
        self._hooks: dict[str, tp.Optional[Hook]] = {
            "register": on_register,
            "receipt": on_receipt,
            "delivery": on_delivery,
            "withdraw": on_withdraw,
            "late": on_late,
        }
        self._recover_active()

    # -- lifecycle ------------------------------------------------------------

    def close(self) -> None:
        if self._owns_history:
            self.history.close()

    def __enter__(self) -> "ReceivingStation":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _recover_active(self) -> None:
        """Rebuild hot state for active rows found in a reused history store."""
        for order_id in self.history.list_order_ids():
            row = self.history.get_order_row(order_id)
            if row is None or OrderStatus(row["status"]) not in ACTIVE_STATUSES:
                continue
            self._active[order_id] = self._state_from_row(row)

    def _state_from_row(self, row: dict[str, tp.Any]) -> _OrderState:
        order = WorkOrder.coerce(json.loads(row["spec_json"]))
        sequence_index = {
            (item.item_id, stage.stage_id): index
            for index, (item, stage) in enumerate(order.ordered_chain())
        }
        state = _OrderState(
            order=order,
            status=OrderStatus(row["status"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            sequence_index=sequence_index,
        )
        for confirmation in self.history.confirmed_stages(order.order_id):
            state.confirmed[(confirmation.item_id, confirmation.stage_id)] = confirmation
        return state

    # -- subscriber bus (user disconnect safe) --------------------------------

    def subscribe(self, maxsize: int = 0) -> "queue.Queue[dict[str, tp.Any]]":
        q: "queue.Queue[dict[str, tp.Any]]" = queue.Queue(maxsize=maxsize)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue[dict[str, tp.Any]]") -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _publish(self, notifications: list[tuple[str, tp.Any]]) -> None:
        for hook_name, payload in notifications:
            hook = self._hooks.get(hook_name)
            if hook is not None:
                try:
                    hook(payload)
                except Exception:
                    # Observers must never break settlement.
                    pass
            if not self._subscribers:
                continue
            message = {"kind": hook_name, "payload": payload, "ts": self.clock()}
            for q in list(self._subscribers):
                try:
                    q.put_nowait(message)
                except queue.Full:
                    # Bounded slow subscriber: drop fan-out rather than block the
                    # settlement thread; durable history remains the source of truth.
                    pass

    # -- reads ----------------------------------------------------------------

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def active_order_ids(self) -> list[str]:
        with self._lock:
            return list(self._active.keys())

    def active_orders(self) -> list[OrderView]:
        with self._lock:
            return [self._view(state) for state in self._active.values()]

    def get_work_order(self, order_id: str) -> tp.Optional[WorkOrder]:
        with self._lock:
            state = self._active.get(order_id)
            if state is not None:
                return state.order
        return self.history.get_work_order(order_id)

    def get_order(self, order_id: str) -> tp.Optional[OrderView]:
        with self._lock:
            state = self._active.get(order_id)
            if state is not None:
                return self._view(state)
            row = self.history.get_order_row(order_id)
            if row is None:
                return None
            return self._view_from_row(row)

    def get_delivery(self, order_id: str) -> tp.Optional[dict[str, tp.Any]]:
        row = self.history.get_delivery(order_id)
        if row is None:
            return None
        return json.loads(row["payload_json"])

    def is_stage_confirmed(self, order_id: str, item_id: str, stage_id: str) -> bool:
        with self._lock:
            state = self._active.get(order_id)
            if state is not None and (item_id, stage_id) in state.confirmed:
                return True
        return self.history.is_stage_confirmed(order_id, item_id, stage_id)

    def stage_confirmation(
        self, order_id: str, item_id: str, stage_id: str
    ) -> tp.Optional[StageConfirmation]:
        with self._lock:
            state = self._active.get(order_id)
            if state is not None:
                confirmation = state.confirmed.get((item_id, stage_id))
                if confirmation is not None:
                    return confirmation
        for confirmation in self.history.confirmed_stages(order_id):
            if confirmation.item_id == item_id and confirmation.stage_id == stage_id:
                return confirmation
        return None

    def _view(self, state: _OrderState) -> OrderView:
        return OrderView(
            order_id=state.order.order_id,
            status=state.status,
            order=state.order,
            confirmed=dict(state.confirmed),
            created_at=state.created_at,
            updated_at=state.updated_at,
            delivery_id=state.delivery_id,
        )

    def _view_from_row(self, row: dict[str, tp.Any]) -> OrderView:
        order = WorkOrder.coerce(json.loads(row["spec_json"]))
        confirmed = self.history.confirmed_map(order.order_id)
        delivery_row = self.history.get_delivery(order.order_id)
        return OrderView(
            order_id=order.order_id,
            status=OrderStatus(row["status"]),
            order=order,
            confirmed=confirmed,
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            delivery_id=delivery_row["delivery_id"] if delivery_row else None,
        )

    def _confirmed_list(self, state: _OrderState) -> list[StageConfirmation]:
        return [state.confirmed[key] for key in sorted(
            state.confirmed, key=lambda k: state.sequence_index.get(k, 1 << 30)
        )]

    def _missing(self, state: _OrderState) -> list[tuple[str, str]]:
        return [key for key in state.order.all_stage_keys() if key not in state.confirmed]

    # -- registration ---------------------------------------------------------

    def register(self, order: tp.Union[WorkOrder, tp.Mapping[str, tp.Any]]) -> RegistrationResult:
        work_order = coerce_order(order)
        notifications: list[tuple[str, tp.Any]] = []
        with self._lock:
            existing = self._active.get(work_order.order_id)
            if existing is not None:
                if self._spec_signature(existing.order) == self._spec_signature(work_order):
                    return RegistrationResult(existing.order, RegistrationKind.REPLAY_ACTIVE, len(self._active))
                raise StationError(
                    f"order id {work_order.order_id!r} reused with a different stage specification"
                )

            row = self.history.get_order_row(work_order.order_id)
            if row is not None:
                status = OrderStatus(row["status"])
                stored = WorkOrder.coerce(json.loads(row["spec_json"]))
                if status in (OrderStatus.DELIVERED, OrderStatus.WITHDRAWN):
                    # Re-sending a closed order must not reopen it or take a slot.
                    return RegistrationResult(stored, RegistrationKind.REPLAY_CLOSED, len(self._active))
                state = self._state_from_row(row)
                self._active[work_order.order_id] = state
                return RegistrationResult(state.order, RegistrationKind.REPLAY_ACTIVE, len(self._active))

            if len(self._active) >= self.max_active_orders:
                self.history.event(
                    "active_window_full",
                    work_order.order_id,
                    {"limit": self.max_active_orders, "active_count": len(self._active)},
                )
                raise ActiveWindowFull(self.max_active_orders, len(self._active))

            self.history.upsert_order(work_order, OrderStatus.REGISTERED)
            self.history.event(
                "order_registered",
                work_order.order_id,
                {
                    "items": len(work_order.items),
                    "stages": len(work_order.stage_keys()),
                    "stage_keys": [f"{i}:{s}" for i, s in work_order.stage_keys()],
                },
            )
            state = _OrderState(
                order=work_order,
                status=OrderStatus.REGISTERED,
                created_at=self.clock(),
                updated_at=self.clock(),
                sequence_index={
                    (item.item_id, stage.stage_id): index
                    for index, (item, stage) in enumerate(work_order.ordered_chain())
                },
            )
            self._active[work_order.order_id] = state
            result = RegistrationResult(work_order, RegistrationKind.CREATED, len(self._active))
            notifications.append(("register", result))
        self._publish(notifications)
        return result

    @staticmethod
    def _spec_signature(order: WorkOrder) -> tuple[tuple[tuple[str, tuple[str, ...], tp.Optional[str]], ...], ...]:
        return tuple(
            (
                item.item_id,
                tuple((stage.stage_id, stage.depends_on, stage.source_id) for stage in item.stages),
            )
            for item in order.items
        )

    # -- receipt ingestion / settlement --------------------------------------

    def submit_receipt(self, receipt: tp.Union[Receipt, tp.Mapping[str, tp.Any]]) -> ReceiptResult:
        parsed = coerce_receipt(receipt)
        if parsed.arrived_at is None:
            parsed = dataclasses.replace(parsed, arrived_at=self.clock())

        notifications: list[tuple[str, tp.Any]] = []
        with self._lock:
            # Stable receipt identity: exact replay is a no-op.
            if self.history.receipt_exists(parsed.receipt_id):
                row = self.history.get_receipt(parsed.receipt_id)
                result = self._replay_result(parsed, row)
                notifications.append(("receipt", result))
                self._publish(notifications)
                return result

            state = self._active.get(parsed.order_id)
            row = None if state is not None else self.history.get_order_row(parsed.order_id)

            if state is None and row is None:
                self.history.record_receipt(parsed, ReceiptDisposition.UNKNOWN_ORDER)
                self.history.event(
                    "receipt_unknown_order",
                    parsed.order_id,
                    {"receipt_id": parsed.receipt_id, "stage_id": parsed.stage_id},
                )
                result = ReceiptResult(
                    receipt=parsed,
                    disposition=ReceiptDisposition.UNKNOWN_ORDER,
                    order_status=None,
                    detail="receipt for an order that was never registered",
                )
                notifications.append(("receipt", result))
                self._publish(notifications)
                return result

            if state is None:
                status = OrderStatus(row["status"])  # type: ignore[union-attr]
                if status is OrderStatus.WITHDRAWN:
                    return self._handle_late_after_withdrawal(parsed, row, notifications)
                if status is OrderStatus.DELIVERED:
                    self.history.record_receipt(parsed, ReceiptDisposition.CLOSED_ORDER)
                    self.history.event(
                        "receipt_closed_order",
                        parsed.order_id,
                        {"receipt_id": parsed.receipt_id, "stage_id": parsed.stage_id},
                    )
                    confirmed = self.history.confirmed_stages(parsed.order_id)
                    view = self._view_from_row(row)  # type: ignore[arg-type]
                    result = ReceiptResult(
                        receipt=parsed,
                        disposition=ReceiptDisposition.CLOSED_ORDER,
                        order_status=OrderStatus.DELIVERED,
                        confirmed=confirmed,
                        missing=view.missing_keys,
                        delivery=self._delivery_object(parsed.order_id),
                        detail="receipt arrived after the order was delivered",
                    )
                    notifications.append(("receipt", result))
                    self._publish(notifications)
                    return result
                # Active row whose hot state was lost (store reopened): recover.
                state = self._state_from_row(row)  # type: ignore[arg-type]
                self._active[parsed.order_id] = state

            return self._settle_active(parsed, state, notifications)

    def submit_receipts(
        self, receipts: tp.Iterable[tp.Union[Receipt, tp.Mapping[str, tp.Any]]]
    ) -> list[ReceiptResult]:
        return [self.submit_receipt(receipt) for receipt in receipts]

    def _replay_result(self, parsed: Receipt, row: dict[str, tp.Any]) -> ReceiptResult:
        disposition = ReceiptDisposition(row["disposition"])
        order_id = parsed.order_id
        view = self.get_order(order_id)
        status = view.status if view is not None else None
        confirmed = [c for c in (view.confirmed.values() if view else self.history.confirmed_stages(order_id))]
        missing = view.missing_keys if view else []
        delivery = self._delivery_object(order_id)
        return ReceiptResult(
            receipt=parsed,
            disposition=ReceiptDisposition.DUPLICATE_RECEIPT,
            order_status=status,
            confirmed=self._sorted_confirmations(confirmed),
            missing=missing,
            delivery=delivery,
            detail=f"receipt id {parsed.receipt_id} already recorded as {disposition.value}",
        )

    @staticmethod
    def _sorted_confirmations(confirmations: list[StageConfirmation]) -> list[StageConfirmation]:
        return sorted(confirmations, key=lambda c: (c.confirmed_at, c.sequence, c.item_id, c.stage_id))

    def _handle_late_after_withdrawal(
        self,
        parsed: Receipt,
        row: dict[str, tp.Any],
        notifications: list[tuple[str, tp.Any]],
    ) -> ReceiptResult:
        self.history.record_receipt(parsed, ReceiptDisposition.LATE_AFTER_WITHDRAWAL)
        self.history.event(
            "receipt_late_after_withdrawal",
            parsed.order_id,
            {
                "receipt_id": parsed.receipt_id,
                "item_id": parsed.item_id,
                "stage_id": parsed.stage_id,
                "source_id": parsed.source_id,
            },
        )
        order = WorkOrder.coerce(json.loads(row["spec_json"]))
        confirmed = self.history.confirmed_stages(parsed.order_id)
        confirmed_map = {(c.item_id, c.stage_id): c for c in confirmed}
        missing = [key for key in order.all_stage_keys() if key not in confirmed_map]
        result = ReceiptResult(
            receipt=parsed,
            disposition=ReceiptDisposition.LATE_AFTER_WITHDRAWAL,
            order_status=OrderStatus.WITHDRAWN,
            confirmed=confirmed,
            missing=missing,
            detail="receipt arrived after withdrawal; kept as history and does not reactivate the order",
        )
        notifications.append(("receipt", result))
        notifications.append(("late", result))
        self._publish(notifications)
        return result

    def _settle_active(
        self,
        parsed: Receipt,
        state: _OrderState,
        notifications: list[tuple[str, tp.Any]],
    ) -> ReceiptResult:
        order = state.order
        stage_spec = order.find_stage(parsed.item_id, parsed.stage_id)
        if stage_spec is None:
            self.history.record_receipt(parsed, ReceiptDisposition.UNKNOWN_STAGE)
            self.history.event(
                "receipt_unknown_stage",
                parsed.order_id,
                {"receipt_id": parsed.receipt_id, "item_id": parsed.item_id, "stage_id": parsed.stage_id},
            )
            result = ReceiptResult(
                receipt=parsed,
                disposition=ReceiptDisposition.UNKNOWN_STAGE,
                order_status=state.status,
                confirmed=self._confirmed_list(state),
                missing=self._missing(state),
                detail="stage is not declared on this work order item",
            )
            notifications.append(("receipt", result))
            self._publish(notifications)
            return result

        key = (parsed.item_id, parsed.stage_id)
        if not parsed.valid:
            self.history.record_receipt(parsed, ReceiptDisposition.INVALID)
            self.history.event(
                "receipt_invalid",
                parsed.order_id,
                {"receipt_id": parsed.receipt_id, "stage_id": parsed.stage_id, "payload": parsed.payload},
            )
            result = ReceiptResult(
                receipt=parsed,
                disposition=ReceiptDisposition.INVALID,
                order_status=state.status,
                confirmed=self._confirmed_list(state),
                missing=self._missing(state),
                detail="invalid receipt does not confirm the stage",
            )
            notifications.append(("receipt", result))
            self._publish(notifications)
            return result

        if key in state.confirmed or self.history.is_stage_confirmed(parsed.order_id, *key):
            self.history.record_receipt(parsed, ReceiptDisposition.DUPLICATE_STAGE)
            self.history.event(
                "receipt_duplicate_stage",
                parsed.order_id,
                {"receipt_id": parsed.receipt_id, "stage_key": f"{parsed.item_id}:{parsed.stage_id}"},
            )
            delivery = self._maybe_deliver(state, notifications, force=False)
            result = ReceiptResult(
                receipt=parsed,
                disposition=ReceiptDisposition.DUPLICATE_STAGE,
                order_status=state.status,
                confirmed=self._confirmed_list(state),
                missing=self._missing(state) if delivery is None else [],
                delivery=delivery,
                detail="stage already confirmed; the confirmed stage is not re-run",
            )
            notifications.append(("receipt", result))
            self._publish(notifications)
            return result

        sequence = state.sequence_index.get(key, len(state.confirmed))
        confirmation = StageConfirmation(
            item_id=parsed.item_id,
            stage_id=parsed.stage_id,
            receipt_id=parsed.receipt_id,
            source_id=parsed.source_id,
            sequence=sequence,
            confirmed_at=self.clock(),
        )
        inserted = self.history.confirm_stage(parsed.order_id, confirmation)
        if not inserted:
            self.history.record_receipt(parsed, ReceiptDisposition.DUPLICATE_STAGE)
            result = ReceiptResult(
                receipt=parsed,
                disposition=ReceiptDisposition.DUPLICATE_STAGE,
                order_status=state.status,
                confirmed=self._confirmed_list(state),
                missing=self._missing(state),
            )
            notifications.append(("receipt", result))
            self._publish(notifications)
            return result

        state.confirmed[key] = confirmation
        state.status = OrderStatus.IN_PROGRESS
        state.updated_at = self.clock()
        self.history.set_order_status(parsed.order_id, OrderStatus.IN_PROGRESS)
        self.history.record_receipt(parsed, ReceiptDisposition.APPLIED)
        self.history.event(
            "receipt_applied",
            parsed.order_id,
            {
                "receipt_id": parsed.receipt_id,
                "item_id": parsed.item_id,
                "stage_id": parsed.stage_id,
                "source_id": parsed.source_id,
                "sequence": sequence,
            },
        )

        delivery = self._maybe_deliver(state, notifications, force=True)
        if delivery is not None:
            result_status = OrderStatus.DELIVERED
        else:
            result_status = OrderStatus.IN_PROGRESS
        result = ReceiptResult(
            receipt=parsed,
            disposition=ReceiptDisposition.APPLIED,
            order_status=result_status,
            confirmed=self._confirmed_list(state),
            missing=self._missing(state) if delivery is None else [],
            delivery=delivery,
            detail="all stages confirmed; order delivered" if delivery else "stage confirmed; waiting for remaining stages",
        )
        notifications.append(("receipt", result))
        self._publish(notifications)
        return result

    def _maybe_deliver(
        self,
        state: _OrderState,
        notifications: list[tuple[str, tp.Any]],
        *,
        force: bool,
    ) -> tp.Optional[Delivery]:
        if not state.order.all_stage_keys().issubset(state.confirmed.keys()):
            return None
        delivery = self._build_delivery(state)
        saved = self.history.save_delivery(delivery)
        self.history.set_order_status(state.order.order_id, OrderStatus.DELIVERED)
        self.history.event(
            "order_delivered",
            state.order.order_id,
            {"delivery_id": delivery.delivery_id, "stage_count": delivery.stage_count},
        )
        state.status = OrderStatus.DELIVERED
        state.delivery_id = delivery.delivery_id
        self._active.pop(state.order.order_id, None)
        if saved:
            notifications.append(("delivery", delivery))
        return delivery

    def _build_delivery(self, state: _OrderState) -> Delivery:
        delivered_items = []
        for item in state.order.items:
            confirmations = tuple(
                state.confirmed[(item.item_id, stage.stage_id)] for stage in item.stages
            )
            delivered_items.append(
                DeliveredItem(item_id=item.item_id, stages=confirmations)
            )
        return Delivery(
            delivery_id=f"OUT-{state.order.order_id}",
            order_id=state.order.order_id,
            items=tuple(delivered_items),
            delivered_at=self.clock(),
        )

    def _delivery_object(self, order_id: str) -> tp.Optional[Delivery]:
        row = self.history.get_delivery(order_id)
        if row is None:
            return None
        payload = json.loads(row["payload_json"])

        return Delivery(
            delivery_id=payload["delivery_id"],
            order_id=payload["order_id"],
            delivered_at=payload["delivered_at"],
            items=tuple(
                DeliveredItem(
                    item_id=item["item_id"],
                    stages=tuple(
                        StageConfirmation(
                            item_id=c["item_id"],
                            stage_id=c["stage_id"],
                            receipt_id=c["receipt_id"],
                            source_id=c["source_id"],
                            sequence=c["sequence"],
                            confirmed_at=c["confirmed_at"],
                        )
                        for c in item["stages"]
                    ),
                )
                for item in payload["items"]
            ),
        )

    # -- withdrawal -----------------------------------------------------------

    def cancel_order(self, order_id: str, reason: str = "user_withdrawal") -> WithdrawalResult:
        notifications: list[tuple[str, tp.Any]] = []
        with self._lock:
            state = self._active.pop(order_id, None)
            if state is not None:
                withdrawn_at = self.clock()
                self.history.set_order_status(order_id, OrderStatus.WITHDRAWN)
                self.history.event(
                    "order_withdrawn",
                    order_id,
                    {
                        "reason": reason,
                        "confirmed_stage_keys": [f"{i}:{s}" for i, s in state.confirmed],
                    },
                )
                result = WithdrawalResult(
                    order_id=order_id,
                    changed=True,
                    status=OrderStatus.WITHDRAWN,
                    released_slot=True,
                    confirmed_stages=self._confirmed_list(state),
                    reason=reason,
                    withdrawn_at=withdrawn_at,
                )
                notifications.append(("withdraw", result))
                self._publish(notifications)
                return result

            row = self.history.get_order_row(order_id)
            if row is None:
                raise UnknownOrderError(order_id)
            status = OrderStatus(row["status"])
            confirmed = self.history.confirmed_stages(order_id)
            if status is OrderStatus.WITHDRAWN:
                return WithdrawalResult(
                    order_id=order_id,
                    changed=False,
                    status=OrderStatus.WITHDRAWN,
                    released_slot=False,
                    confirmed_stages=confirmed,
                    reason=reason,
                    already_closed=True,
                )
            if status is OrderStatus.DELIVERED:
                return WithdrawalResult(
                    order_id=order_id,
                    changed=False,
                    status=OrderStatus.DELIVERED,
                    released_slot=False,
                    confirmed_stages=confirmed,
                    reason=reason,
                    already_closed=True,
                )
            # Active row absent from the hot window (e.g. recovered then evicted
            # by another path): withdraw durably and free the slot accounting.
            self.history.set_order_status(order_id, OrderStatus.WITHDRAWN)
            self.history.event("order_withdrawn", order_id, {"reason": reason, "recovered": True})
            result = WithdrawalResult(
                order_id=order_id,
                changed=True,
                status=OrderStatus.WITHDRAWN,
                released_slot=True,
                confirmed_stages=confirmed,
                reason=reason,
                withdrawn_at=self.clock(),
            )
            notifications.append(("withdraw", result))
            self._publish(notifications)
            return result

    def withdraw_order(self, order_id: str, reason: str = "user_withdrawal") -> WithdrawalResult:
        """Alias for :meth:`cancel_order` (撤回)."""
        return self.cancel_order(order_id, reason=reason)

    # -- convenience ----------------------------------------------------------

    def settle(self, order: tp.Union[WorkOrder, tp.Mapping[str, tp.Any]], receipts: tp.Iterable[Receipt]) -> list[ReceiptResult]:
        """Register an order and feed receipts in order; returns all results."""
        self.register(order)
        return self.submit_receipts(receipts)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ReceivingStation active={self.active_count}/{self.max_active_orders} history={self.history.counts()}>"
