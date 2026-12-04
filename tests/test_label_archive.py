# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import json

import pytest

from pypinyin import Style, pinyin
from pypinyin.label_archive import (
    ChannelSpec,
    LabelCase,
    SegmentCatalog,
    _remove_atom,
    cli_main,
    canonical_scenarios,
    find_unsat_core,
    solve,
)


def scenario_by_id(scenario_id):
    return next(
        item for item in canonical_scenarios() if item["id"] == scenario_id
    )


def test_library_style_lists_keep_values_separate_from_paired_readings():
    assert pinyin("行", style=Style.INITIALS, heteronym=True, strict=True) == [
        ["x", "h"]
    ]
    final_list = pinyin(
        "行", style=Style.FINALS_TONE3, heteronym=True, strict=True
    )[0]
    assert "ang2" in final_list
    assert "ing2" in final_list
    tone3_list = pinyin("行", style=Style.TONE3, heteronym=True, strict=True)[
        0
    ]
    assert "xing2" in tone3_list and "hang2" in tone3_list

    result = solve(scenario_by_id("S1")["case"])
    audit = result.pairing_audit()[0]["candidates"]
    pairs = {(option["initial"], option["final_tone3"]) for option in audit}
    assert ("x", "ang2") not in pairs
    assert ("x", "ing2") in pairs
    assert ("h", "ang2") in pairs


def test_s1_x_with_ang2_same_character_is_rejected():
    case = scenario_by_id("S1")["case"]
    result = solve(case)
    assert result.feasible is False
    assert result.assignments == []
    assert result.to_dict()["verdict"] == "不相容，退件"


def test_s2_ing2_confirms_unique_xing():
    case = scenario_by_id("S2")["case"]
    result = solve(case)
    assert result.feasible is True
    assert len(result.assignments) == 1
    assignment = result.assignments[0]
    assert assignment.readings() == ["xíng"]
    assert assignment.readings_tone3() == ["xing2"]
    determined = result.determined_readings()
    assert determined[0].tone == "xíng"
    assert determined[0].initial == "x"
    assert determined[0].final_tone3 == "ing2"
    channels = {
        (match["channel"], match["value"]): match["position"]
        for match in assignment.matches()
    }
    assert channels[("initial", "x")] == 0
    assert channels[("final", "ing2")] == 0


def test_s3_xingxing_has_exactly_two_position_allocations():
    case = scenario_by_id("S3")["case"]
    result = solve(case)
    assert result.feasible is True
    assert len(result.assignments) == 2
    assert len(result.allocations) == 2

    sequences = [assignment.readings() for assignment in result.assignments]
    assert sequences == [["xíng", "háng"], ["háng", "xíng"]]

    first, second = result.assignments
    assert first.initial_map == (0,)
    assert first.final_map == (1,)
    assert second.initial_map == (1,)
    assert second.final_map == (0,)

    for assignment in result.assignments:
        x_position = assignment.initial_map[0]
        ang2_position = assignment.final_map[0]
        assert x_position is not None and ang2_position is not None
        assert x_position != ang2_position
        for position_assignment in assignment.positions:
            if position_assignment.initial_receipt == 0:
                assert position_assignment.reading.initial == "x"
                assert position_assignment.initial_missed is False
            if position_assignment.final_receipt == 0:
                assert position_assignment.reading.final_tone3 == "ang2"
                assert position_assignment.final_missed is False


def test_s3_full_dictionary_still_yields_only_two_evidence_allocations():
    case = LabelCase.create(
        parts=["行", "行"],
        initial=ChannelSpec.create(["x"], allowed_missing=[0, 1]),
        final=ChannelSpec.create(["ang2"], allowed_missing=[0, 1]),
    )
    result = solve(case)
    assert result.feasible is True
    assert len(result.allocations) == 2
    allocation_keys = {allocation.key() for allocation in result.allocations}
    assert ((0,), (1,)) in allocation_keys
    assert ((1,), (0,)) in allocation_keys

    all_variants = [
        variant
        for allocation in result.allocations
        for variant in allocation.reading_variants()
    ]
    assert ["xíng", "háng"] in all_variants
    assert ["háng", "xíng"] in all_variants
    for assignment in result.assignments:
        for position_assignment in assignment.positions:
            if position_assignment.initial_receipt is not None:
                assert position_assignment.reading.initial == "x"
            if position_assignment.final_receipt is not None:
                assert position_assignment.reading.final_tone3 == "ang2"


