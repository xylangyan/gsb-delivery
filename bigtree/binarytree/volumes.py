"""Sparse volume planning for deliveries from binary trees.

A sorting tree may be much larger than the set of parts a recheck station can
accept.  A signed work order can open a *volume* at one of the original nodes and
deliver selected parts from that root.  Inside a volume the root is slot 1, a
left child is ``2 * parent`` and a right child is ``2 * parent + 1``.  Only the
requested nodes and the connector nodes on their original paths are recorded;
missing slots stay empty at their real address and are never filled by moving a
right child into a left slot.

The planner keeps the original tree untouched, minimises the number of volumes
first and the total number of connector records second, and round-trips a
finished plan through JSON so that it can be rebuilt with the real left/right
structure of :class:`bigtree.node.binarynode.BinaryNode`.
"""
from __future__ import annotations

import heapq
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence, TypeVar

from bigtree.node import binarynode

__all__ = [
    "DeliveryPlan",
    "DeliveryReceipt",
    "RootRequirement",
    "UndeliverableRequest",
    "UndeliverableRequestError",
    "Volume",
    "VolumeEntry",
    "VolumePlan",
    "VolumePlanner",
    "build_volume_plan",
    "build_volumes",
    "delivery_plan",
    "index_by_internal_id",
    "plan",
    "path_to_slot",
    "plan_delivery",
    "plan_volumes",
    "read_plan",
    "read_volume_plan",
    "slot_to_path",
    "VolumeReceipt",
    "write_plan",
    "write_volume_plan",
]

T = TypeVar("T", bound=binarynode.BinaryNode)

LEFT = "L"
RIGHT = "R"
_SIDE_TO_ATTR = {LEFT: "left", RIGHT: "right"}


def _root_of(tree: Any) -> binarynode.BinaryNode:
    """Resolve a BinaryNode or BinaryTree to its root node."""
    root = getattr(tree, "node", tree)
    if not isinstance(root, binarynode.BinaryNode):
        raise TypeError(f"Expect a BinaryNode or BinaryTree, received {type(tree)!r}")
    return root


def _slot_from_path(path: Sequence[str]) -> int:
    """Return the one-based heap slot at the end of a left/right path."""
    slot = 1
    for side in path:
        if side == LEFT:
            slot = slot * 2
        elif side == RIGHT:
            slot = slot * 2 + 1
        else:
            raise ValueError(f"Path must contain only 'L' or 'R', received {path!r}")
    return slot


def _slot_sides(slot: int) -> tuple[str, ...]:
    """Return the left/right path leading to a one-based heap slot."""
    if slot < 1:
        raise ValueError(f"Slot number must be positive, received {slot!r}")
    sides = []
    while slot > 1:
        sides.append(RIGHT if slot & 1 else LEFT)
        slot //= 2
    return tuple(reversed(sides))


def slot_to_path(slot: int) -> tuple[str, ...]:
    """Return the left/right sides leading from a volume root to ``slot``.

    Examples:
        >>> from bigtree.binarytree.volumes import slot_to_path
        >>> slot_to_path(7)
        ('R', 'R')
    """
    return _slot_sides(slot)


def path_to_slot(path: str | Iterable[str]) -> int:
    """Return the one-based slot for a left/right path.

    Examples:
        >>> from bigtree.binarytree.volumes import path_to_slot
        >>> path_to_slot("RL")
        6
    """
    return _slot_from_path(_norm_path(path))


def _path_text(path: Sequence[str]) -> str:
    return "".join(path)


def _norm_path(value: Any) -> tuple[str, ...]:
    """Normalise a path given as a string, list, or tuple of L/R sides."""
    if value is None:
        return ()
    if isinstance(value, str):
        path = tuple(value)
    else:
        path = tuple(str(side) for side in value)
    if any(side not in (LEFT, RIGHT) for side in path):
        raise ValueError(f"Path must contain only 'L' or 'R', received {value!r}")
    return path


