"""Acceptance tests for the GSB1109-PERSONAL-60040 carrier audit.

Run from the workspace root:

    .venv/bin/python -m pytest test/test_carrier_audit.py -v
    .venv/bin/python -m unittest test.test_carrier_audit -v

The tests combine three layers:

1. the constraint solver's verdicts on the prompt's small sample and its
   receipt-order variant;
2. the correction offset resolver (feasible offset, delivery labels and
   counterexamples) checked against an independent brute-force oracle;
3. the native pyserial RFC2217 ``PortManager`` bridge with in-memory serial
   and transport doubles reproducing every archived status byte.
"""

import io
import json
import os
import contextlib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys

sys.path.insert(0, ROOT)

from carrier_audit import cli  # noqa: E402
from carrier_audit.bridge import replay_window  # noqa: E402
from carrier_audit.correction import resolve_correction, listed_offsets  # noqa: E402
from carrier_audit.fixtures import (  # noqa: E402
    ROLL_EXPECTED_PAYLOADS,
    ROLL_TRUTH_SLOTS,
    build_roll_doc,
    correction_doc,
    small_meter_doc,
    small_original_doc,
    small_reordered_doc,
)
from carrier_audit.model import (  # noqa: E402
    _parse_correction,
    _parse_window,
    load_bundle,
    load_window,
)
from carrier_audit.process import classify_window  # noqa: E402
from carrier_audit.protocol import predict_read  # noqa: E402
from carrier_audit.roll import build_roll_evidence  # noqa: E402

CASES_DIR = os.path.join(ROOT, "cases")


def window_from_doc(doc):
    return _parse_window(doc)


class ProtocolSemanticsTests(unittest.TestCase):
    def test_masked_forced_zero_can_mean_cd_high(self):
        steady_high = predict_read(level=1, baseline_level=1, mask=0x08, forced=True)
        self.assertTrue(steady_high.emitted)
        self.assertEqual(steady_high.payload, 0x00)
        self.assertEqual(steady_high.new_baseline, 1)

        steady_low = predict_read(level=0, baseline_level=0, mask=0x08, forced=True)
        self.assertEqual(steady_low.payload, 0x00)

    def test_change_notification_carries_only_delta_under_change_mask(self):
        rising = predict_read(level=1, baseline_level=0, mask=0x08, forced=False)
        self.assertTrue(rising.emitted)
        self.assertEqual(rising.payload, 0x08)

        falling = predict_read(level=0, baseline_level=1, mask=0x08, forced=False)
        self.assertEqual(falling.payload, 0x08)

    def test_full_mask_reports_current_and_delta(self):
        rising_full = predict_read(level=1, baseline_level=0, mask=0xFF, forced=False)
        self.assertEqual(rising_full.payload, 0x88)
        falling_full = predict_read(level=0, baseline_level=1, mask=0xFF, forced=False)
        self.assertEqual(falling_full.payload, 0x08)

    def test_zero_mask_silences_even_on_transition_and_advances_baseline(self):
        silent = predict_read(level=1, baseline_level=0, mask=0x00, forced=False)
        self.assertFalse(silent.emitted)
        self.assertIsNone(silent.payload)
        self.assertEqual(silent.new_baseline, 1)

    def test_listed_offsets_are_adjacent_equidistant(self):
        self.assertEqual(listed_offsets(0, 4), (0, 1, 2, 3))
        self.assertEqual(listed_offsets(-1, 4), (-1, 0, 1, 2))


