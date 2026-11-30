"""Tests for time-window line-of-sight visibility (pymap3d.visibility)."""

import math

import pytest
from pytest import approx

from pymap3d import Ellipsoid
from pymap3d.visibility import (
    AttitudeSegment,
    KIND_ENTER,
    KIND_EXIT,
    KIND_GAP,
    KIND_TANGENT,
    line_ellipsoid_intersection,
    point_visibility,
    visibility_windows,
)

UNIT_SPHERE = Ellipsoid(1.0, 1.0, model="unit", name="unit sphere")
OBLATE = Ellipsoid(2.0, 1.0, model="oblate", name="oblate test body")

ROOT3 = math.sqrt(3.0)
T_ENTER = (1.0 - 1.0 / ROOT3) / 2.0
T_EXIT = (1.0 + 1.0 / ROOT3) / 2.0


def test_mid_segment_entry_and_exit_sphere():
    """Ends miss the unit sphere, middle ray crosses it: exact analytic times."""
    segment = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, -1.0, 0.0), (-1.0, 1.0, 0.0),
    )
    result = visibility_windows([segment], UNIT_SPHERE, endpoint_tolerance=1e-11)

    assert len(result.windows) == 1
    window = result.windows[0]
    assert window.kind == "interval"
    assert window.start == approx(T_ENTER, abs=1e-10)
    assert window.end == approx(T_EXIT, abs=1e-10)
    assert window.duration == approx(1.0 / ROOT3, abs=1e-10)

    assert window.start_witness.kind == KIND_ENTER
    assert window.end_witness.kind == KIND_EXIT
    for witness in (window.start_witness, window.end_witness):
        assert witness.point is not None
        radius = math.sqrt(sum(c**2 for c in witness.point))
        assert radius == approx(1.0, abs=1e-9)
        assert witness.residual < 1e-9
        assert witness.slant_range is not None and witness.slant_range > 0.0
        assert witness.time_uncertainty <= 1e-9

    # Both segment ends genuinely miss: no window reaches them.
    assert window.start > 0.0 and window.end < 1.0


def test_grazing_contact_is_single_point_not_window():
    """Rays tangent at mid time: report one point, never an image interval."""
    segment = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, 1.0 / ROOT3, -1.0), (-1.0, 1.0 / ROOT3, 1.0),
    )
    result = visibility_windows([segment], UNIT_SPHERE, endpoint_tolerance=1e-11)

    assert len(result.windows) == 1
    window = result.windows[0]
    assert window.is_point
    assert window.start == approx(0.5, abs=1e-8)
    assert window.end == window.start
    assert window.duration == 0.0
    assert window.start_witness.kind == KIND_TANGENT
    # Analytic contact point at t = 0.5.
    assert window.start_witness.point == approx((0.5, ROOT3 / 2.0, 0.0), abs=1e-8)
    assert window.start_witness.residual < 1e-8


def test_opposite_directions_create_evidence_gap():
    """Direction passes through zero mid-segment: gap reported, sides not joined."""
    segment = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, 0.0, 0.0), (1.0, 0.0, 0.0),
    )
    result = visibility_windows([segment], UNIT_SPHERE, endpoint_tolerance=1e-10)

    assert len(result.gaps) == 1
    gap = result.gaps[0]
    assert gap.kind == KIND_GAP
    assert gap.time == approx(0.5, abs=1e-8)
    assert gap.point is None
    assert any(lo <= 0.5 <= hi for lo, hi in result.unknown_intervals)

    # Only the side pointing at the sphere is visible.
    interval_windows = [w for w in result.windows if not w.is_point]
    assert len(interval_windows) == 1
    window = interval_windows[0]
    assert window.start == approx(0.0, abs=1e-8)
    assert window.end < 0.5
    assert all(w.end <= 0.5 + 1e-9 for w in result.windows)


def test_discontinuous_timeline_is_not_bridged():
    """Two visible segments separated by an attitude void stay separate."""
    first = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, 0.0, 0.0), (-1.0, 0.0, 0.0),
    )
    second = AttitudeSegment(
        2.0, 3.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, 0.0, 0.0), (-1.0, 0.0, 0.0),
    )
    result = visibility_windows([first, second], UNIT_SPHERE)

    assert len(result.windows) == 2
    assert [w.start for w in result.windows] == [0.0, 2.0]
    assert (1.0, 2.0) in result.unknown_intervals
    gap = next(g for g in result.gaps if g.kind == KIND_GAP)
    assert gap.time == approx(1.5)
    assert "no continuous attitude" in gap.detail


