"""Domain model for the reconciliation engine.

A :class:`Reading` is one registration of a flow meter.  Its indicated
volume is kept in the reading's own registration unit; every volume is
also converted exactly to a common base unit (SI cubic metres) so that
readings registered in different units can be compared and summed.

Two kinds of tickets constrain the readings:

* :class:`CalibrationTicket` -- one shared signed volume correction,
  constrained to an interval, common to all covered readings.
* :class:`TotalTicket` -- a signed total over a stable set of reading
  numbers, constrained to an interval, reported in an approved unit.

Standard uncertainties are carried alongside every volume and are never
treated as hard constraints; they are preserved for reporting only.
"""

from dataclasses import dataclass, field
from enum import Enum
from fractions import Fraction

from .. import Quantity
from .units import UnitError, UnknownUnitError, unit_name, volume_quantity


class Status(str, Enum):
    """Lifecycle status shared by readings, tickets and requests."""

    ACTIVE = "active"
    UNKNOWN_UNIT = "unknown_unit"
    INCOMPATIBLE_DIMENSION = "incompatible_dimension"
    CONFIRMED_ZERO = "confirmed_zero"
    INFEASIBLE = "infeasible"
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class Reading:
    """One meter registration.

    Parameters
    ----------
    number:
        Stable reading number used by total tickets and requests.
    meter:
        Identifier of the physical flow meter.
    indicated:
        Indicated volume, registered in the reading's own unit.
    uncertainty:
        Standard uncertainty of the indicated volume in the same unit,
        defaults to zero.
    unit:
        Registration unit; required when ``indicated`` is a bare number.
    deviation_lower, deviation_upper:
        Approved signed interval for the reading's individual volume
        deviation, expressed in cubic metres.  An ungranted reading has
        both bounds at zero.
    """

    number: int
    meter: str
    indicated: Quantity
    uncertainty: Quantity
    unit: str
    deviation_lower: Fraction = Fraction(0)
    deviation_upper: Fraction = Fraction(0)
    status: Status = Status.ACTIVE
    detail: str = ""

    @classmethod
    def create(cls, number, meter, indicated, uncertainty=0, unit=None,
               deviation_lower=None, deviation_upper=None):
        """Build a reading, parsing and dimension-checking its volumes.

        Unit problems never raise: they are recorded on the returned
        reading as :data:`Status.UNKNOWN_UNIT` or
        :data:`Status.INCOMPATIBLE_DIMENSION`.
        """
        try:
            indicated_q = volume_quantity(indicated, unit)
        except UnknownUnitError as exc:
            return cls(
                number, meter, _bare(indicated), _bare(uncertainty),
                unit or _unit_of(indicated),
                status=Status.UNKNOWN_UNIT, detail=str(exc),
            )
        except UnitError as exc:
            return cls(
                number, meter, _bare(indicated), _bare(uncertainty),
                unit or _unit_of(indicated),
                status=Status.INCOMPATIBLE_DIMENSION, detail=str(exc),
            )
        try:
            uncertainty_q = volume_quantity(uncertainty, indicated_q.units)
        except UnknownUnitError as exc:
            return cls(
                number, meter, float(indicated_q.magnitude),
                _bare(uncertainty), unit_name(indicated_q.units),
                status=Status.UNKNOWN_UNIT, detail=str(exc),
            )
        except UnitError as exc:
            return cls(
                number, meter, float(indicated_q.magnitude),
                _bare(uncertainty), unit_name(indicated_q.units),
                status=Status.INCOMPATIBLE_DIMENSION, detail=str(exc),
            )

        if deviation_lower is None or deviation_upper is None:
            dev_lower = dev_upper = Fraction(0)
        else:
            dev_lower = volume_quantity(deviation_lower, indicated_q.units).base
            dev_upper = volume_quantity(deviation_upper, indicated_q.units).base
            if dev_lower > dev_upper:
                raise ValueError(
                    "deviation_lower must not exceed deviation_upper"
                )
        return cls(
            number, meter, indicated_q, uncertainty_q,
            unit_name(indicated_q.units), dev_lower, dev_upper,
            Status.ACTIVE, "",
        )

    @property
    def usable(self):
        """Whether the reading carries a valid volume dimension."""
        return self.status == Status.ACTIVE


@dataclass(frozen=True)
class CalibrationTicket:
    """A calibration ticket.

    The same signed correction (in base volume units) applies to every
    reading listed in ``readings``; ``meters`` records the instruments the
    ticket actually covers.  ``lower`` / ``upper`` bound the correction.
    """

    ticket_id: str
    meters: tuple
    readings: tuple
    lower: Fraction
    upper: Fraction
    status: Status = Status.ACTIVE
    detail: str = ""
    version: int = 1

    @classmethod
    def create(cls, ticket_id, meters, readings, lower, upper, unit=None,
               status=Status.ACTIVE, detail="", version=1):
        lower_q = volume_quantity(lower, unit)
        upper_q = volume_quantity(upper, unit)
        if lower_q.base > upper_q.base:
            raise ValueError(f"ticket {ticket_id!r}: lower bound exceeds upper bound")
        return cls(
            ticket_id,
            tuple(meters),
            tuple(int(r) for r in readings),
            lower_q.base,
            upper_q.base,
            status,
            detail,
            version,
        )

    def covers(self, reading_number):
        return reading_number in self.readings


@dataclass(frozen=True)
class TotalTicket:
    """A total ticket covering a stable set of reading numbers.

    The signed actual total of ``readings``, expressed in ``unit``, must
    lie within ``lower`` / ``upper``.
    """

    ticket_id: str
    readings: tuple
    unit: str
    lower: Fraction
    upper: Fraction
    status: Status = Status.ACTIVE
    detail: str = ""
    version: int = 1

    @classmethod
    def create(cls, ticket_id, readings, unit, lower, upper,
               status=Status.ACTIVE, detail="", version=1):
        lower_q = volume_quantity(lower, unit)
        upper_q = volume_quantity(upper, unit)
        if lower_q.base > upper_q.base:
            raise ValueError(f"ticket {ticket_id!r}: lower bound exceeds upper bound")
        if not readings:
            raise ValueError(f"ticket {ticket_id!r}: needs at least one reading")
        return cls(
            ticket_id,
            tuple(int(r) for r in readings),
            unit_name(lower_q.units),
            lower_q.base,
            upper_q.base,
            status,
            detail,
            version,
        )


@dataclass(frozen=True)
class Bound:
    """One endpoint of a request result."""

    value: Fraction
    unit: str
    witness: dict = field(default_factory=dict)
    component: object = None
    tickets: tuple = ()

    def as_quantity(self):
        return Quantity(float(self.value), self.unit)


@dataclass(frozen=True)
class Endpoint:
    """A lower/upper pair for one requested output."""

    lower: Bound
    upper: Bound

    @property
    def width(self):
        return self.upper.value - self.lower.value


def _bare(value):
    if isinstance(value, Quantity):
        return float(value.magnitude)
    return float(value)


def _unit_of(value):
    if isinstance(value, Quantity):
        return value.dimensionality.string
    return None
