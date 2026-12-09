"""Survey reconciliation tests.

The fixtures are built in code so every reading is derived from an explicit
WGS84 position and an explicit field frame.  This keeps the tests independent
of hand-picked numbers: changing the placement geometry makes the fixtures and
the expectations fail together.
"""

from __future__ import annotations

import json
from pathlib import Path

import pymap3d as pm
from pytest import approx
from pymap3d.survey import (
    Attitude,
    AxisProfile,
    ControlPoint,
    Geodetic,
    IdentityTicket,
    Line,
    Marker,
    Observation,
    Station,
    StationGeneration,
    SurveyData,
    SurveyDataError,
    enu_at_origin,
    enu_to_axis_reading,
    enu_to_body_reading,
    survey_register,
)
from pymap3d.survey.geometry import (
    body_reading_to_enu,
    geodetic_at_offset,
    reading_to_enu,
    wrap_longitude,
)
from pymap3d.survey.model import load_survey
from pymap3d.survey.handover import (
    list_versions,
    reissue_version,
    main,
    reopen_version,
    write_handover,
)

STATION_ORIGIN_EAST = Geodetic(-16.5, 179.9995, 1200.0)
STATION_ORIGIN_WEST = Geodetic(-16.5, -179.9995, 1200.0)
FIELD_ATTITUDE = Attitude(12.5, -3.25, 1.75, "E1")
APPROVED_LOCAL = AxisProfile(("e", "n", "u"), kind="local", name="ENU")
APPROVED_BODY = AxisProfile(("x", "y", "z"), kind="body", name="body")


def _local_observation(
    observation_id: str,
    marker: Marker,
    origin: Geodetic,
    generation: str,
    *,
    limit: float = 0.03,
    profile: AxisProfile = APPROVED_LOCAL,
    source: str = "round.csv",
    photo: str | None = None,
    participants: bool = True,
) -> Observation:
    enu = enu_at_origin(marker.signed, origin)
    reading = enu_to_axis_reading(profile, enu)
    return Observation(
        id=observation_id,
        marker_id=marker.id,
        station_code=marker.station_code,
        reading=tuple(float(value) for value in reading),
        profile=profile,
        residual_limit=limit,
        generation=generation,
        photo=marker.photo if photo is None else photo,
        source=source,
        participates_in_base=participants,
    )


def _body_observation(
    observation_id: str,
    marker: Marker,
    origin: Geodetic,
    generation: str,
    attitude: Attitude = FIELD_ATTITUDE,
    *,
    limit: float = 0.02,
    source: str = "round.csv",
) -> Observation:
    enu = enu_at_origin(marker.signed, origin)
    reading = enu_to_body_reading(attitude, enu)
    return Observation(
        id=observation_id,
        marker_id=marker.id,
        station_code=marker.station_code,
        reading=tuple(float(value) for value in reading),
        profile=APPROVED_BODY,
        residual_limit=limit,
        attitude=attitude,
        generation=generation,
        photo=marker.photo,
        source=source,
    )


def _station(
    *,
    code: str = "BASE-A",
    physical_id: str = "PHYS-BASE-A",
    with_body: bool = True,
    body_attitudes: tuple[Attitude, ...] = (FIELD_ATTITUDE,),
) -> Station:
    generations = [
        StationGeneration(
            code=code,
            id="G1",
            origin=STATION_ORIGIN_EAST,
            axis_profiles=(APPROVED_LOCAL,),
        )
    ]
    if with_body:
        generations.append(
            StationGeneration(
                code=code,
                id="G2",
                origin=STATION_ORIGIN_WEST,
                axis_profiles=(APPROVED_BODY,),
                attitudes=tuple(body_attitudes),
            )
        )
    return Station(code=code, generations=generations, physical_id=physical_id)


def _markers() -> tuple[Marker, Marker]:
    first = Marker(
        id="M-1",
        code="MK-1",
        signed=Geodetic(-16.5001, 179.9998, 1250.0),
        photo="PH-100",
        station_code="BASE-A",
    )
    second = Marker(
        id="M-2",
        code="MK-2",
        signed=Geodetic(-16.5002, -179.9999, 1205.0),
        photo="PH-200",
        station_code="BASE-A",
    )
    return first, second


