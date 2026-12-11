"""Warehouse location reorganization approval engine.

The module models the scenario described by the GSB1109-PERSONAL-62492 task:

* Warehouses contain numbered locations; location uniqueness is scoped by
  ``(warehouse, loc_code)`` (another warehouse may also have location ``10``).
* Physical originals (``a``, ``b``, ``c``, ``d``, ``e`` ...) occupy exactly one
  location.  Every subordinate ticket (``从票``) is bound to the same real
  item through the item's original location and follows the item's actual
  location after a move.
* An approval order carries move lines, pre-switch value conditions (always
  interpreted against the complete table as it stood before the switch),
  per-item transit-slot grants (for example ``b -> W:99``) and work-order
  precedence chains.
* A successful submission publishes the complete after-version in one
  transaction: other readers observe either the complete before-version or
  the complete after-version, never an intermediate half-switch.
* When staged work orders cannot be scheduled (for example two rings fighting
  over a single transit slot), the engine returns a blocked receipt whose wait
  cycle points at the mutually waiting originals and the table is left
  exactly as it was (no partial publication).
* After commit, an item can be queried for both versions of its formal
  coordinates together with its original subordinate tickets.

The storage layer is plain ``sqlite3`` with real ``UNIQUE`` / ``FOREIGN KEY``
/ ``CHECK`` constraints and ``PRAGMA foreign_keys=ON``; the domain planner
additionally reasons about empty slots and explicit transit grants.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from collections import deque
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "WarehouseError",
    "ApprovalError",
    "InvalidApprovalError",
    "PreconditionError",
    "DuplicateTargetError",
    "ConstraintViolationError",
    "ApprovalBlocked",
    "Slot",
    "Coordinate",
    "Move",
    "Precedence",
    "Condition",
    "Approval",
    "PlannedStep",
    "WaitEdge",
    "Conflict",
    "BlockedReport",
    "Plan",
    "Receipt",
    "WarehouseEngine",
    "RelocationEngine",
    "WarehouseRelocation",
    "LocationPlanner",
    "SCHEMA_SQL",
    "create_database",
    "bootstrap_database",
    "seed_prompt_world",
    "prompt_spec",
    "apply_approval",
    "submit_approval",
    "run_work_orders",
    "plan_approval",
    "query_item_versions",
    "multi_field_write",
    "main",
]

DOMAIN_TABLES = [
    "warehouses",
    "locations",
    "items",
    "positions",
    "tickets",
    "approval_orders",
    "item_coordinate_versions",
]

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS warehouses (
    warehouse_code TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS locations (
    location_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    warehouse     TEXT NOT NULL REFERENCES warehouses(warehouse_code),
    loc_code      INTEGER NOT NULL,
    slot_kind     TEXT NOT NULL DEFAULT 'formal'
                  CHECK (slot_kind IN ('formal', 'transit')),
    allow_empty   INTEGER NOT NULL DEFAULT 0
                  CHECK (allow_empty IN (0, 1)),
    UNIQUE (warehouse, loc_code)
);

CREATE TABLE IF NOT EXISTS items (
    item_id TEXT PRIMARY KEY,
    label   TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS positions (
    item_id      TEXT PRIMARY KEY REFERENCES items(item_id),
    location_id  INTEGER NOT NULL UNIQUE REFERENCES locations(location_id)
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id              TEXT PRIMARY KEY,
    item_id                TEXT NOT NULL REFERENCES items(item_id),
    original_location_id   INTEGER NOT NULL REFERENCES locations(location_id),
    location_id            INTEGER NOT NULL REFERENCES locations(location_id),
    ticket_kind            TEXT NOT NULL DEFAULT 'sub'
                           CHECK (ticket_kind IN ('main', 'sub')),
    note                   TEXT
);

CREATE TABLE IF NOT EXISTS approval_orders (
    order_id     TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    execution    TEXT,
    spec_json    TEXT NOT NULL,
    receipt_json TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS item_coordinate_versions (
    version_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        TEXT NOT NULL REFERENCES approval_orders(order_id),
    item_id         TEXT NOT NULL REFERENCES items(item_id),
    version         TEXT NOT NULL CHECK (version IN ('before', 'after')),
    warehouse       TEXT NOT NULL,
    loc_code        INTEGER NOT NULL,
    slot_kind       TEXT NOT NULL,
    ticket_ids_json TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_positions_location ON positions(location_id);
CREATE INDEX IF NOT EXISTS idx_tickets_item ON tickets(item_id);
CREATE INDEX IF NOT EXISTS idx_versions_item ON item_coordinate_versions(item_id);

CREATE VIEW IF NOT EXISTS v_item_coordinates AS
SELECT i.item_id AS item_id,
       i.label   AS item_label,
       l.location_id,
       l.warehouse,
       l.loc_code,
       l.slot_kind
FROM items AS i
JOIN positions AS p ON p.item_id = i.item_id
JOIN locations AS l ON l.location_id = p.location_id;

CREATE VIEW IF NOT EXISTS v_ticket_current AS
SELECT t.ticket_id,
       t.item_id,
       t.ticket_kind,
       ol.warehouse  AS original_warehouse,
       ol.loc_code    AS original_code,
       ol.slot_kind   AS original_kind,
       cl.warehouse   AS current_warehouse,
       cl.loc_code    AS current_code,
       cl.slot_kind   AS current_kind
FROM tickets AS t
JOIN locations AS ol ON ol.location_id = t.original_location_id
JOIN locations AS cl ON cl.location_id = t.location_id;
"""


class WarehouseError(Exception):
    """Base class for warehouse relocation errors."""


class ApprovalError(WarehouseError):
    """An approval could not be published."""

    def __init__(self, message: str, receipt: Optional["Receipt"] = None):
        super().__init__(message)
        self.receipt = receipt


class InvalidApprovalError(ApprovalError):
    """The approval specification is malformed or references unknown data."""


class PreconditionError(ApprovalError):
    """Original-value conditions do not match the pre-switch complete table."""

    def __init__(self, message: str, failures: Optional[List[dict]] = None,
                 receipt: Optional["Receipt"] = None):
        super().__init__(message, receipt)
        self.failures = failures or []


class DuplicateTargetError(ApprovalError):
    """Two move lines target the same warehouse location."""

    def __init__(self, message: str, items: Sequence[str],
                 location: "Slot", receipt: Optional["Receipt"] = None):
        super().__init__(message, receipt)
        self.items = list(items)
        self.location = location


class ConstraintViolationError(ApprovalError):
    """A live SQLite uniqueness / foreign-key / check constraint rejected a write."""


class ApprovalBlocked(ApprovalError):
    """A staged work-order set is infeasible; the receipt carries the wait report."""

    def __init__(self, report: "BlockedReport",
                 receipt: Optional["Receipt"] = None):
        super().__init__(report.message, receipt)
        self.report = report


@dataclasses.dataclass(frozen=True)
class Slot:
    """A warehouse-scoped location number, e.g. ``Slot('W', 99)``."""

    warehouse: str
    code: int

    def __post_init__(self) -> None:
        if not isinstance(self.warehouse, str) or not self.warehouse:
            raise InvalidApprovalError("slot warehouse must be a non-empty string")
        object.__setattr__(self, "code", int(self.code))

    @property
    def label(self) -> str:
        return "{}:{}".format(self.warehouse, self.code)

    def key(self) -> Tuple[str, int]:
        return (self.warehouse, self.code)

    def to_dict(self) -> Dict[str, Any]:
        return {"warehouse": self.warehouse, "code": self.code,
                "location": self.code, "label": self.label}

    @classmethod
    def parse(cls, value: Any, default_warehouse: Optional[str] = None) -> "Slot":
        if isinstance(value, Slot):
            return value
        if isinstance(value, Coordinate):
            return Slot(value.warehouse, value.code)
        if isinstance(value, dict):
            warehouse = (value.get("warehouse") or value.get("wh")
                         or value.get("仓库") or value.get("warehouse_code"))
            code = None
            for code_key in ("code", "loc_code", "location", "loc",
                             "number", "no", "库位号", "库位"):
                if value.get(code_key) is not None:
                    code = value.get(code_key)
                    break
            if warehouse is None:
                warehouse = default_warehouse
            if warehouse is None or code is None:
                raise InvalidApprovalError(
                    "slot dict requires warehouse and code: {!r}".format(value))
            return cls(str(warehouse), code)
        if isinstance(value, (tuple, list)) and len(value) == 2:
            return cls(str(value[0]), value[1])
        if isinstance(value, str):
            text = value.strip()
            for separator in (":", "-", "/", "："):
                if separator in text:
                    warehouse, code = text.split(separator, 1)
                    return cls(warehouse.strip(), code.strip())
            if default_warehouse is not None:
                return cls(default_warehouse, text)
            raise InvalidApprovalError(
                "slot string without warehouse prefix needs a default warehouse: "
                "{!r}".format(value))
        if isinstance(value, int):
            if default_warehouse is None:
                raise InvalidApprovalError(
                    "bare location code {} needs a default warehouse".format(value))
            return cls(default_warehouse, value)
        raise InvalidApprovalError("cannot parse slot: {!r}".format(value))


