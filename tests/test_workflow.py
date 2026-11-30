"""End-to-end tests for the acquisition roll write-back workflow.

Run from the repository root with:

    .venv/bin/python -m unittest discover -s tests -v
"""

import unittest

from acquisition.model import Approval, Submission, WriteBackRecord
from acquisition.parsers import GaugeRoll
from acquisition.volume import AcquisitionVolume, ConflictError, PendingReviewError


ORIGINAL = bytes.fromhex("AA CC F0")


def build_volume():
    volume = AcquisitionVolume(ORIGINAL)
    volume.declare_substream("s1", length=2, parent_offset=0)
    volume.declare_substream("s2", length=2, parent_offset=1)
    return volume


def first_sheet():
    return Submission(
        substream_id="s1",
        payload=bytes.fromhex("AA AC"),
        parent_offset=0,
        approvals=[Approval.high_nibble(1, 0xA, source="sheet-1")],
        source="sheet-1",
    )


def second_sheet():
    return Submission(
        substream_id="s2",
        payload=bytes.fromhex("C5 F0"),
        parent_offset=1,
        approvals=[Approval.low_nibble(0, 0x5, source="sheet-2")],
        source="sheet-2",
    )


class ReassemblyTests(unittest.TestCase):
    def test_order_invariance_and_final_bytes(self):
        for order in (("s1", "s2"), ("s2", "s1")):
            volume = build_volume()
            sheets = {"s1": first_sheet(), "s2": second_sheet()}
            with self.subTest(order=order):
                for sub_id in order:
                    volume.ingest(sheets[sub_id])
                self.assertEqual(volume.commit(), bytes.fromhex("AA A5 F0"))

    def test_unapproved_echoed_bits_stay_background(self):
        volume = build_volume()
        # Low nibble of the middle byte is handed back as 0xD but not signed;
        # it must not leak into the assembled roll.
        shady = Submission(
            substream_id="s1",
            payload=bytes.fromhex("AA AD"),
            parent_offset=0,
            approvals=[Approval.high_nibble(1, 0xA, source="sheet-1")],
        )
        volume.ingest(shady)
        self.assertEqual(volume.commit(), bytes.fromhex("AA AC F0"))

    def test_full_payload_write_back_uses_runtime_handler(self):
        volume = build_volume()
        volume.ingest(first_sheet())
        # The complete substream bytes are written back, so the working roll
        # already reflects them before commit; commit still only promotes the
        # approved bits on top of the immutable original.
        self.assertEqual(volume.working_bytes(), bytes.fromhex("AA AC F0"))
        self.assertEqual(volume.original, ORIGINAL)

    def test_approval_matching_original_is_valid(self):
        volume = build_volume()
        sheet = Submission(
            substream_id="s1",
            payload=bytes.fromhex("AA CC"),
            parent_offset=0,
            approvals=[Approval.high_nibble(1, 0xC, source="sheet-original")],
        )
        entries = volume.ingest(sheet)
        self.assertEqual(len(entries), 1)
        self.assertEqual(volume.commit(), ORIGINAL)

    def test_approval_not_matching_payload_rejected(self):
        volume = build_volume()
        sheet = Submission(
            substream_id="s1",
            payload=bytes.fromhex("AA AC"),
            parent_offset=0,
            approvals=[Approval.high_nibble(1, 0xC, source="bad")],
        )
        with self.assertRaises(ValueError):
            volume.ingest(sheet)

    def test_sheet_parent_offset_must_match_declaration(self):
        volume = build_volume()
        sheet = Submission(
            substream_id="s1",
            payload=bytes.fromhex("AA AC"),
            parent_offset=2,
            approvals=[Approval.high_nibble(1, 0xA, source="sheet-1")],
        )
        with self.assertRaises(ValueError):
            volume.ingest(sheet)


class ConflictTests(unittest.TestCase):
    def test_conflicting_original_signoffs_and_reticket(self):
        volume = build_volume()
        volume.ingest(first_sheet())
        volume.ingest(second_sheet())

        third = Submission(
            substream_id="s1",
            payload=bytes.fromhex("AA CC"),
            parent_offset=0,
            approvals=[Approval.high_nibble(1, 0xC, source="sheet-3")],
            source="sheet-3",
        )
        volume.ingest(third)

        key = (1, 4, 7)
        self.assertIn(key, volume.conflicts)
        self.assertEqual(volume.conflicts[key].values, [0xA, 0xC])
        with self.assertRaises(ConflictError):
            volume.commit()

        # The original roll stays readable while the group is conflicted.
        self.assertEqual(GaugeRoll.from_bytes(volume.original).byte_at(1), 0xCC)
        original_entries = volume.entries_at(1, 4, 7)
        self.assertEqual(
            sorted(entry.field_value for entry in original_entries), [0xA, 0xC]
        )

        # Re-ticket the group, then commit.
        volume.resolve_conflict(1, 4, 7, value=0xA, source="operator")
        committed = volume.commit()
        self.assertEqual(committed, bytes.fromhex("AA A5 F0"))
        self.assertTrue(all(not entry.active for entry in original_entries))

    def test_same_position_same_value_co_accepted_with_sources(self):
        volume = build_volume()
        volume.ingest(first_sheet())
        duplicate = Submission(
            substream_id="s1",
            payload=bytes.fromhex("AA AC"),
            parent_offset=0,
            approvals=[Approval.high_nibble(1, 0xA, source="sheet-1-dup")],
            source="sheet-1-dup",
        )
        volume.ingest(duplicate)
        self.assertEqual(volume.conflicts, {})
        groups = volume.effective_approvals()
        high_group = next(
            entries
            for entries in groups
            if entries[0].key == (1, 4, 7)
        )
        self.assertEqual(
            sorted(entry.source for entry in high_group),
            ["sheet-1", "sheet-1-dup"],
        )
        self.assertEqual(volume.commit(), bytes.fromhex("AA AC F0"))


