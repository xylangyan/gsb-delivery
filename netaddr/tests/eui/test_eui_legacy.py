"""
Tests for the legacy 8-byte EUI ticket reconciliation contrib module.

The scenarios mirror the reconciliation problem: two netaddr EUI conventions
(plain ``eui64`` and RFC 4291 ``modified_eui64``), 48-bit versus native
64-bit originals that can share 8 bytes, per-shift explainability that can
be jointly contradictory, and compact storage for million-row archives.
"""

import random
from array import array

import pytest

from netaddr import EUI
from netaddr.contrib.eui_legacy import (
    PLAIN,
    MODIFIED,
    RULES,
    UBIT_MASK,
    AcceptanceReport,
    CounterShift,
    EuiLegacyError,
    Explanation,
    KeyClashError,
    LegacyArchive,
    LegacyArchiveBuilder,
    LegacyReceipt,
    ReconcileReport,
    _CompactKeyMap,
    _radix_sort_ids,
    convert,
    invert_legacy,
    verify_output,
)

MAC = 0x112233445566
NATIVE = 0x112233FFFE445566
LEGACY = convert(PLAIN, 48, MAC)


# -- conversion primitives ---------------------------------------------------


def test_convert_matches_netaddr_library():
    for width, value in ((48, MAC), (64, NATIVE), (48, 0), (64, 2**64 - 1)):
        eui = EUI(value, version=width)
        assert int(eui.eui64()) == convert(PLAIN, width, value)
        assert int(eui.modified_eui64()) == convert(MODIFIED, width, value)
        for rule in RULES:
            packed = verify_output(rule, width, value)
            assert packed == convert(rule, width, value).to_bytes(8, 'big')
            assert len(packed) == 8


def test_modified_differs_only_by_ubit():
    assert convert(MODIFIED, 48, MAC) == convert(PLAIN, 48, MAC) ^ UBIT_MASK
    assert convert(MODIFIED, 64, NATIVE) == convert(PLAIN, 64, NATIVE) ^ UBIT_MASK


def test_convert_validates_width_and_rule():
    with pytest.raises(ValueError):
        convert('bogus', 48, MAC)
    with pytest.raises(ValueError):
        convert(PLAIN, 32, MAC)
    with pytest.raises(ValueError):
        convert(PLAIN, 48, 2**48)


def test_invert_legacy_reports_both_provenances():
    # An FFFE-marked value inverts to a native 64-bit and a 48-bit original.
    candidates = invert_legacy(LEGACY, PLAIN)
    assert (64, NATIVE) in candidates
    assert (48, MAC) in candidates
    # The modified convention un-flips the u-bit before inverting.
    modified_legacy = convert(MODIFIED, 48, MAC)
    assert invert_legacy(modified_legacy, MODIFIED) == (
        (64, modified_legacy ^ UBIT_MASK),
        (48, MAC),
    )


def test_invert_legacy_without_marker_has_single_native_origin():
    plain_native = 0x0102030405060708
    candidates = invert_legacy(plain_native, PLAIN)
    assert candidates == ((64, plain_native),)


# -- receipt and archive basics ----------------------------------------------


def test_receipt_validation():
    with pytest.raises(ValueError):
        LegacyReceipt('s', 1, LEGACY, rule='bogus')
    with pytest.raises(ValueError):
        LegacyReceipt('s', 1, 2**64)
    with pytest.raises(ValueError):
        LegacyReceipt('s', 1, LEGACY, origin_width=48)  # value missing
    receipt = LegacyReceipt('s', 1, LEGACY, origin_width=48, origin_value=MAC)
    assert receipt.origin_confirmed
    assert receipt.origin_id == (48, MAC)
    assert receipt.output(PLAIN) == LEGACY


def _mixed_archive():
    return LegacyArchive(
        [
            LegacyReceipt(
                'A', 1, LEGACY, 'R1', 48, MAC, rule=PLAIN, external_ref=True, same_content=True
            ),
            LegacyReceipt('B', 1, LEGACY, 'R2', 64, NATIVE, rule=MODIFIED, same_content=False),
            LegacyReceipt('C', 1, 9, 'R1'),  # pending, no origin
        ]
    )


