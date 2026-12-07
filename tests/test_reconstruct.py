""" Tests for reconstruction of provisional bits from CRC receipts.
"""
import json
import unittest

from crccheck.crc import Crc4G704, Crc8Smbus
from crccheck.reconstruct import (
    Batch, FORWARD, REVERSE, Seal, UnknownBit,
    check_receipt, reconstruct, verify_reel,
)

THREE_UNKNOWN = [(0, 0), (1, 0), (2, 0)]
TWO_LOW_BITS = [(0, 0), (0, 1), (1, 0), (1, 1)]


def confirmed(report):
    return {(item["byte"], item["bit"]): item["value"]
            for item in report["confirmed_bits"]}


def seal(name, start, end, crc, value, **kwargs):
    return Seal(start, end, crc, value, name=name, **kwargs)


class TestSealChecks(unittest.TestCase):

    def test_crc4_g704_values(self):
        self.assertEqual(Crc4G704.calc(b"\x01\x01"), 0x0B)
        self.assertEqual(Crc4G704.calc(b"\x00\x00"), 0x00)

    def test_crc8_smbus_values(self):
        self.assertEqual(Crc8Smbus.calc(b"\x00\x00"), 0x00)
        self.assertEqual(Crc8Smbus.calc(b"\x01\x00"), 0x15)
        self.assertEqual(Crc8Smbus.calc(b"\x00\x01"), 0x07)

    def test_partial_output_check(self):
        partial = seal("partial", 0, 1, "Crc8Smbus", 0x1, output_mask=0x1)
        result = check_receipt(b"\x01", partial, FORWARD)
        self.assertTrue(result.ok)
        self.assertEqual(result.observed, 0x1)
        self.assertEqual(result.full_result, Crc8Smbus.calc(b"\x01"))

    def test_partial_output_cannot_claim_unobserved_bits(self):
        partial = seal("partial", 0, 1, "Crc8Smbus", 0x2, output_mask=0x2)
        result = check_receipt(b"\x00", partial, FORWARD)
        self.assertFalse(result.ok)

    def test_fixture_forward_and_reverse(self):
        fixture = seal("fixture", 0, 2, "Crc8Smbus", 0x15, fixture=True)
        self.assertTrue(check_receipt(b"\x01\x00", fixture, FORWARD).ok)
        self.assertFalse(check_receipt(b"\x01\x00", fixture, REVERSE).ok)
        self.assertEqual(
            check_receipt(b"\x01\x00", fixture, REVERSE).observed, 0x07)

    def test_fixture_reverse_only(self):
        fixture = seal("fixture", 0, 2, "Crc8Smbus", 0x07, fixture=True)
        self.assertFalse(check_receipt(b"\x01\x00", fixture, FORWARD).ok)
        self.assertTrue(check_receipt(b"\x01\x00", fixture, REVERSE).ok)

    def test_direct_seal_ignores_fixture_direction(self):
        direct = seal("direct", 0, 2, "Crc8Smbus", 0x15)
        self.assertTrue(check_receipt(b"\x01\x00", direct, REVERSE).ok)

    def test_verify_reel_reports_full_and_observed(self):
        seals = [seal("s", 0, 2, "Crc8Smbus", 0x01, output_mask=0x03)]
        result = verify_reel(b"\x01\x02", seals, FORWARD)
        self.assertEqual(result["seals"][0]["full_result"],
                         Crc8Smbus.calc(b"\x01\x02"))
        self.assertEqual(result["seals"][0]["observed"],
                         Crc8Smbus.calc(b"\x01\x02") & 0x03)

    def test_unknown_bit_coordinates(self):
        unknown = UnknownBit(2, 7)
        self.assertEqual(unknown.flat_index, 23)
        self.assertEqual((unknown.byte, unknown.bit), (2, 7))
        with self.assertRaises(ValueError):
            UnknownBit(1, 8)


