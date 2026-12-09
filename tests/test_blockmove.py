import json
import os

import pyexcel

import pytest

from pyexcel_ods3.blockmove import (
    ODSDocument,
    Refusal,
    apply_approved_move,
    inspect_template,
    load_approval,
    merged_ranges,
    parse_approval,
    verify_move,
)


FIXTURE = os.path.join("tests", "fixtures", "audit_move_template.ods")


def _approval(**overrides):
    data = {
        "approval_id": "APR-TEST",
        "source": {"sheet": "Audit", "range": "A2:D4"},
        "target": {"sheet": "Formal", "range": "A9:D11"},
    }
    data.update(overrides)
    return parse_approval(data)


def test_repeated_template_rows_stay_compressed(tmp_path):
    approval = _approval()
    evidence = apply_approved_move(FIXTURE, approval, str(tmp_path))

    original = ODSDocument(FIXTURE)
    moved = ODSDocument(str(tmp_path / "relocated.ods"))
    assert evidence["status"] == "moved"

    for sheet_name in ("Audit", "Formal"):
        assert moved.sheet(sheet_name).logical_rows == original.sheet(
            sheet_name
        ).logical_rows
        assert len(moved.sheet(sheet_name).rows) <= (
            len(original.sheet(sheet_name).rows) + 4
        )

    audit = moved.sheet("Audit")
    repeats = [repeat for _start, repeat, _row in audit.rows]
    assert max(repeats) >= 10000


def test_moved_cells_keep_type_style_and_merge(tmp_path):
    approval = _approval()
    evidence = apply_approved_move(FIXTURE, approval, str(tmp_path))

    assert evidence["target"]["after"][0][0]["text"] == "A-101"
    assert evidence["target"]["after"][0][2]["value_type"] == "float"
    assert evidence["target"]["after"][2][0]["text"] == "A-201"
    merged = evidence["target"]["after"][2][1]
    assert merged["span"] == [1, 2]
    assert evidence["target"]["after"][2][2]["covered"] is True
    assert evidence["source"]["merges"][0]["range"] == "Audit!B4:C4"


def test_summary_formulas_follow_the_move(tmp_path):
    approval = _approval()
    evidence = apply_approved_move(FIXTURE, approval, str(tmp_path))

    updated = {
        (item["sheet"], item["address"]): item["new"]
        for item in evidence["reference_updates"]
    }
    assert updated[("Summary", "B2")] == "of:=SUM([$Formal.$C$9:.$C$10])"
    assert updated[("Summary", "B3")] == (
        "of:=[$Formal.$C$9]+[$Formal.$C$10]"
    )
    assert ("Summary", "B4") not in updated

    moved = ODSDocument(str(tmp_path / "relocated.ods"))
    b2 = moved.cell_at("Summary", 1, 1)
    b3 = moved.cell_at("Summary", 2, 1)
    formula_attr = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}formula"
    assert b2.element.get(formula_attr) == "of:=SUM([$Formal.$C$9:.$C$10])"
    assert b3.element.get(formula_attr) == "of:=[$Formal.$C$9]+[$Formal.$C$10]"


def test_both_workbooks_reopen_and_verify(tmp_path):
    approval = _approval()
    evidence = apply_approved_move(FIXTURE, approval, str(tmp_path))

    problems = verify_move(
        FIXTURE, str(tmp_path / "relocated.ods"), evidence
    )
    assert problems == []

    template_book = pyexcel.get_book(file_name=str(tmp_path / "template.ods"))
    moved_book = pyexcel.get_book(file_name=str(tmp_path / "relocated.ods"))
    assert template_book["Audit"][1, 0] == "A-101"
    assert moved_book["Audit"][1, 0] == ""
    assert moved_book["Formal"][8, 0] == "A-101"
    assert moved_book["Formal"][9, 2] == 7
    assert moved_book["Summary"][1, 1] == 11


def test_templated_copy_is_byte_identical(tmp_path):
    evidence = apply_approved_move(FIXTURE, _approval(), str(tmp_path))
    with open(FIXTURE, "rb") as original:
        original_bytes = original.read()
    with open(str(tmp_path / "template.ods"), "rb") as copy:
        copy_bytes = copy.read()
    assert original_bytes == copy_bytes
    assert evidence["template"]["sha256"]


