"""Worked scenarios requested for the temperature batch review.

The scenarios use exact :class:`fractions.Fraction` origins and the same
three absolute formats as the prompt (0-place degC, 2-place degC, 1-place
degF) plus real ``delta_degC`` formats for difference columns.
"""

from fractions import Fraction

from .model import Batch

CELL_TOL = Fraction(7, 100)       # 0.07 degC per cell
VOUCHER_TOL = Fraction(1, 1000)   # 0.001 delta_degC per voucher
ABS_FORMATS = [("degC", 0), ("degC", 2), ("degF", 1)]


def _abs_column(batch, catalog, cid, readings, formats=None):
    batch.add_column(
        cid,
        formats or ABS_FORMATS,
        readings,
        CELL_TOL,
        is_delta=False,
        catalog=catalog,
    )


def _delta_column(batch, catalog, cid, readings, formats):
    batch.add_column(
        cid,
        formats,
        readings,
        CELL_TOL,
        is_delta=True,
        catalog=catalog,
    )


def scenario_small_sample():
    """Stations A=0.04 C, B=0.06 C with the 0.02 delta_degC voucher."""
    catalog = {}
    batch = Batch()
    _abs_column(batch, catalog, "A", {"r1": Fraction(4, 100)})
    _abs_column(batch, catalog, "B", {"r1": Fraction(6, 100)})
    _delta_column(
        batch, catalog, "D",
        {"r1": Fraction(2, 100)},
        [("delta_degC", 0), ("delta_degC", 2)],
    )
    batch.add_voucher("v0", "r1", "B", "A", "D", VOUCHER_TOL)
    return batch, catalog


def scenario_third_station_infeasible():
    """Two vouchers, each locally passable, jointly incompatible.

    ``v1`` (B-A = 0.02) only closes when column A uses 2-place degC.
    ``v2`` (C-A = 0.05556...) only closes when column A uses 1-place degF.
    Because column A may carry exactly one format, the two old vouchers
    cannot hold simultaneously even though every per-cell origin and each
    voucher in isolation are feasible.
    """
    catalog = {}
    batch = Batch()
    _abs_column(batch, catalog, "A", {"r1": Fraction(4, 100)})
    _abs_column(batch, catalog, "B", {"r1": Fraction(6, 100)})
    _abs_column(batch, catalog, "C", {"r1": Fraction(9556, 100000)})
    _delta_column(
        batch, catalog, "D1",
        {"r1": Fraction(2, 100)},
        [("delta_degC", 0), ("delta_degC", 2)],
    )
    _delta_column(
        batch, catalog, "D2",
        {"r1": Fraction(5556, 100000)},
        [("delta_degC", 2), ("delta_degC", 3)],
    )
    batch.add_voucher("v1", "r1", "B", "A", "D1", VOUCHER_TOL)
    batch.add_voucher("v2", "r1", "C", "A", "D2", VOUCHER_TOL)
    return batch, catalog


def scenario_reordered_signed():
    """Voucher order swapped across two samples; negative delta kept signed.

    The newer voucher is listed first and points at the older sample row,
    while the older voucher is listed second on the newer row.  Row ids stay
    glued to their actual samples, and the A-B voucher carries a negative
    signed delta whose sign must survive the Pint re-read.
    """
    catalog = {}
    batch = Batch()
    _abs_column(batch, catalog, "A", {
        "r1": Fraction(4, 100),
        "r2": Fraction(31, 100),
    })
    _abs_column(batch, catalog, "B", {
        "r1": Fraction(6, 100),
        "r2": Fraction(29, 100),
    })
    _delta_column(
        batch, catalog, "D",
        {"r1": Fraction(2, 100), "r2": Fraction(-2, 100)},
        [("delta_degC", 0), ("delta_degC", 2)],
    )
    # Deliberately reversed work order: newer voucher on old sample first.
    # B-A at r2 is the negative signed difference -0.02 delta_degC.
    batch.add_voucher("v-new-on-r2", "r2", "B", "A", "D", VOUCHER_TOL)
    batch.add_voucher("v-old-on-r1", "r1", "B", "A", "D", VOUCHER_TOL)
    return batch, catalog


def scenario_missing_and_kelvin():
    """A missing origin emits NA and a kelvin absolute column joins a voucher."""
    catalog = {}
    batch = Batch()
    _abs_column(batch, catalog, "A", {
        "r1": Fraction(4, 100),
        "r2": Fraction(5, 100),
    })
    _abs_column(
        batch, catalog, "K",
        {"r1": Fraction(6, 100), "r2": None},
        [("kelvin", 2), ("degC", 2)],
    )
    _delta_column(
        batch, catalog, "D",
        {"r1": Fraction(2, 100), "r2": None},
        [("delta_degC", 2)],
    )
    batch.add_voucher("v1", "r1", "K", "A", "D", VOUCHER_TOL)
    batch.add_voucher("v2", "r2", "K", "A", "D", VOUCHER_TOL)
    return batch, catalog
