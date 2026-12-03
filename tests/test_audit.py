# -*- coding: utf-8 -*-
"""
Acceptance tests for the GSB1109-PERSONAL-59979 inspection-ledger feature.

These tests encode the numbered scenarios from the task statement:
  * training seal from JenksNaturalBreaks.fit([0, 2, 10, 12], 2), inner break 2,
    equality at 2 stays in the lower bin, out-of-range finite values use predict;
  * window [0, 4, 8, 12] -> counts (1, 3), total SS 80, within sum 32, ratio 3/5;
  * original #3 corrected 8 -> 2 gives [0, 4, 2, 12] -> counts (2, 2),
    total SS 83, within 34, ratio 49/83; querying only #1..#2 is unchanged;
  * window [4, 4] is constant: ratio is None with a distinct reason, never NaN;
  * traceability to seal signature / interval / audited original numbers and the
    first actual original number of every bin;
  * corrections keyed by original number + increasing revision, idempotent
    resend, current results vs frozen handoff excerpt;
  * whole-batch registration once, sublinear repeated audits/corrections with
    recorded access scale;
  * station-global submission sequence history, cross-bin correction changing a
    bin's first number, isolation of adjacent stations both numbered from 1;
  * numerically stable within-group SS under large common offsets.
"""
import json
import math
import random
import unittest
from fractions import Fraction

from jenkspy import (
    AuditReport,
    BreakSeal,
    CorrectionSubmission,
    CountedBatch,
    HandoffExcerpt,
    InspectionDesk,
    JenksNaturalBreaks,
    StationAlreadyRegistered,
    StaleRevision,
    RevisionConflict,
    UnknownSequence,
    audit_window,
    stable_sum_squared_deviations,
)
from jenkspy.audit import InspectionDesk as CanonicalDesk
from jenkspy.inspection import InspectionDesk as InspectionShimDesk
from jenkspy.inventory import audit_window as inventory_audit_window
from jenkspy.ledger import StationLedger


def make_seal():
    jnb = JenksNaturalBreaks(n_classes=2)
    jnb.fit([0, 2, 10, 12])
    assert jnb.inner_breaks_ == [2]
    return jnb, BreakSeal.from_jnb(jnb)