class TestOverlapReconstruction(unittest.TestCase):

    def test_full_outputs_conflict_in_overlap(self):
        report = reconstruct(
            b"\x00\x00\x00", THREE_UNKNOWN,
            [seal("four", 0, 2, "Crc4G704", 0x0B),
             seal("eight", 1, 3, "Crc8Smbus", 0x00)])
        self.assertFalse(report["compatible"])
        # First seal alone requires 01 01, second alone requires 00 00.
        # They disagree in the shared middle byte, bit 0.
        conflict = report["conflict"]
        self.assertEqual(conflict["first_incompatible_seal"], "eight")
        self.assertEqual(conflict["pair"][0]["name"], "four")
        self.assertEqual(conflict["pair"][1]["name"], "eight")
        self.assertEqual(conflict["conflict_coordinates"][0]["byte"], 1)
        self.assertEqual(conflict["conflict_coordinates"][0]["bit"], 0)
        self.assertEqual(conflict["overlap_ranges"], [[1, 2]])
        self.assertFalse(conflict["direction_conflict"])

    def test_joint_solution_verified_by_both_crcs(self):
        report = reconstruct(
            b"\x00\x00\x00", THREE_UNKNOWN,
            [seal("four", 0, 2, "Crc4G704", 0x0B),
             seal("eight", 1, 3, "Crc8Smbus", 0x15)])
        self.assertTrue(report["compatible"])
        self.assertEqual(confirmed(report),
                         {(0, 0): 1, (1, 0): 1, (2, 0): 0})
        self.assertEqual(report["unresolved_bits"], [])
        witness = report["direction_evidence"][FORWARD]
        self.assertEqual(witness["reel"], "010100")
        self.assertTrue(witness["all_ok"])
        reel = bytes.fromhex(witness["reel"])
        self.assertEqual(Crc4G704.calc(reel[0:2]), 0x0B)
        self.assertEqual(Crc8Smbus.calc(reel[1:3]), 0x15)

    def test_no_single_seal_replacement_draft(self):
        """A seal-derived reel is only evidence, never silently a draft."""
        report = reconstruct(
            b"\x00\x00\x00", THREE_UNKNOWN,
            [seal("four", 0, 2, "Crc4G704", 0x0B)])
        self.assertEqual(confirmed(report), {(0, 0): 1, (1, 0): 1})
        self.assertEqual(report["unresolved_bits"], [{"byte": 2, "bit": 0}])
        self.assertEqual(report["draft"], "000000")

    def test_coordinate_evidence_comes_from_two_reels(self):
        report = reconstruct(
            b"\x00\x00\x00", THREE_UNKNOWN,
            [seal("front", 0, 2, "Crc8Smbus", 0x1, output_mask=0x1),
             seal("back", 1, 3, "Crc8Smbus", 0x1, output_mask=0x1)])
        self.assertNotEqual(report["unresolved_bits"], [])
        witnesses = report["min_cost"]["witnesses"]
        self.assertGreaterEqual(len(witnesses), 1)
        self.assertEqual(len(witnesses[0]["reel"]), 6)
        for witness in witnesses:
            self.assertTrue(witness["all_ok"])

    def test_unresolved_bit_has_two_verified_reels(self):
        report = reconstruct(
            b"\x00", [(0, 0), (0, 1)],
            [seal("partial", 0, 1, "Crc8Smbus", 0x1, output_mask=0x1)])
        self.assertEqual(report["unresolved_bits"], [{"byte": 0, "bit": 1}])
        evidence = report["unresolved_evidence"]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]["byte"], 0)
        self.assertEqual(evidence[0]["bit"], 1)
        reels = evidence[0]["reels"]
        self.assertEqual(len(reels), 2)
        self.assertEqual({item["reel"] for item in reels}, {"01", "03"})
        for item in reels:
            self.assertTrue(item["all_ok"])
            check = check_receipt(
                bytes.fromhex(item["reel"]),
                seal("partial", 0, 1, "Crc8Smbus", 0x1, output_mask=0x1),
                FORWARD)
            self.assertTrue(check.ok)

    def test_unknown_bits_only_shared_once(self):
        seal_a = seal("a", 0, 2, "Crc8Smbus", Crc8Smbus.calc(b"\x00\x00"))
        seal_b = seal("b", 1, 3, "Crc8Smbus", Crc8Smbus.calc(b"\x00\x00"))
        report = reconstruct(
            b"\x00\x00\x00", [(0, 0), (1, 0), (2, 0)],
            [seal_a, seal_b])
        self.assertTrue(report["compatible"])
        # The shared middle bit was substituted once, not per seal.
        self.assertEqual(report["direction_evidence"][FORWARD]["reel"],
                         "000000")

    def test_generic_crc_specification(self):
        report = reconstruct(
            b"\x00\x00", [(0, 0), (1, 0)],
            [seal("four", 0, 2, "Crc4G704", 0x0B)])
        self.assertTrue(report["compatible"])


