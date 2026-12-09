"""Domain model for the GSB1109-PERSONAL-62400 receiving station.

The station receives original items (``原件``) attached to independent work
orders (``工单``).  Every work order declares the full set of inspection stages
(``阶段``) each item must pass and the internal precedence (``先后条件``)
between those stages.  Sources / cabinets (``来源`` / ``柜``) execute stages
sequentially and return stable stage receipts (``回条``).

All identities are stable strings:

* work order id  -> ``WorkOrder.order_id`` (e.g. ``"A"``, ``"WO-A"``)
* item id         -> ``ItemSpec.item_id``
* stage id        -> ``StageSpec.stage_id`` (unique inside an item)
* receipt id      -> ``Receipt.receipt_id`` (globally stable)
* delivery id     -> ``Delivery.delivery_id`` (one per settled order)

The module accepts both dataclass instances and plain mappings (including a
few Chinese key aliases from the scenario vocabulary) so probes and fixtures
can drive the station directly.
"""

from __future__ import annotations

import dataclasses
import enum
import time
import typing as tp
from collections import OrderedDict

T = tp.TypeVar("T")


# ---------------------------------------------------------------------------
# Enums / state vocabulary
# ---------------------------------------------------------------------------


class OrderStatus(str, enum.Enum):
    """Lifecycle of a formal work order inside the active window."""

    REGISTERED = "registered"    # 已登记，尚无有效回条
    IN_PROGRESS = "in_progress"  # 已有已确认阶段
    DELIVERED = "delivered"      # 全部阶段齐套，已出件结清（进入历史）
    WITHDRAWN = "withdrawn"      # 已撤回（进入历史，立即释放活跃名额）


ACTIVE_STATUSES: frozenset[OrderStatus] = frozenset(
    {OrderStatus.REGISTERED, OrderStatus.IN_PROGRESS}
)
CLOSED_STATUSES: frozenset[OrderStatus] = frozenset(
    {OrderStatus.DELIVERED, OrderStatus.WITHDRAWN}
)

MAX_ACTIVE_ORDERS = 128


class ReceiptDisposition(str, enum.Enum):
    """Where an incoming receipt lands in the separated state machine."""

    APPLIED = "applied"                                  # 有效回条，阶段确认
    DUPLICATE_RECEIPT = "duplicate_receipt"               # 同一回条身份重放
    DUPLICATE_STAGE = "duplicate_stage"                  # 该阶段已被确认
    INVALID = "invalid"                                  # 无效回条
    UNKNOWN_STAGE = "unknown_stage"                      # 不属于该工单的阶段
    UNKNOWN_ORDER = "unknown_order"                      # 从未登记的工单
    LATE_AFTER_WITHDRAWAL = "late_after_withdrawal"      # 撤回后才到的旧回条
    CLOSED_ORDER = "closed_order"                        # 工单已出件后到达


class RegistrationKind(str, enum.Enum):
    CREATED = "created"
    REPLAY_ACTIVE = "replay_active"      # 同一工单重发，活跃且规格一致
    REPLAY_CLOSED = "replay_closed"      # 已结清/撤回工单重发，不重新激活


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _as_str_tuple(value: tp.Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple, set)):
        return tuple(str(v) for v in value if v is not None)
    return (str(value),)


def _as_bool(value: tp.Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "ok", "有效", "是"}
    return bool(value)


def _pick(mapping: tp.Mapping[str, tp.Any], *keys: str, default: tp.Any = None) -> tp.Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _json_safe(value: tp.Any) -> tp.Any:
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, (tuple, list)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return value


