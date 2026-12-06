import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import strict_rfc3339 as frozen
import duty_reconcile as dr

WORKSPACE = os.path.dirname(os.path.abspath(__file__))
CASES_DIR = os.path.join(WORKSPACE, "cases")

LEGAL_RULE = dr.OffsetRule.from_dict(dr.RULE_LEGAL)
WACKY_RULE = dr.OffsetRule.from_dict(dr.RULE_WACKY_MINUTE)

COLLISION_UTC = "1970-01-01T00:00:00Z"
COLLISION_LOCAL = "1970-01-01T00:30:00+00:30"


class TestFrozenFormatFacts(unittest.TestCase):
    def test_two_small_samples_collapse_to_identical_labels(self):
        for value in (-0.4e-6, 0.4e-6):
            self.assertEqual(dr.sign_utc(value), COLLISION_UTC)
            self.assertEqual(dr.sign_local_with_rule(value, LEGAL_RULE), COLLISION_LOCAL)
        self.assertEqual(dr.sign_utc(0.2e-6), COLLISION_UTC)
        self.assertEqual(dr.sign_local_with_rule(0.2e-6, LEGAL_RULE), COLLISION_LOCAL)

    def test_negative_0p6_rolls_to_previous_whole_second_with_999999(self):
        value = -0.6e-6
        self.assertEqual(dr.sign_utc(value), "1969-12-31T23:59:59.999999Z")
        local = dr.sign_local_with_rule(value, LEGAL_RULE)
        self.assertEqual(local, "1969-12-31T23:59:59.999999+00:00")

        reading = dr.parse_label(local)
        self.assertTrue(reading.valid)
        self.assertEqual(reading.kind, "local")
        self.assertEqual(reading.bucket_second, -1)
        self.assertEqual(reading.microsecond, 999999)
        self.assertEqual(reading.bucket_index, -1)
        self.assertEqual(reading.offset_seconds, 0)
        self.assertEqual(reading.wall_second, -1)

        utc_reading = dr.parse_label("1969-12-31T23:59:59.999999Z")
        self.assertEqual(utc_reading.bucket_second, -1)
        self.assertEqual(utc_reading.microsecond, 999999)

    def test_collision_local_label_reads_back_to_bucket_zero_with_plus_30min(self):
        reading = dr.parse_label(COLLISION_LOCAL)
        self.assertEqual(reading.bucket_second, 0)
        self.assertEqual(reading.microsecond, 0)
        self.assertEqual(reading.offset_seconds, 1800)
        self.assertEqual(reading.wall_second, 1800)

        roundtrip = frozen.rfc3339_to_timestamp(COLLISION_LOCAL)
        self.assertAlmostEqual(roundtrip, 0.0, delta=1e-6)

    def test_half_open_rule_intervals_keyed_on_bucket_second(self):
        self.assertEqual(LEGAL_RULE.offset_at(-1), 0)
        self.assertEqual(LEGAL_RULE.offset_at(0), 1800)
        self.assertEqual(LEGAL_RULE.offset_at(1), 1800)

    def test_non_whole_minute_rule_raises_format_anomaly_not_absence(self):
        with self.assertRaises(dr.LocalFormatAnomaly) as context:
            dr.sign_local_with_rule(0.4e-6, WACKY_RULE)
        anomaly = context.exception
        self.assertEqual(anomaly.code, dr.ANOMALY_NON_WHOLE_MINUTE)
        self.assertEqual(anomaly.rule_id, "R-WACKY-02")
        self.assertEqual(anomaly.bucket_second, 0)
        self.assertEqual(anomaly.offset_seconds, 1770)
        self.assertIn("整分钟", anomaly.message)

    def test_rounding_cell_half_microsecond(self):
        cell = dr.rounding_cell(dr.parse_label(COLLISION_UTC))
        self.assertAlmostEqual(cell.lo, -0.5e-6)
        self.assertAlmostEqual(cell.hi, 0.5e-6)
        for value in (-0.4e-6, 0.4e-6, 0.2e-6):
            self.assertTrue(cell.contains(value))

    def test_exact_binary_floats_are_used_not_decimal_printed_digits(self):
        formula = dr.EquidistantFormula(base=-50e-6, step=1e-6, count=100000)
        tier = formula.tier_value(50)
        self.assertNotEqual(tier, 0.0)
        self.assertEqual(repr(tier), "-6.776263578034403e-21")
        self.assertEqual(dr.sign_utc(tier), COLLISION_UTC)