def test_nearest_forward_root_wins():
    """Two forward roots: entry point wins; backward roots never count."""
    # Observer outside, ray through the sphere: roots s = 2 and s = 4.
    hit = line_ellipsoid_intersection((3.0, 0.0, 0.0), (-1.0, 0.0, 0.0), UNIT_SPHERE)
    assert hit.hits
    assert hit.roots == approx((2.0, 4.0))
    assert hit.slant_range == approx(2.0)
    assert hit.point == approx((1.0, 0.0, 0.0))

    # Observer at the centre: the backward root must be ignored, exit kept.
    inside = line_ellipsoid_intersection((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), UNIT_SPHERE)
    assert inside.hits
    assert inside.roots == approx((-1.0, 1.0))
    assert inside.slant_range == approx(1.0)
    assert inside.point == approx((1.0, 0.0, 0.0))

    # Outside observer looking away: both roots are backward -> no acquisition.
    outward = line_ellipsoid_intersection((3.0, 0.0, 0.0), (1.0, 0.0, 0.0), UNIT_SPHERE)
    assert not outward.hits
    assert outward.point is None
    assert all(s < 0.0 for s in outward.roots)

    assert point_visibility((3.0, 0.0, 0.0), (-1.0, 0.0, 0.0), UNIT_SPHERE) == approx(
        (1.0, 0.0, 0.0)
    )
    assert point_visibility((3.0, 0.0, 0.0), (1.0, 0.0, 0.0), UNIT_SPHERE) is None


def test_direction_length_is_irrelevant():
    base = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, -1.0, 0.0), (-1.0, 1.0, 0.0),
    )
    scaled = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-7.3, -7.3, 0.0), (-7.3, 7.3, 0.0),
    )
    expected = visibility_windows([base], UNIT_SPHERE, endpoint_tolerance=1e-11)
    actual = visibility_windows([scaled], UNIT_SPHERE, endpoint_tolerance=1e-11)
    assert len(actual.windows) == len(expected.windows) == 1
    assert actual.windows[0].start == approx(expected.windows[0].start, abs=1e-10)
    assert actual.windows[0].end == approx(expected.windows[0].end, abs=1e-10)


def test_moving_observer_on_oblate_ellipsoid():
    segment = AttitudeSegment(
        0.0, 1.0,
        (3.0, 0.0, 0.5), (3.0, 0.0, -0.5),
        (-1.0, 0.0, 0.0), (-1.0, 0.0, 0.0),
    )
    result = visibility_windows([segment], OBLATE, endpoint_tolerance=1e-10)
    assert len(result.windows) == 1
    window = result.windows[0]
    assert window.kind == "interval"
    for witness in (window.start_witness, window.end_witness):
        x, y, z = witness.point
        surface = x**2 / 4.0 + y**2 / 4.0 + z**2
        assert surface == approx(1.0, abs=1e-8)
        assert witness.slant_range > 0.0


def test_sample_time_mask_matches_original_frames():
    segment = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, -1.0, 0.0), (-1.0, 1.0, 0.0),
    )
    result = visibility_windows([segment], UNIT_SPHERE, endpoint_tolerance=1e-11)
    times = [i / 10.0 for i in range(11)]
    mask = result.visible_mask(times)
    expected = [T_ENTER <= t <= T_EXIT for t in times]
    assert list(mask) == expected
    assert list(result.windows[0].sample_mask(times)) == expected


def test_tolerance_sets_uncertainty_floor():
    segment = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, -1.0, 0.0), (-1.0, 1.0, 0.0),
    )
    result = visibility_windows([segment], UNIT_SPHERE, endpoint_tolerance=1e-7)
    assert result.time_tolerance == 1e-7
    window = result.windows[0]
    assert window.start_witness.time_uncertainty >= 1e-7
    assert window.start == approx(T_ENTER, abs=1e-6)
    assert window.end == approx(T_EXIT, abs=1e-6)


def test_plain_tuple_segments_and_validation():
    result = visibility_windows(
        [(0.0, 1.0, (2, 0, 0), (2, 0, 0), (-1, 0, 0), (-1, 0, 0))],
        UNIT_SPHERE,
    )
    assert len(result.windows) == 1

    with pytest.raises(ValueError):
        visibility_windows([], UNIT_SPHERE)
    with pytest.raises(ValueError):
        AttitudeSegment(1.0, 1.0, (0, 0, 0), (0, 0, 0), (1, 0, 0), (1, 0, 0))
    with pytest.raises(ValueError):
        line_ellipsoid_intersection((1.0, 0.0, 0.0), (0.0, 0.0, 0.0), UNIT_SPHERE)
    with pytest.raises(ValueError):
        visibility_windows(
            [(0.0, 1.0, (2, 0, 0), (2, 0, 0), (-1, 0, 0), (-1, 0, 0))],
            UNIT_SPHERE,
            endpoint_tolerance=0.0,
        )


