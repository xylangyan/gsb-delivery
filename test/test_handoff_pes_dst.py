from __future__ import print_function

import unittest

from pyembroidery import *
from test.pattern_for_tests import *


def action_ledger(pattern):
    """Approved-action ledger of a pattern.

    Real needle-downs, trims and spool changes are recorded in order.
    Consecutive jump records are one jump event, however many segments
    a machine format needed to store the distance.
    """
    ledger = []
    i = 0
    stitches = pattern.stitches
    while i < len(stitches):
        stitch = stitches[i]
        command = stitch[2] & COMMAND_MASK
        if command == JUMP:
            last_jump = stitch
            i += 1
            while i < len(stitches) and (stitches[i][2] & COMMAND_MASK) == JUMP:
                last_jump = stitches[i]
                i += 1
            ledger.append((JUMP, last_jump[0], last_jump[1]))
            continue
        if command == STITCH or command == TRIM or command == COLOR_CHANGE:
            ledger.append((command, stitch[0], stitch[1]))
        i += 1
    return ledger


def get_handoff_pattern():
    """One design, two pieces. The second piece shows the same color as the
    first but must sew from a different material number."""
    pattern = EmbPattern()
    thread_a = EmbThread("red")
    thread_a.catalog_number = "A100"
    thread_a.description = "Red Rayon 40"
    thread_b = EmbThread("red")
    thread_b.catalog_number = "B200"
    pattern.add_thread(thread_a)
    pattern.add_thread(thread_b)
    for point in [(0, 0), (0, 100), (100, 100), (100, 0), (0, 0)]:
        pattern.add_stitch_absolute(STITCH, *point)
    pattern.trim()
    pattern.add_stitch_absolute(JUMP, 500, 500)
    pattern.color_change()
    for point in [(500, 500), (500, 600), (600, 600), (600, 500), (500, 500)]:
        pattern.add_stitch_absolute(STITCH, *point)
    pattern.end()
    return pattern