@dataclasses.dataclass(frozen=True)
class Coordinate:
    """An actual formal/transit coordinate with its slot kind."""

    warehouse: str
    code: int
    kind: str = "formal"

    @property
    def label(self) -> str:
        return "{}:{}".format(self.warehouse, self.code)

    def key(self) -> Tuple[str, int]:
        return (self.warehouse, self.code)

    def to_dict(self) -> Dict[str, Any]:
        return {"warehouse": self.warehouse, "code": self.code,
                "location": self.code, "kind": self.kind, "label": self.label}


@dataclasses.dataclass
class Move:
    item: str
    target: Slot
    origin: Optional[Slot] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"item": self.item,
                "from": self.origin.to_dict() if self.origin else None,
                "to": self.target.to_dict()}


@dataclasses.dataclass(frozen=True)
class Precedence:
    """``prerequisite`` reaches its formal target before ``dependent`` may."""

    prerequisite: str
    dependent: str

    def to_dict(self) -> Dict[str, Any]:
        return {"prerequisite": self.prerequisite, "dependent": self.dependent}


@dataclasses.dataclass(frozen=True)
class Condition:
    item: str
    at: Slot

    def to_dict(self) -> Dict[str, Any]:
        return {"item": self.item, "at": self.at.to_dict()}


@dataclasses.dataclass
class Approval:
    order_id: str
    moves: List[Move]
    grants: Dict[str, List[Slot]] = dataclasses.field(default_factory=dict)
    precedences: List[Precedence] = dataclasses.field(default_factory=list)
    conditions: List[Condition] = dataclasses.field(default_factory=list)
    default_warehouse: Optional[str] = None
    raw: Dict[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def move_items(self) -> List[str]:
        return [move.item for move in self.moves]

    def target_of(self, item: str) -> Slot:
        for move in self.moves:
            if move.item == item:
                return move.target
        raise KeyError(item)

    def prerequisites_of(self, item: str) -> List[str]:
        return [edge.prerequisite for edge in self.precedences
                if edge.dependent == item]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "default_warehouse": self.default_warehouse,
            "moves": [move.to_dict() for move in self.moves],
            "transit_grants": {
                item: [slot.to_dict() for slot in slots]
                for item, slots in sorted(self.grants.items())
            },
            "work_orders": [edge.to_dict() for edge in self.precedences],
            "conditions": [condition.to_dict() for condition in self.conditions],
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def coerce(cls, approval: "Approval | Dict[str, Any]") -> "Approval":  # type: ignore[misc]
        if isinstance(approval, Approval):
            return approval
        if isinstance(approval, dict):
            return cls.from_dict(approval)
        raise InvalidApprovalError(
            "approval must be an Approval or mapping, got {!r}".format(type(approval)))

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Approval":
        if not isinstance(data, dict):
            raise InvalidApprovalError("approval spec must be a JSON object")
        default_warehouse = (
            data.get("warehouse") or data.get("default_warehouse")
            or data.get("仓库") or data.get("warehouse_code")
        )
        order_id = str(
            data.get("order_id") or data.get("approval_id")
            or data.get("id") or data.get("order") or data.get("批准单号")
            or "APPR-{}".format(uuid.uuid4().hex[:8])
        )

        raw_moves = data.get("moves")
        if raw_moves is None:
            raw_moves = data.get("movements") or data.get("relocations") or data.get("lines")
            if raw_moves is None and ("item" in data and "to" in data):
                raw_moves = [data]
        if not isinstance(raw_moves, list) or not raw_moves:
            raise InvalidApprovalError("approval requires a non-empty 'moves' list")

        moves: List[Move] = []
        seen_items = set()
        for index, raw_move in enumerate(raw_moves):
            if isinstance(raw_move, str):
                raise InvalidApprovalError(
                    "move line {} must be an object".format(index))
            item = (raw_move.get("item") or raw_move.get("item_id")
                    or raw_move.get("id") or raw_move.get("original")
                    or raw_move.get("原件"))
            if item is None:
                raise InvalidApprovalError("move line {} missing item".format(index))
            item = str(item)
            if item in seen_items:
                raise InvalidApprovalError(
                    "duplicate move line for item {!r}".format(item))
            seen_items.add(item)
            target_value = (
                raw_move.get("to") if raw_move.get("to") is not None
                else raw_move.get("target")
                if raw_move.get("target") is not None
                else raw_move.get("destination")
                if raw_move.get("destination") is not None
                else raw_move.get("to_location")
                if raw_move.get("to_location") is not None
                else raw_move.get("target_location")
                if raw_move.get("target_location") is not None
                else raw_move.get("目标") or raw_move.get("目标库位")
            )
            if target_value is None:
                code_value = raw_move.get("loc_code")
                if code_value is None:
                    code_value = raw_move.get("code")
                if code_value is None:
                    code_value = raw_move.get("location")
                if code_value is None:
                    code_value = raw_move.get("库位号")
                target_value = {
                    "warehouse": raw_move.get("warehouse", default_warehouse),
                    "code": code_value,
                }
            target = Slot.parse(target_value, str(default_warehouse)
                                if default_warehouse else None)
            origin_value = (
                raw_move.get("from") if raw_move.get("from") is not None
                else raw_move.get("origin")
                if raw_move.get("origin") is not None
                else raw_move.get("source")
                if raw_move.get("source") is not None
                else raw_move.get("from_location")
                if raw_move.get("from_location") is not None
                else raw_move.get("original_location")
                if raw_move.get("original_location") is not None
                else raw_move.get("原库位") or raw_move.get("原值")
            )
            origin = None
            if origin_value is not None:
                origin = Slot.parse(
                    origin_value,
                    raw_move.get("warehouse")
                    or (str(default_warehouse) if default_warehouse else None),
                )
            moves.append(Move(item=item, target=target, origin=origin))

        grants = cls._parse_grants(
            data.get("transit_grants")
            if data.get("transit_grants") is not None
            else data.get("grants", data.get("transit", data.get("过渡位许可"))),
            str(default_warehouse) if default_warehouse else None,
        )
        precedences = cls._parse_precedences(
            data.get("work_orders")
            if data.get("work_orders") is not None
            else data.get("precedences", data.get("dependencies",
                         data.get("ordering", data.get("工单")))),
        )
        conditions = cls._parse_conditions(
            data.get("conditions")
            if data.get("conditions") is not None
            else data.get("original_conditions", data.get("原值条件")),
            str(default_warehouse) if default_warehouse else None,
        )

        return cls(
            order_id=order_id,
            moves=moves,
            grants=grants,
            precedences=precedences,
            conditions=conditions,
            default_warehouse=str(default_warehouse) if default_warehouse else None,
            raw=data,
        )

    @staticmethod
    def _parse_grants(raw: Any, default_warehouse: Optional[str]) -> Dict[str, List[Slot]]:
        grants: Dict[str, List[Slot]] = {}
        if raw is None:
            return grants
        if isinstance(raw, dict):
            for item, slots in raw.items():
                if isinstance(slots, (str, dict, tuple, list)) and not (
                        isinstance(slots, list) and slots and isinstance(slots[0], dict)
                        and "item" in slots[0]):
                    parsed = Approval._parse_slot_list(slots, default_warehouse)
                else:
                    parsed = []
                grants.setdefault(str(item), [])
                for slot in parsed:
                    if slot not in grants[str(item)]:
                        grants[str(item)].append(slot)
        elif isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict) and "item" in entry:
                    item = str(entry["item"])
                    slot_value = (entry.get("slot") or entry.get("location")
                                  or entry.get("to") or entry)
                    slot = Slot.parse(slot_value, default_warehouse)
                    grants.setdefault(item, [])
                    if slot not in grants[item]:
                        grants[item].append(slot)
                elif isinstance(entry, (tuple, list)) and len(entry) == 2:
                    item, slot_value = entry
                    slot = Slot.parse(slot_value, default_warehouse)
                    grants.setdefault(str(item), [])
                    grants[str(item)].append(slot)
        return {item: slots for item, slots in grants.items() if slots}

    @staticmethod
    def _parse_slot_list(raw: Any, default_warehouse: Optional[str]) -> List[Slot]:
        if isinstance(raw, list):
            return [Slot.parse(value, default_warehouse) for value in raw]
        return [Slot.parse(raw, default_warehouse)]

    @staticmethod
    def _parse_precedences(raw: Any) -> List[Precedence]:
        edges: List[Precedence] = []
        if raw is None:
            return edges
        if isinstance(raw, dict) and "prerequisite" not in raw and "before" not in raw:
            for dependent, prereq in raw.items():
                edges.append(Precedence(str(prereq), str(dependent)))
            return edges
        if isinstance(raw, (dict, list)) and isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            raise InvalidApprovalError("work_orders must be a list")
        for entry in raw:
            if isinstance(entry, Precedence):
                edges.append(entry)
            elif isinstance(entry, (tuple, list)) and len(entry) == 2:
                prerequisite, dependent = entry
                edges.append(Precedence(str(prerequisite), str(dependent)))
            elif isinstance(entry, dict):
                prerequisite = (entry.get("prerequisite")
                                 or entry.get("prerequisite_item")
                                 or entry.get("first")
                                 or entry.get("before_item")
                                 or entry.get("before")
                                 or entry.get("requires")
                                 or entry.get("前序")
                                 or entry.get("先到"))
                dependent = (entry.get("dependent")
                             or entry.get("dependent_item")
                             or entry.get("second")
                             or entry.get("after_item")
                             or entry.get("after")
                             or entry.get("item")
                             or entry.get("后到")
                             or entry.get("才能到"))
                if prerequisite is None or dependent is None:
                    raise InvalidApprovalError(
                        "precedence entry needs prerequisite/dependent: {!r}".format(entry))
                edges.append(Precedence(str(prerequisite), str(dependent)))
        return edges

    @staticmethod
    def _parse_conditions(raw: Any, default_warehouse: Optional[str]) -> List[Condition]:
        conditions: List[Condition] = []
        if not raw:
            return conditions
        if isinstance(raw, dict) and "item" not in raw:
            for item, at in raw.items():
                conditions.append(Condition(str(item), Slot.parse(at, default_warehouse)))
            return conditions
        if isinstance(raw, dict):
            raw = [raw]
        for entry in raw:
            item = entry.get("item") or entry.get("item_id") or entry.get("原件")
            at_value = entry.get("at") or entry.get("location") or entry.get("value") \
                or entry.get("原库位") or entry.get("original")
            if at_value is None:
                at_value = {"warehouse": entry.get("warehouse", default_warehouse),
                            "code": entry.get("code", entry.get("loc_code",
                                                entry.get("location")))}
            conditions.append(Condition(str(item), Slot.parse(at_value, default_warehouse)))
        return conditions


