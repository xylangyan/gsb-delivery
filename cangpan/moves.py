"""Cross-table moves governed by dual table signatures on one batch number.

A move order names one batch number, one stable object identity and the actual
source/target tables.  Both tables must sign the same batch.  A single
signature leaves the order ``in_transit`` and changes nothing visible: the
public read table and the official provenance still point at the old catalog
version.  A rejection/return sets ``returned``.  Only when both approvals are
present does one atomic catalog commit relocate the object and the order
become ``formal``.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from .catalog import TOMBSTONE
from .errors import InvalidMoveTransition, SignatureError, UnknownBatchError, UnknownTableError
from .model import (
    MoveOrder,
    MoveState,
    SignDecision,
    Signature,
    normalize_decision,
    normalize_role,
)
from .paths import parse_path


class MoveRegistry:
    def __init__(self, system: Any = None, clock: Any = time.time):
        self._system = system
        self._clock = clock
        self._orders: Dict[str, MoveOrder] = {}
        self._counter = 0

    def bind(self, system: Any) -> None:
        self._system = system

    # -- creation ---------------------------------------------------------

    def request(
        self,
        object_id: str,
        source_table: str,
        target_table: str,
        batch_no: str,
        *,
        source_path: Any = None,
        target_path: Any = None,
        move_id: Optional[str] = None,
        created_by: Optional[str] = None,
    ) -> MoveOrder:
        if self._system is None:
            raise RuntimeError("MoveRegistry is not bound to a CangpanSystem")

        obj = self._system.get_object(object_id)
        catalog = self._system.catalog
        if not catalog.has_table(source_table):
            raise UnknownTableError(f"source table {source_table!r} is not registered")
        if not catalog.has_table(target_table):
            raise UnknownTableError(f"target table {target_table!r} is not registered")
        if source_table == target_table:
            raise SignatureError("a cross-table move requires distinct source and target tables")
        batch_key = str(batch_no)
        if batch_key in self._orders:
            raise SignatureError(f"batch number {batch_no!r} already has a move order")

        source_segments = self._coerce_segments(source_path)
        if source_segments is None and obj.location is not None and obj.location.table == source_table:
            source_segments = list(obj.location.segments)

        target_segments = self._coerce_segments(target_path)

        self._counter += 1
        order = MoveOrder(
            batch_no=str(batch_no),
            object_id=obj.object_id,
            source_table=str(source_table),
            target_table=str(target_table),
            status=MoveState.IN_TRANSIT.value,
            source_path=source_segments,
            target_path=target_segments,
            created_version=catalog.version,
            created_at=self._clock(),
            updated_at=self._clock(),
            id=move_id or f"MOVE-{self._counter:04d}",
        )
        self._orders[order.batch_no] = order
        self._system.ledger.record_event(
            "move_requested",
            obj.object_id,
            version=catalog.version,
            batch_no=order.batch_no,
            from_location={"table": source_table, "path": source_segments or []},
            to_location={"table": target_table, "path": target_segments or []},
            detail={"move_id": order.id, "created_by": created_by},
        )
        return order

    # -- signing ----------------------------------------------------------

    def sign(
        self,
        batch_no: str,
        role: Any = None,
        *,
        table: Optional[str] = None,
        signer: Optional[str] = None,
        decision: Any = SignDecision.APPROVED.value,
        note: str = "",
    ) -> MoveOrder:
        order = self.get(batch_no)
        if order.status == MoveState.FORMAL.value:
            raise InvalidMoveTransition(f"batch {batch_no!r} is already formal")
        if order.status == MoveState.RETURNED.value:
            raise InvalidMoveTransition(f"batch {batch_no!r} has been returned")

        if role is None and table is not None:
            role = self._role_for_table(order, table)
        if role is None:
            raise SignatureError("a signature requires a role ('source' or 'target') or the table id")
        role_value = normalize_role(role)

        signing_table = table or (
            order.source_table if role_value == "source" else order.target_table
        )
        expected_table = order.source_table if role_value == "source" else order.target_table
        if str(signing_table) != str(expected_table):
            raise SignatureError(
                f"only the actual {role_value} table {expected_table!r} may sign batch "
                f"{batch_no!r}, got {signing_table!r}"
            )

        if order.signature_for(role_value) is not None:
            raise SignatureError(f"{role_value} table already signed batch {batch_no!r}")

        decision_value = normalize_decision(decision)
        signature = Signature(
            role=role_value,
            table=str(signing_table),
            batch_no=order.batch_no,
            decision=decision_value,
            signer=signer,
            version=self._system.catalog.version,
            timestamp=self._clock(),
            note=note,
        )
        order.signatures.append(signature)
        order.updated_at = self._clock()

        self._system.ledger.record_event(
            "batch_signed",
            order.object_id,
            version=signature.version,
            batch_no=order.batch_no,
            detail={
                "role": role_value,
                "table": signing_table,
                "decision": decision_value,
                "signer": signer,
            },
        )

        if decision_value in (SignDecision.REJECTED.value, SignDecision.RETURNED.value):
            order.status = MoveState.RETURNED.value
            order.rejection = signature.to_dict()
            self._system.ledger.record_event(
                "move_returned",
                order.object_id,
                version=self._system.catalog.version,
                batch_no=order.batch_no,
                detail={"role": role_value, "reason": note or decision_value},
            )
            return order

        order.status = MoveState.IN_TRANSIT.value
        if order.is_dual_signed:
            self._commit(order)
        return order

    def sign_source(self, batch_no: str, **kwargs: Any) -> MoveOrder:
        return self.sign(batch_no, role="source", **kwargs)

    def sign_target(self, batch_no: str, **kwargs: Any) -> MoveOrder:
        return self.sign(batch_no, role="target", **kwargs)

    def reject(self, batch_no: str, role: Any = "source", **kwargs: Any) -> MoveOrder:
        kwargs.setdefault("decision", SignDecision.REJECTED.value)
        return self.sign(batch_no, role, **kwargs)

    def return_move(self, batch_no: str, role: Any = "source", **kwargs: Any) -> MoveOrder:
        kwargs.setdefault("decision", SignDecision.RETURNED.value)
        return self.sign(batch_no, role, **kwargs)

    # -- commit -----------------------------------------------------------

    def _commit(self, order: MoveOrder) -> None:
        system = self._system
        catalog = system.catalog
        obj = system.get_object(order.object_id)

        source_segments = tuple(order.source_path or [])
        if not source_segments and obj.location is not None and obj.location.table == order.source_table:
            source_segments = tuple(obj.location.segments)
        if not source_segments:
            raise SignatureError(
                f"batch {order.batch_no!r} has no resolvable source slot for {obj.object_id!r}"
            )

        target_segments = tuple(order.target_path or [])
        target_style = "list"
        if not target_segments:
            target_segments, target_style = self._default_target_slot(
                order.target_table, obj.object_id
            )
        else:
            target_style = parse_path(order.target_path).style if order.target_path is not None else "list"

        record_document = obj.display_document()
        changes: List[Tuple[str, Any, Any]] = [
            (order.source_table, list(source_segments), TOMBSTONE),
            (order.target_table, list(target_segments), record_document),
        ]
        version = catalog.commit(
            changes,
            label="cross_table_move",
            detail={
                "batch_no": order.batch_no,
                "object_id": obj.object_id,
                "source_table": order.source_table,
                "target_table": order.target_table,
            },
        )

        from .model import Location

        old_location = obj.location.to_dict() if obj.location else None
        obj.location = Location(
            table=order.target_table,
            segments=tuple(target_segments),
            style=target_style,
        )
        obj.batch_no = order.batch_no
        obj.history.append(
            {
                "event": "moved",
                "batch_no": order.batch_no,
                "version": version,
                "from": old_location,
                "to": obj.location.to_dict(),
            }
        )

        order.status = MoveState.FORMAL.value
        order.committed_version = version
        order.updated_at = self._clock()

        system.ledger.record_event(
            "move_committed",
            obj.object_id,
            version=version,
            batch_no=order.batch_no,
            from_location={
                "table": order.source_table,
                "path": list(source_segments),
            },
            to_location=obj.location.to_dict(),
            detail={"move_id": order.id, "dual_signed": True},
        )

    def _default_target_slot(self, target_table: str, object_id: str) -> Tuple[Tuple[Any, ...], str]:
        catalog = self._system.catalog
        container_segments = ("items",)
        try:
            container = catalog.read(target_table, list(container_segments), default=None)
        except KeyError:
            container = None

        if isinstance(container, dict):
            return container_segments + (object_id,), "list"
        if isinstance(container, (list, tuple)):
            index = len(container)
            return container_segments + (index,), "list"
        return container_segments + (object_id,), "list"

    # -- queries ----------------------------------------------------------

    def get(self, batch_no: str) -> MoveOrder:
        try:
            return self._orders[str(batch_no)]
        except KeyError:
            raise UnknownBatchError(f"unknown move batch: {batch_no!r}") from None

    def status(self, batch_no: str) -> str:
        return self.get(batch_no).status

    def state(self, batch_no: str) -> str:
        return self.status(batch_no)

    def is_formal(self, batch_no: str) -> bool:
        return self.status(batch_no) == MoveState.FORMAL.value

    def is_in_transit(self, batch_no: str) -> bool:
        return self.status(batch_no) == MoveState.IN_TRANSIT.value

    def is_returned(self, batch_no: str) -> bool:
        return self.status(batch_no) == MoveState.RETURNED.value

    def all(self) -> List[MoveOrder]:
        return list(self._orders.values())

    def for_object(self, object_id: str) -> List[MoveOrder]:
        return [order for order in self._orders.values() if order.object_id == object_id]

    def _role_for_table(self, order: MoveOrder, table: str) -> str:
        if str(table) == order.source_table:
            return "source"
        if str(table) == order.target_table:
            return "target"
        raise SignatureError(
            f"table {table!r} is neither source {order.source_table!r} nor target "
            f"{order.target_table!r} for batch {order.batch_no!r}"
        )

    @staticmethod
    def _coerce_segments(path: Any) -> Optional[List[Any]]:
        if path is None:
            return None
        ref = parse_path(path)
        return list(ref.segments)

    def to_dict(self) -> Dict[str, Any]:
        return {"moves": [order.to_dict() for order in self.all()]}

    # -- verb aliases -----------------------------------------------------

    create = request
    request_move = request
    create_move = request
    start_move = request
    sign_move = sign
    add_signature = sign
    get_order = get
    order_status = status
    status_of = status
    batch_status = status
    list_moves = all
    moves_for_object = for_object
