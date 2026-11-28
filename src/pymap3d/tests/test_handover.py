from math import pi

import pymap3d as pm
from pytest import approx


def _same_base_profiles(post_yaw=(0.0, 1.5, 0.25), angle_unit="rad"):
    vehicle_pose = pm.PoseProfile(
        base=(0.0, 0.0, 0.0),
        angle_unit="rad",
        segments=[
            {
                "local_start": -2.0,
                "local_end": 0.0,
                "origin": (0.0, 0.0, 0.0),
                "yaw": [0.0, 1.0],
                "pitch": 0.0,
                "roll": 0.0,
                "id": "vehicle_pose_before",
            },
            {
                "local_start": 0.0,
                "local_end": 2.0,
                "origin": (0.0, 0.0, 0.0),
                "yaw": [0.0, 4.0, 1.0],
                "pitch": 0.0,
                "roll": 0.0,
                "id": "vehicle_pose_after",
            },
        ],
    )

    vehicle_clock = pm.ClockProfile(
        segments=[
            {
                "local_start": -2.0,
                "local_end": 0.0,
                "master_start": -1.0,
                "rate": 0.5,
                "id": "vehicle_clock_before",
            },
            {
                "local_start": 0.0,
                "local_end": 2.0,
                "master_start": 0.0,
                "rate": 1.0,
                "id": "vehicle_clock_after",
            },
        ]
    )

    probe = pm.ProbeProfile(
        segments=[
            {
                "local_start": -2.0,
                "local_end": 0.0,
                "body": ([4.0, 0.5], 0.0, 0.0),
                "id": "probe_before",
            },
            {
                "local_start": 0.0,
                "local_end": 2.0,
                "body": ([4.0, 1.0], 0.0, 0.0),
                "id": "probe_after",
            },
        ]
    )

    station_pose = pm.PoseProfile(
        base=(0.0, 0.0, 0.0),
        angle_unit=angle_unit,
        segments=[
            {
                "local_start": -1.0,
                "local_end": 0.0,
                "origin": (0.0, 0.0, 0.0),
                "yaw": [0.0, 1.0],
                "pitch": 0.0,
                "roll": 0.0,
                "id": "station_pose_before",
            },
            {
                "local_start": 0.0,
                "local_end": 4.0,
                "origin": (0.0, 0.0, 0.0),
                "yaw": list(post_yaw),
                "pitch": 0.0,
                "roll": 0.0,
                "id": "station_pose_after",
            },
        ],
    )

    station_clock = pm.ClockProfile(
        segments=[
            {
                "local_start": -1.0,
                "local_end": 0.0,
                "master_start": -1.0,
                "rate": 1.0,
                "id": "station_clock_before",
            },
            {
                "local_start": 0.0,
                "local_end": 4.0,
                "master_start": 0.0,
                "rate": 0.5,
                "id": "station_clock_after",
            },
        ]
    )

    return pm.HandoverBatch(
        vehicle_pose=vehicle_pose,
        vehicle_clock=vehicle_clock,
        probe=probe,
        station_pose=station_pose,
        station_clock=station_clock,
    )


def test_handover_t0_station_body_accepts_all_orders():
    batch = _same_base_profiles()

    sample = batch.body(0.0)

    assert sample.boundary
    assert sample.consistent == (True, True, True)
    assert sample.accepted == (True, True, True)
    assert sample.position == approx((4.0, 0.0, 0.0), abs=1e-12)
    assert sample.velocity == approx((1.0, 4.0, 0.0), abs=1e-12)
    assert sample.acceleration == approx((-4.0, 2.0, 0.0), abs=1e-12)