class TestNarrativeScenarios(unittest.TestCase):
    def reconcile(self, builder):
        return dr.reconcile_case(builder())

    def group(self, result, group_id):
        groups = [g for g in result["groups"] if g["group_id"] == group_id]
        self.assertEqual(len(groups), 1)
        return groups[0]

    def test_scenario_a_label_only_is_pending_straddling_handover(self):
        result = self.reconcile(dr.demo_scenario_label_only)
        group = self.group(result, "G-LABEL-ONLY")
        self.assertEqual(group["verdict"], dr.STATUS_PENDING)
        self.assertEqual(group["verdict_zh"], "待核")
        patterns = set(group["possible_side_patterns"])
        self.assertIn(("before_handover",), patterns)
        self.assertIn(("after_handover",), patterns)
        values = sorted(b["assignments"]["S-COLLIDE"]["value_seconds"]
                       for b in group["feasible_bundles"])
        self.assertEqual(values, sorted([-0.4e-6, 0.4e-6]))
        sample_verdict = next(v for v in group["sample_verdicts"]
                              if v["sample_id"] == "S-COLLIDE")
        self.assertEqual(sample_verdict["status"], dr.STATUS_PENDING)
        self.assertEqual(set(sample_verdict["possible_sides"]),
                         {dr.SIDE_BEFORE, dr.SIDE_AFTER})
        sample = result["samples"][0]
        self.assertEqual(set(sample["possible_sides"]),
                         {dr.SIDE_BEFORE, dr.SIDE_AFTER})

    def test_scenario_b_all_receipts_confirm_positive_0p4(self):
        result = self.reconcile(dr.demo_scenario_full_evidence)
        group = self.group(result, "G-BATCH")
        self.assertEqual(group["verdict"], dr.STATUS_CONFIRMED)
        self.assertEqual(group["verdict_zh"], "确认")
        self.assertEqual(group["selected_rule"], "R-LEGAL-01")
        self.assertEqual(group["eligible_rules"], ["R-LEGAL-01"])

        feasible = group["feasible_bundles"]
        self.assertEqual(len(feasible), 1)
        bundle = feasible[0]
        self.assertEqual(bundle["rule_id"], "R-LEGAL-01")
        self.assertEqual(bundle["assignments"]["S-COLLIDE"]["value_seconds"], 0.4e-6)
        self.assertEqual(bundle["assignments"]["S-COLLIDE"]["side"], dr.SIDE_AFTER)
        self.assertEqual(bundle["assignments"]["S-CHECK"]["value_seconds"], 0.2e-6)
        self.assertEqual(bundle["assignments"]["S-CHECK"]["side"], dr.SIDE_AFTER)
        self.assertEqual(bundle["side_pattern"],
                         [dr.SIDE_AFTER, dr.SIDE_AFTER])

        per_sample = {v["sample_id"]: v for v in group["sample_verdicts"]}
        self.assertEqual(per_sample["S-COLLIDE"]["status"], dr.STATUS_CONFIRMED)
        self.assertEqual(per_sample["S-CHECK"]["status"], dr.STATUS_CONFIRMED)
        self.assertEqual(per_sample["S-COLLIDE"]["possible_sides"], [dr.SIDE_AFTER])

        rejected = group["rejected_bundles"]
        self.assertEqual(len(rejected), 1)
        rejected_bundle = rejected[0]
        self.assertEqual(rejected_bundle["assignments"]["S-COLLIDE"]["value_seconds"], -0.4e-6)
        self.assertEqual(rejected_bundle["failed_receipts"], ["R-GAP-01"])
        gap_check = next(c for c in rejected_bundle["receipt_checks"]
                        if c["receipt_id"] == "R-GAP-01")
        self.assertFalse(gap_check["ok"])
        self.assertIn("0.6", gap_check["detail"])

        self.assertIn("R-GAP-01", group["conflicting_receipts"])
        anomaly_codes = {(a["code"], a["rule_id"], a["sample_id"]) for a in result["anomalies"]}
        self.assertIn((dr.ANOMALY_NON_WHOLE_MINUTE, "R-WACKY-02", "S-COLLIDE"), anomaly_codes)
        self.assertIn((dr.ANOMALY_NON_WHOLE_MINUTE, "R-WACKY-02", "S-CHECK"), anomaly_codes)
        blocked_ids = {item["rule_id"] for item in group["ineligible_rules"]}
        self.assertIn("R-WACKY-02", blocked_ids)

    def test_scenario_c_negative_0p6_is_read_back_and_excluded(self):
        result = self.reconcile(dr.demo_scenario_negative_06)
        group = self.group(result, "G-VARIANT-06")
        self.assertEqual(group["verdict"], dr.STATUS_CONFIRMED)
        self.assertEqual(len(group["feasible_bundles"]), 1)
        self.assertEqual(
            group["feasible_bundles"][0]["assignments"]["S-COLLIDE-06"]["value_seconds"],
            0.4e-6,
        )
        sample = next(s for s in result["samples"] if s["sample_id"] == "S-COLLIDE-06")
        rejections = sample["label_rejections_by_rule"]["R-LEGAL-01"]
        self.assertEqual(len(rejections), 1)
        rejection = rejections[0]
        self.assertEqual(rejection["value"], -0.6e-6)
        self.assertIn("mismatch", rejection["reason"])
        self.assertTrue(
            rejection.get("actual_local", "").startswith("1969-12-31T23:59:59.999999")
            or rejection.get("actual_utc", "").startswith("1969-12-31T23:59:59.999999")
        )

    def test_scenario_d_format_anomaly_keeps_sample_and_pending(self):
        result = self.reconcile(dr.demo_scenario_rule_anomaly)
        self.assertEqual(len(result["samples"]), 1)
        self.assertEqual(result["samples"][0]["sample_id"], "S-WACKY-REC")
        group = self.group(result, "G-ANOMALY")
        self.assertEqual(group["verdict"], dr.STATUS_PENDING)
        self.assertEqual(group["verdict_zh"], "待核")
        self.assertEqual(group["eligible_rules"], [])
        codes = [a["code"] for a in result["anomalies"]]
        self.assertIn(dr.ANOMALY_NON_WHOLE_MINUTE, codes)
        anomaly = result["anomalies"][0]
        self.assertEqual(anomaly["rule_id"], "R-WACKY-02")
        self.assertEqual(anomaly["sample_id"], "S-WACKY-REC")
        self.assertIn("格式异常", group["rationale"])

    def test_scenario_e_big_roll_formula_resolves_without_full_enumeration(self):
        formula = dr.EquidistantFormula(base=-0.4e-6, step=0.2e-6, count=100000)
        cell = dr.rounding_cell(dr.parse_label(COLLISION_UTC))
        matched = formula.matched_components(cell)
        indices = [index for index, _component in matched]
        self.assertEqual(indices, [0, 1, 2, 3, 4])
        tiers = [formula.tier_value(index) for index in indices]
        self.assertEqual(tiers[0], -0.4e-6)
        self.assertEqual(tiers[2], 0.0)
        self.assertEqual(tiers[3], 0.2e-6)
        self.assertEqual(tiers[4], 0.4e-6)

        for index in indices:
            tier = formula.tier_value(index)
            self.assertEqual(dr.sign_utc(tier), COLLISION_UTC)
            self.assertEqual(dr.sign_local_with_rule(tier, LEGAL_RULE), COLLISION_LOCAL)

        huge = dr.EquidistantFormula(base=-0.4e-6, step=0.2e-6, count=1_000_000)
        huge_matched = huge.matched_components(cell)
        self.assertEqual([i for i, _ in huge_matched], [0, 1, 2, 3, 4])

        result = self.reconcile(dr.demo_scenario_big_roll)
        group = self.group(result, "G-BIG-ROLL")
        self.assertEqual(group["verdict"], dr.STATUS_CONFIRMED)
        self.assertEqual(len(group["feasible_bundles"]), 2)
        surviving_a = sorted(
            bundle["assignments"]["S-ROLL-A"]["value_seconds"]
            for bundle in group["feasible_bundles"]
        )
        self.assertEqual(surviving_a, [0.0, 0.4e-6])
        for bundle in group["feasible_bundles"]:
            self.assertEqual(bundle["assignments"]["S-ROLL-B"]["value_seconds"], 0.2e-6)
            self.assertEqual(bundle["side_pattern"], [dr.SIDE_AFTER, dr.SIDE_AFTER])

    def test_scenario_f_receipt_conflict_names_driver(self):
        result = self.reconcile(dr.demo_scenario_conflict)
        group = self.group(result, "G-CONFLICT")
        self.assertEqual(group["verdict"], dr.STATUS_CONFLICT)
        self.assertEqual(group["verdict_zh"], "无法一起签收")
        self.assertEqual(group["conflicting_receipts"], ["R-GAP-IMPOSSIBLE"])
        self.assertTrue(group["rejected_bundles"])
        for bundle in group["rejected_bundles"]:
            self.assertIn("R-GAP-IMPOSSIBLE", bundle["failed_receipts"])