class SmallSampleTests(unittest.TestCase):
    def setUp(self):
        self.original = window_from_doc(small_original_doc())
        self.meter = window_from_doc(small_meter_doc())
        self.reordered = window_from_doc(small_reordered_doc(False))
        self.reordered_meter = window_from_doc(small_reordered_doc(True))

    def test_original_window_leaves_both_bytes_pending_with_equal_coupling(self):
        result = classify_window(self.original)
        self.assertTrue(result.consistent, result.conflicts)
        self.assertEqual(len(result.assignments), 2)
        pairs = {tuple(assignment[index] for index in range(2)) for assignment in result.assignments}
        self.assertEqual(pairs, {(0, 0), (1, 1)})
        self.assertEqual(result.verdict("a").label, "pending_supplement")
        self.assertEqual(result.verdict("b").label, "pending_supplement")
        self.assertEqual(result.verdict("a").feasible_levels, frozenset({0, 1}))
        self.assertEqual(result.verdict("b").feasible_levels, frozenset({0, 1}))

    def test_independent_meter_makes_both_bytes_definitely_in_carrier(self):
        result = classify_window(self.meter)
        self.assertTrue(result.consistent, result.conflicts)
        self.assertEqual(len(result.assignments), 1)
        self.assertEqual(result.witness, {0: 1, 1: 1})
        self.assertEqual(result.verdict("a").label, "in_carrier")
        self.assertEqual(result.verdict("b").label, "in_carrier")
        self.assertEqual(result.label_counts()["no_carrier"], [])
        self.assertEqual(result.label_counts()["pending_supplement"], [])

    def test_reordered_receipts_force_opposite_levels(self):
        result = classify_window(self.reordered)
        self.assertTrue(result.consistent, result.conflicts)
        self.assertEqual(len(result.assignments), 2)
        for assignment in result.assignments:
            level_a = assignment[0]
            level_b = assignment[2]
            self.assertNotEqual(level_a, level_b)
        self.assertEqual(result.verdict("a").label, "pending_supplement")
        self.assertEqual(result.verdict("b").label, "pending_supplement")

    def test_reordered_with_meter_flips_a_to_no_carrier(self):
        result = classify_window(self.reordered_meter)
        self.assertTrue(result.consistent, result.conflicts)
        self.assertEqual(len(result.assignments), 1)
        self.assertEqual(result.witness, {0: 0, 1: 1, 2: 1})
        self.assertEqual(result.verdict("a").label, "no_carrier")
        self.assertEqual(result.verdict("b").label, "in_carrier")

    def test_native_bridge_reproduces_original_status_bytes_for_both_processes(self):
        result = classify_window(self.original)
        for assignment in result.assignments:
            replay = replay_window(
                self.original,
                [assignment[index] for index in range(len(self.original.reads))],
            )
            self.assertTrue(replay.ok, replay.mismatches)
            self.assertEqual(replay.per_read_payloads, (None, 0x00))
            self.assertEqual(replay.activation_payload, 0x00)

    def test_native_bridge_reproduces_meter_confirmed_high_process(self):
        result = classify_window(self.meter)
        replay = replay_window(
            self.meter,
            [result.witness[index] for index in range(len(self.meter.reads))],
        )
        self.assertTrue(replay.ok, replay.mismatches)
        self.assertEqual(replay.per_read_payloads, (None, 0x00))
        self.assertIn(0x00, replay.client_decoded_states)

    def test_native_bridge_reproduces_reordered_notify_then_zero(self):
        result = classify_window(self.reordered)
        for assignment in result.assignments:
            replay = replay_window(
                self.reordered,
                [assignment[index] for index in range(len(self.reordered.reads))],
            )
            self.assertTrue(replay.ok, replay.mismatches)
            self.assertEqual(replay.per_read_payloads, (None, 0x08, 0x00))
            self.assertEqual(replay.client_decoded_states, [0x00, 0x08, 0x00])


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        self.spec = _parse_correction(correction_doc())
        self.result = resolve_correction(self.spec)

    def test_only_listed_candidates_are_considered(self):
        self.assertEqual(self.spec.candidates, (0, 1, 2, 3))
        self.assertEqual([v.delta for v in self.result.offsets], [0, 1, 2, 3])

    def test_unique_feasible_offset_is_plus_two_slots(self):
        self.assertEqual(self.result.status_assignment_count, 1)
        self.assertEqual(
            self.result.status_slot_levels,
            {0: 0, 1: 0, 2: 1, 3: 1, 4: 0, 5: 0, 6: 1},
        )
        self.assertEqual(self.result.feasible_offsets, (2,))
        self.assertEqual(self.result.selected_offset, 2)

    def test_delivery_labels_under_corrected_offset(self):
        labels = self.result.delivery_labels()
        actual = [(label.gate.gate_id, label.aligned_slot, label.level, label.label) for label in labels]
        self.assertEqual(
            actual,
            [
                ("G1", 2, 1, "in_carrier"),
                ("G2", 3, 1, "in_carrier"),
                ("G3", 4, 0, "no_carrier"),
                ("G4", 5, 0, "no_carrier"),
            ],
        )
        tags = {label.gate.gate_id: label.delivery_tag for label in labels}
        self.assertIn("offset=+2/in_carrier", tags["G1"])
        self.assertIn("offset=+2/no_carrier", tags["G3"])

    def test_counterexamples_name_every_conflicting_gate(self):
        expected = {
            0: {"G1", "G2", "G3", "G4"},
            1: {"G1", "G3"},
            3: {"G2", "G4"},
        }
        for delta, gate_ids in expected.items():
            verdict = self.result.verdict(delta)
            self.assertFalse(verdict.feasible)
            self.assertEqual(
                {item.gate_id for item in verdict.counterexamples},
                gate_ids,
                msg=f"delta={delta}",
            )
            for item in verdict.counterexamples:
                self.assertIn("CD=", item.reason)
                self.assertIsNotNone(item.process_cd)

    def test_feasible_offset_has_no_counterexamples_and_one_process(self):
        verdict = self.result.verdict(2)
        self.assertTrue(verdict.feasible)
        self.assertEqual(verdict.counterexamples, ())
        self.assertEqual(verdict.feasible_process_count, 1)

    def test_independent_brute_force_oracle_agrees(self):
        window = self.spec.window
        read_slots = [read.slot for read in window.reads]
        self.assertEqual(read_slots, [1, 2, 3, 4, 5, 6])
        truth = {0: 0, 1: 0, 2: 1, 3: 1, 4: 0, 5: 0, 6: 1}

        def oracle_feasible(delta):
            for bits in range(1 << len(read_slots)):
                levels = {(read_slots[i]): (bits >> i) & 1 for i in range(len(read_slots))}
                slot_levels = dict(truth)
                slot_levels.update(levels)
                ok = True
                baseline = window.origin_cd
                for read in window.reads:
                    level = slot_levels[read.slot]
                    from carrier_audit.protocol import predict_read

                    prediction = predict_read(level, baseline, read.mask, read.forced)
                    if read.recorded_byte is not None:
                        if not prediction.emitted or prediction.payload != read.recorded_byte:
                            ok = False
                            break
                    elif prediction.emitted:
                        ok = False
                        break
                    baseline = prediction.new_baseline
                if not ok:
                    continue
                for gate in self.spec.gates:
                    aligned = gate.byte_position + delta
                    if slot_levels.get(aligned) != gate.observed_cd:
                        ok = False
                        break
                if ok:
                    return True
            return False

        for delta in self.spec.candidates:
            self.assertEqual(
                oracle_feasible(delta),
                self.result.verdict(delta).feasible,
                msg=f"delta={delta}",
            )

    def test_native_bridge_replays_correction_status_bytes(self):
        result = classify_window(self.spec.window)
        self.assertEqual(len(result.assignments), 1)
        levels = [result.witness[index] for index in range(len(self.spec.window.reads))]
        replay = replay_window(self.spec.window, levels)
        self.assertTrue(replay.ok, replay.mismatches)
        self.assertEqual(replay.per_read_payloads, (None, 0x08, 0x00, 0x08, 0x00, 0x88))


