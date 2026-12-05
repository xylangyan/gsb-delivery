"""Exact rational geometry used by the sweep.

All decision-critical arithmetic uses :class:`fractions.Fraction`, so the
switch positions 13/5 and 37/5 are proven exactly rather than read from
samples. Floats are only used for display and for the native R-tree calls.
"""

from __future__ import annotations

import math
from fractions import Fraction
from typing import Callable, Sequence

Number = Fraction
Point = tuple[Fraction, Fraction]
BBox = tuple[Fraction, Fraction, Fraction, Fraction]
Poly = tuple[Fraction, Fraction, Fraction]  # A*s^2 + B*s + C


def fr(value: object) -> Fraction:
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, str):
        return Fraction(value.strip())
    raise TypeError(f"cannot convert {value!r} to Fraction")


def fmt(value: Fraction) -> str:
    """Human readable exact value: ``2.6`` for 13/5, ``197/20`` otherwise."""
    if value.denominator == 1:
        return str(value.numerator)
    decimal = f"{float(value):.12g}"
    if Fraction(decimal) == value:
        return decimal
    return f"{value.numerator}/{value.denominator}"


def point_xy(value: Sequence[object]) -> Point:
    return (fr(value[0]), fr(value[1]))


def bbox_from(values: Sequence[object]) -> BBox:
    box = tuple(fr(v) for v in values)  # type: ignore[assignment]
    minx, miny, maxx, maxy = box
    if minx > maxx or miny > maxy:
        raise ValueError(f"invalid bbox {values!r}")
    return box  # type: ignore[return-value]


def dist2_points(left: Point, right: Point) -> Fraction:
    dx = left[0] - right[0]
    dy = left[1] - right[1]
    return dx * dx + dy * dy


def dist2_point_bbox(point: Point, box: BBox) -> Fraction:
    """Squared Euclidean distance from a point to an axis-aligned bbox.

    This is a provable lower bound on the distance from the query point to
    any calibration coordinate lying inside the box.
    """
    minx, miny, maxx, maxy = box
    px, py = point
    if px < minx:
        dx = minx - px
    elif px > maxx:
        dx = px - maxx
    else:
        dx = Fraction(0)
    if py < miny:
        dy = miny - py
    elif py > maxy:
        dy = py - maxy
    else:
        dy = Fraction(0)
    return dx * dx + dy * dy


def distance2_poly(segment: object, coordinate: Point) -> Poly:
    """Polynomial q(s) = |P(s) - C|^2 along the station-parameter segment."""
    direction = segment.unit_direction()
    offset = (segment.p0[0] - coordinate[0], segment.p0[1] - coordinate[1])
    a = direction[0] * direction[0] + direction[1] * direction[1]
    b = 2 * (offset[0] * direction[0] + offset[1] * direction[1])
    c = offset[0] * offset[0] + offset[1] * offset[1]
    return (a, b, c)


def poly_eval(poly: Poly, station: object) -> Fraction:
    a, b, c = poly
    s = fr(station)
    return a * s * s + b * s + c


def poly_sub(left: Poly, right: Poly) -> Poly:
    return (left[0] - right[0], left[1] - right[1], left[2] - right[2])


def poly_min(poly: Poly, lo: Fraction, hi: Fraction) -> Fraction:
    """Exact minimum of a quadratic on the closed interval [lo, hi]."""
    a, b, _c = poly
    best = poly_eval(poly, lo)
    end_value = poly_eval(poly, hi)
    if end_value < best:
        best = end_value
    if a > 0:
        vertex = -b / (2 * a)
        if lo <= vertex <= hi:
            vertex_value = poly_eval(poly, vertex)
            if vertex_value < best:
                best = vertex_value
    return best


def poly_roots(poly: Poly, lo: Fraction | None = None, hi: Fraction | None = None) -> list[Fraction]:
    """Real roots of a quadratic, clipped to [lo, hi] when given.

    Rational roots are returned exactly; irrational roots are returned as
    Fraction approximations derived from the float root (decision logic
    that needs exact signs uses :func:`poly_min` instead).
    """
    a, b, c = poly
    roots: list[Fraction] = []
    if a == 0:
        if b != 0:
            roots.append(-c / b)
        return _clip_roots(roots, lo, hi)
    discriminant = b * b - 4 * a * c
    if discriminant < 0:
        return []
    root = _exact_sqrt(discriminant)
    if root is not None:
        roots.append((-b - root) / (2 * a))
        roots.append((-b + root) / (2 * a))
    else:
        root_float = math.sqrt(float(discriminant))
        roots.append(Fraction((-float(b) - root_float) / (2 * float(a))))
        roots.append(Fraction((-float(b) + root_float) / (2 * float(a))))
    return _clip_roots(roots, lo, hi)


