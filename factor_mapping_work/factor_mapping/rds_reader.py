"""Read frozen RDS factor columns into compressed column descriptions.

Reading is done with :mod:`rdata` only. The factory module writes factors
with an explicit ``c("ordered", "factor")`` class and R integer NA codes,
so reading back recovers the ordered attribute and preserves NAs.

The reader never plans against expanded rows: it reduces every column to a
:class:`~factor_mapping.model.ColumnSpec` containing only the level list,
the ordered flag, the set of levels that actually occur and the NA count.
Long factors whose codes repeat in long runs are summarised in linear time
without materialising per-row decisions.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import rdata

from .model import ColumnSpec


def read_factor_column(
    path: str | Path, *, name: str | None = None
) -> ColumnSpec:
    """Read one frozen RDS file holding a single factor.

    Args:
        path: RDS file written by the factory and then frozen.
        name: Column name; defaults to the file stem.

    Returns:
        Compressed description used by the solver.
    """
    categorical = rdata.read_rds(str(path))
    if not isinstance(categorical, pd.Categorical):
        msg = f"{path} does not contain a factor, got {type(categorical)!r}"
        raise TypeError(msg)

    levels = tuple(str(level) for level in categorical.categories)
    codes = np.asarray(categorical.codes, dtype=np.int64)
    na_count = int((codes == -1).sum())
    observed_codes = frozenset(
        int(code) for code in np.unique(codes) if code >= 0
    )
    observed = frozenset(levels[code] for code in observed_codes)

    return ColumnSpec(
        name=name if name is not None else Path(path).stem,
        ordered=bool(categorical.ordered),
        levels=levels,
        observed=observed,
        na_count=na_count,
        length=len(categorical),
    )


def read_columns(paths: dict[str, str | Path]) -> list[ColumnSpec]:
    """Read several named frozen RDS files into column descriptions."""
    return [
        read_factor_column(path, name=column_name)
        for column_name, path in paths.items()
    ]


def reconcile(path: str | Path) -> dict[str, object]:
    """Return a compact audit view of a frozen RDS factor.

    The audit contains exactly what the planner relies on: the old levels
    in stored order, the ordered attribute, occurrence counts and NAs. It is
    cheap to compute even on a very long factor.
    """
    categorical = rdata.read_rds(str(path))
    if not isinstance(categorical, pd.Categorical):
        msg = f"{path} does not contain a factor, got {type(categorical)!r}"
        raise TypeError(msg)

    value_counts = pd.Series(categorical).value_counts(dropna=False)
    return {
        "length": len(categorical),
        "ordered": bool(categorical.ordered),
        "levels": [str(level) for level in categorical.categories],
        "counts": {
            ("<NA>" if pd.isna(index) else str(index)): int(count)
            for index, count in value_counts.items()
        },
    }
