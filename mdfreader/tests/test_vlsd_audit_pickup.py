# -*- coding: utf-8 -*-
"""Tests for the optional audit-driven VLSD variable-length pickup path.

These tests encode the endurance-reel audit scenarios from the task:

* canonical two-payload SD area (``len1 'A'`` at logical 0, ``len1 'B'`` at 5);
* three audit rows with original pointers 0, 5, 0 -> A, B, A;
* subset + reversed delivery; single pointer 0 must never touch the second
  record;
* physical block splitting across the A length-field/value boundary;
* catalog approval gating and precise missing-segment reporting;
* same logical offset in distinct catalog-declared data areas must not share
  evidence; sharing is scoped by (data area, record start);
* UTF-8 / fixed-width binary payloads;
* differential cross-check against the frozen physical-order SD reader
  ``mdfreader.mdf4reader._read_sd_block``;
* sparse windows on a long multi-block area never decode the whole area and
  only fetch covering blocks.
"""
import struct
import zlib

import pytest

from mdfreader.vlsd_pickup import (
    AuditRow,
    AuditSheet,
    DataAreaCatalog,
    MissingSegmentError,
    PhysicalBlock,
    PickupSession,
    SampleRecordIndex,
    VariableLengthPickup,
    build_ab_area_bytes,
    pick_audit,
    scan_length_prefixed,
    split_logical_blocks,
)

AB_AREA = build_ab_area_bytes()  # b"\x01\x00\x00\x00A\x01\x00\x00\x00B"


def _catalog_single_block(data=AB_AREA, block_id="sd0", area_id="reel-signal"):
    return DataAreaCatalog([PhysicalBlock(block_id, area_id, 0, data=data)])


def _loader_block(block_id, area_id, order, blob, *, approved=True, calls=None):
    def loader():
        if calls is not None:
            calls[block_id] = calls.get(block_id, 0) + 1
        return blob

    return PhysicalBlock(
        block_id, area_id, order, loader=loader, length=len(blob), approved=approved
    )


# ---------------------------------------------------------------------------
# Canonical small SD area and audit pointer paths
# ---------------------------------------------------------------------------

def test_canonical_three_rows_full_order_returns_a_b_a_with_provenance():
    catalog = _catalog_single_block()
    pickup = VariableLengthPickup(catalog, encoding="binary")

    report = pickup.pick([
        AuditRow(row_id=1, pointer=0),
        AuditRow(row_id=2, pointer=5),
        AuditRow(row_id=3, pointer=0),
    ])

    assert report.values == [b"A", b"B", b"A"]
    assert [result.row_id for result in report] == [1, 2, 3]
    assert [result.logical_position for result in report] == [0, 5, 0]
    assert [result.length for result in report] == [1, 1, 1]

    first_a, b_record, second_a = report.results
    assert first_a.record_key == ("reel-signal", 0)
    assert b_record.record_key == ("reel-signal", 5)
    assert second_a.record_key == ("reel-signal", 0)
    assert first_a.reused is False
    assert second_a.reused is True  # same original record identity, read once

    # Every approved audit row keeps its own result and its own block range.
    assert len(report) == 3
    assert first_a.block_ranges[0].block_id == "sd0"
    assert [(r.logical_start, r.logical_end) for r in first_a.block_ranges] == [
        (0, 4), (4, 5),
    ]
    assert [(r.logical_start, r.logical_end) for r in b_record.block_ranges] == [
        (5, 9), (9, 10),
    ]
    assert second_a.block_ranges == first_a.block_ranges

    # The decoded values are re-readable through the sample index as well.
    index = SampleRecordIndex({1001: 0, 1002: 5, 1003: 0}, data_area_id="reel-signal")
    indexed = pick_audit(
        [AuditRow(row_id="L1", sample_no=1001),
         AuditRow(row_id="L2", sample_no=1002),
         AuditRow(row_id="L3", sample_no=1003)],
        catalog=catalog, index=index, encoding="binary",
    )
    assert indexed.values == [b"A", b"B", b"A"]
    assert [r.sample_no for r in indexed] == [1001, 1002, 1003]


