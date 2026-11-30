"""Multi-station bounded line-of-sight fusion in ECEF.

Several ranging stations observe the same beacon in the same sampling
period.  Each observation is a local azimuth/elevation line of sight with
a permitted slant-range interval ``[rmin, rmax]`` and a quality weight.

The estimated position minimizes the weighted sum of squared distances to
all bounded lines of sight.  The distance to one line is zero while the
position projects inside the permitted range segment and grows beyond
either endpoint.  When the data leave a whole continuum of minimizers
(e.g. parallel equal-weight lines with overlapping projections) the
non-uniqueness is reported together with the minimum objective value
instead of pretending that one exact coordinate exists.

A missing positioning component (NaN) never means "azimuth zero": the
whole observation is dropped and the caller is told how many were dropped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isnan

import numpy as np

from .aer import aer2enu
from .ecef import geodetic2ecef
from .ellipsoid import Ellipsoid, resolve_ellipsoid
from .enu import enu2ecefv

__all__ = ["StationObservation", "FusionResult", "StationResidual", "fuse_los_observations"]

_BOUND_TOL = 1e-9
_CONV_TOL = 1e-11
_MAX_ITER = 500


@dataclass
class StationObservation:
    """One bounded line of sight, measured in the station local frame.

    Parameters
    ----------
    az, el : float
        azimuth and elevation of the line of sight in the local ENU frame
        (degrees when ``deg=True``).
    rmin, rmax : float
        permitted slant-range bounds in meters, ``0 <= rmin <= rmax``.
    lat0, lon0, h0 : float
        station geodetic position (origin of the local frame).
    weight : float, optional
        non-negative quality weight multiplying the squared residual.
    ell : Ellipsoid, optional
        reference ellipsoid for the station frame.
    station_id : hashable, optional
        label echoed back in the per-station report.
    deg : bool, optional
        degrees input/output (False: radians in/out).
    """

    az: float
    el: float
    rmin: float
    rmax: float
    lat0: float
    lon0: float
    h0: float
    weight: float = 1.0
    ell: Ellipsoid | None = None
    station_id: object = None
    deg: bool = True

    def __post_init__(self) -> None:
        if isnan(self.weight) or self.weight < 0:
            raise ValueError("observation weight must be a non-negative finite number")
        if self.rmin < 0 or self.rmax < self.rmin:
            raise ValueError("require 0 <= rmin <= rmax")


@dataclass
class StationResidual:
    """Per-station report for the returned estimate.

    Attributes
    ----------
    station_id : hashable or None
        label of the originating observation.
    range_used : float
        slant range of the point on the original permitted interval
        ``[rmin, rmax]`` nearest to the estimate.
    residual : float
        Euclidean distance (meters) from the estimate to the bounded line
        of sight; zero when the estimate projects inside the interval.
    within_bounds : bool
        True when the unbounded line projection falls inside ``[rmin, rmax]``.
    violated_bound : str
        ``"rmin"`` when the estimate lies before the near endpoint,
        ``"rmax"`` when beyond the far endpoint, ``""`` when inside.
    bound_point : tuple[float, float, float] or None
        ECEF coordinates of the violated segment endpoint (the limit line);
        None when no bound is violated.
    projection_range : float
        slant range of the unbounded line projection, possibly negative or
        beyond ``rmax``.
    weight : float
        quality weight used in the objective.
    objective_contribution : float
        ``weight * residual**2``.
    """

    station_id: object
    range_used: float
    residual: float
    within_bounds: bool
    violated_bound: str
    bound_point: tuple[float, float, float] | None
    projection_range: float
    weight: float
    objective_contribution: float


@dataclass
class FusionResult:
    """Outcome of :func:`fuse_los_observations`.

    Attributes
    ----------
    x, y, z : float or None
        ECEF estimate.  All three are None when the minimizer is not unique
        or no usable observation was supplied.
    unique : bool
        False when the data leave more than one minimizing position.
    minimum_objective : float
        minimum value of the weighted squared-distance objective.
    residuals : list[StationResidual]
        one report per usable observation, in input order.
    dropped : int
        number of observations dropped because a positioning component was
        missing (NaN).  Missing data are never treated as azimuth zero.
    non_unique_direction : tuple[float, float, float] or None
        unit ECEF vector along the continuum of minimizers when
        ``unique`` is False.
    """

    x: float | None
    y: float | None
    z: float | None
    unique: bool
    minimum_objective: float
    residuals: list[StationResidual] = field(default_factory=list)
    dropped: int = 0
    non_unique_direction: tuple[float, float, float] | None = None

    @property
    def position(self) -> tuple[float, float, float] | None:
        """ECEF estimate, or None when not uniquely determined."""
        if self.x is None:
            return None
        return self.x, self.y, self.z


def _los_geometry(obs: StationObservation) -> tuple[np.ndarray, np.ndarray]:
    """Return the ECEF origin and unit direction of one line of sight."""

    ell = resolve_ellipsoid(obs.ell)
    x0, y0, z0 = geodetic2ecef(obs.lat0, obs.lon0, obs.h0, ell, deg=obs.deg)
    e, n, u = aer2enu(obs.az, obs.el, 1.0, deg=obs.deg)
    vx, vy, vz = enu2ecefv(e, n, u, obs.lat0, obs.lon0, deg=obs.deg)
    origin = np.array([x0, y0, z0], dtype=float)
    direction = np.array([vx, vy, vz], dtype=float)
    direction /= np.linalg.norm(direction)
    return origin, direction


def _clip_range(point: np.ndarray, origin: np.ndarray, direction: np.ndarray,
                rmin: float, rmax: float) -> tuple[float, float]:
    """Nearest in-interval range and the unbounded projection range."""

    projection = float(np.dot(point - origin, direction))
    return min(max(projection, rmin), rmax), projection


def _objective(
    point: np.ndarray, lines: list[tuple[np.ndarray, np.ndarray, float, float, float]]
) -> float:
    total = 0.0
    for origin, direction, rmin, rmax, weight in lines:
        range_used, _ = _clip_range(point, origin, direction, rmin, rmax)
        closest = origin + range_used * direction
        total += weight * float(np.dot(point - closest, point - closest))
    return total


def _block_coordinate_descent(
    lines: list[tuple[np.ndarray, np.ndarray, float, float, float]]
) -> np.ndarray:
    """Warm-start the active-set solve with block coordinate descent.

    With auxiliary range variables ``t_i in [rmin_i, rmax_i]`` the problem
    is the convex quadratic program

        minimize  sum_i w_i * || (x - o_i) - t_i v_i ||^2

    Alternating exact minimization over ``x`` (weighted mean of the segment
    anchor points) and over each ``t_i`` (clipped line projection) drives
    the iterates into the correct active region quickly.
    """

    total_weight = sum(weight for _o, _d, _lo, _hi, weight in lines)
    if total_weight <= 0.0:
        anchors = [origin + 0.5 * (rmin + rmax) * direction
                   for origin, direction, rmin, rmax, weight in lines]
        return np.mean(np.asarray(anchors), axis=0)

    point = sum(
        weight * (origin + 0.5 * (rmin + rmax) * direction)
        for origin, direction, rmin, rmax, weight in lines
    ) / total_weight

    scale = max(1.0, float(np.linalg.norm(point)))
    for _ in range(_MAX_ITER):
        moved = False
        accumulated = np.zeros(3)
        for origin, direction, rmin, rmax, weight in lines:
            range_used, _ = _clip_range(point, origin, direction, rmin, rmax)
            accumulated += weight * (origin + range_used * direction)
        updated = accumulated / total_weight
        moved = float(np.linalg.norm(updated - point)) > _CONV_TOL * scale
        point = updated
        if not moved:
            break

    return point


def _active_set_solve(
    lines: list[tuple[np.ndarray, np.ndarray, float, float, float]], start: np.ndarray
) -> np.ndarray:
    """Exact stationary point for the active set implied by ``start``.

    Lines whose projection falls outside the range interval contribute a
    fixed endpoint anchor; all other lines contribute their distance-to-line
    normal equations.  KKT violations trigger an active-set change and the
    3x3 linear system is re-solved until the set is stable.
    """

    point = start.copy()
    active: dict[int, str] = {}
    for _ in range(2 * len(lines) + 5):
        matrix = np.zeros((3, 3))
        rhs = np.zeros(3)
        for idx, (origin, direction, rmin, rmax, weight) in enumerate(lines):
            if idx in active:
                anchor_range = rmin if active[idx] == "rmin" else rmax
                matrix += weight * np.eye(3)
                rhs += weight * (origin + anchor_range * direction)
            else:
                projector = np.eye(3) - np.outer(direction, direction)
                matrix += weight * projector
                rhs += weight * (projector @ origin)

        eigvals, eigvecs = np.linalg.eigh(matrix)
        rank_mask = eigvals > _BOUND_TOL * max(float(eigvals[-1]), 1.0)
        particular = np.zeros(3)
        if np.any(rank_mask):
            particular = (
                eigvecs[:, rank_mask]
                @ ((eigvecs[:, rank_mask].T @ rhs) / eigvals[rank_mask])
            )
        null_basis = eigvecs[:, ~rank_mask]
        # Keep the warm-start component along the unconstrained null space.
        candidate = particular + null_basis @ (null_basis.T @ point)

        changed = False
        for idx, (origin, direction, rmin, rmax, weight) in enumerate(lines):
            projection = float(np.dot(candidate - origin, direction))
            if projection < rmin - _BOUND_TOL:
                if active.get(idx) != "rmin":
                    active[idx] = "rmin"
                    changed = True
            elif projection > rmax + _BOUND_TOL:
                if active.get(idx) != "rmax":
                    active[idx] = "rmax"
                    changed = True
            elif idx in active:
                del active[idx]
                changed = True
        point = candidate
        if not changed:
            break

    return point


def _solve(
    lines: list[tuple[np.ndarray, np.ndarray, float, float, float]]
) -> np.ndarray:
    warm_start = _block_coordinate_descent(lines)
    return _active_set_solve(lines, warm_start)


def _null_directions(matrix: np.ndarray) -> np.ndarray:
    """Unit vectors spanning the numerical null space of a 3x3 matrix."""

    singular_values, vectors = np.linalg.eigh(matrix)
    threshold = _BOUND_TOL * max(float(singular_values[-1]), 1.0)
    return vectors[:, singular_values <= threshold].T


def _check_non_unique(
    point: np.ndarray,
    lines: list[tuple[np.ndarray, np.ndarray, float, float, float]],
    minimum: float,
) -> tuple[bool, tuple[float, float, float] | None]:
    """Detect a continuum of minimizers via a null-space perturbation test.

    A minimizer is non-unique when a nonzero direction exists along which
    every inactive line keeps projecting inside its range interval while
    the weighted objective remains flat.  The perturbation step is derived
    from the available interval slack, so short segments are handled.
    """

    hessian = np.zeros((3, 3))
    for origin, direction, rmin, rmax, weight in lines:
        if weight <= 0.0:
            continue
        _, projection = _clip_range(point, origin, direction, rmin, rmax)
        if rmin + _BOUND_TOL < projection < rmax - _BOUND_TOL:
            # Inactive line: distance-to-line quadratic.
            hessian += weight * (np.eye(3) - np.outer(direction, direction))
        else:
            # Pinned endpoint: fixed anchor, full-rank squared-distance term.
            hessian += weight * np.eye(3)

    if not np.any(hessian):
        # Every observation has zero weight: the whole space is a minimizer.
        return True, None

    scale = max(1.0, minimum)
    for null_direction in _null_directions(hessian):
        t_lo, t_hi = -np.inf, np.inf
        for origin, line_direction, rmin, rmax, weight in lines:
            if weight <= 0.0:
                continue
            span = float(np.dot(line_direction, null_direction))
            if abs(span) <= _BOUND_TOL:
                continue
            projection = float(np.dot(point - origin, line_direction))
            bound_a = (rmin - projection) / span
            bound_b = (rmax - projection) / span
            t_lo = max(t_lo, min(bound_a, bound_b))
            t_hi = min(t_hi, max(bound_a, bound_b))
        # Non-unique when any nonzero feasible step leaves the objective flat;
        # the continuum may extend on one side only (representative at an end).
        flat_forward = (
            t_hi > _BOUND_TOL
            and abs(_objective(point + (0.5 * t_hi) * null_direction, lines) - minimum)
            <= 1e-8 * scale
        )
        flat_backward = (
            t_lo < -_BOUND_TOL
            and abs(_objective(point + (0.5 * t_lo) * null_direction, lines) - minimum)
            <= 1e-8 * scale
        )
        if flat_forward or flat_backward:
            return True, tuple(float(v) for v in null_direction)
    return False, None


def _residual_report(
    point: np.ndarray,
    observations: list[StationObservation],
    lines: list[tuple[np.ndarray, np.ndarray, float, float, float]],
) -> list[StationResidual]:
    reports = []
    for obs, (origin, direction, rmin, rmax, weight) in zip(observations, lines):
        range_used, projection = _clip_range(point, origin, direction, rmin, rmax)
        closest = origin + range_used * direction
        residual = float(np.linalg.norm(point - closest))
        if projection < rmin - _BOUND_TOL:
            violated = "rmin"
            bound = origin + rmin * direction
            bound_point = (float(bound[0]), float(bound[1]), float(bound[2]))
        elif projection > rmax + _BOUND_TOL:
            violated = "rmax"
            bound = origin + rmax * direction
            bound_point = (float(bound[0]), float(bound[1]), float(bound[2]))
        else:
            violated = ""
            bound_point = None
        reports.append(
            StationResidual(
                station_id=obs.station_id,
                range_used=range_used,
                residual=residual,
                within_bounds=not violated,
                violated_bound=violated,
                bound_point=bound_point,
                projection_range=projection,
                weight=weight,
                objective_contribution=weight * residual * residual,
            )
        )
    return reports


def fuse_los_observations(observations: list[StationObservation]) -> FusionResult:
    """Fuse same-sample bounded lines of sight into one ECEF position.

    Parameters
    ----------
    observations : list[StationObservation]
        one bounded, weighted line of sight per station.  Observations
        carrying any NaN positioning component are dropped, not interpreted
        as zero azimuth.

    Returns
    -------
    FusionResult
        estimate (when unique), minimum objective value, per-station
        nearest in-interval ranges, residuals and violated endpoint lines,
        and an explicit non-uniqueness flag with the minimum objective.
    """

    usable: list[StationObservation] = []
    dropped = 0
    for obs in observations:
        components = (obs.az, obs.el, obs.rmin, obs.rmax, obs.lat0, obs.lon0, obs.h0)
        if any(isnan(float(v)) for v in components):
            dropped += 1
            continue
        usable.append(obs)

    if not usable:
        return FusionResult(
            x=None,
            y=None,
            z=None,
            unique=False,
            minimum_objective=float("nan"),
            residuals=[],
            dropped=dropped,
        )

    lines = [
        (*_los_geometry(obs), obs.rmin, obs.rmax, obs.weight) for obs in usable
    ]

    point = _solve(lines)
    minimum = _objective(point, lines)
    non_unique, null_direction = _check_non_unique(point, lines, minimum)
    reports = _residual_report(point, usable, lines)

    if non_unique:
        return FusionResult(
            x=None,
            y=None,
            z=None,
            unique=False,
            minimum_objective=minimum,
            residuals=reports,
            dropped=dropped,
            non_unique_direction=null_direction,
        )

    return FusionResult(
        x=float(point[0]),
        y=float(point[1]),
        z=float(point[2]),
        unique=True,
        minimum_objective=minimum,
        residuals=reports,
        dropped=dropped,
    )