class CanonicalNumberedScenariosTestCase(unittest.TestCase):
    def setUp(self):
        self.jnb, self.seal = make_seal()
        self.desk = InspectionDesk()
        self.batch = CountedBatch([0, 4, 8, 12])
        self.station = self.desk.register_station("S1", self.batch, seal=self.seal)

    def test_training_seal_is_signed_and_dispatches_like_predict(self):
        self.assertEqual(self.jnb.breaks_, [0, 2, 12])
        self.assertEqual(list(self.seal.inner_breaks), [2.0])
        self.assertTrue(self.seal.verify())
        self.assertIn("SEAL-2C-", self.seal.seal_id)
        grid = [-100, -1, 0, 2, 2.0, 3, 9, 10, 12, 100, 1e9]
        for value in grid:
            self.assertEqual(
                self.seal.label_of(value),
                int(self.jnb.predict(value)),
                msg=f"label mismatch for {value}",
            )
        self.assertEqual(self.seal.label_of(2), 0)
        self.assertEqual(self.seal.label_of(10**9), 1)
        self.assertEqual(self.seal.label_of(-10**9), 0)

    def test_first_registration_visits_every_sample_once(self):
        self.assertEqual(self.batch.reads, 4)
        self.assertEqual(self.batch.indexes_read, [0, 1, 2, 3])
        self.assertEqual(self.station.access_summary()["totals"]["registration_samples_read"], 4)

    def test_window_one_acceptance_numbers(self):
        report = self.desk.audit("S1", 1, 4)
        self.assertIsInstance(report, AuditReport)
        self.assertEqual(report.counts, (1, 3))
        self.assertAlmostEqual(report.total_ss, 80.0, places=12)
        self.assertEqual(report.within_group_ss, (0.0, 32.0))
        self.assertAlmostEqual(report.within_ss, 32.0, places=12)
        self.assertAlmostEqual(report.explained_ss, 48.0, places=12)
        self.assertEqual(report.ratio, 3 / 5)
        self.assertEqual(report.ratio_fraction, (3, 5))
        self.assertEqual(report.ratio_exact, Fraction(3, 5))
        self.assertAlmostEqual(report.ratio, 0.6, places=12)
        self.assertEqual(report.first_original_numbers, (1, 2))
        self.assertEqual(report.audited_original_numbers, (1, 2, 3, 4))
        self.assertEqual(report.seal.signature, self.seal.signature)
        self.assertEqual(tuple(report.seal.inner_breaks), (2.0,))
        self.assertTrue(report.verify_seal())

    def test_first_two_numbers_before_correction(self):
        report = self.desk.audit("S1", 1, 2)
        self.assertEqual(report.counts, (1, 1))
        self.assertAlmostEqual(report.total_ss, 8.0, places=12)
        self.assertEqual(report.within_ss, 0.0)
        self.assertEqual(report.ratio, 1.0)
        self.assertEqual(report.ratio_fraction, (1, 1))
        self.assertEqual(report.first_original_numbers, (1, 2))

    def test_correction_third_original_and_resend(self):
        before_first_two = self.desk.audit("S1", 1, 2).to_dict()

        receipt = self.desk.correct("S1", 3, 2, revision=1)
        self.assertEqual(receipt.seq, 2)
        self.assertEqual(receipt.original_no, 3)
        self.assertEqual(receipt.revision, 1)
        self.assertTrue(receipt.crossed_bin)
        self.assertEqual((receipt.old_bin, receipt.new_bin), (1, 0))
        self.assertFalse(receipt.duplicate)

        resend = self.desk.correct("S1", 3, 2, revision=1)
        self.assertTrue(resend.duplicate)
        self.assertEqual(resend.seq, 2)
        self.assertEqual(self.desk.get_station("S1").seq, 2)

        resend_via_submission = self.desk.submit(
            CorrectionSubmission("S1", 3, 2, revision=1, submission_id="correction-3-r1")
        )
        self.assertTrue(resend_via_submission.duplicate)

        with self.assertRaises(RevisionConflict):
            self.desk.correct("S1", 3, 5, revision=1)

        report = self.desk.audit("S1", 1, 4)
        self.assertEqual(report.counts, (2, 2))
        self.assertAlmostEqual(report.total_ss, 83.0, places=12)
        self.assertEqual(report.within_group_ss, (2.0, 32.0))
        self.assertAlmostEqual(report.within_ss, 34.0, places=12)
        self.assertEqual(report.ratio, 49 / 83)
        self.assertEqual(report.ratio_fraction, (49, 83))
        self.assertEqual(report.ratio_exact, Fraction(49, 83))
        self.assertEqual(report.first_original_numbers, (1, 2))

        after_first_two = self.desk.audit("S1", 1, 2).to_dict()
        self.assertEqual(
            before_first_two["bins"], after_first_two["bins"],
            "querying only the first two original numbers must not change",
        )
        self.assertEqual(before_first_two["total_ss"], after_first_two["total_ss"])
        self.assertEqual(before_first_two["explained_ratio"], after_first_two["explained_ratio"])

    def test_history_reverse_query_by_station_global_seq(self):
        self.desk.correct("S1", 3, 2, revision=1)
        before = self.desk.audit("S1", 1, 4, as_of_seq=1)
        after = self.desk.audit("S1", 1, 4, as_of_seq=2)
        self.assertEqual((before.mode, before.seq, before.as_of_seq), ("historical", 1, 1))
        self.assertEqual(before.counts, (1, 3))
        self.assertEqual(before.ratio_fraction, (3, 5))
        self.assertEqual(after.counts, (2, 2))
        self.assertEqual(after.ratio_fraction, (49, 83))
        with self.assertRaises(UnknownSequence):
            self.desk.audit("S1", 1, 4, as_of_seq=99)
        sequences = self.desk.get_station("S1").available_sequences()
        self.assertEqual(sequences, (1, 2))

    def test_constant_interval_has_no_nan_ratio(self):
        self.desk.register_station("CONST", [4, 4], jnb=self.jnb)
        report = self.desk.audit("CONST", 1, 2)
        self.assertIsNone(report.ratio)
        self.assertEqual(report.ratio_status, "constant_window")
        self.assertIsNotNone(report.ratio_reason)
        self.assertEqual(report.counts, (0, 2))
        self.assertEqual(report.total_ss, 0.0)
        self.assertEqual(report.within_ss, 0.0)
        payload = json.loads(report.to_json())
        self.assertIsNone(payload["explained_ratio"])
        self.assertNotIn("NaN", json.dumps(payload["explained_ratio"]))
        self.assertFalse(any(isinstance(v, float) and math.isnan(v) for v in [report.ratio]))

    def test_empty_window_has_distinct_reason(self):
        report = self.desk.audit("S1", 9, 12)
        self.assertIsNone(report.ratio)
        self.assertEqual(report.ratio_status, "empty_window")
        self.assertIsNotNone(report.ratio_reason)
        self.assertEqual(report.counts, (0, 0))
        self.assertEqual(report.audited_original_numbers, ())
        inverted = self.desk.audit("S1", 4, 2)
        self.assertEqual(inverted.ratio_status, "empty_window")
        self.assertIsNone(inverted.ratio)

    def test_standalone_audit_window_matches_ledger(self):
        direct = audit_window(self.jnb, [0, 4, 8, 12], 1, 4)
        self.assertEqual(direct.counts, (1, 3))
        self.assertEqual(direct.ratio_fraction, (3, 5))
        direct2 = inventory_audit_window(self.seal, [0, 4, 2, 12])
        self.assertEqual(direct2.counts, (2, 2))
        self.assertEqual(direct2.ratio_fraction, (49, 83))
        jnb_report = self.jnb.audit_window([0, 4, 8, 12])
        self.assertEqual(jnb_report.counts, (1, 3))
        self.assertIsInstance(self.jnb.seal(), BreakSeal)


