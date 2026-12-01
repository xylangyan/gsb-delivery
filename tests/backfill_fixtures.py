"""Shared ORC scenario builders for ``pyorc.backfill`` tests.

The scenario mirrors ``examples/backfill_patrol_example.py``: a new-generation
archive whose observation element carries both ``temp`` and ``qc``, plus a
legacy archive whose declaration only has ``temp``.
"""

from __future__ import annotations

from pathlib import Path

import pyorc

CURRENT_SCHEMA = (
    "struct<parent_id:int,station:string,status:string,body:string,"
    "observations:array<struct<temp:int,qc:string>>>"
)

LEGACY_SCHEMA = (
    "struct<parent_id:int,station:string,status:string,body:string,"
    "observations:array<struct<temp:int>>>"
)

CURRENT_ROWS: list[tuple] = [
    (1001, "ST-01", "open", "body-ST-01 " * 20, [(12, None), (8, "pass")]),
    (1002, "ST-02", "open", "body-ST-02 " * 20, [(12, "pass")]),
    (1003, "ST-03", "open", "body-ST-03 " * 20, []),
    (1004, "ST-04", "verified", "body-ST-04 " * 20, [(1, "fail")]),
    (1005, "ST-05", "open", "body-ST-05 " * 20, [(20, "fail"), (5, "pass")]),
]

LEGACY_ROWS: list[tuple] = [
    (2001, "OLD-01", "verified", "body-OLD-01 " * 20, [(12,), (7,)]),
    (2002, "OLD-02", "open", "body-OLD-02 " * 20, [(12,), (9,)]),
    (2003, "OLD-03", "verified", "body-OLD-03 " * 20, []),
]


def write_orc(
    path: Path,
    schema: str,
    rows: list[tuple],
    *,
    batch_size: int = 1024,
    stripe_size: int = 67108864,
    row_index_stride: int = 10000,
    compression: pyorc.CompressionKind = pyorc.CompressionKind.NONE,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as file_object:
        with pyorc.Writer(
            file_object,
            schema,
            batch_size=batch_size,
            stripe_size=stripe_size,
            row_index_stride=row_index_stride,
            compression=compression,
        ) as writer:
            writer.writerows(rows)
    return path


def write_patrol_scenario(base_dir: Path) -> dict[str, Path]:
    """Write the canonical two-generation scenario with >=2 stripes/file."""
    current = write_orc(
        base_dir / "patrol_current.orc",
        CURRENT_SCHEMA,
        CURRENT_ROWS,
        batch_size=4,
        stripe_size=2048,
        row_index_stride=4,
    )
    legacy = write_orc(
        base_dir / "patrol_legacy.orc",
        LEGACY_SCHEMA,
        LEGACY_ROWS,
        batch_size=2,
        stripe_size=1024,
        row_index_stride=2,
    )
    return {"current": current, "legacy": legacy}


def strict_query() -> pyorc.BackfillQuery:
    return pyorc.BackfillQuery(
        same_element=(pyorc.gt("temp", 10), pyorc.eq("qc", "pass")),
    )


def status_branch_query() -> pyorc.BackfillQuery:
    return pyorc.BackfillQuery(
        same_element=(pyorc.gt("temp", 10), pyorc.eq("qc", "pass")),
        top_level=(pyorc.eq("status", "verified"),),
        combine=pyorc.COMBINE_OR,
    )