def test_s4_supplementary_same_position_anchor_is_rejected():
    case = scenario_by_id("S4")["case"]
    result = solve(case)
    assert result.feasible is False

    core = find_unsat_core(case)
    assert core is not None
    assert core.minimal is True
    atom_labels = [atom.label for atom in core.atoms]
    assert any("声母路实收读数#0=x" in label for label in atom_labels)
    assert any("韵调路实收读数#0=ang2" in label for label in atom_labels)
    assert sum("钉在原位置0" in label for label in atom_labels) == 2
    for check in core.deletion_checks:
        assert check.feasible_after_removal is True

    unanchored = LabelCase.create(
        parts=case.parts,
        initial=ChannelSpec.create(["x"], allowed_missing=[0, 1]),
        final=ChannelSpec.create(["ang2"], allowed_missing=[0, 1]),
        candidate_readings=["xing2", "hang2"],
    )
    assert solve(unanchored).feasible is True


def test_s5_empty_initial_is_an_actual_received_reading():
    assert pinyin("安", style=Style.INITIALS, heteronym=True, strict=True) == [
        [""]
    ]

    case = scenario_by_id("S5")["case"]
    result = solve(case)
    assert result.feasible is True
    assignment = result.assignments[0]
    position_assignment = assignment.positions[0]
    assert position_assignment.char == "安"
    assert position_assignment.reading.initial == ""
    assert position_assignment.initial_receipt == 0
    assert position_assignment.initial_missed is False
    assert assignment.initial_map == (0,)
    initial_matches = [
        match
        for match in assignment.matches()
        if match["channel"] == "initial"
    ]
    assert initial_matches == [
        {
            "channel": "initial",
            "receipt_index": 0,
            "position": 0,
            "value": "",
            "reading": "ān",
        }
    ]


def test_empty_initial_receipt_is_a_binding_constraint():
    positive = LabelCase.create(
        parts=["安"],
        initial=ChannelSpec.create([""]),
        final=ChannelSpec.create(["an1"]),
    )
    assert solve(positive).assignments[0].readings() == ["ān"]

    wrong_initial = LabelCase.create(
        parts=["班"],
        initial=ChannelSpec.create([""]),
        final=ChannelSpec.create(["an1"]),
    )
    assert solve(wrong_initial).feasible is False

    consonant_match = LabelCase.create(
        parts=["班"],
        initial=ChannelSpec.create(["b"]),
        final=ChannelSpec.create(["an1"]),
    )
    result = solve(consonant_match)
    assert result.feasible is True
    assert result.assignments[0].readings() == ["bān"]
    assert result.assignments[0].positions[0].reading.final_tone3 == "an1"


def test_empty_receipt_is_not_treated_as_an_approved_missing_slot():
    empty_receipt_case = LabelCase.create(
        parts=["安"],
        initial=ChannelSpec.create([""]),
        final=ChannelSpec.create(["an1"]),
    )
    empty_receipt_result = solve(empty_receipt_case)
    assert empty_receipt_result.feasible is True
    assert (
        empty_receipt_result.assignments[0].positions[0].initial_missed
        is False
    )

    no_receipt_no_approval = LabelCase.create(
        parts=["安"],
        initial=ChannelSpec.create(values=[]),
        final=ChannelSpec.create(["an1"]),
    )
    assert solve(no_receipt_no_approval).feasible is False

    no_receipt_with_approval = LabelCase.create(
        parts=["安"],
        initial=ChannelSpec.create(values=[], allowed_missing=[0]),
        final=ChannelSpec.create(["an1"]),
    )
    approved_miss_result = solve(no_receipt_with_approval)
    assert approved_miss_result.feasible is True
    missed_position = approved_miss_result.assignments[0].positions[0]
    assert missed_position.initial_receipt is None
    assert missed_position.initial_missed is True


def test_s5b_separator_position_is_distinct_from_empty_initial():
    case = scenario_by_id("S5b")["case"]
    result = solve(case)
    assert result.feasible is True
    layout_positions = result.layout.positions
    assert layout_positions[0].char == "，"
    assert layout_positions[0].kind == "separator"
    assert layout_positions[0].options == ()
    assert [position.pos for position in result.layout.reading_positions] == [
        1
    ]
    assignment = result.assignments[0]
    assert assignment.initial_map == (1,)
    assert assignment.final_map == (1,)
    assert assignment.positions[0].pos == 1
    assert assignment.positions[0].char == "安"