class TraceabilityAndHandoffTestCase(unittest.TestCase):
    def test_report_round_trip_carries_signature_interval_and_numbers(self):
        jnb, seal = make_seal()
        desk = InspectionDesk()
        desk.register_station("S", [0, 4, 8, 12], seal=seal)
        report = desk.audit("S", 2, 4, include_members=True)
        data = report.to_dict()
        self.assertEqual(data["seal"]["signature"], seal.signature)
        self.assertEqual(data["interval"], {"start": 2, "end": 4, "numbering": "1-based-inclusive"})
        self.assertEqual(data["audited_original_numbers"], [2, 3, 4])
        self.assertEqual(data["bins"][1]["original_numbers"], [2, 3, 4])
        restored = AuditReport.from_dict(data)
        self.assertEqual(restored.counts, report.counts)
        self.assertEqual(restored.ratio_fraction, report.ratio_fraction)
        self.assertEqual(restored.seal.signature, seal.signature)
        self.assertTrue(restored.verify_seal())
        json.loads(report.to_json())

    def test_saved_handoff_is_frozen_against_later_current_results(self):
        jnb, seal = make_seal()
        desk = InspectionDesk()
        desk.register_station("S", [0, 4, 8, 12], seal=seal)
        excerpt = desk.save_handoff("S", 1, 4, label="交接摘录-v1")
        self.assertIsInstance(excerpt, HandoffExcerpt)
        self.assertEqual(excerpt.saved_seq, 1)
        self.assertTrue(excerpt.verify())
        self.assertEqual(excerpt.report.ratio_fraction, (3, 5))

        desk.correct("S", 3, 2, revision=1)
        current = desk.audit("S", 1, 4)
        self.assertEqual(current.ratio_fraction, (49, 83))
        self.assertEqual(excerpt.report.ratio_fraction, (3, 5))
        self.assertTrue(excerpt.verify())

        restored = HandoffExcerpt.from_json(excerpt.to_json())
        self.assertTrue(restored.verify())
        self.assertEqual(restored.report.counts, (1, 3))
        self.assertEqual(restored.excerpt_id, excerpt.excerpt_id)
        self.assertEqual(len(desk.list_handoffs()), 1)
        with self.assertRaises(Exception):
            desk.get_handoff("HX-NOPE")


