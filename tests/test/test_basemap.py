# ruff: noqa: ANN001, ANN201, ANN202

import json

import numpy as np
import pytest

from pypcd4 import PointCloud
from pypcd4.basemap import (
    Calibration,
    Marker,
    PairLicense,
    Pose,
    StationFileConfig,
    StationScan,
    basemap_point_cloud,
    build_basemap,
    fit_translation,
    pose_residuals,
    read_provenance,
    read_station_scan,
    read_station_scans,
    rotation_matrix,
    write_basemap_pcd,
    write_provenance,
)


def test_cardinal_rotation_matrices():
    np.testing.assert_allclose(rotation_matrix(0), np.eye(3), atol=1e-12)
    np.testing.assert_allclose(
        rotation_matrix(90),
        np.array([[0, -1, 0], [1, 0, 0], [0, 0, 1]], dtype=float),
        atol=1e-12,
    )
    np.testing.assert_allclose(rotation_matrix(180), np.diag([-1, -1, 1]).astype(float), atol=1e-12)
    np.testing.assert_allclose(
        rotation_matrix(270),
        np.array([[0, 1, 0], [-1, 0, 0], [0, 0, 1]], dtype=float),
        atol=1e-12,
    )
    with pytest.raises(ValueError):
        rotation_matrix(45)


def test_pose_apply_inverse_and_compose():
    pose = Pose("B", 90, np.array([100.0, 0.0, 0.0]))
    points = np.array([[1.0, 2.0, 3.0], [-2.0, 4.0, 0.0]])
    mapped = pose.apply(points)
    restored = pose.inverse().apply(mapped)
    np.testing.assert_allclose(restored, points, atol=1e-12)

    other = Pose("C", 90, np.array([5.0, 5.0, 0.0]))
    composed = pose.compose(other)
    assert composed.angle_degrees == 180
    np.testing.assert_allclose(composed.apply(points), pose.apply(other.apply(points)), atol=1e-12)


def test_fit_translation_and_residuals():
    rng = np.random.default_rng(7)
    source = rng.uniform(-20, 20, size=(12, 3))
    source[:, 2] = 0.0
    true_pose = Pose("S", 270, np.array([-4.0, 9.0, 0.0]))
    target = true_pose.apply(source)
    fitted = fit_translation(source, target, 270)
    np.testing.assert_allclose(fitted, true_pose.translation, atol=1e-10)
    np.testing.assert_allclose(
        pose_residuals(Pose("S", 270, fitted), source, target),
        np.zeros(12),
        atol=1e-10,
    )


def _physical_point(row, col, spacing=10.0):
    return np.array([col * spacing, row * spacing, 0.0])


def _three_station_scans():
    cells = [(0, 0), (0, 1), (1, 0), (1, 1)]
    translation_b = np.array([100.0, 0.0, 0.0])
    translation_c = np.array([100.0, 100.0, 0.0])

    markers_a, markers_b, markers_c = [], [], []
    for row, col in cells:
        physical = _physical_point(row, col)
        flat = row * 3 + col
        markers_a.append(Marker(row, col, physical.copy(), rgb=(10, 20, 30), object_id=100 + flat))
        local_b = rotation_matrix(270) @ (physical - translation_b)
        if (row, col) != (1, 1):
            markers_b.append(Marker(row, col, local_b, rgb=(10, 20, 30), object_id=100 + flat))
        local_c = rotation_matrix(180) @ (physical - translation_c)
        markers_c.append(Marker(row, col, local_c, rgb=(10, 20, 30), object_id=100 + flat))

    scan_a = StationScan("A", 3, 3, markers_a, source_path="scans/a.pcd")
    scan_b = StationScan(
        "B", 3, 3, markers_b, empty_cells=frozenset({4}), source_path="scans/b.pcd"
    )
    scan_c = StationScan("C", 3, 3, markers_c, source_path="scans/c.pcd")
    return scan_a, scan_b, scan_c, translation_b, translation_c