class TestHandoffPesDst(unittest.TestCase):

    def test_coissued_files_give_same_actions_and_materials(self):
        """PES 6 and DST handoffs of one design reopen to the same
        approved actions and the same traceable materials."""
        file1 = "handoff.pes"
        file2 = "handoff.dst"
        pattern = get_handoff_pattern()
        write_pes(pattern, file1, {"version": 6})
        write_dst(pattern, file2, {"version": "extended"})

        pes_pattern = read_pes(file1)
        dst_pattern = read_dst(file2)

        self.assertIsNotNone(pes_pattern)
        self.assertIsNotNone(dst_pattern)
        # Real needle-downs, trims and spool changes survive both handoffs.
        self.assertEqual(pes_pattern.count_stitch_commands(STITCH), 10)
        self.assertEqual(dst_pattern.count_stitch_commands(STITCH), 10)
        self.assertEqual(pes_pattern.count_stitch_commands(TRIM), 1)
        self.assertEqual(dst_pattern.count_stitch_commands(TRIM), 1)
        self.assertEqual(pes_pattern.count_stitch_commands(COLOR_CHANGE), 1)
        self.assertEqual(dst_pattern.count_stitch_commands(COLOR_CHANGE), 1)
        # Split segments are still one jump; both files give the same ledger.
        self.assertEqual(action_ledger(pes_pattern), action_ledger(dst_pattern))
        # The custody record traces to the specific materials.
        self.assertEqual(pes_pattern.threadlist, dst_pattern.threadlist)
        self.assertEqual(
            [t.catalog_number for t in pes_pattern.threadlist], ["A100", "B200"]
        )
        self.assertEqual(
            [t.catalog_number for t in dst_pattern.threadlist], ["A100", "B200"]
        )
        # Piece by piece reconciliation of the signed regions.
        pes_blocks = list(pes_pattern.get_as_colorblocks())
        dst_blocks = list(dst_pattern.get_as_colorblocks())
        self.assertEqual(len(pes_blocks), 2)
        self.assertEqual(len(dst_blocks), 2)
        for (pes_block, pes_thread), (dst_block, dst_thread) in zip(
            pes_blocks, dst_blocks
        ):
            self.assertEqual(pes_thread, dst_thread)
            pes_sewn = [s[:2] for s in pes_block if s[2] & COMMAND_MASK == STITCH]
            dst_sewn = [s[:2] for s in dst_block if s[2] & COMMAND_MASK == STITCH]
            self.assertEqual(pes_sewn, dst_sewn)
        self.addCleanup(os.remove, file1)
        self.addCleanup(os.remove, file2)

    def test_same_point_actions_keep_their_order(self):
        """Two actions at one point reopen in their actual order."""
        file1 = "handoff_order.pes"
        file2 = "handoff_order.dst"
        pattern = get_handoff_pattern()
        write_pes(pattern, file1, {"version": 6})
        write_dst(pattern, file2, {"version": "extended"})
        for reread in (read_pes(file1), read_dst(file2)):
            ledger = action_ledger(reread)
            trim_index = ledger.index((TRIM, 0, 0))
            change_index = ledger.index((COLOR_CHANGE, 500, 500))
            self.assertLess(trim_index, change_index)
            self.assertEqual(ledger[trim_index + 1], (JUMP, 500, 500))
        self.addCleanup(os.remove, file1)
        self.addCleanup(os.remove, file2)

    def test_unapproved_actions_are_not_recorded(self):
        """A jump is not written down as needle work, and no trim appears
        in the handoff that the signed piece never approved."""
        file1 = "handoff_clean.pes"
        pattern = EmbPattern()
        pattern.add_thread("red")
        pattern.add_thread("blue")
        for point in [(0, 0), (0, 100), (100, 100), (100, 0), (0, 0)]:
            pattern.add_stitch_absolute(STITCH, *point)
        pattern.add_stitch_absolute(JUMP, 500, 500)
        pattern.color_change()
        for point in [(500, 500), (500, 600), (600, 600), (600, 500), (500, 500)]:
            pattern.add_stitch_absolute(STITCH, *point)
        pattern.end()
        write_pes(pattern, file1, {"version": 6})
        reread = read_pes(file1)
        self.assertEqual(reread.count_stitch_commands(STITCH), 10)
        self.assertEqual(reread.count_stitch_commands(TRIM), 0)
        self.assertEqual(reread.count_stitch_commands(JUMP), 1)
        self.assertEqual(reread.count_stitch_commands(COLOR_CHANGE), 1)
        self.addCleanup(os.remove, file1)

    def test_split_jump_segments_stay_one_jump(self):
        """The formats may store a long jump in different segment counts;
        the segments still merge back into a single jump event."""
        file1 = "handoff_jump.pes"
        file2 = "handoff_jump.dst"
        pattern = EmbPattern()
        pattern.add_thread("red")
        for point in [(0, 0), (0, 100), (100, 100), (100, 0), (0, 0)]:
            pattern.add_stitch_absolute(STITCH, *point)
        pattern.trim()
        pattern.add_stitch_absolute(JUMP, 2000, 2000)
        for point in [(2000, 2000), (2000, 2100), (2100, 2100)]:
            pattern.add_stitch_absolute(STITCH, *point)
        pattern.trim()
        pattern.add_stitch_absolute(JUMP, 4000, 2000)
        for point in [(4000, 2000), (4000, 2100)]:
            pattern.add_stitch_absolute(STITCH, *point)
        pattern.end()
        write_pes(pattern, file1, {"version": 6})
        write_dst(pattern, file2, {"version": "extended"})
        pes_pattern = read_pes(file1)
        dst_pattern = read_dst(file2)
        self.assertNotEqual(
            pes_pattern.count_stitch_commands(JUMP),
            dst_pattern.count_stitch_commands(JUMP),
        )
        for reread in (pes_pattern, dst_pattern):
            merged = reread.get_pattern_merge_jumps()
            self.assertEqual(merged.count_stitch_commands(JUMP), 0)
            self.assertEqual(merged.count_stitch_commands(STITCH_BREAK), 2)
            breaks = list(merged.get_match_commands(STITCH_BREAK))
            self.assertEqual(breaks[0][:2], [2000, 2000])
            self.assertEqual(breaks[1][:2], [4000, 2000])
        self.addCleanup(os.remove, file1)
        self.addCleanup(os.remove, file2)

    def test_merge_jumps_keeps_later_runs(self):
        """Every jump run merges to one jump event; later runs are kept."""
        pattern = EmbPattern()
        pattern.add_thread("red")
        for point in [(0, 0), (0, 100)]:
            pattern.add_stitch_absolute(STITCH, *point)
        for point in [(100, 100), (200, 200), (300, 300)]:
            pattern.add_stitch_absolute(JUMP, *point)
        for point in [(300, 300), (300, 400)]:
            pattern.add_stitch_absolute(STITCH, *point)
        for point in [(400, 400), (500, 500)]:
            pattern.add_stitch_absolute(JUMP, *point)
        pattern.add_stitch_absolute(STITCH, 500, 500)
        pattern.end()
        merged = pattern.get_pattern_merge_jumps()
        self.assertEqual(merged.count_stitch_commands(JUMP), 0)
        self.assertEqual(merged.count_stitch_commands(STITCH_BREAK), 2)
        breaks = list(merged.get_match_commands(STITCH_BREAK))
        self.assertEqual(breaks[0][:2], [300, 300])
        self.assertEqual(breaks[1][:2], [500, 500])

    def test_patch_to_signed_piece_is_local(self):
        """Patching a signed piece only moves the connected seam and the
        handoff range it affects; other signed pieces still reconcile."""
        base = EmbPattern()
        thread_a = EmbThread("red")
        thread_a.catalog_number = "A100"
        thread_b = EmbThread("blue")
        thread_b.catalog_number = "B200"
        base.add_thread(thread_a)
        base.add_thread(thread_b)
        for point in [(0, 0), (0, 100), (100, 100), (100, 0), (0, 0)]:
            base.add_stitch_absolute(STITCH, *point)
        base.color_change()
        for point in [(0, 0), (0, 50), (50, 50), (50, 0), (0, 0)]:
            base.add_stitch_absolute(STITCH, *point)
        base.end()
        signed_blocks = [list(block) for block, thread in base.get_as_colorblocks()]

        piece = EmbPattern()
        thread_c = EmbThread("red")
        thread_c.catalog_number = "B200"
        piece.add_thread(thread_c)
        for point in [(200, 0), (200, 100), (300, 100), (300, 0), (200, 0)]:
            piece.add_stitch_absolute(STITCH, *point)
        piece.end()

        base.add_pattern(piece, sx=-1, sy=1)
        # The flip to the reverse side is recorded.
        self.assertEqual(
            base.count_stitch_commands(MATRIX_SCALE), 1
        )
        # Same color but a different material number: a spool change is due.
        self.assertEqual(base.count_stitch_commands(COLOR_CHANGE), 2)
        self.assertEqual(len(base.threadlist), 3)
        # The first signed piece reconciles exactly as before.
        after_blocks = [list(block) for block, thread in base.get_as_colorblocks()]
        self.assertEqual(after_blocks[0], signed_blocks[0])
        sewn_before = [
            s for s in signed_blocks[1] if s[2] & COMMAND_MASK == STITCH
        ]
        sewn_after = [
            s for s in after_blocks[1] if s[2] & COMMAND_MASK == STITCH
        ]
        self.assertEqual(sewn_after[: len(sewn_before)], sewn_before)

    def test_add_pattern_scale_with_only_sy(self):
        """A flip given only through sy is applied, not dropped."""
        base = EmbPattern()
        base.add_thread("red")
        for point in [(0, 0), (0, 100), (100, 100)]:
            base.add_stitch_absolute(STITCH, *point)
        base.end()
        piece = EmbPattern()
        piece.add_thread("blue")
        for point in [(200, 0), (200, 100)]:
            piece.add_stitch_absolute(STITCH, *point)
        base.add_pattern(piece, sy=-1)
        self.assertEqual(base.count_stitch_commands(MATRIX_SCALE), 1)
        scale_commands = list(base.get_match_commands(MATRIX_SCALE))
        self.assertEqual(scale_commands[0][1], -1)

    def test_continuing_spool_does_not_change(self):
        """When the previous spool actually continues, no spool change
        is recorded for the appended piece."""
        thread = EmbThread("red")
        thread.catalog_number = "A100"
        base = EmbPattern()
        base.add_thread(thread)
        for point in [(0, 0), (0, 100), (100, 100)]:
            base.add_stitch_absolute(STITCH, *point)
        base.end()
        piece = EmbPattern()
        piece.add_thread(thread)
        for point in [(300, 0), (300, 100)]:
            piece.add_stitch_absolute(STITCH, *point)
        base.add_pattern(piece)
        self.assertEqual(base.count_stitch_commands(COLOR_CHANGE), 0)
        self.assertEqual(len(base.threadlist), 1)

    def test_local_delivery_preview(self):
        """The work order renders its sample delivery preview locally."""
        file1 = "handoff_preview.png"
        pattern = get_handoff_pattern()
        write_png(pattern, file1)
        self.assertTrue(os.path.getsize(file1) > 0)
        self.addCleanup(os.remove, file1)