class TestCaseFilesAndCli(unittest.TestCase):
    def test_shipped_json_cases_match_builder_verdicts(self):
        expected = {
            "label_collision_case.json": ("G-LABEL-ONLY", dr.STATUS_PENDING),
            "narrative_case.json": ("G-BATCH", dr.STATUS_CONFIRMED),
            "negative_0p6_case.json": ("G-VARIANT-06", dr.STATUS_CONFIRMED),
            "rule_anomaly_case.json": ("G-ANOMALY", dr.STATUS_PENDING),
            "big_roll_case.json": ("G-BIG-ROLL", dr.STATUS_CONFIRMED),
            "conflict_case.json": ("G-CONFLICT", dr.STATUS_CONFLICT),
        }
        for filename, (group_id, status) in expected.items():
            path = os.path.join(CASES_DIR, filename)
            with open(path, encoding="utf-8") as handle:
                case = json.load(handle)
            result = dr.reconcile_case(case)
            group = next(g for g in result["groups"] if g["group_id"] == group_id)
            self.assertEqual(group["verdict"], status, filename)

    def test_cli_demo_report_contains_determinations(self):
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = dr.main(["--demo"])
        self.assertEqual(exit_code, 0)
        text = output.getvalue()
        for marker in ("确认", "待核", "无法一起签收", "R-GAP-01", "R-VERIFY-02",
                       "1969-12-31T23:59:59.999999", "R-WACKY-02", "R-GAP-IMPOSSIBLE"):
            self.assertIn(marker, text)

    def test_cli_case_file_emits_json_verdict(self):
        path = os.path.join(CASES_DIR, "narrative_case.json")
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = dr.main([path])
        self.assertEqual(exit_code, 0)
        verdict = json.loads(output.getvalue())
        self.assertEqual(verdict["groups"][0]["verdict"], dr.STATUS_CONFIRMED)