def _three_station_calibration(translation_b, translation_c):
    return Calibration(
        anchor="A",
        anchor_angle=0,
        position_tolerance=1.0,
        color_tolerance=0.0,
        pair_licenses={
            ("A", "B"): PairLicense(
                other="B",
                allowed_angles=(0, 90),
                translation=translation_b,
                translation_tolerance=1.0,
            ),
            ("B", "C"): PairLicense(
                other="C",
                allowed_angles=(0, 90),
                translation=rotation_matrix(270) @ (translation_c - translation_b),
                translation_tolerance=1.0,
            ),
            ("A", "C"): PairLicense(
                other="C",
                allowed_angles=(180, 270),
                translation=translation_c,
                translation_tolerance=1.0,
            ),
        },
    )


def test_three_station_closure_forces_b90_c180():
    scan_a, scan_b, scan_c, translation_b, translation_c = _three_station_scans()
    calibration = _three_station_calibration(translation_b, translation_c)

    result = build_basemap([scan_a, scan_b, scan_c], calibration)

    assert len(result.solutions) == 1
    solution = result.solutions[0]
    assert solution.angles == {"A": 0, "B": 90, "C": 180}
    assert solution.score == 10  # 3 AB + 3 BC + 4 AC edges

    np.testing.assert_allclose(result.poses["A"].translation, np.zeros(3), atol=1e-10)
    np.testing.assert_allclose(result.poses["B"].translation, translation_b, atol=1e-10)
    np.testing.assert_allclose(result.poses["C"].translation, translation_c, atol=1e-10)

    cell_map = result.cell_to_landmark()
    assert cell_map[("A", 0)] == cell_map[("B", 0)] == cell_map[("C", 0)]
    assert cell_map[("A", 4)] == cell_map[("C", 4)]
    assert ("B", 4) not in cell_map  # empty hole never registered

    landmark = next(
        landmark
        for landmark in result.landmarks
        if any(observation.flat_index == 0 for observation in landmark.observations)
    )
    assert sorted(landmark.stations()) == ["A", "B", "C"]
    assert len(landmark.observations) == 3
    stations_seen = [observation.station for observation in landmark.observations]
    assert len(stations_seen) == len(set(stations_seen))
    for observation in landmark.observations:
        assert observation.source_path == f"scans/{observation.station.lower()}.pcd"
        assert observation.angle_degrees == result.poses[observation.station].angle_degrees
        np.testing.assert_allclose(observation.map_position, _physical_point(0, 0), atol=1e-10)

    payload = result.to_dict()
    first_observation = payload["landmarks"][0]["observations"][0]
    assert first_observation["cell"] == {
        "station": "A",
        "row": 0,
        "col": 0,
        "flat_index": 0,
    }
    assert first_observation["used_pose"]["angle_degrees"] == 0


def test_equally_strong_poses_leave_dual_evidence_for_manual_review():
    # B cell 0 sits on A cell 0 at 0 deg but on A cell 1 at 90 deg.
    markers_a = [
        Marker(0, 0, np.array([0.0, 0.0, 0.0])),
        Marker(0, 1, np.array([0.0, 10.0, 0.0])),
        Marker(1, 0, np.array([0.0, 20.0, 0.0])),
        Marker(1, 1, np.array([10.0, 0.0, 0.0])),
    ]
    markers_b = [
        Marker(0, 0, np.array([0.0, 0.0, 0.0])),
        Marker(0, 1, np.array([10.0, 0.0, 0.0])),
    ]
    scan_a = StationScan("A", 2, 2, markers_a)
    scan_b = StationScan("B", 2, 2, markers_b)

    calibration = Calibration(
        anchor="A",
        position_tolerance=1.0,
        pair_licenses={
            ("A", "B"): PairLicense(
                other="B",
                allowed_angles=(0, 90),
                cell_pairs=frozenset({(0, 0), (3, 1), (1, 0), (2, 1)}),
            )
        },
    )

    result = build_basemap([scan_a, scan_b], calibration)

    assert len(result.solutions) == 2
    assert {solution.angles["B"] for solution in result.solutions} == {0, 90}
    assert all(solution.score == 2 for solution in result.solutions)
    assert len(result.reviews) == 1
    review = result.reviews[0]
    assert len(review.evidence) == 2
    reviewed = {(cell.station, cell.flat_index) for cell in review.cells}
    assert {("B", 0), ("B", 1), ("A", 0), ("A", 1), ("A", 2), ("A", 3)} == reviewed

    for landmark in result.landmarks:
        assert len(landmark.stations()) == 1  # nothing cross-station committed
    assert len(result.committed_landmarks()) == 6