@dataclasses.dataclass
class PlannedStep:
    item: str
    origin: Slot
    destination: Slot
    phase: str  # 'formal' or 'transit'
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"item": self.item, "from": self.origin.to_dict(),
                "to": self.destination.to_dict(), "phase": self.phase,
                "reason": self.reason}


@dataclasses.dataclass
class WaitEdge:
    waiter: str
    waits_for: str
    reason: str
    location: Optional[Slot] = None
    detail: str = ""

    def key(self) -> Tuple[str, str, str]:
        return (self.waiter, self.waits_for, self.reason)

    def to_dict(self) -> Dict[str, Any]:
        return {"waiter": self.waiter, "waits_for": self.waits_for,
                "reason": self.reason,
                "location": self.location.to_dict() if self.location else None,
                "detail": self.detail}


@dataclasses.dataclass
class Conflict:
    kind: str
    location: Optional[Slot]
    items: List[str]
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind,
                "location": self.location.to_dict() if self.location else None,
                "items": list(self.items), "message": self.message}


@dataclasses.dataclass
class BlockedReport:
    order_id: str
    stuck_group: List[str]
    edges: List[WaitEdge]
    wait_cycle: List[str]
    cycles: List[List[str]] = dataclasses.field(default_factory=list)
    mutual_wait_items: List[str] = dataclasses.field(default_factory=list)
    waiting_items: List[str] = dataclasses.field(default_factory=list)
    blocked_items: List[str] = dataclasses.field(default_factory=list)
    transit_contention: List[str] = dataclasses.field(default_factory=list)
    conflicts: List[Conflict] = dataclasses.field(default_factory=list)
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": False,
            "status": "blocked",
            "order_id": self.order_id,
            "stuck_group": list(self.stuck_group),
            "waiting_items": list(self.waiting_items),
            "blocked_items": list(self.blocked_items),
            "mutual_wait_items": list(self.mutual_wait_items),
            "wait_cycle": list(self.wait_cycle),
            "cycles": [list(cycle) for cycle in self.cycles],
            "transit_contention": list(self.transit_contention),
            "edges": [edge.to_dict() for edge in self.edges],
            "conflicts": [conflict.to_dict() for conflict in self.conflicts],
            "message": self.message,
        }


@dataclasses.dataclass
class Plan:
    ok: bool
    steps: List[PlannedStep] = dataclasses.field(default_factory=list)
    report: Optional[BlockedReport] = None
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok,
                "steps": [step.to_dict() for step in self.steps],
                "report": self.report.to_dict() if self.report else None,
                "message": self.message}


@dataclasses.dataclass
class Receipt:
    ok: bool
    status: str
    order_id: str
    execution: Optional[str] = None
    steps: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    before: Dict[str, Dict[str, Any]] = dataclasses.field(default_factory=dict)
    after: Dict[str, Dict[str, Any]] = dataclasses.field(default_factory=dict)
    conflicts: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    errors: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    report: Optional[Dict[str, Any]] = None
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "success": self.ok,
            "status": self.status,
            "order_id": self.order_id,
            "execution": self.execution,
            "steps": self.steps,
            "before": self.before,
            "after": self.after,
            "conflicts": self.conflicts,
            "errors": self.errors,
            "report": self.report,
            "blocked_group": (self.report or {}).get("stuck_group") if self.report else None,
            "waiting_items": (self.report or {}).get("waiting_items") if self.report else None,
            "mutual_wait_items": (self.report or {}).get("mutual_wait_items")
            if self.report else None,
            "wait_cycle": (self.report or {}).get("wait_cycle") if self.report else None,
            "message": self.message,
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent,
                          sort_keys=False)

    def __bool__(self) -> bool:
        return self.ok

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    @property
    def blocked_group(self) -> Optional[List[str]]:
        return (self.report or {}).get("stuck_group") if self.report else None

    @property
    def waiting_items(self) -> Optional[List[str]]:
        return (self.report or {}).get("waiting_items") if self.report else None

    @property
    def mutual_wait_items(self) -> Optional[List[str]]:
        return (self.report or {}).get("mutual_wait_items") if self.report else None

    @property
    def wait_cycle(self) -> Optional[List[str]]:
        return (self.report or {}).get("wait_cycle") if self.report else None

    @property
    def conflict(self) -> Optional[Dict[str, Any]]:
        return self.conflicts[0] if self.conflicts else None

    def raise_if_failed(self) -> "Receipt":
        if self.ok:
            return self
        if self.report is not None:
            raise ApprovalBlocked(
                _report_from_dict(self.report), receipt=self)
        raise ApprovalError(self.message or "approval rejected", receipt=self)


def _report_from_dict(data: Dict[str, Any]) -> BlockedReport:
    edges = [WaitEdge(
        waiter=edge["waiter"], waits_for=edge["waits_for"],
        reason=edge["reason"],
        location=Slot.parse(edge["location"]) if edge.get("location") else None,
        detail=edge.get("detail", ""),
    ) for edge in data.get("edges", [])]
    conflicts = [Conflict(
        kind=item["kind"],
        location=Slot.parse(item["location"]) if item.get("location") else None,
        items=item.get("items", []), message=item.get("message", ""),
    ) for item in data.get("conflicts", [])]
    return BlockedReport(
        order_id=data.get("order_id", ""),
        stuck_group=data.get("stuck_group", []), edges=edges,
        wait_cycle=data.get("wait_cycle", []), cycles=data.get("cycles", []),
        mutual_wait_items=data.get("mutual_wait_items", []),
        waiting_items=data.get("waiting_items", []),
        blocked_items=data.get("blocked_items", []),
        transit_contention=data.get("transit_contention", []),
        conflicts=conflicts, message=data.get("message", ""),
    )


def bootstrap_database(conn: sqlite3.Connection) -> None:
    """Create the canonical warehouse schema (idempotent)."""
    conn.executescript(SCHEMA_SQL)


def create_database(db_path: str, scenario: Optional[str] = "full") -> "WarehouseEngine":
    """Create (or open) a database and optionally seed a prompt scenario."""
    engine = WarehouseEngine(db_path=db_path, bootstrap=True)
    if scenario:
        seed_prompt_world(engine, scenario=scenario)
    return engine