class TestFixtureReconstruction(unittest.TestCase):

    def test_direct_seal_fixes_original_bytes(self):
        report = reconstruct(
            b"\x00\x00", TWO_LOW_BITS,
            [seal("direct", 0, 2, "Crc8Smbus", 0x15)])
        self.assertEqual(report["direction_status"], "not_applicable")
        self.assertEqual(confirmed(report),
                         {(0, 0): 1, (0, 1): 0, (1, 0): 0, (1, 1): 0})

    def test_forward_ticket(self):
        seals = [seal("direct", 0, 2, "Crc8Smbus", 0x15),
                 seal("fixture", 0, 2, "Crc8Smbus", 0x15, fixture=True)]
        report = reconstruct(b"\x00\x00", TWO_LOW_BITS, seals)
        self.assertEqual(report["direction_status"], "determined_forward")
        self.assertEqual(confirmed(report),
                         {(0, 0): 1, (0, 1): 0, (1, 0): 0, (1, 1): 0})

    def test_reverse_only_ticket(self):
        seals = [seal("direct", 0, 2, "Crc8Smbus", 0x15),
                 seal("fixture", 0, 2, "Crc8Smbus", 0x07, fixture=True)]
        report = reconstruct(b"\x00\x00", TWO_LOW_BITS, seals)
        self.assertEqual(report["direction_status"], "determined_reverse")
        self.assertEqual(confirmed(report),
                         {(0, 0): 1, (0, 1): 0, (1, 0): 0, (1, 1): 0})
        self.assertEqual(report["direction_evidence"][REVERSE]["reel"],
                         "0100")

    def test_pinned_original_bytes_force_reverse(self):
        seals = [seal("pinned", 0, 2, "Crc8Smbus", 0x07),
                 seal("fixture", 0, 2, "Crc8Smbus", 0x15, fixture=True)]
        report = reconstruct(b"\x00\x01", [], seals)
        self.assertEqual(report["direction_status"], "determined_reverse")
        self.assertEqual(confirmed(report), {})
        self.assertEqual(report["direction_evidence"][REVERSE]["reel"],
                         "0001")

    def test_two_fixture_tickets_cannot_share_a_batch(self):
        seals = [seal("ticket-forward", 0, 2, "Crc8Smbus", 0x07,
                      fixture=True),
                 seal("ticket-reverse", 0, 2, "Crc8Smbus", 0x15,
                      fixture=True)]
        report = reconstruct(b"\x00\x01", [], seals)
        self.assertFalse(report["compatible"])
        conflict = report["conflict"]
        self.assertTrue(conflict["direction_conflict"])
        self.assertEqual(conflict["conflict_coordinates"], [])
        self.assertEqual(conflict["allowed_directions"],
                         {"ticket-forward": [FORWARD],
                          "ticket-reverse": [REVERSE]})

    def test_opposite_locations_make_batch_incompatible(self):
        positions = [(0, 2), (2, 4)]
        direct_values = (0x15, 0x07)
        seals = []
        for index, (start, end) in enumerate(positions):
            seals.append(seal("direct{0}".format(index), start, end,
                              "Crc8Smbus", direct_values[index]))
            seals.append(seal("ticket{0}".format(index), start, end,
                              "Crc8Smbus", 0x15, fixture=True))
        report = reconstruct(b"\x01\x00\x00\x01", [], seals)
        self.assertFalse(report["compatible"])
        conflict = report["conflict"]
        self.assertTrue(conflict["direction_conflict"])
        self.assertEqual(conflict["allowed_directions"],
                         {"ticket0": [FORWARD], "ticket1": [REVERSE]})
        self.assertEqual(conflict["first_incompatible_seal"], "ticket1")

    def test_undetermined_direction_gives_both_reels(self):
        report = reconstruct(
            b"\x00\x00", TWO_LOW_BITS,
            [seal("fixture", 0, 2, "Crc8Smbus", 0x15, fixture=True)])
        self.assertEqual(report["direction_status"], "undetermined")
        self.assertEqual(set(report["direction_evidence"]),
                         {FORWARD, REVERSE})
        self.assertEqual(report["direction_evidence"][FORWARD]["reel"],
                         "0100")
        self.assertEqual(report["direction_evidence"][REVERSE]["reel"],
                         "0001")
        for entry in report["direction_evidence"].values():
            self.assertTrue(entry["all_ok"])
        self.assertEqual(confirmed(report), {(0, 1): 0, (1, 1): 0})

    def test_reverse_handles_trailing_unpaired_byte(self):
        report = reconstruct(
            b"\x00\x00\x00", THREE_UNKNOWN,
            [seal("odd", 0, 3, "Crc8Smbus", 0x00, fixture=True)])
        self.assertTrue(report["compatible"])
        self.assertEqual(
            report["direction_evidence"][REVERSE]["seals"][0]["full_result"],
            0x00)

    def test_direct_ranges_ignore_fixture(self):
        """Only ticket-listed ranges pass the fixture; others use bytes."""
        seals = [seal("direct", 0, 2, "Crc8Smbus", 0x00),
                 seal("fixture", 2, 4, "Crc8Smbus", 0x00, fixture=True)]
        report = reconstruct(
            b"\x00\x00\x00\x00",
            [(0, 0), (1, 0), (2, 0), (3, 0)], seals)
        self.assertTrue(report["compatible"])
        self.assertEqual(report["direction_status"], "undetermined")


