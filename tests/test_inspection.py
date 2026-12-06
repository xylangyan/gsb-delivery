"""Acceptance tests for the shift-aware inspection KML export entry.

These tests build the canonical two-zone sample into a temporary directory,
write real KML files with simplekml, then read the files back with
``simplekml.inspection`` and evaluate fixed viewports/time instants.

Run from the repository root with the interpreter that has pytest, e.g.::

    python3 -m pytest tests/test_inspection.py -q

The standalone gate ``samples/inspection/verify_readback.py`` covers the same
matrix with only the standard library plus simplekml (works in the .venv).
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = REPO_ROOT / "samples" / "inspection"
for path in (str(REPO_ROOT), str(SAMPLE_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

import simplekml  # noqa: E402
from simplekml import inspection as ins  # noqa: E402
import scenario as demo  # noqa: E402


@pytest.fixture(scope="module")
def sheet() -> ins.HandoverSheet:
    return demo.build_sheet()


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory):
    out_dir = tmp_path_factory.mktemp("inspection_kml")
    built = demo.build_sample_output(out_dir)
    day = ins.read_kml(out_dir / f"inspection_{demo.SHIFT_DAY_ID}.kml")
    night = ins.read_kml(out_dir / f"inspection_{demo.SHIFT_NIGHT_ID}.kml")
    return {"dir": out_dir, "day": day, "night": night, "built": built}


def _state(readback, viewport_name: str, time_key: str, rig=demo.RIG):
    return ins.evaluate(
        readback,
        demo.VIEWPORT_BY_NAME[viewport_name],
        demo.CHECK_TIMES[time_key],
        rig,
    )


def _winner_source(state: ins.ReadbackState, probe: str) -> str:
    lon, lat, _ = demo.PROBES[probe]
    result = state.winner_at(lon, lat)
    return result.winner.ext.get(ins.DATA_SOURCE_ID, "") if result.winner else ""


# ---------------------------------------------------------------------------
# Half-open primitives
# ---------------------------------------------------------------------------

def test_half_open_rect_membership():
    rect = ins.Rect(0.0, 10.0, 0.0, 10.0)
    assert rect.contains(0.0, 0.0)
    assert rect.contains(5.0, 5.0)
    assert not rect.contains(10.0, 5.0)   # east edge excluded
    assert not rect.contains(5.0, 10.0)   # north edge excluded
    assert rect.contains(-0.0, 5.0)       # -0.0 compares equal to the west edge


def test_rect_difference_is_disjoint_and_covers_minus_box():
    parts = demo.DISTRICT.difference_parts(demo.EAST_V2_BOX)
    for index, first in enumerate(parts):
        for second in parts[index + 1 :]:
            assert first.intersection(second) is None
    covered_points = {
        "west": (116.335, 39.930),
        "east_strip": (116.420, 39.930),
        "south_strip": (116.385, 39.914),
        "north_strip": (116.385, 39.946),
    }
    for name, (lon, lat) in covered_points.items():
        assert any(part.contains(lon, lat) for part in parts), name
    # A point inside the removed revision box belongs to no difference part.
    assert not any(part.contains(116.385, 39.930) for part in parts)
    area_sum = sum(part.width_deg * part.height_deg for part in parts)
    removed = demo.EAST_V2_BOX.width_deg * demo.EAST_V2_BOX.height_deg
    total = demo.DISTRICT.width_deg * demo.DISTRICT.height_deg
    assert area_sum == pytest.approx(total - removed)


def test_half_open_time_range_boundaries():
    window = ins.TimeRange.of(demo.REVISION_BEGIN, demo.ROLLBACK_AT)
    assert window.contains(demo.CHECK_TIMES["revision_start_1200"])
    assert window.contains(demo.CHECK_TIMES["revision_mid_1400"])
    assert window.contains(demo.CHECK_TIMES["before_rollback_155959"])
    assert not window.contains(demo.CHECK_TIMES["rollback_1600"])


# ---------------------------------------------------------------------------
# Planner invariants
# ---------------------------------------------------------------------------

def test_plan_partition_tiles_are_disjoint_and_cover_district(sheet):
    plan = ins.plan_shift(sheet, demo.SHIFT_DAY_ID)
    assert len(plan.segments) == 3
    for segment in plan.segments:
        owners = [
            tile
            for tile in plan.tiles
            if tile.segment_id == segment.id and tile.kind == "owner"
        ]
        assert owners
        for i, first in enumerate(owners):
            for second in owners[i + 1 :]:
                assert first.box.intersection(second.box) is None, (
                    first.id,
                    second.id,
                )
        area = sum(tile.box.width_deg * tile.box.height_deg for tile in owners)
        district_area = sheet.district.width_deg * sheet.district.height_deg
        assert area == pytest.approx(district_area)
    night_plan = ins.plan_shift(sheet, demo.SHIFT_NIGHT_ID)
    assert len(night_plan.tiles) == 1
    assert night_plan.tiles[0].source_id == demo.SOURCE_OV


def test_plan_counts_fallback_bands_and_landmark_assignments(sheet):
    plan = ins.plan_shift(sheet, demo.SHIFT_DAY_ID)
    assert len(plan.tiles) == 12
    assert len(plan.landmarks) == 12  # 4 landmarks x 3 segments
    by_id = {tile.id: tile for tile in plan.tiles}
    for high_id in (
        f"PL-{demo.SHIFT_DAY_ID}-S00-T00",
        f"PL-{demo.SHIFT_DAY_ID}-S01-T00",
        f"PL-{demo.SHIFT_DAY_ID}-S02-T00",
    ):
        owner = by_id[high_id]
        fallback = by_id[high_id + "-FB"]
        assert fallback.kind == "lod_fallback"
        assert fallback.source_id == demo.SOURCE_OV
        assert fallback.box == owner.box
        assert fallback.lod_max == owner.lod_min - 1
    # Every business landmark is assigned exactly once per segment.
    for segment in plan.segments:
        marks = [m for m in plan.landmarks if m.segment_id == segment.id]
        assert {m.business_id for m in marks} == {
            lm.id for lm in sheet.landmarks
        }


def test_export_entry_writes_kml_and_manifest(tmp_path, sheet):
    result = ins.export_shift(sheet, demo.SHIFT_NIGHT_ID, tmp_path / "night.kml")
    assert result.kml_path.exists()
    assert result.manifest_path is not None and result.manifest_path.exists()
    readback = ins.read_kml(result.kml_path)
    assert len(readback.layers) == 1
    assert readback.layers[0].ext[ins.DATA_SOURCE_ID] == demo.SOURCE_OV
    all_results = ins.export_all_shifts(sheet, tmp_path / "all")
    assert len(all_results) == 2
    assert all(r.kml_path.exists() for r in all_results)


# ---------------------------------------------------------------------------
# Written KML structure and provenance
# ---------------------------------------------------------------------------

def test_written_kml_uses_region_lod_timespan_and_provenance(generated):
    day, night = generated["day"], generated["night"]
    day_text = (generated["dir"] / f"inspection_{demo.SHIFT_DAY_ID}.kml").read_text("utf-8")
    night_text = (generated["dir"] / f"inspection_{demo.SHIFT_NIGHT_ID}.kml").read_text("utf-8")
    for text in (day_text, night_text):
        assert "<Region" in text and "<Lod" in text and "<TimeSpan" in text
        assert "<Camera" not in text and "<LookAt" not in text
    assert len(day.layers) == 12 and len(night.layers) == 1
    source_ids = {source.id for source in demo.build_sheet().sources}
    for readback in (day, night):
        for layer in readback.layers:
            assert layer.ext[ins.DATA_SOURCE_ID] in source_ids
            assert layer.ext[ins.DATA_SOURCE_IMAGE]
            assert layer.ext[ins.DATA_DERIVATION]
            assert layer.begin is not None and layer.end is not None
            assert layer.lod_min is not None


# ---------------------------------------------------------------------------
# Special check 1: pixel just crossing the threshold
# ---------------------------------------------------------------------------

def test_pixel_threshold_crossing_switches_ov_fallback_to_e1(generated):
    day = generated["day"]
    low = _state(day, "VP-T-LOW-阈值下", "segment_a_1000")
    at = _state(day, "VP-T-AT-刚跨阈值", "segment_a_1000")
    high = _state(day, "VP-T-HIGH-阈值之上", "segment_a_1000")
    e1_id = f"PL-{demo.SHIFT_DAY_ID}-S00-T00"
    fb_id = e1_id + "-FB"
    assert low.visibility_of(ins.layer_by_id(day, e1_id)).lod_metric_px == 239
    assert at.visibility_of(ins.layer_by_id(day, e1_id)).lod_metric_px == 240
    assert high.visibility_of(ins.layer_by_id(day, e1_id)).lod_metric_px >= 247

    low_winner = low.winner_at(*demo.PROBES["shared_core"][:2])
    at_winner = at.winner_at(*demo.PROBES["shared_core"][:2])
    assert low_winner.winner.layer_id == fb_id
    assert low_winner.winner.ext[ins.DATA_SOURCE_ID] == demo.SOURCE_OV
    assert len(low_winner.covering) == 1
    assert at_winner.winner.layer_id == e1_id
    assert at_winner.winner.ext[ins.DATA_SOURCE_ID] == demo.SOURCE_E1
    assert len(at_winner.covering) == 1


# ---------------------------------------------------------------------------
# Special check 2: viewport spanning both zones and the high intersection
# ---------------------------------------------------------------------------

def test_cross_viewport_touches_both_zones_and_intersection(generated):
    cross = demo.VIEWPORT_BY_NAME["VP-CROSS-跨两邻区触交集"]
    ground = ins.viewport_ground_rect(cross, demo.RIG)
    assert ground.overlaps_closed(demo.WEST_ZONE)
    assert ground.overlaps_closed(demo.EAST_ZONE)
    assert ground.overlaps_closed(demo.EAST_V2_BOX)
    assert demo.EAST_ZONE.intersection(demo.EAST_V2_BOX) == demo.EAST_V2_BOX


def test_cross_viewport_revision_segment_probe_winners(generated):
    state = _state(generated["day"], "VP-CROSS-跨两邻区触交集", "revision_mid_1400")
    assert _winner_source(state, "west_device") == demo.SOURCE_OV
    assert state.winner_at(*demo.PROBES["west_device"][:2]).winner.layer_id == (
        f"PL-{demo.SHIFT_DAY_ID}-S01-T01"
    )
    shared = state.winner_at(*demo.PROBES["shared_core"][:2])
    assert shared.winner.layer_id == f"PL-{demo.SHIFT_DAY_ID}-S01-T00"
    assert shared.winner.ext[ins.DATA_SOURCE_ID] == demo.SOURCE_E2
    boundary = state.winner_at(*demo.PROBES["boundary_meridian"][:2])
    assert boundary.winner.ext[ins.DATA_SOURCE_ID] == demo.SOURCE_E2
    strip = state.winner_at(*demo.PROBES["shrunk_strip"][:2])
    assert strip.winner.layer_id == f"PL-{demo.SHIFT_DAY_ID}-S01-T02"
    assert strip.winner.ext[ins.DATA_SOURCE_ID] == demo.SOURCE_OV
    north = state.winner_at(*demo.PROBES["e2_north_outside"][:2])
    assert north.winner.ext[ins.DATA_SOURCE_ID] == demo.SOURCE_OV


def test_cross_viewport_base_segment_probe_winners(generated):
    state = _state(generated["day"], "VP-CROSS-跨两邻区触交集", "segment_a_1000")
    assert _winner_source(state, "west_device") == demo.SOURCE_OV
    assert _winner_source(state, "shared_core") == demo.SOURCE_E1
    assert _winner_source(state, "shrunk_strip") == demo.SOURCE_E1


# ---------------------------------------------------------------------------
# Special check 3: the single switch after revision rollback
# ---------------------------------------------------------------------------

def test_rollback_boundary_is_half_open(generated):
    day = generated["day"]
    before = _state(day, "VP-CROSS-跨两邻区触交集", "before_rollback_155959")
    at_rollback = _state(day, "VP-CROSS-跨两邻区触交集", "rollback_1600")
    assert _winner_source(before, "shrunk_strip") == demo.SOURCE_OV
    assert _winner_source(at_rollback, "shrunk_strip") == demo.SOURCE_E1
    e2 = ins.layer_by_id(day, f"PL-{demo.SHIFT_DAY_ID}-S01-T00")
    e1_c = ins.layer_by_id(day, f"PL-{demo.SHIFT_DAY_ID}-S02-T00")
    assert not at_rollback.visibility_of(e2).time_ok
    assert at_rollback.visibility_of(e1_c).time_ok


def test_minute_scan_shows_exactly_one_rollback_switch(generated):
    day = generated["day"]
    viewport = demo.VIEWPORT_BY_NAME["VP-CROSS-跨两邻区触交集"]
    start = demo.CHECK_TIMES["before_rollback_155959"].replace(
        minute=0, second=0, microsecond=0
    )
    changes = []
    previous = None
    cursor = start
    while cursor < start + timedelta(hours=3):
        state = ins.evaluate(day, viewport, cursor, demo.RIG)
        source = _winner_source(state, "shrunk_strip")
        if previous is not None and source != previous:
            changes.append((cursor, previous, source))
        previous = source
        cursor += timedelta(minutes=1)
    assert len(changes) == 1
    when, old, new = changes[0]
    assert when == demo.CHECK_TIMES["rollback_1600"]
    assert (old, new) == (demo.SOURCE_OV, demo.SOURCE_E1)


# ---------------------------------------------------------------------------
# Landmark de-duplication and shift isolation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("time_key", list(demo.CHECK_TIMES.keys()))
def test_day_landmarks_never_duplicated_at_an_instant(generated, time_key):
    day = generated["day"]
    instant = demo.CHECK_TIMES[time_key]
    active = ins.time_active_landmarks(day, instant)
    groups: dict[str, int] = {}
    for mark in active:
        groups[mark.business_id] = groups.get(mark.business_id, 0) + 1
    assert all(count == 1 for count in groups.values()), (time_key, groups)


def test_shared_landmark_assignment_follows_segment_winner(generated):
    day = generated["day"]
    at_b = [m for m in ins.time_active_landmarks(day, demo.CHECK_TIMES["revision_mid_1400"])
            if m.business_id == demo.BUSINESS_SHARED]
    at_c = [m for m in ins.time_active_landmarks(day, demo.CHECK_TIMES["rollback_1600"])
            if m.business_id == demo.BUSINESS_SHARED]
    assert len(at_b) == 1 and at_b[0].ext[ins.DATA_SOURCE_ID] == demo.SOURCE_E2
    assert len(at_c) == 1 and at_c[0].ext[ins.DATA_SOURCE_ID] == demo.SOURCE_E1


def test_night_shift_is_independent_and_view_state_free(generated):
    night = generated["night"]
    night_text = (generated["dir"] / f"inspection_{demo.SHIFT_NIGHT_ID}.kml").read_text("utf-8")
    assert {layer.ext[ins.DATA_SOURCE_ID] for layer in night.layers} == {demo.SOURCE_OV}
    assert "PL-S1-" not in night_text and "S1-DAY" not in night_text
    state = _state(night, "VP-CROSS-跨两邻区触交集", "night_mid_2200")
    assert all(_winner_source(state, probe) == demo.SOURCE_OV for probe in demo.PROBES)
    groups = {}
    for mark in ins.time_active_landmarks(night, demo.CHECK_TIMES["night_mid_2200"]):
        groups[mark.business_id] = groups.get(mark.business_id, 0) + 1
    assert groups == {
        demo.BUSINESS_WEST: 1,
        demo.BUSINESS_SHARED: 1,
        demo.BUSINESS_BOUNDARY: 1,
        demo.BUSINESS_EDGE: 1,
    }


def test_half_open_shift_boundary_handoff(generated):
    day = generated["day"]
    night = generated["night"]
    at_20 = ins.evaluate(
        day, demo.VIEWPORT_BY_NAME["VP-FAR-全区拉远"], demo.CHECK_TIMES["day_end_2000"], demo.RIG
    )
    night_at_20 = ins.evaluate(
        night, demo.VIEWPORT_BY_NAME["VP-FAR-全区拉远"], demo.CHECK_TIMES["day_end_2000"], demo.RIG
    )
    assert all(not vis.time_ok for vis in at_20.layer_visibility.values())
    assert len(night_at_20.visible_layers) == 1


# ---------------------------------------------------------------------------
# The sample's own acceptance report must be green on freshly generated files
# ---------------------------------------------------------------------------

def test_sample_readback_report_all_pass(generated):
    report = demo.run_readback_checks(generated["dir"])
    failures = [check for check in report.checks if not check.ok]
    assert report.ok, "\n".join(f"{c.name}: {c.detail}" for c in failures)
    assert len(report.checks) >= 40


# ---------------------------------------------------------------------------
# Ordinary single-layer maps still use the original export unchanged
# ---------------------------------------------------------------------------

def test_ordinary_single_layer_export_still_works(tmp_path):
    kml = simplekml.Kml()
    point = kml.newpoint(name="普通单层地图设备", coords=[(116.35, 39.93)])
    point.description = "直接走原先的 simplekml 导出"
    target = tmp_path / "plain.kml"
    kml.save(str(target))
    assert target.exists()
    readback = ins.read_kml(target)
    assert len(readback.landmarks) == 1
    assert readback.landmarks[0].lon == pytest.approx(116.35)
    assert readback.landmarks[0].lat == pytest.approx(39.93)
    # The original Kml class/save API is untouched (the new entry is additive).
    assert simplekml.Kml is ins.Kml
    assert callable(simplekml.Kml().save)
