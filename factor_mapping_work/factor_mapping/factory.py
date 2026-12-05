"""Write frozen RDS factor fixtures while preserving ordered/NA semantics.

The stock :func:`rdata.write_rds` categorical constructor always emits a
plain ``factor`` class and loses pandas NA codes. The constructor below
writes the R class as ``c("ordered", "factor")`` for ordered categoricals
and stores NA positions with the R integer NA sentinel, so reading the
frozen file through ordinary :func:`rdata.read_rds` restores the ordered
attribute and every original NA.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import rdata
from rdata.conversion.to_r import (
    DEFAULT_CLASS_MAP,
    build_r_object,
)
from rdata.missing import R_INT_NA
from rdata.parser import RObjectType


def _categorical_constructor(
    data: pd.Categorical,
    converter: Any,  # Converter protocol from rdata.conversion.to_r
) -> Any:
    raw_codes = np.asarray(data.codes, dtype=np.int32)
    na_mask = raw_codes == -1
    r_codes = np.ma.array(
        raw_codes + 1,
        mask=na_mask,
        fill_value=R_INT_NA,
    )
    class_vector = (
        np.array(["ordered", "factor"], dtype="U")
        if data.ordered
        else np.array(["factor"], dtype="U")
    )
    r_attributes = converter.convert_to_r_attributes({
        "levels": np.array(list(data.categories), dtype="U"),
        "class": class_vector,
    })
    return build_r_object(
        RObjectType.INT,
        value=r_codes,
        is_object=True,
        attributes=r_attributes,
    )


FACTOR_CLASS_MAP = {
    **DEFAULT_CLASS_MAP,
    pd.Categorical: _categorical_constructor,
}


def write_factor_rds(
    path: str | Path,
    values: list[str | None],
    levels: list[str],
    *,
    ordered: bool,
) -> None:
    """Write one factor to an RDS file, preserving ordered flag and NAs."""
    categorical = pd.Categorical(values, categories=levels, ordered=ordered)
    rdata.write_rds(
        str(path),
        categorical,
        constructor_dict=FACTOR_CLASS_MAP,
    )
