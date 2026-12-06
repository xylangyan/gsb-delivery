#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
End-to-end acceptance walkthrough for the SPARQLWrapper local handoff exit.

Scenario (see GSB1109-PERSONAL-60136 task statement):

1. A set of SPARQL SELECT JSON responses with columns ``asset``, ``linked``
   and ``note``: an old handed-off sheet (original bnode numbering), a
   re-fetched continuation whose blank nodes were renumbered, and an unrelated
   answer sheet B that also contains ``b0``, the same language-tagged text and
   one fully unbound ``note``.
2. Two corroborating overlap rows each constrain the renaming; with only the
   continuation receipt, exactly two legal one-to-one correspondences remain.
   The invariant rows are confirmed first; the affected original cells carry
   their alternatives.
3. A later cross-reference row involving both ``asset`` and ``linked`` is
   satisfied by exactly one correspondence; adding the named decision receipt
   resolves the mapping uniquely.
4. Removing that decision receipt restores the ambiguous state while the
   originally determined rows stay confirmed.
5. Sheet B is read in the same bundle but stays in its own scope; its ``b0``
   is never mapped to A's ``b0``. Provenance is recorded for repeated
   occurrences, language tags, the empty literal and the unknown-domain
   datatype.
6. The new export's cell types are compared against the real
   ``SPARQLWrapper.SmartWrapper.Bindings`` Value attributes.

Run with the project virtualenv::

    .venv/bin/python scripts/handoff_verify.py

Optional ``--out DIR`` changes where the handoff/report JSON artifacts are
written (default: ``handoff-output/`` next to this repository).
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from SPARQLWrapper.SmartWrapper import Bindings  # noqa: E402
from SPARQLWrapper.handoff import (  # noqa: E402
    HandoffDocument,
    Sheet,
    analyze_document,
    compare_with_bindings,
    evaluate_link,
    export_handoff,
    reconcile,
    receipts_from_data,
)

FIXTURE_DIR = ROOT / "test" / "fixtures" / "handoff"

EXPECTED_MAPPING = {"b0": "b2", "b1": "b0", "b2": "b1", "b3": "b3"}
ALT_MAPPING = {"b0": "b2", "b1": "b0", "b2": "b3", "b3": "b1"}


class JsonResult(object):
    def __init__(self, payload):
        self._payload = payload

    def _convertJSON(self):
        return self._payload


class CheckReport(object):
    def __init__(self):
        self.passed = 0
        self.failures = []

    def check(self, label, condition, detail=""):
        if condition:
            self.passed += 1
            print("  [PASS] %s" % label)
        else:
            self.failures.append((label, detail))
            print("  [FAIL] %s%s" % (label, (" -- %s" % detail) if detail else ""))

    def section(self, title):
        print("\n=== %s ===" % title)