def test_subset_last_two_rows_reversed_delivers_a_then_b_same_identity():
    catalog = _catalog_single_block()
    pickup = VariableLengthPickup(catalog, encoding="binary")

    # Original audit rows: 1 -> 0 (A), 2 -> 5 (B), 3 -> 0 (A).
    # Select rows 2 and 3 and deliver them in reversed order.
    sheet = AuditSheet.from_pointers([0, 5, 0], row_ids=[1, 2, 3])
    selected = sheet.subset([1, 2]).reversed()
    report = pickup.pick(selected)

    assert [row.row_id for row in report] == [3, 2]
    assert report.values == [b"A", b"B"]
    a_row, b_row = report.results
    assert a_row.logical_position == 0
    assert a_row.record_key == ("reel-signal", 0)
    assert b_row.logical_position == 5

    # A still names the same original payload and original block range as the
    # full physical-order read.
    full = VariableLengthPickup(_catalog_single_block()).pick(
        [AuditRow(1, pointer=0), AuditRow(2, pointer=5), AuditRow(3, pointer=0)]
    )
    full_a = full.get(1)
    assert [r.as_dict()["block_ranges"] for r in report if r.row_id == 3][0] == \
        [br.as_dict() for br in full_a.block_ranges]


def test_only_last_pointer_zero_emits_only_a_and_never_touches_second_record():
    catalog = _catalog_single_block()
    pickup = VariableLengthPickup(catalog, encoding="binary")

    report = pickup.pick([AuditRow(row_id=9, pointer=0)])

    assert report.values == [b"A"]
    accessed = [(entry["logical_start"], entry["logical_end"])
                for entry in catalog.read_log]
    # Only the A length prefix [0,4) and A value [4,5) may be accessed; the
    # second length field at [5,9) and B byte at [9,10) are never read.
    assert accessed == [(0, 4), (4, 5)]
    assert all(end <= 5 for start, end in accessed)


def test_row_shapes_and_functional_entry_are_accepted():
    catalog = _catalog_single_block()
    report = pick_audit(
        [(1, 0), {"row_id": 2, "pointer": 5}, AuditRow(3, pointer=0)],
        catalog=catalog,
        encoding="binary",
    )
    assert report.values == [b"A", b"B", b"A"]
    assert [r.row_id for r in report] == [1, 2, 3]

    sheet = AuditSheet.from_pointers([0, 5, 0])
    assert len(sheet.subset([0])) == 1
    assert [r.pointer for r in sheet.reversed()] == [0, 5, 0]


# ---------------------------------------------------------------------------
# Multi-block physical data areas and approval
# ---------------------------------------------------------------------------

def test_split_two_blocks_boundary_between_length_tail_and_value():
    first_block, second_block = split_logical_blocks(AB_AREA, [4])
    assert first_block == b"\x01\x00\x00\x00"      # A's 4-byte length field
    assert second_block == b"A\x01\x00\x00\x00B"   # A byte + second record

    calls = {}
    catalog = DataAreaCatalog([
        _loader_block("block-a-head", "reel-signal", 0, first_block, calls=calls),
        _loader_block("block-a-value", "reel-signal", 1, second_block, calls=calls),
    ])
    session = None
    pickup = VariableLengthPickup(catalog, encoding="binary", session=session)

    report = pickup.pick([AuditRow(row_id=1, pointer=0)])
    result = report[0]
    assert result.value == b"A"
    assert result.logical_position == 0
    assert [(br.block_id, br.logical_start, br.logical_end,
             br.physical_start, br.physical_end) for br in result.block_ranges] == [
        ("block-a-head", 0, 4, 0, 4),
        ("block-a-value", 4, 5, 0, 1),
    ]
    # Only the two blocks that cover record A are fetched, each exactly once.
    assert calls == {"block-a-head": 1, "block-a-value": 1}

    # A second audit row for the same original record reuses the evidence and
    # does not re-fetch any block payload.
    again = pickup.pick([AuditRow(row_id=2, pointer=0)])[0]
    assert again.value == b"A"
    assert again.reused is True
    assert calls == {"block-a-head": 1, "block-a-value": 1}


