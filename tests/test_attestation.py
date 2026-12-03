#!/usr/bin/env python
# Copyright (c) 2013-2025 Andrea Bonomi <andrea.bonomi@gmail.com>
#
# Published under the terms of the MIT license.

import cstruct
from cstruct import LITTLE_ENDIAN, NATIVE_ORDER, MemCStruct

import pytest

from cstruct.attestation import (
    AttestationError,
    NoSolution,
    certify_volume,
    read_side,
)

DECLARATION = "struct { uint8_t kind; uint16_t n; uint8_t samples[]; }"
ORIGINAL = bytes([1, 2, 0, 0, 7, 2, 0, 0])
SEGMENT = [(0, 8)]


class PackedRecord(MemCStruct):
    __byte_order__ = LITTLE_ENDIAN
    __def__ = DECLARATION


class NativeRecord(MemCStruct):
    __byte_order__ = NATIVE_ORDER
    __def__ = DECLARATION


def test_flexible_view_is_instance_local():
    first = PackedRecord(ORIGINAL, flexible_array_length=2)
    assert first.samples == [0, 7]
    assert len(first) == 5
    assert PackedRecord.__fields_types__["samples"].vlen_ex == 0

    other = PackedRecord(ORIGINAL, flexible_array_length=0)
    assert other.samples == []
    assert len(other) == 3
    assert len(first) == 5
    assert first.samples == [0, 7]

    first.unpack_from(ORIGINAL, 0, flexible_array_length=2)
    assert first.samples == [0, 7]
    assert len(first) == 5


def test_native_layout_rounds_record_size():
    native = NativeRecord(ORIGINAL, flexible_array_length=2)
    assert native.kind == 1
    assert native.__fields_types__["n"].offset == 2
    assert native.samples == [7, 2]
    assert len(native) == 6

    empty = NativeRecord(ORIGINAL[4:], flexible_array_length=0)
    assert empty.kind == 7
    assert len(empty) == 4


def test_single_ticket_fixes_packed_sample():
    side_a = [{"records": [{"kind": 1, "samples": (0, 9)}, {"samples_len": 0}], "count": 2}]
    side_b = [{"records": [{}, {}], "count": 2}]
    ticket = [{"intervals": [(4, 5)], "options": [{"data": b"\x09", "cost": 1}]}]

    result = certify_volume(ORIGINAL, SEGMENT, (side_a, side_b), ticket)
    assert result.cost == 1
    assert result.volume == bytes([1, 2, 0, 0, 9, 2, 0, 0])
    assert [(r.start, r.kind, r.n, r.samples) for r in result.a_records] == [
        (0, 1, 2, (0, 9)),
        (5, 2, 0, ()),
    ]
    assert [(r.start, r.kind, r.n, r.samples) for r in result.b_records] == [
        (0, 1, 0, ()),
        (4, 9, 0, ()),
    ]


def test_ticket_rejected_when_native_kind_is_signed():
    side_a = [{"records": [{"kind": 1, "samples": (0, 9)}, {"samples_len": 0}], "count": 2}]
    side_b = [{"records": [{}, {"kind": 7}], "count": 2}]
    ticket = [{"intervals": [(4, 5)], "options": [{"data": b"\x09", "cost": 1}]}]

    with pytest.raises(NoSolution):
        certify_volume(ORIGINAL, SEGMENT, (side_a, side_b), ticket)


def test_original_bytes_survive_and_both_read_to_end():
    side_a = [{"records": [{"samples_len": 2}, {"samples_len": 0}], "count": 2}]
    side_b = [{"records": [{}, {"kind": 7}], "count": 2}]

    result = certify_volume(ORIGINAL, SEGMENT, (side_a, side_b), [])
    assert result.cost == 0
    assert result.volume == ORIGINAL
    assert result.a_records[-1].end == 8
    assert result.b_records[-1].end == 8


def test_signed_start_and_table_bounds():
    side_a = [{"records": [{"start": 1, "samples_len": 2}], "count": 1}]
    side_b = [{"records": [{}, {}, {}, {}], "count": 4}]
    with pytest.raises(NoSolution):
        certify_volume(ORIGINAL, SEGMENT, (side_a, side_b), [])


def test_ticket_uses_one_option_across_far_segments():
    volume = bytearray(24)
    volume[0] = 7
    volume[12] = 9
    side_a = [
        {"records": [{"kind": 9}, {}, {}, {}], "count": 4},
        {"records": [{"kind": 9}, {}, {}, {}], "count": 4},
    ]
    side_b = [{"records": [{}, {}, {}], "count": 3}, {"records": [{}, {}, {}], "count": 3}]
    ticket = [
        {
            "intervals": [(0, 1), (12, 13)],
            "options": [
                {"data": [b"\x07", b"\x09"], "cost": 0},
                {"data": [b"\x09", b"\x09"], "cost": 3},
            ],
        }
    ]
    result = certify_volume(volume, [(0, 12), (12, 24)], (side_a, side_b), ticket)
    assert result.cost == 3
    assert result.volume[0] == 9
    assert result.volume[12] == 9
    assert result.ticket_choices == {0: 1}