def _clip_roots(roots: list[Fraction], lo: Fraction | None, hi: Fraction | None) -> list[Fraction]:
    result = []
    for root in roots:
        if lo is not None and root < lo:
            continue
        if hi is not None and root > hi:
            continue
        result.append(root)
    return sorted(set(result))


def _exact_sqrt(value: Fraction) -> Fraction | None:
    num_root = _isqrt(value.numerator)
    den_root = _isqrt(value.denominator)
    if num_root is None or den_root is None:
        return None
    return Fraction(num_root, den_root)


def _isqrt(value: int) -> int | None:
    root = math.isqrt(value)
    return root if root * root == value else None


def crossing_roots(poly_left: Poly, poly_right: Poly, lo: Fraction, hi: Fraction) -> list[Fraction]:
    return poly_roots(poly_sub(poly_left, poly_right), lo, hi)


def station_affine(segment: object, axis: int) -> tuple[Fraction, Fraction]:
    """Return (alpha, beta) with P_axis(s) = alpha + beta*s."""
    p0 = segment.p0[axis]
    p1 = segment.p1[axis]
    direction_component = (p1 - p0) / segment.length
    return (p0, direction_component)


def lb2_pieces(
    box: BBox, segment: object, lo: Fraction, hi: Fraction
) -> list[tuple[Fraction, Fraction, Poly]]:
    """Piecewise-quadratic LB^2(s) on [lo, hi], split at bbox face crossings.

    Each returned triple is ``(piece_lo, piece_hi, polynomial)`` where the
    polynomial equals the squared distance from P(s) to the bbox throughout
    the closed piece (branch is constant on its interior).
    """
    minx, miny, maxx, maxy = box
    ax, bx = station_affine(segment, 0)
    ay, by = station_affine(segment, 1)

    breaks: set[Fraction] = {lo, hi}
    for coefficient, slope, face in ((ax, bx, minx), (ax, bx, maxx), (ay, by, miny), (ay, by, maxy)):
        if slope != 0:
            crossing = (face - coefficient) / slope
            if lo <= crossing <= hi:
                breaks.add(crossing)
    ordered = sorted(breaks)

    pieces: list[tuple[Fraction, Fraction, Poly]] = []
    for left, right in zip(ordered, ordered[1:]):
        if right <= left:
            continue
        midpoint = (left + right) / 2
        px_mid = ax + bx * midpoint
        py_mid = ay + by * midpoint

        if px_mid < minx:
            d0 = minx - ax
            d1 = -bx
            poly_x = (d1 * d1, 2 * d0 * d1, d0 * d0)
        elif px_mid > maxx:
            d0 = ax - maxx
            d1 = bx
            poly_x = (d1 * d1, 2 * d0 * d1, d0 * d0)
        else:
            poly_x = (Fraction(0), Fraction(0), Fraction(0))

        if py_mid < miny:
            d0 = miny - ay
            d1 = -by
            poly_y = (d1 * d1, 2 * d0 * d1, d0 * d0)
        elif py_mid > maxy:
            d0 = ay - maxy
            d1 = by
            poly_y = (d1 * d1, 2 * d0 * d1, d0 * d0)
        else:
            poly_y = (Fraction(0), Fraction(0), Fraction(0))

        poly = (
            poly_x[0] + poly_y[0],
            poly_x[1] + poly_y[1],
            poly_x[2] + poly_y[2],
        )
        pieces.append((left, right, poly))
    return pieces


def negative_ranges(poly: Poly, lo: Fraction, hi: Fraction) -> list[tuple[Fraction, Fraction]]:
    """Open sub-intervals of [lo, hi] where ``poly(s) < 0``."""
    roots = poly_roots(poly, lo, hi)
    cuts = sorted({lo, hi, *roots})
    ranges: list[tuple[Fraction, Fraction]] = []
    for left, right in zip(cuts, cuts[1:]):
        if right <= left:
            continue
        midpoint = (left + right) / 2
        if poly_eval(poly, midpoint) < 0:
            ranges.append((left, right))
    return ranges


def merge_ranges(ranges: Sequence[tuple[Fraction, Fraction]]) -> list[tuple[Fraction, Fraction]]:
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda item: (item[0], item[1]))
    merged: list[list[Fraction]] = [list(ordered[0])]  # type: ignore[list-item]
    for lo, hi in ordered[1:]:
        current = merged[-1]
        if lo <= current[1]:
            if hi > current[1]:
                current[1] = hi
        else:
            merged.append([lo, hi])
    return [(item[0], item[1]) for item in merged]
