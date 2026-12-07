import copy
import hashlib
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gsb60168 import engine  # noqa: E402
from gsb60168.report import render_markdown  # noqa: E402


def _manifest():
    return engine.load_manifest()


def _report():
    return engine.build_report(_manifest())


def _order(report, order_id):
    return next(order for order in report["orders"] if order["order_id"] == order_id)


def _candidate(order_result, candidate_id):
    return next(
        candidate
        for candidate in order_result["candidate_results"]
        if candidate["candidate_id"] == candidate_id
    )


class FixtureContractTests(unittest.TestCase):
    def test_manifest_and_raw_bytes_are_consistent(self):
        manifest = _manifest()
        self.assertEqual(manifest["encoding"], "utf-8")
        self.assertEqual(manifest["offset_unit"], "byte")
        for order in manifest["orders"]:
            raw = engine.read_raw_bytes(order)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), order["raw_sha256"])
            self.assertEqual(raw.decode("utf-8"), order["raw_text"])
            for grant in order["grants"]:
                start, end = grant["span"]
                self.assertTrue(0 <= start <= end <= len(raw))
            for claim in order["claims"]:
                for span in claim["source_spans"]:
                    start, end = span
                    self.assertTrue(0 <= start <= end <= len(raw))

    def test_key_spans_resolve_to_intended_bytes(self):
        manifest = _manifest()
        orders = {order["order_id"]: order for order in manifest["orders"]}
        raw_01 = engine.read_raw_bytes(orders["WO-60168-01"])
        self.assertEqual(raw_01[82:83], b"N")  # scan-number id N
        self.assertEqual(raw_01[90:91], b"N")  # address direction N1
        self.assertEqual(raw_01[92:96], b"MAIN")  # first street
        self.assertEqual(raw_01[102:106], b"MAIN")  # post-intersection homograph
        self.assertEqual(raw_01[107:108], b"N")  # second-street trailing N

        raw_02 = engine.read_raw_bytes(orders["WO-60168-02"])
        self.assertEqual(raw_02[5:6], b"N")
        self.assertEqual(raw_02[13:14], b"N")
        self.assertEqual(raw_02[25:29], b"MAIN")

        raw_03 = engine.read_raw_bytes(orders["WO-60168-03"])
        self.assertEqual(raw_03[0:3], b"OAK")
        self.assertEqual(raw_03[3:4], b"-")
        self.assertEqual(raw_03[4:8], b"LAND")

        raw_04 = engine.read_raw_bytes(orders["WO-60168-04"])
        self.assertEqual(raw_04[42:45], "加".encode("utf-8"))
        self.assertEqual(raw_04[42:43], b"\xe5")  # cut range takes one byte of 加


class AdjudicationVerdictTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = _report()

    def test_overall_verdicts_match_spec(self):
        report = self.report
        expected = {
            ("WO-60168-01", "C01-KEEP-DIR"): "CONFIRMED_BOOKABLE",
            ("WO-60168-01", "C01-DEL-STRAY"): "REJECTED_FIELD_PROVENANCE",
            ("WO-60168-02", "C02-KEEP-DIR"): "NOT_CONFIRMED_EVIDENCE",
            ("WO-60168-02", "C02-DEL-STRAY"): "REJECTED_FIELD_PROVENANCE",
            ("WO-60168-03", "C03-MERGE"): "BOOKABLE",
            ("WO-60168-04", "C04-CUT"): "BLOCKED_HALF_CHAR_BOUNDARY",
        }
        for (order_id, candidate_id), status in expected.items():
            with self.subTest(candidate=candidate_id):
                self.assertEqual(
                    _candidate(_order(report, order_id), candidate_id)["status"],
                    status,
                )
        self.assertEqual(
            {item["candidate_id"] for item in report["bookable_candidates"]},
            {"C01-KEEP-DIR", "C03-MERGE"},
        )

    def test_confirmed_candidate_has_all_claims_and_both_evidence_rules(self):
        candidate = _candidate(_order(self.report, "WO-60168-01"), "C01-KEEP-DIR")
        self.assertTrue(candidate["claims_all_matched"])
        self.assertTrue(all(rec["matched"] for rec in candidate["claim_reconciliation"].values()))
        checks = candidate["evidence"]["checks"]
        self.assertTrue(checks["direction_from_first_street"]["passed"])
        self.assertTrue(checks["post_intersection_field_lower_half"]["passed"])
        geometry = checks["post_intersection_field_lower_half"]["geometry"]
        self.assertEqual(geometry["line_index"], 4)
        self.assertEqual(geometry["physical_line_count"], 5)
        self.assertGreaterEqual(geometry["byte_fraction"], 0.8)

        direction = checks["direction_from_first_street"]
        self.assertEqual(direction["direction_label"], "StreetNamePreDirectional")
        self.assertTrue(direction["direction_immediately_precedes_first_street"])
        self.assertTrue(direction["homographic_street_twice_distinct_sources"])
        self.assertTrue(direction["post_field_after_separator"])

        address_tags = candidate["tag_views"]["address_line"]["tags"]
        self.assertEqual(address_tags["StreetNamePreDirectional"], "N")
        self.assertEqual(address_tags["StreetName"], "MAIN")
        self.assertEqual(address_tags["SecondStreetName"], "MAIN N")

    def test_twin_upper_slip_fails_lower_half_but_passes_direction_rule(self):
        candidate = _candidate(_order(self.report, "WO-60168-02"), "C02-KEEP-DIR")
        self.assertTrue(candidate["claims_all_matched"])
        checks = candidate["evidence"]["checks"]
        self.assertTrue(checks["direction_from_first_street"]["passed"])
        lower = checks["post_intersection_field_lower_half"]
        self.assertFalse(lower["passed"])
        geometry = lower["geometry"]
        self.assertEqual(geometry["line_index"], 1)
        self.assertEqual(geometry["physical_line_count"], 7)
        self.assertLess(geometry["byte_fraction"], 0.2)
        self.assertFalse(geometry["lower_half_by_line"])
        self.assertFalse(geometry["lower_half_by_byte_midpoint"])

    def test_delete_direction_n_candidates_lose_confirmed_directional_claim(self):
        for order_id, candidate_id, claim_id in (
            ("WO-60168-01", "C01-DEL-STRAY", "D01-PRE-N"),
            ("WO-60168-02", "C02-DEL-STRAY", "D02-PRE-N"),
        ):
            candidate = _candidate(_order(self.report, order_id), candidate_id)
            self.assertFalse(candidate["claim_reconciliation"][claim_id]["matched"])
            self.assertFalse(candidate["claims_all_matched"])

    def test_merge_candidate_keeps_both_original_segments(self):
        candidate = _candidate(_order(self.report, "WO-60168-03"), "C03-MERGE")
        claim = candidate["claim_reconciliation"]["D03-OAKLAND"]
        self.assertTrue(claim["matched"])
        match = claim["match"]
        self.assertEqual(match["core"], "OAKLAND")
        self.assertEqual(match["source_spans"], [[0, 3], [4, 8]])
        self.assertEqual([segment["text"] for segment in match["segments"]], ["OAK", "LAND"])
        self.assertEqual(
            [segment["original_bytes_hex"] for segment in match["segments"]],
            ["4F 41 4B", "4C 41 4E 44"],
        )
        self.assertIn("OAKLAND AVE", candidate["cleaned_text"])
        self.assertEqual(candidate["address_display"], "OAKLAND AVE")

    def test_half_char_range_reports_original_offset_and_blocks(self):
        order = _order(self.report, "WO-60168-04")
        grant = order["grant_validation"][0]
        self.assertFalse(grant["valid"])
        violation = grant["boundary_violations"][0]
        self.assertEqual(violation["kind"], "cuts_utf8_character")
        self.assertEqual(violation["offset"], 43)
        self.assertEqual(violation["enclosing_character"], "加")
        self.assertEqual(violation["character_byte_span"], [42, 45])
        self.assertEqual(violation["character_utf8_hex"], "E5 8A A0")
        candidate = _candidate(order, "C04-CUT")
        self.assertEqual(candidate["status"], "BLOCKED_HALF_CHAR_BOUNDARY")
        self.assertFalse(candidate["bookable"])
        self.assertEqual(len(self.report["half_char_alerts"]), 1)

    def test_whole_multibyte_character_deletion_is_allowed(self):
        raw = "加急".encode("utf-8")
        ranges = engine.utf8_char_ranges(raw)
        self.assertEqual([item.byte_start for item in ranges], [0, 3])
        self.assertEqual(engine.check_span_boundaries(raw, [0, 6]), [])
        applied = engine.apply_deletions(raw, [[0, 3]])
        self.assertEqual(applied.cleaned_text, "急")
        self.assertEqual(applied.retained[0]["byte_start"], 3)


class ProvenanceAndFeeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = _report()

    def test_nbsp_verification_keeps_labels_identical(self):
        probes = {
            tuple(target["associated_candidates"]): target["probe"]
            for target in self.report["nbsp_verification"]
        }
        twin_probe = next(
            probe
            for associated, probe in probes.items()
            if "C01-KEEP-DIR" in associated
        )
        merge_probe = next(
            probe
            for associated, probe in probes.items()
            if "C03-MERGE" in associated
        )
        self.assertTrue(twin_probe["parse_equivalent"])
        self.assertTrue(merge_probe["parse_equivalent"])
        self.assertIn("C2 A0", twin_probe["nbsp_view"]["utf8_hex"])
        self.assertIn("C2 A0", merge_probe["nbsp_view"]["utf8_hex"])
        self.assertEqual(
            twin_probe["space_view"]["labels"],
            twin_probe["nbsp_view"]["labels"],
        )

    def test_same_display_group_keeps_distinct_sources(self):
        group = next(
            group
            for group in self.report["display_groups"]
            if group["display"] == "N MAIN ST & MAIN N ST UNIT 5B"
        )
        self.assertEqual(group["member_count"], 2)
        self.assertEqual(group["distinct_source_count"], 2)
        statuses = {member["candidate_id"]: member["status"] for member in group["members"]}
        self.assertEqual(statuses["C01-KEEP-DIR"], "CONFIRMED_BOOKABLE")
        self.assertEqual(statuses["C02-KEEP-DIR"], "NOT_CONFIRMED_EVIDENCE")
        sources = {member["source_sha256"] for member in group["members"]}
        self.assertEqual(len(sources), 2)

    def test_fee_ledger_and_swap_grouping(self):
        ledger = self.report["fee_ledger"]
        issued = ledger["groups_as_issued"]
        self.assertEqual(
            {member["grant_id"] for member in issued["200"]},
            {"G01-SCAN-N", "G02-SCAN-N"},
        )
        swapped = ledger["swap_experiment"]["groups_after_swap"]
        self.assertEqual(
            {member["grant_id"] for member in swapped["150"]},
            {"G01-SCAN-N"},
        )
        self.assertEqual(
            {member["grant_id"] for member in swapped["200"]},
            {"G02-SCAN-N", "G03-MERGE"},
        )
        swap_rows = {row["grant_id"]: row for row in ledger["swap_experiment"]["rows"]}
        self.assertEqual(swap_rows["G01-SCAN-N"]["fee_after_swap"], 150)
        self.assertEqual(swap_rows["G03-MERGE"]["fee_after_swap"], 200)

        scenario_ids = {scenario["id"] for scenario in ledger["swap_scenarios"]}
        self.assertEqual(scenario_ids, {"SWAP-TWINS", "SWAP-CROSS"})
        twins = next(
            scenario for scenario in ledger["swap_scenarios"] if scenario["id"] == "SWAP-TWINS"
        )
        self.assertEqual(twins["pair"], ["G01-SCAN-N", "G02-SCAN-N"])
        twin_rows = {row["grant_id"]: row for row in twins["rows"]}
        self.assertEqual(twin_rows["G01-SCAN-N"]["fee_after_swap"], 200)
        self.assertEqual(twin_rows["G02-SCAN-N"]["fee_after_swap"], 200)
        self.assertEqual(
            {member["grant_id"] for member in twins["groups_after_swap"]["200"]},
            {"G01-SCAN-N", "G02-SCAN-N"},
        )

    def test_verdicts_independent_of_fee_values(self):
        manifest = _manifest()
        mutated = copy.deepcopy(manifest)
        for order in mutated["orders"]:
            order["fee"] = 1 if order["order_id"] != "WO-60168-01" else 9999
            for grant in order["grants"]:
                grant["fee"] = 1000 + hash(grant["grant_id"]) % 5000
        mutated_report = engine.build_report(mutated)
        for order_id, candidate_id in (
            ("WO-60168-01", "C01-KEEP-DIR"),
            ("WO-60168-02", "C02-KEEP-DIR"),
            ("WO-60168-03", "C03-MERGE"),
            ("WO-60168-04", "C04-CUT"),
        ):
            original = _candidate(_order(self.report, order_id), candidate_id)["status"]
            mutated_status = _candidate(_order(mutated_report, order_id), candidate_id)["status"]
            self.assertEqual(original, mutated_status)

    def test_raw_byte_files_unchanged_by_adjudication(self):
        manifest = _manifest()
        before = {
            order["order_id"]: hashlib.sha256(engine.read_raw_bytes(order)).hexdigest()
            for order in manifest["orders"]
        }
        engine.build_report(manifest)
        after = {
            order["order_id"]: hashlib.sha256(engine.read_raw_bytes(order)).hexdigest()
            for order in manifest["orders"]
        }
        self.assertEqual(before, after)

    def test_markdown_report_contains_key_answers(self):
        markdown = render_markdown(self.report)
        for fragment in (
            "C01-KEEP-DIR",
            "C02-KEEP-DIR",
            "C03-MERGE",
            "C04-CUT",
            "43",
            "E5 8A A0",
            "NBSP",
            "费用互换",
            "OAK",
            "LAND",
            "同显示",
        ):
            self.assertIn(fragment, markdown)


if __name__ == "__main__":
    unittest.main()