def test_length_prefix_straddling_block_boundary_is_assembled():
    head, tail = split_logical_blocks(AB_AREA, [2])
    catalog = DataAreaCatalog([
        PhysicalBlock("b0", "area", 0, data=head),
        PhysicalBlock("b1", "area", 1, data=tail),
    ])
    result = VariableLengthPickup(catalog).pick_one(AuditRow(1, pointer=0))
    assert result.value == b"A"
    header_ranges = [br for br in result.block_ranges if br.logical_start < 4]
    assert {br.block_id for br in header_ranges} == {"b0", "b1"}


def test_unapproved_covering_block_reports_exact_missing_segment():
    head, tail = split_logical_blocks(AB_AREA, [4])
    catalog = DataAreaCatalog([
        PhysicalBlock("block-a-head", "reel-signal", 0, data=head, approved=True),
        PhysicalBlock("block-a-value", "reel-signal", 1, data=tail, approved=False),
        PhysicalBlock("unrelated-approved", "reel-signal", 2, data=b"x" * 8, approved=True),
    ])
    pickup = VariableLengthPickup(catalog, encoding="binary")

    with pytest.raises(MissingSegmentError) as exc_info:
        pickup.pick([AuditRow(row_id=7, pointer=0)])

    error = exc_info.value
    assert error.row_id == 7
    assert error.data_area_id == "reel-signal"
    assert error.record_start == 0
    # A's value byte is logical [4,5); the covering block is not approved.
    assert error.missing_ranges == ((4, 5),)
    missing = error.missing_segments[0]
    assert missing.reason == "physical_block_not_approved"
    assert missing.block_id == "block-a-value"

    # The approved length-prefix block was read for the own length field, but
    # the unapproved value block body was never fetched/returned.
    assert [e["block_id"] for e in catalog.read_log] == ["block-a-head"]

    # collect mode: the failed row is reported with no value and the error.
    report = pickup.pick([AuditRow(row_id=7, pointer=0)], errors="collect")
    assert report.ok is False
    failed = report[0]
    assert failed.value is None
    assert isinstance(failed.error, MissingSegmentError)
    assert report.values == []


def test_missing_block_from_catalog_reports_gap():
    head, tail = split_logical_blocks(AB_AREA, [4])
    catalog = DataAreaCatalog([
        PhysicalBlock("block-a-head", "reel-signal", 0, data=head, approved=True),
        # block-a-value deliberately absent from the catalog
    ])
    with pytest.raises(MissingSegmentError) as exc_info:
        VariableLengthPickup(catalog).pick([AuditRow(1, pointer=0)])
    assert exc_info.value.missing_ranges == ((4, 5),)
    assert exc_info.value.missing_segments[0].reason == "beyond_declared_logical_length"


def test_approval_workflow_only_rereads_covering_blocks_after_approval():
    head, tail = split_logical_blocks(AB_AREA, [4])
    calls = {}
    catalog = DataAreaCatalog([
        _loader_block("head", "area", 0, head, calls=calls),
        _loader_block("value", "area", 1, tail, approved=False, calls=calls),
        _loader_block("far", "area", 2, b"Z" * 40, calls=calls),
    ])
    pickup = VariableLengthPickup(catalog)

    with pytest.raises(MissingSegmentError):
        pickup.pick([AuditRow(1, pointer=0)])
    assert "value" not in calls  # unapproved block never materialised

    catalog.approve("value")
    report = pickup.pick([AuditRow(1, pointer=0)])
    assert report.values == [b"A"]
    # Exactly the blocks covering record A (head + value); the far block that
    # only covers later logical space is never read.
    assert set(calls) == {"head", "value"}
    assert calls["head"] == 1
    assert calls["value"] == 1


# ---------------------------------------------------------------------------
# Data-area identity scoping
# ---------------------------------------------------------------------------

