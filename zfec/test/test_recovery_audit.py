import unittest

import zfec
from zfec import recovery_audit as audit
from zfec import recovery_demo as demo


class ShareInventoryTest(unittest.TestCase):
    def test_duplicate_sharenums_count_once(self):
        batch = audit.Batch(
            "dup",
            [audit.Segment("S", 2, 3, 2)],
            [
                audit.Share("S", 0, "X", b"A"),
                audit.Share("S", 0, "X-copy", b"A"),
                audit.Share("S", 1, "Y", b"B"),
                audit.Share("S", 2, "Z", b"H"),
            ],
        )
        hyp = audit.Hypothesis("Z", {"S": frozenset({2})})
        result = audit.evaluate_segment(batch, batch.segments[0], hyp)
        self.assertEqual(result.status, "recovered")
        self.assertEqual(result.original, b"AB")
        self.assertEqual(result.available_sharenums, (0, 1, 2))
        self.assertEqual(result.duplicate_sharenums, (0,))
        self.assertEqual(result.used_sharenums, (0, 1))

    def test_unreadable_and_untrusted_shares_do_not_rescue_a_segment(self):
        batch = audit.Batch(
            "bad",
            [audit.Segment("S", 2, 3, 2)],
            [
                audit.Share("S", 0, "X", b"A"),
                audit.Share("S", 1, "Y", b"B", readable=False),
                audit.Share("S", 2, "Z", b"G", trusted_source=False),
            ],
        )
        hyp = audit.Hypothesis("Z", {"S": frozenset({2})})
        result = audit.evaluate_segment(batch, batch.segments[0], hyp)
        self.assertEqual(result.status, "pending")
        self.assertEqual(result.trusted_sharenums, (0,))
        self.assertIn(1, result.unreadable_sharenums)
        self.assertIn(2, result.untrusted_sharenums)

    def test_no_tail_control_never_invalidates_on_pending_short_segment(self):
        report = demo.batch_one_report(include_tail_signature=False, include_short_segment=True)
        self.assertEqual(report["valid_hypotheses"], ["Y", "Z"])
        # AB-short is pending under every hypothesis, but never invalidates one.
        for hyp in report["hypotheses"]:
            if hyp["id"] in ("Y", "Z"):
                self.assertTrue(hyp["valid"])
                self.assertEqual(hyp["segments"]["AB-short"]["status"], "pending")

    def test_pending_segment_never_borrows_a_suspect_share(self):
        batch = audit.Batch(
            "pending",
            [audit.Segment("S", 2, 3, 2), audit.Segment("T", 2, 3, 2)],
            [
                audit.Share("S", 0, "Z", b"A"),
                audit.Share("S", 1, "Y", b"B"),
                audit.Share("T", 0, "X", b"C"),
                audit.Share("T", 1, "Y", b"D"),
            ],
        )
        hyp = audit.Hypothesis("Z", {"S": frozenset({0})})
        s = audit.evaluate_segment(batch, batch.segments[0], hyp)
        t = audit.evaluate_segment(batch, batch.segments[1], hyp)
        self.assertEqual(s.status, "pending")
        self.assertEqual(s.trusted_sharenums, (1,))
        self.assertEqual(s.bad_sharenums, (0,))
        self.assertEqual(t.status, "recovered")
        self.assertEqual(t.original, b"CD")

    def test_trusted_share_disagreement_invalidates(self):
        batch = audit.Batch(
            "disagree",
            [audit.Segment("S", 2, 4, 2)],
            [
                audit.Share("S", 0, "X", b"A"),
                audit.Share("S", 1, "Y", b"B"),
                audit.Share("S", 2, "Z", b"G"),
                audit.Share("S", 3, "W", b"Z"),
            ],
        )
        hyp = audit.Hypothesis("Y", {"S": frozenset({1})})
        result = audit.evaluate_segment(batch, batch.segments[0], hyp)
        self.assertEqual(result.status, "invalid")
        self.assertEqual(result.inconsistent_sharenums, (3,))
        self.assertEqual(result.reason, "trusted_share_disagrees_with_recovery")


