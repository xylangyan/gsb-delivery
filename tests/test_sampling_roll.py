# -*- coding: utf-8 -*-

import pytest

from construct import StreamError
from sampling_roll import (
    READING_LIMIT,
    SEAL_BYTE,
    Adjustable,
    ApprovalError,
    Option,
    Position,
    ReleaseError,
    RollPlan,
    approve_roll,
    build_roll,
    entries_reader,
    entry_struct,
    read_roll,
    release_roll,
    roll_reader,
    scan_roll,
    search_approved_roll,
)
from sampling_roll.approval import ARCHIVE_RANGE_DEMO, demo_plan, evaluate_candidate

# 题面三条录入记录：原编号 2、4、5，录入示数 19、29、10，临时结束位 1、0、0。
RAW_ENTRIES = [
    {"number": 2, "end_flag": 1, "reading": 19},
    {"number": 4, "end_flag": 0, "reading": 29},
    {"number": 5, "end_flag": 0, "reading": 10},
]
EXPECTED_BYTES = bytes.fromhex("00 02 01 00 04 02 01 05 01".replace(" ", "")) + bytes([SEAL_BYTE])


def test_field_declaration_roundtrip():
    from sampling_roll import normalize_entries

    # 重算后的条目：结束位取编号最低位（2/4 为 0，5 为 1），示数向下取整到十再除十。
    normalized = normalize_entries(RAW_ENTRIES)
    assert [entry.end_flag for entry in normalized] == [0, 0, 1]
    assert entry_struct.build(normalized[0]) == b"\x00\x02\x01"
    assert entry_struct.build(normalized[1]) == b"\x00\x04\x02"
    assert entry_struct.build(normalized[2]) == b"\x01\x05\x01"
    # 临时结束位会被重算覆盖，不参与写带。
    assert normalized[0].end_flag != RAW_ENTRIES[0]["end_flag"]
    parsed = entry_struct.parse(b"\x00\x04\x02")
    assert parsed.number == 4 and parsed.end_flag == 0 and parsed.reading == 20


def test_build_ignores_temp_flag_and_display_unit():
    assert build_roll(RAW_ENTRIES) == EXPECTED_BYTES


def test_old_reader_reopens_with_real_repeatuntil():
    parsed = read_roll(EXPECTED_BYTES)
    assert [entry.number for entry in parsed.entries] == [2, 4, 5]
    assert [entry.reading for entry in parsed.entries] == [10, 20, 10]
    assert [entry.end_flag for entry in parsed.entries] == [0, 0, 1]
    assert parsed.seal == SEAL_BYTE
    # 与不带封缄的 RepeatUntil 读口实际读到的停点一致。
    bare = entries_reader.parse(EXPECTED_BYTES[:-1])
    assert len(bare) == 3 and bare[-1].number == 5


def test_input_readings_must_not_force_early_stop():
    # 错误写法：结束位虽然按编号重算了，却拿录入显示示数求和，
    # 前两条 19+29=48 已达 40，会误停在第二条。
    naive_cumulative = 0
    naive_stop = None
    for index, entry in enumerate(RAW_ENTRIES, start=1):
        naive_cumulative += entry["reading"]
        if (entry["number"] & 1) or naive_cumulative >= READING_LIMIT:
            naive_stop = index
            break
    assert naive_stop == 2

    # 正确写法：按编码后的真实读回量 10、20、10 累计，首个停点在第三条。
    diagnostic = scan_roll(EXPECTED_BYTES)
    assert diagnostic.stop.line_number == 3
    assert diagnostic.stop.byte_offset == 6
    assert diagnostic.stop.reason == "end_flag"
    assert diagnostic.stop.cumulative_reading == 40
    assert [item.reading for item in diagnostic.entries] == [10, 20, 10]
    assert diagnostic.readback_numbers == [2, 4, 5]


def test_release_accepts_when_stop_is_exactly_last_entry():
    result = release_roll(RAW_ENTRIES)
    assert result.data == EXPECTED_BYTES
    assert result.seal_offset == 9
    assert result.stop.line_number == 3
    assert result.readback_numbers == [2, 4, 5]
    # 交出的完整产物仍能被原 Struct + RepeatUntil 读口重开。
    assert roll_reader.parse(result.data).seal == SEAL_BYTE


def test_release_rejects_trailing_approved_entries():
    entries = RAW_ENTRIES + [{"number": 6, "end_flag": 1, "reading": 10}]
    # 普通构建照常给出完整字节，不会静默丢掉第四条。
    data = build_roll(entries)
    assert data == EXPECTED_BYTES[:-1] + b"\x00\x06\x01" + bytes([SEAL_BYTE])

    with pytest.raises(ReleaseError) as exc_info:
        release_roll(entries)
    diagnostic = exc_info.value.diagnostic
    assert diagnostic.stop.line_number == 3
    assert diagnostic.stop.byte_offset == 6
    assert [item.line_number for item in diagnostic.trailing] == [4]
    assert diagnostic.trailing[0].byte_offset == 9
    message = str(exc_info.value)
    assert "原行号 3" in message and "字节偏移 6" in message and "原行号 4" in message


def test_release_rejects_short_roll_without_stop():
    entries = [
        {"number": 2, "reading": 10},
        {"number": 4, "reading": 10},
        {"number": 6, "reading": 10},
    ]
    data = build_roll(entries)
    diagnostic = scan_roll(data)
    assert diagnostic.stop is None
    assert diagnostic.entries[-1].cumulative_reading == 30
    assert diagnostic.expected_seal_offset == 9
    with pytest.raises(ReleaseError) as exc_info:
        release_roll(entries)
    assert "没有停点" in str(exc_info.value)
    assert "预期封缄偏移 9" in str(exc_info.value)
    with pytest.raises(StreamError):
        entries_reader.parse(data[:-1])