def test_zero_change_is_only_a_listed_option():
    volume = bytearray(24)
    volume[0] = 7
    volume[12] = 9
    side_a = [{"records": [{"kind": 7}, {}, {}, {}], "count": 4}, {"records": [{"kind": 9}, {}, {}, {}], "count": 4}]
    side_b = [{"records": [{}, {}, {}], "count": 3}, {"records": [{}, {}, {}], "count": 3}]

    with_none = [{"intervals": [(0, 1)], "options": [{"data": None, "cost": 0}, {"data": b"\x09", "cost": 2}]}]
    result = certify_volume(volume, [(0, 12), (12, 24)], (side_a, side_b), with_none)
    assert result.cost == 0
    assert result.volume[0] == 7

    without_none = [{"intervals": [(0, 1)], "options": [{"data": b"\x09", "cost": 2}]}]
    with pytest.raises(NoSolution):
        certify_volume(volume, [(0, 12), (12, 24)], (side_a, side_b), without_none)


def test_cost_is_minimised_with_three_options():
    volume = bytearray(12)
    side_a = [{"records": [{"kind": 9}, {}, {}, {}], "count": 4}]
    side_b = [{"records": [{}, {}, {}], "count": 3}]
    ticket = [
        {
            "intervals": [(0, 1)],
            "options": [
                {"data": b"\x07", "cost": 0},
                {"data": b"\x09", "cost": 4},
                {"data": b"\x0b", "cost": 2},
            ],
        }
    ]
    result = certify_volume(volume, [(0, 12)], (side_a, side_b), ticket)
    assert result.cost == 4
    assert result.volume[0] == 9


def test_option_cost_is_charged_once_not_per_interval():
    volume = bytearray(24)
    side_a = [
        {"records": [{"kind": 1}, {}, {}, {}], "count": 4},
        {"records": [{"kind": 1}, {}, {}, {}], "count": 4},
    ]
    side_b = [{"records": [{}, {}, {}], "count": 3}, {"records": [{}, {}, {}], "count": 3}]
    ticket = [
        {
            "intervals": [(0, 1), (12, 13)],
            "options": [{"data": [b"\x01", b"\x01"], "cost": 5}],
        }
    ]
    result = certify_volume(volume, [(0, 12), (12, 24)], (side_a, side_b), ticket)
    assert result.cost == 5


def test_unused_ticket_still_uses_cheapest_option():
    volume = bytes([1, 2, 0, 0, 7, 2, 0, 0])
    side_a = [{"records": [{"samples_len": 2}, {"samples_len": 0}], "count": 2}]
    side_b = [{"records": [{}, {}], "count": 2}]
    ticket = [
        {
            "intervals": [(2, 3)],
            "options": [{"data": b"\x01", "cost": 4}, {"data": b"\x00", "cost": 1}],
        }
    ]
    result = certify_volume(volume, [(0, 8)], (side_a, side_b), ticket)
    assert result.cost == 1
    assert result.ticket_choices == {0: 1}


def test_overlapping_tickets_are_rejected():
    side_a = [{"records": [{"samples_len": 2}, {"samples_len": 0}], "count": 2}]
    side_b = [{"records": [{}, {}], "count": 2}]
    tickets = [
        {"intervals": [(0, 2)], "options": [{"data": None, "cost": 0}]},
        {"intervals": [(1, 3)], "options": [{"data": None, "cost": 0}]},
    ]
    with pytest.raises(AttestationError):
        certify_volume(ORIGINAL, [(0, 8)], (side_a, side_b), tickets)


def test_read_side_uses_unmodified_reader():
    volume = bytes([1, 2, 0, 0, 9, 2, 0, 0])
    table = [{"records": [{"samples": (0, 9)}, {"samples_len": 0}], "count": 2}]
    rows = read_side(volume, [(0, 8)], table, "a")
    assert [(row.start, row.end, row.samples) for row in rows] == [(0, 5, (0, 9)), (5, 8, ())]


def test_declared_record_count_is_enforced():
    side_a = [{"records": [{"samples_len": 2}], "count": 1}]
    side_b = [{"records": [{}, {}, {}], "count": 3}]
    with pytest.raises(AttestationError):
        certify_volume(ORIGINAL, [(0, 8)], (side_a, side_b), [])


def test_twenty_thousand_records():
    length = 60000
    volume = bytearray(length)
    side_a = [{"records": [{} for _ in range(20000)], "count": 20000}]
    side_b = [{"records": [{} for _ in range(15000)], "count": 15000}]
    result = certify_volume(volume, [(0, length)], (side_a, side_b), [])
    assert len(result.a_records) == 20000
    assert len(result.b_records) == 15000
    assert result.a_records[-1].end == 60000
    assert result.b_records[-1].end == 60000


def test_parse_default_is_memcstruct():
    assert issubclass(cstruct.parse(DECLARATION), MemCStruct)