def _base_packet() -> SurveyData:
    first, second = _markers()
    station = _station()
    observations = [
        _local_observation("O-1", first, STATION_ORIGIN_EAST, "G1", source="round-1.csv"),
        _body_observation("O-2", second, STATION_ORIGIN_WEST, "G2", source="round-2.csv"),
    ]
    return SurveyData(
        stations=[station],
        markers=[first, second],
        observations=observations,
        lines=[Line("LINE-1", ("M-1", "M-2"))],
    )


def test_antimeridian_enu_roundtrip_stays_local():
    marker = _markers()[0]
    enu = enu_at_origin(marker.signed, STATION_ORIGIN_EAST)
    restored = geodetic_at_offset(enu, STATION_ORIGIN_EAST)

    assert abs(restored.lon - 179.9998) < 1e-9
    restored_ecef = pm.geodetic2ecef(restored.lat, restored.lon, restored.h)
    signed_ecef = pm.geodetic2ecef(marker.signed.lat, marker.signed.lon, marker.signed.h)
    assert restored_ecef == approx(signed_ecef, abs=1e-6)
    assert abs(enu[0]) < 100 and abs(enu[1]) < 100


def test_antimeridian_reading_near_origin_is_not_wrapped_globally():
    marker = _markers()[1]
    enu = enu_at_origin(marker.signed, STATION_ORIGIN_WEST)
    restored = geodetic_at_offset(enu, STATION_ORIGIN_WEST)
    assert abs(wrap_longitude(restored.lon) - wrap_longitude(marker.signed.lon)) < 1e-9
    assert abs(restored.lat - marker.signed.lat) < 1e-9
    assert abs(restored.h - marker.signed.h) < 1e-6


def test_polar_origin_keeps_field_definition():
    pole = Geodetic(90.0, 0.0, 0.0)
    target = Geodetic(89.99999, 45.0, 10.0)
    enu = enu_at_origin(target, pole)
    restored = geodetic_at_offset(enu, pole)
    assert abs(restored.lat - target.lat) < 1e-9
    assert abs(wrap_longitude(restored.lon) - target.lon) < 1e-6
    assert abs(enu[2] - target.h) < 1.0


def test_swapped_axis_labels_are_not_equivalent():
    enu = (1.0, 2.0, 3.0)
    ned = AxisProfile(("n", "e", "d"))
    swapped = AxisProfile(("e", "n", "u"))

    assert enu_to_axis_reading(ned, enu) == (2.0, 1.0, -3.0)
    assert enu_to_axis_reading(swapped, enu) == (1.0, 2.0, 3.0)
    assert ned.equivalent(swapped) is False


def test_body_reading_roundtrip_uses_approved_attitude():
    enu = (14.0, -3.0, 2.0)
    reading = enu_to_body_reading(FIELD_ATTITUDE, enu)
    restored = body_reading_to_enu(FIELD_ATTITUDE, reading)
    assert tuple(round(value, 9) for value in restored) == tuple(round(value, 9) for value in enu)
    assert reading_to_enu(APPROVED_BODY, reading, FIELD_ATTITUDE) == approx(
        restored, abs=1e-9
    )


def test_base_packet_resolves_unique_handover():
    packet = _base_packet()
    result = survey_register(packet)

    assert result.status == "confirmed"
    assert result.unique
    assert len(result.handovers) == 1
    handover = result.handovers[0]
    assert handover.lines[0].marker_codes == {"M-1": "MK-1", "M-2": "MK-2"}
    for point in handover.lines[0].points:
        assert point["status"] == "confirmed"
        assert point["residual"] <= 0.03
    assert result.selected["M-1"].solution.generation.id == "G1"
    assert result.selected["M-2"].solution.generation.id == "G2"
    assert result.selected["M-2"].solution.attitude.key() == FIELD_ATTITUDE.key()
    assert result.selected["M-2"].maximum_residual <= 0.02


