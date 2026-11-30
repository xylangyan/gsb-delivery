from __future__ import print_function

import os
import unittest

from pyembroidery import STITCH, JUMP, TRIM, COMMAND_MASK, read_dst, read_exp

from hoop_split.frame_split import (
    Grid,
    Hoop,
    SpliceConflict,
    contiguous_ranges,
    split_design,
    verify_round_trip,
    local_coordinates,
)
from hoop_split.demo_run import (
    build_design,
    build_hoops,
    index_of_last_second_motif_stitch,
)


def stitches_of(command_set, pattern):
    return [
        (s[0], s[1])
        for s in pattern.stitches
        if (s[2] & COMMAND_MASK) in command_set
    ]


class TestHoopSplit(unittest.TestCase):
    def setUp(self):
        self.pattern = build_design()
        self.completed_up_to = index_of_last_second_motif_stitch(
            self.pattern
        )
        self.old_hoop, self.new_hoop = build_hoops()

    def test_each_source_index_penetrated_once(self):
        segments, ledger = split_design(
            self.pattern, self.old_hoop, self.new_hoop,
            self.completed_up_to,
        )
        owners = {}
        for row in ledger["emissions"]:
            if not row["penetration"]:
                continue
            self.assertNotIn(
                row["source_index"], owners,
                "source index sewn twice",
            )
            owners[row["source_index"]] = row["hoop"]
        total_penetrations = sum(
            1
            for s in self.pattern.stitches
            if (s[2] & COMMAND_MASK) == STITCH
        )
        self.assertEqual(len(owners), total_penetrations)

    def test_leaf_returning_inside_old_hoop_is_kept(self):
        # The two leaf points geometrically inside the small hoop are still
        # pending, so they must remain real stitches on the new hoop rather
        # than being deleted by coordinate.
        segments, ledger = split_design(
            self.pattern, self.old_hoop, self.new_hoop,
            self.completed_up_to,
        )
        back = segments[self.new_hoop.name]
        back_points = stitches_of({STITCH}, back)
        self.assertIn((70, 80), back_points)
        self.assertIn((60, 100), back_points)
        self.assertNotIn((70, 80), stitches_of({STITCH},
                                               segments[self.old_hoop.name]))

    def test_pending_stitch_order_preserved(self):
        segments, ledger = split_design(
            self.pattern, self.old_hoop, self.new_hoop,
            self.completed_up_to,
        )
        pending_indices = [
            row["source_index"]
            for row in ledger["emissions"]
            if row["penetration"]
            and row["hoop"] == self.new_hoop.name
        ]
        self.assertEqual(
            pending_indices, sorted(pending_indices)
        )
        self.assertEqual(
            pending_indices,
            list(range(self.completed_up_to + 1,
                       self.completed_up_to + 1 + len(pending_indices))),
        )

    def test_completed_anchor_is_only_a_jump_on_new_hoop(self):
        segments, ledger = split_design(
            self.pattern, self.old_hoop, self.new_hoop,
            self.completed_up_to,
        )
        back = segments[self.new_hoop.name]
        anchor_index = ledger["splice"]["anchor_source_index"]
        anchor_rows = [
            row for row in ledger["emissions"]
            if row["source_index"] == anchor_index
        ]
        self.assertEqual(
            {(row["hoop"], row["emitted_command"], row["penetration"])
             for row in anchor_rows},
            {
                (self.old_hoop.name, "STITCH", True),
                (self.new_hoop.name, "JUMP", False),
            },
        )
        # Everything before the first real back-segment stitch is a
        # repositioning command (TRIM then empty JUMP), never a needle drop.
        first_stitch = next(
            i for i, s in enumerate(back.stitches)
            if (s[2] & COMMAND_MASK) == STITCH
        )
        self.assertGreaterEqual(first_stitch, 2)
        for stitch in back.stitches[:first_stitch]:
            self.assertIn(
                stitch[2] & COMMAND_MASK, (JUMP, TRIM)
            )

    def test_round_trip_report_ok(self):
        segments, ledger = split_design(
            self.pattern, self.old_hoop, self.new_hoop,
            self.completed_up_to,
        )
        report = verify_round_trip(
            segments, [self.old_hoop, self.new_hoop], ledger
        )
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(
            report["per_hoop"][self.new_hoop.name]["reread_penetrations"],
            5,
        )

    def test_written_files_reread_with_real_readers(self):
        segments, ledger = split_design(
            self.pattern, self.old_hoop, self.new_hoop,
            self.completed_up_to,
        )
        from hoop_split.frame_split import write_segments

        outdir = "hoop_split_test_out"
        written, _ = write_segments(
            segments, [self.old_hoop, self.new_hoop], ledger, outdir,
        )
        self.addCleanup(self._cleanup, outdir)
        files = sorted(os.path.basename(p) for p in written)
        self.assertIn("segment_small_frame.dst", files)
        self.assertIn("segment_large_frame.exp", files)
        reread_dst = read_dst(
            os.path.join(outdir, "segment_small_frame.dst")
        )
        reread_exp = read_exp(
            os.path.join(outdir, "segment_large_frame.exp")
        )
        self.assertEqual(
            reread_dst.count_stitch_commands(STITCH), 12
        )
        self.assertEqual(
            reread_exp.count_stitch_commands(STITCH), 5
        )

    def _cleanup(self, outdir):
        for name in os.listdir(outdir):
            os.remove(os.path.join(outdir, name))
        os.rmdir(outdir)

    def test_anchor_grid_snap_moves_only_the_jump(self):
        coarse = Hoop(
            name="large_coarse",
            output_format="exp",
            local_rect=(0, 0, 200, 150),
            allowed_datums=[(0, 0)],
            grid=Grid(2.0),
        )
        self.pattern.stitches[self.completed_up_to][0] = 93
        segments, ledger = split_design(
            self.pattern, self.old_hoop, coarse, self.completed_up_to,
        )
        splice = ledger["splice"]
        self.assertEqual(
            splice["anchor_original_global_point"], [93.0, 45.0]
        )
        emitted = splice["anchor_emitted_global_point"]
        self.assertTrue(coarse.grid.on_grid(emitted[0], emitted[1]))
        # Every pending needle point keeps its exact original coordinate.
        for row in ledger["emissions"]:
            if row["penetration"] and row["hoop"] == coarse.name:
                source = self.pattern.stitches[row["source_index"]]
                self.assertEqual(
                    (row["global_x"], row["global_y"]),
                    (source[0], source[1]),
                )

    def test_infeasible_mount_reports_minimal_resew_range(self):
        cramped = Hoop(
            name="cramped",
            output_format="exp",
            local_rect=(0, 0, 140, 150),
            allowed_datums=[(0, 0), (20, 0)],
            grid=Grid(1.0),
        )
        with self.assertRaises(SpliceConflict) as context:
            split_design(
                self.pattern, self.old_hoop, cramped,
                self.completed_up_to,
            )
        kinds = [c["kind"] for c in context.exception.conflicts]
        self.assertIn("back_hoop_infeasible", kinds)
        back_conflict = next(
            c for c in context.exception.conflicts
            if c["kind"] == "back_hoop_infeasible"
        )
        self.assertEqual(
            back_conflict["minimal_resew_ranges"], [[14, 15]]
        )

    def test_off_grid_pending_needle_is_a_conflict(self):
        coarse = Hoop(
            name="step2",
            output_format="exp",
            local_rect=(0, 0, 200, 150),
            allowed_datums=[(0, 0)],
            grid=Grid(2.0),
        )
        first_pending = self.completed_up_to + 1
        self.pattern.stitches[first_pending][0] = 81
        with self.assertRaises(SpliceConflict) as context:
            split_design(
                self.pattern, self.old_hoop, coarse,
                self.completed_up_to,
            )
        back_conflict = next(
            c for c in context.exception.conflicts
            if c["kind"] == "back_hoop_infeasible"
        )
        self.assertEqual(
            back_conflict["conflict_stitch_indices"], [first_pending]
        )
        self.assertEqual(
            back_conflict["minimal_resew_ranges"],
            [[first_pending, first_pending]],
        )

    def test_same_coordinate_different_indices_is_not_double_sew(self):
        # A pending leaf point returns to an already-sewn coordinate.
        anchor_index = self.completed_up_to
        ax = self.pattern.stitches[anchor_index][0]
        ay = self.pattern.stitches[anchor_index][1]
        first_pending = self.completed_up_to + 1
        self.pattern.stitches[first_pending][0] = ax
        self.pattern.stitches[first_pending][1] = ay

        segments, ledger = split_design(
            self.pattern, self.old_hoop, self.new_hoop,
            self.completed_up_to,
        )
        report = verify_round_trip(
            segments, [self.old_hoop, self.new_hoop], ledger
        )
        self.assertTrue(report["ok"], report["errors"])
        penetrating = [
            row for row in ledger["emissions"] if row["penetration"]
        ]
        indices = {row["source_index"] for row in penetrating}
        self.assertEqual(len(indices), len(penetrating))

    def test_pending_jump_outside_hoop_is_flagged_without_resew(self):
        # Add a pending empty jump whose target leaves every allowed rect;
        # all real needle points still fit, so no physical re-sew range is
        # produced, but the datum must be rejected.
        from pyembroidery import JUMP as JUMP_CMD

        self.pattern.stitches.insert(
            self.completed_up_to + 1, [300, 200, JUMP_CMD]
        )
        with self.assertRaises(SpliceConflict) as context:
            split_design(
                self.pattern, self.old_hoop, self.new_hoop,
                self.completed_up_to,
            )
        back_conflict = next(
            c for c in context.exception.conflicts
            if c["kind"] == "back_hoop_infeasible"
        )
        jump_index = self.completed_up_to + 1
        self.assertIn(jump_index, back_conflict["conflict_jump_indices"])
        self.assertEqual(back_conflict["minimal_resew_ranges"], [])

    def test_no_anchor_even_when_pending_points_fit(self):
        # The rect covers every pending leaf point (y in 60..100) but starts
        # below all completed front points (y <= 45), so no completed anchor
        # can be reached inside it even though all needle points fit.
        displaced = Hoop(
            name="displaced",
            output_format="exp",
            local_rect=(0, 55, 200, 200),
            allowed_datums=[(0, 0)],
            grid=Grid(1.0),
        )
        with self.assertRaises(SpliceConflict) as context:
            split_design(
                self.pattern, self.old_hoop, displaced,
                self.completed_up_to,
            )
        kinds = [c["kind"] for c in context.exception.conflicts]
        self.assertIn("no_shared_anchor", kinds)

    def test_contiguous_ranges_helper(self):
        self.assertEqual(contiguous_ranges([]), [])
        self.assertEqual(contiguous_ranges([3]), [[3, 3]])
        self.assertEqual(
            contiguous_ranges([1, 2, 3, 7, 8, 11]),
            [[1, 3], [7, 8], [11, 11]],
        )

    def test_local_coordinates_apply_datum(self):
        segments, ledger = split_design(
            self.pattern, self.old_hoop, self.new_hoop,
            self.completed_up_to,
        )
        datum = (10.0, -5.0)
        local = local_coordinates(
            segments[self.new_hoop.name], datum
        )
        for global_stitch, local_stitch in zip(
            segments[self.new_hoop.name].stitches, local.stitches
        ):
            self.assertAlmostEqual(
                local_stitch[0], global_stitch[0] - datum[0]
            )
            self.assertAlmostEqual(
                local_stitch[1], global_stitch[1] - datum[1]
            )


if __name__ == "__main__":
    unittest.main()
