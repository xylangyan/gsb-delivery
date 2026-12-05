"""
The concrete handover scenario.

Two periods, delimited by SEQNUM records.  Each period has a left and a
right cell; the signed ACTNUM header (LOGI, 2 cells) is fact, its payload
block is lost.  Each period stores the pressure of its single active cell:
70 in the first period, 90 in the second; those readings are not missing.

Mirror sheets:
  L — patches both ACTNUM payloads to [active, inactive],
  R — patches both ACTNUM payloads to [inactive, active],
  M — a different sheet replacing only the first period's PRESSURE block,
      with a candidate byte-identical to the block the L/R volumes use.

A receipt later verifies the right cell of the second period as 90, which
settles the first period to "only the right cell reads 70" without any
change to the original bytes.
"""

from __future__ import annotations

import numpy as np

import resfo

from .model import (
    BlockRef,
    CandidateBlock,
    MirrorSheet,
    Receipt,
    VolumeTemplate,
    lose_block,
    make_record,
)

LEFT, RIGHT = 0, 1
PERIOD_ONE, PERIOD_TWO = 0, 1

# Record indices inside the handover template.
REC_SEQNUM_1 = 0
REC_ACTNUM_1 = 1
REC_PRESSURE_1 = 2
REC_SEQNUM_2 = 3
REC_ACTNUM_2 = 4
REC_PRESSURE_2 = 5
REC_NOTICE = 6
REC_ZEROREAL = 7


def actnum_block(values) -> bytes:
    """A complete Fortran data block for an ACTNUM payload, via resfo."""
    return make_record("ACTNUM  ", np.array(values, dtype=bool)).blocks[0]


def handover_template() -> VolumeTemplate:
    records = (
        make_record("SEQNUM  ", np.array([1], dtype=np.int32)),
        lose_block(make_record("ACTNUM  ", np.array([True, False])), 0),
        make_record("PRESSURE", np.array([70.0], dtype=np.float32)),
        make_record("SEQNUM  ", np.array([2], dtype=np.int32)),
        lose_block(make_record("ACTNUM  ", np.array([True, False])), 0),
        make_record("PRESSURE", np.array([90.0], dtype=np.float32)),
        make_record("NOTICE  ", resfo.MESS),
        make_record("ZEROREAL", np.array([], dtype=np.float32)),
    )
    return VolumeTemplate(records)


def mirror_sheets(template: VolumeTemplate) -> tuple:
    left_first = actnum_block([True, False])
    right_first = actnum_block([False, True])
    sheet_l = MirrorSheet(
        "L",
        (
            CandidateBlock(BlockRef(REC_ACTNUM_1, 0), left_first),
            CandidateBlock(BlockRef(REC_ACTNUM_2, 0), left_first),
        ),
    )
    sheet_r = MirrorSheet(
        "R",
        (
            CandidateBlock(BlockRef(REC_ACTNUM_1, 0), right_first),
            CandidateBlock(BlockRef(REC_ACTNUM_2, 0), right_first),
        ),
    )
    factual_pressure_block = template.records[REC_PRESSURE_1].blocks[0]
    assert isinstance(factual_pressure_block, bytes)
    sheet_m = MirrorSheet(
        "M",
        (CandidateBlock(BlockRef(REC_PRESSURE_1, 0), factual_pressure_block),),
    )
    return sheet_l, sheet_r, sheet_m


def receipt_right_90() -> Receipt:
    """The handover agent's receipt: second period, right cell reads 90."""
    return Receipt(period=PERIOD_TWO, cell=RIGHT, field="value", value=90.0)


def extended_template() -> VolumeTemplate:
    """The handover volume plus one fully factual, independent third period."""
    records = list(handover_template().records)
    records += [
        make_record("SEQNUM  ", np.array([3], dtype=np.int32)),
        make_record("ACTNUM  ", np.array([True, False])),
        make_record("PRESSURE", np.array([55.0], dtype=np.float32)),
    ]
    return VolumeTemplate(tuple(records))


def block_span_template() -> tuple:
    """
    Counterexample scenario: LONGARR (1500 INTE) spans two physical data
    blocks (1000 + 500 elements).  The second block of the first period's
    array is lost; the second period holds a same-name array whose second
    block has the same size and correct markers, but no sheet declares
    coverage of the lost block, so it must never be grafted across.

    Returns the template and the original bytes of the lost block.
    """
    full = make_record("LONGARR ", np.arange(1500, dtype=np.int32))
    lost_block = full.blocks[1]
    records = (
        make_record("SEQNUM  ", np.array([1], dtype=np.int32)),
        lose_block(full, 1),
        make_record("SEQNUM  ", np.array([2], dtype=np.int32)),
        make_record("LONGARR ", np.arange(5000, 6500, dtype=np.int32)),
    )
    return VolumeTemplate(records), lost_block
