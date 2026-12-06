# -*- coding: utf-8 -*-

"""Tests for the local handoff exit and blank-node reconciliation."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from SPARQLWrapper.SmartWrapper import Bindings
from SPARQLWrapper.handoff import (
    BNODE,
    CELL_AMBIGUOUS,
    HANDOFF_FORMAT,
    LITERAL,
    TYPED_LITERAL,
    UNBOUND,
    URI,
    HandoffDocument,
    Receipt,
    RowLink,
    Sheet,
    Term,
    analyze_document,
    compare_with_bindings,
    evaluate_link,
    export_handoff,
    main as handoff_main,
    reconcile,
    receipts_from_data,
    collect_datatype_provenance,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "handoff"

EXPECTED_MAPPING = {"b0": "b2", "b1": "b0", "b2": "b1", "b3": "b3"}
ALT_MAPPING = {"b0": "b2", "b1": "b0", "b2": "b3", "b3": "b1"}


class JsonResult(object):
    """Minimal QueryResult stand-in exposing ``_convertJSON``."""

    def __init__(self, payload):
        self._payload = payload

    def _convertJSON(self):
        return self._payload


def load_fixture(name):
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture
def payloads():
    return {
        "A-old": load_fixture("a-old.json"),
        "A-new": load_fixture("a-new.json"),
        "B": load_fixture("b.json"),
    }


@pytest.fixture
def sheets(payloads):
    return {
        "A-old": Sheet.from_json(payloads["A-old"], sheet_id="A-old", source_name="a-old.json"),
        "A-new": Sheet.from_json(payloads["A-new"], sheet_id="A-new", source_name="a-new.json"),
        "B": Sheet.from_json(payloads["B"], sheet_id="B", source_name="b.json"),
    }


@pytest.fixture
def receipts():
    return receipts_from_data(load_fixture("receipts.json"))


@pytest.fixture
def cont_receipt(receipts):
    return next(receipt for receipt in receipts if receipt.receipt_id == "R-DEMO-CONT-01")


@pytest.fixture
def xref_receipt(receipts):
    return next(receipt for receipt in receipts if receipt.receipt_id == "R-DEMO-XREF-02")


def smart_bindings(payload):
    return Bindings(JsonResult(payload))


def test_fixture_set_has_asset_linked_note_columns(payloads):
    for name, payload in payloads.items():
        assert payload["head"]["vars"] == ["asset", "linked", "note"]
        assert payload["results"]["bindings"]


def test_export_preserves_column_order_and_every_row_occurrence(sheets):
    old = sheets["A-old"]
    assert old.vars == ["asset", "linked", "note"]
    assert [row.index for row in old.rows] == [0, 1, 2, 3, 4, 5]
    assert len(old.rows) == 6

    duplicate_one = old.rows[3]
    duplicate_two = old.rows[4]
    assert duplicate_one.index == 3
    assert duplicate_two.index == 4
    assert duplicate_one.cells == duplicate_two.cells or all(
        a is not None and b is not None and a.same_term(b)
        for a, b in zip(duplicate_one.cells, duplicate_two.cells)
    )


def test_export_preserves_rdf_type_language_datatype_empty_literal_and_unbound(sheets):
    old = sheets["A-old"]

    greeting = old.cell(3, "asset")
    assert greeting.kind == LITERAL
    assert greeting.value == "greeting"
    assert greeting.lang == "en"
    assert greeting.datatype is None

    empty_literal = old.cell(3, "linked")
    assert empty_literal.kind == LITERAL
    assert empty_literal.value == ""
    assert empty_literal.lang is None
    assert empty_literal is not None

    typed_count = old.cell(3, "note")
    assert typed_count.kind == TYPED_LITERAL
    assert typed_count.value == "7"
    assert typed_count.datatype == "http://www.w3.org/2001/XMLSchema#integer"

    asset_uri = old.cell(5, "asset")
    assert asset_uri.kind == URI
    assert asset_uri.value == "http://example.org/asset/42"

    assert old.cell(5, "note") is None
    unbound_doc = old.rows[5].to_doc(old.vars)["cells"][2]
    assert unbound_doc == {"bound": False, "type": UNBOUND, "variable": "note"}

    bnode_cross_variable = old.cell(0, "asset")
    assert bnode_cross_variable.kind == BNODE and bnode_cross_variable.value == "b0"
    assert old.cell(0, "linked").value == "b0"


@pytest.mark.parametrize(
    "sheet_id,payload_name",
    [("A-old", "a-old.json"), ("A-new", "a-new.json"), ("B", "b.json")],
)
def test_new_export_matches_existing_smartwrapper_types(sheet_id, payload_name):
    payload = load_fixture(payload_name)
    sheet = Sheet.from_json(payload, sheet_id=sheet_id, source_name=payload_name)
    smart = smart_bindings(payload)

    assert smart.variables == ["asset", "linked", "note"]
    assert compare_with_bindings(sheet, smart) == []

    for row_index, binding in enumerate(smart.bindings):
        for variable in sheet.vars:
            term = sheet.cell(row_index, variable)
            if term is None:
                assert variable not in binding
            else:
                value = binding[variable]
                assert value.type == term.kind
                assert value.value == term.value
                assert value.lang == term.lang
                assert value.datatype == term.datatype


def test_smartwrapper_sees_b_unbound_note_and_shared_language_text(payloads, sheets):
    smart_b = smart_bindings(payloads["B"])
    assert "note" not in smart_b.bindings[1]
    assert "note" in smart_b.bindings[0]

    shared = sheets["A-old"].cell(3, "asset")
    b_greeting = sheets["B"].cell(0, "linked")
    assert shared.same_term(b_greeting)
    assert smart_b.bindings[0]["linked"].lang == "en"
    assert sheets["B"].cell(2, "linked").value == ""


def test_handoff_roundtrip_replays_original_numbering_and_duplicates(sheets, receipts, tmp_path):
    bundle_path = tmp_path / "handoff-bundle.json"
    export_handoff([sheets["A-old"], sheets["A-new"], sheets["B"]], receipts, path=bundle_path)

    on_disk = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert on_disk["format"] == HANDOFF_FORMAT
    assert [sheet_doc["sheet_id"] for sheet_doc in on_disk["sheets"]] == ["A-old", "A-new", "B"]

    reread = HandoffDocument.read(bundle_path)
    old_reread = reread.sheet("A-old")
    assert old_reread.vars == ["asset", "linked", "note"]
    assert old_reread.bnode_labels() == ["b0", "b1", "b2", "b3"]
    assert len(old_reread.rows) == 6
    assert old_reread.rows[3].index == 3 and old_reread.rows[4].index == 4
    assert old_reread.cell(3, "linked").value == ""
    assert old_reread.cell(5, "note") is None

    report = reconcile(old_reread, reread.sheet("A-new"), [receipts[0]])
    assert report.status == "ambiguous"
    assert len(report.candidates) == 2


def test_overlap_rows_leave_two_legal_correspondences(sheets, cont_receipt):
    report = reconcile(sheets["A-old"], sheets["A-new"], [cont_receipt])

    assert report.linked is True
    assert report.status == "ambiguous"
    assert len(report.candidates) == 2
    mappings = {tuple(sorted(candidate.mapping.items())) for candidate in report.candidates}
    assert tuple(sorted(EXPECTED_MAPPING.items())) in mappings
    assert tuple(sorted(ALT_MAPPING.items())) in mappings

    assert [row.row for row in report.confirmed_rows()] == [0, 1, 3, 4]

    ambiguous = {(cell.row, cell.variable): cell for cell in report.ambiguous_cells()}
    assert set(ambiguous) == {(2, "asset"), (2, "linked"), (5, "linked")}

    asset_xref = ambiguous[(2, "asset")]
    assert asset_xref.status == CELL_AMBIGUOUS
    assert asset_xref.term.value == "b2"
    assert {alternative["new_label"] for alternative in asset_xref.alternatives} == {"b1", "b3"}
    assert len(asset_xref.alternatives) == 2

    linked_xref = ambiguous[(2, "linked")]
    assert {alternative["new_label"] for alternative in linked_xref.alternatives} == {"b3", "b1"}

    fixed_b0 = report.rows[0].cells[0]
    assert fixed_b0.status == "confirmed"
    assert fixed_b0.resolution["value"] == "b2"


def test_cross_reference_on_both_variables_selects_one_mapping(sheets, cont_receipt, xref_receipt):
    overlap_report = reconcile(sheets["A-old"], sheets["A-new"], [cont_receipt])
    cross_link = xref_receipt.links[0]
    assert cross_link.role == "cross-ref"

    evaluations = [evaluate_link(candidate, sheets["A-old"], sheets["A-new"], cross_link) for candidate in overlap_report.candidates]
    winning_indices = [index for index, evaluation in enumerate(evaluations) if evaluation.satisfied]
    assert winning_indices == [0]

    winner = overlap_report.candidates[winning_indices[0]]
    assert winner.mapping == EXPECTED_MAPPING

    winning_evaluation = evaluations[winning_indices[0]]
    asset_check = next(check for check in winning_evaluation.checks if check["variable"] == "asset")
    linked_check = next(check for check in winning_evaluation.checks if check["variable"] == "linked")
    assert asset_check["ok"] is True and asset_check["mapped_new_label"] == "b1"
    assert linked_check["ok"] is True and linked_check["mapped_new_label"] == "b3"

    losing = evaluations[1 - winning_indices[0]]
    losing_asset = next(check for check in losing.checks if check["variable"] == "asset")
    losing_linked = next(check for check in losing.checks if check["variable"] == "linked")
    assert losing_asset["ok"] is False and losing_linked["ok"] is False


def test_full_named_receipts_resolve_unique_correspondence(sheets, receipts):
    report = reconcile(sheets["A-old"], sheets["A-new"], receipts)
    assert report.status == "unique"
    assert len(report.candidates) == 1
    assert report.unique_candidate.mapping == EXPECTED_MAPPING
    assert [row.row for row in report.confirmed_rows()] == [0, 1, 2, 3, 4, 5]
    assert report.ambiguous_cells() == []

    resolved_xref_asset = report.rows[2].cells[0]
    assert resolved_xref_asset.status == "confirmed"
    assert resolved_xref_asset.resolution["value"] == "b1"
    assert resolved_xref_asset.resolution["coordinated"] == "A-old:b2~A-new:b1"


def test_removing_decision_receipt_retains_confirmed_rows_and_alternatives(sheets, receipts):
    report_without_decision = reconcile(
        sheets["A-old"],
        sheets["A-new"],
        receipts,
        receipt_ids=["R-DEMO-CONT-01"],
    )
    assert report_without_decision.status == "ambiguous"
    assert report_without_decision.receipt_ids == ["R-DEMO-CONT-01"]
    assert [row.row for row in report_without_decision.confirmed_rows()] == [0, 1, 3, 4]
    assert {(cell.row, cell.variable) for cell in report_without_decision.ambiguous_cells()} == {
        (2, "asset"),
        (2, "linked"),
        (5, "linked"),
    }

    full_report = reconcile(sheets["A-old"], sheets["A-new"], receipts)
    assert full_report.status == "unique"


def test_unrelated_sheet_b_keeps_independent_scope(sheets, receipts):
    report_b = reconcile(sheets["A-old"], sheets["B"], receipts)
    assert report_b.linked is False
    assert report_b.status == "unlinked"
    assert report_b.candidates == []

    document = export_handoff(list(sheets.values()), receipts)
    analysis = analyze_document(document).to_dict()
    assert analysis["unlinked_sheets"] == ["B"]

    bnode_origins = [occurrence for occurrence in analysis["bnode_provenance"] if occurrence["sheet_id"] == "B"]
    assert bnode_origins == [
        {"sheet_id": "B", "source": "b.json", "row": 0, "variable": "asset", "label": "b0"},
        {"sheet_id": "B", "source": "b.json", "row": 2, "variable": "asset", "label": "b0"},
    ]

    unknown_datatypes = [occurrence for occurrence in collect_datatype_provenance(document.sheets)
                         if "unknown-domain.example" in (occurrence["datatype"] or "")]
    assert len(unknown_datatypes) == 1
    assert unknown_datatypes[0]["sheet_id"] == "B"
    assert unknown_datatypes[0]["row"] == 2
    assert unknown_datatypes[0]["variable"] == "note"


def test_equal_literal_text_and_bnode_label_never_share_identity():
    literal_b0 = Term("asset", LITERAL, "b0")
    bnode_b0 = Term("asset", BNODE, "b0")
    assert not literal_b0.same_term(bnode_b0)
    assert literal_b0.to_cell_doc()["type"] == LITERAL
    assert bnode_b0.to_cell_doc()["type"] == BNODE

    old_payload = {
        "head": {"vars": ["asset"]},
        "results": {"bindings": [{"asset": {"type": "literal", "value": "b0"}}]},
    }
    new_payload = {
        "head": {"vars": ["asset"]},
        "results": {"bindings": [{"asset": {"type": "bnode", "value": "b0"}}]},
    }
    old_sheet = Sheet.from_json(old_payload, sheet_id="X-old")
    new_sheet = Sheet.from_json(new_payload, sheet_id="X-new")
    receipt = Receipt("R-boundary", "X-old", "X-new", [RowLink(0, 0, role="overlap")])
    report = reconcile(old_sheet, new_sheet, [receipt])
    assert report.status == "conflict"
    assert any("blank node cannot share an identity mapping" in conflict["reason"] for conflict in report.conflicts)


def test_plain_literal_rows_align_without_bnode_mapping():
    payload = {
        "head": {"vars": ["note"]},
        "results": {"bindings": [
            {"note": {"type": "literal", "value": "same"}},
            {"note": {"type": "literal", "value": "same"}},
        ]},
    }
    old_sheet = Sheet.from_json(payload, sheet_id="L-old")
    new_sheet = Sheet.from_json(payload, sheet_id="L-new")
    receipt = Receipt("R-lit", "L-old", "L-new", [RowLink(0, 0), RowLink(1, 1)])
    report = reconcile(old_sheet, new_sheet, [receipt])
    assert report.status == "unique"
    assert report.unique_candidate.mapping == {}
    assert [row.row for row in report.confirmed_rows()] == [0, 1]


def test_report_and_analysis_are_json_serializable(sheets, receipts):
    report = reconcile(sheets["A-old"], sheets["A-new"], receipts)
    json.dumps(report.to_dict(), ensure_ascii=False)
    document = export_handoff(list(sheets.values()), receipts)
    json.dumps(analyze_document(document).to_dict(), ensure_ascii=False)


def test_cli_export_reconcile_and_error_paths(tmp_path):
    bundle = tmp_path / "bundle.json"
    rc = handoff_main([
        "export",
        "--sheet", "A-old=%s" % (FIXTURE_DIR / "a-old.json"),
        "--sheet", "A-new=%s" % (FIXTURE_DIR / "a-new.json"),
        "--sheet", "B=%s" % (FIXTURE_DIR / "b.json"),
        "--receipts", str(FIXTURE_DIR / "receipts.json"),
        "-o", str(bundle),
    ])
    assert rc == 0
    assert json.loads(bundle.read_text(encoding="utf-8"))["format"] == HANDOFF_FORMAT

    report_path = tmp_path / "report.json"
    rc = handoff_main([
        "reconcile",
        "--handoff", str(bundle),
        "--old", "A-old",
        "--new", "A-new",
        "--receipt", "R-DEMO-CONT-01",
        "--out", str(report_path),
    ])
    assert rc == 0
    report_doc = json.loads(report_path.read_text(encoding="utf-8"))
    assert report_doc["status"] == "ambiguous"
    assert report_doc["candidate_count"] == 2

    rc = handoff_main([
        "reconcile",
        "--handoff", str(bundle),
        "--old", "A-old",
        "--new", "missing-sheet",
    ])
    assert rc == 2


def test_package_root_exposes_handoff_api():
    import SPARQLWrapper

    assert SPARQLWrapper.HandoffDocument is HandoffDocument
    assert SPARQLWrapper.reconcile is reconcile
    assert SPARQLWrapper.export_handoff is export_handoff
    assert SPARQLWrapper.Sheet is Sheet
    assert SPARQLWrapper.Receipt is Receipt


def test_standalone_acceptance_script_passes(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "handoff_verify.py"
    result = subprocess.run(
        [sys.executable, str(script), "--out", str(tmp_path / "handoff-output")],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "HANDOFF VERIFICATION: ALL CHECKS PASSED" in result.stdout
    assert (tmp_path / "handoff-output" / "handoff-bundle.json").exists()
    assert (tmp_path / "handoff-output" / "report-overlap.json").exists()
