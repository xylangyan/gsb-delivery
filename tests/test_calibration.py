# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2021 Taneli Hukkinen
# Licensed to PSF under a Contributor Agreement.

import datetime
import unittest

import tomli
from tomli.calibration import (
    CalibrationOrder,
    Cabinet,
    FamilyBatch,
    SlotPlan,
    Window,
    format_instant,
    plan_from_document,
    solve_common_origin,
)
from tomli._precise import PreciseTimestampError


NS = 10**9
ORIGIN_TEXT = "1979-05-27T07:32:00Z"


class TestPreciseReader(unittest.TestCase):
    def test_default_reader_is_unchanged(self):
        doc = tomli.loads("a = 1979-05-27T07:32:00.123456789Z")
        self.assertIs(type(doc["a"]), datetime.datetime)
        self.assertEqual(doc["a"].microsecond, 123456)

    def test_sub_microsecond_values_differ(self):
        doc = tomli.loads_precise(
            "a = 1979-05-27T07:32:00.1234567Z\n"
            "b = 1979-05-27T07:32:00.1234568Z\n"
        )
        self.assertEqual(doc.data["a"].to_datetime(), doc.data["b"].to_datetime())
        self.assertNotEqual(
            doc.data["a"].epoch_nanoseconds, doc.data["b"].epoch_nanoseconds
        )

    def test_eighteen_fraction_digits(self):
        doc = tomli.loads_precise("a = 1979-05-27T07:32:00.000000000000000001Z")
        self.assertEqual(doc.data["a"].attoseconds, 1)
        self.assertEqual(
            doc.token("a"), "1979-05-27T07:32:00.000000000000000001Z"
        )

    def test_more_than_eighteen_digits_rejected(self):
        with self.assertRaises(tomli.TOMLDecodeError):
            tomli.loads_precise("a = 1979-05-27T07:32:00.0000000000000000001Z")

    def test_offset_is_applied(self):
        doc = tomli.loads_precise(
            "a = 1979-05-27T07:32:00.0000001Z\n"
            "b = 1979-05-27T08:32:00.0000001+01:00\n"
        )
        self.assertEqual(
            doc.data["a"].epoch_nanoseconds, doc.data["b"].epoch_nanoseconds
        )

    def test_quoted_timestamp_stays_string(self):
        doc = tomli.loads_precise(
            'basic = "1979-05-27T07:32:00Z"\n'
            "literal = '1979-05-27T07:32:00Z'\n"
        )
        self.assertIs(type(doc.data["basic"]), str)
        self.assertIs(type(doc.data["literal"]), str)

    def test_source_positions_and_crlf(self):
        doc = tomli.loads_precise('a = "é"\r\nb = 1979-05-27T07:32:00Z\r\n')
        located = doc.get_location("b")
        self.assertEqual(doc.byte_slice("b"), b"1979-05-27T07:32:00Z")
        self.assertEqual(located.span.line, 2)
        self.assertEqual(doc.token("b"), "1979-05-27T07:32:00Z")

    def test_cross_midnight_bytes(self):
        text = (
            "start = 1979-05-27T23:59:59.999999999Z\n"
            "end = 1979-05-28T00:00:00.000000001Z\n"
        )
        doc = tomli.loads_precise(text)
        self.assertEqual(doc.data["start"].to_datetime().day, 27)
        self.assertEqual(doc.data["end"].to_datetime().day, 28)
        self.assertEqual(
            doc.data["end"].epoch_nanoseconds
            - doc.data["start"].epoch_nanoseconds,
            2,
        )
        self.assertTrue(doc.byte_slice("end").endswith(b"000000001Z"))
        self.assertEqual(doc.get_location("end").span.line, 2)

    def test_hook_without_positions(self):
        from tomli._precise import parse_precise_datetime

        parsed = tomli.loads(
            "a = 1979-05-27T07:32:00.000000000000000001Z",
            parse_datetime=parse_precise_datetime,
        )
        self.assertIsInstance(parsed["a"], tomli.PreciseDateTime)


