"""Tests for the sealed-tape recovery decision engine (GSB1109-PERSONAL-62485).

The FIX-wire fixtures here are synthetic mechanics checks; the piece
decisions mirror the facts delivered in the case statement.
"""

import unittest

from simplefix import FixMessage, FixParser

from tape_recovery.core import (
    CANONICAL_CASE_PATH,
    SOH,
    analyze_canonical_case,
    build_case,
    demonstrate_embedded_decoy,
    load_case,
    parse_with_legacy_reader,
    solve_assignments,
    verify_fix_checksum,
)


class DecoyTailTests(unittest.TestCase):
    def test_embedded_10_123_is_rawdata_not_tail(self):
        result = demonstrate_embedded_decoy()
        self.assertTrue(result["decoy_kept_inside_tag_96"])
        self.assertTrue(result["terminal_checksum_is_not_123"])
        self.assertTrue(result["checksum_verification"]["ok"])
        self.assertEqual(
            result["naive_checksum_candidates"],
            ["10=123", "10=" + result["legacy_reader"]["terminal_checksum"]],
        )

    def test_legacy_reader_stops_at_real_checksum(self):
        raw_payload = SOH + b"10=123" + SOH
        message = FixMessage()
        message.begin_string = b"FIX.4.4"
        message.message_type = b"ExecutionReport"
        message.append_pair(11, b"ORD-62485-1")
        message.append_data(95, 96, raw_payload)
        wire = message.encode()

        parsed = parse_with_legacy_reader(wire)
        self.assertTrue(parsed["parsed"])
        self.assertEqual(parsed["fields"]["96"], raw_payload.decode("latin-1"))
        self.assertNotEqual(parsed["terminal_checksum"], "123")
        self.assertTrue(verify_fix_checksum(wire)["ok"])

        parser = FixParser()
        parser.append_buffer(wire)
        reread = parser.get_message()
        self.assertIsNotNone(reread)
        self.assertEqual(reread.count(), parsed["field_count"])


class InitialSlipDecisionTests(unittest.TestCase):
    def setUp(self):
        self.report = analyze_canonical_case(CANONICAL_CASE_PATH)
        self.initial = self.report["initial_slip"]

    def test_second_message_confirmed_on_a1(self):
        solutions = self.initial["solutions"]
        self.assertEqual(len(solutions), 2)
        for solution in solutions:
            self.assertEqual(solution["M2:single"], "A1")
        m2 = self.initial["messages"]["M2"]
        self.assertTrue(m2["fully_confirmed"])
        self.assertEqual(m2["slot_verdicts"]["M2:single"]["confirmed_occurrence"], "A1")

    def test_first_message_uses_a2_and_b1_but_keeps_side_order_open(self):
        solutions = self.initial["solutions"]
        orders = {(s["M1:front"], s["M1:rear"]) for s in solutions}
        self.assertEqual(orders, {("A2", "B1"), ("B1", "A2")})
        for solution in solutions:
            self.assertEqual({solution["M1:front"], solution["M1:rear"]}, {"A2", "B1"})
            self.assertNotIn("A1", solution)

        m1 = self.initial["messages"]["M1"]
        self.assertFalse(m1["fully_confirmed"])
        self.assertEqual(set(m1["certain_sources"]), {"A2", "B1"})

    def test_once_per_occurrence_across_volume(self):
        case = load_case(CANONICAL_CASE_PATH)
        for solution in solve_assignments(case):
            used = list(solution.values())
            self.assertEqual(len(used), len(set(used)))


class SupplementBranchTests(unittest.TestCase):
    def test_rear_b1_supplement_releases_unique_order(self):
        case = load_case(CANONICAL_CASE_PATH, variant="rear_b1_confirmed")
        solutions = solve_assignments(case)
        self.assertEqual(
            solutions,
            [{"M2:single": "A1", "M1:front": "A2", "M1:rear": "B1"}],
        )

    def test_rear_a1_only_creates_a1_contention(self):
        case = load_case(CANONICAL_CASE_PATH, variant="rear_a1_only")
        solutions = solve_assignments(case)
        self.assertEqual(solutions, [])
        from tape_recovery.core import diagnose_conflict

        conflict = diagnose_conflict(case)
        self.assertFalse(conflict["feasible"])
        self.assertEqual(set(conflict["contended_occurrences"]["A1"]),
                         {"M1:rear", "M2:single"})

    def test_second_message_stays_confirmed_under_contention_variant(self):
        initial_case = load_case(CANONICAL_CASE_PATH)
        initial_solutions = solve_assignments(initial_case)
        self.assertTrue(all(s["M2:single"] == "A1" for s in initial_solutions))

        a1_case = load_case(CANONICAL_CASE_PATH, variant="rear_a1_only")
        m2_slot = a1_case.slot("M2:single")
        self.assertEqual(m2_slot.license, frozenset({"A1", "B1"}))
        self.assertEqual(m2_slot.required_content, b"A")


class VolumeReadabilityTests(unittest.TestCase):
    def test_unrelated_messages_remain_readable(self):
        demo = analyze_canonical_case(CANONICAL_CASE_PATH)["unrelated_volume_demo"]
        self.assertEqual(demo["messages_read"], 2)
        self.assertTrue(all(item["ok"] for item in demo["wire_checksums"]))
        senders = {message["sender"] for message in demo["messages"]}
        self.assertEqual(senders, {"SENDER-A", "SENDER-C"})

    def test_sealed_stream_segments_into_two_messages(self):
        from tape_recovery.core import build_heartbeat_wire, segment_by_offsets

        first = build_heartbeat_wire(b"AAA", b"BBB", 1)
        second = build_heartbeat_wire(b"CCC", b"DDD", 2)
        tape = first + second
        spans = [(0, len(first)), (len(first), len(tape))]
        segments = segment_by_offsets(tape, spans)
        self.assertEqual(len(segments), 2)
        parser = FixParser()
        parser.append_buffer(segments[0] + segments[1])
        messages = []
        while True:
            message = parser.get_message()
            if message is None:
                break
            messages.append(message)
        self.assertEqual(len(messages), 2)


class CaseLoaderTests(unittest.TestCase):
    def test_json_round_trip_builds_three_pieces(self):
        case = build_case(__import__("json").loads(CANONICAL_CASE_PATH.read_text(encoding="utf-8")))
        self.assertEqual(set(case.pieces), {"A1", "A2", "B1"})
        self.assertEqual(case.pieces["A1"].content, case.pieces["A2"].content)
        self.assertNotEqual(case.pieces["A1"].occurrence_id, case.pieces["A2"].occurrence_id)
        self.assertEqual(case.pieces["B1"].content, b"B")


if __name__ == "__main__":
    unittest.main()