def test_archive_lookups_and_views():
    archive = _mixed_archive()
    assert len(archive) == 3
    assert archive.shift_ids == ('A', 'B', 'C')
    view = archive.receipt(('A', 1))
    assert view.shift_id == 'A'
    assert view.seq == 1
    assert view.legacy_value == LEGACY
    assert view.shelf == 'R1'
    assert view.origin_width == 48
    assert view.origin_value == MAC
    assert view.rule == PLAIN
    assert view.external_ref is True
    assert view.same_content is True
    pending = archive.receipt(('C', 1))
    assert pending.origin_width is None
    assert pending.origin_value is None
    assert not pending.origin_confirmed
    # Value index joins same-value records across shifts.
    assert {r.shift_id for r in archive.receipts_for_value(LEGACY)} == {'A', 'B'}
    # Shelf index is a direct lookup, not a full scan.
    assert {r.shift_id for r in archive.shelf_query('R1')} == {'A', 'C'}
    assert {r.shift_id for r in archive.shelf_query(('R1', 'R2'))} == {'A', 'B', 'C'}
    with pytest.raises(KeyError):
        archive.receipt(('A', 99))


def test_builder_matches_list_construction_and_rejects_duplicates():
    receipts = [
        LegacyReceipt('A', 1, LEGACY, origin_width=48, origin_value=MAC),
        LegacyReceipt('A', 2, 9, origin_width=64, origin_value=9),
    ]
    list_archive = LegacyArchive(receipts)
    builder = LegacyArchiveBuilder()
    for receipt in receipts:
        builder.add(receipt)
    built = builder.build()
    assert built.receipt(('A', 2)).origin_value == 9
    assert len(built) == len(list_archive)
    duplicate = LegacyArchiveBuilder()
    duplicate.add(LegacyReceipt('A', 1, LEGACY))
    duplicate.add(LegacyReceipt('A', 1, 9))
    with pytest.raises(ValueError):
        duplicate.build()


def test_explanation_is_reopenable_and_library_verified():
    archive = _mixed_archive()
    explanation = archive.explain(LEGACY)
    assert isinstance(explanation, Explanation)
    assert len(explanation.receipts) == 2
    assert (48, MAC) in explanation.candidates[PLAIN]
    assert explanation.verify() is True


# -- confirmations (the "two corrections" narrative) -------------------------


def test_confirm_origin_lifecycle():
    archive = LegacyArchive([LegacyReceipt('D', 1, LEGACY, shelf='R7')])
    with pytest.raises(EuiLegacyError):
        archive.confirm_origin(('D', 1), 64, 0xDEADBEEF)
    archive.confirm_origin(('D', 1), 48, MAC)
    view = archive.receipt(('D', 1))
    assert view.origin_confirmed and view.origin_value == MAC
    # Cached output columns are updated in place for the corrected row.
    assert archive._output_column(PLAIN)[archive._id_for_key(('D', 1))] == LEGACY
    with pytest.raises(EuiLegacyError):
        archive.confirm_origin(('D', 1), 48, MAC)


def test_confirm_origin_respects_pinned_rule():
    archive = LegacyArchive([LegacyReceipt('D', 1, LEGACY, rule=MODIFIED)])
    # MAC under plain reproduces LEGACY, but the ticket pins modified.
    with pytest.raises(EuiLegacyError):
        archive.confirm_origin(('D', 1), 48, MAC)


# -- per-shift and global feasibility ----------------------------------------


def test_separately_explainable_but_jointly_contradictory_pinned_rules():
    archive = _mixed_archive()
    assert archive.feasible_rules('A') == {PLAIN}
    assert archive.feasible_rules('B') == {MODIFIED}
    report = archive.reconcile()
    assert isinstance(report, ReconcileReport)
    assert not report.feasible
    assert report.shared_rules == frozenset()
    assert report.counterexample['kind'] == 'pinned_rule_conflict'
    assert report.confirmed_count == 2 and report.pending_count == 1


def test_shift_pinning_both_rules_has_no_signable_rule():
    archive = LegacyArchive(
        [
            LegacyReceipt('S', 1, LEGACY, rule=PLAIN, origin_width=48, origin_value=MAC),
            LegacyReceipt('S', 2, LEGACY, rule=MODIFIED, origin_width=48, origin_value=MAC),
        ]
    )
    assert archive.feasible_rules('S') == set()