# ---------------------------------------------------------------------------
# Work order / item / stage
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class StageSpec:
    """One inspection stage required for an item.

    ``depends_on`` lists stage ids that must be confirmed before this stage is
    dispatched.  When empty the stage follows the immediately preceding stage
    in declaration order (the default internal precedence chain).
    """

    stage_id: str
    name: tp.Optional[str] = None
    depends_on: tuple[str, ...] = ()
    source_id: tp.Optional[str] = None
    seq: tp.Optional[int] = None

    @classmethod
    def coerce(cls, value: tp.Any, *, index: int = 0, previous_id: tp.Optional[str] = None) -> "StageSpec":
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(stage_id=value, seq=index)
        if not isinstance(value, tp.Mapping):
            raise TypeError(f"cannot coerce stage spec from {type(value)!r}")
        stage_id = _pick(value, "stage_id", "stage", "id", "stageId", "阶段", "阶段号", "检验", "工序")
        if stage_id is None:
            raise ValueError(f"stage spec missing stable id: {value!r}")
        depends = _pick(
            value,
            "depends_on", "depends", "after", "requires", "prerequisites",
            "先后条件", "前置", "依赖",
            default=(),
        )
        depends_on = _as_str_tuple(depends)
        if not depends_on and previous_id is not None:
            depends_on = (previous_id,)
        source_id = _pick(value, "source_id", "source", "cabinet", "sourceId", "来源", "来源柜", "柜", "承办来源")
        seq = _pick(value, "seq", "order", "index", "sequence", "序号", "顺序")
        return cls(
            stage_id=str(stage_id),
            name=_pick(value, "name", "title", "名称", "阶段名"),
            depends_on=depends_on,
            source_id=(str(source_id) if source_id is not None else None),
            seq=(int(seq) if seq is not None else index),
        )

    def to_dict(self) -> dict[str, tp.Any]:
        return {
            "stage_id": self.stage_id,
            "name": self.name,
            "depends_on": list(self.depends_on),
            "source_id": self.source_id,
            "seq": self.seq,
        }


@dataclasses.dataclass(frozen=True)
class ItemSpec:
    """One original item (原件) inside a work order."""

    item_id: str
    stages: tuple[StageSpec, ...]

    @classmethod
    def coerce(cls, value: tp.Any, *, order_id: str) -> "ItemSpec":
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(item_id=value, stages=())
        if not isinstance(value, tp.Mapping):
            raise TypeError(f"cannot coerce item spec from {type(value)!r}")
        item_id = _pick(value, "item_id", "item", "id", "itemId", "件", "件号", "原件", "原件号", default=order_id)
        raw_stages = _pick(value, "stages", "stage_specs", "stage_list", "阶段", "检验", "工序", default=[])
        stage_ids: list[str] = []
        built: list[StageSpec] = []
        for i, stage in enumerate(raw_stages):
            spec = StageSpec.coerce(stage, index=i, previous_id=(stage_ids[-1] if stage_ids else None))
            built.append(spec)
            stage_ids.append(spec.stage_id)
        return cls(item_id=str(item_id), stages=tuple(built))

    @property
    def stage_ids(self) -> list[str]:
        return [stage.stage_id for stage in self.stages]

    def predecessor_map(self) -> "OrderedDict[str, tuple[str, ...]]":
        return OrderedDict((stage.stage_id, stage.depends_on) for stage in self.stages)

    def to_dict(self) -> dict[str, tp.Any]:
        return {"item_id": self.item_id, "stages": [s.to_dict() for s in self.stages]}