def test_target_occupied_without_approval_is_refused(tmp_path):
    approval = _approval(
        target={"sheet": "Formal", "range": "A1:D3"},
    )
    with pytest.raises(Refusal) as caught:
        apply_approved_move(FIXTURE, approval, str(tmp_path))
    assert caught.value.code == "TARGET_OCCUPIED"
    assert not (tmp_path / "relocated.ods").exists()


def test_approved_overwrite_replaces_existing_target(tmp_path):
    approval = _approval(
        target={"sheet": "Formal", "range": "A1:D3"},
        overwrite_cells=[
            "Formal!A1",
            "Formal!A2",
            "Formal!A3",
            "Formal!B3",
            "Formal!C3",
            "Formal!D3",
            "Formal!B1",
            "Formal!C1",
            "Formal!D1",
            "Formal!B2",
            "Formal!C2",
            "Formal!D2",
        ],
    )
    evidence = apply_approved_move(FIXTURE, approval, str(tmp_path))
    assert evidence["status"] == "moved"
    assert len(evidence["overwrite_cells"]) == 12


def test_source_merge_partially_covered_is_refused(tmp_path):
    approval = _approval(
        source={"sheet": "Audit", "range": "B4:B4"},
        target={"sheet": "Formal", "range": "A9:A9"},
    )
    with pytest.raises(Refusal) as caught:
        apply_approved_move(FIXTURE, approval, str(tmp_path))
    assert caught.value.code == "SOURCE_MERGE_SPLIT"


def test_target_merge_partially_covered_is_refused(tmp_path):
    approval = _approval(
        source={"sheet": "Audit", "range": "A2:A2"},
        target={"sheet": "Formal", "range": "I7:I7"},
    )
    with pytest.raises(Refusal) as caught:
        apply_approved_move(FIXTURE, approval, str(tmp_path))
    assert caught.value.code == "TARGET_MERGE_SPLIT"


def test_shape_mismatch_is_refused(tmp_path):
    approval = _approval(
        target={"sheet": "Formal", "range": "A9:C11"},
    )
    with pytest.raises(Refusal) as caught:
        apply_approved_move(FIXTURE, approval, str(tmp_path))
    assert caught.value.code == "SHAPE_MISMATCH"


def test_overwrite_outside_target_is_refused(tmp_path):
    approval = _approval(
        target={"sheet": "Formal", "range": "A5:D7"},
        overwrite_cells=["Summary!B2"],
    )
    with pytest.raises(Refusal) as caught:
        apply_approved_move(FIXTURE, approval, str(tmp_path))
    assert caught.value.code == "OVERWRITE_OUTSIDE_TARGET"


def test_inspect_reports_merges_and_external_dependencies():
    report = inspect_template(FIXTURE)
    data = report.to_dict()
    assert [item["range"] for item in data["merged_ranges"]] == [
        "Audit!B4:C4",
        "Formal!A4:C4",
        "Formal!I7:I8",
    ]
    assert data["external_dependencies"] == []


def test_load_approval_from_file(tmp_path):
    path = tmp_path / "approval.json"
    path.write_text(
        json.dumps(
            {
                "approval_id": "FILE-1",
                "source": {"sheet": "Audit", "range": "A2:D4"},
                "target": {"sheet": "Formal", "range": "A9:D11"},
            }
        )
    )
    approval = load_approval(str(path))
    assert approval.approval_id == "FILE-1"


def test_same_sheet_move_clears_source(tmp_path):
    approval = _approval(
        source={"sheet": "Formal", "range": "A9:D11"},
        target={"sheet": "Formal", "range": "A13:D15"},
    )
    evidence = apply_approved_move(FIXTURE, approval, str(tmp_path))
    moved = ODSDocument(str(tmp_path / "relocated.ods"))
    for row in range(8, 11):
        for col in range(4):
            assert moved.is_blank(moved.cell_at("Formal", row, col))
    assert moved.cell_at("Formal", 12, 0) is not None