def test_cross_shift_key_clash_counterexample():
    clash_value = convert(PLAIN, 48, 0xAABBCC010203)
    archive = LegacyArchive(
        [
            LegacyReceipt('X', 1, clash_value, origin_width=48, origin_value=0xAABBCC010203),
            LegacyReceipt('Y', 1, clash_value, origin_width=64, origin_value=clash_value),
        ]
    )
    # Each shift alone has both rules available; together they collide.
    assert archive.feasible_rules('X') == set(RULES)
    assert archive.feasible_rules('Y') == set(RULES)
    report = archive.reconcile()
    assert not report.feasible
    counter = report.counterexample
    assert counter['kind'] == 'cross_shift_key_clash'
    assert counter['rule'] == PLAIN
    assert counter['new_value'] == clash_value


def test_external_anchor_blocks_other_rule():
    archive = _mixed_archive()
    assert archive.countersign('A', PLAIN)
    with pytest.raises(EuiLegacyError):
        archive.countersign('A', MODIFIED)


def test_repeated_occurrences_share_key_but_distinct_origins_clash():
    archive = LegacyArchive(
        [
            LegacyReceipt('E', 1, LEGACY, 'R7', 48, MAC, occurrence=1, same_content=True),
            LegacyReceipt('E', 2, LEGACY, 'R9', 48, MAC, occurrence=2, same_content=True),
        ]
    )
    report = archive.accept([archive.countersign('E', MODIFIED)])
    assert isinstance(report, AcceptanceReport)
    assert report.key_count == 1  # one original -> one key, two receipts
    assert report.confirmed_count == 2


def test_reading_consistency_detects_differing_readouts():
    consistent = LegacyArchive(
        [
            LegacyReceipt('E', 1, LEGACY, origin_width=48, origin_value=MAC, same_content=True),
            LegacyReceipt('E', 2, LEGACY, origin_width=48, origin_value=MAC, same_content=True),
        ]
    )
    assert consistent.reading_consistency() == []
    inconsistent = LegacyArchive(
        [
            LegacyReceipt('F', 1, LEGACY, origin_width=48, origin_value=MAC, same_content=False),
            LegacyReceipt('F', 2, LEGACY, origin_width=48, origin_value=MAC, same_content=True),
        ]
    )
    assert len(inconsistent.reading_consistency()) == 1


def test_two_corrections_can_turn_a_pending_group_unsignable():
    # While one side is pending there is no contradiction; confirming the
    # 48-bit original exposes a clash with a native 64-bit on the same bytes.
    clash_value = convert(PLAIN, 48, MAC)
    archive = LegacyArchive(
        [
            LegacyReceipt('G', 1, clash_value),  # pending
            LegacyReceipt('H', 1, clash_value, origin_width=64, origin_value=clash_value),
        ]
    )
    assert archive.reconcile().counterexample is None
    archive.confirm_origin(('G', 1), 48, MAC)
    report = archive.reconcile()
    assert not report.feasible
    assert report.counterexample['kind'] == 'cross_shift_key_clash'
    # The u-bit XOR is a bijection, so the equality survives both rules:
    # each shift alone is signable but no shared rule exists.
    for rule in RULES:
        archive.countersign('G', rule).verify_with_library(archive)
        archive.countersign('H', rule).verify_with_library(archive)
        with pytest.raises(KeyClashError):
            archive.accept(
                [
                    archive.countersign('G', rule),
                    archive.countersign('H', rule),
                ]
            )


def test_external_anchor_pins_a_solvable_shared_rule():
    archive = LegacyArchive(
        [
            LegacyReceipt(
                'A', 1, LEGACY, origin_width=48, origin_value=MAC, rule=PLAIN, external_ref=True
            ),
            LegacyReceipt(
                'B',
                1,
                convert(PLAIN, 48, 0xAABBCC010203),
                origin_width=48,
                origin_value=0xAABBCC010203,
            ),
        ]
    )
    report = archive.reconcile()
    assert report.feasible and report.shared_rule == PLAIN
    acceptance = archive.accept(
        [
            archive.countersign('A', PLAIN),
            archive.countersign('B', PLAIN),
        ]
    )
    assert acceptance.shared_rule == PLAIN and acceptance.key_count == 2


# -- counter-signing and acceptance ------------------------------------------


def test_countersign_packed_bytes_and_library_verification():
    archive = _mixed_archive()
    counter = archive.countersign('A', PLAIN)
    assert isinstance(counter, CounterShift)
    assert counter.shared_setting == ('A', PLAIN)
    assert counter.packed(archive, ('A', 1)) == LEGACY.to_bytes(8, 'big')
    assert counter.verify_with_library(archive) is True
    assert counter.pending_keys(archive) == []
    anchors = counter.external_anchors(archive)
    assert anchors[('A', 1)] == LEGACY.to_bytes(8, 'big')


