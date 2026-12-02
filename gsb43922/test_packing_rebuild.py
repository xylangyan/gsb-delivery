"""GSB1109-PERSONAL-43922 的可复现核对测试。

运行（仓库根目录或 gsb43922 目录均可）：
    .venv/bin/python -m pytest gsb43922 -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import packing_rebuild as pr  # noqa: E402
import run_demo  # noqa: E402

FIX = pr.FIXTURE_DIR
CHECKLISTS = pr.load_json_artifact("checklists.json")
FLAT_ROWS = json.loads((FIX / "flat_rows.json").read_text(encoding="utf-8"))

B5_A = "B5_pair_a_item_note_item.xml"
B5_B = "B5_pair_b_item_item_note.xml"
CORE_BOXES = [
    ("B1", "B1_dup_code_note.xml"),
    ("B2", "B2_cancelled_first.xml"),
    ("B3", "B3_B4_same_group_diff_unit.xml"),
    ("B4", "B3_B4_same_group_diff_unit.xml"),
]


def test_xmltodict_default_parse_collapses_interleaving_order():
    evidence = pr.tag_only_evidence(B5_A, B5_B)
    assert evidence["dict_identical"] is True
    assert evidence["rows_identical"] is True
    group_a = evidence["dict_a"]["packingList"]["box"]["group"]
    assert list(group_a.keys()) == ["@name", "item", "note"]


def test_b1_same_code_only_first_item_amended_by_following_note():
    reading = pr.read_fixture_boxes("B1_dup_code_note.xml")[0]
    assert [line.code for line in reading.lines] == ["P-100", "P-100"]
    first, second = reading.lines
    assert first.item_seq == 1 and first.src_pos == 1
    assert first.note_pos == 2 and first.booked_qty == 8 and first.correction == 8
    assert second.item_seq == 2 and second.src_pos == 3
    assert second.note_pos is None and second.booked_qty == 5
    assert reading.active_total() == 13
    result = pr.verify_against_checklist(reading, CHECKLISTS["boxes"]["B1"])
    assert result.ok, result.mismatches


@pytest.mark.parametrize("box_no,source_file", CORE_BOXES)
def test_rebuild_from_saved_positions_passes_old_reader_checklist(box_no, source_file):
    rebuilt_xml = pr.rebuild_box_xml(FLAT_ROWS, box_no)
    rebuilt = pr.read_packing_xml(rebuilt_xml, source_file=source_file)[0]
    result = pr.verify_against_checklist(rebuilt, CHECKLISTS["boxes"][box_no])
    assert result.ok, result.mismatches

    original = next(
        box for box in pr.read_fixture_boxes(source_file) if box.box_no == box_no
    )
    original_summary = original.summary()
    rebuilt_summary = rebuilt.summary()
    original_summary.pop("source_file")
    rebuilt_summary.pop("source_file")
    assert rebuilt_summary == original_summary

    original_dict = pr.xmltodict_default_view(pr.load_fixture_xml(source_file))
    original_box_dict = next(
        box
        for box in pr._as_list(original_dict["packingList"]["box"])
        if box.get("@boxNo") == box_no
    )
    rebuilt_box_dict = pr.xmltodict_default_view(rebuilt_xml)["box"]
    assert rebuilt_box_dict == original_box_dict

    assert "<group" in rebuilt_xml and rebuilt_xml.count("<group") == 1


def test_b2_cancelled_first_event_stays_ordered_with_note_anchored():
    rebuilt_xml = pr.rebuild_box_xml(FLAT_ROWS, "B2")
    reading = pr.read_packing_xml(rebuilt_xml)[0]
    result = pr.verify_against_checklist(reading, CHECKLISTS["boxes"]["B2"])
    assert result.ok, result.mismatches
    assert reading.cancelled_codes() == ["P-200"]
    cancelled, tail = reading.lines
    assert cancelled.status == "cancelled" and cancelled.note_pos == 2
    assert tail.code == "P-201" and tail.status == "active" and tail.booked_qty == 12
    assert reading.active_total() == 12


def test_b2_naive_drop_and_name_sort_makes_note_drift_to_second_item():
    unsafe_xml = pr.naive_name_sorted_rebuild(FLAT_ROWS, "B2", drop_cancelled=True)
    assert '<item code="P-200"' not in unsafe_xml
    assert 'status="cancelled"' not in unsafe_xml
    reading = pr.read_packing_xml(unsafe_xml)[0]
    result = pr.verify_against_checklist(reading, CHECKLISTS["boxes"]["B2"])
    assert result.ok is False
    assert reading.cancelled_codes() == []
    assert len(reading.lines) == 1
    assert reading.lines[0].code == "P-201"
    assert reading.notes[0].anchor_item_seq == 1
    assert any("取消记录不一致" in message for message in result.mismatches)


def test_b3_b4_same_group_tag_keeps_each_ancestor_unit():
    b3 = pr.read_packing_xml(pr.rebuild_box_xml(FLAT_ROWS, "B3"))[0]
    b4 = pr.read_packing_xml(pr.rebuild_box_xml(FLAT_ROWS, "B4"))[0]
    assert b3.unit == "件" and b3.active_total() == 124
    assert b4.unit == "盒" and b4.active_total() == 18
    assert pr.verify_against_checklist(b3, CHECKLISTS["boxes"]["B3"]).ok
    assert pr.verify_against_checklist(b4, CHECKLISTS["boxes"]["B4"]).ok

    merged = pr.read_packing_xml(pr.conflate_same_named_groups(FLAT_ROWS))[0]
    units = {line.code: line.unit for line in merged.lines}
    assert units["U-301"] == "盒" and units["U-302"] == "盒"
    assert units["U-401"] == "盒" and units["U-402"] == "盒"
    assert merged.unit == "盒"


def test_b5_two_arrangements_share_evidence_but_read_differently():
    checklist_b5 = CHECKLISTS["boxes"]["B5"]
    reading_a = pr.read_fixture_boxes(B5_A)[0]
    reading_b = pr.read_fixture_boxes(B5_B)[0]

    assert pr.verify_against_checklist(reading_a, checklist_b5).ok
    assert pr.verify_against_checklist(reading_b, checklist_b5).ok

    assert [line.booked_qty for line in reading_a.lines] == [8, 5]
    assert reading_a.active_total() == 13
    assert reading_a.lines[0].note_pos == 2
    assert [line.booked_qty for line in reading_b.lines] == [10, 8]
    assert reading_b.active_total() == 18
    assert reading_b.lines[1].note_pos == 3
    assert reading_a.notes[0].anchor_item_seq == 1
    assert reading_b.notes[0].anchor_item_seq == 2


def test_b5_minimal_anchor_supplement_changes_acceptance():
    rows_a_file = [row for row in FLAT_ROWS if row["source_file"] == B5_A]
    item_rows = [row for row in rows_a_file if row["node_tag"] == "item"]
    note_row = next(row for row in rows_a_file if row["node_tag"] == "note")

    anchored_after_first = pr.arrange_note_with_anchor(
        item_rows, note_row, anchor_after_tag_seq=1
    )
    anchored_after_second = pr.arrange_note_with_anchor(
        item_rows, note_row, anchor_after_tag_seq=2
    )
    reading_first = pr.read_ordered_leaves(anchored_after_first, "B5")
    reading_second = pr.read_ordered_leaves(anchored_after_second, "B5")

    assert reading_first.active_total() == 13
    assert [line.booked_qty for line in reading_first.lines] == [8, 5]
    assert reading_second.active_total() == 18
    assert [line.booked_qty for line in reading_second.lines] == [10, 8]


def test_full_saved_positions_resolve_each_b5_arrangement():
    rows_a = [row for row in FLAT_ROWS if row["source_file"] == B5_A]
    rows_b = [row for row in FLAT_ROWS if row["source_file"] == B5_B]
    rebuilt_a = pr.read_packing_xml(pr.rebuild_box_xml(rows_a, "B5"), B5_A)[0]
    rebuilt_b = pr.read_packing_xml(pr.rebuild_box_xml(rows_b, "B5"), B5_B)[0]
    assert rebuilt_a.summary() == pr.read_fixture_boxes(B5_A)[0].summary()
    assert rebuilt_b.summary() == pr.read_fixture_boxes(B5_B)[0].summary()


def test_assessor_reports_all_core_boxes_reconstructable():
    assessment = pr.assess_table(FLAT_ROWS, CHECKLISTS)
    assert assessment["all_reconstructable"] is True
    assert {report["box_no"] for report in assessment["boxes"]} == {"B1", "B2", "B3", "B4"}
    for report in assessment["boxes"]:
        assert report["ok"] is True, report


def test_assessor_flags_missing_cross_tag_position():
    b1_checklist = CHECKLISTS["boxes"]["B1"]
    stripped = [
        {**row, "src_pos": None}
        for row in FLAT_ROWS
        if row["box_no"] == "B1" and row["source_file"] == "B1_dup_code_note.xml"
    ]
    report = pr.assess_box(stripped, b1_checklist)
    assert report["ok"] is False
    failing = {check["field"] for check in report["checks"] if not check["passed"]}
    assert "required_fields" in failing


def test_generated_artifacts_match_fixtures():
    regenerated_rows: list[dict] = []
    regenerated_views: dict[str, dict] = {}
    for filename in pr.fixture_xml_files():
        xml_text = pr.load_fixture_xml(filename)
        regenerated_rows.extend(pr.flatten_ordered(xml_text, source_file=filename))
        regenerated_views[filename] = pr.xmltodict_default_view(xml_text)
    assert regenerated_rows == FLAT_ROWS
    stored_views = json.loads((FIX / "xmltodict_views.json").read_text(encoding="utf-8"))
    assert regenerated_views == stored_views


def test_demo_script_all_checks_pass(capsys):
    exit_code = run_demo.main()
    captured = capsys.readouterr()
    assert exit_code == 0, captured.out[-4000:]
    assert "核对汇总：35/35 通过" in captured.out
