"""Time-window line-of-sight visibility against an ellipsoid.

Unlike :func:`pymap3d.los.lookAtSpheroid`, which answers for a single pose,
this module tracks a whole acquisition segment.  The acquisition side only
provides the geocentric observer position and the line-of-sight vector at the
two ends of each segment; both are interpolated linearly in time inside the
segment.  The length of a direction vector is irrelevant: only its orientation
is used, so scaling a direction never changes the reported windows.

The ellipsoid is the triaxial quadric

    x^2/a^2 + y^2/a^2 + z^2/c^2 = 1

and a ray at time ``t`` is ``P(t) + s*D(t)`` with ``s >= 0`` (forward only).
Substitution gives a quadratic in ``s``.  Each ray is classified directly as
hit / graze / miss from its forward roots, so roots behind the observer never
count as acquisitions.  Adaptive bisection on that classification isolates
entry/exit instants, and a grazing contact whose forward double root exists
for just one instant is reported as a single point, never an imaging interval.
Regions where the linearly interpolated line-of-sight vanishes, and timeline
voids between attitude segments, are reported as evidence gaps.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from .ellipsoid import Ellipsoid, resolve_ellipsoid

__all__ = [
    "AttitudeSegment",
    "BoundaryWitness",
    "VisibilityWindow",
    "VisibilityResult",
    "line_ellipsoid_intersection",
    "visibility_windows",
    "point_visibility",
]

_EPS = 2.220446049250313e-16

# Witness ``kind`` vocabulary.
KIND_ENTER = "enter"
KIND_EXIT = "exit"
KIND_TANGENT = "tangent"
KIND_GAP = "gap"
KIND_SEGMENT_START = "segment_start"
KIND_SEGMENT_END = "segment_end"


def _vec3(value: Any) -> tuple[float, float, float]:
    """Coerce an array-like into a plain 3-tuple of floats."""
    vec = tuple(float(v) for v in value)
    if len(vec) != 3:
        raise ValueError(f"expected a 3-component vector, got {len(vec)} components")
    return vec  # type: ignore[return-value]


def _lerp(v0: tuple[float, float, float], v1: tuple[float, float, float], u: float):
    return (
        v0[0] + u * (v1[0] - v0[0]),
        v0[1] + u * (v1[1] - v0[1]),
        v0[2] + u * (v1[2] - v0[2]),
    )


def _norm(vec: tuple[float, float, float]) -> float:
    return math.sqrt(vec[0] ** 2 + vec[1] ** 2 + vec[2] ** 2)


def _quadratic_coeffs(
    position: tuple[float, float, float],
    direction: tuple[float, float, float],
    inv_axes2: tuple[float, float, float],
) -> tuple[float, float, float]:
    """Coefficients A, B, C of F(P + s D) = A s^2 + 2 B s + C."""
    wx, wy, wz = inv_axes2
    ax, ay, az = direction
    px, py, pz = position
    quad = wx * ax * ax + wy * ay * ay + wz * az * az
    cross = wx * px * ax + wy * py * ay + wz * pz * az
    const = wx * px * px + wy * py * py + wz * pz * pz - 1.0
    return quad, cross, const


def _intersection_from_coeffs(
    position: tuple[float, float, float],
    direction: tuple[float, float, float],
    coeffs: tuple[float, float, float],
    inv_axes2: tuple[float, float, float],
    slant_tol: float,
) -> "Intersection":
    quad, cross, const = coeffs
    discriminant = cross * cross - quad * const
    disc_scale = max(1.0, cross * cross, quad * abs(const))
    tangent_band = _EPS * disc_scale
    roots: tuple[float, ...]
    if discriminant < -tangent_band:
        roots = ()
    else:
        if discriminant < 0.0:
            discriminant = 0.0
        root = math.sqrt(discriminant)
        roots = tuple(sorted(((-cross - root) / quad, (-cross + root) / quad)))

    forward = [s for s in roots if s > slant_tol]
    slant_range = forward[0] if forward else None
    if slant_range is None:
        point = None
        residual = math.nan
    else:
        point = (
            position[0] + slant_range * direction[0],
            position[1] + slant_range * direction[1],
            position[2] + slant_range * direction[2],
        )
        wx, wy, wz = inv_axes2
        surface = wx * point[0] ** 2 + wy * point[1] ** 2 + wz * point[2] ** 2
        residual = abs(surface - 1.0)
    return Intersection(
        roots=roots,
        slant_range=slant_range,
        point=point,
        residual=residual,
        discriminant=discriminant,
    )


@dataclass(frozen=True)
class Intersection:
    """Result of intersecting one ray with the ellipsoid."""

    roots: tuple[float, ...]
    slant_range: float | None
    point: tuple[float, float, float] | None
    residual: float
    discriminant: float

    @property
    def hits(self) -> bool:
        """True when a forward (s > 0) intersection exists."""
        return self.slant_range is not None


@dataclass(frozen=True)
class BoundaryWitness:
    """Evidence for one boundary of a reported visibility window.

    Attributes
    ----------
    time : float
        Boundary time in the caller's time units.
    kind : str
        One of ``enter``, ``exit``, ``tangent``, ``gap``, ``segment_start``,
        ``segment_end``.
    point : tuple[float, float, float] | None
        Geocentric intersection point at the boundary; ``None`` when the
        boundary is an attitude gap with no usable ray.
    slant_range : float | None
        Forward slant range from observer to ``point``.
    residual : float
        Absolute ellipsoid equation residual at ``point``; a direct check of
        how solid the witness is.
    time_uncertainty : float
        Half-width of the bracket the boundary was localised within; never
        smaller than the requested endpoint tolerance.
    detail : str
        Human-readable note (clamping, tangent merge, gap reason, ...).
    """

    time: float
    kind: str
    point: tuple[float, float, float] | None
    slant_range: float | None
    residual: float
    time_uncertainty: float
    detail: str = ""


@dataclass(frozen=True)
class VisibilityWindow:
    """A cuttable time window, or a single-point grazing contact."""

    start: float
    end: float
    kind: str
    start_witness: BoundaryWitness
    end_witness: BoundaryWitness
    interior_tangencies: tuple[BoundaryWitness, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def is_point(self) -> bool:
        return self.kind == "point"

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def contains(self, time: float, tolerance: float = 0.0) -> bool:
        """Membership test; point windows only match within ``tolerance``."""
        if self.is_point:
            return abs(time - self.start) <= tolerance
        return self.start - tolerance <= time <= self.end + tolerance

    def sample_mask(self, times: Sequence[float]) -> Any:
        """Boolean mask of original sample times falling in this window."""
        tol = self.start_witness.time_uncertainty
        values = [self.contains(float(t), tol) for t in times]
        try:
            import numpy as np

            return np.asarray(values, dtype=bool)
        except ImportError:
            return values


@dataclass(frozen=True)
class AttitudeSegment:
    """One linearly interpolated attitude/position segment.

    Parameters
    ----------
    t0, t1 : float
        Segment end times (``t1 > t0``).
    position0, position1 : tuple[float, float, float]
        Geocentric observer positions at the ends.
    direction0, direction1 : tuple[float, float, float]
        Line-of-sight vectors at the ends.  Only the orientation matters.
    """

    t0: float
    t1: float
    position0: tuple[float, float, float]
    position1: tuple[float, float, float]
    direction0: tuple[float, float, float]
    direction1: tuple[float, float, float]

    def __post_init__(self) -> None:
        if not self.t1 > self.t0:
            raise ValueError("segment requires t1 > t0")
        object.__setattr__(self, "position0", _vec3(self.position0))
        object.__setattr__(self, "position1", _vec3(self.position1))
        object.__setattr__(self, "direction0", _vec3(self.direction0))
        object.__setattr__(self, "direction1", _vec3(self.direction1))

    @classmethod
    def coerce(cls, value: Any) -> "AttitudeSegment":
        if isinstance(value, AttitudeSegment):
            return value
        seq = tuple(value)
        if len(seq) != 6:
            raise ValueError(
                "segment must be (t0, t1, position0, position1, direction0, direction1)"
            )
        return cls(seq[0], seq[1], seq[2], seq[3], seq[4], seq[5])

    def pose_at(self, time: float):
        u = (time - self.t0) / (self.t1 - self.t0)
        return (
            _lerp(self.position0, self.position1, u),
            _lerp(self.direction0, self.direction1, u),
        )


@dataclass(frozen=True)
class VisibilityResult:
    """Windows, witnesses and uncovered gaps for the whole request."""

    windows: tuple[VisibilityWindow, ...]
    gaps: tuple[BoundaryWitness, ...]
    unknown_intervals: tuple[tuple[float, float], ...]
    coverage: tuple[tuple[float, float], ...]
    ellipsoid: Ellipsoid
    time_tolerance: float
    tangent_tolerance: float

    @property
    def witnesses(self) -> tuple[BoundaryWitness, ...]:
        out: list[BoundaryWitness] = list(self.gaps)
        for window in self.windows:
            out.append(window.start_witness)
            if not window.is_point:
                out.append(window.end_witness)
            out.extend(window.interior_tangencies)
        return tuple(sorted(out, key=lambda w: (w.time, w.kind)))

    def visible_mask(self, times: Sequence[float]) -> Any:
        """Boolean mask over original sample times for every window."""
        values = [any(w.contains(float(t), w.start_witness.time_uncertainty) for w in self.windows)
                  for t in times]
        try:
            import numpy as np

            return np.asarray(values, dtype=bool)
        except ImportError:
            return values


def line_ellipsoid_intersection(
    position: Any,
    direction: Any,
    ell: Ellipsoid | None = None,
) -> Intersection:
    """Intersect a single ray ``position + s * direction`` with the ellipsoid.

    All quadratic roots are returned in ``Intersection.roots``; roots behind
    the observer (``s <= 0``) are never treated as acquisitions.  The nearest
    forward root wins when several exist.

    Raises
    ------
    ValueError
        If ``direction`` is the zero vector.
    """
    ellipsoid = resolve_ellipsoid(ell)
    pos = _vec3(position)
    vec = _vec3(direction)
    if _norm(vec) <= _EPS * max(1.0, _norm(pos)):
        raise ValueError("direction vector must be non-zero")
    inv_axes2 = _inv_axes2(ellipsoid)
    coeffs = _quadratic_coeffs(pos, vec, inv_axes2)
    slant_tol = 1e-12 * max(1.0, _norm(pos))
    return _intersection_from_coeffs(pos, vec, coeffs, inv_axes2, slant_tol)


def point_visibility(
    position: Any,
    direction: Any,
    ell: Ellipsoid | None = None,
) -> tuple[float, float, float] | None:
    """Single-pose query: return the nearest forward hit point, or ``None``."""
    result = line_ellipsoid_intersection(position, direction, ell)
    return result.point


def _inv_axes2(ellipsoid: Ellipsoid) -> tuple[float, float, float]:
    a2 = ellipsoid.semimajor_axis**2
    c2 = ellipsoid.semiminor_axis**2
    return (1.0 / a2, 1.0 / a2, 1.0 / c2)


def _noise_floor(
    segment: AttitudeSegment,
    inv_axes2: tuple[float, float, float],
    nodes: list[float],
) -> float:
    """Conservative floating-point floor on |g| = |Delta / A^2|."""
    scale2 = 1.0
    for time in nodes:
        position, direction = segment.pose_at(time)
        coeffs = _quadratic_coeffs(position, direction, inv_axes2)
        quad, cross, const = coeffs
        if quad > 0.0:
            scale2 = max(scale2, (cross * cross + quad * abs(const)) / (quad * quad))
    return 64.0 * _EPS * scale2


def _zero_direction_gaps(
    segment: AttitudeSegment, time_tol: float
) -> tuple[tuple[float, float, float], ...]:
    """Localise where the interpolated direction vanishes.

    ``|D(t)|^2`` is quadratic in the interpolation parameter; a zero inside
    the segment means opposite end directions with a null ray in between.
    """
    d0 = segment.direction0
    d1 = segment.direction1
    dd = (d1[0] - d0[0], d1[1] - d0[1], d1[2] - d0[2])
    a = dd[0] ** 2 + dd[1] ** 2 + dd[2] ** 2
    b = 2.0 * (d0[0] * dd[0] + d0[1] * dd[1] + d0[2] * dd[2])
    c = d0[0] ** 2 + d0[1] ** 2 + d0[2] ** 2
    length_scale = max(1.0, _norm(d0), _norm(d1))
    zero_band = (1e-12 * length_scale) ** 2
    if a <= 0.0:
        if c <= zero_band:
            return ((segment.t0, segment.t1, time_tol),)
        return ()
    disc = b * b - 4.0 * a * c
    if disc < 0.0:
        return ()
    disc = max(disc, 0.0)
    root = math.sqrt(disc)
    raw = ((-b - root) / (2.0 * a), (-b + root) / (2.0 * a))
    u_roots = []
    for u in raw:
        if 0.0 <= u <= 1.0 and all(abs(u - kept) > _EPS for kept in u_roots):
            u_roots.append(u)
    gaps = []
    for u in u_roots:
        # Half-width of the near-zero bracket, from |D|^2 = zero_band.
        delta_u = math.sqrt(zero_band / a) if a > 0.0 else 0.0
        t_center = segment.t0 + u * (segment.t1 - segment.t0)
        half = max(time_tol, delta_u * (segment.t1 - segment.t0))
        lo = max(segment.t0, t_center - half)
        hi = min(segment.t1, t_center + half)
        gaps.append((lo, hi, half))
    return tuple(gaps)


def _make_witness(
    segment: AttitudeSegment,
    time: float,
    kind: str,
    inv_axes2: tuple[float, float, float],
    uncertainty: float,
    detail: str,
) -> BoundaryWitness:
    position, direction = segment.pose_at(time)
    if _norm(direction) <= 1e-12 * max(1.0, _norm(position)):
        return BoundaryWitness(time, kind, None, None, math.nan, uncertainty, detail)
    coeffs = _quadratic_coeffs(position, direction, inv_axes2)
    slant_tol = 1e-12 * max(1.0, _norm(position))
    hit = _intersection_from_coeffs(position, direction, coeffs, inv_axes2, slant_tol)
    if hit.point is None:
        # Bisection may stop just on the no-real-root side of a boundary; the
        # quadratic's double root is then the best-supported contact point.
        double_root = -coeffs[1] / coeffs[0] if coeffs[0] > 0.0 else math.nan
        if double_root > -slant_tol:
            point = (
                position[0] + double_root * direction[0],
                position[1] + double_root * direction[1],
                position[2] + double_root * direction[2],
            )
            wx, wy, wz = inv_axes2
            residual = abs(wx * point[0] ** 2 + wy * point[1] ** 2 + wz * point[2] ** 2 - 1.0)
            return BoundaryWitness(time, kind, point, max(double_root, 0.0), residual,
                                   uncertainty, detail)
    return BoundaryWitness(time, kind, hit.point, hit.slant_range, hit.residual,
                           uncertainty, detail)


def _ray_status(
    segment: AttitudeSegment,
    time: float,
    inv_axes2: tuple[float, float, float],
    hit_tol: float,
    tangent_band2: float,
) -> tuple[str, float, float]:
    """Classify one ray.

    Returns ``(state, q, discriminant_normalised)`` where ``state`` is one of
    ``hit``, ``graze``, ``miss`` or ``gap`` (null interpolated direction).
    ``q`` is a continuous-in-sign scalar: the nearest forward slant range on a
    hit, a negative margin on a miss, and ~0 at a boundary.  A positive line
    discriminant whose roots are both behind the observer is still a miss.
    """
    position, direction = segment.pose_at(time)
    if _norm(direction) <= 1e-12 * max(1.0, _norm(position)):
        return "gap", math.nan, math.nan
    coeffs = _quadratic_coeffs(position, direction, inv_axes2)
    quad, cross, const = coeffs
    discriminant = cross * cross - quad * const
    disc_norm = discriminant / (quad * quad)

    if discriminant < -tangent_band2:
        return "miss", -math.sqrt(-disc_norm), disc_norm

    root = math.sqrt(max(discriminant, 0.0))
    roots = sorted(((-cross - root) / quad, (-cross + root) / quad))
    forward = [s for s in roots if s > hit_tol]
    if forward:
        q = forward[0]
        if q <= hit_tol or abs(disc_norm) <= tangent_band2:
            return "graze", q, disc_norm
        return "hit", q, disc_norm

    nearest_behind = min(abs(s) for s in roots)
    return "miss", -max(hit_tol, nearest_behind), disc_norm


_STATE_CODE = {"miss": -1, "gap": 0, "graze": 0, "hit": 1}


def _bisect_status(
    segment: AttitudeSegment,
    lo: float,
    hi: float,
    inv_axes2: tuple[float, float, float],
    hit_tol: float,
    tangent_band2: float,
    time_tol: float,
) -> tuple[float, float]:
    """Bisect any ray-status transition inside a bracket."""
    s_lo = _STATE_CODE[_ray_status(segment, lo, inv_axes2, hit_tol, tangent_band2)[0]]
    for _ in range(100):
        if hi - lo <= time_tol:
            break
        mid = 0.5 * (lo + hi)
        s_mid = _STATE_CODE[_ray_status(segment, mid, inv_axes2,
                                        hit_tol, tangent_band2)[0]]
        if s_mid == s_lo:
            lo, s_lo = mid, s_mid
        else:
            hi = mid
    return 0.5 * (lo + hi), 0.5 * (hi - lo)


def _scan_segment(
    segment: AttitudeSegment,
    inv_axes2: tuple[float, float, float],
    time_tol: float,
    tangent_tol: float,
) -> tuple[list[BoundaryWitness], list[BoundaryWitness], float]:
    """Return (contact events, gap events, effective discriminant band).

    The scan works on the actual forward-hit scalar ``q(t)``, not on the bare
    line discriminant: a ray whose quadratic roots are both behind the
    observer cannot acquire.  Adaptive recursion partitions the segment into
    miss / graze / hit runs; isolated graze runs become single-point tangent
    contacts, while hit runs yield enter/exit boundaries.
    """
    duration = segment.t1 - segment.t0
    grid_n = max(64, min(4096, int(math.ceil(duration / max(time_tol, duration / 4096.0)))))
    nodes = [segment.t0 + duration * i / grid_n for i in range(grid_n + 1)]
    hit_tol = 1e-12 * max([1.0] + [_norm(segment.pose_at(t)[0]) for t in nodes])
    tangent_band2 = max(tangent_tol**2,
                        _noise_floor(segment, inv_axes2, nodes))

    def code(time: float) -> int:
        return _STATE_CODE[
            _ray_status(segment, time, inv_axes2, hit_tol, tangent_band2)[0]
        ]

    codes = [code(t) for t in nodes]

    brackets: list[tuple[float, float, int, int]] = []

    def collect(lo: float, hi: float, s_lo: int, s_hi: int, depth: int) -> None:
        if s_lo == s_hi:
            return
        if depth <= 0 or hi - lo <= time_tol:
            brackets.append((lo, hi, s_lo, s_hi))
            return
        mid = 0.5 * (lo + hi)
        collect(lo, mid, s_lo, code(mid), depth - 1)
        collect(mid, hi, code(mid), s_hi, depth - 1)

    for i in range(grid_n):
        collect(nodes[i], nodes[i + 1], codes[i], codes[i + 1], 40)

    events: list[BoundaryWitness] = []

    for lo, hi, s_lo, s_hi in brackets:
        if s_lo != 1 and s_hi != 1:
            continue
        entering = s_hi == 1
        root, half = _bisect_status(segment, lo, hi, inv_axes2,
                                    hit_tol, tangent_band2, time_tol)
        events.append(_make_witness(
            segment, root, KIND_ENTER if entering else KIND_EXIT,
            inv_axes2, max(time_tol, half),
            "forward ray enters the ellipsoid" if entering
            else "forward ray leaves the ellipsoid"))

    def disc_norm(time: float) -> float:
        return _ray_status(segment, time, inv_axes2, hit_tol, tangent_band2)[2]

    def maximize_disc(lo: float, hi: float) -> float:
        """Golden-section maximum of the line discriminant on a cell."""
        gr = (math.sqrt(5.0) - 1.0) * 0.5
        inner_lo = hi - gr * (hi - lo)
        inner_hi = lo + gr * (hi - lo)
        f_lo, f_hi = -disc_norm(inner_lo), -disc_norm(inner_hi)
        for _ in range(100):
            if hi - lo <= time_tol:
                break
            if f_lo < f_hi:
                hi, inner_hi, f_hi = inner_hi, inner_lo, f_lo
                inner_lo = hi - gr * (hi - lo)
                f_lo = -disc_norm(inner_lo)
            else:
                lo, inner_lo, f_lo = inner_lo, inner_hi, f_hi
                inner_hi = lo + gr * (hi - lo)
                f_hi = -disc_norm(inner_hi)
        return 0.5 * (lo + hi)

    # Cells that may host an isolated tangent: any cell touching a zero node,
    # a miss/zero bracket, or whose midpoint discriminant curves upward.
    candidate_cells: set[int] = set()
    for idx, node_code in enumerate(codes):
        if node_code == 0:
            candidate_cells.add(max(0, idx - 1))
            candidate_cells.add(min(grid_n - 1, idx))
    for lo, hi, s_lo, s_hi in brackets:
        if s_lo != 1 and s_hi != 1:
            idx = min(range(grid_n),
                      key=lambda k: abs(0.5 * (nodes[k] + nodes[k + 1])
                                        - 0.5 * (lo + hi)))
            candidate_cells.add(idx)
    node_disc = [disc_norm(t) for t in nodes]
    for i in range(grid_n):
        mid = 0.5 * (nodes[i] + nodes[i + 1])
        if codes[i] == -1 and codes[i + 1] == -1 and disc_norm(mid) > max(
                node_disc[i], node_disc[i + 1]):
            candidate_cells.add(i)

    for i in sorted(candidate_cells):
        lo, hi = nodes[i], nodes[i + 1]
        t_tan = maximize_disc(lo, hi)
        if disc_norm(t_tan) < -tangent_band2:
            continue
        if _ray_status(segment, t_tan, inv_axes2,
                       hit_tol, tangent_band2)[0] != "graze":
            continue
        if any(abs(t_tan - w.time) <= 8.0 * time_tol for w in events
               if w.kind == KIND_TANGENT):
            continue
        events.append(
            _make_witness(segment, t_tan, KIND_TANGENT, inv_axes2,
                          max(time_tol, hi - lo),
                          "grazing contact: forward double root"))

    events = _collapse_narrow_pairs(segment, events, inv_axes2, hit_tol,
                                    tangent_band2, time_tol)
    events = _merge_tangent_plateau(segment, events, inv_axes2, hit_tol,
                                    tangent_band2)

    gap_events: list[BoundaryWitness] = []
    for glo, ghi, half in _zero_direction_gaps(segment, time_tol):
        gap_events.append(
            BoundaryWitness(0.5 * (glo + ghi), KIND_GAP, None, None, math.nan, half,
                            "interpolated line-of-sight vector vanishes inside segment")
        )

    events.sort(key=lambda w: w.time)
    events = _dedupe_events(events, time_tol)
    gap_events.sort(key=lambda w: w.time)
    return events, gap_events, tangent_band2


def _dedupe_events(
    events: list[BoundaryWitness], time_tol: float
) -> list[BoundaryWitness]:
    """Merge duplicate roots reported by nested recursion.

    Only same-kind events within a few tolerances merge, so a close
    enter/exit pair around a grazing contact stays two distinct events.
    """
    merged: list[BoundaryWitness] = []
    for event in sorted(events, key=lambda w: (w.time, w.kind)):
        if merged:
            prev = merged[-1]
            if prev.kind == event.kind and abs(event.time - prev.time) <= 4.0 * time_tol:
                keep = event if event.time_uncertainty < prev.time_uncertainty else prev
                merged[-1] = keep
                continue
        merged.append(event)
    return merged


def _collapse_narrow_pairs(
    segment: AttitudeSegment,
    events: list[BoundaryWitness],
    inv_axes2: tuple[float, float, float],
    hit_tol: float,
    tangent_band2: float,
    time_tol: float,
) -> list[BoundaryWitness]:
    """Fold an unresolved enter/exit pair into one tangent point.

    A real but extremely short penetration is preserved (the midpoint still
    reports ``hit``); only pairs whose interior is a grazing double root fold.
    """
    ordered = sorted(events, key=lambda w: w.time)
    out: list[BoundaryWitness] = []
    i = 0
    while i < len(ordered):
        event = ordered[i]
        if (
            event.kind == KIND_ENTER
            and i + 1 < len(ordered)
            and ordered[i + 1].kind == KIND_EXIT
            and ordered[i + 1].time - event.time <= 4.0 * time_tol
        ):
            midpoint = 0.5 * (event.time + ordered[i + 1].time)
            state = _ray_status(segment, midpoint, inv_axes2,
                                hit_tol, tangent_band2)[0]
            if state == "graze":
                out.append(_make_witness(
                    segment, midpoint, KIND_TANGENT, inv_axes2,
                    max(time_tol, ordered[i + 1].time - event.time),
                    "unresolved grazing pair collapsed to single point"))
                i += 2
                continue
        out.append(event)
        i += 1
    return out


def _merge_tangent_plateau(
    segment: AttitudeSegment,
    events: list[BoundaryWitness],
    inv_axes2: tuple[float, float, float],
    hit_tol: float,
    tangent_band2: float,
) -> list[BoundaryWitness]:
    """Merge tangents that share one zero-band plateau.

    Numeric rounding makes an exact tangent occupy a finite time band, so two
    neighbouring grid cells can each report it.  Two tangent events are the
    same contact when no ray between them fully penetrates the ellipsoid; the
    one whose discriminant is closest to zero is kept.  Genuine distinct
    tangents separated by hit/miss runs stay apart.
    """
    ordered = sorted(events, key=lambda w: w.time)
    out: list[BoundaryWitness] = []
    for event in ordered:
        if event.kind != KIND_TANGENT:
            out.append(event)
            continue
        if out and out[-1].kind == KIND_TANGENT:
            probe = 0.5 * (out[-1].time + event.time)
            probe_state, _, probe_disc = _ray_status(
                segment, probe, inv_axes2, hit_tol, tangent_band2)
            same_plateau = probe_state == "graze" or (
                probe_state != "hit" and abs(probe_disc) <= tangent_band2)
            if same_plateau:
                prev_disc = abs(_ray_status(segment, out[-1].time, inv_axes2,
                                            hit_tol, tangent_band2)[2])
                this_disc = abs(_ray_status(segment, event.time, inv_axes2,
                                            hit_tol, tangent_band2)[2])
                if this_disc < prev_disc:
                    out[-1] = event
                continue
        out.append(event)
    return out


def _classify(
    segment: AttitudeSegment,
    time: float,
    inv_axes2: tuple[float, float, float],
    band2: float,
) -> str:
    """Classify a ray as ``hit`` (penetrating), ``graze`` or ``miss``."""
    hit_tol = 1e-12 * max(1.0, _norm(segment.pose_at(time)[0]))
    state, _, _ = _ray_status(segment, time, inv_axes2, hit_tol, band2)
    return "miss" if state == "gap" else state


def _edge_witness(
    segment: AttitudeSegment,
    time: float,
    at_start: bool,
    inv_axes2: tuple[float, float, float],
    time_tol: float,
    gap_detail: str | None,
) -> BoundaryWitness:
    if gap_detail is None:
        kind = KIND_SEGMENT_START if at_start else KIND_SEGMENT_END
        detail = "segment start pose" if at_start else "segment end pose"
    else:
        kind = KIND_GAP
        detail = gap_detail
    return _make_witness(segment, time, kind, inv_axes2, time_tol, detail)


def _build_windows(
    segment: AttitudeSegment,
    events: list[BoundaryWitness],
    gap_events: list[BoundaryWitness],
    inv_axes2: tuple[float, float, float],
    time_tol: float,
    zero_band: float,
) -> tuple[list[VisibilityWindow], list[BoundaryWitness]]:
    """Turn raw events into cuttable windows, honouring attitude gaps.

    Gaps (null interpolated rays) split the segment into independently
    evidenced spans; nothing visible on either side is joined across a gap.
    """
    band2 = zero_band
    gap_brackets = sorted(
        (g.time - g.time_uncertainty, g.time + g.time_uncertainty, g.detail)
        for g in gap_events
    )
    spans: list[tuple[float, float, str | None, str | None]] = []
    cursor = segment.t0
    for lo, hi, detail in gap_brackets:
        lo = max(lo, cursor)
        hi = min(hi, segment.t1)
        if lo > cursor:
            spans.append((cursor, lo, None, detail))
        cursor = max(cursor, hi)
    spans.append((cursor, segment.t1,
                  gap_brackets[-1][2] if gap_brackets and cursor > segment.t0 else None,
                  None))

    def near(a: float, b: float) -> bool:
        return abs(a - b) <= max(time_tol, _EPS)

    windows: list[VisibilityWindow] = []
    for span_lo, span_hi, left_gap, right_gap in spans:
        if span_hi <= span_lo:
            continue
        span_events = [w for w in events
                       if span_lo - time_tol <= w.time <= span_hi + time_tol]
        start_state = _classify(segment, span_lo, inv_axes2, band2)
        open_start: BoundaryWitness | None = None
        interior: list[BoundaryWitness] = []

        if start_state == "hit":
            open_start = _edge_witness(segment, span_lo, True, inv_axes2,
                                       time_tol, left_gap)
        elif start_state == "graze":
            first = span_events[0] if span_events else None
            if first is not None and first.kind == KIND_ENTER and near(first.time, span_lo):
                open_start = _edge_witness(segment, span_lo, True, inv_axes2,
                                           time_tol, left_gap)
            else:
                witness = _edge_witness(segment, span_lo, True, inv_axes2,
                                        time_tol, left_gap)
                windows.append(VisibilityWindow(
                    span_lo, span_lo, "point", witness, witness, (),
                    ("single-point grazing contact; no image interval",)))

        for witness in span_events:
            if near(witness.time, span_lo) or near(witness.time, span_hi):
                continue
            if witness.kind == KIND_ENTER:
                if open_start is None:
                    open_start = witness
            elif witness.kind == KIND_EXIT:
                if open_start is not None:
                    windows.append(VisibilityWindow(open_start.time, witness.time,
                                                    "interval", open_start, witness,
                                                    tuple(interior)))
                    open_start, interior = None, []
            elif witness.kind == KIND_TANGENT:
                if open_start is None:
                    windows.append(VisibilityWindow(
                        witness.time, witness.time, "point", witness, witness, (),
                        ("single-point grazing contact; no image interval",)))
                else:
                    interior.append(witness)

        end_state = _classify(segment, span_hi, inv_axes2, band2)
        if open_start is not None:
            end_witness = _edge_witness(segment, span_hi, False, inv_axes2,
                                        time_tol, right_gap)
            windows.append(VisibilityWindow(open_start.time, span_hi, "interval",
                                            open_start, end_witness, tuple(interior)))
        elif end_state == "graze":
            last = span_events[-1] if span_events else None
            already = any(near(w.start, span_hi) for w in windows)
            if not already and not (last is not None and last.kind == KIND_EXIT
                                    and near(last.time, span_hi)):
                witness = _edge_witness(segment, span_hi, False, inv_axes2,
                                        time_tol, right_gap)
                windows.append(VisibilityWindow(
                    span_hi, span_hi, "point", witness, witness, (),
                    ("single-point grazing contact; no image interval",)))

    windows.sort(key=lambda w: (w.start, w.end))
    return windows, gap_events


def visibility_windows(
    segments: Iterable[Any],
    ell: Ellipsoid | None = None,
    endpoint_tolerance: float = 1e-9,
    tangent_tolerance: float | None = None,
) -> VisibilityResult:
    """Find every time window whose ray actually reaches the ellipsoid.

    Parameters
    ----------
    segments : iterable
        ``AttitudeSegment`` objects or plain
        ``(t0, t1, position0, position1, direction0, direction1)`` tuples.
        Positions and directions are geocentric 3-vectors; positions and the
        ellipsoid share length units.  Gaps between segments are regions with
        no continuous attitude and are reported, never bridged.
    ell : Ellipsoid, optional
        Reference ellipsoid (default WGS-84).
    endpoint_tolerance : float
        Acceptable error on boundary times in the caller's time units.  It also
        sets the floor of every witness ``time_uncertainty``.
    tangent_tolerance : float, optional
        Length tolerance for declaring a grazing ray tangent; defaults to
        ``1e-10 * semimajor_axis``.

    Returns
    -------
    VisibilityResult
        Windows (interval or single point), boundary witnesses with residuals
        and uncertainties, attitude gaps and uncovered intervals.
    """
    ellipsoid = resolve_ellipsoid(ell)
    if endpoint_tolerance <= 0.0:
        raise ValueError("endpoint_tolerance must be positive")
    if tangent_tolerance is None:
        tangent_tolerance = 1e-10 * ellipsoid.semimajor_axis
    inv_axes2 = _inv_axes2(ellipsoid)

    parsed = sorted((AttitudeSegment.coerce(s) for s in segments),
                    key=lambda s: s.t0)
    if not parsed:
        raise ValueError("at least one segment is required")

    windows: list[VisibilityWindow] = []
    gaps: list[BoundaryWitness] = []
    coverage: list[tuple[float, float]] = []
    for segment in parsed:
        events, gap_events, zero_band = _scan_segment(
            segment, inv_axes2, endpoint_tolerance, tangent_tolerance)
        seg_windows, seg_gaps = _build_windows(segment, events, gap_events,
                                               inv_axes2, endpoint_tolerance,
                                               zero_band)
        windows.extend(seg_windows)
        gaps.extend(seg_gaps)
        coverage.append((segment.t0, segment.t1))

    unknown: list[tuple[float, float]] = [(g.time - g.time_uncertainty,
                                           g.time + g.time_uncertainty) for g in gaps]
    for prev, nxt in zip(parsed, parsed[1:]):
        if nxt.t0 > prev.t1:
            unknown.append((prev.t1, nxt.t0))
            gaps.append(BoundaryWitness(
                0.5 * (prev.t1 + nxt.t0), KIND_GAP, None, None, math.nan,
                0.5 * (nxt.t0 - prev.t1),
                "no continuous attitude between adjacent segments"))
    unknown.sort()

    return VisibilityResult(
        windows=tuple(windows),
        gaps=tuple(sorted(gaps, key=lambda g: g.time)),
        unknown_intervals=tuple(unknown),
        coverage=tuple(coverage),
        ellipsoid=ellipsoid,
        time_tolerance=endpoint_tolerance,
        tangent_tolerance=tangent_tolerance,
    )