def test_coincident_positions_with_different_object_ids_never_match():
    scan_a = StationScan("A", 1, 2, [Marker(0, 0, np.array([0.0, 0.0, 0.0]), object_id=5)])
    scan_b = StationScan("B", 1, 2, [Marker(0, 0, np.array([0.0, 0.0, 0.0]), object_id=6)])
    calibration = Calibration(
        anchor="A",
        position_tolerance=1.0,
        pair_licenses={
            ("A", "B"): PairLicense(
                other="B",
                allowed_angles=(0,),
                translation=np.zeros(3),
                translation_tolerance=1.0,
            )
        },
    )

    result = build_basemap([scan_a, scan_b], calibration)

    assert result.solutions[0].score == 0
    assert len(result.committed_landmarks()) == 2
    assert len(result.reviews) == 1
    assert "different fixed object ids" in result.reviews[0].reason


def test_licensed_cell_pair_on_empty_hole_is_ignored():
    scan_a = StationScan("A", 1, 2, [Marker(0, 1, np.array([10.0, 0.0, 0.0]), object_id=9)])
    scan_b = StationScan(
        "B",
        1,
        2,
        [Marker(0, 1, np.array([10.0, 0.0, 0.0]), object_id=9)],
        empty_cells=frozenset({0}),
    )
    calibration = Calibration(
        anchor="A",
        position_tolerance=1.0,
        pair_licenses={
            ("A", "B"): PairLicense(
                other="B",
                allowed_angles=(0,),
                cell_pairs=frozenset({(1, 1), (0, 0)}),
            )
        },
    )

    result = build_basemap([scan_a, scan_b], calibration)
    assert result.solutions[0].score == 1
    assert result.cell_to_landmark()[("A", 1)] == result.cell_to_landmark()[("B", 1)]


def test_reversed_pair_license_derives_rotation_aware_translation():
    base = np.array([100.0, 0.0, 0.0])
    reverse = PairLicense(
        other="A",
        allowed_angles=(270,),
        translation=base,
        translation_tolerance=1.0,
    )
    calibration = Calibration(
        anchor="B",
        pair_licenses={("B", "A"): reverse},
        position_tolerance=1.0,
    )

    forward = calibration.pair("A", "B")
    assert forward is not None
    assert forward.allowed_angles == (90,)
    np.testing.assert_allclose(forward.translation_for(90), -rotation_matrix(90) @ base, atol=1e-12)


def test_geometry_mode_skips_empty_holes():
    translation = np.array([50.0, 0.0, 0.0])
    scan_a = StationScan(
        "A",
        1,
        2,
        [Marker(0, 1, np.array([10.0, 0.0, 0.0]), object_id=9)],
        empty_cells=frozenset({0}),
    )
    scan_b = StationScan(
        "B",
        1,
        2,
        [Marker(0, 1, np.array([-40.0, 0.0, 0.0]), object_id=9)],
        empty_cells=frozenset({0}),
    )
    calibration = Calibration(
        anchor="A",
        position_tolerance=1.0,
        pair_licenses={
            ("A", "B"): PairLicense(
                other="B",
                allowed_angles=(0,),
                translation=translation,
                translation_tolerance=1.0,
            )
        },
    )

    result = build_basemap([scan_a, scan_b], calibration)
    assert result.solutions[0].score == 1
    mapping = result.cell_to_landmark()
    assert ("A", 0) not in mapping and ("B", 0) not in mapping
    assert mapping[("A", 1)] == mapping[("B", 1)]