class BatchOneTest(unittest.TestCase):
    def test_signed_batch_selects_z_and_reopens_both_volumes(self):
        report = demo.batch_one_report(include_tail_signature=True)
        self.assertEqual(report["valid_hypotheses"], ["Z"])
        self.assertEqual(report["selection"]["hypothesis"], "Z")
        self.assertEqual(
            report["reopened"],
            [
                {"segment": "AB", "sharenums": [0, 1], "disks": ["X", "Y"], "original": "4142"},
                {"segment": "CD", "sharenums": [0, 1], "disks": ["X", "Y"], "original": "4344"},
            ],
        )
        self.assertEqual(
            [c["segment"] + str(c["index"]) for c in report["consensus"]["confirmed_region"]],
            ["AB0", "AB1", "CD0", "CD1"],
        )

    def test_batch_one_global_suspects_per_volume(self):
        report = demo.batch_one_report(include_tail_signature=True)
        self.assertEqual(report["global_suspects"]["AB"], ["Y", "Z"])
        self.assertEqual(report["global_suspects"]["CD"], ["X", "Z"])

    def test_single_signature_suspect_sets(self):
        report = demo.batch_one_report(include_tail_signature=True)
        checks = report["single_signature_checks"]
        self.assertEqual(checks["AB-first-A"]["suspects"], ["Y", "Z"])
        self.assertEqual(checks["CD-tail-D"]["suspects"], ["X", "Z"])
        self.assertEqual(checks["intersection"], ["Z"])

    def test_tail_signature_rejects_y_and_confirms_d(self):
        report = demo.batch_one_report(include_tail_signature=True)
        y = next(h for h in report["hypotheses"] if h["id"] == "Y")
        self.assertFalse(y["valid"])
        self.assertEqual(
            y["invalid"],
            [{"segment": "CD", "reason": "signed_byte_mismatch:D@1"}],
        )
        self.assertEqual(report["global_suspects"]["CD"], ["X", "Z"])

    def test_no_tail_signature_keeps_a_and_variable_candidates(self):
        report = demo.batch_one_report(include_tail_signature=False)
        self.assertEqual(report["valid_hypotheses"], ["Y", "Z"])
        confirmed = {(c["segment"], c["index"]): c["value"] for c in report["consensus"]["confirmed_region"]}
        self.assertEqual(confirmed[("AB", 0)], "0x41")
        variable = {(v["segment"], v["index"]): v for v in report["consensus"]["variable_positions"]}
        self.assertEqual(variable[("AB", 1)]["candidates"], ["0x42", "0xcb"])
        self.assertEqual(variable[("CD", 1)]["candidates"], ["0x44", "0xcb"])
        self.assertTrue(all(v["true_candidate_present"] for v in variable.values()))

    def test_missing_evidence_and_readback_are_explicit(self):
        report = demo.batch_one_report(include_tail_signature=False)
        missing = report["missing_evidence"]
        kinds = {m["kind"] for m in missing}
        self.assertEqual(kinds, {"pending_segment", "variable_position"})
        self.assertEqual(
            {(m["segment"], m.get("index")) for m in missing if m["kind"] == "variable_position"},
            {("AB", 1), ("CD", 1)},
        )
        self.assertEqual(report["reopened"], [])
        used = {
            (h["id"], seg): h["segments"][seg]["used_sharenums"]
            for h in report["hypotheses"]
            for seg in ("AB", "CD")
            if h["segments"][seg]["status"] == "recovered"
        }
        self.assertEqual(used[("Y", "AB")], [0, 2])
        self.assertEqual(used[("Y", "CD")], [0, 2])
        self.assertEqual(used[("Z", "AB")], [0, 1])
        self.assertEqual(used[("Z", "CD")], [0, 1])
        confirmed = {
            (c["segment"], c["index"]): c["value"]
            for c in report["consensus"]["confirmed_region"]
        }
        self.assertEqual(confirmed[("AB", 0)], "0x41")

    def test_short_segment_stays_pending_and_does_not_override(self):
        report = demo.batch_one_report(include_tail_signature=True)
        pending = {p["segment"]: p for p in report["consensus"]["pending_segments"]}
        self.assertIn("AB-short", pending)
        self.assertEqual(pending["AB-short"]["reason"], "not_recovered_under_every_valid_hypothesis")
        self.assertEqual(
            [r for r in report["reopened"] if r["segment"] == "AB"][0]["original"],
            "4142",
        )
        short = [s for s in report["hypotheses"][0]["segments"] if s == "AB-short"][0]
        self.assertEqual(report["hypotheses"][0]["segments"][short]["status"], "pending")