def test_same_logical_offset_in_distinct_areas_does_not_share_evidence():
    calls_a, calls_b = {}, {}
    catalog = DataAreaCatalog([
        _loader_block("blk-A", "data-area-A", 0, b"\x01\x00\x00\x00A", calls=calls_a),
        _loader_block("blk-B", "data-area-B", 0, b"\x01\x00\x00\x00C", calls=calls_b),
    ])
    pickup = VariableLengthPickup(catalog)

    report = pickup.pick([
        AuditRow(row_id=1, pointer=0, data_area_id="data-area-A"),
        AuditRow(row_id=2, pointer=0, data_area_id="data-area-B"),
    ])
    assert report.values == [b"A", b"C"]
    assert [result.reused for result in report] == [False, False]
    assert pickup.session.unique_record_count == 2
    assert calls_a == {"blk-A": 1}
    assert calls_b == {"blk-B": 1}

    # Same numeric offset inside the SAME declared area is the same original
    # record identity and reuses the evidence.
    same_area = DataAreaCatalog([
        _loader_block("blk-A2", "data-area-A", 0, b"\x01\x00\x00\x00A", calls=calls_a),
    ])
    same_pickup = VariableLengthPickup(same_area)
    dup = same_pickup.pick([
        AuditRow(row_id=3, pointer=0, data_area_id="data-area-A"),
        AuditRow(row_id=4, pointer=0, data_area_id="data-area-A"),
    ])
    assert dup.values == [b"A", b"A"]
    assert [result.reused for result in dup] == [False, True]
    assert calls_a["blk-A2"] == 1


def test_shared_session_reuses_payload_across_audit_runs():
    catalog = _catalog_single_block()
    session = PickupSession(catalog)
    pickup = VariableLengthPickup(catalog, session=session)
    first = pickup.pick([AuditRow(1, pointer=0), AuditRow(2, pointer=5)])
    assert first.values == [b"A", b"B"]
    second = pickup.pick([AuditRow(3, pointer=0)])
    assert second[0].value == b"A"
    assert second[0].reused is True
    assert session.unique_record_count == 2


# ---------------------------------------------------------------------------
# Payload encodings
# ---------------------------------------------------------------------------

def test_valid_utf8_and_fixed_width_binary_payloads():
    text = "耐久卷-信号"
    text_bytes = text.encode("utf-8")
    binary_payload = struct.pack("<II", 0x01020304, 0x05060708)
    area = (
        len(text_bytes).to_bytes(4, "little") + text_bytes
        + len(binary_payload).to_bytes(4, "little") + binary_payload
    )
    text_offset = 0
    binary_offset = 4 + len(text_bytes)

    catalog = DataAreaCatalog([PhysicalBlock("b", "enc", 0, data=area)])
    report = VariableLengthPickup(catalog, encoding="utf-8").pick([
        AuditRow(1, pointer=text_offset),
        AuditRow(2, pointer=binary_offset),
    ])
    assert report[0].value == text
    assert report[0].length == len(text_bytes)

    binary_report = VariableLengthPickup(catalog, encoding="binary").pick([
        AuditRow(2, pointer=binary_offset),
    ])
    assert binary_report[0].value == binary_payload
    assert binary_report[0].length == len(binary_payload)


def test_strict_own_length_bounds_decoding_not_next_pointer():
    # Two records where a selected next pointer would give a wrong length if
    # derived by subtraction: pointers [0, 5, 0] repeated as in the audit.
    records = scan_length_prefixed(AB_AREA)
    assert [(record.offset, record.length, record.payload) for record in records] == [
        (0, 1, b"A"), (5, 1, b"B"),
    ]
    # The own-length decode at pointer 0 reads exactly one byte even though the
    # following selected pointer (5) - 4 == 1 happens to agree here; craft a
    # case where pointer-difference would over-read: duplicate pointer 0 last.
    catalog = _catalog_single_block()
    result = VariableLengthPickup(catalog).pick_one(AuditRow(3, pointer=0))
    assert result.value == b"A"
    assert result.length == 1
    assert result.payload_offset == 4


# ---------------------------------------------------------------------------
# Frozen entry differential cross-check
# ---------------------------------------------------------------------------