def test_conflicting_attitudes_are_reported_with_exact_station_and_source():
    first, second = _markers()
    station = _station(
        body_attitudes=(FIELD_ATTITUDE, Attitude(12.5, -3.25, 30.0, "E2")),
    )
    wrong = _body_observation("O-2", second, STATION_ORIGIN_WEST, "G2", Attitude(12.5, -3.25, 30.0))
    # A single observation cannot be simultaneously zero and 30 degrees roll;
    # issue two observations that fit different attitudes.
    right = _body_observation("O-2b", second, STATION_ORIGIN_WEST, "G2", FIELD_ATTITUDE, source="round-3.csv")
    observations = [
        _local_observation("O-1", first, STATION_ORIGIN_EAST, "G1"),
        wrong,
        right,
    ]
    packet = SurveyData(
        stations=[station],
        markers=[first, second],
        observations=observations,
        lines=[Line("LINE-1", ("M-1", "M-2"))],
    )
    result = survey_register(packet)

    assert result.status == "conflict"
    conflict = next(item for item in result.conflicts if item.kind == "no_common_attitude")
    assert conflict.station_code == "BASE-A"
    assert conflict.generation == "G2"
    assert set(conflict.observation_ids) == {"O-2", "O-2b"}
    assert "round-2.csv" in conflict.sources or "round-3.csv" in conflict.sources


def test_photo_mismatch_is_a_conflict():
    first, second = _markers()
    packet = _base_packet()
    packet.observations[0] = _local_observation(
        "O-1", first, STATION_ORIGIN_EAST, "G1", photo="PH-999"
    )
    result = survey_register(packet)
    assert result.status == "conflict"
    assert any(item.kind in {"no_common_attitude", "marker_residual"} for item in result.conflicts)


def test_two_physical_markers_cannot_share_one_code_in_the_same_period():
    first, second = _markers()
    second.code = first.code
    packet = _base_packet()
    packet.markers[1] = second
    result = survey_register(packet)
    assert result.status == "conflict"
    assert any(item.kind == "handover_code_collision" or item.kind == "marker_identity" for item in result.conflicts)


def test_identity_ticket_pins_true_station_and_reopens_archived_packet(tmp_path):
    packet_path = tmp_path / "packet.json"
    packet = _base_packet()
    packet_path.write_text(json.dumps(packet.to_dict()), encoding="utf-8")
    output = tmp_path / "handover"
    result = survey_register(load_survey(packet_path))
    written = write_handover(packet, result, output, incoming_path=packet_path)

    assert written["version"] == 1
    versions = list_versions(output)
    assert [item["version"] for item in versions] == [1]

    ticket = IdentityTicket(
        id="T-1",
        identity="MK-1",
        physical_id="PHYS-BASE-A",
        station_code="BASE-A",
        generation="G1",
        marker_id="M-1",
        source="identity-slip.pdf",
    )
    reopened_data, reopened = reopen_version(output, 1, apply_tickets=(ticket,))
    assert reopened.status == "confirmed"
    assert reopened_data.markers[0].code == "MK-1"


def test_closed_old_version_still_opens_from_its_own_materials(tmp_path):
    packet = _base_packet()
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet.to_dict()), encoding="utf-8")
    output = tmp_path / "handover"

    shared = next(item for item in packet.stations)

    first_result = survey_register(packet)
    write_handover(packet, first_result, output, incoming_path=packet_path)

    # A later packet renames the station code for the same physical station.
    updated = packet.copy()
    updated.stations[0].code = "BASE-B"
    for marker in updated.markers:
        marker.station_code = "BASE-B"
    for observation in updated.observations:
        observation.station_code = "BASE-B"
    for line in updated.lines:
        line.station_code = "BASE-B"
    updated_path = tmp_path / "packet-v2.json"
    updated_path.write_text(json.dumps(updated.to_dict()), encoding="utf-8")
    second_result = survey_register(load_survey(updated_path))
    write_handover(updated, second_result, output, incoming_path=updated_path)

    old_data, old_result = reopen_version(output, 1)
    assert old_result.status == "confirmed"
    assert old_data.stations[0].code == "BASE-A"
    assert old_data.stations[0].code != updated.stations[0].code


def test_cli_writes_and_reopens(tmp_path, capsys):
    packet = _base_packet()
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet.to_dict()), encoding="utf-8")
    output = tmp_path / "handover"

    assert main([str(packet_path), "--output", str(output)]) == 0
    assert main(["--reopen", "1", "--output", str(output), "--json"]) == 0
    captured = capsys.readouterr()
    assert "confirmed" in captured.out