class BatchTwoTest(unittest.TestCase):
    def setUp(self):
        self.report = demo.batch_two_report()

    def test_four_hypotheses_all_consistent(self):
        self.assertEqual(self.report["valid_hypotheses"], ["H1", "H2", "H3", "H4"])
        for hyp in self.report["hypotheses"]:
            self.assertTrue(hyp["valid"], hyp)

    def test_altered_check_byte_changes_first_byte_when_share_zero_excluded(self):
        for segment, expected in (("AB", "0x44"), ("CD", "0x42"), ("EF", "0xb3")):
            entry = self.report["exclude_zero_redecode"][segment]
            self.assertEqual(entry["sharenums"], [1, 2])
            self.assertEqual(entry["first_byte"], expected)
            self.assertNotEqual(entry["original"][:2], {"AB": "41", "CD": "43", "EF": "45"}[segment])

    def test_both_complete_candidates_use_real_sharenums(self):
        for segment in ("AB", "CD", "EF"):
            candidates = self.report["complete_candidates"][segment]
            self.assertEqual([c["sharenums"] for c in candidates], [[0, 1], [1, 2]])
            self.assertEqual(candidates[0]["original"], {"AB": "4142", "CD": "4344", "EF": "4546"}[segment])
            self.assertNotEqual(candidates[0]["first_byte"], candidates[1]["first_byte"])

    def test_worst_case_check_plan_is_two_and_branches_differ(self):
        plan = self.report["check_plan"]
        self.assertEqual(plan["worst_case_checks"], 2)
        self.assertEqual(plan["check"], {"segment": "AB", "index": 0})
        branches = plan["branches"]
        self.assertEqual(len(branches), 2)
        self.assertEqual(branches[0]["hypotheses"], ["H1", "H2"])
        self.assertEqual(branches[1]["hypotheses"], ["H3", "H4"])
        self.assertEqual(branches[0]["next"]["check"], {"segment": "CD", "index": 0})
        self.assertEqual(branches[1]["next"]["check"], {"segment": "EF", "index": 0})

    def test_counterexample_uses_real_share_numbers(self):
        counter = self.report["counterexample"]
        for explanation in counter["explanations"]:
            self.assertEqual(len(explanation["used_shares"]), 3)
            for row in explanation["used_shares"]:
                self.assertEqual(len(row["sharenums"]), 2)
                self.assertEqual(len(set(row["sharenums"])), 2)
                self.assertEqual(len(row["disks"]), 2)

    def test_first_segment_result_chooses_remaining_check(self):
        plan = self.report["check_plan"]
        first = plan["branches"][1]
        self.assertEqual(first["next"]["check"]["segment"], "EF")
        # Taking the other branch would ask for segment 1 (CD), not segment 2.
        self.assertEqual(plan["branches"][0]["next"]["check"]["segment"], "CD")
        self.assertNotEqual(plan["branches"][0]["next"]["check"], plan["branches"][1]["next"]["check"])

    def test_denied_third_check_yields_two_explanations_with_different_bytes(self):
        counter = self.report["counterexample"]
        self.assertEqual(counter["still_consistent"], ["H3", "H4"])
        self.assertEqual(counter["differ_on"], "EF[0]")
        self.assertEqual(len(set(counter["values"])), 2)
        self.assertEqual(len(counter["explanations"]), 2)
        self.assertNotEqual(
            counter["explanations"][0]["segment_2_first_byte"],
            counter["explanations"][1]["segment_2_first_byte"],
        )

    def test_unrelated_volume_not_split_or_decoded(self):
        self.assertEqual(
            self.report["unrelated_volumes_skipped"],
            ["unrelated-ledger-volumes-not-in-this-audit"],
        )
        self.assertEqual([s["name"] for s in self.report["segments"]], ["AB", "CD", "EF"])


class PlanChecksUnitTest(unittest.TestCase):
    def test_cost_metric_and_impossible_when_no_check_distinguishes(self):
        batch = audit.Batch(
            "p",
            [audit.Segment("S", 2, 3, 2)],
            [
                audit.Share("S", 0, "X", b"A"),
                audit.Share("S", 1, "Y", b"B"),
                audit.Share("S", 2, "Z", b"H"),
            ],
        )
        predictions = {"H1": {"S": 0x41}, "H2": {"S": 0x41}}
        plan = audit.plan_checks(batch, predictions, ["H2", "H1"])
        self.assertEqual(plan["worst_case_checks"], 0)
        self.assertEqual(len(plan["hypotheses"]), 2)
        self.assertIn("0x41", plan["predicted_first_bytes"].values())


if __name__ == "__main__":
    unittest.main()
