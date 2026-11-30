"""Tests for bounded multi-station line-of-sight fusion."""

from math import nan
from types import SimpleNamespace

import numpy as np
import pytest

import pymap3d as pm
from pymap3d.trilateration import (
    _check_non_unique,
    _clip_range,
    _los_geometry,
    _objective,
    _solve,
)

SPHERE_R = 6_371_000.0
SPHERE = pm.Ellipsoid(SPHERE_R, SPHERE_R, name="unit test sphere", model="sphere")


# --------------------------------------------------------------------------
# Hand-computable ECEF geometry kernel (no Earth frame involved)
# --------------------------------------------------------------------------
def test_kernel_intersection_behind_start_pins_endpoint():
    o1 = np.array([0.0, 0.0, 0.0])
    v1 = np.array([1.0, 0.0, 0.0])
    # Infinite lines meet at P = (-2, 2, 0), which is BEHIND station 1.
    intersection = np.array([-2.0, 2.0, 0.0])
    o2 = np.array([0.0, 4.0, 0.0])
    v2 = (intersection - o2) / np.linalg.norm(intersection - o2)

    lines = [
        (o1, v1, 1.0, 3.0, 1.0),
        (o2, v2, 0.0, 20.0, 1.0),
    ]

    _, projection1 = _clip_range(intersection, o1, v1, 1.0, 3.0)
    assert projection1 == pytest.approx(-2.0)

    point = _solve(lines)

    # Station 1 must be pinned on its near endpoint, never at the t=-2 point.
    range_used1, projection1 = _clip_range(point, o1, v1, 1.0, 3.0)
    assert range_used1 == pytest.approx(1.0)
    assert projection1 < 1.0

    # Independent stationary-point solution with line 1 anchored at rmin.
    anchor1 = o1 + 1.0 * v1
    projector2 = np.eye(3) - np.outer(v2, v2)
    expected = np.linalg.solve(np.eye(3) + projector2, anchor1 + projector2 @ o2)
    assert point == pytest.approx(expected, abs=1e-10)

    minimum = _objective(point, lines)
    assert minimum > 0.0
    non_unique, _ = _check_non_unique(point, lines, minimum)
    assert non_unique is False

    from pymap3d.trilateration import _residual_report

    obs = [
        SimpleNamespace(station_id=1),
        SimpleNamespace(station_id=2),
    ]
    residuals = _residual_report(point, obs, lines)
    assert residuals[0].violated_bound == "rmin"
    assert residuals[0].within_bounds is False
    assert residuals[0].bound_point == pytest.approx((1.0, 0.0, 0.0))
    assert residuals[0].range_used == pytest.approx(1.0)
    assert residuals[1].violated_bound == ""
    assert residuals[1].within_bounds is True


def test_kernel_parallel_equal_weight_lines_are_non_unique():
    o1 = np.array([0.0, 0.0, 0.0])
    o2 = np.array([0.0, 1.0, 0.0])
    direction = np.array([1.0, 0.0, 0.0])
    lines = [
        (o1, direction, 0.0, 10.0, 1.0),
        (o2, direction, 2.0, 12.0, 1.0),
    ]

    point = _solve(lines)
    minimum = _objective(point, lines)

    # Any x in the overlap [2, 10] with y = 0.5 gives the same minimum.
    assert minimum == pytest.approx(0.5)
    non_unique, null_direction = _check_non_unique(point, lines, minimum)
    assert non_unique is True
    assert null_direction is not None
    assert abs(abs(null_direction[0]) - 1.0) < 1e-9

    for x in (2.0, 6.0, 10.0):
        shifted = np.array([x, point[1], 0.0])
        assert _objective(shifted, lines) == pytest.approx(minimum)


def test_los_geometry_matches_plain_aer2ecef():
    lat0, lon0, h0 = 42.0, -82.0, 200.0
    az, el, slant = 33.0, 10.0, 1500.0
    obs = pm.StationObservation(
        az=az, el=el, rmin=0.0, rmax=3000.0, lat0=lat0, lon0=lon0, h0=h0, ell=SPHERE
    )
    origin, direction = _los_geometry(obs)

    expected_origin = np.array(pm.geodetic2ecef(lat0, lon0, h0, ell=SPHERE))
    expected_target = np.array(pm.aer2ecef(az, el, slant, lat0, lon0, h0, ell=SPHERE))
    assert origin == pytest.approx(expected_origin)
    assert origin + slant * direction == pytest.approx(expected_target, abs=1e-7)