def test_control_point_within_two_centimetres():
    first, second = _markers()
    station = _station()
    # A control point uses a validated station generation but does not
    # participate in the base determination.
    control_marker = Marker(
        id="CP-1",
        code="CP-1",
        signed=Geodetic(-16.50005, 179.99965, 1220.0),
        photo="PH-300",
        station_code="BASE-A",
    )
    control_obs = _local_observation(
        "C-1", control_marker, STATION_ORIGIN_EAST, "G1",
        source="control.csv", participants=False, limit=0.02,
    )
    packet = SurveyData(
        stations=[station],
        markers=[first, second],
        observations=[
            _local_observation("O-1", first, STATION_ORIGIN_EAST, "G1"),
            _body_observation("O-2", second, STATION_ORIGIN_WEST, "G2"),
            control_obs,
        ],
        lines=[Line("LINE-1", ("M-1", "M-2"))],
        control_points=[
            ControlPoint(
                id="C-1",
                marker_id="CP-1",
                observation=control_obs,
                signed=control_marker.signed,
                line_id="LINE-1",
            )
        ],
    )
    result = survey_register(packet)
    assert result.status == "confirmed"
    row = result.handovers[0].lines[0].control_points[0]
    assert row["status"] == "ok"
    assert row["deviation"] <= 0.02


def test_control_point_beyond_two_centimetres_is_a_conflict():
    first, second = _markers()
    station = _station()
    control_marker = Marker(
        id="CP-1",
        code="CP-1",
        signed=Geodetic(-16.50005, 179.99965, 1220.0),
        photo="PH-300",
        station_code="BASE-A",
    )
    control_obs = _local_observation(
        "C-1", control_marker, STATION_ORIGIN_EAST, "G1",
        source="control.csv", participants=False, limit=0.02,
    )
    # Evaluate a signed position that is empty evidence for a 10 cm shift.
    wrong_signed = geodetic_at_offset((0.1, 0.0, 0.0), control_marker.signed)
    packet = SurveyData(
        stations=[station],
        markers=[first, second],
        observations=[
            _local_observation("O-1", first, STATION_ORIGIN_EAST, "G1"),
            _body_observation("O-2", second, STATION_ORIGIN_WEST, "G2"),
            control_obs,
        ],
        lines=[Line("LINE-1", ("M-1", "M-2"))],
        control_points=[
            ControlPoint(
                id="C-1",
                marker_id="CP-1",
                observation=control_obs,
                signed=wrong_signed,
                line_id="LINE-1",
            )
        ],
    )
    result = survey_register(packet)
    assert result.status == "conflict"
    assert any(item.kind == "control_point_deviation" for item in result.conflicts)


def test_non_unique_evidence_keeps_two_complete_line_handovers():
    marker = Marker(
        id="M-1",
        code="MK-1",
        signed=Geodetic(0.00005, 0.00005, 10.0),
        photo="PH-1",
        station_code="",
    )
    origin_a = Geodetic(0.0, 0.0, 0.0)
    origin_b = Geodetic(0.0, 0.00002, 0.0)
    station_a = Station(
        "BASE-A",
        [StationGeneration("BASE-A", "GA", origin_a, axis_profiles=(APPROVED_LOCAL,))],
    )
    station_b = Station(
        "BASE-B",
        [StationGeneration("BASE-B", "GB", origin_b, axis_profiles=(APPROVED_LOCAL,))],
    )
    reading_a = enu_at_origin(marker.signed, origin_a)
    reading_b = enu_at_origin(marker.signed, origin_b)
    packet = SurveyData(
        stations=[station_a, station_b],
        markers=[marker],
        observations=[
            Observation(
                "O-A",
                "M-1",
                "BASE-A",
                tuple(float(value) for value in reading_a),
                APPROVED_LOCAL,
                0.02,
                photo="PH-1",
                generation="GA",
                source="station-a.csv",
            ),
            Observation(
                "O-B",
                "M-1",
                "BASE-B",
                tuple(float(value) for value in reading_b),
                APPROVED_LOCAL,
                0.02,
                photo="PH-1",
                generation="GB",
                source="station-b.csv",
            ),
        ],
        lines=[Line("LINE-1", ("M-1",))],
    )
    result = survey_register(packet)

    assert result.status == "ambiguous"
    assert len(result.handovers) == 2
    fingerprints = {handover.fingerprint for handover in result.handovers}
    assert len(fingerprints) == 2
    for handover in result.handovers:
        assert handover.lines[0].marker_codes == {"M-1": "MK-1"}
        assert handover.lines[0].points[0]["status"] == "confirmed"


