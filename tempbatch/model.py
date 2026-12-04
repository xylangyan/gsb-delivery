"""Batch model: formats, columns, vouchers and exact temperature maps.

All reference arithmetic is done in exact :class:`fractions.Fraction`.
Absolute columns reference degrees Celsius (Pint differences of absolute
temperatures natively become ``delta_degC``, so Celsius and kelvin
interval magnitudes coincide); delta columns reference ``delta_degC``.

The affine maps mirror ``pint/default_en.txt`` exactly:

* ``degC``:  C = x
* ``degF``:  C = (5/9) x - 160/9
* ``kelvin``: C = x - 273.15
* ``degR``:  C = (5/9) x - 273.15
* ``degRe``: C = (5/4) x

Delta scales drop the offsets.
"""

from dataclasses import dataclass, field
from fractions import Fraction

from .rounding import format_fixed, is_missing

# unit -> (scale, offset) mapping a displayed value to degrees Celsius
_ABSOLUTE_MAPS = {
    "degC": (Fraction(1), Fraction(0)),
    "degF": (Fraction(5, 9), Fraction(-160, 9)),
    "kelvin": (Fraction(1), Fraction(-5463, 20)),
    "degR": (Fraction(5, 9), Fraction(-5463, 20)),
    "degRe": (Fraction(5, 4), Fraction(0)),
}

# delta unit -> scale mapping a displayed value to delta_degC
_DELTA_MAPS = {
    "delta_degC": Fraction(1),
    "delta_degF": Fraction(5, 9),
    "delta_kelvin": Fraction(1),
    "delta_degR": Fraction(5, 9),
    "delta_degRe": Fraction(5, 4),
}


@dataclass(frozen=True)
class FormatSpec:
    """One fixed ASCII format: a Pint unit plus a fixed decimal place count."""

    fid: str
    unit: str
    places: int
    is_delta: bool
    scale: Fraction
    offset: Fraction

    @classmethod
    def absolute(cls, fid, unit, places):
        scale, offset = _ABSOLUTE_MAPS[unit]
        return cls(fid, unit, places, False, scale, offset)

    @classmethod
    def delta(cls, fid, unit, places):
        return cls(fid, unit, places, True, _DELTA_MAPS[unit], Fraction(0))

    def to_ref(self, displayed):
        """Convert a displayed numeric value to reference (delta_)degC."""
        return self.scale * displayed + self.offset

    def from_ref(self, ref):
        return (ref - self.offset) / self.scale

    def render_cell(self, true_ref):
        """Half-even round the true reference value into fixed ASCII."""
        if true_ref is None:
            return "NA"
        return format_fixed(self.from_ref(true_ref), self.places)

    def reread(self, text):
        """Parse an emitted token back into a reference Fraction."""
        if is_missing(text):
            return None
        return self.to_ref(Fraction(text))


@dataclass
class Column:
    cid: str
    is_delta: bool
    readings: dict  # row -> Fraction reference value, or None
    formats: list  # list[FormatSpec], candidate order is the work-order
    tol: Fraction  # per-cell tolerance in (delta_)degC

    def text_for(self, spec):
        return {row: spec.render_cell(value) for row, value in self.readings.items()}


@dataclass
class Voucher:
    """A cross-column difference voucher at one signed row.

    Requires ``minuend - subtrahend`` (both absolute columns, re-read from
    the two actual origins) to agree with the signed delta column value,
    within ``tol`` delta_degC, with the sign preserved.
    """

    vid: str
    row: str
    minuend: str
    subtrahend: str
    delta: str
    tol: Fraction


@dataclass
class Batch:
    columns: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)
    vouchers: list = field(default_factory=list)

    def add_column(self, cid, units_places, readings, tol, is_delta=False,
                   catalog=None):
        """Build a column from ``[(unit, places), ...]`` candidate formats.

        A shared ``catalog`` maps ``(unit, places, is_delta)`` to one
        :class:`FormatSpec` so the same definition is written only once and
        can be referenced by multiple columns.
        """
        specs = []
        for unit, places in units_places:
            key = (unit, places, is_delta)
            if catalog is not None:
                spec = catalog.get(key)
                if spec is None:
                    maker = FormatSpec.delta if is_delta else FormatSpec.absolute
                    fid = f"fmt{len(catalog) + 1}"
                    spec = maker(fid, unit, places)
                    catalog[key] = spec
            else:
                maker = FormatSpec.delta if is_delta else FormatSpec.absolute
                spec = maker(f"{cid}-{unit}-{places}", unit, places)
            specs.append(spec)
        self.columns[cid] = Column(cid, is_delta, dict(readings), specs, tol)
        for row in readings:
            if row not in self.rows:
                self.rows.append(row)
        return self

    def add_voucher(self, vid, row, minuend, subtrahend, delta, tol):
        self.vouchers.append(
            Voucher(vid, row, minuend, subtrahend, delta, Fraction(str(tol)))
        )
        return self
