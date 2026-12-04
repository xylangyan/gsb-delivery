"""Meter geometry for the A=(0,0), B=(10,0), C=(10,4), D=(20,4) map.

All coordinates are the prompt's meter frame ``(x_east, y_north)``. Directed
edges are straight axis-aligned segments, so source-end distance ``t`` in
meters maps linearly to a point and route mileage advances one meter per unit
of ``t``.
"""
from __future__ import annotations

import math
from typing import Iterable, Sequence, Tuple

XY = Tuple[float, float]
EPS = 1e-9


def distance(a: Sequence[float], b: Sequence[float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def polyline_length(points: Iterable[Sequence[float]]) -> float:
    points = list(points)
    return sum(distance(points[i], points[i + 1]) for i in range(len(points) - 1))


def clip_interval(lo: float, hi: float, cut_lo: float, cut_hi: float) -> Tuple[float, float] | None:
    """Intersection of two half-open style intervals; ``None`` when empty."""
    clipped_lo = max(lo, cut_lo)
    clipped_hi = min(hi, cut_hi)
    if clipped_hi - clipped_lo > EPS:
        return clipped_lo, clipped_hi
    return None


def intervals_tile(intervals: Sequence[Tuple[float, float]], length: float, tol: float = 1e-6) -> bool:
    """Whether half-open intervals partition ``[0, length]`` without gaps/overlaps."""
    ordered = sorted((float(a), float(b)) for a, b in intervals)
    if not ordered:
        return False
    if abs(ordered[0][0]) > tol or abs(ordered[-1][1] - length) > tol:
        return False
    for (_, prev_end), (next_start, _) in zip(ordered, ordered[1:]):
        if abs(prev_end - next_start) > tol:
            return False
    return True


def merge_boundaries(route_meters: Iterable[float], tol: float = 1e-7) -> list[float]:
    """Merge boundary route distances that coincide (shared endpoints)."""
    merged: list[float] = []
    for value in sorted(route_meters):
        if not merged or abs(value - merged[-1]) > tol:
            merged.append(round(value, 9))
    return merged


def to_library_yx(point_xy: Sequence[float]) -> XY:
    """Convert prompt ``(x, y)`` meters to LeuvenMapMatching ``(y, x)`` convention."""
    x, y = point_xy[0], point_xy[1]
    return (float(y), float(x))