class LargeRollTests(unittest.TestCase):
    def setUp(self):
        self.doc, self.truth_levels = build_roll_doc()
        self.window = _parse_window(self.doc)

    def test_fixture_has_96_equal_step_bytes_and_expected_schedule(self):
        self.assertEqual(len(self.window.bytes_), 96)
        self.assertEqual([record.slot for record in self.window.bytes_], list(range(96)))
        self.assertEqual(self.window.designated_byte, "B047")
        self.assertEqual(len(self.window.reads), 12)

    def test_native_bridge_authored_and_replays_all_status_bytes(self):
        replay = replay_window(self.window, self.truth_levels)
        self.assertTrue(replay.ok, replay.mismatches)
        self.assertEqual(tuple(replay.per_read_payloads), tuple(ROLL_EXPECTED_PAYLOADS))

    def test_solver_recovers_unique_read_process(self):
        result = classify_window(self.window)
        self.assertTrue(result.consistent, result.conflicts)
        self.assertEqual(len(result.assignments), 1)
        self.assertEqual(list(result.witness.values()), self.truth_levels)

    def test_designated_b047_is_definite_no_carrier_with_full_compatibility(self):
        evidence = build_roll_evidence(self.window, "B047")
        self.assertEqual(evidence.byte_id, "B047")
        self.assertEqual(evidence.slot, 47)
        self.assertEqual(evidence.clock_t, 47.0)
        self.assertEqual(evidence.ledger_label, "no_carrier")
        self.assertEqual(evidence.evidential_label, "no_carrier")
        self.assertEqual(evidence.witness_level, ROLL_TRUTH_SLOTS[47])
        self.assertTrue(evidence.all_notifications_compatible)
        self.assertEqual(len(evidence.compatibility), 12)
        self.assertTrue(all(item.ok for item in evidence.compatibility))

    def test_quiet_segment_byte_b063_accounts_in_carrier_by_range(self):
        evidence = build_roll_evidence(self.window, "B063")
        self.assertEqual(evidence.ledger_label, "in_carrier")
        self.assertEqual(evidence.witness_level, ROLL_TRUTH_SLOTS[63])
        self.assertIn("B056..B079", evidence.segment.accounting)
        self.assertTrue(evidence.all_notifications_compatible)

    def test_segments_partition_all_bytes(self):
        from carrier_audit.roll import build_slot_witness, segment_accounting

        audit = classify_window(self.window)
        slot_levels = build_slot_witness(self.window, audit)
        segments = segment_accounting(self.window, slot_levels)
        covered = sum(segment.byte_end - segment.byte_start + 1 for segment in segments)
        self.assertEqual(covered, 96)
        self.assertEqual(segments[0].byte_start, 0)
        self.assertEqual(segments[-1].byte_end, 95)
        levels = [segment.level for segment in segments]
        self.assertEqual(levels, [0, 1, 0, 1, 0])

    def test_committed_case_files_load_and_match_bundle(self):
        bundle_path = os.path.join(CASES_DIR, "carrier_audit_bundle.json")
        if not os.path.exists(bundle_path):
            self.skipTest("cases/ JSON not generated")
        bundle = load_bundle(bundle_path)
        self.assertEqual(set(bundle.small_cases), {
            "small-original",
            "small-original-meter",
            "small-reordered",
            "small-reordered-meter",
        })
        self.assertIsNotNone(bundle.correction)
        self.assertEqual(bundle.roll.case_id, "large-roll")
        roll_path = os.path.join(CASES_DIR, "large_roll.json")
        roll_from_disk = load_window(roll_path)
        evidence = build_roll_evidence(roll_from_disk, "B047")
        self.assertTrue(evidence.all_notifications_compatible)
        correction_path = os.path.join(CASES_DIR, "correction_case.json")
        with open(correction_path, encoding="utf-8") as handle:
            correction_doc_on_disk = json.load(handle)
        result = resolve_correction(_parse_correction(correction_doc_on_disk))
        self.assertEqual(result.selected_offset, 2)


class CliTests(unittest.TestCase):
    def test_cli_commands_return_success(self):
        if not os.path.isdir(CASES_DIR):
            self.skipTest("cases/ not generated")
        commands = [
            ["audit", os.path.join(CASES_DIR, "small_sample_meter.json")],
            ["audit", os.path.join(CASES_DIR, "small_sample_reordered_meter.json")],
            ["correct", os.path.join(CASES_DIR, "correction_case.json")],
            ["evidence", os.path.join(CASES_DIR, "large_roll.json"), "--byte", "B047"],
            ["evidence", os.path.join(CASES_DIR, "large_roll.json"), "--byte", "B063", "--json"],
            ["bridge", os.path.join(CASES_DIR, "small_sample_reordered.json")],
            ["bridge", os.path.join(CASES_DIR, "large_roll.json")],
        ]
        for argv in commands:
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                exit_code = cli.main(argv)
            self.assertEqual(exit_code, 0, msg=f"{' '.join(argv)} -> {buffer.getvalue()[:400]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