def test_countersign_reports_key_clash_with_real_receipts():
    clash_value = convert(PLAIN, 48, 0xAABBCC010203)
    archive = LegacyArchive(
        [
            LegacyReceipt('C', 1, clash_value, origin_width=48, origin_value=0xAABBCC010203),
            LegacyReceipt('C', 2, clash_value, origin_width=64, origin_value=clash_value),
        ]
    )
    with pytest.raises(KeyClashError) as exc:
        archive.countersign('C', PLAIN)
    assert exc.value.new_value == clash_value
    assert {exc.value.left.key, exc.value.right.key} == {('C', 1), ('C', 2)}


def test_accept_mixed_rules_and_missing_coverage():
    archive = LegacyArchive(
        [
            LegacyReceipt('P', 1, convert(PLAIN, 48, MAC), origin_width=48, origin_value=MAC),
            LegacyReceipt('Q', 1, convert(MODIFIED, 48, MAC), origin_width=48, origin_value=MAC),
        ]
    )
    report = archive.accept(
        [
            archive.countersign('P', PLAIN),
            archive.countersign('Q', MODIFIED),
        ]
    )
    assert report.shared_rule is None
    assert report.key_count == 2
    # An incomplete work order leaves a confirmed ticket unsigned.
    with pytest.raises(EuiLegacyError):
        archive.accept([archive.countersign('P', PLAIN)])


def test_accept_rejects_double_signing_and_cross_shift_clash():
    clash_value = convert(PLAIN, 48, 0xAABBCC010203)
    archive = LegacyArchive(
        [
            LegacyReceipt('X', 1, clash_value, origin_width=48, origin_value=0xAABBCC010203),
            LegacyReceipt('Y', 1, clash_value, origin_width=64, origin_value=clash_value),
        ]
    )
    with pytest.raises(KeyClashError):
        archive.accept(
            [
                archive.countersign('X', PLAIN),
                archive.countersign('Y', PLAIN),
            ]
        )
    duplicate = LegacyArchive([LegacyReceipt('X', 1, LEGACY, origin_width=48, origin_value=MAC)])
    counter = duplicate.countersign('X', PLAIN)
    with pytest.raises(EuiLegacyError):
        duplicate.accept([counter, counter])


def test_explicit_work_order_ticket_selection():
    archive = LegacyArchive(
        [
            LegacyReceipt('W', 1, LEGACY, origin_width=48, origin_value=MAC),
            LegacyReceipt('W', 2, 9, origin_width=64, origin_value=9),
        ]
    )
    counter = archive.countersign('W', PLAIN, receipt_keys=[('W', 2)])
    assert counter.signed_count == 1
    assert counter.pending_keys(archive) == []


# -- compact internals -------------------------------------------------------


def test_radix_sort_unsigned_and_signed():
    random.seed(11)
    for typecode, low, high in (('Q', 0, 2**64 - 1), ('q', -(10**12), 10**12)):
        data = [random.randint(low, high) for _ in range(3000)]
        column = array(typecode, data)
        order = _radix_sort_ids(column)
        assert [column[i] for i in order] == sorted(data)
    assert list(_radix_sort_ids(array('Q'))) == []


def test_compact_key_map_dedupes_without_boxed_storage():
    random.seed(3)
    mapping = _CompactKeyMap(50_000)
    seen = {}
    for i in range(50_000):
        key = random.randint(0, 2**64 - 1)
        owner = mapping.insert(key, i)
        if key in seen:
            assert owner == seen[key]
        else:
            assert owner is None
            seen[key] = i
    assert mapping.distinct == len(seen)


def test_archive_resident_footprint_is_compact():
    # 100k rows must stay far below the 96 MiB standing budget and scale
    # linearly, so a million-row archive lands around a few dozen MiB.
    builder = LegacyArchiveBuilder()
    rows = 100_000
    for i in range(rows):
        width = 48
        value = i & (2**48 - 1)
        builder.add(
            LegacyReceipt(
                'S%d' % (i % 10), i, convert(PLAIN, width, value), 'R%d' % (i % 25), width, value
            )
        )
    archive = builder.build()
    archive._output_column(PLAIN)
    footprint = archive.resident_bytes()
    assert footprint < 12 * 2**20
    # Extrapolated per-row footprint is well under the 96-byte budget.
    assert footprint / rows < 96
