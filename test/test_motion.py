import json
import math
from pathlib import Path

import pytest

from gcodeparser.motion import (
    AuditCheckpoint,
    StateSnapshot,
    Zone,
    ZoneAudit,
    audit_gcode,
    audit_volumes,
)


ZONE = Zone(10.0, 20.0, 10.0, 20.0)
DIAGONAL = math.sqrt(2.0)


def test_inside_and_outside_travel():
    audit = audit_gcode(
        "G90\nG1 X5 Y15\nG1 X15 Y15\nG1 X25 Y15\n",
        ZONE,
    )
    assert audit.start == (0.0, 0.0)
    assert audit.end == (25.0, 15.0)
    assert audit.travel_in == pytest.approx(10.0)
    assert audit.travel_out == pytest.approx(25.811388301)
    assert audit.entries == 1
    assert audit.exits == 1


def test_g92_is_not_motion_but_changes_coordinates():
    audit = audit_gcode(
        "G90\nG1 X5 Y5\nG92 X0 Y0\nG1 X10 Y5\n",
        ZONE,
    )
    assert audit.start == (0.0, 0.0)
    assert audit.end == (15.0, 10.0)
    assert audit.moves == 2
    assert audit.reversals == 0
    assert segment_lines(audit)[0][0] == 3


def segment_lines(audit: ZoneAudit):
    return [(segment.line, segment.command_line) for segment in audit.segments]


def test_g92_only_rezeroing_adds_no_travel():
    audit = audit_gcode("G90\nG1 X5 Y5\nG92 X0 Y0\n", ZONE)
    assert audit.travel_total == pytest.approx(5 * DIAGONAL)
    assert audit.end == (5.0, 5.0)
    assert audit.moves == 1


def test_unit_change_preserves_device_geometry():
    inches_per_mm = 1 / 25.4
    millimetres = audit_gcode(
        "G90\nG1 X5 Y12.7\nG1 X15 Y12.7\n",
        Zone(10.0, 20.0, 12.7, 20.0),
    )
    inches = audit_gcode(
        "G20\nG90\nG1 X0.196850394 Y0.5\nG1 X0.590551181 Y0.5\n",
        Zone(10.0 * inches_per_mm, 20.0 * inches_per_mm, 0.5, 20.0 * inches_per_mm),
    )
    assert inches.end == pytest.approx(millimetres.end)
    assert inches.travel_total == pytest.approx(millimetres.travel_total)
    assert inches.travel_in == pytest.approx(millimetres.travel_in)
    assert inches.x_travel == pytest.approx(millimetres.x_travel)


def test_absolute_relative_switch():
    audit = audit_gcode(
        "G90\nG1 X10 Y15\nG91\nG1 X5 Y0\nG90\nG1 X20 Y15\n",
        ZONE,
    )
    assert audit.end == (20.0, 15.0)
    # (0,0)->(10,15) diagonal, then 5 mm right, then 5 mm right.
    assert audit.travel_total == pytest.approx(5 * math.sqrt(13.0) + 10.0)


def test_two_commands_on_one_physical_line():
    audit = audit_gcode("G91 G1 X10 Y10\nG91 G1 X10 Y0\n", ZONE)
    assert audit.moves == 2
    assert audit.end == (20.0, 10.0)
    assert audit.start == (0.0, 0.0)


def test_grazing_edge_is_not_counted_inside():
    audit = audit_gcode("G90\nG1 X5 Y10\nG1 X25 Y10\n", ZONE)
    assert audit.travel_in == 0.0
    assert audit.entries == 0
    assert audit.grazes == 1
    assert audit.boundary_hits == 1
    assert audit.segments[0].boundary_touched is True


def test_round_trip_counts_in_and_out_with_reversal():
    audit = audit_gcode(
        "G90\nG1 X15 Y15\nG1 X15 Y25\nG1 X15 Y15\n",
        ZONE,
    )
    assert audit.travel_in == pytest.approx(7.071067812 + 10.0)
    assert audit.travel_out == pytest.approx((5 * DIAGONAL + 10.0) + 7.071067812)
    assert audit.reversals == 1
    assert audit.segments[-1].reversed is True
    assert audit.entries == 2 and audit.exits == 1