@dataclasses.dataclass
class WorkOrder:
    """An independent work order listing every required stage and precedence."""

    order_id: str
    items: tuple[ItemSpec, ...] = ()
    title: tp.Optional[str] = None
    metadata: dict[str, tp.Any] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.order_id or not isinstance(self.order_id, str):
            raise ValueError("WorkOrder.order_id must be a non-empty stable string")
        if not self.items:
            raise ValueError(f"work order {self.order_id!r} must declare at least one item/stage")
        keys = [key for item in self.items for key in self.stage_keys(item.item_id)]
        if len(keys) != len(set(keys)):
            raise ValueError(f"duplicate (item, stage) identity in work order {self.order_id!r}")

    @classmethod
    def create(
        cls,
        order_id: str,
        stages: tp.Iterable[tp.Any],
        *,
        item_id: tp.Optional[str] = None,
        title: tp.Optional[str] = None,
        metadata: tp.Optional[dict[str, tp.Any]] = None,
    ) -> "WorkOrder":
        """Convenience constructor for the common single-item order shape.

        ``stages`` may be stage ids (``["1", "2", "3"]``) or stage mappings /
        :class:`StageSpec` instances.  The single item defaults its id to the
        order id (the narrative's ``A`` / ``B`` orders are one original each).
        """
        stage_list = list(stages)
        ids: list[str] = []
        specs: list[StageSpec] = []
        for i, stage in enumerate(stage_list):
            spec = StageSpec.coerce(stage, index=i, previous_id=(ids[-1] if ids else None))
            specs.append(spec)
            ids.append(spec.stage_id)
        return cls(
            order_id=str(order_id),
            items=(ItemSpec(item_id=str(item_id or order_id), stages=tuple(specs)),),
            title=title,
            metadata=dict(metadata or {}),
        )

    @classmethod
    def coerce(cls, value: tp.Any) -> "WorkOrder":
        if isinstance(value, cls):
            return value
        if isinstance(value, WorkOrder):  # pragma: no cover - typing guard
            return value
        if not isinstance(value, tp.Mapping):
            raise TypeError(f"cannot coerce work order from {type(value)!r}")
        order_id = _pick(
            value, "order_id", "orderId", "id", "order", "work_order_id",
            "工单", "工单号", "工单编号",
        )
        if order_id is None:
            raise ValueError(f"work order missing stable id: {value!r}")
        order_id = str(order_id)
        title = _pick(value, "title", "name", "标题", "名称")
        metadata = _pick(value, "metadata", "meta", "extra", default={}) or {}

        raw_items = _pick(value, "items", "item_specs", "原件", "件", "items_list")
        if raw_items:
            items = tuple(ItemSpec.coerce(item, order_id=order_id) for item in raw_items)
        else:
            raw_stages = _pick(value, "stages", "stage_specs", "stage_list", "阶段", "检验", "工序")
            if not raw_stages:
                raise ValueError(f"work order {order_id!r} declares no stages/items")
            item_id = _pick(value, "item_id", "item", "件号", "原件号", default=order_id)
            items = (ItemSpec.coerce(
                {"item_id": item_id, "stages": raw_stages}, order_id=order_id
            ),)
        return cls(order_id=order_id, items=items, title=title, metadata=dict(metadata))

    def stage_keys(self, item_id: tp.Optional[str] = None) -> list[tuple[str, str]]:
        keys: list[tuple[str, str]] = []
        for item in self.items:
            if item_id is not None and item.item_id != item_id:
                continue
            for stage in item.stages:
                keys.append((item.item_id, stage.stage_id))
        return keys

    def all_stage_keys(self) -> set[tuple[str, str]]:
        return set(self.stage_keys())

    def find_stage(self, item_id: str, stage_id: str) -> tp.Optional[StageSpec]:
        for item in self.items:
            if item.item_id == item_id:
                for stage in item.stages:
                    if stage.stage_id == stage_id:
                        return stage
        return None

    def ordered_chain(self) -> list[tuple[ItemSpec, StageSpec]]:
        """All ``(item, stage)`` pairs in declared processing order."""
        return [(item, stage) for item in self.items for stage in item.stages]

    def to_dict(self) -> dict[str, tp.Any]:
        return {
            "order_id": self.order_id,
            "title": self.title,
            "metadata": _json_safe(self.metadata),
            "items": [item.to_dict() for item in self.items],
        }


coerce_order = WorkOrder.coerce


