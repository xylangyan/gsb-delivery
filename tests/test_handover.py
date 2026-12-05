import io

import numpy as np
import pytest
import resfo

from handover import (
    BlockRef,
    CandidateBlock,
    CellInterval,
    CellState,
    MirrorSheet,
    Receipt,
    Warehouse,
    WitnessError,
    actnum_block,
    block_markers_ok,
    block_span_template,
    build_ledger,
    deliver_witnesses,
    extended_template,
    handover_template,
    mirror_sheets,
    receipt_right_90,
    recheck_volume,
    solve,
)

LEFT, RIGHT = 0, 1
PERIOD_ONE, PERIOD_TWO = 0, 1

EXPECTED_KEYWORDS = [
    "SEQNUM",
    "ACTNUM",
    "PRESSURE",
    "SEQNUM",
    "ACTNUM",
    "PRESSURE",
    "NOTICE",
    "ZEROREAL",
]


def test_initially_position_of_70_is_pending_and_two_witnesses_deliver(tmp_path):
    template = handover_template()
    result = solve(template, mirror_sheets(template))

    assert result.solvable
    # Before any receipt every cell of both periods is still pending.
    assert set(result.pending_cells()) == {
        (PERIOD_ONE, LEFT),
        (PERIOD_ONE, RIGHT),
        (PERIOD_TWO, LEFT),
        (PERIOD_TWO, RIGHT),
    }
    assert result.confirmed() == {}

    witnesses = deliver_witnesses(template, result, tmp_path)
    assert len(witnesses) == 2
    by_sheet = {tuple(sorted(w.sheets)): w for w in witnesses}
    assert by_sheet[("L",)].periods[PERIOD_ONE] == (
        CellState(True, 70.0),
        CellState(False, None),
    )
    assert by_sheet[("R",)].periods[PERIOD_ONE] == (
        CellState(False, None),
        CellState(True, 70.0),
    )
    # Both witnesses are whole volumes readable by standard resfo.
    for witness in witnesses:
        entries = resfo.read(witness.path)
        assert [kw.strip() for kw, _ in entries] == EXPECTED_KEYWORDS


def test_receipt_settles_period_one_without_changing_original_bytes():
    template = handover_template()
    sheets = mirror_sheets(template)
    fingerprint_before = template.factual_fingerprint()

    warehouse = Warehouse(template, sheets)
    result = warehouse.warehouse_receipt(receipt_right_90())

    assert result.solvable
    assert {tuple(sorted(c.sheets)) for c in result.legal} == {
        ("R",),
        ("M", "R"),
    }
    confirmed = result.confirmed()
    # First period: only the right cell reads 70.
    assert confirmed[(PERIOD_ONE, LEFT)] == CellState(False, None)
    assert confirmed[(PERIOD_ONE, RIGHT)] == CellState(True, 70.0)
    # Second period agrees with the receipt.
    assert confirmed[(PERIOD_TWO, LEFT)] == CellState(False, None)
    assert confirmed[(PERIOD_TWO, RIGHT)] == CellState(True, 90.0)
    assert result.pending_cells() == []
    # The original bytes were never touched.
    assert template.factual_fingerprint() == fingerprint_before


def test_shared_byte_identical_block_confirms_the_same_combination():
    template = handover_template()
    result = solve(template, mirror_sheets(template), [receipt_right_90()])

    comp_r = next(c for c in result.legal if c.sheets == frozenset({"R"}))
    comp_rm = next(c for c in result.legal if c.sheets == frozenset({"M", "R"}))
    # Sheet M only substitutes the first PRESSURE block with byte-identical
    # material, so the rendered volumes coincide.
    assert comp_rm.volume == comp_r.volume
    # Position and value are explained by two different sheets ...
    assert comp_rm.provenance[BlockRef(1, 0)] == "R"
    assert comp_rm.provenance[BlockRef(2, 0)] == "M"
    assert BlockRef(2, 0) not in comp_r.provenance  # factual bytes under R alone
    # ... yet both completions confirm the very same combination.
    assert comp_rm.periods == comp_r.periods
    assert comp_rm.periods[PERIOD_ONE][RIGHT] == CellState(True, 70.0)


def test_isolated_segment_is_not_an_acceptable_witness():
    template = handover_template()
    result = solve(template, mirror_sheets(template), [receipt_right_90()])
    completion = next(c for c in result.legal if c.sheets == frozenset({"R"}))

    # The segment that checks out (patched ACTNUM of period one) alone.
    segment_only = template.render_record(1, completion.assignment)
    with pytest.raises(WitnessError, match="isolated segments"):
        recheck_volume(segment_only, template, completion.assignment)
    # The whole volume containing that segment rechecks cleanly.
    assert recheck_volume(completion.volume, template, completion.assignment)