class RevisionHistoryAndStationsTestCase(unittest.TestCase):
    def test_cross_bin_correction_changing_bin_first_number(self):
        jnb, seal = make_seal()
        desk = InspectionDesk()
        # #1=0 is the first member of bin 0; correcting it above the break moves
        # it to bin 1, so bin 0's first original number changes 1 -> 3 (#3=1).
        desk.register_station("ST-A", [0, 10, 1, 12, 3], seal=seal)
        before = desk.audit("ST-A", 1, 5, as_of_seq=1)
        self.assertEqual(before.first_original_numbers, (1, 2))

        receipt = desk.correct("ST-A", 1, 20, revision=1)
        self.assertTrue(receipt.crossed_bin)
        # #1 leaves bin 0 (its first moves to #3) and enters bin 1 where it
        # becomes that bin's new first (#1 < previous first #2).
        self.assertEqual(receipt.bins_first_changed, (0, 1))
        self.assertEqual(receipt.first_before, (1, 2))
        self.assertEqual(receipt.first_after, (3, 1))

        after = desk.audit("ST-A", 1, 5, as_of_seq=2)
        self.assertEqual(after.first_original_numbers, (3, 1))
        historical_before = desk.audit("ST-A", 1, 5, as_of_seq=1)
        self.assertEqual(historical_before.first_original_numbers, (1, 2))
        current = desk.audit("ST-A", 1, 5)
        self.assertEqual(current.first_original_numbers, (3, 1))

    def test_adjacent_stations_both_numbered_from_one_are_isolated(self):
        jnb, seal = make_seal()
        desk = InspectionDesk()
        desk.register_station("ST-A", [0, 10, 1, 12, 3], seal=seal)
        desk.register_station("ST-B", [5, 0, 7, 1, 9], seal=seal)
        self.assertEqual(desk.audit("ST-A", 1, 5).first_original_numbers, (1, 2))
        self.assertEqual(desk.audit("ST-B", 1, 5).first_original_numbers, (2, 1))

        desk.correct("ST-A", 1, 20, revision=1)
        desk.correct("ST-B", 2, 2, revision=1)

        station_a = desk.get_station("ST-A")
        station_b = desk.get_station("ST-B")
        self.assertEqual(station_a.seq, 2)
        self.assertEqual(station_b.seq, 2)
        self.assertEqual(station_b.values[1], 2.0)
        self.assertEqual(station_a.values[0], 20.0)
        # Station B's correction at its own #2 (value 0 -> 2, still bin 0 because
        # break is 2 and equality stays low) must not touch station A's firsts.
        self.assertEqual(desk.audit("ST-B", 1, 5).first_original_numbers, (2, 1))
        self.assertEqual(desk.audit("ST-A", 1, 5).first_original_numbers, (3, 1))
        # Historical points are per-station sequences, not merged per-observation
        # revision numbers: B seq 1 is still its registered state.
        b_hist = desk.audit("ST-B", 1, 5, as_of_seq=1)
        self.assertEqual(b_hist.first_original_numbers, (2, 1))
        self.assertEqual(b_hist.counts, (2, 3))

    def test_register_once_per_station_and_unknown_station(self):
        _, seal = make_seal()
        desk = InspectionDesk()
        desk.register_station("X", [1, 2], seal=seal)
        with self.assertRaises(StationAlreadyRegistered):
            desk.register_station("X", [3, 4], seal=seal)
        with self.assertRaises(Exception):
            desk.audit("missing", 1, 1)

    def test_revision_must_increase_per_original_number(self):
        _, seal = make_seal()
        ledger = StationLedger("S", seal, [0, 4, 8, 12])
        ledger.correct(3, 2, revision=1)
        ledger.correct(3, 3, revision=2)
        self.assertEqual(ledger.values[2], 3.0)
        with self.assertRaises(RevisionConflict):
            ledger.correct(3, 4, revision=2)
        ledger.correct(1, 10, revision=5)
        with self.assertRaises(StaleRevision):
            ledger.correct(1, 11, revision=3)
        # Omitting revision auto-assigns the next increasing revision.
        receipt = ledger.correct(3, 7)
        self.assertEqual(receipt.revision, 3)