def seed_prompt_world(engine: "WarehouseEngine", scenario: str = "full") -> None:
    """Seed the exact fixtures from the task statement.

    ``canonical`` seeds W 10/20/30 with a/b/c plus the other warehouse's 10.
    ``rings`` additionally seeds W 40/50 with d/e and transit slots 98/99.
    ``full`` (default) seeds everything.
    """
    conn = engine.conn
    conn.execute("INSERT OR IGNORE INTO warehouses(warehouse_code) VALUES ('W')")
    conn.execute("INSERT OR IGNORE INTO warehouses(warehouse_code) VALUES ('X')")

    def add_location(warehouse: str, code: int, kind: str = "formal",
                     allow_empty: int = 0) -> int:
        conn.execute(
            "INSERT OR IGNORE INTO locations(warehouse, loc_code, slot_kind, allow_empty) "
            "VALUES (?, ?, ?, ?)",
            (warehouse, int(code), kind, allow_empty),
        )
        row = conn.execute(
            "SELECT location_id FROM locations WHERE warehouse=? AND loc_code=?",
            (warehouse, int(code)),
        ).fetchone()
        return int(row[0])

    w10 = add_location("W", 10)
    w20 = add_location("W", 20)
    w30 = add_location("W", 30)
    x10 = add_location("X", 10)

    if scenario in ("rings", "full"):
        w40 = add_location("W", 40)
        w50 = add_location("W", 50)
        w98 = add_location("W", 98, kind="transit", allow_empty=1)
        w99 = add_location("W", 99, kind="transit", allow_empty=1)

    def add_item(item_id: str) -> None:
        conn.execute("INSERT OR IGNORE INTO items(item_id, label) VALUES (?, ?)",
                     (item_id, item_id))

    def place(item_id: str, location_id: int) -> None:
        add_item(item_id)
        conn.execute(
            "INSERT OR IGNORE INTO positions(item_id, location_id) VALUES (?, ?)",
            (item_id, location_id),
        )

    def add_ticket(ticket_id: str, item_id: str, original_id: int,
                   current_id: int, note: str = "") -> None:
        add_item(item_id)
        conn.execute(
            "INSERT OR IGNORE INTO tickets(ticket_id, item_id, original_location_id, "
            "location_id, ticket_kind, note) VALUES (?, ?, ?, ?, 'sub', ?)",
            (ticket_id, item_id, original_id, current_id, note),
        )

    place("a", w10)
    place("b", w20)
    place("c", w30)
    place("x", x10)
    add_ticket("TICKET-a", "a", w10, w10, "a original subordinate ticket")
    add_ticket("TICKET-a-2", "a", w10, w10, "second ticket linked via W:10")
    add_ticket("TICKET-b", "b", w20, w20)
    add_ticket("TICKET-c", "c", w30, w30)
    add_ticket("TICKET-x", "x", x10, x10, "other warehouse ticket")

    if scenario in ("rings", "full"):
        place("d", w40)
        place("e", w50)
        add_ticket("TICKET-d", "d", w40, w40)
        add_ticket("TICKET-e", "e", w50, w50)
    conn.commit()


def prompt_spec(name: str) -> Approval:
    """Return the canonical approval/work-order specs used in the prompt."""
    if name in ("rotation", "canonical"):
        return Approval.from_dict({
            "order_id": "APPROVAL-W-ABC-ROTATION",
            "warehouse": "W",
            "moves": [
                {"item": "a", "from": "W:10", "to": "W:20"},
                {"item": "b", "from": "W:20", "to": "W:30"},
                {"item": "c", "from": "W:30", "to": "W:10"},
            ],
            "conditions": [
                {"item": "a", "at": "W:10"},
                {"item": "b", "at": "W:20"},
                {"item": "c", "at": "W:30"},
            ],
        })
    if name == "b99":
        spec = prompt_spec("rotation").to_dict()
        spec["order_id"] = "APPROVAL-W-ABC-B99"
        spec["transit_grants"] = {"b": ["W:99"]}
        return Approval.from_dict(spec)
    if name in ("blocked", "other-workorders"):
        spec = prompt_spec("rotation").to_dict()
        spec["order_id"] = "WORKORDER-W-ABC-NO-B99"
        spec["transit_grants"] = {}
        return Approval.from_dict(spec)
    if name == "rings-ok":
        return Approval.from_dict({
            "order_id": "WORKORDER-TWO-RINGS-98-99",
            "warehouse": "W",
            "moves": [
                {"item": "a", "from": "W:10", "to": "W:20"},
                {"item": "b", "from": "W:20", "to": "W:30"},
                {"item": "c", "from": "W:30", "to": "W:10"},
                {"item": "d", "from": "W:40", "to": "W:50"},
                {"item": "e", "from": "W:50", "to": "W:40"},
            ],
            "work_orders": [
                {"prerequisite": "d", "dependent": "c"},
                {"prerequisite": "a", "dependent": "e"},
            ],
            "transit_grants": {"e": ["W:98"], "b": ["W:99"]},
        })
    if name == "rings-deadlock":
        spec = prompt_spec("rings-ok").to_dict()
        spec["order_id"] = "WORKORDER-TWO-RINGS-ONLY-99"
        spec["transit_grants"] = {"e": ["W:99"], "b": ["W:99"]}
        return Approval.from_dict(spec)
    if name == "shared-99-ok":
        spec = prompt_spec("rings-ok").to_dict()
        spec["order_id"] = "WORKORDER-TWO-RINGS-SHARE-99"
        spec["work_orders"] = []
        spec["transit_grants"] = {"e": ["W:99"], "b": ["W:99"]}
        return Approval.from_dict(spec)
    if name == "duplicate":
        return Approval.from_dict({
            "order_id": "APPROVAL-DUPLICATE-TARGET",
            "warehouse": "W",
            "moves": [
                {"item": "a", "from": "W:10", "to": "W:20"},
                {"item": "b", "from": "W:20", "to": "W:20"},
            ],
        })
    raise InvalidApprovalError("unknown prompt scenario: {!r}".format(name))