# ruff: noqa: PLR0913
def _write_organized_pcd(path, rows, cols, positions, intensities, rgbs) -> None:
    array = np.empty(
        rows * cols,
        dtype=np.dtype(
            [
                ("x", np.float32),
                ("y", np.float32),
                ("z", np.float32),
                ("intensity", np.float32),
                ("rgb", np.float32),
            ]
        ),
    )
    array["x"] = positions[:, 0]
    array["y"] = positions[:, 1]
    array["z"] = positions[:, 2]
    array["intensity"] = intensities
    array["rgb"] = PointCloud.encode_rgb(rgbs)
    pc = PointCloud.from_points(
        [array[name] for name in array.dtype.names],
        array.dtype.names,
        [array.dtype[name] for name in array.dtype.names],
    )
    pc.metadata = pc.metadata.derive(width=cols, height=rows)
    pc.save(path)


def test_pcd_batch_read_keeps_own_conventions_and_source_files_unchanged(tmp_path):
    scan_a, scan_b, scan_c, translation_b, translation_c = _three_station_scans()

    paths = {}
    for scan in (scan_a, scan_b, scan_c):
        positions = np.full((scan.width * scan.height, 3), np.nan, dtype=np.float32)
        intensities = np.zeros(scan.width * scan.height, dtype=np.float32)
        rgbs = np.zeros((scan.width * scan.height, 3), dtype=np.uint8)
        for marker in scan.markers:
            flat = scan.flat_index(marker)
            positions[flat] = marker.position
            intensities[flat] = 1.0
            rgbs[flat] = marker.rgb
        path = tmp_path / f"{scan.name}.pcd"
        _write_organized_pcd(path, scan.height, scan.width, positions, intensities, rgbs)
        paths[scan.name] = path

    source_bytes = {name: path.read_bytes() for name, path in paths.items()}

    configs = [
        StationFileConfig(
            path=paths[name],
            name=name,
            empty_sentinel_field="intensity",
            empty_sentinel_value=0.0,
        )
        for name in ("A", "B", "C")
    ]
    scans = read_station_scans(configs)
    assert {scan.name for scan in scans} == {"A", "B", "C"}
    read_b = next(scan for scan in scans if scan.name == "B")
    assert read_b.empty_cells.issuperset({4})
    assert len(read_b.markers) == 3
    assert read_b.markers[0].rgb == (10, 20, 30)
    assert read_b.source_path == str(paths["B"])

    calibration = _three_station_calibration(translation_b, translation_c)
    result = build_basemap(scans, calibration)
    assert result.poses["B"].angle_degrees == 90
    assert result.poses["C"].angle_degrees == 180

    basemap_path = tmp_path / "basemap.pcd"
    provenance_path = tmp_path / "provenance.json"
    write_basemap_pcd(result, basemap_path)
    write_provenance(result, provenance_path)

    basemap_pc = basemap_point_cloud(result)
    assert basemap_pc.points == len(result.committed_landmarks())
    assert "landmark_id" in basemap_pc.fields
    reloaded = PointCloud.from_path(basemap_path)
    assert reloaded.points == basemap_pc.points

    provenance = read_provenance(provenance_path)
    assert len(provenance["landmarks"]) == basemap_pc.points
    angles = {entry["station"]: entry["angle_degrees"] for entry in provenance["used_poses"]}
    assert angles == {"A": 0, "B": 90, "C": 180}
    trace = provenance["landmarks"][0]["observations"][0]["cell"]
    assert set(trace) == {"station", "row", "col", "flat_index"}

    for name, path in paths.items():
        assert path.read_bytes() == source_bytes[name]
    json.loads(provenance_path.read_text())


def test_read_station_scan_rejects_unorganized_point_count(tmp_path):
    pc = PointCloud.from_xyz_points(np.zeros((5, 3), dtype=np.float32))
    path = tmp_path / "loose.pcd"
    pc.metadata = pc.metadata.derive(width=3, height=3)
    pc.save(path)
    with pytest.raises(ValueError):
        read_station_scan(StationFileConfig(path=path))