class AccessScaleTestCase(unittest.TestCase):
    def test_repeated_queries_and_corrections_are_sublinear(self):
        _, seal = make_seal()
        n_samples = 4000
        rng = random.Random(59979)
        values = [rng.randint(0, 30) for _ in range(n_samples)]
        counted = CountedBatch(values)
        desk = InspectionDesk()
        desk.register_station("BIG", counted, seal=seal)
        self.assertEqual(counted.reads, n_samples)

        for _ in range(60):
            lo = rng.randint(1, n_samples)
            hi = min(n_samples, lo + rng.randint(1, 500))
            report = desk.audit("BIG", lo, hi)
            self.assertLess(report.access["tree_nodes_visited"], 200)
            self.assertEqual(report.access["raw_sample_reads"], 0)

        for original_no in [10, 1000, 2000, 3999]:
            desk.correct("BIG", original_no, rng.randint(0, 30), revision=1)
            window_report = desk.audit(
                "BIG", max(1, original_no - 5), min(n_samples, original_no + 5)
            )
            self.assertLess(window_report.access["tree_nodes_visited"], 60)

        # The counting source is never read again after one whole-batch register.
        self.assertEqual(counted.reads, n_samples)
        summary = desk.access_report()["BIG"]["totals"]
        self.assertEqual(summary["registration_samples_read"], n_samples)
        self.assertEqual(summary["correction_slot_accesses"], 4)
        self.assertGreater(summary["audit_tree_nodes_visited"], 0)

        # Historical query after corrections also walks only tree nodes.
        hist = desk.audit("BIG", 1, n_samples, as_of_seq=1)
        self.assertEqual(hist.mode, "historical")
        self.assertLess(hist.access["tree_nodes_visited"], 10)
        self.assertEqual(counted.reads, n_samples)

    def test_access_record_for_three_acceptance_phases(self):
        _, seal = make_seal()
        counted = CountedBatch([0, 4, 8, 12])
        desk = CanonicalDesk()
        desk.register_station("S", counted, seal=seal)
        register_scale = counted.reads
        desk.correct("S", 3, 2, revision=1)
        resend = desk.correct("S", 3, 2, revision=1)
        history = desk.audit("S", 1, 4, as_of_seq=2)
        totals = desk.access_report()["S"]["totals"]
        self.assertEqual(register_scale, 4)
        self.assertTrue(resend.duplicate)
        self.assertEqual(totals["correction_slot_accesses"], 1)
        self.assertEqual(totals["resend_duplicates"], 1)
        self.assertGreaterEqual(history.access["tree_nodes_visited"], 1)


class NumericalStabilityTestCase(unittest.TestCase):
    def test_large_common_offset_preserves_nonzero_group_ss(self):
        _, seal = make_seal()
        offset = 10**12
        small = [0, 4, 2, 12]
        shifted = [offset + v for v in small]

        desk_small = InspectionDesk()
        desk_small.register_station("small", small, seal=seal)
        report_small = desk_small.audit("small", 1, 4)

        desk_shift = InspectionDesk()
        desk_shift.register_station("shift", shifted, seal=seal)
        report_shift = desk_shift.audit("shift", 1, 4)

        # Under the training seal (inner break 2) every shifted reading is in the
        # upper bin; its within-bin SS must stay the nonzero 83 instead of
        # collapsing to zero through sum-of-squares cancellation.
        self.assertEqual(report_small.within_group_ss, (2.0, 32.0))
        self.assertEqual(report_shift.counts, (0, 4))
        self.assertAlmostEqual(report_shift.total_ss, 83.0, places=6)
        self.assertAlmostEqual(report_shift.within_group_ss[1], 83.0, places=6)
        self.assertNotAlmostEqual(report_shift.within_group_ss[1], 0.0, places=6)

        # A seal whose break sits at the same relative position reproduces the
        # exact small-window decomposition under the huge offset.
        offset_seal = BreakSeal.from_breaks([offset, offset + 2, offset + 12])
        desk_offset = InspectionDesk()
        desk_offset.register_station("offset", shifted, seal=offset_seal)
        report_offset = desk_offset.audit("offset", 1, 4)
        self.assertEqual(report_offset.counts, report_small.counts)
        self.assertEqual(report_offset.first_original_numbers, (1, 2))
        self.assertAlmostEqual(report_offset.total_ss, 83.0, places=6)
        self.assertAlmostEqual(report_offset.within_ss, 34.0, places=6)
        self.assertEqual(report_offset.ratio_fraction, (49, 83))

    def test_naive_cancellation_would_fail_but_welford_does_not(self):
        offset = 10**12
        values = [offset + 0, offset + 1, offset + 2]
        array_mean = sum(values) / len(values)
        naive_cancel = sum(v * v for v in values) - len(values) * array_mean**2
        self.assertEqual(naive_cancel, 0.0)  # demonstrates the cancellation trap
        mean, m2 = stable_sum_squared_deviations(values)
        self.assertAlmostEqual(m2, 2.0, places=6)
        report = audit_window(BreakSeal.from_breaks([offset - 1, offset + 1, offset + 3]), values)
        self.assertAlmostEqual(report.total_ss, 2.0, places=6)

    def test_random_windows_match_brute_force_reference(self):
        _, seal = make_seal()
        rng = random.Random(20261204)
        for trial in range(25):
            n_samples = rng.randint(1, 40)
            values = [rng.randint(-5, 20) for _ in range(n_samples)]
            desk = InspectionDesk()
            desk.register_station("R", values, seal=seal)
            for _ in range(8):
                lo = rng.randint(1, n_samples)
                hi = rng.randint(lo, n_samples)
                report = desk.audit("R", lo, hi)
                reference = audit_window(seal, values, lo, hi)
                self.assertEqual(report.counts, reference.counts)
                self.assertEqual(report.first_original_numbers, reference.first_original_numbers)
                self.assertAlmostEqual(report.total_ss, reference.total_ss, places=8)
                for got, expected in zip(report.within_group_ss, reference.within_group_ss):
                    self.assertAlmostEqual(got, expected, places=8)
                if reference.ratio_fraction is not None:
                    self.assertEqual(report.ratio_fraction, reference.ratio_fraction)
            if trial % 3 == 0:
                no = rng.randint(1, n_samples)
                new_value = rng.randint(-5, 20)
                desk.correct("R", no, new_value, revision=1)
                values[no - 1] = new_value
                report = desk.audit("R", 1, n_samples)
                reference = audit_window(seal, values, 1, n_samples)
                self.assertEqual(report.counts, reference.counts)
                self.assertAlmostEqual(report.total_ss, reference.total_ss, places=8)