def test_mixed_generation_attitudes_cannot_be_adopted_as_one_line():
    first, second = _markers()
    station = _station(
        body_attitudes=(FIELD_ATTITUDE, Attitude(12.5, -3.25, 30.0, "E2")),
    )
    packet = SurveyData(
        stations=[station],
        markers=[first, second],
        observations=[
            _local_observation("O-1", first, STATION_ORIGIN_EAST, "G1"),
            _body_observation("O-2", second, STATION_ORIGIN_WEST, "G2", FIELD_ATTITUDE),
            _body_observation(
                "O-3",
                second,
                STATION_ORIGIN_WEST,
                "G2",
                Attitude(12.5, -3.25, 30.0, "E2"),
                source="round-3.csv",
            ),
        ],
        lines=[Line("LINE-1", ("M-1", "M-2"))],
    )
    result = survey_register(packet)
    assert result.status == "conflict"
    conflict = next(item for item in result.conflicts if item.kind == "no_common_attitude")
    assert conflict.station_code == "BASE-A"
    assert conflict.generation == "G2"
    assert set(conflict.observation_ids) == {"O-2", "O-3"}


def test_control_point_from_unused_station_is_available_in_formal_handover():
    first, second = _markers()
    station = _station()
    control_origin = Geodetic(-16.5003, 179.9992, 1195.0)
    control_station = Station(
        "CTRL-A",
        [
            StationGeneration(
                "CTRL-A",
                "GC",
                control_origin,
                axis_profiles=(APPROVED_LOCAL,),
            )
        ],
    )
    control_marker = Marker(
        id="CP-1",
        code="CP-1",
        signed=Geodetic(-16.50025, 179.9993, 1210.0),
        photo="PH-300",
        station_code="CTRL-A",
    )
    control_obs = Observation(
        id="C-1",
        marker_id="CP-1",
        station_code="CTRL-A",
        reading=tuple(float(value) for value in enu_at_origin(control_marker.signed, control_origin)),
        profile=APPROVED_LOCAL,
        residual_limit=0.02,
        generation="GC",
        photo="PH-300",
        source="control.csv",
        participates_in_base=False,
    )
    packet = SurveyData(
        stations=[station, control_station],
        markers=[first, second],
        observations=[
            _local_observation("O-1", first, STATION_ORIGIN_EAST, "G1"),
            _body_observation("O-2", second, STATION_ORIGIN_WEST, "G2"),
            control_obs,
        ],
        lines=[Line("LINE-1", ("M-1", "M-2"))],
        control_points=[
            ControlPoint(
                id="C-1",
                marker_id="CP-1",
                observation=control_obs,
                signed=control_marker.signed,
                line_id="LINE-1",
            )
        ],
    )
    result = survey_register(packet)
    assert result.status == "confirmed"
    row = result.handovers[0].lines[0].control_points[0]
    assert row["status"] == "ok"
    assert row["station_code"] == "CTRL-A"
    assert row["deviation"] <= 0.02


def test_sealed_material_survives_source_overwrite(tmp_path):
    packet = _base_packet()
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet.to_dict()), encoding="utf-8")
    output = tmp_path / "handover"
    result = survey_register(packet)
    write_handover(packet, result, output, incoming_path=packet_path)

    archived = output / "materials" / "v1-packet.json"
    assert archived.exists()

    # Overwrite the source in place with a packet that would no longer be
    # valid; the sealed version must still open from its archived material.
    packet_path.write_text(json.dumps({"stations": [], "markers": [], "observations": []}), encoding="utf-8")
    data, reopened = reopen_version(output, 1)
    assert reopened.status == "confirmed"
    assert data.stations[0].code == "BASE-A"


def test_supplement_reports_only_its_affected_scope(tmp_path):
    packet = _base_packet()
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet.to_dict()), encoding="utf-8")
    output = tmp_path / "handover"
    result = survey_register(packet)
    write_handover(packet, result, output, incoming_path=packet_path)

    ticket = IdentityTicket(
        id="T-2",
        identity="MK-1-REAL",
        physical_id="PHYS-BASE-A",
        station_code="BASE-A",
        generation="G1",
        marker_id="M-1",
        line_id="LINE-1",
        source="identity-slip-2.pdf",
    )
    written = reissue_version(output, 1, [ticket], note="supplement T-2")

    scope = written["scope"]
    assert scope["base_version"] == 1
    assert scope["new_version"] == 2
    assert "M-1" in scope["declared_markers"]
    assert scope["declared_station_generations"]
    assert "LINE-1" in scope["declared_lines"]
    assert set(scope["affected_lines"]) <= set(scope["declared_lines"])
    assert scope["drift"] == []

    register_v2 = json.loads((output / "v2" / "register.json").read_text(encoding="utf-8"))
    marker = next(item for item in register_v2["markers"] if item["marker_id"] == "M-1")
    assert marker["handover_code"] == "MK-1-REAL"

    _, reopened_v1 = reopen_version(output, 1)
    assert reopened_v1.selected["M-1"].marker.code == "MK-1"
    _, reopened_v2 = reopen_version(output, 2)
    assert reopened_v2.selected["M-1"].marker.code == "MK-1-REAL"


