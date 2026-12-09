"""Tests for the GSB1109-PERSONAL-62357 Define-XML archive reconciliation desk.

These tests double as the executable acceptance plan for the prompt's
explicit requirements: two-contract reconciliation, explicit-blank vs
missing, same-name ItemRef identity, typed values with checkable clauses,
the three verdict classes, digest-bound batch signatures with scoped late
signing, and the 120k-row targeted-correction efficiency contract.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from odmlib.archive import (
    ContractIndex,
    ReconcileStatus,
    build_scenario,
    cli as archive_cli,
    compare_output_directories,
    discover_case,
    load_define_contract,
    reconcile_in_memory,
    run_correction_experiment,
    run_reconciliation,
    run_streaming,
)
from odmlib.archive.model import SignatureRecord
from odmlib.archive.signatures import SignatureLedger, build_signature_record, evaluate_batch
from odmlib.archive.numeric import exact_string, parse_exact


def _load_jsonl(path):
    records = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                records.append(json.loads(line))
    return records


class NumericExactTests(unittest.TestCase):
    def test_approved_conversions_are_exact(self):
        self.assertEqual(parse_exact("180") * parse_exact("1/18"), parse_exact("10"))
        celsius = (parse_exact("99") * parse_exact("5/9") + parse_exact("-160/9"))
        self.assertEqual(celsius, parse_exact("335/9"))
        self.assertEqual(exact_string(parse_exact("10.0")), "10")
        self.assertEqual(exact_string(parse_exact("37.5")), "37.5")

    def test_numeric_kinds(self):
        from odmlib.archive.numeric import token_numeric_kind

        self.assertEqual(token_numeric_kind("180", "integer"), "integer")
        self.assertEqual(token_numeric_kind("10.0", "float"), "decimal")
        self.assertEqual(token_numeric_kind("", "text"), "text")


class ScenarioContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="gsb62357-test-")
        cls.case_dir = os.path.join(cls.tmp, "case")
        cls.spec = build_scenario(cls.case_dir, narrative_only=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_case_layout_and_versions(self):
        layout = discover_case(self.case_dir)
        self.assertEqual(len(layout.contract_paths), 2)
        versions = sorted(
            load_define_contract(path, contract_id=os.path.splitext(os.path.basename(path))[0]).define_version
            for path in layout.contract_paths
        )
        self.assertEqual(versions, ["2.0", "2.1"])
        self.assertTrue(os.path.isfile(layout.sigs_path))
        self.assertTrue(layout.corrections_path and os.path.isfile(layout.corrections_path))

    def test_generated_contracts_load_in_odmlib(self):
        from odmlib.define_loader import XMLDefineLoader
        from odmlib.loader import ODMLoader

        for package, path in (
            ("define_2_0", self.spec.paths["contract_a"]),
            ("define_2_1", self.spec.paths["contract_b"]),
        ):
            with self.subTest(package=package):
                loader = ODMLoader(XMLDefineLoader(model_package=package))
                loader.open_odm_document(path)
                mdv = loader.MetaDataVersion()
                self.assertGreaterEqual(len(mdv.ItemDef), 3)

    def test_same_name_collision_is_indexed_by_itemref(self):
        contract_a = load_define_contract(self.spec.paths["contract_a"], contract_id="contract_a")
        index = ContractIndex([contract_a])
        self.assertTrue(any(collision["name"] == "ControlFlag" for collision in contract_a.name_collisions))

        vs_item, reason = index.resolve("contract_a", "IG.VS", "IT.VS.CTRLFL")
        self.assertEqual(reason, "")
        self.assertEqual(vs_item.item_oid, "IT.VS.CTRLFL")
        self.assertEqual([r.values for r in vs_item.ranges], [["10"], ["20"]])

        wrong_table, mismatch_reason = index.resolve("contract_a", "IG.LB", "IT.VS.CTRLFL")
        self.assertIsNone(wrong_table)
        self.assertIn("refusing cross-table value borrow", mismatch_reason)

        lb_item, _ = index.resolve("contract_a", "IG.LB", "IT.LB.CTRLFL")
        self.assertEqual([r.values for r in lb_item.ranges], [["0", "1"]])


class NarrativeReconciliationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="gsb62357-narrative-")
        cls.case_dir = os.path.join(cls.tmp, "case")
        build_scenario(cls.case_dir, narrative_only=True)
        cls.report = run_reconciliation(cls.case_dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_three_verdict_classes_are_distinct(self):
        counts = self.report.status_counts()
        self.assertEqual(
            counts,
            {
                ReconcileStatus.CONFIRMED.value: 1,
                ReconcileStatus.MULTIPLE_CANDIDATES.value: 1,
                ReconcileStatus.NO_COMMON_EXPLANATION.value: 1,
            },
        )
        by_measurement = {r.measurement_id: r for r in self.report.resolutions}
        self.assertEqual(by_measurement["M-STORY-GLU"].status, "confirmed")
        self.assertEqual(by_measurement["M-STORY-GLU"].common_value_exact, "10")
        ambiguous = by_measurement["M-STORY-TEMP-AMBIG"]
        self.assertEqual(ambiguous.status, "multiple_candidates")
        self.assertEqual([c["value_exact"] for c in ambiguous.candidates], ["37", "37.5"])
        self.assertEqual(by_measurement["M-STORY-GLU-CONTRA"].status, "no_common_explanation")

    def test_every_out_value_has_type_and_checkable_clause(self):
        for entry in self.report.entries:
            self.assertTrue(entry.clause.get("locator"), entry.summary_id)
            self.assertIn(entry.item_ref, entry.clause["locator"])
            self.assertTrue(entry.clauses)
            if entry.presence == "present" and entry.item_kind == "measurement":
                self.assertIn(entry.numeric_type, {"integer", "decimal"})
                self.assertIsNotNone(entry.value_exact)
                self.assertTrue(entry.conversion and entry.conversion["conversion_id"])

    def test_confirmed_pair_shares_one_original_value_with_actual_types(self):
        entries = {
            entry.summary_id: entry
            for entry in self.report.entries
            if entry.measurement_id == "M-STORY-GLU"
        }
        first = entries["S-STORY-GLU-A"]
        second = entries["S-STORY-GLU-B"]
        self.assertEqual(first.value_exact, "10")
        self.assertEqual(second.value_exact, "10")
        self.assertIsInstance(first.value, int)
        self.assertEqual(first.numeric_type, "integer")
        self.assertIsInstance(second.value, float)
        self.assertEqual(second.numeric_type, "decimal")
        self.assertEqual(first.define_version, "2.0")
        self.assertEqual(second.define_version, "2.1")
        self.assertIn("MT.CONV.GLU", [c.get("method_oid") for c in first.clauses])

    def test_explicit_blank_is_not_missing(self):
        blanks = [e for e in self.report.entries if e.summary_id in {"S-STORY-BLANK-1", "S-STORY-BLANK-2"}]
        self.assertEqual(len(blanks), 2)
        for entry in blanks:
            self.assertEqual(entry.presence, "explicit_blank")
            self.assertIsNone(entry.value)
            self.assertEqual(entry.resolution_status, "recorded_blank")
            self.assertIn("IT.LB.BLANKCTRL", entry.clause["locator"])
        absent_issues = [issue for issue in self.report.issues if issue.get("type") == "value_absent"]
        self.assertEqual(absent_issues, [])

    def test_same_named_control_keeps_own_table_value(self):
        entries = {e.summary_id: e for e in self.report.entries}
        lb = entries["S-STORY-CTRL-LB"]
        vs = entries["S-STORY-CTRL-VS"]
        self.assertEqual((lb.table_oid, lb.item_ref, lb.value), ("IG.LB", "IT.LB.CTRLFL", 0))
        self.assertEqual((vs.table_oid, vs.item_ref, vs.value), ("IG.VS", "IT.VS.CTRLFL", 17))
        self.assertIn("IG.LB", lb.clause["locator"])
        self.assertIn("IG.VS", vs.clause["locator"])
        self.assertIn("IT.VS.CTRLFL", vs.clause["locator"])
        self.assertNotIn("IT.LB.CTRLFL", vs.clause["locator"])

    def test_corrected_signatures_make_batches_conformant_with_history(self):
        batches = {b.batch_id: b for b in self.report.batches}
        for batch_id in ("BATCH-STORY-CONFIRM", "BATCH-STORY-AMBIG", "BATCH-STORY-CONTRA"):
            verdict = batches[batch_id]
            self.assertEqual(verdict.status, "conformant")
            self.assertTrue(verdict.effective_signature_id.endswith("-R2"))
            self.assertIn(verdict.effective_signature_id, verdict.reviewable_signature_ids)
            self.assertTrue(any(sid.endswith("-V1") for sid in verdict.reviewable_signature_ids))
            signature_kinds = {item["signature_id"]: item["kind"] for item in verdict.signatures}
            self.assertEqual(signature_kinds[f"{batch_id.replace('BATCH-STORY-', 'SIG-STORY-')}-V1"], "invalid_digest")
            r2_id = f"{batch_id.replace('BATCH-STORY-', 'SIG-STORY-')}-R2"
            self.assertEqual(signature_kinds[r2_id], "valid")


class SignatureScopeTests(unittest.TestCase):
    def _rows(self):
        return [
            {"row_id": f"r{index}", "summary_id": f"r{index}", "batch_id": "B1", "value": index}
            for index in range(1, 5)
        ]

    def test_late_partial_signature_only_covers_its_scope_and_old_signature_remains(self):
        rows = self._rows()
        old = build_signature_record("SIG-OLD", "B1", "signer-a", rows, signed_seq=1)
        late_rows = [row for row in rows if row["row_id"] in {"r3", "r4"}]
        late = build_signature_record(
            "SIG-LATE", "B1", "signer-b", late_rows, signed_seq=2,
            scope={"row_ids": ["r3", "r4"]}, replaces="SIG-OLD",
        )
        ledger = SignatureLedger([old, late])
        verdict = evaluate_batch("B1", rows, ledger)
        self.assertEqual(verdict.status, "conformant")
        self.assertEqual(verdict.effective_signature_id, "SIG-OLD")
        self.assertEqual(verdict.row_signature_map["r1"], "SIG-OLD")
        self.assertEqual(verdict.row_signature_map["r2"], "SIG-OLD")
        self.assertEqual(verdict.row_signature_map["r3"], "SIG-LATE")
        self.assertEqual(verdict.row_signature_map["r4"], "SIG-LATE")
        self.assertEqual(set(verdict.reviewable_signature_ids), {"SIG-OLD", "SIG-LATE"})
        self.assertTrue(all(item["valid"] for item in verdict.signatures))

    def test_union_of_scoped_signatures_is_conformant_scoped(self):
        rows = self._rows()
        first = build_signature_record(
            "SIG-A", "B1", "a", rows[:2], signed_seq=1, scope={"row_ids": ["r1", "r2"]}
        )
        second = build_signature_record(
            "SIG-B", "B1", "b", rows[2:], signed_seq=2, scope={"row_ids": ["r3", "r4"]}
        )
        verdict = evaluate_batch("B1", rows, SignatureLedger([first, second]))
        self.assertEqual(verdict.status, "conformant_scoped")
        self.assertEqual(len(verdict.row_signature_map), 4)

    def test_tampered_rows_break_digest_and_batch(self):
        rows = self._rows()
        sig = build_signature_record("SIG-1", "B1", "a", rows)
        rows[0]["value"] = 999
        verdict = evaluate_batch("B1", rows, SignatureLedger([sig]))
        self.assertEqual(verdict.status, "non_conformant")
        self.assertIn("r1", verdict.uncovered_row_ids)
        self.assertTrue(any("digest mismatch" in reason for reason in verdict.reasons))

    def test_missing_signature_is_non_conformant(self):
        verdict = evaluate_batch("B1", self._rows(), SignatureLedger([]))
        self.assertEqual(verdict.status, "non_conformant")
        self.assertEqual(len(verdict.uncovered_row_ids), 4)


class InMemoryApiTests(unittest.TestCase):
    def test_reconcile_in_memory_accepts_contract_objects_and_dicts(self):
        tmp = tempfile.mkdtemp(prefix="gsb62357-mem-")
        try:
            case_dir = os.path.join(tmp, "case")
            build_scenario(case_dir, narrative_only=True)
            layout = discover_case(case_dir)
            contracts = [load_define_contract(path) for path in layout.contract_paths]
            rows = _load_jsonl(layout.rows_path)
            sig_records = _load_jsonl(layout.sigs_path)
            sig_records.extend(_load_jsonl(layout.corrections_path))

            report_objects = reconcile_in_memory(contracts, rows, sig_records)
            self.assertEqual(report_objects.status_counts()["confirmed"], 1)
            self.assertEqual(report_objects.status_counts()["multiple_candidates"], 1)
            self.assertEqual(report_objects.status_counts()["no_common_explanation"], 1)

            contract_dicts = [contract.to_dict() for contract in contracts]
            report_dicts = reconcile_in_memory(contract_dicts, rows, sig_records)
            self.assertEqual(report_dicts.status_counts(), report_objects.status_counts())
            serialized = report_dicts.to_dict()
            glu_entries = [
                entry for entry in serialized["entries"]
                if entry["measurement_id"] == "M-STORY-GLU"
            ]
            self.assertEqual(len(glu_entries), 2)
            self.assertTrue(all(entry["clause"]["locator"] for entry in glu_entries))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class StreamingIncrementalTests(unittest.TestCase):
    def test_medium_experiment_equivalence_and_resource_guards(self):
        work = tempfile.mkdtemp(prefix="gsb62357-exp-")
        try:
            result = run_correction_experiment(work, total_rows=6000, batch_size=200)
            self.assertTrue(result["all_passed"], json.dumps(result["checks"], indent=2))
            self.assertTrue(result["checks"]["outputs_identical_to_full_case"])
            self.assertTrue(result["checks"]["read_ratio_below_one_fifth"])
            self.assertTrue(result["checks"]["peak_memory_within_64MiB"])
            self.assertLess(result["metrics"]["read_ratio_row_bytes"], 0.2)
            self.assertLess(result["metrics"]["peak_tracemalloc_bytes"], 64 * 1024 * 1024)
            self.assertEqual(result["status_counts_corrected"]["multiple_candidates"], 1)
            self.assertEqual(result["status_counts_corrected"]["no_common_explanation"], 1)

            inc_dir = result["paths"]["out_incremental"]
            full_dir = result["paths"]["out_full_corrected"]
            comparison = compare_output_directories(inc_dir, full_dir)
            self.assertTrue(comparison["identical"])
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_cli_bench_entry_point(self):
        work = tempfile.mkdtemp(prefix="gsb62357-cli-")
        try:
            exit_code = archive_cli.main(["bench", "--work", work, "--rows", "2000", "--batch-size", "200"])
            self.assertEqual(exit_code, 0)
            self.assertTrue(os.path.isfile(os.path.join(work, "out_full_corrected", "report.json")))
        finally:
            shutil.rmtree(work, ignore_errors=True)


class AliasKeyApiTests(unittest.TestCase):
    def test_probe_style_alias_keys_and_alias_signatures(self):
        tmp = tempfile.mkdtemp(prefix="gsb62357-alias-")
        try:
            case_dir = os.path.join(tmp, "case")
            build_scenario(case_dir, narrative_only=True)
            layout = discover_case(case_dir)
            contracts = [load_define_contract(path) for path in layout.contract_paths]
            canonical_rows = _load_jsonl(layout.rows_path)

            rename = {
                "summary_id": "id",
                "batch_id": "batch",
                "contract_id": "contract",
                "table_oid": "group_oid",
                "item_ref": "item_oid",
                "define_version": "version",
                "item_name": "name",
                "measurement_id": "measurement",
                "raw_value": "value",
                "raw_range": "range",
            }
            alias_rows = []
            for row in canonical_rows:
                alias_row = {}
                for key, value in row.items():
                    alias_row[rename.get(key, key)] = value
                alias_rows.append(alias_row)

            alias_sigs = []
            for batch_id in ("BATCH-STORY-CONFIRM", "BATCH-STORY-AMBIG", "BATCH-STORY-CONTRA"):
                batch_rows = [row for row in alias_rows if row["batch"] == batch_id]
                sig = build_signature_record(f"SIG-ALIAS-{batch_id}", batch_id, "alias-signer", batch_rows)
                alias_sigs.append({
                    "sig_id": sig.signature_id,
                    "batch": sig.batch_id,
                    "signed_by": sig.signer,
                    "timestamp": sig.signed_at,
                    "seq": sig.signed_seq,
                    "scope": sig.scope,
                    "content_digest": sig.digest,
                })

            report = reconcile_in_memory(contracts, alias_rows, alias_sigs)
            self.assertEqual(report.status_counts()["confirmed"], 1)
            self.assertEqual(report.status_counts()["multiple_candidates"], 1)
            self.assertEqual(report.status_counts()["no_common_explanation"], 1)
            self.assertTrue(all(batch.status == "conformant" for batch in report.batches))
            blanks = [e for e in report.entries if e.presence == "explicit_blank"]
            self.assertEqual(len(blanks), 2)
            ctrl_vs = next(e for e in report.entries if e.item_ref == "IT.VS.CTRLFL")
            self.assertEqual((ctrl_vs.table_oid, ctrl_vs.value), ("IG.VS", 17))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(os.environ.get("GSB_ARCHIVE_FULL_BENCH") == "1", "set GSB_ARCHIVE_FULL_BENCH=1 to run the 120k-row evidence run")
class FullScaleBenchmarkTests(unittest.TestCase):
    def test_120k_correction_experiment(self):
        work = tempfile.mkdtemp(prefix="gsb62357-full-")
        try:
            result = run_correction_experiment(work, total_rows=120_000, batch_size=200)
            self.assertTrue(result["all_passed"], json.dumps(result["checks"], indent=2))
            self.assertLess(result["metrics"]["read_ratio_row_bytes"], 0.2)
            self.assertLess(result["metrics"]["peak_tracemalloc_bytes"], 64 * 1024 * 1024)
            self.assertEqual(result["scale"]["actual_rows"], 120_000)
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