class NestedTests(unittest.TestCase):
    def test_nested_substream_resolves_true_parent_byte(self):
        volume = AcquisitionVolume(ORIGINAL)
        volume.declare_substream("outer", length=2, parent_offset=1)
        volume.declare_substream(
            "inner", length=1, parent_offset=1, nested_in="outer"
        )
        sheet = Submission(
            substream_id="inner",
            payload=b"\x0f",
            parent_offset=1,
            approvals=[Approval.whole_byte(0, 0x0F, source="nested-sheet")],
        )
        volume.ingest(sheet)
        signed = volume.signed_fields("inner")
        self.assertEqual(signed[0]["parent_byte_pos"], 2)
        self.assertEqual(signed[0]["local_byte_pos"], 0)
        self.assertEqual(volume.commit(), bytes.fromhex("AA CC 0F"))

    def test_nested_conflict_points_at_true_parent_byte(self):
        volume = AcquisitionVolume(ORIGINAL)
        volume.declare_substream("outer", length=2, parent_offset=1)
        volume.declare_substream(
            "inner", length=1, parent_offset=1, nested_in="outer"
        )
        first = Submission(
            substream_id="inner",
            payload=b"\x0f",
            parent_offset=1,
            approvals=[Approval.whole_byte(0, 0x0F, source="a")],
        )
        second = Submission(
            substream_id="inner",
            payload=b"\xf0",
            parent_offset=1,
            approvals=[Approval.whole_byte(0, 0xF0, source="b")],
        )
        volume.ingest(first)
        volume.ingest(second)
        self.assertIn((2, 0, 7), volume.conflicts)

    def test_nested_redo_of_two_sheet_scenario(self):
        # Same nibble split as the canonical scenario, but the high-nibble
        # substream is nested inside the outer view instead of being top level.
        for order in (("outer", "inner"), ("inner", "outer")):
            with self.subTest(order=order):
                volume = AcquisitionVolume(ORIGINAL)
                volume.declare_substream("outer", length=2, parent_offset=1)
                volume.declare_substream(
                    "inner", length=1, parent_offset=0, nested_in="outer"
                )
                outer_sheet = Submission(
                    substream_id="outer",
                    payload=bytes.fromhex("C5 F0"),
                    parent_offset=1,
                    approvals=[Approval.low_nibble(0, 0x5, source="outer-sheet")],
                )
                inner_sheet = Submission(
                    substream_id="inner",
                    payload=b"\xa5",
                    parent_offset=0,
                    approvals=[Approval.high_nibble(0, 0xA, source="inner-sheet")],
                )
                sheets = {"outer": outer_sheet, "inner": inner_sheet}
                for sub_id in order:
                    volume.ingest(sheets[sub_id])
                self.assertEqual(volume.commit(), bytes.fromhex("AA A5 F0"))
                self.assertEqual(
                    volume.signed_fields("inner")[0]["parent_byte_pos"], 1
                )


class BoundaryReviewTests(unittest.TestCase):
    def test_out_of_bounds_record_creates_pending_review(self):
        volume = build_volume()
        volume.ingest(first_sheet())
        volume.ingest(second_sheet())

        record = WriteBackRecord(
            record_id="wb-1",
            substream_id="s2",
            target_offset=1,
            data=b"\x00\x00",
        )
        review = volume.review_write_back_record(record)
        self.assertEqual(review.touched, [2, 3])
        self.assertEqual(review.out_of_window, [3])
        self.assertEqual(review.outside_roll, [3])
        self.assertEqual(review.preview, {2: 0x00})
        with self.assertRaises(PendingReviewError):
            volume.commit()

        volume.dismiss_review("wb-1")
        self.assertEqual(volume.commit(), bytes.fromhex("AA A5 F0"))


class ReparseViewTests(unittest.TestCase):
    def test_both_views_read_signed_values_and_positions(self):
        volume = build_volume()
        volume.ingest(first_sheet())
        volume.ingest(second_sheet())
        committed = volume.commit()

        roll = volume.reparse(committed)
        self.assertEqual(roll.byte_at(1), 0xA5)
        nibbles = roll.nibbles_at(1)
        self.assertEqual((nibbles.high, nibbles.low), (0xA, 0x5))

        s1_view = volume.open_substream_view("s1", committed)
        s2_view = volume.open_substream_view("s2", committed)
        self.assertEqual(s1_view.to_bytes(), bytes.fromhex("AA A5"))
        self.assertEqual(s2_view.to_bytes(), bytes.fromhex("A5 F0"))
        self.assertEqual(s1_view.nibbles_at(1).high, 0xA)
        self.assertEqual(s2_view.nibbles_at(0).low, 0x5)
        self.assertEqual(s2_view.parent_start, 1)


if __name__ == "__main__":
    unittest.main()