def test_conflict_report_names_remeasurement_station_and_file(tmp_path):
    first, second = _markers()
    station = _station(
        body_attitudes=(FIELD_ATTITUDE, Attitude(12.5, -3.25, 30.0, "E2")),
    )
    packet = SurveyData(
        stations=[station],
        markers=[first, second],
        observations=[
            _local_observation("O-1", first, STATION_ORIGIN_EAST, "G1"),
            _body_observation(
                "O-2",
                second,
                STATION_ORIGIN_WEST,
                "G2",
                FIELD_ATTITUDE,
                source="round-2.csv",
            ),
            _body_observation(
                "O-3",
                second,
                STATION_ORIGIN_WEST,
                "G2",
                Attitude(12.5, -3.25, 30.0, "E2"),
                source="round-3.csv",
            ),
        ],
        lines=[Line("LINE-1", ("M-1", "M-2"))],
    )
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet.to_dict()), encoding="utf-8")
    output = tmp_path / "handover"
    result = survey_register(packet)
    written = write_handover(packet, result, output, incoming_path=packet_path)

    conflicts = json.loads((output / f"v{written['version']}" / "conflicts.json").read_text(encoding="utf-8"))
    assert conflicts["status"] == "conflict"
    remeasure = conflicts["station_remeasurements"]
    assert any(
        item["station_code"] == "BASE-A" and item["generation"] == "G2"
        for item in remeasure
    )
    remeasure_entry = next(
        item for item in remeasure if item["station_code"] == "BASE-A" and item["generation"] == "G2"
    )
    assert "round-2.csv" in remeasure_entry["sources"]
    assert "round-3.csv" in remeasure_entry["sources"]


def test_two_identical_station_profiles_do_not_duplicate_alternatives():
    packet = _base_packet()
    station = packet.stations[0]
    duplicate = AxisProfile(("e", "n", "u"), kind="local", name="ENU copy")
    station.generations[0].axis_profiles = (APPROVED_LOCAL, duplicate)
    marker = packet.markers[0]
    observation = packet.observations[0]
    result = survey_register(packet)

    assert result.status == "confirmed"
    assert len(result.handovers) == 1
    report = result.station_reports["BASE-A\0G1"]
    assert len(report.solutions) == 1


def test_station_generation_boundaries_are_half_open():
    from datetime import datetime, timezone

    marker = Marker(
        id="M-1",
        code="MK-1",
        signed=Geodetic(0.00005, 0.00005, 10.0),
        photo="PH-1",
        station_code="BASE-A",
    )
    origin = Geodetic(0.0, 0.0, 0.0)
    generation_a = StationGeneration(
        "BASE-A",
        "GA",
        origin,
        valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc),
        valid_to=datetime(2021, 1, 1, tzinfo=timezone.utc),
        axis_profiles=(APPROVED_LOCAL,),
    )
    generation_b = StationGeneration(
        "BASE-A",
        "GB",
        origin,
        valid_from=datetime(2021, 1, 1, tzinfo=timezone.utc),
        axis_profiles=(APPROVED_LOCAL,),
    )
    station = Station("BASE-A", [generation_a, generation_b])
    reading = enu_at_origin(marker.signed, origin)
    observation = Observation(
        "O-1",
        "M-1",
        "BASE-A",
        tuple(float(value) for value in reading),
        APPROVED_LOCAL,
        0.02,
        photo="PH-1",
        epoch=datetime(2020, 6, 1, tzinfo=timezone.utc),
        source="round.csv",
    )
    packet = SurveyData(
        stations=[station],
        markers=[marker],
        observations=[observation],
        lines=[Line("LINE-1", ("M-1",))],
    )
    result = survey_register(packet)
    assert result.status == "confirmed"
    assert result.selected["M-1"].solution.generation.id == "GA"
