"""Canonical scenario fixtures for GSB1109-PERSONAL-59928.

The value matrix is the exact one from the task: ``Time64(9)`` ticks are
nanoseconds.  Tick ``1500`` is 1.5 microseconds, which neither Python
``datetime.time`` nor ``datetime.timedelta`` can represent exactly because both
stop at microsecond resolution.  ``2000`` is exactly two microseconds and is
lossless.  ``86400000000001`` is one full day plus one nanosecond and does not
fit a within-day clock object.
"""

from __future__ import annotations

from dataclasses import dataclass

SOURCE_VERSION = "GSB1109-PERSONAL-59928/time64(9)/v1"

BLOCK_MAIN = "blk-59928-1"
BLOCK_SECOND = "blk-59928-2"
BLOCK_LONG = "blk-59928-long"
BLOCK_SEG1 = "batch-seg-1"
BLOCK_SEG2 = "batch-seg-2"

BATCH_ID = "BATCH-GSB59928"

TICK_ZERO = 0
TICK_1500 = 1500
TICK_NEG_1500 = -1500
TICK_OVER_DAY = 86_400_000_000_001
TICK_2000 = 2000

MAIN_MATRIX: list[tuple[str, int | None]] = [
    ("zero", TICK_ZERO),
    ("true_null", None),
    ("t1500_lossy_sub_micro", TICK_1500),
    ("neg1500_signed_duration", TICK_NEG_1500),
    ("over_one_day_plus_one_ns", TICK_OVER_DAY),
    ("plain_2000_exact_micro", TICK_2000),
]

SECOND_BLOCK_MATRIX: list[tuple[str, int | None]] = list(MAIN_MATRIX)

LONG_EDGE_TICKS: list[int | None] = [
    TICK_ZERO,
    1,
    999,
    1000,
    TICK_1500,
    1999,
    TICK_2000,
    999_999_999,
    1_000_000_000,
    86_399_999_999_999,
    86_400_000_000_000,
    TICK_OVER_DAY,
    -1,
    -1000,
    TICK_NEG_1500,
    -86_400_000_000_000,
    3_599_999_999_999_999,
    -3_599_999_999_999_999,
    None,
    12_345_678_901,
]


@dataclass(frozen=True)
class SegmentSpec:
    seq: int
    block_id: str
    matrix: list[tuple[str, int | None]]


def batch_segments() -> list[SegmentSpec]:
    """Forward-only preview segments that reproduce the task's delivery beat.

    Segment one confirms only the two universally exact rows (0 and 2000).
    Segment two finally reads the special value 1500 together with the other
    fallback cases and the true null.
    """
    return [
        SegmentSpec(
            seq=1,
            block_id=BLOCK_SEG1,
            matrix=[
                ("zero", TICK_ZERO),
                ("plain_2000_exact_micro", TICK_2000),
            ],
        ),
        SegmentSpec(
            seq=2,
            block_id=BLOCK_SEG2,
            matrix=[
                ("t1500_lossy_sub_micro", TICK_1500),
                ("neg1500_signed_duration", TICK_NEG_1500),
                ("over_one_day_plus_one_ns", TICK_OVER_DAY),
                ("true_null", None),
            ],
        ),
    ]


def long_block_matrix(generated_rows: int = 20_000) -> list[tuple[str, int | None]]:
    """Build one long block matrix: the edge cells first, then deterministic rows.

    The generator is a fixed-seed LCG so every run produces the same actual
    ticks and Nullable bitmap.  The returned list is the single tick array plus
    null bitmap handed to both machines.
    """
    matrix: list[tuple[str, int | None]] = [(f"edge-{case_id}", tick) for case_id, tick in MAIN_MATRIX]
    state = 0x59928
    modulus = 1 << 64
    multiplier = 6_364_136_223_846_793_005
    increment = 1_442_695_040_888_963_407
    day_ticks = 86_400_000_000_000
    for index in range(generated_rows):
        state = (state * multiplier + increment) % modulus
        if index % 17 == 3:
            matrix.append((f"long-{index:05d}", None))
            continue
        if index % 3 == 0:
            tick = LONG_EDGE_TICKS[(state >> 33) % len(LONG_EDGE_TICKS)]
            if tick is None:
                tick = 0
        else:
            span = 5 * day_ticks
            raw = state % span - 2 * day_ticks
            sub_micro = (state >> 16) % 1000
            tick = raw - (raw % 1000) + sub_micro
        matrix.append((f"long-{index:05d}", int(tick)))
    return matrix