class WarehouseEngine:
    """Transactional warehouse relocation engine backed by SQLite."""

    def __init__(self, db_path: Optional[str] = None,
                 conn: Optional[sqlite3.Connection] = None,
                 bootstrap: bool = True):
        if conn is not None:
            self.conn = conn
            self._owns_connection = False
        else:
            if db_path is None:
                raise WarehouseError("db_path or conn is required")
            self.db_path = str(db_path)
            self.conn = sqlite3.connect(self.db_path)
            self._owns_connection = True
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.isolation_level = None
        if bootstrap:
            bootstrap_database(self.conn)

    def __enter__(self) -> "WarehouseEngine":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_connection:
            self.conn.close()

    # ------------------------------------------------------------------ reads

    def snapshot(self) -> Dict[str, List[Dict[str, Any]]]:
        result: Dict[str, List[Dict[str, Any]]] = {}
        for table in DOMAIN_TABLES:
            try:
                rows = self.conn.execute(
                    "SELECT * FROM {} ORDER BY 1".format(table)).fetchall()
            except sqlite3.Error:
                result[table] = []
                continue
            result[table] = [dict(row) for row in rows]
        return result

    def coordinate_of(self, item_id: str) -> Optional[Coordinate]:
        row = self.conn.execute(
            "SELECT warehouse, loc_code, slot_kind FROM v_item_coordinates "
            "WHERE item_id=?", (item_id,)).fetchone()
        if row is None:
            return None
        return Coordinate(row["warehouse"], int(row["loc_code"]), row["slot_kind"])

    def current_coordinates(self) -> Dict[str, Coordinate]:
        rows = self.conn.execute(
            "SELECT item_id, warehouse, loc_code, slot_kind "
            "FROM v_item_coordinates").fetchall()
        return {row["item_id"]: Coordinate(row["warehouse"], int(row["loc_code"]),
                                           row["slot_kind"]) for row in rows}

    def occupant(self, warehouse: str, code: int) -> Optional[str]:
        row = self.conn.execute(
            "SELECT i.item_id FROM positions p "
            "JOIN locations l ON l.location_id=p.location_id "
            "JOIN items i ON i.item_id=p.item_id "
            "WHERE l.warehouse=? AND l.loc_code=?",
            (warehouse, int(code))).fetchone()
        return row["item_id"] if row else None

    def location_contents(self, warehouse: str, code: int) -> Dict[str, Any]:
        location_row = self.conn.execute(
            "SELECT * FROM locations WHERE warehouse=? AND loc_code=?",
            (warehouse, int(code))).fetchone()
        if location_row is None:
            return {"location": Slot(warehouse, code).to_dict(),
                    "exists": False, "occupant": None, "tickets": []}
        occupant = self.occupant(warehouse, code)
        ticket_rows = self.conn.execute(
            "SELECT ticket_id, item_id, original_warehouse, original_code, "
            "current_warehouse, current_code FROM v_ticket_current "
            "WHERE current_warehouse=? AND current_code=? ORDER BY ticket_id",
            (warehouse, int(code))).fetchall()
        tickets = [dict(row) for row in ticket_rows]
        return {
            "location": dict(location_row),
            "exists": True,
            "occupant": occupant,
            "tickets": tickets,
        }

    def tickets_for(self, item_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT ticket_id, item_id, ticket_kind, original_warehouse, "
            "original_code, original_kind, current_warehouse, current_code, "
            "current_kind FROM v_ticket_current WHERE item_id=? ORDER BY ticket_id",
            (item_id,)).fetchall()
        return [dict(row) for row in rows]

    def get_item_versions(self, item_id: str,
                          order_id: Optional[str] = None) -> Dict[str, Any]:
        history_rows = self.conn.execute(
            "SELECT order_id, version, warehouse, loc_code, slot_kind, "
            "ticket_ids_json FROM item_coordinate_versions "
            "WHERE item_id=? ORDER BY version_id", (item_id,)).fetchall()
        if not history_rows:
            current = self.coordinate_of(item_id)
            return {
                "item_id": item_id,
                "order_id": None,
                "before": current.to_dict() if current else None,
                "after": current.to_dict() if current else None,
                "tickets": self.tickets_for(item_id),
                "history": [],
            }
        chosen_order = order_id or history_rows[-1]["order_id"]
        versions: Dict[str, Dict[str, Any]] = {}
        for row in history_rows:
            if row["order_id"] == chosen_order:
                versions[row["version"]] = Coordinate(
                    row["warehouse"], int(row["loc_code"]),
                    row["slot_kind"]).to_dict()
        return {
            "item_id": item_id,
            "order_id": chosen_order,
            "before": versions.get("before"),
            "after": versions.get("after"),
            "tickets": self.tickets_for(item_id),
            "history": [dict(row) for row in history_rows],
        }

    query_item_versions = get_item_versions

    # ------------------------------------------------------------- validation

    def _slot_location_id(self, slot: Slot) -> Optional[int]:
        row = self.conn.execute(
            "SELECT location_id FROM locations WHERE warehouse=? AND loc_code=?",
            (slot.warehouse, slot.code)).fetchone()
        return int(row["location_id"]) if row else None

    def _read_world(self) -> "WorldState":
        coords = self.current_coordinates()
        return WorldState(coords=coords)

    def _validate(self, approval: Approval,
                  world: "WorldState") -> Tuple[List[Dict[str, Any]], List[Conflict]]:
        problems: List[Dict[str, Any]] = []
        conflicts: List[Conflict] = []

        for item_id in approval.move_items:
            if item_id not in world.coords:
                problems.append({"kind": "unknown_item", "item": item_id,
                                 "message": "item {!r} has no current position".format(item_id)})
                continue
            item_row = self.conn.execute(
                "SELECT item_id FROM items WHERE item_id=?", (item_id,)).fetchone()
            if item_row is None:
                problems.append({"kind": "missing_item_row", "item": item_id,
                                 "message": "item {!r} is not in items".format(item_id)})

        target_owners: Dict[Tuple[str, int], List[str]] = {}
        for move in approval.moves:
            target_id = self._slot_location_id(move.target)
            if target_id is None:
                problems.append({
                    "kind": "unknown_location", "item": move.item,
                    "location": move.target.to_dict(),
                    "message": "target location {} does not exist".format(move.target.label),
                })
            target_owners.setdefault(move.target.key(), []).append(move.item)
            if move.origin is not None:
                current = world.coords.get(move.item)
                if current is None or current.warehouse != move.origin.warehouse \
                        or current.code != move.origin.code:
                    problems.append({
                        "kind": "origin_mismatch", "item": move.item,
                        "expected": move.origin.to_dict(),
                        "actual": current.to_dict() if current else None,
                        "message": "original-value condition for {} expects {} but the "
                                   "pre-switch table has {}".format(
                                       move.item, move.origin.label,
                                       current.label if current else "<missing>"),
                    })

        for condition in approval.conditions:
            current = world.coords.get(condition.item)
            if current is None or current.warehouse != condition.at.warehouse \
                    or current.code != condition.at.code:
                problems.append({
                    "kind": "condition_failed", "item": condition.item,
                    "expected": condition.at.to_dict(),
                    "actual": current.to_dict() if current else None,
                    "message": "original-value condition for {} requires {} on the "
                               "complete pre-switch table; actual is {}".format(
                                   condition.item, condition.at.label,
                                   current.label if current else "<missing>"),
                })

        for slot_key, owners in target_owners.items():
            if len(owners) > 1:
                slot = Slot(slot_key[0], slot_key[1])
                conflicts.append(Conflict(
                    kind="duplicate_target", location=slot, items=owners,
                    message="duplicate target {} requested by items {}".format(
                        slot.label, ", ".join(owners))))

        mover_items = set(approval.move_items)
        for move in approval.moves:
            occupant = world.occupant_at(move.target)
            if occupant is not None and occupant not in mover_items:
                conflicts.append(Conflict(
                    kind="target_held_by_unmoved", location=move.target,
                    items=[move.item, occupant],
                    message="target {} is held by unrelated item {}; only {} moves".format(
                        move.target.label, occupant, move.item)))

        for item_id, slots in approval.grants.items():
            if item_id not in mover_items:
                problems.append({"kind": "grant_for_unknown_item", "item": item_id,
                                 "message": "transit grant for unknown item {!r}".format(item_id)})
            for slot in slots:
                row = self.conn.execute(
                    "SELECT slot_kind FROM locations WHERE warehouse=? AND loc_code=?",
                    (slot.warehouse, slot.code)).fetchone()
                if row is None:
                    problems.append({"kind": "unknown_grant_location", "item": item_id,
                                     "location": slot.to_dict(),
                                     "message": "grant slot {} does not exist".format(slot.label)})
                elif row["slot_kind"] != "transit":
                    problems.append({"kind": "grant_not_transit", "item": item_id,
                                     "location": slot.to_dict(),
                                     "message": "{} is not a transit slot".format(slot.label)})

        move_set = set(approval.move_items)
        for edge in approval.precedences:
            if edge.prerequisite not in move_set:
                problems.append({"kind": "unknown_precedence_item",
                                 "item": edge.prerequisite,
                                 "message": "precedence prerequisite {!r} is not a move".format(
                                     edge.prerequisite)})
            if edge.dependent not in move_set:
                problems.append({"kind": "unknown_precedence_item",
                                 "item": edge.dependent,
                                 "message": "precedence dependent {!r} is not a move".format(
                                     edge.dependent)})

        return problems, conflicts

    # --------------------------------------------------------------- planning

    def plan(self, approval: "Approval | Dict[str, Any]") -> Plan:
        approval_obj = Approval.coerce(approval)
        world = self._read_world()
        problems, conflicts = self._validate(approval_obj, world)
        if problems or conflicts:
            report = self._report_rejection(approval_obj, problems, conflicts)
            return Plan(ok=False, report=report,
                        message="approval validation failed")
        return self._search_plan(approval_obj, world)

    def _search_plan(self, approval: Approval, world: "WorldState") -> Plan:
        targets = {move.item: move.target for move in approval.moves}
        move_items = approval.move_items

        initial_pos: Dict[str, Slot] = {}
        for item_id in move_items:
            coordinate = world.coords[item_id]
            initial_pos[item_id] = Slot(coordinate.warehouse, coordinate.code)
        initial_done = frozenset(
            item_id for item_id in move_items
            if initial_pos[item_id].key() == targets[item_id].key())

        def encode(pos: Dict[str, Slot], done: frozenset) -> Tuple[Any, ...]:
            return (tuple(sorted((item, slot.warehouse, slot.code)
                                 for item, slot in pos.items())),
                    tuple(sorted(done)))

        start_pos = dict(initial_pos)
        start_done = initial_done
        start_key = encode(start_pos, start_done)
        parent: Dict[Tuple[Any, ...], Optional[Tuple[Any, ...]]] = {start_key: None}
        via: Dict[Tuple[Any, ...], PlannedStep] = {}
        depth: Dict[Tuple[Any, ...], int] = {start_key: 0}
        queue = deque([(start_pos, start_done, start_key)])
        goal_key: Optional[Tuple[Any, ...]] = None
        deepest_key = start_key
        deepest_depth = 0
        deepest_state = (dict(start_pos), start_done)

        def is_goal(pos: Dict[str, Slot], done: frozenset) -> bool:
            return (len(done) == len(move_items)
                    and all(pos[item].key() == targets[item].key()
                            for item in move_items))

        while queue:
            pos, done, key = queue.popleft()
            current_depth = depth[key]
            if current_depth > deepest_depth:
                deepest_depth = current_depth
                deepest_key = key
                deepest_state = (dict(pos), done)
            if is_goal(pos, done):
                goal_key = key
                break
            for step in self._available_steps(approval, pos, done, world):
                next_pos = dict(pos)
                next_pos[step.item] = step.destination
                next_done = done
                if step.phase == "formal":
                    next_done = frozenset(done | {step.item})
                next_key = encode(next_pos, next_done)
                if next_key not in parent:
                    parent[next_key] = key
                    via[next_key] = step
                    depth[next_key] = current_depth + 1
                    queue.append((next_pos, next_done, next_key))

        if goal_key is not None:
            steps: List[PlannedStep] = []
            cursor = goal_key
            while parent[cursor] is not None:
                steps.append(via[cursor])
                cursor = parent[cursor]  # type: ignore[assignment]
            steps.reverse()
            return Plan(ok=True, steps=steps,
                        message="{} staged move(s) scheduled".format(len(steps)))

        dead_pos, dead_done = deepest_state
        report = self._build_blocked_report(
            approval, world, dead_pos, dead_done)
        return Plan(ok=False, report=report,
                    message="no feasible staged schedule; blocked group reported")

    def _occupancy(self, pos: Dict[str, Slot], world: "WorldState") -> Dict[Tuple[str, int], str]:
        occupied: Dict[Tuple[str, int], str] = {}
        for item_id, coordinate in world.coords.items():
            occupied[(coordinate.warehouse, coordinate.code)] = item_id
        for item_id, slot in pos.items():
            for key, owner in list(occupied.items()):
                if owner == item_id:
                    del occupied[key]
            occupied[slot.key()] = item_id
        return occupied

    def _available_steps(self, approval: Approval, pos: Dict[str, Slot],
                         done: frozenset, world: "WorldState") -> List[PlannedStep]:
        occupied = self._occupancy(pos, world)
        steps: List[PlannedStep] = []
        for move in approval.moves:
            item_id = move.item
            current = pos[item_id]
            if item_id not in done:
                if move.target.key() not in occupied:
                    prerequisites = approval.prerequisites_of(item_id)
                    if all(prereq in done for prereq in prerequisites):
                        steps.append(PlannedStep(
                            item=item_id, origin=current,
                            destination=move.target, phase="formal",
                            reason="approved formal target"))
            for grant_slot in approval.grants.get(item_id, []):
                if item_id in done:
                    continue
                if grant_slot.key() == current.key():
                    continue
                if grant_slot.key() not in occupied:
                    steps.append(PlannedStep(
                        item=item_id, origin=current,
                        destination=grant_slot, phase="transit",
                        reason="approved transit grant"))
        return steps

    def _report_rejection(self, approval: Approval,
                          problems: List[Dict[str, Any]],
                          conflicts: List[Conflict]) -> BlockedReport:
        group = sorted({item for conflict in conflicts for item in conflict.items}
                       | {str(p.get("item")) for p in problems if p.get("item")})
        edges: List[WaitEdge] = []
        for conflict in conflicts:
            if conflict.kind == "duplicate_target" and conflict.location is not None:
                owners = conflict.items
                for index, item_id in enumerate(owners):
                    other = owners[(index + 1) % len(owners)]
                    if other != item_id:
                        edges.append(WaitEdge(
                            waiter=item_id, waits_for=other,
                            reason="duplicate_target", location=conflict.location,
                            detail=conflict.message))
        return BlockedReport(
            order_id=approval.order_id, stuck_group=group, edges=edges,
            wait_cycle=group if len(group) >= 2 else [],
            cycles=[group] if len(group) >= 2 else [],
            mutual_wait_items=list(group), waiting_items=list(group),
            blocked_items=list(group), conflicts=conflicts,
            message="approval rejected before publication: {} problem(s), {} conflict(s)".format(
                len(problems), len(conflicts)))

    def _build_blocked_report(self, approval: Approval, world: "WorldState",
                              dead_pos: Dict[str, Slot],
                              dead_done: frozenset) -> BlockedReport:
        targets = {move.item: move.target for move in approval.moves}
        occupied = self._occupancy(dead_pos, world)
        edges: List[WaitEdge] = []
        seen_edges = set()

        def add_edge(waiter: str, waits_for: str, reason: str,
                     location: Optional[Slot], detail: str) -> None:
            edge = WaitEdge(waiter, waits_for, reason, location, detail)
            if edge.key() not in seen_edges:
                seen_edges.add(edge.key())
                edges.append(edge)

        for move in approval.moves:
            item_id = move.item
            if item_id in dead_done:
                continue
            target = move.target
            owner = occupied.get(target.key())
            if owner is not None and owner != item_id:
                add_edge(item_id, owner, "target_occupied", target,
                         "{} waits for {} to vacate formal target {}".format(
                             item_id, owner, target.label))
            for prereq in approval.prerequisites_of(item_id):
                if prereq not in dead_done:
                    prereq_target = targets.get(prereq)
                    add_edge(item_id, prereq, "precedence", prereq_target,
                             "work order requires {} to reach formal {} before {} "
                             "may reach {}".format(
                                 prereq,
                                 prereq_target.label if prereq_target else "?",
                                 item_id, target.label))
            for grant_slot in approval.grants.get(item_id, []):
                holder = occupied.get(grant_slot.key())
                if holder is not None and holder != item_id:
                    add_edge(item_id, holder, "transit_occupied", grant_slot,
                             "{} may stage at transit {} but {} currently holds it".format(
                                 item_id, grant_slot.label, holder))

        cycles = _enumerate_cycles(edges)
        transit_edges = [edge for edge in edges if edge.reason == "transit_occupied"]
        chosen = _choose_primary_cycle(cycles, transit_edges)
        if chosen:
            cycle_nodes = list(chosen)
            node_set = set(cycle_nodes)
            scc_group = _scc_group(edges, node_set)
        else:
            cycle_nodes = []
            node_set = set()
            scc_group = sorted({edge.waiter for edge in edges}
                                | {edge.waits_for for edge in edges})
        contention = sorted({edge.waiter for edge in transit_edges}
                            | {edge.waits_for for edge in transit_edges})
        group = sorted(set(scc_group) | set(cycle_nodes))
        message_parts = ["stuck group: {}".format(", ".join(group))]
        if cycle_nodes:
            message_parts.append("wait cycle: {}".format(
                " -> ".join(cycle_nodes + [cycle_nodes[0]])))
        if contention:
            message_parts.append("transit contention between {}".format(
                " and ".join(contention)))
        return BlockedReport(
            order_id=approval.order_id, stuck_group=group, edges=edges,
            wait_cycle=cycle_nodes, cycles=cycles,
            mutual_wait_items=list(cycle_nodes) or group,
            waiting_items=group, blocked_items=group,
            transit_contention=contention,
            message="; ".join(message_parts))

    # ------------------------------------------------------------- submission

    def submit(self, approval: "Approval | Dict[str, Any]", *,
               mode: str = "auto", strict: bool = False,
               step_hook: Optional[Any] = None) -> Receipt:
        """Validate and publish an approval atomically.

        ``mode`` is ``"atomic"`` (complete final-table switch in one batch),
        ``"planned"`` (explicit staged schedule using grants/precedences) or
        ``"auto"`` (planned whenever the spec carries grants or work-order
        precedence, otherwise atomic).  With ``strict=True`` domain failures
        raise :class:`ApprovalBlocked` / :class:`ApprovalError` instead of
        returning a failed :class:`Receipt`.
        """
        approval_obj = Approval.coerce(approval)
        if mode not in ("auto", "atomic", "planned"):
            raise InvalidApprovalError("unknown mode {!r}".format(mode))
        conn = self.conn
        conn.execute("BEGIN")
        try:
            world = self._read_world()
            problems, conflicts = self._validate(approval_obj, world)
            if problems or conflicts:
                conn.execute("ROLLBACK")
                report = self._report_rejection(approval_obj, problems, conflicts)
                receipt = Receipt(
                    ok=False, status="rejected", order_id=approval_obj.order_id,
                    conflicts=[c.to_dict() for c in conflicts],
                    errors=problems, report=report.to_dict(),
                    message="; ".join(p.get("message", str(p)) for p in problems)
                    or "duplicate/conflicting targets")
                if strict:
                    if any(c.kind == "duplicate_target" for c in conflicts):
                        dup = next(c for c in conflicts
                                   if c.kind == "duplicate_target" and c.location)
                        raise DuplicateTargetError(
                            dup.message, dup.items, dup.location, receipt=receipt)
                    raise PreconditionError(receipt.message, problems, receipt)
                return receipt

            use_planned = mode == "planned" or (
                mode == "auto" and (approval_obj.precedences or approval_obj.grants))

            before = {item: coord.to_dict()
                      for item, coord in world.coords.items()
                      if item in set(approval_obj.move_items)}
            if use_planned:
                plan = self._search_plan(approval_obj, world)
                if not plan.ok:
                    conn.execute("ROLLBACK")
                    assert plan.report is not None
                    receipt = Receipt(
                        ok=False, status="blocked", order_id=approval_obj.order_id,
                        report=plan.report.to_dict(),
                        message=plan.report.message)
                    if strict:
                        raise ApprovalBlocked(plan.report, receipt=receipt)
                    return receipt
                step_dicts = self._apply_staged(approval_obj, plan.steps, step_hook)
                execution = "staged"
            else:
                step_dicts = self._apply_atomic(approval_obj)
                execution = "atomic"

            after_world = self._read_world()
            after = {item: after_world.coords[item].to_dict()
                     for item in approval_obj.move_items
                     if item in after_world.coords}
            receipt = Receipt(
                ok=True, status="committed", order_id=approval_obj.order_id,
                execution=execution, steps=step_dicts, before=before, after=after,
                message="approval {} published ({})".format(
                    approval_obj.order_id, execution))
            self._record_commit(approval_obj, receipt, world, after_world)
            conn.execute("COMMIT")
            return receipt
        except ApprovalError:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        except sqlite3.IntegrityError as exc:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            wrapped = ConstraintViolationError(
                "live database constraint rejected the relocation: {}".format(exc))
            if strict:
                raise wrapped from exc
            raise wrapped from exc

    # Backwards-friendly verb aliases.
    apply = submit
    commit_approval = submit

    def run_work_orders(self, approval: "Approval | Dict[str, Any]", *,
                        strict: bool = False,
                        step_hook: Optional[Any] = None) -> Receipt:
        """Force the staged planner for a work-order set."""
        return self.submit(approval, mode="planned", strict=strict,
                           step_hook=step_hook)

    def _apply_atomic(self, approval: Approval) -> List[Dict[str, Any]]:
        conn = self.conn
        location_ids = {slot.key(): self._slot_location_id(slot)
                        for move in approval.moves for slot in (move.target,)}
        for move in approval.moves:
            if location_ids[move.target.key()] is None:
                raise ConstraintViolationError(
                    "missing location row for {}".format(move.target.label))
        item_ids = approval.move_items
        placeholders = ",".join("?" for _ in item_ids)
        conn.execute(
            "DELETE FROM positions WHERE item_id IN ({})".format(placeholders),
            item_ids)
        for move in approval.moves:
            conn.execute(
                "INSERT INTO positions(item_id, location_id) VALUES (?, ?)",
                (move.item, location_ids[move.target.key()]))
            conn.execute(
                "UPDATE tickets SET location_id=? WHERE item_id=?",
                (location_ids[move.target.key()], move.item))
        return [{
            "item": move.item,
            "from": move.origin.to_dict() if move.origin else None,
            "to": move.target.to_dict(),
            "phase": "formal", "reason": "atomic approved switch",
        } for move in approval.moves]

    def _apply_staged(self, approval: Approval, steps: List[PlannedStep],
                      step_hook: Optional[Any]) -> List[Dict[str, Any]]:
        conn = self.conn
        id_cache: Dict[Tuple[str, int], int] = {}

        def location_id(slot: Slot) -> int:
            if slot.key() not in id_cache:
                value = self._slot_location_id(slot)
                if value is None:
                    raise ConstraintViolationError(
                        "missing location row for {}".format(slot.label))
                id_cache[slot.key()] = value
            return id_cache[slot.key()]

        step_dicts: List[Dict[str, Any]] = []
        total = len(steps)
        for index, step in enumerate(steps):
            cursor = conn.execute(
                "UPDATE positions SET location_id=? WHERE item_id=?",
                (location_id(step.destination), step.item))
            if cursor.rowcount != 1:
                raise ConstraintViolationError(
                    "staged move for {} affected {} position rows".format(
                        step.item, cursor.rowcount))
            conn.execute(
                "UPDATE tickets SET location_id=? WHERE item_id=?",
                (location_id(step.destination), step.item))
            step_dict = step.to_dict()
            step_dicts.append(step_dict)
            if step_hook is not None:
                step_hook(step_dict, index, total)
        return step_dicts

    def _record_commit(self, approval: Approval, receipt: Receipt,
                       before_world: "WorldState", after_world: "WorldState") -> None:
        conn = self.conn
        conn.execute(
            "INSERT INTO approval_orders(order_id, status, execution, spec_json, "
            "receipt_json) VALUES (?, 'committed', ?, ?, ?)",
            (approval.order_id, receipt.execution,
             json.dumps(approval.to_dict(), ensure_ascii=False),
             receipt.to_json(indent=None)))
        for item_id in approval.move_items:
            before = before_world.coords.get(item_id)
            after = after_world.coords.get(item_id)
            ticket_ids = [row["ticket_id"] for row in self.conn.execute(
                "SELECT ticket_id FROM tickets WHERE item_id=? ORDER BY ticket_id",
                (item_id,)).fetchall()]
            if before is not None:
                conn.execute(
                    "INSERT INTO item_coordinate_versions(order_id, item_id, version, "
                    "warehouse, loc_code, slot_kind, ticket_ids_json) "
                    "VALUES (?, ?, 'before', ?, ?, ?, ?)",
                    (approval.order_id, item_id, before.warehouse, before.code,
                     before.kind, json.dumps(ticket_ids)))
            if after is not None:
                conn.execute(
                    "INSERT INTO item_coordinate_versions(order_id, item_id, version, "
                    "warehouse, loc_code, slot_kind, ticket_ids_json) "
                    "VALUES (?, ?, 'after', ?, ?, ?, ?)",
                    (approval.order_id, item_id, after.warehouse, after.code,
                     after.kind, json.dumps(ticket_ids)))

    # ------------------------------------------------------- generic writes

    def multi_field_write(self, table: str, key_column: str, key_value: Any,
                         fields: Dict[str, Any]) -> int:
        """Ordinary parameterized multi-field write; DB rules stay enforced."""
        if not fields:
            raise InvalidApprovalError("multi_field_write requires at least one field")
        columns = {row["name"] for row in self.conn.execute(
            "PRAGMA table_info({})".format(_quote_ident(table))).fetchall()}
        if not columns:
            raise InvalidApprovalError("unknown table {!r}".format(table))
        if key_column not in columns:
            raise InvalidApprovalError(
                "table {} has no key column {!r}".format(table, key_column))
        unknown = [name for name in fields if name not in columns]
        if unknown:
            raise InvalidApprovalError(
                "table {} has no columns {}".format(table, unknown))
        assignments = ", ".join("{} = ?".format(_quote_ident(name)) for name in fields)
        values = list(fields.values()) + [key_value]
        sql = "UPDATE {} SET {} WHERE {} = ?".format(
            _quote_ident(table), assignments, _quote_ident(key_column))
        self.conn.execute("BEGIN")
        try:
            cursor = self.conn.execute(sql, values)
            self.conn.execute("COMMIT")
            return cursor.rowcount
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute("ROLLBACK")
            raise

    def generic_insert(self, table: str, row: Dict[str, Any]) -> int:
        columns = {r["name"] for r in self.conn.execute(
            "PRAGMA table_info({})".format(_quote_ident(table))).fetchall()}
        unknown = [name for name in row if name not in columns]
        if unknown:
            raise InvalidApprovalError("table {} has no columns {}".format(table, unknown))
        names = list(row.keys())
        sql = "INSERT INTO {} ({}) VALUES ({})".format(
            _quote_ident(table),
            ", ".join(_quote_ident(name) for name in names),
            ", ".join("?" for _ in names))
        self.conn.execute("BEGIN")
        try:
            cursor = self.conn.execute(sql, list(row.values()))
            self.conn.execute("COMMIT")
            return int(cursor.lastrowid or 0)
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute("ROLLBACK")
            raise