def test_fully_visible_segment_uses_end_poses_as_witnesses():
    segment = AttitudeSegment(
        0.0, 1.0,
        (2.0, 0.0, 0.0), (2.0, 0.0, 0.0),
        (-1.0, 0.0, 0.0), (-1.0, 0.0, 0.0),
    )
    result = visibility_windows([segment], UNIT_SPHERE)
    assert len(result.windows) == 1
    window = result.windows[0]
    assert (window.start, window.end) == (0.0, 1.0)
    assert window.start_witness.kind == "segment_start"
    assert window.end_witness.kind == "segment_end"
    assert result.gaps == ()


def test_two_separate_windows_in_one_segment():
    """A weaving ray leaves the body and re-enters: two distinct windows.

    Both end observers sit outside the unit sphere; the linearly interpolated
    ray is visible near each end and misses in the middle.
    """
    segment = AttitudeSegment(
        0.0, 1.0,
        (-0.387243, 1.720089, -0.362403), (-0.067242, 1.282034, -1.261692),
        (0.324916, -1.718883, -0.670455), (-0.119874, -0.375519, 0.140547),
    )
    result = visibility_windows([segment], UNIT_SPHERE, endpoint_tolerance=1e-9)
    intervals = [w for w in result.windows if not w.is_point]
    assert len(intervals) == 2
    first, second = intervals
    assert first.start == 0.0 and second.end == 1.0
    assert first.end < second.start
    assert first.start_witness.kind == "segment_start"
    assert first.end_witness.kind == KIND_EXIT
    assert second.start_witness.kind == KIND_ENTER
    assert second.end_witness.kind == "segment_end"
    # Nothing is claimed across the middle gap.
    midpoint = 0.5 * (first.end + second.start)
    assert not any(w.contains(midpoint, 1e-6) for w in result.windows)


def test_brute_force_agreement_random_segments():
    rng = pytest.importorskip("numpy").random.default_rng(43832)
    for _ in range(60):
        p0 = rng.normal(scale=3.0, size=3) + (3.0, 0.0, 0.0)
        p1 = p0 + rng.normal(scale=0.5, size=3)
        d0 = rng.normal(size=3)
        d1 = rng.normal(size=3)
        segment = AttitudeSegment(0.0, 1.0, tuple(p0), tuple(p1),
                                  tuple(d0), tuple(d1))
        result = visibility_windows([segment], UNIT_SPHERE, endpoint_tolerance=1e-9)
        boundary_times = [
            t for w in result.windows
            for t in (w.start, w.end)
        ]
        probe_times = [i / 500.0 for i in range(501)]
        for time in probe_times:
            brute = line_ellipsoid_intersection(*segment.pose_at(time),
                                                UNIT_SPHERE).hits
            reported = any(w.contains(time, w.start_witness.time_uncertainty)
                           for w in result.windows)
            if any(abs(time - b) <= 4.0 * 1e-9 for b in boundary_times):
                continue
            assert reported == brute, (time, brute, reported)


def test_wgs84_realistic_ecef_scale():
    ell = Ellipsoid.from_name("wgs84")
    # Observer ~400 km above the equator, nadir-pointing, drifting slightly.
    radius = ell.semimajor_axis + 4.0e5
    segment = AttitudeSegment(
        0.0, 10.0,
        (radius, 0.0, 0.0), (radius, 0.0, 2.0e4),
        (-1.0, 0.0, 0.0), (-1.0, 0.0, -0.05),
    )
    result = visibility_windows([segment], ell, endpoint_tolerance=1e-6)
    assert len(result.windows) == 1
    window = result.windows[0]
    assert window.kind == "interval"
    for witness in (window.start_witness, window.end_witness):
        x, y, z = witness.point
        surface = (x * x + y * y) / ell.semimajor_axis**2 + z * z / ell.semiminor_axis**2
        assert surface == approx(1.0, abs=1e-6)
        assert witness.slant_range > 0.0
    assert result.ellipsoid.model == "wgs84"