def test_remap_formula_moved_block_keeps_local_and_pins_left_behind():
    from pyexcel_ods3.blockmove import Rect, remap_formula

    source = Rect("Audit", 4, 0, 2, 4)
    target = Rect("Formal", 2, 0, 2, 4)
    rewritten, changes = remap_formula(
        "of:=[.A5]+[.A10]+[.Z99]", "Audit", source, target, True
    )
    assert rewritten == "of:=[.$A$3]+[$Audit.$A$10]+[$Audit.$Z$99]"
    assert len(changes) == 3


def test_remap_formula_external_formula_leaves_source_alone():
    from pyexcel_ods3.blockmove import Rect, remap_formula

    source = Rect("Audit", 4, 0, 2, 4)
    target = Rect("Formal", 2, 0, 2, 4)
    formula = "of:=SUM([.A1:.B2])+[.Z99]"
    rewritten, changes = remap_formula(
        formula, "Summary", source, target, False
    )
    assert rewritten == formula
    assert changes == []


def test_cli_apply_and_verify(tmp_path, capsys):
    from pyexcel_ods3.blockmove import main

    approval = tmp_path / "approval.json"
    approval.write_text(
        json.dumps(
            {
                "approval_id": "CLI-1",
                "source": {"sheet": "Audit", "range": "A2:D4"},
                "target": {"sheet": "Formal", "range": "A9:D11"},
            }
        )
    )
    output = tmp_path / "out"
    assert (
        main(["apply", FIXTURE, str(approval), "--output", str(output)]) == 0
    )
    assert (output / "template.ods").exists()
    assert (output / "relocated.ods").exists()
    assert main(
        [
            "verify",
            FIXTURE,
            str(output / "relocated.ods"),
            str(output / "evidence.json"),
        ]
    ) == 0


def test_cli_refusal_exit_code(tmp_path):
    from pyexcel_ods3.blockmove import main

    approval = tmp_path / "approval.json"
    approval.write_text(
        json.dumps(
            {
                "approval_id": "CLI-2",
                "source": {"sheet": "Audit", "range": "A2:D4"},
                "target": {"sheet": "Formal", "range": "A1:D3"},
            }
        )
    )
    output = tmp_path / "out"
    assert (
        main(["apply", FIXTURE, str(approval), "--output", str(output)]) == 2
    )
    assert not (output / "relocated.ods").exists()


def test_source_anchor_inside_merge_is_refused(tmp_path):
    approval = _approval(
        source={"sheet": "Audit", "range": "C4:C4"},
        target={"sheet": "Formal", "range": "A9:A9"},
    )
    with pytest.raises(Refusal) as caught:
        apply_approved_move(FIXTURE, approval, str(tmp_path))
    assert caught.value.code == "SOURCE_ANCHOR_COVERED"


def test_target_merge_fully_inside_is_removed_before_insert(tmp_path):
    approval = _approval(
        source={"sheet": "Audit", "range": "A2:C2"},
        target={"sheet": "Formal", "range": "A4:C4"},
        overwrite_cells=[
            "Formal!A4",
            "Formal!B4",
            "Formal!C4",
        ],
    )
    evidence = apply_approved_move(FIXTURE, approval, str(tmp_path))
    moved = ODSDocument(str(tmp_path / "relocated.ods"))
    anchor = moved.cell_at("Formal", 3, 0)
    spanned = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
    assert anchor.element.get(spanned + "number-columns-spanned") is None
    assert evidence["status"] == "moved"


def test_external_dependency_written_separately(tmp_path):
    import shutil

    source = tmp_path / "with_external.ods"
    shutil.copyfile(FIXTURE, str(source))
    doc = ODSDocument(str(source))
    doc.cell_at("Summary", 2, 1).element.set(
        "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}formula",
        "of:=[$Nowhere.$B$2]+[.$C$2]",
    )
    doc.save(str(source))

    evidence = apply_approved_move(
        str(source), _approval(), str(tmp_path / "out")
    )
    assert evidence["external_dependencies"]
    external = tmp_path / "out" / "external_dependencies.json"
    assert external.exists()
    payload = json.loads(external.read_text())
    assert payload["dependencies"][0]["address"] == "B3"
    assert payload["dependencies"][0]["reason"] == (
        "reference to unknown sheet 'Nowhere'"
    )