# ---------------------------------------------------------------------------
# Receipt
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Receipt:
    """A stable stage receipt (阶段回条) returned by a real source/cabinet."""

    receipt_id: str
    order_id: str
    item_id: str
    stage_id: str
    source_id: str
    valid: bool = True
    seq: tp.Optional[int] = None
    payload: dict[str, tp.Any] = dataclasses.field(default_factory=dict)
    arrived_at: tp.Optional[float] = None

    @property
    def ok(self) -> bool:
        return self.valid

    @property
    def stage_key(self) -> tuple[str, str]:
        return (self.item_id, self.stage_id)

    @classmethod
    def create(
        cls,
        receipt_id: str,
        order_id: str,
        stage_id: str,
        source_id: str,
        *,
        item_id: tp.Optional[str] = None,
        valid: bool = True,
        seq: tp.Optional[int] = None,
        payload: tp.Optional[dict[str, tp.Any]] = None,
        arrived_at: tp.Optional[float] = None,
    ) -> "Receipt":
        return cls(
            receipt_id=str(receipt_id),
            order_id=str(order_id),
            item_id=str(item_id or order_id),
            stage_id=str(stage_id),
            source_id=str(source_id),
            valid=valid,
            seq=seq,
            payload=dict(payload or {}),
            arrived_at=arrived_at,
        )

    @classmethod
    def coerce(cls, value: tp.Any) -> "Receipt":
        if isinstance(value, cls):
            return value
        if not isinstance(value, tp.Mapping):
            raise TypeError(f"cannot coerce receipt from {type(value)!r}")
        receipt_id = _pick(
            value, "receipt_id", "receiptId", "id", "receipt", "回执号", "回条号", "回条编号", "回条id",
        )
        order_id = _pick(value, "order_id", "orderId", "order", "work_order_id", "工单", "工单号")
        stage_id = _pick(value, "stage_id", "stageId", "stage", "阶段", "阶段号", "检验阶段")
        source_id = _pick(
            value, "source_id", "sourceId", "source", "cabinet", "cabinet_id",
            "来源", "来源柜", "柜", "承办柜", "真实来源",
        )
        if None in (receipt_id, order_id, stage_id, source_id):
            raise ValueError(
                f"receipt requires receipt_id/order_id/stage_id/source_id, got {dict(value)!r}"
            )
        item_id = _pick(value, "item_id", "itemId", "item", "件", "件号", "原件号", default=order_id)
        valid = _as_bool(_pick(value, "valid", "ok", "success", "is_valid", "有效", "是否有效"), default=True)
        seq = _pick(value, "seq", "sequence", "序号", default=None)
        arrived = _pick(value, "arrived_at", "arrived", "received_at", "到达时间", default=None)
        payload = _pick(value, "payload", "data", "extra", default={}) or {}
        return cls(
            receipt_id=str(receipt_id),
            order_id=str(order_id),
            item_id=str(item_id),
            stage_id=str(stage_id),
            source_id=str(source_id),
            valid=valid,
            seq=(int(seq) if seq is not None else None),
            payload=dict(payload) if isinstance(payload, tp.Mapping) else {"value": payload},
            arrived_at=(float(arrived) if arrived is not None else None),
        )

    def to_dict(self) -> dict[str, tp.Any]:
        return {
            "receipt_id": self.receipt_id,
            "order_id": self.order_id,
            "item_id": self.item_id,
            "stage_id": self.stage_id,
            "source_id": self.source_id,
            "valid": self.valid,
            "ok": self.valid,
            "seq": self.seq,
            "payload": _json_safe(self.payload),
            "arrived_at": self.arrived_at,
        }


coerce_receipt = Receipt.coerce


def default_receipt_id(order_id: str, item_id: str, stage_id: str) -> str:
    """Deterministic stable receipt identity for a stage task."""
    return f"RC-{order_id}-{item_id}-{stage_id}"