def test_short_physical_order_sd_matches_frozen_sd_reader():
    np = pytest.importorskip("numpy")
    from mdfreader.mdf4reader import _read_sd_block

    # Binary SD: the canonical A/B area in physical order with legal pointers.
    pointers = np.array([0, 5], dtype="<u8")
    frozen_binary = _read_sd_block(10, AB_AREA, len(AB_AREA), 2, pointers)
    assert [bytes(item) for item in frozen_binary] == [b"A", b"B"]

    our = VariableLengthPickup(_catalog_single_block()).pick(
        AuditSheet.from_pointers([0, 5], row_ids=[0, 1])
    )
    assert our.values == [b"A", b"B"]
    assert [record.payload for record in scan_length_prefixed(AB_AREA)] == [b"A", b"B"]

    # UTF-8 SD with multi-byte text and varying payload lengths.
    strings = ["hello", "世界"]
    utf8_area = b"".join(
        len(value.encode("utf-8")).to_bytes(4, "little") + value.encode("utf-8")
        for value in strings
    )
    utf8_pointers = np.array([0, 4 + len("hello".encode("utf-8"))], dtype="<u8")
    frozen_text = _read_sd_block(7, utf8_area, len(utf8_area), 2, utf8_pointers)
    assert [str(item).rstrip("\x00") for item in frozen_text] == strings

    text_report = VariableLengthPickup(
        DataAreaCatalog([PhysicalBlock("sd", "utf8", 0, data=utf8_area)]),
        encoding="utf-8",
    ).pick(AuditSheet.from_pointers(list(utf8_pointers), data_area_id="utf8"))
    assert text_report.values == strings


# ---------------------------------------------------------------------------
# Long area with few selected windows: no whole-area decoding
# ---------------------------------------------------------------------------

def test_sparse_windows_on_long_multi_block_area_fetch_only_covering_blocks():
    record_count = 2000
    stride = 5  # 4-byte length + 1 payload byte
    long_area = bytearray(record_count * stride)
    for index in range(record_count):
        offset = index * stride
        long_area[offset:offset + 4] = (1).to_bytes(4, "little")
        long_area[offset + 4] = index % 256
    long_area = bytes(long_area)

    block_size = 500  # 100 records per physical block
    blocks = split_logical_blocks(long_area, list(range(block_size, len(long_area), block_size)))
    calls = {}
    catalog = DataAreaCatalog([
        _loader_block(f"phys-{order:02d}", "long-signal", order, blob, calls=calls)
        for order, blob in enumerate(blocks)
    ])
    pickup = VariableLengthPickup(catalog, encoding="binary")

    selected = [
        AuditRow(row_id="early", pointer=10 * stride),
        AuditRow(row_id="late", pointer=(record_count - 1) * stride),
    ]
    report = pickup.pick(selected)
    assert report.values == [
        bytes([10 % 256]),
        bytes([(record_count - 1) % 256]),
    ]

    # Only physical blocks 0 (logical [0,500)) and 19 ([9500,10000)) cover the
    # two selected windows; the other 18 blocks are never loaded.
    assert set(calls) == {"phys-00", "phys-19"}
    assert all(count == 1 for count in calls.values())
    accessed_ranges = [(e["logical_start"], e["logical_end"]) for e in catalog.read_log]
    assert accessed_ranges == [(50, 54), (54, 55), (9995, 9999), (9999, 10000)]

    # The full-channel path / offline scan still works on the complete area.
    scanned = scan_length_prefixed(long_area)
    assert len(scanned) == record_count
    assert scanned[-1].payload == bytes([(record_count - 1) % 256])


# ---------------------------------------------------------------------------
# Compressed physical blocks and alternate fixed prefix widths
# ---------------------------------------------------------------------------

def test_compressed_physical_blocks_decompress_before_logical_mapping():
    logical = build_ab_area_bytes()
    head, tail = split_logical_blocks(logical, [4])
    catalog = DataAreaCatalog([
        PhysicalBlock("dz-head", "compressed-area", 0,
                      data=zlib.compress(head), length=len(head),
                      decompressor=zlib.decompress),
        PhysicalBlock("dz-tail", "compressed-area", 1,
                      data=zlib.compress(tail), length=len(tail),
                      decompressor=zlib.decompress),
    ])
    report = VariableLengthPickup(catalog, encoding="binary").pick([
        AuditRow(1, pointer=0), AuditRow(2, pointer=5), AuditRow(3, pointer=0),
    ])
    assert report.values == [b"A", b"B", b"A"]
    assert [r.logical_position for r in report] == [0, 5, 0]