def test_reading_limit_stop_reports_real_trigger():
    entries = [
        {"number": 2, "reading": 20},
        {"number": 4, "reading": 20},
        {"number": 6, "reading": 10},
    ]
    with pytest.raises(ReleaseError) as exc_info:
        release_roll(entries)
    stop = exc_info.value.diagnostic.stop
    assert stop.line_number == 2
    assert stop.reason == "reading_limit"
    assert stop.cumulative_reading == 40
    assert [item.line_number for item in exc_info.value.diagnostic.trailing] == [3]


def test_registered_fixed_width_entries_only():
    with pytest.raises(Exception):
        build_roll([{"number": 2}])
    with pytest.raises(Exception):
        build_roll([{"number": 2, "reading": -1}])
    with pytest.raises(Exception):
        build_roll([{"number": 256, "reading": 10}])
    with pytest.raises(Exception):
        build_roll([])


def test_demo_plan_linkage_requires_same_number_and_choice():
    plan = demo_plan()
    # 同票两处编号必须一致，登记不一致直接拒建。
    bad_positions = [
        Position(item_id="X", number=2, reading=None),
        Position(item_id="X", number=4, reading=None),
        Position(item_id="Y", number=4, reading=None),
        Position(item_id=None, number=5, reading=10),
    ]
    with pytest.raises(ValueError):
        RollPlan(bad_positions, plan.adjustables.values())
    # 写入值只能取自查表许可。
    with pytest.raises(ValueError):
        plan.entries_for({"X": 15, "Y": 20})


def test_cheap_candidate_legal_alone_but_crosses_limit_at_third_readback():
    plan = demo_plan()
    cheap = evaluate_candidate(plan, {"X": 10, "Y": 20}, ARCHIVE_RANGE_DEMO)
    # 第一处单看：编号 2 结束位 0，读回 10 未越界，写入值在查表许可内。
    assert plan.positions[0].number == 2
    assert cheap.cost == 2
    assert cheap.entries[0] == {"number": 2, "reading": 10}
    # 但第三处读回累计 10+10+20=40 提早越界，RepeatUntil 停在第三条。
    assert cheap.feasible is False
    assert cheap.rejection == "early_stop_at_line_3"
    assert cheap.stop_line == 3
    assert cheap.cumulative_reading == 40
    assert cheap.readback_numbers == [2, 2, 4]
    assert cheap.total_reading == 50


def test_search_picks_min_cost_candidate_with_unique_final_stop():
    plan = demo_plan()
    best, reports = search_approved_roll(plan, ARCHIVE_RANGE_DEMO)
    assert best.choices == {"X": 10, "Y": 10}
    assert best.cost == 3
    assert best.stop_line == 4
    assert best.stop_reason in ("end_flag", "reading_limit")
    assert best.total_reading == 40
    assert best.readback_numbers == [2, 2, 4, 5]
    # 唯一可行候选；其余组合全部在卷尾前停掉。
    assert sum(1 for report in reports if report.feasible) == 1
    rejected = {(tuple(report.choices.items())): report for report in reports}
    assert rejected[(("X", 20), ("Y", 20))].stop_line == 2
    assert rejected[(("X", 20), ("Y", 10))].stop_line == 2


def test_approve_roll_passes_same_gate_and_keeps_linked_bytes():
    approved = approve_roll(demo_plan(), ARCHIVE_RANGE_DEMO)
    expected = bytes.fromhex("00020100 02010004 01010501".replace(" ", "")) + bytes([SEAL_BYTE])
    assert approved.release.data == expected
    # 同一物理原项 X 在两处写出完全相同的字节，编号读回都是 2。
    assert expected[0:3] == expected[3:6]
    assert approved.release.readback_numbers == [2, 2, 4, 5]


def test_linked_item_never_splits_into_different_choices():
    # 选型只有每张票一个键：同一物理原项的两个位置在任何候选下都同字节、同编号。
    plan = demo_plan()
    for choices in (
        {"X": 10, "Y": 20},
        {"X": 10, "Y": 10},
        {"X": 20, "Y": 20},
        {"X": 20, "Y": 10},
    ):
        entries = plan.entries_for(choices)
        assert entries[0] == entries[1] == {"number": 2, "reading": choices["X"]}
        report = evaluate_candidate(plan, choices, ARCHIVE_RANGE_DEMO)
        assert report.readback_numbers[0] == report.readback_numbers[1] == 2


def test_archive_range_violation_rejects_otherwise_stopping_candidate():
    plan = demo_plan()
    with pytest.raises(ApprovalError) as exc_info:
        search_approved_roll(plan, (0, 5))
    assert exc_info.value.cheapest is not None


def test_adjustable_options_are_encoded_with_real_readback():
    # 查表值经编码后按真实读回量累计：19 这类显示值不允许直接进累计。
    positions = [
        Position(item_id="X", number=2, reading=None),
        Position(item_id=None, number=4, reading=20),
        Position(item_id=None, number=5, reading=10),
    ]
    adjustables = [
        Adjustable("X", 2, (1,), [Option(reading=19, cost=1), Option(reading=10, cost=2)])
    ]
    plan = RollPlan(positions, adjustables)
    report_19 = evaluate_candidate(plan, {"X": 19}, (0, 100))
    # 19 编码为 1，读回 10；累计 10、30、40，停在末条而非第二条。
    assert report_19.stop_line == 3
    assert report_19.total_reading == 40
    assert report_19.feasible is True