def test_provenance_and_x_travel():
    audit = audit_gcode("G90\nG1 X30 Y30\n", ZONE)
    assert audit.x_travel == pytest.approx(30.0)
    assert audit.x_travel_in == pytest.approx(10.0)
    assert audit.x_travel_out == pytest.approx(20.0)
    segment = audit.segments[0]
    assert segment.command == "G1"
    assert segment.command_line == "G1 X30 Y30"


def test_work_offset_keeps_machine_path(tmp_path: Path):
    path = tmp_path / "part.gcode"
    path.write_text(
        "G90\n"
        "G1 X5 Y5\n"
        "G10 L20 P1 X0 Y0\n"
        "G1 X10 Y5\n"
    )
    audit = audit_gcode(path, ZONE)
    # G10 zeroes the work origin at the current device point, so the second
    # move is genuinely ten millimetres to the right.
    assert audit.moves == 2
    assert audit.travel_total == pytest.approx(5 * DIAGONAL + math.sqrt(125.0))
    assert audit.end == (15.0, 10.0)


def test_resume_from_checkpoint_matches_full_read(tmp_path: Path):
    gcode = "\n".join(
        [
            "G90",
            "G1 X5 Y5",
            "G92 X0 Y0",
            "G1 X10 Y5",
            "G91",
            "G1 X5 Y5",
            "G20",
            "G1 X1 Y0",
            "G90",
            "G1 X2 Y2",
            "",
        ]
    )
    path = tmp_path / "part.gcode"
    path.write_text(gcode)
    full = audit_gcode(path, ZONE)
    _, checkpoint = audit_volumes([path], ZONE)
    resumed = audit_gcode(path, ZONE, checkpoint=checkpoint)
    assert resumed.to_dict() == full.to_dict()


def test_truncated_tail_keeps_confirmed_prefix(tmp_path: Path):
    path = tmp_path / "part.gcode"
    path.write_text("G90\nG1 X5 Y5\nG1 X25 Y5")  # no newline on final line
    audit = audit_gcode(path, ZONE, strict_tail=True)
    assert audit.truncated is True
    assert audit.complete_through_line == 1
    assert audit.travel_total == pytest.approx(5 * DIAGONAL)


def test_unterminated_comment_does_not_truncate(tmp_path: Path):
    path = tmp_path / "part.gcode"
    path.write_text("G90\nG1 X5 Y5\n; trailing note")
    audit = audit_gcode(path, ZONE, strict_tail=True)
    assert audit.truncated is False


def test_checkpoint_round_trip(tmp_path: Path):
    checkpoint = AuditCheckpoint(
        zone=ZONE,
        state=StateSnapshot(position=(15.0, 15.0), first_point=(0.0, 0.0), moves=1),
        next_volume=1,
        next_line=7,
        next_offset=1234,
    )
    target = tmp_path / "checkpoint.json"
    checkpoint.save(target)
    loaded = AuditCheckpoint.load(target)
    assert loaded.zone == ZONE
    assert loaded.state.position == (15.0, 15.0)
    assert loaded.next_volume == 1 and loaded.next_line == 7
    assert loaded.next_offset == 1234


def test_volumes_resume_reads_only_late_volume(tmp_path: Path):
    first = "\n".join(["G90", "G1 X15 Y15"] * 40) + "\n"
    second = "G1 X25 Y15\n"
    vol_a = tmp_path / "a.gcode"
    vol_b = tmp_path / "b.gcode"
    vol_a.write_text(first)
    vol_b.write_text(second)

    full, _ = audit_volumes([vol_a, vol_b], ZONE)
    _, checkpoint = audit_volumes([vol_a], ZONE)
    resumed, _ = audit_volumes([vol_a, vol_b], ZONE, checkpoint=checkpoint)
    assert resumed.to_dict() == full.to_dict()
    # The checkpoint stays at the tail of the final volume so later appends
    # are read without reopening anything before that offset.
    assert checkpoint.next_volume == 0 and checkpoint.next_line == 80