def test_two_byte_fixed_length_prefix_is_supported():
    payload_a = b"X" * 200
    payload_b = b"Y" * 300
    area = (
        struct.pack("<H", len(payload_a)) + payload_a
        + struct.pack("<H", len(payload_b)) + payload_b
    )
    offset_b = 2 + len(payload_a)
    catalog = DataAreaCatalog([PhysicalBlock("b", "u16", 0, data=area)])
    report = VariableLengthPickup(catalog, prefix_width=2, encoding="binary").pick([
        AuditRow(1, pointer=0), AuditRow(2, pointer=offset_b),
    ])
    assert report.values == [payload_a, payload_b]
    assert scan_length_prefixed(area, prefix_width=2)[1].offset == offset_b


# ---------------------------------------------------------------------------
# Import surface / alias compatibility
# ---------------------------------------------------------------------------

def test_package_and_alias_modules_expose_same_implementation():
    import mdfreader
    from mdfreader.vlsd_pickup import VariableLengthPickup as CorePicker
    from mdfreader.vlsd_audit import VariableLengthPickup as AuditAlias
    from mdfreader.varlen_pickup import VariableLengthPickup as VarlenAlias
    from mdfreader.audit_pickup import VariableLengthPickup as PickupAlias
    from mdfreader.varlen_audit import VariableLengthPickup as VarlenAuditAlias

    assert AuditAlias is CorePicker
    assert VarlenAlias is CorePicker
    assert PickupAlias is CorePicker
    assert VarlenAuditAlias is CorePicker
    assert mdfreader.VariableLengthPickup is CorePicker
    assert mdfreader.pick_audit is pick_audit

    import vlsd_audit as root_audit
    import audit_pickup as root_pickup
    import vlsd_pickup as root_core
    import varlen_pickup as root_varlen
    assert root_audit.VariableLengthPickup is CorePicker
    assert root_pickup.pick_audit is pick_audit
    assert root_core.DataAreaCatalog is DataAreaCatalog
    assert root_varlen.AuditRow is AuditRow


def test_report_dicts_carry_positions_and_block_ranges():
    report = VariableLengthPickup(_catalog_single_block()).pick([AuditRow(1, pointer=0)])
    payload = report.to_dicts()[0]
    assert payload["row_id"] == 1
    assert payload["logical_position"] == 0
    assert payload["payload_position"] == 4
    assert payload["value"] == b"A"
    assert payload["record_key"] == ["reel-signal", 0]
    assert payload["block_ranges"][0]["block_id"] == "sd0"


def test_catalog_accepts_mapping_and_tuple_block_specs():
    catalog = DataAreaCatalog([
        {"block_id": "dict-block", "data_area_id": "area", "order": 0,
         "data": AB_AREA, "approved": True},
        ("tuple-block", "area", 1, b"\x01\x00\x00\x00C"),
    ])
    report = pick_audit([AuditRow(1, pointer=0)], catalog=catalog, encoding="binary")
    assert report.values == [b"A"]
    assert report[0].block_ranges[0].block_id == "dict-block"

    text_catalog = DataAreaCatalog([
        {"id": "t", "area": "text-area", "data": (2).to_bytes(4, "little") + "Hi".encode()},
    ])
    text_report = pick_audit(
        [{"row_id": "r1", "pointer": 0}], catalog=text_catalog, encoding="utf-8"
    )
    assert text_report.values == ["Hi"]


def test_shim_modules_re_export_symbol_aliases():
    from mdfreader.vlsd_audit import AuditReader as AuditReaderAlias
    from mdfreader.audit_pickup import AuditIndex as AuditIndexAlias
    from mdfreader.varlen_pickup import parse_length_prefixed as parse_alias
    from mdfreader.vlsd_pickup import AuditReader
    from mdfreader.vlsd_pickup import AuditIndex
    from mdfreader.vlsd_pickup import parse_length_prefixed

    assert AuditReaderAlias is AuditReader
    assert AuditIndexAlias is AuditIndex
    assert parse_alias is parse_length_prefixed
    assert parse_length_prefixed(AB_AREA)[0].payload == b"A"