# --------------------------------------------------------------------------
# Integration through the public API on a common spherical Earth model
# --------------------------------------------------------------------------
def _beacon_scenario(rmax_scale_b=1.1):
    beacon_lat, beacon_lon, beacon_h = 10.0, 20.0, 50_000.0
    beacon = np.array(
        pm.geodetic2ecef(beacon_lat, beacon_lon, beacon_h, ell=SPHERE)
    )

    stations = [
        ("A", 0.0, 0.0, 0.0),
        ("B", 0.0, 45.0, 0.0),
    ]
    observations = []
    aer_data = []
    for station_id, lat0, lon0, h0 in stations:
        az, el, slant = pm.ecef2aer(*beacon, lat0, lon0, h0, ell=SPHERE)
        aer_data.append((az, el, slant))
        if station_id == "B":
            rmax = slant * rmax_scale_b
        else:
            rmax = 2.0 * slant
        observations.append(
            pm.StationObservation(
                az=az,
                el=el,
                rmin=0.3 * slant,
                rmax=rmax,
                lat0=lat0,
                lon0=lon0,
                h0=h0,
                ell=SPHERE,
                station_id=station_id,
            )
        )
    return beacon, observations, aer_data


def test_integration_two_stations_recover_beacon():
    beacon, observations, _ = _beacon_scenario()
    result = pm.fuse_los_observations(observations)

    assert result.dropped == 0
    assert result.unique is True
    assert result.position is not None
    assert np.array(result.position) == pytest.approx(beacon, abs=1e-5)
    assert result.minimum_objective == pytest.approx(0.0, abs=1e-12)
    for report in result.residuals:
        assert report.residual == pytest.approx(0.0, abs=1e-6)
        assert report.within_bounds is True
        assert report.violated_bound == ""
        assert report.bound_point is None


def test_integration_tight_rmax_is_used():
    beacon, observations, aer_data = _beacon_scenario(rmax_scale_b=0.5)
    result = pm.fuse_los_observations(observations)

    assert result.unique is True
    report_b = next(r for r in result.residuals if r.station_id == "B")
    az_b, el_b, slant_b = aer_data[1]
    tight_rmax = 0.5 * slant_b

    assert report_b.violated_bound == "rmax"
    assert report_b.range_used == pytest.approx(tight_rmax)
    assert report_b.projection_range > tight_rmax
    assert report_b.residual > 0.0
    assert report_b.objective_contribution == pytest.approx(report_b.residual**2)

    # The limit line is exactly what the ordinary single-station call gives.
    limit_point = pm.aer2ecef(
        az_b, el_b, tight_rmax, observations[1].lat0, observations[1].lon0,
        observations[1].h0, ell=SPHERE,
    )
    assert report_b.bound_point == pytest.approx(limit_point, abs=1e-7)

    report_a = next(r for r in result.residuals if r.station_id == "A")
    assert report_a.within_bounds is True
    assert result.minimum_objective > 0.0


def test_missing_component_is_dropped_not_zero_azimuth():
    beacon, observations, _ = _beacon_scenario()
    broken = pm.StationObservation(
        az=nan,
        el=5.0,
        rmin=100.0,
        rmax=9000.0,
        lat0=10.0,
        lon0=-30.0,
        h0=0.0,
        ell=SPHERE,
        station_id="broken",
    )
    result = pm.fuse_los_observations([*observations, broken])

    assert result.dropped == 1
    assert len(result.residuals) == 2
    assert result.unique is True
    baseline = pm.fuse_los_observations(observations)
    assert result.position == pytest.approx(baseline.position, abs=1e-8)

    empty = pm.fuse_los_observations([broken])
    assert empty.dropped == 1
    assert empty.unique is False
    assert empty.position is None
    assert np.isnan(empty.minimum_objective)