class PackageSurfaceTestCase(unittest.TestCase):
    def test_all_import_paths_share_implementation(self):
        self.assertIs(InspectionShimDesk, CanonicalDesk)
        import jenkspy

        self.assertIs(jenkspy.InspectionDesk, InspectionDesk)
        self.assertTrue(hasattr(jenkspy, "验货台"))
        self.assertTrue(hasattr(jenkspy, "交接摘录"))
        self.assertTrue(callable(jenkspy.盘点窗口))

    def test_flexible_construction_and_interval_keyword(self):
        jnb, seal = make_seal()
        ledger = StationLedger(seal, [0, 4, 8, 12])
        self.assertEqual(ledger.station_id, "station")
        self.assertEqual(ledger.audit(interval=(1, 4)).ratio_fraction, (3, 5))

        named = StationLedger("C", [0, 4, 2, 12], seal=seal)
        self.assertEqual(named.audit(window=(1, 4)).ratio_fraction, (49, 83))

        from_jnb = StationLedger(jnb, [0, 4, 8, 12])
        self.assertEqual(from_jnb.seal.signature, seal.signature)

        keyword = StationLedger(values=[0, 4, 8, 12], station_id="K", jnb=jnb)
        self.assertEqual(keyword.station_id, "K")
        self.assertEqual(keyword.audit(1, 4).counts, (1, 3))

        desk = InspectionDesk(jnb)
        desk.register("D", [0, 4, 8, 12])
        self.assertEqual(desk.audit("D", interval=(1, 4)).ratio_fraction, (3, 5))
        self.assertEqual(desk.inspect("D", 1, 4).counts, (1, 3))

        with self.assertRaises(TypeError):
            StationLedger([1, 2, 3])
        with self.assertRaises(TypeError):
            ledger.audit()

    def test_existing_training_predict_usage_still_works(self):
        jnb = JenksNaturalBreaks(4)
        jnb.fit([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])
        self.assertEqual(list(jnb.inner_breaks_), [2.0, 5.0, 8.0])
        self.assertEqual(int(jnb.predict(15)), 3)
        self.assertEqual(list(jnb.predict([2.5, 3.5, 6.5])), [1, 1, 2])
        groups = jnb.group([2.5, 3.5, 6.5])
        self.assertEqual(len(groups), 4)
        self.assertEqual(list(groups[1]), [2.5, 3.5])


if __name__ == "__main__":
    unittest.main(verbosity=2)