RelocationEngine = WarehouseEngine
WarehouseRelocation = WarehouseEngine
LocationPlanner = WarehouseEngine


class WorldState:
    def __init__(self, coords: Dict[str, Coordinate]):
        self.coords = coords

    def occupant_at(self, slot: Slot) -> Optional[str]:
        for item_id, coordinate in self.coords.items():
            if coordinate.warehouse == slot.warehouse and coordinate.code == slot.code:
                return item_id
        return None


def _quote_ident(name: str) -> str:
    if not all(ch.isalnum() or ch == "_" for ch in name):
        raise InvalidApprovalError("unsafe identifier {!r}".format(name))
    return '"{}"'.format(name.replace('"', '""'))


def _enumerate_cycles(edges: List[WaitEdge], limit: int = 64) -> List[List[str]]:
    graph: Dict[str, List[str]] = {}
    for edge in edges:
        graph.setdefault(edge.waiter, []).append(edge.waits_for)
    cycles: List[List[str]] = []
    seen = set()

    def dfs(start: str, current: str, path: List[str], visited: set) -> None:
        if len(cycles) >= limit:
            return
        for nxt in graph.get(current, []):
            if nxt == start and len(path) >= 2:
                cycle = list(path)
                signature = tuple(sorted(cycle)) + (len(cycle),)
                if signature not in seen:
                    seen.add(signature)
                    cycles.append(cycle)
            elif nxt not in visited and nxt >= start:
                visited.add(nxt)
                path.append(nxt)
                dfs(start, nxt, path, visited)
                path.pop()
                visited.discard(nxt)

    for node in sorted(graph):
        dfs(node, node, [node], {node})
    return cycles


