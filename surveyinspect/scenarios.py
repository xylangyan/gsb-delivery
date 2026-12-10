"""Canonical worked scenarios from the inspection specification.

Scenario ``s1`` is the rectangle area statistics case:

* window ``[0,10) x [0,1)``;
* A1 ``[0,8)``, A2 ``[4,10)``; B1 ``[2,9)``, B2 ``[6,10)``; all with y in
  ``[0,1)``;
* permits A1-B1, A1-B2, A2-B1;
* before the local A1-B2 revocation the 0/1/2-group areas are 3/5/2;
* after revoking A1-B2 only inside ``[7,8) x [0,1)`` they are 3/6/1;
* the two-group band is ``[6,8)`` with canonical pairs A1-B2 + A2-B1;
* the exact point ``(9, 1/2)`` is inside the window and reports zero groups.

Scenario ``route-blocked`` / ``route-c`` is the directed y=1/2 route from
x=0 to x=9 with all four base orders covering the whole window, direct pairs
allowed on ``[0,7)`` and cross pairs on ``[3,10)``.  Starting from the direct
two-group matching is impossible to walk through by single-group handovers;
adding the backup construction order C (``[4,6)``, C-B1 allowed there) opens
the three-switch chain at ``x=4`` and ends on the cross matching.
"""

from __future__ import annotations

from fractions import Fraction

from .geometry import Rect, make_point
from .model import Ledger, Order, Permission, Revocation
from .route import Route

WINDOW = Rect(0, 0, 10, 1)
MID_Y = Fraction(1, 2)
ROUTE_END_X = 9


def s1_ledger(revoked: bool = False) -> tuple[Ledger, Rect]:
    ledger = Ledger()
    ledger.add_order(Order("A1", "A", Rect(0, 0, 8, 1), "施工单 A1 横向[0,8)"))
    ledger.add_order(Order("A2", "A", Rect(4, 0, 10, 1), "施工单 A2 横向[4,10)"))
    ledger.add_order(Order("B1", "B", Rect(2, 0, 9, 1), "验收单 B1 横向[2,9)"))
    ledger.add_order(Order("B2", "B", Rect(6, 0, 10, 1), "验收单 B2 横向[6,10)"))
    ledger.add_permission(Permission("A1", "B1", note="清单许可 A1-B1"))
    ledger.add_permission(Permission("A1", "B2", note="清单许可 A1-B2"))
    ledger.add_permission(Permission("A2", "B1", note="清单许可 A2-B1"))
    if revoked:
        ledger.add_revocation(
            Revocation("A1", "B2", Rect(7, 0, 8, 1), "仅在 [7,8)x[0,1) 撤销 A1-B2")
        )
    return ledger, WINDOW


def route_ledger(with_backup_c: bool = False) -> tuple[Ledger, Rect, Route]:
    ledger = Ledger()
    full = Rect(0, 0, 10, 1)
    ledger.add_order(Order("A1", "A", full, "施工单 A1 覆盖整窗"))
    ledger.add_order(Order("A2", "A", full, "施工单 A2 覆盖整窗"))
    ledger.add_order(Order("B1", "B", full, "验收单 B1 覆盖整窗"))
    ledger.add_order(Order("B2", "B", full, "验收单 B2 覆盖整窗"))

    direct_region = Rect(0, 0, 7, 1)
    cross_region = Rect(3, 0, 10, 1)
    ledger.add_permission(
        Permission("A1", "B1", direct_region, "直配 A1-B1 仅准 [0,7)")
    )
    ledger.add_permission(
        Permission("A2", "B2", direct_region, "直配 A2-B2 仅准 [0,7)")
    )
    ledger.add_permission(
        Permission("A1", "B2", cross_region, "交叉 A1-B2 仅准 [3,10)")
    )
    ledger.add_permission(
        Permission("A2", "B1", cross_region, "交叉 A2-B1 仅准 [3,10)")
    )

    if with_backup_c:
        c_region = Rect(4, 0, 6, 1)
        ledger.add_order(Order("C", "A", c_region, "施工备单 C 仅覆盖 [4,6)"))
        ledger.add_permission(Permission("C", "B1", c_region, "C 仅在 [4,6) 允许配 B1"))

    route = Route(
        vertices=[make_point(0, MID_Y), make_point(ROUTE_END_X, MID_Y)],
        required_groups=2,
        initial_matching=(("A1", "B1"), ("A2", "B2")),
        target_matching=(("A1", "B2"), ("A2", "B1")),
        name="y=1/2, x:0 -> 9",
    )
    return ledger, WINDOW, route


EXPECTED_S1_AREAS = {0: 3, 1: 5, 2: 2}
EXPECTED_S1_REVOKED_AREAS = {0: 3, 1: 6, 2: 1}
EXPECTED_TWO_GROUP_MATCHING = (("A1", "B2"), ("A2", "B1"))
EXPECTED_C_SWITCHES = [
    (
        (Fraction(4), MID_Y),
        (("A1", "B1"), ("A2", "B2")),
        (("A2", "B2"), ("C", "B1")),
        ("A1", "B1"),
        ("C", "B1"),
    ),
    (
        (Fraction(4), MID_Y),
        (("A2", "B2"), ("C", "B1")),
        (("A1", "B2"), ("C", "B1")),
        ("A2", "B2"),
        ("A1", "B2"),
    ),
    (
        (Fraction(4), MID_Y),
        (("A1", "B2"), ("C", "B1")),
        (("A1", "B2"), ("A2", "B1")),
        ("C", "B1"),
        ("A2", "B1"),
    ),
]