def load_json(name):
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description="Run the handoff scenario acceptance checks.")
    parser.add_argument("--out", default=str(ROOT / "handoff-output"), help="artifact output directory")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    checks = CheckReport()

    print("SPARQLWrapper handoff acceptance scenario")
    print("fixtures: %s" % FIXTURE_DIR)
    print("artifacts: %s" % out_dir)

    payload_old = load_json("a-old.json")
    payload_new = load_json("a-new.json")
    payload_b = load_json("b.json")
    receipts = receipts_from_data(load_json("receipts.json"))
    cont_receipt = next(item for item in receipts if item.receipt_id == "R-DEMO-CONT-01")
    xref_receipt = next(item for item in receipts if item.receipt_id == "R-DEMO-XREF-02")

    old_sheet = Sheet.from_json(payload_old, sheet_id="A-old", source_name="a-old.json")
    new_sheet = Sheet.from_json(payload_new, sheet_id="A-new", source_name="a-new.json")
    sheet_b = Sheet.from_json(payload_b, sheet_id="B", source_name="b.json")

    # ------------------------------------------------------------------
    checks.section("1. Faithful export vs existing SmartWrapper types")
    for payload, sheet, name in (
        (payload_old, old_sheet, "a-old.json"),
        (payload_new, new_sheet, "a-new.json"),
        (payload_b, sheet_b, "b.json"),
    ):
        smart = Bindings(JsonResult(payload))
        mismatches = compare_with_bindings(sheet, smart)
        checks.check(
            "%s: export types/lang/datatype/value/unbound match SmartWrapper" % name,
            mismatches == [],
            json.dumps(mismatches, ensure_ascii=False),
        )
        checks.check("%s: column order preserved" % name, sheet.vars == payload["head"]["vars"])
        checks.check("%s: every row occurrence kept (%d)" % (name, len(sheet.rows)), len(sheet.rows) == len(payload["results"]["bindings"]))

    smart_b = Bindings(JsonResult(payload_b))
    checks.check("B row 1 note is genuinely unbound (absent from SmartWrapper binding)", "note" not in smart_b.bindings[1])
    checks.check("empty literal in A row 3 linked is bound with value ''", old_sheet.cell(3, "linked").value == "")
    checks.check("language tag greeting@en preserved", old_sheet.cell(3, "asset").lang == "en")
    checks.check(
        "unknown-domain datatype URI preserved verbatim on B row 2 note",
        sheet_b.cell(2, "note").datatype == "https://unknown-domain.example/ns/datatype#mystery",
    )

    # ------------------------------------------------------------------
    checks.section("2. Local handoff export and replay of the old version")
    old_handoff_path = out_dir / "a-old-handoff.json"
    export_handoff([old_sheet], path=old_handoff_path)
    bundle_path = out_dir / "handoff-bundle.json"
    export_handoff([old_sheet, new_sheet, sheet_b], receipts, path=bundle_path)

    reread_old = HandoffDocument.read(old_handoff_path).sheet("A-old")
    checks.check("old handoff re-read with original bnode numbering", reread_old.bnode_labels() == ["b0", "b1", "b2", "b3"])
    checks.check("duplicate original rows both survive (indices 3 and 4)", [row.index for row in reread_old.rows[3:5]] == [3, 4])
    checks.check("replayed empty literal stays bound", reread_old.cell(3, "linked").kind == "literal" and reread_old.cell(3, "linked").value == "")
    checks.check("replayed unbound note stays absent", reread_old.cell(5, "note") is None)
    print("  wrote %s" % old_handoff_path)
    print("  wrote %s" % bundle_path)

    # ------------------------------------------------------------------
    checks.section("3. Overlap constraints: two legal renamings")
    overlap_report = reconcile(reread_old, new_sheet, [cont_receipt])
    (out_dir / "report-overlap.json").write_text(
        json.dumps(overlap_report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(overlap_report.report_text())

    checks.check("overlap-only status is ambiguous", overlap_report.status == "ambiguous", overlap_report.status)
    checks.check("exactly two legal one-to-one correspondences", len(overlap_report.candidates) == 2)
    mappings = {tuple(sorted(candidate.mapping.items())) for candidate in overlap_report.candidates}
    checks.check("the true continuation mapping is among the candidates", tuple(sorted(EXPECTED_MAPPING.items())) in mappings)
    checks.check("the swapped alternative is among the candidates", tuple(sorted(ALT_MAPPING.items())) in mappings)
    checks.check(
        "determined rows emitted first/unchanged: rows 0,1,3,4",
        [row.row for row in overlap_report.confirmed_rows()] == [0, 1, 3, 4],
        str([row.row for row in overlap_report.confirmed_rows()]),
    )
    ambiguous_keys = {(cell.row, cell.variable) for cell in overlap_report.ambiguous_cells()}
    checks.check(
        "affected original cells carry alternatives at (2,asset),(2,linked),(5,linked)",
        ambiguous_keys == {(2, "asset"), (2, "linked"), (5, "linked")},
        str(sorted(ambiguous_keys)),
    )
    alt_asset = next(cell for cell in overlap_report.ambiguous_cells() if (cell.row, cell.variable) == (2, "asset"))
    checks.check("(2,asset) b2 alternatives are new b1 / b3 with candidate refs",
                 {alt["new_label"] for alt in alt_asset.alternatives} == {"b1", "b3"} and len(alt_asset.alternatives) == 2)
    fixed_row0_asset = overlap_report.rows[0].cells[0]
    checks.check("overlap row 0 cross-variable b0 mapping is fixed (b0->b2)",
                 fixed_row0_asset.status == "confirmed" and fixed_row0_asset.resolution["value"] == "b2")

    # ------------------------------------------------------------------
    checks.section("4. Subsequent cross-reference on both variables decides")
    cross_link = xref_receipt.links[0]
    evaluations = [evaluate_link(candidate, reread_old, new_sheet, cross_link) for candidate in overlap_report.candidates]
    winning = [index for index, evaluation in enumerate(evaluations) if evaluation.satisfied]
    checks.check("exactly one candidate satisfies the cross-reference", winning == [0], str(winning))
    winner = overlap_report.candidates[winning[0]]
    checks.check("winning correspondence equals the true renumbering", winner.mapping == EXPECTED_MAPPING)
    win_checks = {check["variable"]: check for check in evaluations[winning[0]].checks}
    checks.check("cross-reference asset holds under winner (b2->b1)", win_checks["asset"]["ok"] and win_checks["asset"]["mapped_new_label"] == "b1")
    checks.check("cross-reference linked holds under winner (b3->b3)", win_checks["linked"]["ok"] and win_checks["linked"]["mapped_new_label"] == "b3")
    lose_checks = {check["variable"]: check for check in evaluations[1 - winning[0]].checks}
    checks.check("alternative fails the asset cross-reference", lose_checks["asset"]["ok"] is False)
    checks.check("alternative fails the linked cross-reference", lose_checks["linked"]["ok"] is False)

    # ------------------------------------------------------------------
    checks.section("5. Named decision receipt present -> unique mapping")
    full_report = reconcile(reread_old, new_sheet, receipts)
    (out_dir / "report-unique.json").write_text(
        json.dumps(full_report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(full_report.report_text())
    checks.check("full receipts yield unique status", full_report.status == "unique")
    checks.check("unique mapping is the expected one-to-one correspondence", full_report.unique_candidate.mapping == EXPECTED_MAPPING)
    checks.check("all six row occurrences confirmed", [row.row for row in full_report.confirmed_rows()] == [0, 1, 2, 3, 4, 5])
    checks.check("no ambiguous cells remain", full_report.ambiguous_cells() == [])

    # ------------------------------------------------------------------
    checks.section("6. Remove the decision receipt -> determined rows + ambiguity kept")
    removed_report = reconcile(reread_old, new_sheet, receipts, receipt_ids=["R-DEMO-CONT-01"])
    checks.check("after removing R-DEMO-XREF-02 status returns to ambiguous", removed_report.status == "ambiguous")
    checks.check("original determined rows are still rows 0,1,3,4", [row.row for row in removed_report.confirmed_rows()] == [0, 1, 3, 4])
    checks.check("ambiguity alternatives are retained on the same original cells",
                 {(cell.row, cell.variable) for cell in removed_report.ambiguous_cells()} == {(2, "asset"), (2, "linked"), (5, "linked")})

    # ------------------------------------------------------------------
    checks.section("7. Unrelated answer sheet B read together, separate scope")
    bundle = HandoffDocument.read(bundle_path)
    analysis = analyze_document(bundle).to_dict()
    (out_dir / "analysis.json").write_text(json.dumps(analysis, ensure_ascii=False, indent=2), encoding="utf-8")
    checks.check("B is listed as an unlinked independent scope", analysis["unlinked_sheets"] == ["B"], str(analysis["unlinked_sheets"]))

    b_vs_a = reconcile(reread_old, sheet_b, receipts)
    checks.check("A-old vs B without a linking receipt is unlinked", b_vs_a.status == "unlinked" and b_vs_a.linked is False)

    b_origins = [occ for occ in analysis["bnode_provenance"] if occ["sheet_id"] == "B"]
    checks.check(
        "B b0 occurrences keep provenance (rows 0 and 2, asset, source b.json)",
        b_origins == [
            {"sheet_id": "B", "source": "b.json", "row": 0, "variable": "asset", "label": "b0"},
            {"sheet_id": "B", "source": "b.json", "row": 2, "variable": "asset", "label": "b0"},
        ],
        json.dumps(b_origins, ensure_ascii=False),
    )
    shared_en_a = reread_old.cell(3, "asset")
    shared_en_b = sheet_b.cell(0, "linked")
    checks.check("identical greeting@en literals across A and B stay plain literals (no bnode merge)", shared_en_a.same_term(shared_en_b))
    checks.check("B unknown-domain datatype has row/variable provenance",
                any(occ["sheet_id"] == "B" and occ["row"] == 2 and occ["variable"] == "note"
                    and occ["datatype"] == "https://unknown-domain.example/ns/datatype#mystery"
                    for occ in analysis["datatype_provenance"]))
    checks.check("bundle analysis JSON is complete and serializable", bool(analysis["reconciliations"]))

    # ------------------------------------------------------------------
    print("\n=== summary ===")
    print("checks passed: %d" % checks.passed)
    if checks.failures:
        print("checks failed: %d" % len(checks.failures))
        for label, detail in checks.failures:
            print("  - %s %s" % (label, detail))
        print("HANDOFF VERIFICATION: FAILED")
        return 1
    print("HANDOFF VERIFICATION: ALL CHECKS PASSED (%d)" % checks.passed)
    print("artifacts written to %s" % out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