class TestRecopyCost(unittest.TestCase):

    def _report(self, costs):
        seals = [
            seal("front", 0, 2, "Crc8Smbus", 0x1, output_mask=0x1),
            seal("back", 1, 3, "Crc8Smbus", 0x1, output_mask=0x1),
        ]
        return reconstruct(b"\x00\x00\x00", THREE_UNKNOWN, seals, costs=costs)

    def test_cheapest_recopy(self):
        report = self._report([1, 3, 1])
        self.assertEqual(report["min_cost"]["cost"], 2)
        self.assertEqual(confirmed(report), {})
        minimum = report["min_cost"]["determined_bits"]
        self.assertEqual([(item["byte"], item["value"]) for item in minimum],
                         [(0, 1), (1, 0), (2, 1)])
        witnesses = report["min_cost"]["witnesses"]
        self.assertTrue(witnesses)
        for witness in witnesses:
            self.assertTrue(witness["all_ok"])
        self.assertEqual(report["min_cost"]["open_bits"], [])

    def test_equal_cost_solutions_keep_bits_open(self):
        report = self._report([1, 2, 1])
        self.assertEqual(report["min_cost"]["cost"], 2)
        self.assertEqual(report["min_cost"]["determined_bits"], [])
        self.assertEqual(report["min_cost"]["open_bits"],
                         [{"byte": 0, "bit": 0}, {"byte": 1, "bit": 0},
                          {"byte": 2, "bit": 0}])
        witnesses = report["min_cost"]["witnesses"]
        self.assertEqual(len(witnesses), 2)
        self.assertEqual({item["reel"] for item in witnesses},
                         {"000100", "010001"})
        self.assertTrue(all(item["all_ok"] for item in witnesses))
        self.assertEqual(confirmed(report), {})

    def test_minimum_plan_keeps_one_fixture_direction(self):
        report = reconstruct(
            b"\x00\x00", TWO_LOW_BITS,
            [seal("fixture", 0, 2, "Crc8Smbus", 0x15, fixture=True)])
        self.assertEqual(report["direction_status"], "undetermined")
        minimum = report["min_cost"]
        self.assertIn(minimum["direction"], (FORWARD, REVERSE))
        for witness in minimum["witnesses"]:
            self.assertEqual(witness["direction"], minimum["direction"])
            self.assertTrue(witness["all_ok"])

    def test_independent_component_adds_its_own_cost(self):
        seals = [
            seal("front", 0, 2, "Crc8Smbus", 0x1, output_mask=0x1),
            seal("back", 1, 3, "Crc8Smbus", 0x1, output_mask=0x1),
            seal("tail", 3, 5, "Crc8Smbus", 0x00),
        ]
        report = reconstruct(
            b"\x00\x00\x00\x00\x00",
            [(0, 0), (1, 0), (2, 0), (3, 0), (4, 0)],
            seals, costs=[1, 3, 1, 1, 1])
        self.assertEqual(report["min_cost"]["cost"], 2)
        self.assertEqual(len(report["components"]), 2)
        self.assertIn((3, 0), confirmed(report))
        self.assertIn((4, 0), confirmed(report))

    def test_cost_applies_to_provisional_value_not_draft_bit(self):
        # The draft records 0s; the cheapest solution starts from them.
        report = self._report([1, 3, 1])
        reel = bytes.fromhex(report["min_cost"]["witnesses"][0]["reel"])
        changed = sum(1 for byte in reel if byte & 0x1)
        self.assertEqual(changed, 2)


class TestConflictComponents(unittest.TestCase):

    def test_independent_component_survives_batch_conflict(self):
        seals = [
            seal("A-forward", 0, 2, "Crc8Smbus", 0x07, fixture=True),
            seal("A-reverse", 0, 2, "Crc8Smbus", 0x15, fixture=True),
            seal("tail", 2, 4, "Crc8Smbus", 0x00),
        ]
        report = reconstruct(
            b"\x00\x01\x00\x00",
            [(2, 0), (2, 1), (3, 0), (3, 1)], seals,
            costs=[1, 1, 1, 1])
        self.assertFalse(report["compatible"])
        self.assertEqual(report["conflict"]["first_incompatible_seal"],
                         "A-reverse")
        self.assertEqual(len(report["components"]), 1)
        component = report["components"][0]
        self.assertEqual(component["start"], 2)
        self.assertEqual(component["seals"], ["tail"])
        self.assertTrue(component["directions"][FORWARD]["feasible"])
        self.assertEqual(component["directions"][FORWARD]["min_cost"], 0)
        self.assertEqual(
            report["min_cost"]["independent_component_costs"][0]["min_cost"],
            0)