def test_same_size_block_from_other_period_is_never_grafted():
    template, lost_block = block_span_template()
    hole_ref = BlockRef(1, 1)
    donor = template.records[3].blocks[1]

    # The donor from the other period's same-name keyword is the same size
    # and its flanking markers match the naive criterion ...
    hole = template.holes()[hole_ref]
    assert isinstance(donor, bytes) and len(donor) == hole.size
    assert block_markers_ok(donor)

    # ... but no sheet declares coverage of the lost block, so it stays
    # uncovered instead of being filled from the other period.
    wild = MirrorSheet("WILD", (CandidateBlock(BlockRef(3, 1), donor),))
    result = solve(template, [wild])
    assert not result.solvable
    assert result.uncovered_holes == (hole_ref,)
    assert result.conflict is None  # uncovered is not a contradiction

    # A sheet with genuine same-segment coverage is accepted.
    fix = MirrorSheet("FIX", (CandidateBlock(hole_ref, lost_block),))
    repaired = solve(template, [fix])
    assert repaired.solvable
    entries = resfo.read(io.BytesIO(repaired.legal[0].volume))
    long_arrays = [arr for kw, arr in entries if kw.strip() == "LONGARR"]
    assert [a.tolist() for a in long_arrays] == [
        list(range(1500)),
        list(range(5000, 6500)),
    ]


def test_mess_and_zero_length_array_stay_distinguishable_in_the_ledger():
    template = handover_template()
    ledger = build_ledger(template, mirror_sheets(template))

    notice = next(e for e in ledger if e.keyword.strip() == "NOTICE")
    zero = next(e for e in ledger if e.keyword.strip() == "ZEROREAL")
    assert notice.type_str == b"MESS"
    assert zero.type_str == b"REAL"
    assert notice.length == zero.length == 0
    assert notice != zero

    # The distinction survives a standard resfo read of a completed volume.
    result = solve(template, mirror_sheets(template))
    volume = result.distinct_legal()[0].volume
    parsed = resfo.read(io.BytesIO(volume), resfo.Format.UNFORMATTED)
    notice_array = parsed[6][1]
    zero_array = parsed[7][1]
    assert isinstance(notice_array, resfo.MessType)
    assert isinstance(zero_array, np.ndarray)
    assert zero_array.size == 0
    assert zero_array.dtype == np.dtype(">f4")


def test_unsolvable_case_reports_conflicting_sheets_and_receipts():
    template = handover_template()
    receipts = [
        Receipt(PERIOD_TWO, RIGHT, "value", 90.0),
        Receipt(PERIOD_TWO, LEFT, "value", 90.0),
    ]
    result = solve(template, mirror_sheets(template), receipts)

    assert not result.solvable
    report = result.conflict
    assert report is not None
    assert {"L", "R"} <= set(report.sheets)
    assert set(report.receipts) == set(receipts)
    # Every sheet combination was excluded by one of the receipts.
    assert {v.receipt for v in report.violations} == set(receipts)


def test_pressure_readings_must_match_the_active_cell_count():
    template = handover_template()
    both_active = actnum_block([True, True])
    bogus = MirrorSheet(
        "B",
        (
            CandidateBlock(BlockRef(1, 0), both_active),
            CandidateBlock(BlockRef(4, 0), both_active),
        ),
    )
    result = solve(template, [bogus])
    assert not result.solvable
    assert any("pressure" in v.reason for v in result.violations)


def test_warehousing_rejudges_only_implicated_periods():
    template = extended_template()
    warehouse = Warehouse(template, mirror_sheets(template))

    independent_before = warehouse.verdicts[2]
    # Initially the first period is one pending interval.
    assert warehouse.verdicts[0].intervals == (CellInterval(0, 2, None),)

    warehouse.warehouse_receipt(receipt_right_90())

    # Sheets L/R (and M) tie periods one and two together: both re-judged.
    assert warehouse.last_recomputed == {0, 1}
    assert warehouse.verdicts[0].intervals == (
        CellInterval(0, 1, CellState(False, None)),
        CellInterval(1, 2, CellState(True, 70.0)),
    )
    # The independent period's intervals are retained untouched.
    assert warehouse.verdicts[2] is independent_before
    assert warehouse.verdicts[2].intervals == (
        CellInterval(0, 1, CellState(True, 55.0)),
        CellInterval(1, 2, CellState(False, None)),
    )
