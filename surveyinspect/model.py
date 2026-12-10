"""Inspection ledger: survey orders, cross-check permissions and revocations.

A ledger contains:

* construction orders (施工方, side ``"construction"`` / alias ``"A"``) and
  acceptance orders (验收方, side ``"acceptance"`` / alias ``"B"``), each with
  its own half-open rectangular survey area;
* permissions from the manifest, each naming one construction order and one
  acceptance order that may be cross-checked.  A permission optionally carries
  the *only* rectangular range where the pairing is approved; without a region
  it applies wherever both orders cover the point;
* optional revocations that remove a specific pairing inside a rectangle
  (used for the ``[7,8)`` local withdrawal in the first worked example).

An edge (pairing) is usable at an actual point exactly when both orders cover
the point, at least one permission covers it and no matching revocation covers
it.  Every decision here is exact over :class:`Fraction` coordinates.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .geometry import Edge, Point, Rect

CONSTRUCTION = "construction"
ACCEPTANCE = "acceptance"

_SIDE_ALIASES = {
    "A": CONSTRUCTION,
    "B": ACCEPTANCE,
    CONSTRUCTION: CONSTRUCTION,
    ACCEPTANCE: ACCEPTANCE,
    "施工": CONSTRUCTION,
    "施工方": CONSTRUCTION,
    "建设": CONSTRUCTION,
    "验收": ACCEPTANCE,
    "验收方": ACCEPTANCE,
    "监理": ACCEPTANCE,
}


def normalize_side(side: str) -> str:
    try:
        return _SIDE_ALIASES[side]
    except KeyError as exc:  # pragma: no cover - defensive
        raise ValueError(f"unknown order side: {side!r}") from exc


@dataclass(frozen=True)
class Order:
    """One original survey order (原单) with its rectangular area."""

    oid: str
    side: str
    rect: Rect
    note: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "side", normalize_side(self.side))


@dataclass(frozen=True)
class Permission:
    """Manifest entry allowing ``construction`` + ``acceptance`` to re-check.

    ``region=None`` means the pairing is approved over the whole inspected
    domain (subject to both order rectangles).  Otherwise the pairing is only
    approved inside the given half-open rectangle.
    """

    construction: str
    acceptance: str
    region: Rect | None = None
    note: str | None = None

    @property
    def edge(self) -> Edge:
        return (self.construction, self.acceptance)


@dataclass(frozen=True)
class Revocation:
    """Local withdrawal of one pairing inside ``region``."""

    construction: str
    acceptance: str
    region: Rect
    note: str | None = None

    @property
    def edge(self) -> Edge:
        return (self.construction, self.acceptance)


@dataclass
class Ledger:
    orders: dict[str, Order] = field(default_factory=dict)
    permissions: list[Permission] = field(default_factory=list)
    revocations: list[Revocation] = field(default_factory=list)

    def add_order(self, order: Order) -> Ledger:
        if order.oid in self.orders:
            raise ValueError(f"duplicate order id: {order.oid}")
        self.orders[order.oid] = order
        return self

    def add_permission(self, permission: Permission) -> Ledger:
        self._validate_pair(permission.construction, permission.acceptance)
        self.permissions.append(permission)
        return self

    def add_revocation(self, revocation: Revocation) -> Ledger:
        self._validate_pair(revocation.construction, revocation.acceptance)
        self.revocations.append(revocation)
        return self

    def _validate_pair(self, construction_id: str, acceptance_id: str) -> None:
        if construction_id not in self.orders:
            raise KeyError(f"unknown construction order: {construction_id}")
        if acceptance_id not in self.orders:
            raise KeyError(f"unknown acceptance order: {acceptance_id}")
        if self.orders[construction_id].side != CONSTRUCTION:
            raise ValueError(f"{construction_id} is not a construction order")
        if self.orders[acceptance_id].side != ACCEPTANCE:
            raise ValueError(f"{acceptance_id} is not an acceptance order")

    def order(self, oid: str) -> Order:
        return self.orders[oid]

    def orders_on_side(self, side: str) -> list[Order]:
        wanted = normalize_side(side)
        return [o for o in self.orders.values() if o.side == wanted]

    def covers(self, oid: str, point: Point) -> bool:
        return self.orders[oid].rect.contains(point)

    def permissions_for(self, edge: Edge) -> list[Permission]:
        a, b = edge
        return [
            p for p in self.permissions if p.construction == a and p.acceptance == b
        ]

    def revocations_for(self, edge: Edge) -> list[Revocation]:
        a, b = edge
        return [
            r for r in self.revocations if r.construction == a and r.acceptance == b
        ]

    def edge_is_active(self, edge: Edge, point: Point) -> bool:
        """Exact legality of one pairing at one actual point."""
        a, b = edge
        order_a = self.orders.get(a)
        order_b = self.orders.get(b)
        if order_a is None or order_b is None:
            return False
        if not order_a.rect.contains(point) or not order_b.rect.contains(point):
            return False
        approved = False
        for permission in self.permissions_for(edge):
            if permission.region is None or permission.region.contains(point):
                approved = True
                break
        if not approved:
            return False
        for revocation in self.revocations_for(edge):
            if revocation.region.contains(point):
                return False
        return True

    def active_edges(self, point: Point) -> set[Edge]:
        """All legal pairings at ``point`` (orders + permits + revocations)."""
        return {
            permission.edge
            for permission in self.permissions
            if self.edge_is_active(permission.edge, point)
        }

    def active_orders(self, point: Point) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {
            CONSTRUCTION: [],
            ACCEPTANCE: [],
        }
        for order in self.orders.values():
            if order.rect.contains(point):
                result[order.side].append(order.oid)
        result[CONSTRUCTION].sort()
        result[ACCEPTANCE].sort()
        return result