class TestBatchInput(unittest.TestCase):

    def test_batch_accepts_hex_draft_and_strings(self):
        batch = Batch(
            "000000", ["0:0", "1:0", "2:0"],
            [{"start": 0, "end": 2, "crc": "Crc4G704",
              "value": 0x0B}])
        report = batch.solve().as_dict()
        self.assertTrue(report["compatible"])
        self.assertEqual(report["length"], 3)

    def test_batch_description_roundtrip(self):
        description = {
            "draft": "000000",
            "unknown": [
                {"byte": 0, "bit": 0},
                {"byte": 1, "bit": 0},
                {"byte": 2, "bit": 0},
            ],
            "seals": [
                {"start": 0, "end": 2, "crc": "Crc4G704", "value": 0x0B},
                {"start": 1, "end": 3, "crc": "Crc8Smbus",
                 "value": 0x15},
            ],
        }
        report = reconstruct(
            description["draft"], description["unknown"],
            description["seals"])
        self.assertEqual(report["confirmed_bits"],
                         [{"byte": 0, "bit": 0, "value": 1,
                           "reason": "fixed in every feasible solution"},
                          {"byte": 1, "bit": 0, "value": 1,
                           "reason": "fixed in every feasible solution"},
                          {"byte": 2, "bit": 0, "value": 0,
                           "reason": "fixed in every feasible solution"}])

    def test_json_cli_writes_report(self):
        from crccheck.reconstruct import main
        import tempfile
        import os
        description = {
            "draft": "000000",
            "unknown": [[0, 0], [1, 0], [2, 0]],
            "seals": [
                {"name": "four", "start": 0, "end": 2,
                 "crc": "Crc4G704", "value": 0x0B},
                {"name": "eight", "start": 1, "end": 3,
                 "crc": "Crc8Smbus", "value": 0x15},
            ],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json",
                                         delete=False) as handle:
            json.dump(description, handle)
            batch_path = handle.name
        try:
            with tempfile.NamedTemporaryFile(suffix=".json",
                                             delete=False) as handle:
                output = handle.name
            self.assertEqual(main([batch_path, "-o", output]), 0)
            with open(output, "r", encoding="utf-8") as handle:
                report = json.load(handle)
            self.assertTrue(report["compatible"])
            self.assertEqual(confirmed(report),
                             {(0, 0): 1, (1, 0): 1, (2, 0): 0})
        finally:
            os.unlink(batch_path)
            os.unlink(output)


class TestInputHandling(unittest.TestCase):

    def test_cli_stdin_and_conflict_exit(self):
        from crccheck.reconstruct import main
        import io
        import contextlib
        description = {
            "draft": "000000",
            "unknown": [[0, 0], [1, 0], [2, 0]],
            "seals": [
                {"name": "four", "start": 0, "end": 2,
                 "crc": "Crc4G704", "value": 0x0B},
                {"name": "eight", "start": 1, "end": 3,
                 "crc": "Crc8Smbus", "value": 0x00},
            ],
        }
        old = __import__("sys").stdin
        __import__("sys").stdin = io.StringIO(json.dumps(description))
        try:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(["-", "-t"])
        finally:
            __import__("sys").stdin = old
        self.assertEqual(code, 2)
        self.assertIn("first incompatible seal: eight", output.getvalue())
        self.assertIn("byte 1 bit 0", output.getvalue())

    def test_unknown_bit_inside_direct_range(self):
        report = reconstruct(
            b"\x00\x00", [(0, 0), (1, 0)],
            [seal("direct", 0, 1, "Crc8Smbus", 0x00)])
        self.assertTrue(report["compatible"])
        self.assertEqual(report["unresolved_bits"], [{"byte": 1, "bit": 0}])

    def test_bad_output_mask_rejected(self):
        with self.assertRaises(ValueError):
            seal("bad", 0, 1, "Crc8Smbus", 0, output_mask=0x100)


class TestExistingInterface(unittest.TestCase):

    def test_calc_with_full_bytes_unchanged(self):
        self.assertEqual(Crc8Smbus.calc(b"\x01\x00"), 0x15)
        self.assertEqual(Crc4G704.calc(b"\x01\x01"), 0x0B)


if __name__ == "__main__":
    unittest.main()