def _choose_primary_cycle(cycles: List[List[str]],
                          transit_edges: List[WaitEdge]) -> Optional[List[str]]:
    if not cycles:
        return None
    transit_pairs = {(edge.waiter, edge.waits_for) for edge in transit_edges}

    def has_transit(cycle: List[str]) -> bool:
        extended = cycle + [cycle[0]]
        return any((extended[index], extended[index + 1]) in transit_pairs
                   for index in range(len(cycle)))

    transit_cycles = [cycle for cycle in cycles if has_transit(cycle)]
    if transit_cycles:
        return sorted(transit_cycles, key=len, reverse=True)[0]
    return sorted(cycles, key=lambda cycle: (-len(cycle), cycle))[0]


def _scc_group(edges: List[WaitEdge], seed_nodes: set) -> List[str]:
    graph: Dict[str, List[str]] = {}
    nodes = set(seed_nodes)
    for edge in edges:
        graph.setdefault(edge.waiter, []).append(edge.waits_for)
        nodes.add(edge.waiter)
        nodes.add(edge.waits_for)
    index_counter = [0]
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: set = set()
    components: List[List[str]] = []

    def strongconnect(node: str) -> None:
        indices[node] = index_counter[0]
        lowlink[node] = index_counter[0]
        index_counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in graph.get(node, []):
            if nxt not in indices:
                strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])
        if lowlink[node] == indices[node]:
            component: List[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            components.append(component)

    for node in sorted(nodes):
        if node not in indices:
            strongconnect(node)
    seed_set = set(seed_nodes)
    for component in components:
        if seed_set & set(component):
            return sorted(component)
    return sorted(seed_set)


# Module-level convenience API -------------------------------------------------

def apply_approval(db_path: str, approval: "Approval | Dict[str, Any]", *,
                    mode: str = "auto", strict: bool = False,
                    step_hook: Optional[Any] = None) -> Receipt:
    with WarehouseEngine(db_path=db_path) as engine:
        return engine.submit(approval, mode=mode, strict=strict,
                             step_hook=step_hook)


submit_approval = apply_approval


def run_work_orders(db_path: str, approval: "Approval | Dict[str, Any]", *,
                    strict: bool = False, step_hook: Optional[Any] = None) -> Receipt:
    with WarehouseEngine(db_path=db_path) as engine:
        return engine.run_work_orders(approval, strict=strict, step_hook=step_hook)


def plan_approval(db_path: str, approval: "Approval | Dict[str, Any]") -> Plan:
    with WarehouseEngine(db_path=db_path) as engine:
        return engine.plan(approval)


def query_item_versions(db_path: str, item_id: str,
                        order_id: Optional[str] = None) -> Dict[str, Any]:
    with WarehouseEngine(db_path=db_path) as engine:
        return engine.get_item_versions(item_id, order_id=order_id)


def multi_field_write(db_path: str, table: str, key_column: str, key_value: Any,
                      fields: Dict[str, Any]) -> int:
    with WarehouseEngine(db_path=db_path) as engine:
        return engine.multi_field_write(table, key_column, key_value, fields)


Warehouse = WarehouseEngine
LocationManager = WarehouseEngine
RelocationPlanner = WarehouseEngine
ApprovalEngine = WarehouseEngine
TicketTracker = WarehouseEngine

relocate = apply_approval
move_items = apply_approval
submit_order = apply_approval
apply_order = apply_approval
execute_approval = apply_approval
run_approval = apply_approval
publish_approval = apply_approval
plan_relocation = plan_approval
query_by_item = query_item_versions
get_item_versions = query_item_versions
find_blocked_report = plan_approval

__all__ += [
    "Warehouse",
    "LocationManager",
    "RelocationPlanner",
    "ApprovalEngine",
    "TicketTracker",
    "relocate",
    "move_items",
    "submit_order",
    "apply_order",
    "execute_approval",
    "run_approval",
    "publish_approval",
    "plan_relocation",
    "query_by_item",
    "get_item_versions",
    "find_blocked_report",
]


# CLI -------------------------------------------------------------------------

def _load_spec(path: str) -> Dict[str, Any]:
    if path == "-":
        return json.loads(sys.stdin.read())
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sqlite_transform.warehouse",
        description="Warehouse location approval and staged relocation engine.")
    sub = parser.add_subparsers(dest="command", required=True)

    init_parser = sub.add_parser("init", help="create and seed a warehouse database")
    init_parser.add_argument("db_path")
    init_parser.add_argument("--scenario", default="full",
                             choices=["canonical", "rings", "full", "none"])

    apply_parser = sub.add_parser("apply", help="submit an approval spec (JSON)")
    apply_parser.add_argument("db_path")
    apply_parser.add_argument("--spec", required=True,
                               help="JSON spec path, or '-' for stdin")
    apply_parser.add_argument("--mode", choices=["auto", "atomic", "planned"],
                              default="auto")
    apply_parser.add_argument("--strict", action="store_true")
    apply_parser.add_argument("--out", help="write receipt JSON to this file")

    query_parser = sub.add_parser("query", help="query both coordinate versions of an item")
    query_parser.add_argument("db_path")
    query_parser.add_argument("item_id")
    query_parser.add_argument("--order-id")

    scenario_parser = sub.add_parser("scenario", help="print a built-in prompt spec")
    scenario_parser.add_argument("name", choices=[
        "rotation", "b99", "blocked", "rings-ok", "rings-deadlock",
        "shared-99-ok", "duplicate"])

    sub.add_parser("demo", help="run every prompt scenario and self-check invariants")

    args = parser.parse_args(argv)

    if args.command == "init":
        engine = create_database(
            args.db_path, scenario=None if args.scenario == "none" else args.scenario)
        engine.close()
        print(json.dumps({"created": os.path.abspath(args.db_path),
                          "scenario": args.scenario}, ensure_ascii=False))
        return 0

    if args.command == "scenario":
        print(prompt_spec(args.name).to_json())
        return 0

    if args.command == "apply":
        spec = _load_spec(args.spec)
        receipt = apply_approval(args.db_path, spec, mode=args.mode,
                                 strict=args.strict)
        text = receipt.to_json()
        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
        print(text)
        return 0

    if args.command == "query":
        result = query_item_versions(args.db_path, args.item_id, args.order_id)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.command == "demo":
        return _run_demo()

    parser.error("unknown command")
    return 2


