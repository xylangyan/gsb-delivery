"""Ordered forwarding plans built on :class:`OrderedSet`.

The ordinary ``OrderedSet`` API is unchanged.  This module adds a concrete
layer for deciding in which order a set of original delivery blocks is
forwarded, and for checking each recipient's signed view.

Vocabulary
==========

``DeliveryBlock``
    An original delivery block: a block id and an ordered tuple of item
    codes.  A block is sent once and is never split.

``SourcePosition``
    The first-seen origin of an item: the actual block id and the item's
    zero-based position inside that block.

``WorkOrder``
    The blocks that must all be sent, each block's legal send positions,
    the cost of choosing a position, and optional block groups.  A group
    travels in the work order's original block order and occupies
    consecutive send positions.

``Receipt``
    A signed recipient view.  ``items`` is only a lookup list; the
    displayed order always comes from the warehouse's first-seen order.
    A receipt may lock the relative order of some items (``before``) and
    the exact source occurrence of some items (``sources``).

``ForwardPlan``
    The chosen ordered block list, total cost, warehouse, first-seen
    source positions, and every receipt's actual view.

Planning is exact: it chooses the plan with the smallest total send cost.
Equal-cost plans are compared by the sequence of work-order block indices, so
the lexicographically earliest plan wins; send positions are labels and are
sorted only to identify the forwarding sequence.  The search uses scalar
first-seen bookkeeping; it does not construct an ``OrderedSet`` for every
receipt on every permutation.  ``OrderedSet`` instances are materialized
only for the returned plan.

Item codes and block ids must be ordinary strings.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import (
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

__all__ = [
    "DeliveryBlock",
    "SourcePosition",
    "BlockGroup",
    "WorkOrder",
    "Receipt",
    "ForwardPlan",
    "ForwardPlanner",
    "NoForwardPlan",
    "ForwardingImpossible",
    "PlanConflict",
    "Preemption",
    "OrderConflict",
    "plan_forwarding",
    "plan_from_json",
    "ordered_blocks",
    "send_plan",
    "DeliveryForwarder",
    "ForwardingPlanner",
    "BlockWorkOrder",
    "ForwardingReceipt",
    "DeliveryPlan",
    "UnsatisfiablePlan",
    "PlanError",
]


def _require_string(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{what} must be an ordinary string, got {type(value).__name__}")
    return value


def _as_tuple(value: Any, what: str) -> Tuple[str, ...]:
    if isinstance(value, str):
        raise TypeError(f"{what} must be a sequence of item codes, not a string")
    result = tuple(_require_string(item, what) for item in value)
    return result


@dataclass(frozen=True)
class SourcePosition:
    """The first-seen source of an item: ``(block id, item index)``."""

    block: str
    index: int = 0

    def __post_init__(self) -> None:
        _require_string(self.block, "source block id")
        if not isinstance(self.index, int) or isinstance(self.index, bool):
            raise TypeError("source item index must be an integer")
        if self.index < 0:
            raise ValueError("source item index must be non-negative")

    @property
    def block_id(self) -> str:
        return self.block

    @property
    def position(self) -> int:
        return self.index

    @property
    def item_index(self) -> int:
        return self.index

    def __iter__(self):
        return iter((self.block, self.index))

    def __repr__(self) -> str:
        return f"SourcePosition({self.block!r}, {self.index})"


def _coerce_source(value: Any) -> SourcePosition:
    if isinstance(value, SourcePosition):
        return value
    if isinstance(value, Mapping):
        block = value.get("block", value.get("block_id"))
        index = value.get("index", value.get("position", 0))
        return SourcePosition(block, index)
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return SourcePosition(value[0], value[1])
    raise TypeError(f"cannot interpret {value!r} as a SourcePosition")


@dataclass(frozen=True)
class DeliveryBlock:
    """An original delivery block with a fixed internal order."""

    block_id: str
    items: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_string(self.block_id, "block id")
        object.__setattr__(self, "items", _as_tuple(self.items, "block items"))

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    @property
    def id(self) -> str:
        return self.block_id

    @property
    def code(self) -> str:
        return self.block_id

    @property
    def values(self) -> Tuple[str, ...]:
        return self.items

    def sources(self) -> Dict[str, SourcePosition]:
        """First occurrence of each distinct item inside this block."""
        return {item: SourcePosition(self.block_id, i) for i, item in enumerate(self.items)}

    def __repr__(self) -> str:
        return f"DeliveryBlock({self.block_id!r}, {list(self.items)!r})"


@dataclass(frozen=True)
class BlockGroup:
    """Blocks that must travel together, consecutively and in original order."""

    blocks: Tuple[str, ...]
    contiguous: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.blocks, str):
            raise TypeError("group blocks must be a sequence of block ids")
        object.__setattr__(
            self, "blocks", tuple(_require_string(b, "group block id") for b in self.blocks)
        )
        if len(self.blocks) < 2:
            raise ValueError("a block group needs at least two blocks")

    def __iter__(self):
        return iter(self.blocks)

    def __len__(self) -> int:
        return len(self.blocks)

    def __repr__(self) -> str:
        return f"BlockGroup({list(self.blocks)!r})"


def _coerce_blocks(blocks: Any) -> Tuple[DeliveryBlock, ...]:
    if isinstance(blocks, WorkOrder):
        return blocks.blocks
    if isinstance(blocks, DeliveryBlock):
        return (blocks,)
    result: List[DeliveryBlock] = []
    if isinstance(blocks, Mapping):
        for block_id, items in blocks.items():
            if isinstance(items, DeliveryBlock):
                result.append(items)
            else:
                result.append(DeliveryBlock(block_id, items))
        return tuple(result)
    for block in blocks:
        if isinstance(block, DeliveryBlock):
            result.append(block)
        elif isinstance(block, Mapping):
            if "block_id" in block or "id" in block:
                block_id = block.get("block_id", block.get("id"))
                items = block.get("items", block.get("values", block.get("codes", ())))
                result.append(DeliveryBlock(block_id, items))
            elif len(block) == 1:
                block_id, items = next(iter(block.items()))
                result.append(DeliveryBlock(block_id, items))
            else:
                raise TypeError(f"cannot interpret {block!r} as a DeliveryBlock")
        elif isinstance(block, (tuple, list)) and len(block) == 2:
            result.append(DeliveryBlock(block[0], block[1]))
        else:
            raise TypeError(f"cannot interpret {block!r} as a DeliveryBlock")
    return tuple(result)


def _coerce_group(group: Any) -> BlockGroup:
    if isinstance(group, BlockGroup):
        return group
    if isinstance(group, str):
        raise TypeError("a block group must contain more than one block")
    return BlockGroup(tuple(group))


@dataclass(frozen=True)
class WorkOrder:
    """The blocks that must all be forwarded, with costs and optional groups.

    ``blocks`` may be ``DeliveryBlock`` instances or a mapping of block id to
    an ordered sequence of item codes.  ``positions`` is an optional global
    sequence of send positions.  When omitted, positions are ``0 .. n-1``.
    ``legal_positions`` maps a block id to the positions where it may be sent.
    ``position_costs`` maps a block id to ``{position: cost}``.  ``groups``
    (or ``block_groups``) lists blocks that travel consecutively and in the
    group's original order.
    """

    blocks: Tuple[DeliveryBlock, ...]
    positions: Optional[Tuple[int, ...]] = None
    legal_positions: Optional[Dict[str, Tuple[int, ...]]] = None
    position_costs: Optional[Dict[str, Dict[int, float]]] = None
    groups: Tuple[BlockGroup, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "blocks", _coerce_blocks(self.blocks))
        if len({b.block_id for b in self.blocks}) != len(self.blocks):
            raise ValueError("block ids must be unique")
        if self.positions is not None:
            positions = tuple(sorted(self.positions))
            if any(isinstance(p, bool) or not isinstance(p, int) for p in positions):
                raise TypeError("send positions must be integers")
            if len(set(positions)) != len(positions):
                raise ValueError("send positions must be unique")
            object.__setattr__(self, "positions", positions)
        if self.legal_positions is not None:
            normalized: Dict[str, Tuple[int, ...]] = {}
            for block_id, values in self.legal_positions.items():
                _require_string(block_id, "legal position block id")
                normalized[block_id] = tuple(values)
            object.__setattr__(self, "legal_positions", normalized)
        if self.position_costs is not None:
            costs: Dict[str, Dict[int, float]] = {}
            for block_id, value in self.position_costs.items():
                _require_string(block_id, "cost block id")
                costs[block_id] = dict(value)
            object.__setattr__(self, "position_costs", costs)
        object.__setattr__(self, "groups", tuple(_coerce_group(g) for g in self.groups))

    @property
    def block_ids(self) -> Tuple[str, ...]:
        return tuple(block.block_id for block in self.blocks)

    def __len__(self) -> int:
        return len(self.blocks)

    def __iter__(self):
        return iter(self.blocks)

    def __getitem__(self, index):
        return self.blocks[index]

    def block(self, block_id: str) -> DeliveryBlock:
        for block in self.blocks:
            if block.block_id == block_id:
                return block
        raise KeyError(block_id)

    def index_of(self, block_id: str) -> int:
        for index, block in enumerate(self.blocks):
            if block.block_id == block_id:
                return index
        raise KeyError(block_id)

    def cost(self, block_id: str, position: int) -> float:
        if self.position_costs is None:
            return 0
        block_costs = self.position_costs.get(block_id, {})
        return block_costs.get(position, 0)

    @property
    def slots(self) -> Tuple[int, ...]:
        if self.positions is not None:
            return self.positions
        return tuple(range(len(self.blocks)))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WorkOrder":
        blocks = data.get("blocks", data.get("delivery_blocks", data.get("order", ())))
        positions = data.get("positions", data.get("send_positions", data.get("slots")))
        legal = data.get("legal_positions", data.get("allowed_positions"))
        costs = data.get(
            "position_costs", data.get("costs", data.get("send_costs", data.get("fees")))
        )
        groups = data.get("groups", data.get("block_groups", data.get("bundles", ())))
        return cls(blocks, positions, legal, costs, groups)

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "blocks": [
                {"block_id": block.block_id, "items": list(block.items)}
                for block in self.blocks
            ]
        }
        if self.positions is not None:
            data["positions"] = list(self.positions)
        if self.legal_positions is not None:
            data["legal_positions"] = {
                block_id: list(values)
                for block_id, values in self.legal_positions.items()
            }
        if self.position_costs is not None:
            data["position_costs"] = {
                block_id: dict(values)
                for block_id, values in self.position_costs.items()
            }
        if self.groups:
            data["groups"] = [list(group.blocks) for group in self.groups]
        return data


@dataclass(frozen=True, init=False)
class Receipt:
    """A signed recipient view.

    ``items`` is only a lookup list.  The displayed view is always the
    warehouse first-seen order restricted to these codes.  ``before`` holds
    ``(earlier, later)`` pairs that the signed view locks.  ``sources`` maps
    an item code to the exact ``SourcePosition`` that was signed.  ``view``
    or ``signed_view`` may list the signed order; it is interpreted as
    consecutive ``before`` locks and does not replace ``items``.
    """

    name: str
    items: Tuple[str, ...]
    before: Tuple[Tuple[str, str], ...]
    sources: Dict[str, SourcePosition]
    exact_view: bool

    def __init__(
        self,
        name: Any = None,
        items: Any = (),
        before: Any = (),
        sources: Any = None,
        **kwargs: Any,
    ):
        if name is None:
            name = kwargs.pop("receipt_id", kwargs.pop("id", ""))
        if not isinstance(name, str):
            raise TypeError("receipt name must be an ordinary string")
        if isinstance(items, Mapping) and not items:
            items = ()
        items = _as_tuple(items, "receipt items")

        aliases = (
            "requires_before",
            "precedes",
            "locked_order",
            "order",
            "before_pairs",
        )
        extra_before: Tuple[Tuple[str, str], ...] = ()
        for alias in aliases:
            if alias in kwargs:
                value = kwargs.pop(alias)
                if value:
                    if isinstance(value, str):
                        raise TypeError("before locks must be pairs of item codes")
                    extra_before += tuple(tuple(pair) for pair in value)

        view = kwargs.pop("view", kwargs.pop("signed_view", None))
        pairs = [tuple(pair) for pair in before] + list(extra_before)
        if view is not None:
            view = _as_tuple(view, "signed view")
            pairs += [(view[i], view[i + 1]) for i in range(len(view) - 1)]

        normalized_pairs: List[Tuple[str, str]] = []
        for pair in pairs:
            if len(pair) != 2:
                raise ValueError("a before lock must be a pair of item codes")
            first = _require_string(pair[0], "before item")
            second = _require_string(pair[1], "before item")
            normalized_pairs.append((first, second))

        source_value = kwargs.pop("source_positions", kwargs.pop("origins", sources))
        normalized_sources: Dict[str, SourcePosition] = {}
        if source_value is not None:
            if isinstance(source_value, Mapping):
                for item, position in source_value.items():
                    _require_string(item, "source item")
                    normalized_sources[item] = _coerce_source(position)
            else:
                for entry in source_value:
                    if isinstance(entry, Mapping):
                        item = entry.get("item", entry.get("code"))
                        position = _coerce_source(entry)
                    elif isinstance(entry, (tuple, list)) and len(entry) == 3:
                        item = entry[0]
                        position = _coerce_source((entry[1], entry[2]))
                    else:
                        raise TypeError(f"cannot interpret source entry {entry!r}")
                    _require_string(item, "source item")
                    normalized_sources[item] = position

        exact = bool(kwargs.pop("exact_view", kwargs.pop("exact", False)))
        if kwargs:
            unexpected = ", ".join(sorted(kwargs))
            raise TypeError(f"unexpected Receipt arguments: {unexpected}")

        object.__setattr__(self, "name", name)
        object.__setattr__(self, "items", items)
        object.__setattr__(self, "before", tuple(normalized_pairs))
        object.__setattr__(self, "sources", normalized_sources)
        object.__setattr__(self, "exact_view", exact)

    @property
    def id(self) -> str:
        return self.name

    @property
    def codes(self) -> Tuple[str, ...]:
        return self.items

    @property
    def required_order(self) -> Tuple[Tuple[str, str], ...]:
        return self.before

    @property
    def locked_sources(self) -> Dict[str, SourcePosition]:
        return self.sources

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "name": self.name,
            "items": list(self.items),
        }
        if self.before:
            data["before"] = [list(pair) for pair in self.before]
        if self.sources:
            data["sources"] = {
                item: {"block": position.block, "index": position.index}
                for item, position in self.sources.items()
            }
        if self.exact_view:
            data["exact_view"] = True
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Receipt":
        return cls(
            name=data.get("name", data.get("id", "")),
            items=data.get("items", data.get("codes", ())),
            before=data.get("before", data.get("requires_before", ())),
            sources=data.get("sources", data.get("source_positions", data.get("origins"))),
            view=data.get("view", data.get("signed_view")),
            exact_view=data.get("exact_view", data.get("exact", False)),
        )


def _receipts_tuple(receipts: Any) -> Tuple[Receipt, ...]:
    if isinstance(receipts, Receipt):
        return (receipts,)
    if isinstance(receipts, Mapping):
        result = []
        for name, value in receipts.items():
            if isinstance(value, Receipt):
                if value.name != name:
                    value = Receipt(
                        name,
                        value.items,
                        value.before,
                        value.sources,
                        exact_view=value.exact_view,
                    )
                result.append(value)
            elif isinstance(value, Mapping):
                data = dict(value)
                data.setdefault("name", name)
                result.append(Receipt.from_dict(data))
            else:
                result.append(Receipt(name, value))
        return tuple(result)
    return tuple(r if isinstance(r, Receipt) else Receipt.from_dict(r) for r in receipts)


@dataclass(frozen=True)
class PlanConflict:
    """One reason a forwarding plan cannot be built."""

    kind: str = ""
    message: str = ""
    receipt: Optional[str] = None
    item: Optional[str] = None
    block: Optional[str] = None
    position: Optional[int] = None
    preempting_block: Optional[str] = None
    preempting_position: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"kind": self.kind, "message": self.message}
        for name in (
            "receipt",
            "item",
            "block",
            "position",
            "preempting_block",
            "preempting_position",
        ):
            value = getattr(self, name)
            if value is not None:
                data[name] = value
        return data

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class Preemption(PlanConflict):
    """A signed source position was occupied earlier by another occurrence."""

    kind: str = "source-preempted"

    def __init__(
        self,
        receipt: Optional[str],
        item: str,
        block: str,
        position: int,
        preempting_block: Optional[str] = None,
        preempting_position: Optional[int] = None,
    ):
        message = (
            f"receipt {receipt!r} locks {item!r} to block {block!r} "
            f"position {position}"
        )
        if preempting_block is not None:
            if preempting_block == block:
                message += (
                    f", but block {block!r} first contains {item!r} at "
                    f"position {preempting_position}"
                )
            else:
                message += (
                    f", but block {preempting_block!r} (position "
                    f"{preempting_position}) contains {item!r} first"
                )
        object.__setattr__(self, "kind", "source-preempted")
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "receipt", receipt)
        object.__setattr__(self, "item", item)
        object.__setattr__(self, "block", block)
        object.__setattr__(self, "position", position)
        object.__setattr__(self, "preempting_block", preempting_block)
        object.__setattr__(self, "preempting_position", preempting_position)


@dataclass(frozen=True)
class OrderConflict(PlanConflict):
    """Signed order locks cannot all hold."""

    kind: str = "order-cycle"

    def __init__(self, cycle: Sequence[Tuple[Optional[str], str, str]]):
        parts = []
        for receipt, earlier, later in cycle:
            if receipt:
                parts.append(f"{receipt!r}: {earlier!r} before {later!r}")
            else:
                parts.append(f"{earlier!r} before {later!r}")
        message = "signed order locks conflict: " + "; ".join(parts)
        object.__setattr__(self, "kind", "order-cycle")
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "receipt", None)
        object.__setattr__(self, "item", None)
        object.__setattr__(self, "block", None)
        object.__setattr__(self, "position", None)
        object.__setattr__(self, "preempting_block", None)
        object.__setattr__(self, "preempting_position", None)
        object.__setattr__(self, "cycle", tuple(cycle))


class NoForwardPlan(ValueError):
    """Raised when no forwarding plan satisfies all work-order and receipt locks."""

    def __init__(self, message: str, conflicts: Sequence[PlanConflict] = ()):
        self.conflicts = tuple(conflicts)
        self.reason = message
        if conflicts:
            detail = "\n".join(f"  - {conflict}" for conflict in self.conflicts)
            message = f"{message}\n{detail}"
        super().__init__(message)

    @property
    def preemptions(self) -> Tuple[Preemption, ...]:
        return tuple(c for c in self.conflicts if isinstance(c, Preemption))

    def explain(self) -> List[Dict[str, Any]]:
        return [conflict.to_dict() for conflict in self.conflicts]


ForwardingImpossible = NoForwardPlan
UnsatisfiablePlan = NoForwardPlan
PlanError = NoForwardPlan


class ForwardPlanner:
    """Build the minimum-cost forwarding plan for a work order and receipts."""

    def __init__(self, work_order: Union[WorkOrder, Mapping[str, Any]], receipts: Any = ()):
        if isinstance(work_order, Mapping):
            work_order = WorkOrder.from_dict(work_order)
        if not isinstance(work_order, WorkOrder):
            work_order = WorkOrder(work_order)
        self.work_order = work_order
        self.receipts = _receipts_tuple(receipts)
        names = [receipt.name for receipt in self.receipts]
        if len(set(names)) != len(names):
            raise ValueError("receipt names must be unique")
        self._block_index = {block.block_id: i for i, block in enumerate(work_order.blocks)}
        self._validate()

    def _validate(self) -> None:
        work_order = self.work_order
        n = len(work_order.blocks)
        slots = work_order.slots
        if len(slots) < n:
            raise ValueError(
                f"work order has {n} blocks but only {len(slots)} send positions"
            )
        if work_order.legal_positions is not None:
            available = set(slots)
            for block_id, values in work_order.legal_positions.items():
                if block_id not in self._block_index:
                    raise ValueError(f"legal positions given for unknown block {block_id!r}")
                if not values:
                    raise ValueError(f"block {block_id!r} has no legal positions")
                for position in values:
                    if not isinstance(position, int) or isinstance(position, bool):
                        raise TypeError("legal send positions must be integers")
                    if position not in available:
                        raise ValueError(
                            f"block {block_id!r} has legal position {position} "
                            f"outside the work order positions"
                        )

        grouped: Dict[str, List[int]] = {}
        for group in work_order.groups:
            for block_id in group.blocks:
                if block_id not in self._block_index:
                    raise ValueError(f"block group names unknown block {block_id!r}")
                if block_id in grouped:
                    raise ValueError(f"block {block_id!r} appears in two groups")
                grouped[block_id] = [self._block_index[b] for b in group.blocks]
        self._block_predecessors: Dict[str, Set[str]] = {
            block.block_id: set() for block in work_order.blocks
        }
        self._group_units: List[Tuple[Tuple[str, ...], bool]] = []
        for group in work_order.groups:
            indices = [self._block_index[b] for b in group.blocks]
            ordered = tuple(work_order.blocks[index].block_id for index in sorted(indices))
            for earlier, later in zip(ordered, ordered[1:]):
                self._block_predecessors[later].add(earlier)
            if group.contiguous:
                self._group_units.append((ordered, True))
        self._units: List[Tuple[Tuple[str, ...], bool]] = []
        unit_blocks: Set[str] = set()
        for blocks, contiguous in self._group_units:
            self._units.append((blocks, contiguous))
            unit_blocks.update(blocks)
        for block in work_order.blocks:
            if block.block_id not in unit_blocks:
                self._units.append(((block.block_id,), False))

        self._source_locks: Dict[str, Tuple[str, SourcePosition, List[str], SourcePosition, str]] = {}
        self._pre_check_conflicts: List[PlanConflict] = []
        for receipt in self.receipts:
            for item, position in receipt.sources.items():
                if item not in receipt.items:
                    continue
                block_id = position.block
                if block_id not in self._block_index:
                    self._pre_check_conflicts.append(
                        Preemption(
                            receipt.name,
                            item,
                            block_id,
                            position.index,
                        )
                    )
                    continue
                block = work_order.block(block_id)
                if item not in block.items:
                    self._pre_check_conflicts.append(
                        Preemption(
                            receipt.name,
                            item,
                            block_id,
                            position.index,
                            preempting_block=None,
                            preempting_position=None,
                        )
                    )
                    continue
                occurrences = [
                    index for index, value in enumerate(block.items) if value == item
                ]
                if position.index not in occurrences:
                    self._pre_check_conflicts.append(
                        Preemption(
                            receipt.name,
                            item,
                            block_id,
                            position.index,
                            preempting_block=block_id,
                            preempting_position=occurrences[0],
                        )
                    )
                    continue
                if occurrences[0] != position.index:
                    self._pre_check_conflicts.append(
                        Preemption(
                            receipt.name,
                            item,
                            block_id,
                            position.index,
                            preempting_block=block_id,
                            preempting_position=occurrences[0],
                        )
                    )
                    continue
                existing = self._source_locks.get(item)
                if existing is not None and existing[1] != position:
                    existing_position = existing[3]
                    conflicts = [
                        Preemption(
                            receipt.name,
                            item,
                            block_id,
                            position.index,
                            preempting_block=existing_position.block,
                            preempting_position=existing_position.index,
                        ),
                        Preemption(
                            existing[4],
                            item,
                            existing_position.block,
                            existing_position.index,
                            preempting_block=block_id,
                            preempting_position=position.index,
                        ),
                    ]
                    self._pre_check_conflicts.extend(conflicts)
                    continue
                self._source_locks.setdefault(
                    item, (block_id, position, list(receipt.items), position, receipt.name)
                )

        for item, (block_id, position, items, locked_position, receipt_name) in self._source_locks.items():
            for block in work_order.blocks:
                if block.block_id == block_id:
                    continue
                if item in block.items:
                    self._block_predecessors[block.block_id].add(block_id)

        self._order_pairs: List[Tuple[str, str, str]] = []
        for receipt in self.receipts:
            for earlier, later in receipt.before:
                if earlier not in receipt.items or later not in receipt.items:
                    continue
                self._order_pairs.append((earlier, later, receipt.name))
            if receipt.exact_view:
                for earlier, later in zip(receipt.items, receipt.items[1:]):
                    self._order_pairs.append((earlier, later, receipt.name))
        self._order_cycle = self._find_item_cycle()
        self._block_cycle = self._find_block_cycle(self._block_predecessors)

    def _find_item_cycle(self) -> Optional[List[Tuple[Optional[str], str, str]]]:
        edges: Dict[str, List[Tuple[str, str]]] = {}
        for earlier, later, receipt in self._order_pairs:
            if earlier == later:
                return [(receipt, earlier, later)]
            edges.setdefault(earlier, []).append((later, receipt))
        visiting: Dict[str, bool] = {}
        stack: List[Tuple[str, Optional[str]]] = []

        def visit(node: str) -> Optional[List[Tuple[Optional[str], str, str]]]:
            visiting[node] = True
            stack.append((node, None))
            for next_node, receipt in edges.get(node, ()):
                if visiting.get(next_node):
                    cut = next(i for i, (n, _) in enumerate(stack) if n == next_node)
                    cycle = [
                        (stack[i + 1][1], stack[i][0], stack[i + 1][0])
                        for i in range(cut, len(stack) - 1)
                    ]
                    cycle.append((receipt, node, next_node))
                    return cycle
                if next_node not in visiting:
                    result = visit(next_node)
                    if result is not None:
                        return result
            stack.pop()
            visiting[node] = False
            return None

        for node in edges:
            if node not in visiting:
                result = visit(node)
                if result is not None:
                    return result
        return None

    @staticmethod
    def _find_block_cycle(
        predecessors: Mapping[str, Set[str]],
    ) -> Optional[List[Tuple[Optional[str], str, str]]]:
        visiting: Dict[str, int] = {}
        stack: List[str] = []

        def visit(node: str) -> Optional[List[Tuple[Optional[str], str, str]]]:
            visiting[node] = 1
            stack.append(node)
            for previous in predecessors.get(node, ()):
                if visiting.get(previous):
                    cut = stack.index(previous)
                    return [("block", a, b) for a, b in zip(stack[cut:], stack[cut + 1:])]
                if not visiting.get(previous):
                    result = visit(previous)
                    if result is not None:
                        return result
            stack.pop()
            visiting[node] = 0
            return None

        for node in predecessors:
            if not visiting.get(node):
                result = visit(node)
                if result is not None:
                    return result
        return None

    def legal_at(self, block_id: str, position: int) -> bool:
        legal = self.work_order.legal_positions
        if legal is None:
            return True
        return position in legal.get(block_id, ())

    def cost_at(self, block_id: str, position: int) -> float:
        return self.work_order.cost(block_id, position)

    def _preemption_conflicts(self) -> List[PlanConflict]:
        conflicts: List[PlanConflict] = list(self._pre_check_conflicts)
        if self._block_cycle is not None:
            conflicting = {later for _kind, earlier, later in self._block_cycle}
            for item, (pinned, position, items, locked_position, receipt_name) in self._source_locks.items():
                for block in self.work_order.blocks:
                    if (
                        block.block_id != pinned
                        and block.block_id in conflicting
                        and item in block.items
                    ):
                        conflicts.append(
                            Preemption(
                                receipt_name,
                                item,
                                pinned,
                                position.index,
                                preempting_block=block.block_id,
                                preempting_position=block.items.index(item),
                            )
                        )
            conflicts.append(
                PlanConflict(
                    "block-cycle",
                    "block order locks conflict: "
                    + "; ".join(f"{a!r} before {b!r}" for _k, a, b in self._block_cycle),
                )
            )
        return conflicts

    def explain(self) -> List[Dict[str, Any]]:
        return [conflict.to_dict() for conflict in self._preemption_conflicts()]

    def check_order(self, block_order: Sequence[str]) -> List[PlanConflict]:
        """Explain why a proposed block order fails, or return an empty list.

        The check is about the original blocks, not slot numbers: a signed
        source is preempted whenever a different block earlier in the order
        contains the same item first.
        """
        order = tuple(block_order)
        if len(order) != len(self.work_order.blocks) or set(order) != set(
            self.work_order.block_ids
        ):
            raise ValueError("block order must name every block exactly once")
        conflicts: List[PlanConflict] = list(self._pre_check_conflicts)
        first: Dict[str, Tuple[str, int]] = {}
        first_block_item_order: Dict[str, int] = {}
        for rank, block_id in enumerate(order):
            block = self.work_order.block(block_id)
            for index, item in enumerate(block.items):
                if item not in first:
                    first[item] = (block_id, index)
                    first_block_item_order[item] = rank
            for receipt in self.receipts:
                for item, position in receipt.sources.items():
                    if item not in receipt.items:
                        continue
                    if item == position.block and item in block.items:
                        continue
                    seen = first.get(item)
                    if seen is None or seen[0] == position.block:
                        continue
                    conflicts.append(
                        Preemption(
                            receipt.name,
                            item,
                            position.block,
                            position.index,
                            preempting_block=seen[0],
                            preempting_position=seen[1],
                        )
                    )
        for receipt in self.receipts:
            locked = []
            for earlier, later in list(receipt.before) + list(
                zip(receipt.items, receipt.items[1:]) if receipt.exact_view else []
            ):
                if earlier not in first or later not in first:
                    continue
                if first_block_item_order[earlier] > first_block_item_order[later]:
                    locked.append((earlier, later))
                elif (
                    first_block_item_order[earlier] == first_block_item_order[later]
                    and first[earlier][1] >= first[later][1]
                ):
                    locked.append((earlier, later))
            if locked:
                conflicts.append(
                    PlanConflict(
                        "order-lock",
                        f"receipt {receipt.name!r} order locks do not hold for "
                        + ", ".join(f"{a!r} before {b!r}" for a, b in locked),
                        receipt=receipt.name,
                    )
                )
        for group in self.work_order.groups:
            positions = [order.index(block_id) for block_id in group.blocks]
            if positions != list(range(positions[0], positions[0] + len(positions))):
                conflicts.append(
                    PlanConflict(
                        "group-not-contiguous",
                        f"block group {list(group.blocks)!r} is not consecutive",
                    )
                )
        return conflicts

    def verify(self, block_order: Sequence[str]) -> bool:
        return not self.check_order(block_order)

    def plan(self) -> "ForwardPlan":
        pre_conflicts = self._preemption_conflicts()
        if self._pre_check_conflicts or self._block_cycle is not None:
            raise NoForwardPlan("no forwarding plan is possible", pre_conflicts)
        if self._order_cycle is not None:
            raise NoForwardPlan(
                "no forwarding plan satisfies the signed order locks",
                [OrderConflict(self._order_cycle)],
            )

        slots = self.work_order.slots
        blocks = self.work_order.blocks
        n = len(blocks)
        block_ids = tuple(block.block_id for block in blocks)
        unit_records = []
        for unit_blocks, contiguous in self._units:
            indices = tuple(self._block_index[b] for b in unit_blocks)
            unit_records.append((unit_blocks, contiguous, indices))
        unit_records.sort(key=lambda entry: entry[2])

        self._active_pairs = list(self._order_pairs)

        best: Dict[str, Any] = {"cost": None, "sequence": None, "plan": None}
        min_block_cost = {}
        for block in blocks:
            allowed = [
                self.cost_at(block.block_id, position)
                for position in slots
                if self.legal_at(block.block_id, position)
            ]
            if not allowed:
                raise NoForwardPlan(
                    f"block {block.block_id!r} has no legal send position",
                    [
                        PlanConflict(
                            "no-legal-position",
                            f"block {block.block_id!r} has no legal send position",
                            block=block.block_id,
                        )
                    ],
                )
            min_block_cost[block.block_id] = min(allowed)

        self._best = best
        self._min_block_cost = min_block_cost
        self._slots = slots
        self._n = n
        self._unit_records = unit_records
        self._state_best: Dict[Any, Tuple[float, Tuple[int, ...]]] = {}
        self._watched_items = {
            item for receipt in self.receipts for item in receipt.items
        }
        self._symmetry_class = self._build_symmetry_classes()

        self._search(0, set(), {}, 0, [], [], 0)
        if best["cost"] is None:
            conflicts = self._failure_conflicts()
            raise NoForwardPlan("no forwarding plan is possible", conflicts)
        return self._build_plan(best)

    def _remaining_slots(self, position_index: int) -> int:
        return len(self._slots) - position_index

    def _lower_bound(
        self,
        cost: float,
        placed_units: Set[int],
        position_index: int,
    ) -> float:
        remaining_blocks = sum(
            len(self._unit_records[unit_index][0])
            for unit_index in range(len(self._unit_records))
            if unit_index not in placed_units
        )
        if remaining_blocks > self._remaining_slots(position_index):
            return float("inf")
        lower = cost
        for unit_index, (unit_blocks, contiguous, indices) in enumerate(self._unit_records):
            if unit_index in placed_units:
                continue
            lower += sum(self._min_block_cost[b] for b in unit_blocks)
        return lower

    def _build_symmetry_classes(self) -> Dict[int, int]:
        signature_to_class: Dict[Any, int] = {}
        result: Dict[int, int] = {}
        for unit_index, (unit_blocks, contiguous, indices) in enumerate(self._unit_records):
            if len(unit_blocks) != 1:
                result[unit_index] = unit_index
                continue
            block_id = unit_blocks[0]
            block = self.work_order.block(block_id)
            legal = tuple(
                sorted(
                    (
                        position,
                        self.cost_at(block_id, position),
                    )
                    for position in self._slots
                    if self.legal_at(block_id, position)
                )
            )
            successors = tuple(
                sorted(
                    other_id
                    for other_id, predecessors in self._block_predecessors.items()
                    if block_id in predecessors
                )
            )
            pinned = tuple(
                sorted(
                    item
                    for item, (
                        pinned_block,
                        position,
                        items,
                        locked_position,
                        receipt_name,
                    ) in self._source_locks.items()
                    if pinned_block == block_id and item in block.items
                )
            )
            ordered = tuple(
                sorted(
                    (earlier, later, receipt)
                    for earlier, later, receipt in self._active_pairs
                    if (earlier in block.items or later in block.items)
                    and earlier in block.items
                    and later in block.items
                )
            )
            signature = (
                block.items,
                legal,
                tuple(sorted(self._block_predecessors[block_id])),
                successors,
                pinned,
                ordered,
            )
            if signature not in signature_to_class:
                signature_to_class[signature] = unit_index
            result[unit_index] = signature_to_class[signature]
        return result

    def _candidate_units(
        self,
        position_index: int,
        placed_units: Set[int],
        placed_blocks: Set[str],
    ) -> Iterator[Tuple[int, Tuple[str, ...], Dict[str, int]]]:
        slot = self._slots[position_index]
        chosen_classes: Set[int] = set()
        for unit_index, (unit_blocks, contiguous, indices) in enumerate(self._unit_records):
            if unit_index in placed_units:
                continue
            symmetry = self._symmetry_class[unit_index]
            if symmetry in chosen_classes:
                continue
            if len(unit_blocks) > self._remaining_slots(position_index):
                continue
            if not all(
                self._block_predecessors[block_id] - set(unit_blocks) <= placed_blocks
                for block_id in unit_blocks
            ):
                continue
            if contiguous:
                target_slots = self._slots[position_index : position_index + len(unit_blocks)]
                if len(target_slots) != len(unit_blocks):
                    continue
                if not all(
                    self.legal_at(block_id, target)
                    for block_id, target in zip(unit_blocks, target_slots)
                ):
                    continue
            else:
                if not all(self.legal_at(block_id, slot) for block_id in unit_blocks):
                    continue
                if len(unit_blocks) != 1:
                    continue
                target_slots = (slot,)
            costs = {
                block_id: self.cost_at(block_id, target)
                for block_id, target in zip(unit_blocks, target_slots)
            }
            chosen_classes.add(symmetry)
            yield unit_index, unit_blocks, costs
    def _check_pairs(
        self,
        first_seen: Mapping[str, Tuple[int, int, str]],
        position_rank: int,
    ) -> bool:
        for earlier, later, receipt in self._active_pairs:
            if earlier == later:
                return False
            earlier_seen = earlier in first_seen
            later_seen = later in first_seen
            if later_seen and not earlier_seen:
                return False
            if earlier_seen and later_seen:
                if first_seen[earlier][:2] >= first_seen[later][:2]:
                    return False
        return True

    def _check_locked_sources(self, first_seen: Mapping[str, Tuple[int, int, str]]) -> bool:
        for item, (block_id, position, items, locked_position, receipt_name) in self._source_locks.items():
            found = first_seen.get(item)
            if found is not None and found[2] != block_id:
                return False
            if found is not None and found[1] != position.index:
                return False
        return True

    def _search(
        self,
        position_index: int,
        placed_units: Set[int],
        first_seen: Dict[str, Tuple[int, int, str]],
        cost: float,
        sequence: List[int],
        assignments: List[Tuple[str, int, Tuple[int, ...]]],
        placed_blocks_arg: int,
    ) -> None:
        self._placed_units = placed_units
        self._placed_blocks = {
            block_id
            for unit_index in placed_units
            for block_id in self._unit_records[unit_index][0]
        }
        placed_blocks = self._placed_blocks
        if len(self._placed_blocks) == self._n:
            self._consider(cost, sequence, first_seen, placed_units, assignments)
            return
        if position_index >= len(self._slots):
            return
        lower = self._lower_bound(cost, placed_units, position_index)
        best = self._best
        if best["cost"] is not None and lower > best["cost"] + 1e-9:
            return
        signature = (
            position_index,
            frozenset(placed_units),
            tuple(
                (item, first_seen[item][0], first_seen[item][1])
                for item in self._watched_items
                if item in first_seen
            ),
        )
        seen = self._state_best.get(signature)
        if seen is not None:
            if cost > seen[0] + 1e-9:
                return
            if abs(cost - seen[0]) <= 1e-9 and tuple(sequence) >= seen[1]:
                return
        self._state_best[signature] = (cost, tuple(sequence))

        remaining_blocks = sum(
            len(self._unit_records[i][0])
            for i in range(len(self._unit_records))
            if i not in placed_units
        )
        can_skip = len(self._slots) - position_index > remaining_blocks
        if can_skip:
            self._placed_units = placed_units
            self._placed_blocks = {
                block_id
                for unit_index in placed_units
                for block_id in self._unit_records[unit_index][0]
            }
            self._search(
                position_index + 1,
                placed_units,
                first_seen,
                cost,
                sequence,
                assignments,
                placed_blocks_arg,
            )

        rank = position_index
        for unit_index, unit_blocks, costs in self._candidate_units(
            position_index, placed_units, placed_blocks
        ):
            new_first_seen = dict(first_seen)
            new_sequence = list(sequence)
            new_assignments = list(assignments)
            target_slots = self._slots[position_index : position_index + len(unit_blocks)]
            for offset, block_id in enumerate(unit_blocks):
                new_sequence.append(self._block_index[block_id])
                target = target_slots[offset]
                new_assignments.append((block_id, target, unit_blocks))
                block = self.work_order.block(block_id)
                for item_index, item in enumerate(block.items):
                    if item not in new_first_seen:
                        new_first_seen[item] = (
                            rank + offset,
                            item_index,
                            block_id,
                        )
            if not self._check_locked_sources(new_first_seen):
                continue
            if not self._check_pairs(new_first_seen, rank):
                continue
            new_cost = cost + sum(costs.values())
            new_placed = set(placed_units)
            new_placed.add(unit_index)
            self._search(
                position_index + len(unit_blocks),
                new_placed,
                new_first_seen,
                new_cost,
                new_sequence,
                new_assignments,
                placed_blocks_arg + len(unit_blocks),
            )

    def _consider(self, cost, sequence, first_seen, placed_units, assignments) -> None:
        best = self._best
        if best["cost"] is None or cost < best["cost"] - 1e-9 or (
            abs(cost - best["cost"]) <= 1e-9
            and self._block_order_key(sequence) < self._block_order_key(best["sequence"])
        ):
            best["cost"] = cost
            best["sequence"] = list(sequence)
            best["first_seen"] = dict(first_seen)
            best["assignments"] = list(assignments)

    @staticmethod
    def _block_order_key(sequence: Sequence[int]) -> Tuple[int, ...]:
        return tuple(sequence)

    def _failure_conflicts(self) -> List[PlanConflict]:
        conflicts: List[PlanConflict] = []
        for receipt in self.receipts:
            for earlier, later in receipt.before:
                if earlier not in receipt.items or later not in receipt.items:
                    continue
                conflicts.append(
                    PlanConflict(
                        "order-lock",
                        f"receipt {receipt.name!r} requires {earlier!r} before {later!r}",
                        receipt=receipt.name,
                        item=later,
                    )
                )
            for item, position in receipt.sources.items():
                if item not in receipt.items:
                    continue
                if item in self._source_locks:
                    conflicts.append(
                        PlanConflict(
                            "source-lock",
                            f"receipt {receipt.name!r} locks {item!r} to "
                            f"block {position.block!r} position {position.index}",
                            receipt=receipt.name,
                            item=item,
                            block=position.block,
                            position=position.index,
                        )
                    )
        if not conflicts:
            conflicts.append(
                PlanConflict("no-order", "no ordered block list satisfies the work order")
            )
        return conflicts

    def _build_plan(self, best: Mapping[str, Any]) -> "ForwardPlan":
        from ordered_set import OrderedSet

        sequence = best["sequence"]
        chosen_blocks = tuple(self.work_order.blocks[index] for index in sequence)
        position_by_block: Dict[str, int] = {}
        for block_id, target, _unit in best["assignments"]:
            position_by_block[block_id] = target
        positions = tuple(position_by_block[block.block_id] for block in chosen_blocks)

        warehouse = OrderedSet()
        sources: Dict[str, SourcePosition] = {}
        for block in chosen_blocks:
            warehouse = warehouse.union(block.items)
            for item_index, item in enumerate(block.items):
                if item not in sources:
                    sources[item] = SourcePosition(block.block_id, item_index)
        views: Dict[str, OrderedSet] = {}
        view_sources: Dict[str, Dict[str, SourcePosition]] = {}
        for receipt in self.receipts:
            view = warehouse.intersection(receipt.items)
            views[receipt.name] = view
            view_sources[receipt.name] = {
                item: sources[item] for item in view
            }
        return ForwardPlan(
            work_order=self.work_order,
            receipts=self.receipts,
            block_order=tuple(block.block_id for block in chosen_blocks),
            blocks=chosen_blocks,
            positions=positions,
            cost=best["cost"],
            warehouse=warehouse,
            sources=sources,
            views=views,
            view_sources=view_sources,
        )


@dataclass(frozen=True)
class ForwardPlan:
    """The chosen forwarding plan and every materialized recipient view."""

    work_order: WorkOrder
    receipts: Tuple[Receipt, ...]
    block_order: Tuple[str, ...]
    blocks: Tuple[DeliveryBlock, ...]
    positions: Tuple[int, ...]
    cost: float
    warehouse: Any
    sources: Dict[str, SourcePosition]
    views: Dict[str, Any]
    view_sources: Dict[str, Dict[str, SourcePosition]]

    @property
    def block_ids(self) -> Tuple[str, ...]:
        return self.block_order

    def __iter__(self):
        return iter(self.block_order)

    def __len__(self) -> int:
        return len(self.block_order)

    def __getitem__(self, index):
        return self.block_order[index]

    @property
    def ordered_blocks(self) -> Tuple[DeliveryBlock, ...]:
        return self.blocks

    @property
    def send_positions(self) -> Tuple[int, ...]:
        return self.positions

    @property
    def first_seen(self) -> Dict[str, SourcePosition]:
        return self.sources

    @property
    def source_positions(self) -> Dict[str, SourcePosition]:
        return self.sources

    @property
    def total_cost(self) -> float:
        return self.cost

    @property
    def display(self) -> Dict[str, List[str]]:
        return {name: list(view) for name, view in self.views.items()}

    @property
    def first_seen_positions(self) -> Dict[str, Dict[str, SourcePosition]]:
        return self.view_sources

    def view(self, receipt: Union[str, Receipt]) -> Any:
        name = receipt.name if isinstance(receipt, Receipt) else receipt
        try:
            return self.views[name]
        except KeyError:
            raise KeyError(f"unknown receipt {name!r}") from None

    def display_view(self, receipt: Union[str, Receipt]) -> List[str]:
        return list(self.view(receipt))

    def view_report(self, receipt: Union[str, Receipt]) -> Dict[str, Any]:
        """Return a view's actual display and each displayed item's origin."""
        name = receipt.name if isinstance(receipt, Receipt) else receipt
        view = self.view(name)
        return {
            "name": name,
            "display": list(view),
            "sources": self.view_sources[name],
        }

    def source_of(self, item: str) -> SourcePosition:
        return self.sources[item]

    def block_position(self, block_id: str) -> int:
        return self.positions[self.block_order.index(block_id)]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "block_order": list(self.block_order),
            "blocks": [
                {"block_id": block.block_id, "items": list(block.items)}
                for block in self.blocks
            ],
            "positions": list(self.positions),
            "cost": self.cost,
            "warehouse": list(self.warehouse),
            "sources": {
                item: {"block": position.block, "index": position.index}
                for item, position in self.sources.items()
            },
            "views": {
                name: {
                    "display": list(view),
                    "sources": {
                        item: {"block": position.block, "index": position.index}
                        for item, position in self.view_sources[name].items()
                    },
                }
                for name, view in self.views.items()
            },
        }

    def to_json(self, **kwargs: Any) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, **kwargs)

    def __repr__(self) -> str:
        return (
            f"ForwardPlan(block_order={list(self.block_order)!r}, "
            f"cost={self.cost!r}, views="
            f"{ {name: list(view) for name, view in self.views.items()}!r})"
        )


def plan_forwarding(
    work_order: Union[WorkOrder, Mapping[str, Any]],
    receipts: Any = (),
) -> ForwardPlan:
    """Convenience wrapper around :meth:`ForwardPlanner.plan`."""
    return ForwardPlanner(work_order, receipts).plan()


def plan_from_json(source: Any) -> ForwardPlan:
    """Plan from a JSON object or JSON text.

    The expected shape is ``{"work_order": {...}, "receipts": [...]}``.
    """
    if isinstance(source, str):
        with open(source, encoding="utf-8") as handle:
            data = json.load(handle)
    else:
        data = source
    return plan_forwarding(
        data.get("work_order", data.get("order", data)),
        data.get("receipts", data.get("views", ())),
    )


# Compatibility aliases for callers that prefer shorter names.
DeliveryForwarder = ForwardPlanner
ForwardingPlanner = ForwardPlanner
BlockWorkOrder = WorkOrder
ForwardingReceipt = Receipt
DeliveryPlan = ForwardPlan


def ordered_blocks(work_order: Union[WorkOrder, Mapping[str, Any], Sequence[Any]]) -> Tuple[str, ...]:
    """Return the work order's original block ids, in original order."""
    if isinstance(work_order, WorkOrder):
        return work_order.block_ids
    return WorkOrder(work_order).block_ids


def send_plan(
    work_order: Union[WorkOrder, Mapping[str, Any]],
    receipts: Any = (),
) -> ForwardPlan:
    """Alias for :func:`plan_forwarding`."""
    return plan_forwarding(work_order, receipts)