class TestOrdersAndSlots(unittest.TestCase):
    def setUp(self):
        origin = tomli.loads_precise(f"o = {ORIGIN_TEXT}").data["o"]
        self.origin = origin

    def make(self, start_ns, end_ns, order_id, priority=0, source_index=0):
        base = self.origin.epoch_attoseconds // NS
        return CalibrationOrder(
            order_id,
            base + start_ns,
            base + end_ns,
            unit="nanoseconds",
            priority=priority,
            source_index=source_index,
        )

    def test_half_open_window(self):
        a = self.make(100, 500, "A")
        b = self.make(400, 700, "B", priority=1, source_index=1)
        plan = SlotPlan([a, b], self.origin, 100)
        ranges = [(r.first_slot, r.end_slot, r.winner.id) for r in plan.ranges()]
        self.assertEqual(ranges, [(1, 4, "A"), (4, 7, "B")])
        self.assertIsNone(plan.at(7).winner)
        self.assertEqual(plan.at(0).winner, None)
        self.assertEqual(plan.at(1).winner.id, "A")
        self.assertEqual(plan.at(3).winner.id, "A")
        self.assertEqual(plan.at(4).winner.id, "B")

    def test_start_is_inclusive(self):
        a = self.make(100, 500, "A")
        plan = SlotPlan([a], self.origin, 100)
        self.assertEqual(plan.at(1).winner.id, "A")
        self.assertIsNone(plan.at(0).winner)
        self.assertIsNone(plan.at(5).winner)

    def test_start_at_401_gives_slot_four_to_a(self):
        a = self.make(100, 500, "A")
        b = self.make(401, 700, "B", priority=1, source_index=1)
        plan = SlotPlan([a, b], self.origin, 100)
        self.assertEqual(plan.at(4).winner.id, "A")
        self.assertEqual(
            [r.winner.id for r in plan.ranges()], ["A", "B"]
        )
        self.assertEqual(
            [(r.first_slot, r.end_slot) for r in plan.ranges()],
            [(1, 5), (5, 7)],
        )

    def test_priority_then_source_order(self):
        a = self.make(100, 500, "A", priority=0, source_index=0)
        b = self.make(100, 500, "B", priority=0, source_index=1)
        plan = SlotPlan([a, b], self.origin, 100)
        self.assertEqual(plan.at(1).winner.id, "A")
        self.assertEqual(
            [alt.order_id for alt in plan.at(1).alternatives], ["B"]
        )

        c = self.make(100, 500, "C", priority=1, source_index=2)
        plan = SlotPlan([a, b, c], self.origin, 100)
        self.assertEqual(plan.at(1).winner.id, "C")
        self.assertEqual(
            [alt.order_id for alt in plan.at(1).alternatives], ["A", "B"]
        )

    def test_nanoseconds_agree_with_attoseconds(self):
        a = self.make(100, 500, "A")
        plan = SlotPlan([a], self.origin, 100)
        self.assertEqual(plan.at(1).instant.epoch_nanoseconds % NS, 100)

    def test_family_batch_relative_windows(self):
        plan = SlotPlan(
            [FamilyBatch("A", 100, 500).to_order()],
            0,
            100,
            unit="nanoseconds",
            relative=True,
        )
        self.assertEqual(plan.at(1).winner.id, "A")
        self.assertIsNone(plan.at(0).winner)

    def test_lazy_checkpoint_resume(self):
        a = self.make(0, 10**12, "A")
        b = self.make(10**11, 10**12, "B", priority=1, source_index=1)
        plan = SlotPlan([a, b], self.origin, 100)
        first = next(plan.ranges(limit=1))
        second = next(plan.ranges(checkpoint=first.checkpoint, limit=1))
        self.assertEqual(first.checkpoint, second.first_slot)
        self.assertEqual(first.slot_count, 10**9)

    def test_billions_of_slots_are_not_materialized(self):
        a = self.make(0, 10**12, "A")
        plan = SlotPlan([a], self.origin, 100)
        ranges = list(plan.ranges(limit=1))
        self.assertEqual(ranges[0].slot_count, 10**10)
        self.assertEqual(plan.count_slots(), 10**10)

    def test_point_query_by_instant(self):
        a = self.make(100, 500, "A")
        plan = SlotPlan([a], self.origin, 100)
        target = self.make(200, 300, "probe").start
        self.assertEqual(plan.at_instant(target).slot, 2)