def test_weights_pull_estimate_toward_stronger_station():
    o1 = np.array([0.0, 0.0, 0.0])
    o2 = np.array([0.0, 10.0, 0.0])
    direction = np.array([1.0, 0.0, 0.0])
    weak = [(o1, direction, 0.0, 100.0, 1.0), (o2, direction, 0.0, 100.0, 1.0)]
    strong = [(o1, direction, 0.0, 100.0, 1.0), (o2, direction, 0.0, 100.0, 100.0)]

    weak_point = _solve(weak)
    strong_point = _solve(strong)
    assert weak_point[1] == pytest.approx(5.0)
    assert strong_point[1] == pytest.approx(1000.0 / 101.0)
    assert strong_point[1] > weak_point[1]


def test_radian_inputs_match_degree_inputs():
    beacon, observations, _ = _beacon_scenario()
    rad_observations = [
        pm.StationObservation(
            az=np.radians(o.az),
            el=np.radians(o.el),
            rmin=o.rmin,
            rmax=o.rmax,
            lat0=np.radians(o.lat0),
            lon0=np.radians(o.lon0),
            h0=o.h0,
            ell=o.ell,
            station_id=o.station_id,
            deg=False,
        )
        for o in observations
    ]
    rad_result = pm.fuse_los_observations(rad_observations)
    deg_result = pm.fuse_los_observations(observations)
    assert rad_result.position == pytest.approx(deg_result.position, abs=1e-6)


def test_public_api_reports_non_unique_continuum_and_minimum():
    # Two overlapping rays from the same origin: every point in the overlap
    # is an exact (zero-objective) minimizer, so no unique coordinate exists.
    common = dict(lat0=0.0, lon0=0.0, h0=0.0, ell=SPHERE, az=0.0, el=0.0)
    near = pm.StationObservation(rmin=0.0, rmax=1000.0, station_id="near", **common)
    far = pm.StationObservation(rmin=500.0, rmax=1500.0, station_id="far", **common)

    result = pm.fuse_los_observations([near, far])

    assert result.unique is False
    assert result.position is None
    assert result.x is None and result.y is None and result.z is None
    assert result.minimum_objective == pytest.approx(0.0, abs=1e-12)
    assert result.non_unique_direction is not None

    _, direction = _los_geometry(near)
    assert result.non_unique_direction == pytest.approx(tuple(direction), abs=1e-9)
    for report in result.residuals:
        assert report.residual == pytest.approx(0.0, abs=1e-6)
        assert report.within_bounds is True


def test_single_station_line_is_never_a_unique_fix():
    obs = pm.StationObservation(
        az=30.0, el=5.0, rmin=100.0, rmax=9000.0,
        lat0=12.0, lon0=34.0, h0=0.0, ell=SPHERE, station_id="solo",
    )
    result = pm.fuse_los_observations([obs])

    assert result.unique is False
    assert result.position is None
    assert result.minimum_objective == pytest.approx(0.0, abs=1e-12)
    assert result.non_unique_direction is not None
    assert len(result.residuals) == 1


def test_zero_weight_line_does_not_constrain_continuum():
    o1 = np.array([0.0, 0.0, 0.0])
    o2 = np.array([0.0, 5.0, 0.0])
    direction = np.array([1.0, 0.0, 0.0])
    lines = [
        (o1, direction, 0.0, 50.0, 1.0),
        (o2, direction, 0.0, 50.0, 0.0),
    ]
    point = _solve(lines)
    minimum = _objective(point, lines)
    non_unique, null_direction = _check_non_unique(point, lines, minimum)
    assert non_unique is True
    assert null_direction == pytest.approx((1.0, 0.0, 0.0), abs=1e-9)
    assert point[1] == pytest.approx(0.0)


def test_invalid_weight_and_bounds_are_rejected():
    common = dict(az=1.0, el=1.0, lat0=0.0, lon0=0.0, h0=0.0, ell=SPHERE)
    with pytest.raises(ValueError):
        pm.StationObservation(rmin=10.0, rmax=5.0, **common)
    with pytest.raises(ValueError):
        pm.StationObservation(rmin=-1.0, rmax=5.0, **common)
    with pytest.raises(ValueError):
        pm.StationObservation(rmin=0.0, rmax=5.0, weight=float("nan"), **common)
    with pytest.raises(ValueError):
        pm.StationObservation(rmin=0.0, rmax=5.0, weight=-2.0, **common)