# ---------------------------------------------------------------------------
# Delivery / views / results
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class StageConfirmation:
    """A durable confirmed stage with the receipt and TRUE source that did it."""

    item_id: str
    stage_id: str
    receipt_id: str
    source_id: str
    sequence: int = 0
    confirmed_at: float = 0.0

    def to_dict(self) -> dict[str, tp.Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class DeliveredItem:
    item_id: str
    stages: tuple[StageConfirmation, ...]

    def to_dict(self) -> dict[str, tp.Any]:
        return {"item_id": self.item_id, "stages": [s.to_dict() for s in self.stages]}


@dataclasses.dataclass(frozen=True)
class Delivery:
    """The 出件 produced once an independent order is fully settled."""

    delivery_id: str
    order_id: str
    items: tuple[DeliveredItem, ...]
    delivered_at: float

    @property
    def stage_count(self) -> int:
        return sum(len(item.stages) for item in self.items)

    def trace(self) -> list[dict[str, tp.Any]]:
        """Flat ordered bidirectional trace: order -> item -> stage -> source/receipt."""
        rows: list[dict[str, tp.Any]] = []
        for item in self.items:
            for confirmation in item.stages:
                rows.append(
                    {
                        "order_id": self.order_id,
                        "delivery_id": self.delivery_id,
                        "item_id": confirmation.item_id,
                        "stage_id": confirmation.stage_id,
                        "sequence": confirmation.sequence,
                        "receipt_id": confirmation.receipt_id,
                        "source_id": confirmation.source_id,
                        "confirmed_at": confirmation.confirmed_at,
                    }
                )
        return rows

    def to_dict(self) -> dict[str, tp.Any]:
        return {
            "delivery_id": self.delivery_id,
            "order_id": self.order_id,
            "delivered_at": self.delivered_at,
            "stage_count": self.stage_count,
            "items": [item.to_dict() for item in self.items],
            "trace": self.trace(),
        }


@dataclasses.dataclass
class ReceiptResult:
    receipt: Receipt
    disposition: ReceiptDisposition
    order_status: tp.Optional[OrderStatus]
    confirmed: list[StageConfirmation] = dataclasses.field(default_factory=list)
    missing: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    delivery: tp.Optional[Delivery] = None
    detail: str = ""

    @property
    def applied(self) -> bool:
        return self.disposition is ReceiptDisposition.APPLIED

    @property
    def complete(self) -> bool:
        return self.delivery is not None

    def to_dict(self) -> dict[str, tp.Any]:
        return {
            "receipt": self.receipt.to_dict(),
            "disposition": self.disposition.value,
            "order_status": self.order_status.value if self.order_status else None,
            "confirmed": [c.to_dict() for c in self.confirmed],
            "missing": [{"item_id": i, "stage_id": s} for i, s in self.missing],
            "delivery": self.delivery.to_dict() if self.delivery else None,
            "detail": self.detail,
        }


@dataclasses.dataclass
class RegistrationResult:
    order: WorkOrder
    kind: RegistrationKind
    active_count: int

    @property
    def created(self) -> bool:
        return self.kind is RegistrationKind.CREATED

    def to_dict(self) -> dict[str, tp.Any]:
        return {
            "order": self.order.to_dict(),
            "kind": self.kind.value,
            "active_count": self.active_count,
        }


@dataclasses.dataclass
class WithdrawalResult:
    order_id: str
    changed: bool
    status: OrderStatus
    released_slot: bool
    confirmed_stages: list[StageConfirmation] = dataclasses.field(default_factory=list)
    reason: str = ""
    withdrawn_at: tp.Optional[float] = None
    already_closed: bool = False

    def to_dict(self) -> dict[str, tp.Any]:
        return {
            "order_id": self.order_id,
            "changed": self.changed,
            "status": self.status.value,
            "released_slot": self.released_slot,
            "confirmed_stages": [c.to_dict() for c in self.confirmed_stages],
            "reason": self.reason,
            "withdrawn_at": self.withdrawn_at,
            "already_closed": self.already_closed,
        }


@dataclasses.dataclass
class OrderView:
    order_id: str
    status: OrderStatus
    order: WorkOrder
    confirmed: dict[tuple[str, str], StageConfirmation] = dataclasses.field(default_factory=dict)
    created_at: float = 0.0
    updated_at: float = 0.0
    delivery_id: tp.Optional[str] = None

    @property
    def confirmed_keys(self) -> list[tuple[str, str]]:
        return list(self.confirmed.keys())

    @property
    def missing_keys(self) -> list[tuple[str, str]]:
        return [key for key in self.order.all_stage_keys() if key not in self.confirmed]

    @property
    def is_complete(self) -> bool:
        return not self.missing_keys

    def to_dict(self) -> dict[str, tp.Any]:
        return {
            "order_id": self.order_id,
            "status": self.status.value,
            "order": self.order.to_dict(),
            "confirmed": [c.to_dict() for c in self.confirmed.values()],
            "missing": [{"item_id": i, "stage_id": s} for i, s in self.missing_keys],
            "complete": self.is_complete,
            "delivery_id": self.delivery_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class StationError(RuntimeError):
    """Base class for station rule violations."""


class ActiveWindowFull(StationError):
    """Raised when the formal active window already holds ``limit`` orders."""

    def __init__(self, limit: int, active_count: int):
        self.limit = limit
        self.active_count = active_count
        super().__init__(
            f"active window limit is {limit} work orders but {active_count} are active"
        )


class UnknownOrderError(StationError):
    def __init__(self, order_id: str):
        self.order_id = order_id
        super().__init__(f"unknown work order {order_id!r}")


def now() -> float:
    return time.time()