def test_anchor_on_separator_position_is_rejected_as_invalid_input():
    case = LabelCase.create(
        parts=["，", "安"],
        initial=ChannelSpec.create(
            [""], anchors=[{"receipt": 0, "position": 0}]
        ),
        final=ChannelSpec.create(["an1"]),
    )
    with pytest.raises(ValueError):
        solve(case)


def test_s6_three_readings_form_minimal_unsat_core():
    case = scenario_by_id("S6")["case"]
    result = solve(case)
    assert result.feasible is False

    core = find_unsat_core(case)
    assert core is not None
    core_evidence = [(atom.channel, atom.value) for atom in core.atoms]
    assert core_evidence == [
        ("initial", "x"),
        ("initial", "x"),
        ("final", "ang2"),
    ]
    assert core.minimal is True

    checks_by_atom = {
        check.atom.label: check for check in core.deletion_checks
    }
    x_checks = [
        check
        for label, check in checks_by_atom.items()
        if "声母路实收读数#" in label and check.atom.value == "x"
    ]
    assert len(x_checks) == 2
    for check in x_checks:
        assert check.feasible_after_removal is True
        assert check.allocation_count == 2
        assert check.assignment_count == 2

    ang2_check = next(
        check
        for check in core.deletion_checks
        if check.atom.channel == "final"
    )
    assert ang2_check.feasible_after_removal is True
    assert ang2_check.allocation_count == 1
    assert ang2_check.assignment_count == 1


def test_s6_deleting_ang2_leaves_xing_xing():
    case = scenario_by_id("S6")["case"]
    core = find_unsat_core(case)
    ang2_atom = next(atom for atom in core.atoms if atom.channel == "final")
    reduced = _remove_atom(
        case, ang2_atom.kind, ang2_atom.channel, ang2_atom.index
    )
    result = solve(reduced)
    assert result.feasible is True
    assert [assignment.readings() for assignment in result.assignments] == [
        ["xíng", "xíng"]
    ]


def test_order_is_preserved_across_mixed_initial_values():
    case = LabelCase.create(
        parts=["行", "安"],
        initial=ChannelSpec.create(["x", ""]),
        final=ChannelSpec.create(["ing2", "an1"]),
    )
    result = solve(case)
    assert result.feasible is True
    assignment = result.assignments[0]
    assert assignment.readings() == ["xíng", "ān"]
    assert assignment.initial_map == (0, 1)
    assert assignment.final_map == (0, 1)


def test_s7_presegmented_phrases_use_fixed_word_table():
    assert pinyin(["行李"], style=Style.TONE3, heteronym=True) == [
        ["xing2"],
        ["li3"],
    ]
    assert pinyin(["银行"], style=Style.TONE3, heteronym=True) == [
        ["yin2"],
        ["hang2"],
    ]

    case = scenario_by_id("S7")["case"]
    result = solve(case)
    assert result.feasible is True
    assert len(result.assignments) == 1
    assert result.assignments[0].readings() == ["xíng", "lǐ", "yín", "háng"]
    determined = result.determined_readings()
    assert determined[2].tone == "yín"
    assert determined[2].initial == ""
    assert determined[2].final_tone3 == "in2"


def test_segment_catalog_analyzes_repeated_segment_once_but_keeps_positions():
    catalog = SegmentCatalog()
    case = scenario_by_id("S3")["case"]
    result = solve(case, catalog=catalog)
    assert result.feasible is True
    assert catalog.stats() == {
        "distinct_segments": 1,
        "cache_misses": 1,
        "cache_hits": 1,
        "pinyin_style_calls": 3,
    }
    positions = result.layout.positions
    assert [position.pos for position in positions] == [0, 1]
    assert [position.part_index for position in positions] == [0, 1]
    assert all(position.part_text == "行" for position in positions)

    solve(case, catalog=catalog)
    assert catalog.cache_hits == 3
    assert catalog.cache_misses == 1