def _json_value(value: Any) -> Any:
    """Keep JSON output usable for common scalar internal ids."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _default_internal_id(node: binarynode.BinaryNode) -> Any:
    """Read an internal id without consulting a display-name attribute.

    BigTree nodes use ``node_name`` as their identity.  Work orders may attach
    an explicit ``internal_id`` or ``id`` attribute to keep that identity
    separate from a display label.
    """
    for attr in ("internal_id", "id"):
        if hasattr(node, attr):
            value = getattr(node, attr)
            if value is not None:
                return value
    return node.node_name


@dataclass(frozen=True)
class _IndexedNode:
    internal_id: Any
    node: binarynode.BinaryNode
    path: tuple[str, ...]
    order: int

    @property
    def depth(self) -> int:
        return len(self.path)


@dataclass(frozen=True)
class _NodeIndex:
    by_id: Mapping[Any, _IndexedNode]
    by_identity: Mapping[int, _IndexedNode]

    def lookup(self, value: Any) -> Any:
        """Resolve an internal id or an actual node object to its internal id.

        Display names are never matched here.  A work order must identify parts
        by internal id (or by the node object itself); two parts may show the
        same label without becoming interchangeable.
        """
        if isinstance(value, binarynode.BinaryNode):
            item = self.by_identity.get(id(value))
            if item is not None:
                return item.internal_id
            return value.node_name
        if value in self.by_id:
            return value
        text = str(value)
        if text in self.by_id:
            return text
        return value


def _build_index(
    root: binarynode.BinaryNode,
    id_attr: str | None = None,
    id_getter: Callable[[binarynode.BinaryNode], Any] | None = None,
) -> _NodeIndex:
    if id_getter is not None:

        def getter(node: binarynode.BinaryNode) -> Any:
            return id_getter(node)

    elif id_attr is not None:

        def getter(node: binarynode.BinaryNode) -> Any:
            if not hasattr(node, id_attr):
                raise ValueError(
                    f"Node {node.node_name!r} has no internal id attribute "
                    f"{id_attr!r}"
                )
            return getattr(node, id_attr)

    else:
        getter = _default_internal_id

    by_id: dict[Any, _IndexedNode] = {}
    by_identity: dict[int, _IndexedNode] = {}
    stack: list[tuple[binarynode.BinaryNode, tuple[str, ...]]] = [(root, ())]
    order = 0
    while stack:
        node, path = stack.pop()
        internal_id = getter(node)
        if internal_id in by_id:
            raise ValueError(
                f"Duplicate internal id {internal_id!r}; provide a unique "
                "id_attr or id_getter instead of relying on display names"
            )
        item = _IndexedNode(internal_id, node, path, order)
        by_id[internal_id] = item
        by_identity[id(node)] = item
        order += 1
        if node.right is not None:
            stack.append((node.right, path + (RIGHT,)))
        if node.left is not None:
            stack.append((node.left, path + (LEFT,)))
    return _NodeIndex(by_id=by_id, by_identity=by_identity)


def index_by_internal_id(
    tree: Any,
    id_attr: str | None = None,
    id_getter: Callable[[binarynode.BinaryNode], Any] | None = None,
) -> dict[Any, binarynode.BinaryNode]:
    """Return a mapping from internal id to the node in the original tree.

    Args:
        tree: original ``BinaryNode`` root or ``BinaryTree``.
        id_attr: optional node attribute to use as the internal id.  When omitted,
            ``internal_id``, ``id`` and finally ``node_name`` are used in that
            order.
        id_getter: optional callable for fully custom internal ids.
    """
    root = _root_of(tree)
    index = _build_index(root, id_attr=id_attr, id_getter=id_getter)
    return {internal_id: item.node for internal_id, item in index.by_id.items()}


@dataclass(frozen=True)
class RootRequirement:
    """What one approved root really needs for one requested part."""

    request_internal_id: Any
    root_internal_id: Any
    ancestor: bool
    slot: int | None
    connector_rows: int | None
    rows: int | None
    required_slots: tuple[int, ...] = ()
    max_slot_ok: bool = False
    max_rows_ok: bool = False
    root_original_path: str = ""
    request_original_path: str = ""
    reason: str = ""

    @property
    def feasible(self) -> bool:
        return self.ancestor and self.max_slot_ok and self.max_rows_ok

    @property
    def connector_count(self) -> int | None:
        """Alias for the number of connector records."""
        return self.connector_rows

    @property
    def required_slot(self) -> int | None:
        """Alias for the slot number under this root."""
        return self.slot

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_internal_id": _json_value(self.request_internal_id),
            "root_internal_id": _json_value(self.root_internal_id),
            "ancestor": self.ancestor,
            "slot": self.slot,
            "connector_rows": self.connector_rows,
            "rows": self.rows,
            "required_slots": list(self.required_slots),
            "max_slot_ok": self.max_slot_ok,
            "max_rows_ok": self.max_rows_ok,
            "root_original_path": self.root_original_path,
            "request_original_path": self.request_original_path,
            "reason": self.reason,
            "feasible": self.feasible,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RootRequirement:
        return cls(
            request_internal_id=data.get("request_internal_id"),
            root_internal_id=data.get("root_internal_id"),
            ancestor=bool(data.get("ancestor", False)),
            slot=data.get("slot"),
            connector_rows=data.get("connector_rows"),
            rows=data.get("rows"),
            required_slots=tuple(data.get("required_slots", ())),
            max_slot_ok=bool(data.get("max_slot_ok", False)),
            max_rows_ok=bool(data.get("max_rows_ok", False)),
            root_original_path=str(data.get("root_original_path", "")),
            request_original_path=str(data.get("request_original_path", "")),
            reason=str(data.get("reason", "")),
        )


@dataclass(frozen=True)
class UndeliverableRequest:
    """A request with no feasible approved root."""

    internal_id: Any
    display_name: str | None
    requirements: tuple[RootRequirement, ...] = ()

    @property
    def candidates(self) -> tuple[RootRequirement, ...]:
        return self.requirements

    def to_dict(self) -> dict[str, Any]:
        return {
            "internal_id": _json_value(self.internal_id),
            "display_name": self.display_name,
            "requirements": [
                requirement.to_dict() for requirement in self.requirements
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UndeliverableRequest:
        return cls(
            internal_id=data.get("internal_id"),
            display_name=data.get("display_name"),
            requirements=tuple(
                RootRequirement.from_dict(requirement)
                for requirement in data.get("requirements", ())
            ),
        )


class UndeliverableRequestError(ValueError):
    """Raised by ``plan_volumes(..., strict=True)`` for infeasible requests."""

    def __init__(self, requests: Iterable[UndeliverableRequest]):
        self.requests = tuple(requests)
        super().__init__(self._message())

    def _message(self) -> str:
        parts = []
        for request in self.requests:
            root_details = []
            for requirement in request.requirements:
                if not requirement.ancestor:
                    root_details.append(
                        f"root {requirement.root_internal_id!r}: "
                        f"{requirement.reason or 'not an ancestor'}"
                    )
                else:
                    root_details.append(
                        f"root {requirement.root_internal_id!r}: slot "
                        f"{requirement.slot}, connector rows "
                        f"{requirement.connector_rows}, rows {requirement.rows}"
                    )
            if not root_details:
                root_details.append("no approved root in the work order")
            parts.append(
                f"request {request.internal_id!r} "
                f"({request.display_name!r}) - " + "; ".join(root_details)
            )
        return "Cannot deliver: " + " | ".join(parts)

    @property
    def requirements(self) -> dict[Any, tuple[RootRequirement, ...]]:
        return {
            request.internal_id: request.requirements for request in self.requests
        }

    @property
    def internal_ids(self) -> tuple[Any, ...]:
        return tuple(request.internal_id for request in self.requests)


@dataclass(frozen=True)
class VolumeEntry:
    """One real record in a volume; empty slots are deliberately absent."""

    slot: int
    path: str
    internal_id: Any
    requested: bool
    display_name: str = ""
    original_path: str = ""

    @property
    def sides(self) -> tuple[str, ...]:
        return _norm_path(self.path)

    @property
    def original_sides(self) -> tuple[str, ...]:
        return _norm_path(self.original_path)

    @property
    def depth(self) -> int:
        return len(self.sides)

    @property
    def kind(self) -> str:
        return "requested" if self.requested else "connector"

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "path": self.path,
            "sides": list(self.sides),
            "internal_id": _json_value(self.internal_id),
            "requested": self.requested,
            "display_name": self.display_name,
            "original_path": self.original_path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VolumeEntry:
        if "sides" in data:
            path = _path_text(_norm_path(data["sides"]))
        else:
            path = _path_text(_norm_path(data.get("path", "")))
        return cls(
            slot=int(data["slot"]),
            path=path,
            internal_id=data["internal_id"],
            requested=bool(data.get("requested", False)),
            display_name=str(data.get("display_name", "")),
            original_path=str(data.get("original_path", "")),
        )


@dataclass(frozen=True)
class Volume:
    """A recheckable volume rooted at one original node."""

    root_internal_id: Any
    entries: tuple[VolumeEntry, ...] = field(default_factory=tuple)

    @property
    def root_entry(self) -> VolumeEntry:
        for entry in self.entries:
            if entry.slot == 1:
                return entry
        raise ValueError("Volume has no root entry at slot 1")

    @property
    def rows(self) -> int:
        return len(self.entries)

    @property
    def connector_rows(self) -> int:
        return sum(1 for entry in self.entries if not entry.requested)

    @property
    def requested_ids(self) -> tuple[Any, ...]:
        return tuple(entry.internal_id for entry in self.entries if entry.requested)

    @property
    def connector_ids(self) -> tuple[Any, ...]:
        return tuple(
            entry.internal_id for entry in self.entries if not entry.requested
        )

    @property
    def max_slot(self) -> int:
        return max((entry.slot for entry in self.entries), default=0)

    @property
    def slot_map(self) -> dict[int, Any]:
        return {entry.slot: entry.internal_id for entry in self.entries}

    @property
    def layout(self) -> dict[int, Any]:
        """Alias for :attr:`slot_map`."""
        return self.slot_map

    @property
    def recorded_slots(self) -> tuple[int, ...]:
        """Return the slots that hold a real record, in ascending order."""
        return tuple(sorted(self.slot_map))

    @property
    def slot_table(self) -> tuple[tuple[int, Any], ...]:
        """Return ``(slot, internal_id)`` for every real record."""
        return tuple(
            (entry.slot, entry.internal_id)
            for entry in sorted(self.entries, key=lambda item: item.slot)
        )

    def receipt_for(self, internal_id: Any) -> VolumeEntry | None:
        for entry in self.entries:
            if entry.requested and entry.internal_id == internal_id:
                return entry
        return None

    def find_slot(self, slot: int) -> VolumeEntry | None:
        for entry in self.entries:
            if entry.slot == slot:
                return entry
        return None

    def empty_slots(self) -> tuple[int, ...]:
        """Return addresses inside the used envelope that hold no record.

        The envelope is bounded by the deepest real record.  This reports actual
        holes only; it never expands a long branch into placeholder records.
        """
        return tuple(
            slot
            for slot in range(1, self.max_slot + 1)
            if self.find_slot(slot) is None
        )

    @property
    def empty_slot_numbers(self) -> tuple[int, ...]:
        return self.empty_slots()

    def to_tree(self, node_type: type[T] = binarynode.BinaryNode) -> T:
        """Rebuild the volume as a real BinaryNode tree.

        Children are attached to their recorded left/right side directly, so a
        blank left slot stays blank even when a right child is present.
        """
        nodes: dict[str, T] = {}
        for entry in sorted(
            self.entries, key=lambda item: (len(item.sides), item.slot)
        ):
            node = node_type(
                str(entry.internal_id),
                internal_id=entry.internal_id,
                display_name=entry.display_name,
                slot=entry.slot,
                source_path=entry.original_path,
                requested=entry.requested,
            )
            nodes[entry.path] = node
            if entry.sides:
                parent_path = _path_text(entry.sides[:-1])
                if parent_path not in nodes:
                    raise ValueError(
                        f"Volume entry at {entry.path!r} has no parent connector"
                    )
                parent = nodes[parent_path]
                setattr(parent, _SIDE_TO_ATTR[entry.sides[-1]], node)
        if "" not in nodes:
            raise ValueError("Volume has no root entry")
        return nodes[""]

    rebuild = to_tree

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_internal_id": _json_value(self.root_internal_id),
            "rows": self.rows,
            "connector_rows": self.connector_rows,
            "max_slot": self.max_slot,
            "slot_map": {str(k): _json_value(v) for k, v in self.slot_map.items()},
            "entries": [entry.to_dict() for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Volume:
        entries = tuple(
            VolumeEntry.from_dict(entry) for entry in data.get("entries", ())
        )
        return cls(root_internal_id=data["root_internal_id"], entries=entries)


@dataclass(frozen=True)
class DeliveryReceipt:
    """The single receipt for one requested part."""

    internal_id: Any
    display_name: str
    volume_index: int
    root_internal_id: Any
    slot: int
    path: str
    original_path: str

    @property
    def sides(self) -> tuple[str, ...]:
        return _norm_path(self.path)

    @property
    def original_sides(self) -> tuple[str, ...]:
        return _norm_path(self.original_path)

    def to_dict(self) -> dict[str, Any]:
        return {
            "internal_id": _json_value(self.internal_id),
            "display_name": self.display_name,
            "volume_index": self.volume_index,
            "root_internal_id": _json_value(self.root_internal_id),
            "slot": self.slot,
            "path": self.path,
            "sides": list(self.sides),
            "original_path": self.original_path,
            "original_sides": list(self.original_sides),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeliveryReceipt:
        return cls(
            internal_id=data["internal_id"],
            display_name=str(data.get("display_name", "")),
            volume_index=int(data["volume_index"]),
            root_internal_id=data["root_internal_id"],
            slot=int(data["slot"]),
            path=_path_text(
                _norm_path(data["sides"])
                if "sides" in data
                else data.get("path", "")
            ),
            original_path=_path_text(
                _norm_path(data["original_sides"])
                if "original_sides" in data
                else data.get("original_path", "")
            ),
        )


@dataclass(frozen=True)
class DeliveryPlan:
    """A minimum-volume delivery plan.

    A plan with ``deliverable == False`` still carries the optimal plan for
    every request that *is* feasible, plus one ``UndeliverableRequest`` with the
    real slot and connector count under each approved root for every request
    that is not.
    """

    volumes: tuple[Volume, ...] = ()
    receipts: tuple[DeliveryReceipt, ...] = ()
    original_tree_root_id: Any = None
    id_attr: str | None = None
    total_connector_rows: int = 0
    undeliverable: tuple[UndeliverableRequest, ...] = ()
    max_slot: int | None = None
    max_rows: int | None = None

    @property
    def volume_count(self) -> int:
        return len(self.volumes)

    @property
    def connector_rows(self) -> int:
        return sum(volume.connector_rows for volume in self.volumes)

    @property
    def total_rows(self) -> int:
        return sum(volume.rows for volume in self.volumes)

    @property
    def deliverable(self) -> bool:
        return not self.undeliverable

    @property
    def ok(self) -> bool:
        return self.deliverable

    @property
    def undeliverable_requests(self) -> tuple[UndeliverableRequest, ...]:
        return self.undeliverable

    @property
    def requirements(self) -> dict[Any, tuple[RootRequirement, ...]]:
        return {
            request.internal_id: request.requirements
            for request in self.undeliverable
        }

    @property
    def requested_ids(self) -> tuple[Any, ...]:
        return tuple(receipt.internal_id for receipt in self.receipts)

    @property
    def slot_table(self) -> tuple[tuple[int, Any, Any], ...]:
        """Return ``(volume_index, slot, internal_id)`` for every receipt."""
        return tuple(
            (receipt.volume_index, receipt.slot, receipt.internal_id)
            for receipt in self.receipts
        )

    def receipt(self, internal_id: Any) -> DeliveryReceipt | None:
        """Alias for :meth:`receipt_for`."""
        return self.receipt_for(internal_id)

    def receipt_for(self, internal_id: Any) -> DeliveryReceipt | None:
        for receipt in self.receipts:
            if receipt.internal_id == internal_id:
                return receipt
        return None

    def rebuild(
        self,
        volume_index: int = 0,
        node_type: type[T] = binarynode.BinaryNode,
    ) -> T:
        """Rebuild one volume, defaulting to the first one."""
        if not 0 <= volume_index < len(self.volumes):
            raise IndexError(
                f"Volume index {volume_index} out of range for "
                f"{len(self.volumes)} volumes"
            )
        return self.volumes[volume_index].to_tree(node_type=node_type)

    def rebuild_all(
        self, node_type: type[T] = binarynode.BinaryNode
    ) -> tuple[T, ...]:
        return tuple(volume.to_tree(node_type=node_type) for volume in self.volumes)

    def raise_if_undeliverable(self) -> None:
        if self.undeliverable:
            raise UndeliverableRequestError(self.undeliverable)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": "bigtree-volume-plan",
            "version": 1,
            "slot_numbering": {
                "root": 1,
                "left": "2*parent",
                "right": "2*parent+1",
            },
            "original_tree_root_id": _json_value(self.original_tree_root_id),
            "id_attr": self.id_attr,
            "max_slot": self.max_slot,
            "max_rows": self.max_rows,
            "deliverable": self.deliverable,
            "volume_count": self.volume_count,
            "connector_rows": self.connector_rows,
            "total_rows": self.total_rows,
            "volumes": [volume.to_dict() for volume in self.volumes],
            "receipts": [receipt.to_dict() for receipt in self.receipts],
            "undeliverable": [
                request.to_dict() for request in self.undeliverable
            ],
        }

    def to_json(self, **kwargs: Any) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, **kwargs)

    def write(self, path: str, **kwargs: Any) -> None:
        write_plan(path, self, **kwargs)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeliveryPlan:
        if data.get("format") != "bigtree-volume-plan":
            raise ValueError("Not a bigtree volume plan")
        volumes = tuple(Volume.from_dict(volume) for volume in data["volumes"])
        receipts = tuple(
            DeliveryReceipt.from_dict(receipt) for receipt in data.get("receipts", ())
        )
        undeliverable = tuple(
            UndeliverableRequest.from_dict(request)
            for request in data.get("undeliverable", ())
        )
        return cls(
            volumes=volumes,
            receipts=receipts,
            original_tree_root_id=data.get("original_tree_root_id"),
            id_attr=data.get("id_attr"),
            total_connector_rows=int(
                data.get("connector_rows", sum(v.connector_rows for v in volumes))
            ),
            undeliverable=undeliverable,
            max_slot=data.get("max_slot"),
            max_rows=data.get("max_rows"),
        )

    @classmethod
    def from_json(cls, text: str) -> DeliveryPlan:
        return cls.from_dict(json.loads(text))


@dataclass(frozen=True)
class _RequestSpec:
    internal_id: Any
    allowed_roots: tuple[Any, ...]
    display_name: str
    position: int


@dataclass(frozen=True)
class _VolumeOption:
    mask: int
    root_internal_id: Any
    root_order: int
    entries: tuple[VolumeEntry, ...]
    connector_rows: int
    rows: int
    max_slot: int
    slot_sum: int


def _roots_from_value(value: Any) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, Mapping):
        if any(
            key in value
            for key in ("roots", "approved_roots", "allowed_roots", "root")
        ):
            return _roots_from_value(
                value.get(
                    "roots",
                    value.get(
                        "approved_roots",
                        value.get("allowed_roots", value.get("root")),
                    ),
                )
            )
        if "internal_id" in value or "id" in value:
            return (value.get("internal_id", value.get("id")),)
        return tuple(value.keys())
    if isinstance(value, binarynode.BinaryNode):
        return (value,)
    if isinstance(value, (str, bytes)):
        return (value,)
    try:
        return tuple(value)
    except TypeError:
        return (value,)


def _request_field(item: Mapping[str, Any]) -> Any:
    for key in ("internal_id", "id", "node_name", "name"):
        if key in item:
            return item[key]
    raise ValueError(f"Request entry has no internal id: {item!r}")


def _normalise_requests(
    requests: Any,
    roots: Mapping[Any, Any] | None,
    index: _NodeIndex,
) -> tuple[_RequestSpec, ...]:
    """Accept a mapping, request mappings, pairs, or ids with a roots mapping."""
    accumulated: dict[Any, dict[str, Any]] = {}
    order: list[Any] = []

    def add(raw_id: Any, allowed: Any, display: Any = None) -> None:
        canonical = index.lookup(raw_id)
        if canonical not in accumulated:
            accumulated[canonical] = {"roots": [], "display_name": display}
            order.append(canonical)
        if display is not None and not accumulated[canonical]["display_name"]:
            accumulated[canonical]["display_name"] = display
        for root in _roots_from_value(allowed):
            root_id = index.lookup(root)
            if root_id not in accumulated[canonical]["roots"]:
                accumulated[canonical]["roots"].append(root_id)

    def allowed_from_roots_mapping(raw_id: Any) -> Any:
        if roots is None:
            return None
        direct = roots.get(raw_id)
        if direct is not None:
            return direct
        canonical = index.lookup(raw_id)
        for root_key, root_value in roots.items():
            if index.lookup(root_key) == canonical:
                return root_value
        return None

    if requests is None:
        if roots is None:
            raise ValueError("Provide requests and their approved roots")
        for internal_id, allowed in roots.items():
            add(internal_id, allowed)
    elif isinstance(requests, Mapping):
        for internal_id, value in requests.items():
            if isinstance(value, Mapping) and any(
                key in value
                for key in ("roots", "approved_roots", "allowed_roots", "root")
            ):
                add(
                    internal_id,
                    value,
                    value.get("display_name", value.get("label")),
                )
            else:
                add(internal_id, value)
    else:
        for entry in requests:
            if isinstance(entry, binarynode.BinaryNode):
                add(entry, allowed_from_roots_mapping(entry))
            elif isinstance(entry, Mapping):
                internal_id = _request_field(entry)
                allowed = entry.get(
                    "roots",
                    entry.get("approved_roots", entry.get("allowed_roots")),
                )
                if allowed is None:
                    allowed = allowed_from_roots_mapping(internal_id)
                add(
                    internal_id,
                    allowed,
                    entry.get("display_name", entry.get("label")),
                )
            elif isinstance(entry, (tuple, list)):
                if len(entry) == 2:
                    add(entry[0], entry[1])
                elif len(entry) == 3:
                    add(entry[0], entry[1], entry[2])
                else:
                    raise ValueError(
                        f"Request tuple must have 2 or 3 values, received {entry!r}"
                    )
            else:
                add(entry, allowed_from_roots_mapping(entry))

    specs = []
    for position, internal_id in enumerate(order):
        item = accumulated[internal_id]
        node = index.by_id.get(internal_id)
        display = item["display_name"]
        if display is None and node is not None:
            display = getattr(node.node, "display_name", node.node.node_name)
        specs.append(
            _RequestSpec(
                internal_id=internal_id,
                allowed_roots=tuple(item["roots"]),
                display_name=str(display) if display is not None else "",
                position=position,
            )
        )
    return tuple(specs)


def _requirement_for(
    index: _NodeIndex,
    request_id: Any,
    root_id: Any,
    max_slot: int,
    max_rows: int,
) -> RootRequirement:
    request = index.by_id.get(request_id)
    root = index.by_id.get(root_id)
    if request is None:
        return RootRequirement(
            request_internal_id=request_id,
            root_internal_id=root_id,
            ancestor=False,
            slot=None,
            connector_rows=None,
            rows=None,
            reason="request internal id not found in the original tree",
        )
    if root is None:
        return RootRequirement(
            request_internal_id=request_id,
            root_internal_id=root_id,
            ancestor=False,
            slot=None,
            connector_rows=None,
            rows=None,
            request_original_path=_path_text(request.path),
            reason="approved root not found in the original tree",
        )

    root_depth = len(root.path)
    if request.path[:root_depth] != root.path:
        return RootRequirement(
            request_internal_id=request_id,
            root_internal_id=root_id,
            ancestor=False,
            slot=None,
            connector_rows=None,
            rows=None,
            root_original_path=_path_text(root.path),
            request_original_path=_path_text(request.path),
            reason="approved root is not an ancestor of the requested part",
        )

    relative = request.path[root_depth:]
    slot = _slot_from_path(relative)
    connector_rows = len(relative)
    rows = connector_rows + 1
    required_slots = tuple(
        _slot_from_path(relative[:idx]) for idx in range(len(relative) + 1)
    )
    max_slot_ok = slot <= max_slot
    max_rows_ok = rows <= max_rows
    problems = []
    if not max_slot_ok:
        problems.append(f"slot {slot} exceeds limit {max_slot}")
    if not max_rows_ok:
        problems.append(f"{rows} rows exceeds limit {max_rows}")
    return RootRequirement(
        request_internal_id=request_id,
        root_internal_id=root_id,
        ancestor=True,
        slot=slot,
        connector_rows=connector_rows,
        rows=rows,
        required_slots=required_slots,
        max_slot_ok=max_slot_ok,
        max_rows_ok=max_rows_ok,
        root_original_path=_path_text(root.path),
        request_original_path=_path_text(request.path),
        reason="fits" if not problems else "; ".join(problems),
    )


def _item_at_path(
    root_item: _IndexedNode,
    relative_path: tuple[str, ...],
    index: _NodeIndex,
) -> _IndexedNode:
    node = root_item.node
    for side in relative_path:
        node = getattr(node, _SIDE_TO_ATTR[side])
        if node is None:  # pragma: no cover - defensive
            raise ValueError(
                f"Original tree path {_path_text(root_item.path + relative_path)!r} "
                "does not exist"
            )
    item = index.by_identity.get(id(node))
    if item is None:  # pragma: no cover - defensive
        raise ValueError("Node is missing from the internal id index")
    return item


def _collect_options_for_root(
    index: _NodeIndex,
    requests: Sequence[_RequestSpec],
    root_item: _IndexedNode,
    candidates: Sequence[int],
    max_slot: int,
    max_rows: int,
) -> list[_VolumeOption]:
    """Enumerate every feasible request subset for one volume root."""
    rel_paths = {
        bit: index.by_id[requests[bit].internal_id].path[len(root_item.path) :]
        for bit in candidates
    }
    options_by_mask: dict[int, _VolumeOption] = {}

    def record(mask: int, prefixes: frozenset[str], max_used_slot: int) -> None:
        if not mask or mask in options_by_mask:
            return
        assigned = {
            requests[bit].internal_id
            for bit in range(len(requests))
            if (mask >> bit) & 1
        }
        display_by_id = {
            request.internal_id: request.display_name for request in requests
        }
        entries = []
        slot_sum = 0
        for path_text in prefixes:
            path = _norm_path(path_text)
            slot = _slot_from_path(path)
            item = _item_at_path(root_item, path, index)
            requested = item.internal_id in assigned
            entries.append(
                VolumeEntry(
                    slot=slot,
                    path=path_text,
                    internal_id=item.internal_id,
                    requested=requested,
                    display_name=(
                        display_by_id.get(item.internal_id, "") if requested else ""
                    ),
                    original_path=_path_text(item.path),
                )
            )
            slot_sum += slot
        entries.sort(key=lambda item: (item.depth, item.slot))
        requested_count = mask.bit_count()
        option = _VolumeOption(
            mask=mask,
            root_internal_id=root_item.internal_id,
            root_order=root_item.order,
            entries=tuple(entries),
            connector_rows=len(entries) - requested_count,
            rows=len(entries),
            max_slot=max_used_slot,
            slot_sum=slot_sum,
        )
        options_by_mask[mask] = option

    def dfs(
        start: int,
        mask: int,
        prefixes: frozenset[str],
        max_used_slot: int,
    ) -> None:
        if mask:
            record(mask, prefixes, max_used_slot)
        for position in range(start, len(candidates)):
            bit = candidates[position]
            path = rel_paths[bit]
            new_prefixes = set(prefixes)
            for idx in range(len(path) + 1):
                new_prefixes.add(_path_text(path[:idx]))
            new_prefix_set = frozenset(new_prefixes)
            new_max_slot = max(max_used_slot, _slot_from_path(path))
            if len(new_prefix_set) > max_rows or new_max_slot > max_slot:
                continue
            dfs(
                position + 1,
                mask | (1 << bit),
                new_prefix_set,
                new_max_slot,
            )

    dfs(0, 0, frozenset({""}), 1)
    return list(options_by_mask.values())


def _option_key(option: _VolumeOption) -> tuple[Any, ...]:
    return (
        option.connector_rows,
        option.rows,
        option.slot_sum,
        option.root_order,
        option.mask,
        str(option.root_internal_id),
    )


def _build_volume(
    options: Sequence[_VolumeOption], requests: Sequence[_RequestSpec]
) -> tuple[Volume, ...]:
    return tuple(
        Volume(root_internal_id=option.root_internal_id, entries=option.entries)
        for option in options
    )


def _partial_plan(
    index: _NodeIndex,
    specs: Sequence[_RequestSpec],
    feasible_bits: Sequence[int],
    options: Sequence[_VolumeOption],
    max_slot: int,
    max_rows: int,
) -> tuple[tuple[_VolumeOption, ...], tuple[DeliveryReceipt, ...]]:
    if not feasible_bits:
        return (), ()

    options_by_bit: dict[int, list[_VolumeOption]] = {bit: [] for bit in feasible_bits}
    for option in options:
        for bit in feasible_bits:
            if (option.mask >> bit) & 1:
                options_by_bit[bit].append(option)
    for bit in feasible_bits:
        options_by_bit[bit].sort(key=_option_key)

    full_mask = 0
    for bit in feasible_bits:
        full_mask |= 1 << bit

    # Costs are (volume count, connector rows, total rows, total slots).  A
    # lexicographic shortest path over covered masks is exact because each
    # request must appear in exactly one volume's requested set.
    start_cost = (0, 0, 0, 0)
    costs: dict[int, tuple[int, int, int, int]] = {0: start_cost}
    predecessor: dict[int, tuple[int, _VolumeOption]] = {}
    heap: list[tuple[int, int, int, int, int]] = [(0, 0, 0, 0, 0)]
    final_mask = None
    while heap:
        volume_count, connector_rows, total_rows, slot_sum, covered = (
            heapq.heappop(heap)
        )
        if costs.get(covered) != (
            volume_count,
            connector_rows,
            total_rows,
            slot_sum,
        ):
            continue
        if covered == full_mask:
            final_mask = covered
            break
        uncovered = full_mask & ~covered
        bit = (uncovered & -uncovered).bit_length() - 1
        for option in options_by_bit.get(bit, ()):
            if option.mask & covered:
                continue
            new_covered = covered | option.mask
            candidate = (
                volume_count + 1,
                connector_rows + option.connector_rows,
                total_rows + option.rows,
                slot_sum + option.slot_sum,
            )
            if new_covered not in costs or candidate < costs[new_covered]:
                costs[new_covered] = candidate
                predecessor[new_covered] = (covered, option)
                heapq.heappush(heap, (_cost_with_mask(candidate, new_covered)))

    if final_mask is None:
        return (), ()

    chosen: list[_VolumeOption] = []
    mask = final_mask
    while mask:
        previous, option = predecessor[mask]
        chosen.append(option)
        mask = previous
    chosen.reverse()

    receipts = []
    for volume_index, option in enumerate(chosen):
        for entry in option.entries:
            if entry.requested:
                receipt = DeliveryReceipt(
                    internal_id=entry.internal_id,
                    display_name=entry.display_name,
                    volume_index=volume_index,
                    root_internal_id=option.root_internal_id,
                    slot=entry.slot,
                    path=entry.path,
                    original_path=entry.original_path,
                )
                receipts.append(receipt)
    receipts.sort(key=lambda receipt: _request_position(receipt.internal_id, specs))
    return tuple(chosen), tuple(receipts)


def _cost_with_mask(
    cost: tuple[int, int, int, int], mask: int
) -> tuple[int, int, int, int, int]:
    return cost + (mask,)


def _request_position(internal_id: Any, specs: Sequence[_RequestSpec]) -> int:
    for spec in specs:
        if spec.internal_id == internal_id:
            return spec.position
    return len(specs)


def plan_volumes(
    tree: Any,
    requests: Any = None,
    max_slot: int | None = None,
    max_rows: int | None = None,
    *,
    roots: Mapping[Any, Any] | None = None,
    id_attr: str | None = None,
    id_getter: Callable[[binarynode.BinaryNode], Any] | None = None,
    slot_limit: int | None = None,
    row_limit: int | None = None,
    max_slot_number: int | None = None,
    max_records: int | None = None,
    strict: bool = False,
) -> DeliveryPlan:
    """Plan the minimum number of volumes for a set of requested parts.

    Args:
        tree: original binary tree, either a ``BinaryNode`` root or ``BinaryTree``.
        requests: a mapping of internal id to approved roots, a sequence of
            request mappings with ``internal_id`` and ``roots`` keys, a sequence
            of ``(internal_id, roots)`` pairs, or a sequence of ids when
            ``roots`` supplies the approved roots separately.
        max_slot: largest slot number each volume can recognise.
        max_rows: largest number of real records (requested + connectors) per
            volume.  Empty slots do not count.
        roots: optional mapping of internal id to approved roots.
        id_attr: node attribute holding the internal id.  When omitted,
            ``internal_id``, ``id`` and finally ``node_name`` are used.
        id_getter: optional callable to read internal ids instead of ``id_attr``.
        slot_limit: alias for ``max_slot``.
        row_limit: alias for ``max_rows``.
        max_slot_number: alias for ``max_slot``.
        max_records: alias for ``max_rows``.
        strict: if True, raise :class:`UndeliverableRequestError` instead of
            returning a plan whose ``undeliverable`` field explains why a
            request cannot be delivered.

    Returns:
        A plan with the fewest volumes, then the fewest connector rows, then
        the fewest total rows.  Every requested part has exactly one receipt
        carrying its slot and full original left/right path.
    """
    if max_slot is None:
        max_slot = slot_limit if slot_limit is not None else max_slot_number
    if max_rows is None:
        max_rows = row_limit if row_limit is not None else max_records
    if max_slot is None or max_rows is None:
        raise TypeError("Both max_slot and max_rows must be provided")
    if max_slot < 1 or max_rows < 1:
        raise ValueError("max_slot and max_rows must be positive")

    root = _root_of(tree)
    index = _build_index(root, id_attr=id_attr, id_getter=id_getter)
    specs = _normalise_requests(requests, roots, index)

    requirements_by_request: dict[Any, tuple[RootRequirement, ...]] = {}
    feasible_roots_by_bit: dict[int, tuple[Any, ...]] = {}
    undeliverable: list[UndeliverableRequest] = []

    for bit, spec in enumerate(specs):
        requirements = tuple(
            _requirement_for(index, spec.internal_id, root_id, max_slot, max_rows)
            for root_id in spec.allowed_roots
        )
        requirements_by_request[spec.internal_id] = requirements
        feasible = tuple(
            requirement.root_internal_id
            for requirement in requirements
            if requirement.feasible
        )
        feasible_roots_by_bit[bit] = feasible
        if not feasible:
            item = index.by_id.get(spec.internal_id)
            undeliverable.append(
                UndeliverableRequest(
                    internal_id=spec.internal_id,
                    display_name=(
                        spec.display_name
                        if spec.display_name
                        else item.node.node_name
                        if item is not None
                        else None
                    ),
                    requirements=requirements,
                )
            )

    if undeliverable and strict:
        raise UndeliverableRequestError(undeliverable)

    feasible_bits = tuple(
        bit for bit in range(len(specs)) if feasible_roots_by_bit[bit]
    )

    # Only approved roots that can serve at least one feasible request need
    # options.  This keeps the search away from unrelated parts of a large tree.
    candidate_roots: list[Any] = []
    for bit in feasible_bits:
        for root_id in feasible_roots_by_bit[bit]:
            if root_id not in candidate_roots:
                candidate_roots.append(root_id)
    candidate_roots.sort(key=lambda root_id: index.by_id[root_id].order)

    options: list[_VolumeOption] = []
    for root_id in candidate_roots:
        candidates = [
            bit for bit in feasible_bits if root_id in feasible_roots_by_bit[bit]
        ]
        options.extend(
            _collect_options_for_root(
                index,
                specs,
                index.by_id[root_id],
                candidates,
                max_slot,
                max_rows,
            )
        )

    chosen, receipts = _partial_plan(
        index, specs, feasible_bits, options, max_slot, max_rows
    )
    volumes = _build_volume(chosen, specs)

    if not chosen and feasible_bits:
        # This can only happen if an internal id vanished between indexing and
        # planning; surface it as undeliverable rather than pretending success.
        for bit in feasible_bits:
            spec = specs[bit]
            undeliverable.append(
                UndeliverableRequest(
                    internal_id=spec.internal_id,
                    display_name=spec.display_name or None,
                    requirements=requirements_by_request[spec.internal_id],
                )
            )
        if strict:
            raise UndeliverableRequestError(undeliverable)

    return DeliveryPlan(
        volumes=volumes,
        receipts=receipts,
        original_tree_root_id=_internal_id_of(root, index),
        id_attr=id_attr,
        total_connector_rows=sum(volume.connector_rows for volume in volumes),
        undeliverable=tuple(undeliverable),
        max_slot=max_slot,
        max_rows=max_rows,
    )


def _internal_id_of(root: binarynode.BinaryNode, index: _NodeIndex) -> Any:
    item = index.by_identity.get(id(root))
    return item.internal_id if item is not None else root.node_name


def write_plan(path: str, plan: DeliveryPlan, **kwargs: Any) -> None:
    """Write a plan to JSON so that it can be reopened later."""
    with open(path, "w", encoding="utf-8") as file:
        file.write(plan.to_json(**kwargs))


def read_plan(path: str) -> DeliveryPlan:
    """Read a plan previously written by :func:`write_plan`."""
    with open(path, encoding="utf-8") as file:
        return DeliveryPlan.from_json(file.read())


read_volume_plan = read_plan
write_volume_plan = write_plan


class VolumePlanner:
    """Small object facade around :func:`plan_volumes`."""

    def __init__(
        self,
        tree: Any,
        max_slot: int,
        max_rows: int,
        *,
        id_attr: str | None = None,
        id_getter: Callable[[binarynode.BinaryNode], Any] | None = None,
    ):
        self.tree = tree
        self.max_slot = max_slot
        self.max_rows = max_rows
        self.id_attr = id_attr
        self.id_getter = id_getter

    def plan(
        self,
        requests: Any = None,
        *,
        roots: Mapping[Any, Any] | None = None,
        **kwargs: Any,
    ) -> DeliveryPlan:
        return plan_volumes(
            self.tree,
            requests,
            self.max_slot,
            self.max_rows,
            roots=roots,
            id_attr=self.id_attr,
            id_getter=self.id_getter,
            **kwargs,
        )

    plan_volumes = plan


# Friendly aliases for callers that describe the operation as "delivery",
# "order" or "build".
VolumePlan = DeliveryPlan
VolumeReceipt = DeliveryReceipt
build_volume_plan = plan_volumes
build_volumes = plan_volumes
plan = plan_volumes
plan_delivery = plan_volumes
delivery_plan = plan_volumes
