# pylint: disable=locally-disabled, missing-module-docstring, missing-function-docstring

import pytest

from x12.parser.align import (
    Alignment,
    Transaction,
    TranslationOption,
    align_segments,
    resolve_batch,
    translate,
)
from x12.schema.schema import Schema
from x12.schema.schema import Segment as SegmentSchema
from x12.schema.schema import Usage, by_segment, by_segment_element


def slip_slots():
    """The repeated, unique H and unique M REF slot table."""

    return [
        SegmentSchema("REF_ANY", Usage.OPTIONAL, by_segment("REF"), False),
        SegmentSchema("REF_H", Usage.REQUIRED, by_segment_element("REF", 1, ["H"])),
        SegmentSchema("REF_M", Usage.REQUIRED, by_segment_element("REF", 1, ["M"])),
    ]


def test_translate_is_one_pass():
    table = {"X": "M", "M": "H"}
    assert translate(["REF", "X", "1"], table) == ["REF", "M", "1"]
    assert translate(["REF", "H", "1"], table) == ["REF", "H", "1"]


def test_alignment_is_lexicographic():
    slots = slip_slots()
    assert align_segments(["REF*H", "REF*M"], slots, {}) == Alignment(
        (1, 2), ("REF_H", "REF_M")
    )
    assert align_segments(["REF*H", "REF*X"], slots, {"X": "M"}) == Alignment(
        (1, 2), ("REF_H", "REF_M")
    )


@pytest.mark.parametrize(
    "segments, expected",
    [
        (["REF*H", "REF*M"], ("REF_H", "REF_M")),
    ],
)
def test_single_codes_occupy_declared_slots(segments, expected):
    slots = slip_slots()
    assert align_segments(segments, slots, {}).slot_names == expected


def test_missing_required_slot_blocks_alignment():
    slots = slip_slots()
    assert align_segments(["REF*H"], slots, {}) is None
    assert align_segments(["REF*M"], slots, {}) is None
    assert align_segments(["REF*H", "REF*M"], slots, {"X": "M"}) is not None


def test_slip_batch():
    slots = slip_slots()
    options = [TranslationOption("X", ("X", "H", "M"))]
    transactions = [
        Transaction("甲", ("REF*X", "REF*M")),
        Transaction("乙", ("REF*H", "REF*X")),
        Transaction("丙", ("REF*H", "REF*X")),
    ]

    result = resolve_batch(transactions, slots, options)

    assert result.code_table["X"] == "M"
    assert result.accepted_ids == ["乙", "丙"]
    assert result.pending_ids == ["甲"]
    assert [item.alignment.positions for item in result.accepted] == [(2, 3), (2, 3)]
    assert result.pending[0].reason.position == 2


def test_standalone_甲_may_choose_H():
    slots = slip_slots()
    options = [TranslationOption("X", ("X", "H", "M"))]
    assert align_segments(["REF*X", "REF*M"], slots, {"X": "H"}).positions == (2, 3)


def test_repeated_slot_first_is_not_enough():
    slots = slip_slots()
    assert align_segments(["REF*H", "REF*X"], slots, {}) is None
    assert align_segments(["REF*H", "REF*X"], slots, {"X": "M"}).positions == (2, 3)


def test_non_unique_slot_can_be_repeated_across_skipped_slots():
    slots = [
        SegmentSchema("A", Usage.OPTIONAL, by_segment("REF"), False),
        SegmentSchema("B", Usage.OPTIONAL, by_segment("REF")),
    ]
    assert align_segments(["REF*1", "REF*2", "REF*3"], slots, {}).positions == (1, 1, 1)
    slots = [
        SegmentSchema("A", Usage.OPTIONAL, by_segment("REF"), False),
        SegmentSchema("B", Usage.REQUIRED, by_segment("REF")),
    ]
    assert align_segments(["REF*1", "REF*2", "REF*3"], slots, {}).positions == (1, 1, 2)


def test_tie_break_prefers_first_handover_candidate():
    slots = [
        SegmentSchema("REF_H", Usage.OPTIONAL, by_segment_element("REF", 1, ["H"])),
        SegmentSchema("REF_M", Usage.OPTIONAL, by_segment_element("REF", 1, ["M"])),
    ]
    options = [TranslationOption("X", ("H", "M"))]
    result = resolve_batch(
        [Transaction("甲", ("REF*X",))], slots, options
    )
    assert result.accepted_ids == ["甲"]
    assert result.corrections == {"X": "H"}
    assert result.accepted[0].alignment.positions == (1,)


def test_style_reused_by_appearance_mapping():
    slots = slip_slots()
    options = [TranslationOption("X", ("H", "M"))]
    transactions = [
        Transaction("a", (["REF", "H"], ["REF", "X"]), "REF*H,REF*CODE"),
        Transaction("b", (["REF", "H"], ["REF", "X"]), "REF*H,REF*CODE"),
    ]
    result = resolve_batch(transactions, slots, options)
    assert result.accepted_ids == ["a", "b"]
    assert result.corrections == {"X": "M"}


def test_pending_reason_names_a_blocking_slot():
    slots = slip_slots()
    result = resolve_batch(
        [Transaction("甲", ("REF*M",)), Transaction("乙", ("REF*H", "REF*M"))],
        slots,
        [TranslationOption("X", ("X", "H", "M"))],
    )
    assert result.pending_ids == ["甲"]
    assert result.pending[0].reason.slot_name == "REF_H"
    assert result.pending[0].reason.position == 2


def test_style_maps_code_positions_across_occurrences():
    slots = slip_slots()
    transactions = [
        Transaction("a", (["REF", "H"], ["REF", "X"]), "REF*H|REF*{code}"),
        Transaction("b", (["REF", "H"], ["REF", "X"]), "REF*H|REF*{code}"),
        Transaction("c", (["REF", "X"], ["REF", "H"]), "REF*{code}|REF*H"),
    ]
    result = resolve_batch(
        transactions, slots, [TranslationOption("X", ("X", "H", "M"))]
    )
    assert result.pending_ids == ["c"]
    assert result.accepted_ids == ["a", "b"]


def test_repeated_style_is_matched_once():
    from x12 import parser

    slots = slip_slots()
    original = parser.align.align_tokens
    calls = []

    def counting(translated, slot_table):
        calls.append(translated)
        return original(translated, slot_table)

    parser.align.align_tokens = counting
    try:
        transactions = [
            Transaction(
                str(index), (["REF", "H"], ["REF", "X"]), "REF*H|REF*{code}"
            )
            for index in range(200)
        ]
        result = resolve_batch(
            transactions, slots, [TranslationOption("X", ("X", "H", "M"))]
        )
    finally:
        parser.align.align_tokens = original

    assert result.accepted_ids == [str(index) for index in range(200)]
    assert len(calls) <= 4


def test_parsed_loop_transaction():
    from x12.parser.context import Context
    from x12.parser.loop import Loop
    from x12.parser.align import transaction_from_loop

    loop = (
        Loop(Schema("X12"), Context("~", "*", ":"))
        .add_loop(Schema("REF_LOOP"))
        .add_segment("REF*H")
        .parent
        .loops[0]
    )
    loop.add_segment("REF*X")
    transaction = transaction_from_loop("乙", loop)
    result = resolve_batch(
        [transaction], slip_slots(), [TranslationOption("X", ("H", "M"))]
    )
    assert result.accepted[0].alignment.positions == (2, 3)
    assert result.pending == []