class TestCabinets(unittest.TestCase):
    def test_co_signed_origin(self):
        window = Window.from_nanoseconds(12.1, 13.1)
        jia = Cabinet("甲", 4, window)
        yi = Cabinet("乙", 6, window)
        solution = solve_common_origin(
            [jia, yi], origin_start=0, origin_end=12
        )
        jia_origins = solution.candidate_origins("甲")
        yi_origins = solution.candidate_origins("乙")
        self.assertEqual([origin // NS for origin in jia_origins], [1, 5, 9])
        self.assertEqual([origin // NS for origin in yi_origins], [1, 7])
        self.assertEqual([origin // NS for origin in solution.common_origins], [1])
        self.assertTrue(solution.can_cosign)
        origin = solution.origin
        self.assertEqual(jia.match(origin).slot, 3)
        self.assertEqual(yi.match(origin).slot, 2)

    def test_shifted_window_does_not_co_sign(self):
        first = Window.from_nanoseconds(12.1, 13.1)
        second = Window.from_nanoseconds(13.1, 14.1)
        jia = Cabinet("甲", 4, first)
        yi = Cabinet("乙", 6, second)
        solution = solve_common_origin(
            [jia, yi], origin_start=0, origin_end=12
        )
        self.assertEqual(
            [origin // NS for origin in solution.candidate_origins("乙")],
            [2, 8],
        )
        self.assertEqual(solution.common_origins, ())
        self.assertFalse(solution.can_cosign)

    def test_wide_origin_permit_is_lazy(self):
        window = Window.from_nanoseconds(12.1, 13.1)
        solution = solve_common_origin(
            [Cabinet("甲", 4, window), Cabinet("乙", 6, window)],
            origin_start=0,
            origin_end=10**13,
        )
        self.assertEqual(solution.count(), 833333333334)
        first = next(solution.ranges(limit=1))
        self.assertEqual(first.count, 1)
        self.assertEqual(first.checkpoint, 2)


class TestPreciseDocumentSpans(unittest.TestCase):
    def test_values_carry_their_own_span(self):
        doc = tomli.loads_precise(
            "a = 1979-05-27T07:32:00.1Z\n"
            "b = [1979-05-27T07:32:00.2Z]\n"
            "c = { d = 1979-05-27T07:32:00.3Z }\n"
        )
        self.assertEqual(doc.data["a"].span, doc.get_location("a").span)
        self.assertEqual(doc.data["b"][0].span, doc.get_location("b", 0).span)
        self.assertEqual(
            doc.data["c"]["d"].span, doc.get_location("c", "d").span
        )

    def test_own_span_is_usable_for_byte_lookup(self):
        doc = tomli.loads_precise("a = 1979-05-27T07:32:00.1Z\n")
        span = doc.data["a"].span
        text = doc.source.original.encode("utf-8")
        self.assertEqual(
            text[span.start_byte : span.end_byte], b"1979-05-27T07:32:00.1Z"
        )


class TestDocumentPlan(unittest.TestCase):
    def test_plan_from_document_with_half_open_start(self):
        text = f"""
origin = {ORIGIN_TEXT}
step = 100
[[orders]]
id = "A"
start = 1979-05-27T07:32:00.0000001Z
end = 1979-05-27T07:32:00.0000005Z
priority = 1
[[orders]]
id = "B"
start = 1979-05-27T08:32:00.0000004+01:00
end = 1979-05-27T07:32:00.0000007Z
priority = 2
"""
        document = tomli.loads_precise(text)
        plan = plan_from_document(document)
        ranges = list(plan.ranges())
        self.assertEqual(
            [(r.first_slot, r.end_slot, r.winner.id) for r in ranges],
            [(1, 4, "A"), (4, 7, "B")],
        )
        self.assertIsNotNone(ranges[0].to_dict()["byte_position"])
        self.assertEqual(
            document.token("orders", 1, "start"),
            "1979-05-27T08:32:00.0000004+01:00",
        )

    def test_quoted_window_field_is_not_promoted(self):
        document = tomli.loads_precise(
            'start = "1979-05-27T07:32:00Z"\n'
            "real = 1979-05-27T07:32:00Z\n"
        )
        self.assertIs(type(document.data["start"]), str)
        self.assertIsInstance(document.data["real"], tomli.PreciseDateTime)

    def test_format_instant_keeps_nanoseconds(self):
        self.assertEqual(
            format_instant(100 * NS),
            "1970-01-01T00:00:00.0000001Z",
        )


if __name__ == "__main__":
    unittest.main()