class TestIntervalAndFormulaPrimitives(unittest.TestCase):
    def test_distance_range_and_window_overlap(self):
        cell = dr.FloatInterval(-0.5e-6, 0.5e-6)
        point = dr.FloatInterval(0.2e-6, 0.2e-6)
        low, high = cell.distance_range(point)
        self.assertEqual(low, 0.0)
        self.assertAlmostEqual(high, 0.7e-6)

        window_low, window_high = 0.1e-6, 0.3e-6
        self.assertFalse(high < window_low or low > window_high)

        far = dr.FloatInterval(10e-6, 10e-6)
        low, high = cell.distance_range(far)
        self.assertGreaterEqual(low, 9.5e-6)
        self.assertTrue(low > window_high)

    def test_equidistant_windows_matching(self):
        formula = dr.EquidistantFormula(base=0.0, step=1e-6, count=10, half_width=0.6e-6)
        matched = formula.matched_components(dr.FloatInterval(0.4e-6, 0.6e-6))
        indices = [index for index, _ in matched]
        self.assertEqual(indices, [0, 1])
        for index, component in matched:
            self.assertTrue(component.intersects(dr.FloatInterval(0.4e-6, 0.6e-6)))
        self.assertTrue(formula.contains(3.0e-6))
        self.assertTrue(formula.contains(3.5e-6))
        self.assertFalse(formula.contains(9.99e-6))
        self.assertFalse(formula.contains(20e-6))

    def test_symbolic_label_cell_group_with_gap_is_pending(self):
        case = {
            "case_id": "symbolic-gap",
            "handover_utc_second": 0,
            "rules": [dr.RULE_LEGAL],
            "samples": [
                {"id": "X", "utc_label": COLLISION_UTC, "local_label": COLLISION_LOCAL},
                {"id": "Y", "utc_label": COLLISION_UTC, "local_label": COLLISION_LOCAL},
            ],
            "receipts": [
                {"id": "R-G", "kind": "separation_window", "sample_id": "X",
                 "other_sample_id": "Y", "min_separation_seconds": 0.1e-6,
                 "max_separation_seconds": 0.3e-6},
            ],
            "groups": [{"id": "G-SYM", "sample_ids": ["X", "Y"]}],
        }
        result = dr.reconcile_case(case)
        group = result["groups"][0]
        self.assertEqual(group["verdict"], dr.STATUS_PENDING)
        self.assertTrue(group["symbolic_domains"])
        patterns = set(group["possible_side_patterns"])
        self.assertIn(("before_handover", "after_handover"), patterns)


class TestUpstreamEntryPointsUnchanged(unittest.TestCase):
    def test_original_two_format_entries_still_present_and_working(self):
        self.assertTrue(callable(frozen.timestamp_to_rfc3339_utcoffset))
        self.assertTrue(callable(frozen.timestamp_to_rfc3339_localoffset))
        self.assertEqual(
            frozen.timestamp_to_rfc3339_utcoffset(1364213431),
            "2013-03-25T12:10:31Z",
        )
        self.assertEqual(
            frozen.rfc3339_to_timestamp("1970-01-01T00:00:00Z"),
            0,
        )
        self.assertEqual(
            frozen.timestamp_to_rfc3339_utcoffset(851042397.1234),
            "1996-12-20T00:39:57.1234Z",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