def test_evidence_report_segment_archive_counts_and_positions():
    from pypinyin.label_archive import build_evidence_report

    report = build_evidence_report()
    archive = report["segment_archive"]
    assert archive["solve_feasible"] is True
    assert archive["solve_readings"] == [
        "xíng",
        "xíng",
        "lǐ",
        "háng",
        "yín",
        "háng",
        "xíng",
    ]
    assert archive["catalog_stats"] == {
        "distinct_segments": 3,
        "cache_misses": 3,
        "cache_hits": 2,
        "pinyin_style_calls": 9,
    }
    segment_by_text = {item["segment"]: item for item in archive["segments"]}
    xing = segment_by_text["行"]
    assert len(xing["occurrences"]) == 3
    assert [
        occurrence["global_positions"] for occurrence in xing["occurrences"]
    ] == [
        [0],
        [3],
        [6],
    ]
    bank = segment_by_text["银行"]
    assert [item["char"] for item in bank["local_characters"]] == ["银", "行"]
    assert bank["occurrences"][0]["global_positions"] == [4, 5]


def test_case_json_roundtrip_preserves_empty_values_and_missing_sets(tmp_path):
    case = scenario_by_id("S5")["case"]
    payload = json.dumps(case.to_dict(), ensure_ascii=False)
    restored = LabelCase.from_dict(json.loads(payload))
    assert restored.initial.values == ("",)
    assert restored.final.values == ("an1",)
    assert solve(restored).feasible is True

    case_path = tmp_path / "case.json"
    case_path.write_text(payload, encoding="utf-8")
    exit_code = cli_main(["check", "--input", str(case_path)])
    assert exit_code == 0


def test_cli_check_returns_exit_code_2_for_rejected_label(tmp_path, capsys):
    case_path = tmp_path / "reject.json"
    case_path.write_text(
        json.dumps(scenario_by_id("S1")["case"].to_dict(), ensure_ascii=False),
        encoding="utf-8",
    )
    exit_code = cli_main(["check", "--input", str(case_path)])
    assert exit_code == 2
    output = json.loads(capsys.readouterr().out)
    assert output["feasible"] is False


def test_cli_demo_writes_verifiable_evidence_files(tmp_path):
    exit_code = cli_main(["demo", "--out", str(tmp_path)])
    assert exit_code == 0
    json_path = tmp_path / "label_archive_evidence.json"
    md_path = tmp_path / "label_archive_evidence.md"
    assert json_path.is_file()
    assert md_path.is_file()

    report = json.loads(json_path.read_text(encoding="utf-8"))
    assert [scenario["id"] for scenario in report["scenarios"]] == [
        "S1",
        "S2",
        "S3",
        "S4",
        "S5",
        "S5b",
        "S6",
        "S7",
    ]
    markdown = md_path.read_text(encoding="utf-8")
    assert "不相容，退件" in markdown
    assert "xíng / háng" in markdown
    assert "háng / xíng" in markdown
    assert "声母路实收读数#0=x" in markdown
    assert "'cache_hits': 2" in markdown
    assert "'distinct_segments': 3" in markdown


def test_max_solutions_cap_marks_truncation():
    case = LabelCase.create(
        parts=["行", "行"],
        initial=ChannelSpec.create(["x"], allowed_missing=[0, 1]),
        final=ChannelSpec.create(["ang2"], allowed_missing=[0, 1]),
        candidate_readings=["xing2", "hang2"],
        max_solutions=1,
    )
    result = solve(case)
    assert result.truncated is True
    assert len(result.assignments) <= 1


def test_channel_spec_rejects_bad_anchor_reference():
    with pytest.raises(ValueError):
        ChannelSpec.create(
            values=["x"], anchors=[{"receipt": 3, "position": 0}]
        )


@pytest.mark.parametrize(
    "scenario", canonical_scenarios(), ids=lambda item: item["id"]
)
def test_canonical_scenarios_meet_stated_verdicts(scenario):
    result = solve(scenario["case"])
    assert result.feasible is scenario["expect_feasible"]
    expected_sequences = scenario.get("expect_reading_sequences")
    if expected_sequences is not None:
        assert [
            assignment.readings() for assignment in result.assignments
        ] == expected_sequences
    expected_determined = scenario.get("expect_determined")
    if expected_determined is not None:
        determined = {
            str(pos): option.tone
            for pos, option in result.determined_readings().items()
        }
        assert determined == expected_determined


if __name__ == "__main__":
    pytest.main([__file__, "-o", "addopts=", "-q"])