def _run_demo() -> int:
    failures: List[str] = []

    def check(label: str, condition: bool, detail: str = "") -> None:
        print(("PASS" if condition else "FAIL"), label, detail)
        if not condition:
            failures.append(label)

    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "warehouse.db")
        engine = create_database(db_path, scenario="full")
        receipt = engine.submit(prompt_spec("rotation"))
        check("rotation commits", receipt.ok, receipt.message)
        check("a after W:20",
              engine.coordinate_of("a") == Coordinate("W", 20, "formal"))
        check("b after W:30",
              engine.coordinate_of("b") == Coordinate("W", 30, "formal"))
        check("c after W:10",
              engine.coordinate_of("c") == Coordinate("W", 10, "formal"))
        check("other warehouse X:10 unchanged",
              engine.occupant("X", 10) == "x")
        versions = engine.get_item_versions("a")
        check("a two versions",
              versions["before"]["label"] == "W:10"
              and versions["after"]["label"] == "W:20",
              json.dumps(versions, ensure_ascii=False))
        check("a original tickets follow",
              all(ticket["current_code"] == 20 and ticket["current_warehouse"] == "W"
                  and ticket["original_code"] == 10
                  for ticket in versions["tickets"]))
        engine.close()

        db_path = os.path.join(tmp, "b99.db")
        engine = create_database(db_path, scenario="full")
        receipt = engine.submit(prompt_spec("b99"))
        check("b99 staged rotation commits", receipt.ok, receipt.message)
        check("W:20 carries a", engine.occupant("W", 20) == "a")
        contents = engine.location_contents("W", 20)
        check("W:20 carries a tickets",
              any(t["item_id"] == "a" for t in contents["tickets"]))
        check("transit W:99 empty after", engine.occupant("W", 99) is None)
        engine.close()

        db_path = os.path.join(tmp, "blocked.db")
        engine = create_database(db_path, scenario="full")
        before_dump = engine.snapshot()
        receipt = engine.run_work_orders(prompt_spec("blocked"))
        after_dump = engine.snapshot()
        check("ungranted work orders blocked", not receipt.ok and receipt.status == "blocked")
        check("blocked report names abc group",
              set(receipt.report["stuck_group"]) == {"a", "b", "c"},
              json.dumps(receipt.report, ensure_ascii=False))
        check("blocked publish leaves table identical", before_dump == after_dump)
        engine.close()

        db_path = os.path.join(tmp, "rings-ok.db")
        engine = create_database(db_path, scenario="full")
        receipt = engine.run_work_orders(prompt_spec("rings-ok"))
        check("two rings with 98+99 complete", receipt.ok, receipt.message)
        check("ring final coords",
              engine.coordinate_of("a").code == 20
              and engine.coordinate_of("b").code == 30
              and engine.coordinate_of("c").code == 10
              and engine.coordinate_of("d").code == 50
              and engine.coordinate_of("e").code == 40)
        check("98 and 99 vacated",
              engine.occupant("W", 98) is None and engine.occupant("W", 99) is None)
        engine.close()

        db_path = os.path.join(tmp, "rings-deadlock.db")
        engine = create_database(db_path, scenario="full")
        before_dump = engine.snapshot()
        receipt = engine.run_work_orders(prompt_spec("rings-deadlock"))
        after_dump = engine.snapshot()
        report = receipt.report or {}
        check("single shared 99 deadlocks", not receipt.ok)
        cycle = report.get("wait_cycle", [])
        check("receipt points at b and e",
              "b" in report.get("mutual_wait_items", [])
              and "e" in report.get("mutual_wait_items", []),
              json.dumps(report, ensure_ascii=False))
        check("wait cycle chains b-c-d-e",
              set(cycle) == {"b", "c", "d", "e"}, str(cycle))
        check("deadlock leaves table identical", before_dump == after_dump)
        engine.close()

        db_path = os.path.join(tmp, "shared.db")
        engine = create_database(db_path, scenario="full")
        receipt = engine.run_work_orders(prompt_spec("shared-99-ok"))
        check("independent rings safely share 99", receipt.ok, receipt.message)
        engine.close()

        db_path = os.path.join(tmp, "duplicate.db")
        engine = create_database(db_path, scenario="full")
        before_dump = engine.snapshot()
        receipt = engine.submit(prompt_spec("duplicate"))
        after_dump = engine.snapshot()
        check("duplicate target rejected", not receipt.ok and receipt.status == "rejected")
        conflict = receipt.conflicts[0]
        check("duplicate report gives two items and location",
              set(conflict["items"]) == {"a", "b"}
              and conflict["location"]["label"] == "W:20",
              json.dumps(conflict, ensure_ascii=False))
        check("duplicate rejection no partial publish", before_dump == after_dump)
        engine.close()

    print("\n{} scenario check(s) failed".format(len(failures)) if failures
          else "\nAll warehouse scenario checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