def test_handover_t0_ecef_accepts_position_only():
    batch = _same_base_profiles()

    sample = batch.ecef(0.0)
    expected_position = pm.ned2ecef(4.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    assert sample.position == approx(expected_position)
    assert sample.velocity is None
    assert sample.acceleration is None
    assert sample.consistent == (True, False, False)

    assert sample.left_velocity is not None
    assert sample.right_velocity is not None

    left_ned_velocity = tuple(pm.ecef2nedv(*sample.left_velocity, 0.0, 0.0))
    right_ned_velocity = tuple(pm.ecef2nedv(*sample.right_velocity, 0.0, 0.0))

    assert left_ned_velocity == approx((1.0, 8.0, 0.0), abs=1e-12)
    assert right_ned_velocity == approx((1.0, 16.0, 0.0), abs=1e-12)


def test_handover_t0_common_ned_velocities_and_segment_ids():
    batch = _same_base_profiles()

    sample = batch.ned(0.0)

    assert sample.position == approx((4.0, 0.0, 0.0), abs=1e-12)
    assert sample.velocity is None
    assert sample.left_velocity == approx((1.0, 8.0, 0.0), abs=1e-12)
    assert sample.right_velocity == approx((1.0, 16.0, 0.0), abs=1e-12)
    assert sample.left_segments["vehicle_clock"] == "vehicle_clock_before"
    assert sample.right_segments["vehicle_clock"] == "vehicle_clock_after"
    assert sample.left_segments["probe"] == "probe_before"
    assert sample.right_segments["probe"] == "probe_after"


def test_handover_supplemental_station_calibration():
    batch = _same_base_profiles(post_yaw=(0.0, 1.5, 0.125))

    sample = batch.body(0.0)

    assert sample.position == approx((4.0, 0.0, 0.0), abs=1e-12)
    assert sample.velocity == approx((1.0, 4.0, 0.0), abs=1e-12)
    assert sample.acceleration is None
    assert sample.accepted == (True, True, False)
    assert sample.consistent == (True, True, False)
    assert sample.left_acceleration == approx((-4.0, 2.0, 0.0), abs=1e-12)
    assert sample.right_acceleration == approx((-4.0, 6.0, 0.0), abs=1e-12)


def test_handover_queries_both_sides_and_boundary_in_one_batch():
    batch = _same_base_profiles()

    samples = batch.sample([-1.0, 0.0, 1.0], frame="ecef")
    body_samples = pm.handover2body(batch, [-1.0, 0.0, 1.0])

    assert len(samples) == 3
    assert len(body_samples) == 3
    assert samples[0].position is not None
    assert samples[1].position is not None
    assert samples[2].position is not None
    assert body_samples[0].position is not None
    assert body_samples[1].position is not None
    assert body_samples[2].position is not None


def test_handover_reports_missing_station_pose_without_bridging():
    batch = _same_base_profiles()
    batch.station_pose = None

    sample = batch.body(0.0)

    assert sample.position is None
    assert sample.velocity is None
    assert sample.acceleration is None
    assert "station_pose" in sample.missing

    ecef_sample = batch.ecef(0.0)
    assert ecef_sample.position is not None
    assert "station_pose" in ecef_sample.missing


def test_handover_does_not_use_segment_across_gap():
    batch = _same_base_profiles()
    batch.probe.segments[1].local_start = 0.5

    sample = batch.ecef(0.2)

    assert sample.position is None
    assert "probe" in sample.missing


def test_handover_different_base_points_and_angle_units():
    vehicle_base = (42.0, -82.0, 200.0)
    station_base = (41.5, -81.5, 150.0)

    vehicle_pose = pm.PoseProfile(
        base=vehicle_base,
        angle_unit="rad",
        segments=[
            {
                "local_start": -10.0,
                "local_end": 10.0,
                "origin": [10.0, -4.0, 1.0],
                "yaw": 0.2,
                "pitch": 0.05,
                "roll": -0.03,
            }
        ],
    )
    # The station uses degrees while the vehicle uses radians.
    station_pose = pm.PoseProfile(
        base=station_base,
        angle_unit="deg",
        segments=[
            {
                "local_start": -10.0,
                "local_end": 10.0,
                "origin": [-5.0, 8.0, -2.0],
                "yaw": 30.0,
                "pitch": 10.0,
                "roll": -5.0,
            }
        ],
    )
    clock = pm.ClockProfile(
        [{"local_start": -10.0, "local_end": 10.0, "master_start": -10.0, "rate": 1.0}]
    )
    probe = pm.ProbeProfile(
        [{"local_start": -10.0, "local_end": 10.0, "body": [3.0, 2.0, -1.0]}]
    )

    batch = pm.HandoverBatch(
        vehicle_pose=vehicle_pose,
        vehicle_clock=clock,
        probe=probe,
        station_pose=station_pose,
        station_clock=clock,
    )

    ecef = batch.ecef(0.0)
    body_ned = pm.body2ned(3.0, 2.0, -1.0, 0.2, 0.05, -0.03, deg=False)
    expected_ned = (10.0 + body_ned[0], -4.0 + body_ned[1], 1.0 + body_ned[2])
    expected_ecef = pm.ned2ecef(*expected_ned, *vehicle_base)
    assert ecef.position == approx(expected_ecef)

    body = batch.body(0.0)
    station_origin_ecef = pm.ned2ecef(-5.0, 8.0, -2.0, *station_base)
    expected_body = pm.ecef2bodyv(
        expected_ecef[0] - station_origin_ecef[0],
        expected_ecef[1] - station_origin_ecef[1],
        expected_ecef[2] - station_origin_ecef[2],
        *station_base[:2],
        30.0,
        10.0,
        -5.0,
        deg=True,
    )
    assert body.position == approx(expected_body)


def test_handover_degree_unit_matches_radian_unit():
    rad_batch = _same_base_profiles(angle_unit="rad")
    deg_batch = _same_base_profiles(angle_unit="rad")
    deg_batch.station_pose.angle_unit = "deg"
    deg_batch.station_pose.segments[0].angle_unit = "deg"
    deg_batch.station_pose.segments[1].angle_unit = "deg"
    for segment in deg_batch.station_pose.segments:
        segment.yaw = pm.Polynomial(
            [180.0 / pi * value for value in segment.yaw.coeffs]
        )

    assert deg_batch.body(0.0).acceleration == approx(
        rad_batch.body(0.0).acceleration, abs=1e-10
    )
    assert deg_batch.body(0.0).velocity == approx(
        rad_batch.body(0.0).velocity, abs=1e-10
    )


def test_polynomial_derivatives_and_mapping():
    polynomial = pm.Polynomial([4.0, 0.5, 2.0])

    assert polynomial(3.0) == approx(4.0 + 1.5 + 18.0)
    assert polynomial.derivative(1)(3.0) == approx(0.5 + 12.0)
    assert polynomial.derivative(2)(3.0) == approx(4.0)

    clock = pm.ClockProfile(
        [{"local_start": 0.0, "local_end": 10.0, "master_start": 5.0, "rate": 2.0}]
    )
    assert clock.local_of(7.0)[0] == approx(1.0)
    assert clock.local_of(7.0)[1].rate == 2.0


def test_legacy_single_epoch_and_vector_entries_still_work():
    lla0 = (42.0, -82.0, 200.0)
    ypr = (30.0, 12.0, -8.0)

    point = pm.ecef2body(1.0, 2.0, 3.0, *lla0, *ypr)
    assert pm.body2ecef(*point, *lla0, *ypr) == approx((1.0, 2.0, 3.0))

    vector = pm.ecef2bodyv(5.0, 3.0, 2.0, *lla0[:2], *ypr)
    assert pm.body2ecefv(*vector, *lla0[:2], *ypr) == approx((5.0, 3.0, 2.0))