def test_incomplete_late_evidence_keeps_prefix(tmp_path: Path):
    path = tmp_path / "part.gcode"
    path.write_text("G90\nG1 X15 Y15\nG1 X30 Y15\nBADLINE\n")
    audit = audit_gcode(path, ZONE)
    assert audit.truncated is True
    assert audit.incomplete_reason is not None
    assert audit.complete_through_line == 2
    # The confirmed prefix remains complete even though the later line was
    # unreadable.
    assert audit.travel_in == pytest.approx(7.071067812 + 5.0)


def test_resume_after_partial_tail_matches_full_read(tmp_path: Path):
    first = tmp_path / "first.gcode"
    second = tmp_path / "second.gcode"
    first.write_text("G90\nG1 X15 Y15\n")
    second.write_text("G1 X25 Y15")  # incomplete until the late shift finishes

    partial, checkpoint = audit_volumes([first, second], ZONE, strict_tail=True)
    assert partial.truncated is True
    assert partial.travel_in == pytest.approx(7.071067812)

    second.write_text("G1 X25 Y15\n")
    resumed, _ = audit_volumes([first, second], ZONE, checkpoint=checkpoint, strict_tail=True)
    complete, _ = audit_volumes([first, second], ZONE, strict_tail=True)
    assert resumed.to_dict() == complete.to_dict()


def test_resume_does_not_reread_confirmed_prefix(tmp_path: Path):
    volume = tmp_path / "volume.gcode"
    volume.write_text("G90\nG1 X15 Y15\nG1 X25 Y15\n")
    _, checkpoint = audit_volumes([volume], ZONE)
    assert checkpoint.next_volume == 0 and checkpoint.next_line == 3

    # Truncate the confirmed prefix; a resume seeks straight to the saved
    # byte offset and therefore still reproduces the same totals.
    tail = volume.read_bytes()[checkpoint.next_offset :]
    volume.write_bytes(tail)
    resumed, _ = audit_volumes([volume], ZONE, checkpoint=checkpoint)
    assert resumed.moves == 2
    assert resumed.travel_in == pytest.approx(7.071067812 + 5.0)
    assert resumed.segments_dropped == 0


def test_arc_is_clipped_as_curved_travel():
    # Clockwise half circle of radius 5 from (0, 0) to (10, 0) around
    # (5, 0).  Its upper half lies inside the rectangle.
    audit = audit_gcode(
        "G90\n"
        "G2 X10 Y0 I5 J0\n",
        Zone(0, 10, 0, 6),
    )
    assert audit.moves > 1
    assert audit.travel_in > 3 * 3.0
    assert audit.warnings == []


def test_arc_with_impossible_radius_is_incomplete():
    audit = audit_gcode("G90\nG3 X10 Y5 I0 J-5\n", ZONE)
    assert audit.truncated is True or audit.warnings


def test_flag_parameters_do_not_move():
    audit = audit_gcode("G90\nG1 X15 Y\n", ZONE)
    assert audit.truncated is False
    assert audit.end == (15.0, 0.0)


def test_fast_path_agrees_with_generic_parser(tmp_path: Path):
    lines = ["G90", "G1 X5 Y5", "G91 G1 X5 Y5", "G90", "G1 X15 Y15"]
    expected = audit_gcode("\n".join(lines) + "\n", ZONE)
    path = tmp_path / "mixed.gcode"
    path.write_text("\n".join(lines) + "\n")
    actual = audit_gcode(path, ZONE)
    assert actual.moves == expected.moves
    assert actual.end == expected.end
    assert actual.travel_total == expected.travel_total
    assert actual.travel_in == expected.travel_in
    assert actual.entries == expected.entries
