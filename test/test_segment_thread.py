from __future__ import print_function

import unittest

from pyembroidery import (
    COLOR_CHANGE,
    JUMP,
    STITCH,
    TRIM,
    SegmentThreadAccountant,
    estimate_segment_thread,
    SEGMENT_MEASURE_DIRECT,
    SEGMENT_MEASURE_ROUTED,
    EmbPattern,
)


class TestSegmentThread(unittest.TestCase):
    def test_overlapping_segments_direct_and_routed(self):
        # First spool: needle at (0,0), move to (0,4). The next segment
        # starts by re-sending that same move, then needles at (3,4).
        first_segment = [
            (10, 0, 0, STITCH),
            (11, 0, 4, JUMP),
        ]
        next_segment = [
            (11, 0, 4, JUMP),  # overlapping original command, same evidence
            (12, 3, 4, STITCH),
        ]
        estimate = estimate_segment_thread(
            [first_segment, next_segment], initial_slot=1)

        self.assertEqual(len(estimate.lines), 1)
        line = estimate.lines[0]
        self.assertEqual(line["start_command"], 10)
        self.assertEqual(line["end_command"], 12)
        self.assertEqual(line["slot"], 1)
        self.assertEqual(line["moves"], [11])
        self.assertEqual(line["move_points"], [(0, 4)])
        self.assertTrue(line["verified"])
        self.assertEqual(line["lengths"][SEGMENT_MEASURE_DIRECT], 5.0)
        self.assertEqual(line["lengths"][SEGMENT_MEASURE_ROUTED], 7.0)
        self.assertEqual(
            estimate.get_confirmed_length(SEGMENT_MEASURE_DIRECT), 5.0)
        self.assertEqual(
            estimate.get_confirmed_length(SEGMENT_MEASURE_ROUTED), 7.0)
        self.assertEqual(estimate.pending_commands, [])

        routed = estimate_segment_thread(
            [first_segment, next_segment], initial_slot=1,
            measure=SEGMENT_MEASURE_ROUTED)
        self.assertEqual(routed.length, 7.0)
        direct = estimate_segment_thread(
            [first_segment, next_segment], initial_slot=1,
            measure=SEGMENT_MEASURE_DIRECT)
        self.assertEqual(direct.length, 5.0)

    def test_late_trim_then_confirmed_break(self):
        accountant = SegmentThreadAccountant(initial_slot=1)
        # Command 11 is deliberately absent at first.
        accountant.add_segment([
            (10, 0, 0, STITCH),
            (12, 3, 4, STITCH),
        ])
        before_trim = accountant.estimate()

        # Before the real command arrives the crossing line is not accepted.
        self.assertEqual(len(before_trim.lines), 1)
        pending_line = before_trim.lines[0]
        self.assertFalse(pending_line["verified"])
        self.assertEqual(pending_line["start_command"], 10)
        self.assertEqual(pending_line["end_command"], 12)
        self.assertEqual(pending_line["pending_commands"], [11])
        self.assertEqual(before_trim.pending_commands, [11])
        self.assertEqual(before_trim.pending_segments, [(11, 11)])
        self.assertEqual(before_trim.length, 0.0)

        # The late segment supplies the actual trim at the reserved number.
        accountant.add_segment([(11, 3, 4, TRIM)])
        # A later trim zone: its stitches must not reuse the pre-trim move.
        accountant.add_segment([
            (13, 6, 4, JUMP),
            (14, 6, 8, STITCH),
        ])
        after_trim = accountant.estimate()

        self.assertEqual(after_trim.pending_commands, [])
        self.assertEqual(len(after_trim.lines), 1)
        new_line = after_trim.lines[0]
        self.assertEqual(new_line["start_command"], 12)
        self.assertEqual(new_line["end_command"], 14)
        self.assertEqual(new_line["moves"], [13])
        self.assertTrue(new_line["verified"])
        self.assertEqual(
            new_line["lengths"][SEGMENT_MEASURE_DIRECT], 5.0)
        self.assertEqual(
            new_line["lengths"][SEGMENT_MEASURE_ROUTED], 7.0)
        self.assertEqual(after_trim.length, 5.0)

    def test_slot_change_and_conflicting_move_isolated_by_trim(self):
        # Same thread color, different material slot, registered by station.
        segments = [
            [
                (20, 0, 0, STITCH),
                (21, 0, 4, JUMP),
                (22, 3, 4, STITCH),
                (23, 3, 4, COLOR_CHANGE),
                (24, 3, 8, STITCH),
            ],
            [
                # Same move number, two incompatible pieces of evidence.
                (25, 6, 8, JUMP),
                (26, 6, 12, STITCH),
            ],
            [
                (25, 7, 8, JUMP),
                (27, 6, 12, TRIM),
                (28, 6, 16, STITCH),
                (29, 9, 16, STITCH),
            ],
        ]
        accountant = SegmentThreadAccountant(
            segments, initial_slot=1, change_slots={23: 2})
        estimate = accountant.estimate()

        self.assertEqual(estimate.pending_commands, [25])
        self.assertIn(25, estimate.conflicts)
        self.assertEqual(len(estimate.conflicts[25]), 2)

        by_span = {(line["start_command"], line["end_command"]): line
                   for line in estimate.lines}
        first_line = by_span[(20, 22)]
        self.assertTrue(first_line["verified"])
        self.assertEqual(first_line["slot"], 1)
        self.assertEqual(first_line["moves"], [21])
        self.assertEqual(
            first_line["lengths"][SEGMENT_MEASURE_DIRECT], 5.0)
        self.assertEqual(
            first_line["lengths"][SEGMENT_MEASURE_ROUTED], 7.0)

        conflicting_line = by_span[(24, 26)]
        self.assertFalse(conflicting_line["verified"])
        self.assertEqual(conflicting_line["slot"], 2)
        self.assertEqual(conflicting_line["pending_commands"], [25])

        # The part after the confirmed trim is untouched by the conflict.
        later_line = by_span[(28, 29)]
        self.assertTrue(later_line["verified"])
        self.assertEqual(later_line["slot"], 2)
        self.assertEqual(
            later_line["lengths"][SEGMENT_MEASURE_DIRECT], 3.0)

        confirmed = estimate.get_confirmed_length(SEGMENT_MEASURE_DIRECT)
        self.assertEqual(confirmed, 5.0 + 3.0)
        confirmed_routed = estimate.get_confirmed_length(
            SEGMENT_MEASURE_ROUTED)
        self.assertEqual(confirmed_routed, 7.0 + 3.0)

        # Per-spool confirmed totals keep the two slots separate.
        self.assertEqual(
            estimate.get_slot_length(1, SEGMENT_MEASURE_DIRECT), 5.0)
        self.assertEqual(
            estimate.get_slot_length(1, SEGMENT_MEASURE_ROUTED), 7.0)
        self.assertEqual(
            estimate.get_slot_length(2, SEGMENT_MEASURE_DIRECT), 3.0)
        self.assertEqual(
            estimate.get_slot_length(2, SEGMENT_MEASURE_ROUTED), 3.0)

    def test_register_change_slot_after_reporting(self):
        accountant = SegmentThreadAccountant(initial_slot=1)
        accountant.add_segment([
            (30, 0, 0, STITCH),
            (31, 0, 3, STITCH),
            (32, 0, 3, COLOR_CHANGE),
            (33, 0, 8, STITCH),
            (34, 0, 10, STITCH),
        ])
        unregistered = accountant.estimate()
        self.assertEqual({line["slot"] for line in unregistered.lines},
                         {1, None})

        accountant.register_change_slot(32, 4)
        registered = accountant.estimate()
        slots = {line["slot"] for line in registered.lines}
        self.assertEqual(slots, {1, 4})
        self.assertEqual(registered.get_confirmed_length(), 5.0)

    def test_identical_overlap_counts_once(self):
        accountant = SegmentThreadAccountant(initial_slot=1)
        accountant.add_segment([(40, 0, 0, STITCH), (41, 0, 4, JUMP)])
        accountant.add_segment([
            (41, 0, 4, JUMP),
            (41, 0, 4, JUMP),
            (42, 3, 4, STITCH),
        ])
        estimate = accountant.estimate()
        self.assertEqual(estimate.pending_commands, [])
        self.assertEqual(len(estimate.lines), 1)
        self.assertEqual(estimate.lines[0]["moves"], [41])

    def test_invalid_measure_rejected(self):
        accountant = SegmentThreadAccountant(initial_slot=1)
        with self.assertRaises(ValueError):
            accountant.estimate("curved")

    def test_pattern_entry_point(self):
        pattern = EmbPattern()
        estimate = pattern.estimate_segment_thread(
            [[(50, 0, 0, STITCH), (51, 0, 3, STITCH)]],
            initial_slot=7)
        self.assertEqual(estimate.length, 3.0)
        self.assertEqual(estimate.lines[0]["slot"], 7)


if __name__ == "__main__":
    unittest.main()
