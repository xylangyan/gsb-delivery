"""Exact rational geometry for the survey cross-check inspection.

All coordinates are kept as :class:`fractions.Fraction` so that integer and
rational ledgers (for example ``1/2``) are handled exactly.  Rectangles use the
half-open convention ``[x0, x1) x [y0, y1)``: the lower-left edge is included
and the upper-right edge is excluded.

The spatial index (``rtree``) is only a candidate pre-filter; every membership
decision in this package is adjudicated by the exact predicates here.  The
arrangement is built from rectangle boundaries only, so the amount of work
depends on the number of ledger entries, never on the magnitude of the
coordinates or on how many integer coordinate units a route passes through.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction

Q = Fraction
Point = tuple[Q, Q]
Edge = tuple[str, str]


def as_q(value: int | str | Fraction) -> Q:
    """Coerce an integer, rational string (``"1/2"``) or Fraction exactly."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):  # pragma: no cover - defensive
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, str):
        return Fraction(value.strip())
    raise TypeError(
        f"coordinate must be int, Fraction or rational string, got {type(value)!r}"
    )


def make_point(x: int | str | Fraction, y: int | str | Fraction) -> Point:
    return (as_q(x), as_q(y))


def q_str(value: Q) -> str:
    """Exact, compact rendering of a rational coordinate."""
    return str(value)


@dataclass(frozen=True)
class Rect:
    """Axis-aligned half-open rectangle ``[x0, x1) x [y0, y1)``."""

    x0: Q
    y0: Q
    x1: Q
    y1: Q

    def __init__(
        self,
        x0: int | str | Fraction,
        y0: int | str | Fraction,
        x1: int | str | Fraction,
        y1: int | str | Fraction,
    ) -> None:
        object.__setattr__(self, "x0", as_q(x0))
        object.__setattr__(self, "y0", as_q(y0))
        object.__setattr__(self, "x1", as_q(x1))
        object.__setattr__(self, "y1", as_q(y1))
        if not (self.x0 < self.x1 and self.y0 < self.y1):
            raise ValueError(
                f"rectangle must satisfy x0<x1 and y0<y1, got "
                f"({self.x0},{self.y0})-({self.x1},{self.y1})"
            )

    # -- exact predicates -------------------------------------------------
    def contains(self, point: Point) -> bool:
        x, y = point
        return self.x0 <= x < self.x1 and self.y0 <= y < self.y1

    def contains_xy(self, x: Q, y: Q) -> bool:
        return self.x0 <= x < self.x1 and self.y0 <= y < self.y1

    def intersects(self, other: Rect) -> bool:
        """Half-open overlap test (touching only at a right edge is disjoint)."""
        return max(self.x0, other.x0) < min(self.x1, other.x1) and max(
            self.y0, other.y0
        ) < min(self.y1, other.y1)

    def intersection(self, other: Rect) -> Rect | None:
        ix0 = max(self.x0, other.x0)
        iy0 = max(self.y0, other.y0)
        ix1 = min(self.x1, other.x1)
        iy1 = min(self.y1, other.y1)
        if ix0 < ix1 and iy0 < iy1:
            return Rect(ix0, iy0, ix1, iy1)
        return None

    def area(self) -> Q:
        return (self.x1 - self.x0) * (self.y1 - self.y0)

    def x_span(self) -> Q:
        return self.x1 - self.x0

    def y_span(self) -> Q:
        return self.y1 - self.y0

    # -- rendering / interop ---------------------------------------------
    def as_tuple(self) -> tuple[Q, Q, Q, Q]:
        return (self.x0, self.y0, self.x1, self.y1)

    def rtree_bbox(self, inflate: float = 0.0) -> tuple[float, float, float, float]:
        """Convert to the doubles accepted by :mod:`rtree`.

        Rtree is only a candidate filter; callers inflate query boxes slightly
        so a correctly rounded boundary double can never drop a candidate.
        """
        return (
            float(self.x0) - inflate,
            float(self.y0) - inflate,
            float(self.x1) + inflate,
            float(self.y1) + inflate,
        )

    def to_json(self) -> dict[str, str]:
        return {
            "x0": q_str(self.x0),
            "y0": q_str(self.y0),
            "x1": q_str(self.x1),
            "y1": q_str(self.y1),
            "convention": "[x0,x1) x [y0,y1)",
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Rect([{self.x0}, {self.x1}) x [{self.y0}, {self.y1}))"


def point_rtree_box(point: Point, relative_eps: float = 1e-12) -> tuple[float, ...]:
    """Conservative double query box around an exact point."""
    x, y = float(point[0]), float(point[1])
    eps = relative_eps * max(1.0, abs(x), abs(y))
    return (x - eps, y - eps, x + eps, y + eps)


def rect_rtree_query_box(rect: Rect, relative_eps: float = 1e-12) -> tuple[float, ...]:
    """Conservative double query box for an exact rectangle."""
    xs = (float(rect.x0), float(rect.x1))
    ys = (float(rect.y0), float(rect.y1))
    ex = relative_eps * max(1.0, max(abs(v) for v in xs))
    ey = relative_eps * max(1.0, max(abs(v) for v in ys))
    return (xs[0] - ex, ys[0] - ey, xs[1] + ex, ys[1] + ey)


def sorted_unique(values: Iterable[Q]) -> list[Q]:
    return sorted(set(values))


def midpoint(a: Q, b: Q) -> Q:
    return (a + b) / 2
