"""Reconciliation engine.

Builds the exact constraint system for one version of a batch, scopes it
to the connected component(s) actually involved in each request, and
returns independently reachable lower/upper endpoints.  Each endpoint
carries a complete witness: the shared correction of every calibration
ticket, the individual deviation of every reading, and the resulting
actual volume -- a reading-by-reading provenance that simultaneously
satisfies every applicable ticket.
"""

from dataclasses import dataclass
from fractions import Fraction

from .lp import ExactLP, INFEASIBLE, OPTIMAL
from .model import Bound, Endpoint, Status
from .units import _unit_factor, unit_name


@dataclass(frozen=True)
class ReadingWitness:
    """Provenance of one reading inside an endpoint witness."""

    number: int
    meter: str
    unit: str
    indicated: Fraction
    corrections: dict
    deviation: Fraction
    actual: Fraction

    def as_quantities(self):
        return {
            "indicated": _to_quantity(self.indicated, self.unit),
            "deviation": _to_quantity(self.deviation, self.unit),
            "actual": _to_quantity(self.actual, self.unit),
            "corrections": {
                ticket: _to_quantity(value, self.unit)
                for ticket, value in self.corrections.items()
            },
        }


@dataclass(frozen=True)
class Witness:
    """A full feasible assignment proving one reachable endpoint."""

    unit: str
    value: Fraction
    readings: dict
    corrections: dict
    satisfied_tickets: tuple

    def verify(self, engine, snapshot):
        """Re-check every ticket against this assignment."""
        return engine.verify_witness(self, snapshot)


@dataclass(frozen=True)
class Result:
    """One requested output with its exact endpoints and status."""

    kind: str
    reference: object
    unit: str
    status: Status
    detail: str = ""
    lower: Fraction = None
    upper: Fraction = None
    lower_witness: Witness = None
    upper_witness: Witness = None
    conflicts: tuple = ()
    component: object = None

    @property
    def endpoint(self):
        if self.lower is None:
            return None
        return Endpoint(
            Bound(self.lower, self.unit, self.lower_witness, self.component),
            Bound(self.upper, self.unit, self.upper_witness, self.component),
        )

    @property
    def confirmed_zero(self):
        return self.lower is not None and self.lower == 0 and self.upper == 0

    @property
    def width(self):
        """Exact width of the reachable interval in :attr:`unit`."""
        if self.lower is None:
            return None
        return self.upper - self.lower

    def as_quantities(self):
        if self.lower is None:
            return None
        return _to_quantity(self.lower, self.unit), _to_quantity(self.upper, self.unit)


class ReconciliationEngine:
    def __init__(self, store):
        self.store = store
        self._issuances = {}
        self._next_issuance = 1

    # -- component construction ----------------------------------------

    def _components(self, snapshot):
        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            root_a, root_b = find(a), find(b)
            if root_a != root_b:
                parent[root_b] = root_a

        usable = {
            number: reading
            for number, reading in snapshot.readings.items()
            if reading.usable
        }
        for number in usable:
            find(number)
        for ticket in list(snapshot.calibrations.values()) + list(snapshot.totals.values()):
            if ticket.status != Status.ACTIVE:
                continue
            members = [r for r in ticket.readings if r in usable]
            for other in members[1:]:
                union(members[0], other)

        grouped = {}
        for number in usable:
            grouped.setdefault(find(number), []).append(number)
        return {frozenset(members): sorted(members) for members in grouped.values()}, usable

    def _scope(self, snapshot, reading_numbers):
        """Return the readings of the component(s) touching the request."""
        components, usable = self._components(snapshot)
        touched = set()
        for members in components:
            if any(number in members for number in reading_numbers):
                touched.update(members)
        return sorted(touched), usable, frozenset(
            members for members in components if members & set(reading_numbers)
        )

    # -- constraint system ---------------------------------------------

    def _build(self, snapshot, reading_numbers):
        readings, usable, roots = self._scope(snapshot, reading_numbers)
        reading_set = set(readings)
        cal_tickets = [
            ticket for ticket in snapshot.calibrations.values()
            if ticket.status == Status.ACTIVE
            and any(r in reading_set for r in ticket.readings)
        ]
        total_tickets = [
            ticket for ticket in snapshot.totals.values()
            if ticket.status == Status.ACTIVE
            and all(r in reading_set for r in ticket.readings)
        ]

        cal_index = {ticket.ticket_id: j for j, ticket in enumerate(cal_tickets)}
        deviation_offset = len(cal_tickets)
        reading_index = {number: deviation_offset + j for j, number in enumerate(readings)}
        num_vars = deviation_offset + len(readings)

        lp = ExactLP(num_vars, [Fraction(0)] * num_vars)
        for ticket in cal_tickets:
            column = cal_index[ticket.ticket_id]
            row_lower = [Fraction(0)] * num_vars
            row_upper = [Fraction(0)] * num_vars
            row_lower[column] = Fraction(-1)
            row_upper[column] = Fraction(1)
            lp.add_constraint(row_lower, -ticket.lower,
                              ("cal", ticket.ticket_id, "lower"))
            lp.add_constraint(row_upper, ticket.upper,
                              ("cal", ticket.ticket_id, "upper"))

        indicated_sum = {number: usable[number].indicated.base for number in readings}
        for number in readings:
            reading = usable[number]
            column = reading_index[number]
            row_lower = [Fraction(0)] * num_vars
            row_upper = [Fraction(0)] * num_vars
            row_lower[column] = Fraction(-1)
            row_upper[column] = Fraction(1)
            lp.add_constraint(row_lower, -reading.deviation_lower,
                              ("dev", number, "lower"))
            lp.add_constraint(row_upper, reading.deviation_upper,
                              ("dev", number, "upper"))
        for ticket in total_tickets:
            row = [Fraction(0)] * num_vars
            for number in ticket.readings:
                for cal in cal_tickets:
                    if cal.covers(number):
                        row[cal_index[cal.ticket_id]] += 1
                row[reading_index[number]] += 1
            constant = sum(indicated_sum[r] for r in ticket.readings)
            lp.add_constraint(
                list(row), ticket.upper - constant,
                ("total", ticket.ticket_id, "upper"),
            )
            lp.add_constraint(
                [-coeff for coeff in row], constant - ticket.lower,
                ("total", ticket.ticket_id, "lower"),
            )

        return _ConstraintSystem(
            lp, cal_tickets, total_tickets, readings, reading_index,
            cal_index, indicated_sum, usable, roots,
        )

    # -- public requests -----------------------------------------------

    def total(self, ticket_id, version=None):
        """Exact lower/upper actual total for one total ticket."""
        snapshot = self.store.at(version)
        if ticket_id not in snapshot.totals:
            raise KeyError(f"unknown total ticket: {ticket_id!r}")
        return self._result_for_total(snapshot, snapshot.totals[ticket_id])

    def totals(self, version=None, ticket_ids=None):
        """All (or selected) total-ticket outputs at one version."""
        snapshot = self.store.at(version)
        if ticket_ids is None:
            ticket_ids = sorted(snapshot.totals)
        return [
            self._result_for_total(snapshot, snapshot.totals[ticket_id])
            for ticket_id in ticket_ids
        ]

    def difference(self, first, second, unit=None, version=None):
        """Exact lower/upper of ``actual(first) - actual(second)``.

        Each route is one of:

        * a single reading number (``int``);
        * a sequence of reading numbers (their summed actual volume);
        * a total-ticket id (``str``), standing for its reading set.

        Readings shared by both routes cancel exactly, including the
        self-difference, which is a confirmed zero.
        """
        snapshot = self.store.at(version)
        try:
            first_numbers, first_unit = self._resolve_route(snapshot, first)
            second_numbers, second_unit = self._resolve_route(snapshot, second)
        except _RouteError as exc:
            return Result(
                "difference", (self._route_key(first), self._route_key(second)),
                "", Status.UNKNOWN_UNIT, str(exc),
            )
        reference = (tuple(first_numbers), tuple(second_numbers))
        for number in first_numbers + second_numbers:
            reading = snapshot.readings.get(number)
            if reading is None or not reading.usable:
                return self._bad_reading("difference", reference, number, snapshot)
        if unit is None:
            unit = first_unit
        target_factor, target_name = _unit_factor(unit)
        system = self._build(snapshot, first_numbers + second_numbers)
        coefficients = self._route_coefficients(
            system, first_numbers, second_numbers)
        return self._solve_output(
            system, snapshot, "difference", reference, target_name,
            target_factor, coefficients,
        )

    @staticmethod
    def _route_key(route):
        if isinstance(route, str):
            return ("total", route)
        if isinstance(route, int):
            return route
        return tuple(route)

    @staticmethod
    def _resolve_route(snapshot, route):
        if isinstance(route, str):
            if route not in snapshot.totals:
                raise _RouteError(f"unknown total ticket: {route!r}")
            ticket = snapshot.totals[route]
            return list(ticket.readings), ticket.unit
        if isinstance(route, int):
            if route not in snapshot.readings:
                raise _RouteError(f"unknown reading number: {route}")
            return [route], snapshot.readings[route].unit
        numbers = [int(number) for number in route]
        for number in numbers:
            if number not in snapshot.readings:
                raise _RouteError(f"unknown reading number: {number}")
        return numbers, snapshot.readings[numbers[0]].unit

    def _result_for_total(self, snapshot, ticket):
        for number in ticket.readings:
            reading = snapshot.readings.get(number)
            if reading is None or not reading.usable:
                return self._bad_reading("total", ticket.ticket_id, number, snapshot)
        target_factor, target_name = _unit_factor(ticket.unit)
        system = self._build(snapshot, ticket.readings)
        coefficients = self._total_coefficients(system, ticket)
        return self._solve_output(
            system, snapshot, "total", ticket.ticket_id, target_name,
            target_factor, coefficients,
        )

    def _bad_reading(self, kind, reference, number, snapshot):
        reading = snapshot.readings.get(number)
        if reading is None:
            return Result(kind, reference, "", Status.UNKNOWN_UNIT,
                          f"unknown reading number: {number}")
        return Result(kind, reference, reading.unit, reading.status, reading.detail)

    @staticmethod
    def _total_coefficients(system, ticket):
        coefficients = [Fraction(0)] * system.lp.num_vars
        for number in ticket.readings:
            for cal in system.cal_tickets:
                if cal.covers(number):
                    coefficients[system.cal_index[cal.ticket_id]] += 1
            coefficients[system.reading_index[number]] += 1
        return coefficients

    @staticmethod
    def _route_coefficients(system, first_numbers, second_numbers):
        coefficients = [Fraction(0)] * system.lp.num_vars
        signs = {}
        for number in first_numbers:
            signs[number] = signs.get(number, 0) + 1
        for number in second_numbers:
            signs[number] = signs.get(number, 0) - 1
        for number, sign in signs.items():
            if sign == 0 or number not in system.reading_index:
                continue
            for cal in system.cal_tickets:
                if cal.covers(number):
                    coefficients[system.cal_index[cal.ticket_id]] += sign
            coefficients[system.reading_index[number]] += sign
        return coefficients

    # -- solving and witnesses -----------------------------------------

    def _solve_output(self, system, snapshot, kind, reference, unit,
                      unit_factor, coefficients):
        unit = unit_name(unit)
        feasibility, conflicts = self._feasibility(system)
        if feasibility == INFEASIBLE:
            return Result(
                kind, reference, unit, Status.INFEASIBLE,
                "constraints have no common feasible assignment",
                conflicts=tuple(conflicts), component=system.roots,
            )

        constant = self._constant(system, coefficients)
        lower_base, lower_solution = self._extreme(system, coefficients, True)
        upper_base, upper_solution = self._extreme(system, coefficients, False)
        lower = (lower_base + constant) / unit_factor
        upper = (upper_base + constant) / unit_factor

        status = Status.CONFIRMED_ZERO if lower == upper == 0 else Status.ACTIVE
        return Result(
            kind, reference, unit, status,
            lower=lower, upper=upper,
            lower_witness=self._witness(
                system, snapshot, lower_solution, unit, unit_factor, lower),
            upper_witness=self._witness(
                system, snapshot, upper_solution, unit, unit_factor, upper),
            component=system.roots,
        )

    @staticmethod
    def _constant(system, coefficients):
        total = Fraction(0)
        for number, column in system.reading_index.items():
            total += coefficients[column] * system.indicated_sum[number]
        return total

    def _feasibility(self, system):
        probe = ExactLP(system.lp.num_vars, [Fraction(0)] * system.lp.num_vars)
        for row, rhs, tag in zip(system.lp.rows, system.lp.rhs, system.lp.tags):
            probe.add_constraint(row, rhs, tag)
        status, _, info = probe.solve()
        if status == INFEASIBLE:
            conflicts = sorted({
                tag[1] for tag in info if tag[0] in ("cal", "total")
            })
            return INFEASIBLE, conflicts
        return OPTIMAL, None

    def _extreme(self, system, coefficients, minimize):
        objective = list(coefficients) if minimize else [-c for c in coefficients]
        lp = ExactLP(system.lp.num_vars, objective)
        for row, rhs, tag in zip(system.lp.rows, system.lp.rhs, system.lp.tags):
            lp.add_constraint(row, rhs, tag)
        status, solution, _ = lp.solve()
        if status != OPTIMAL:
            raise RuntimeError(f"unexpected solver status: {status}")
        value = sum(c * v for c, v in zip(objective, solution))
        if not minimize:
            value = -value
        return value, solution

    def _witness(self, system, snapshot, solution, unit, unit_factor, value):
        corrections = {
            ticket.ticket_id: solution[system.cal_index[ticket.ticket_id]]
            for ticket in system.cal_tickets
        }
        deviations = {
            number: solution[column]
            for number, column in system.reading_index.items()
        }
        reading_witnesses = {}
        for number in system.readings:
            reading = system.usable[number]
            factor = _unit_factor(reading.unit)[0]
            name = unit_name(reading.unit)
            applied = {
                ticket.ticket_id: corrections[ticket.ticket_id] / factor
                for ticket in system.cal_tickets
                if ticket.covers(number)
            }
            actual_base = (
                reading.indicated.base
                + sum(corrections[t.ticket_id] for t in system.cal_tickets if t.covers(number))
                + deviations[number]
            )
            reading_witnesses[number] = ReadingWitness(
                number, reading.meter, name,
                reading.indicated.magnitude, applied,
                deviations[number] / factor, actual_base / factor,
            )
        satisfied = tuple(
            [t.ticket_id for t in system.cal_tickets]
            + [t.ticket_id for t in system.total_tickets]
        )
        return Witness(unit, value, reading_witnesses, corrections, satisfied)

    def verify_witness(self, witness, snapshot):
        """Independently re-validate a witness against snapshot tickets."""
        for ticket_id, correction in witness.corrections.items():
            ticket = snapshot.calibrations[ticket_id]
            if not ticket.lower <= correction <= ticket.upper:
                return False
        for number, item in witness.readings.items():
            reading = snapshot.readings[number]
            factor, _ = _unit_factor(reading.unit)
            rebuilt = reading.indicated.base + item.deviation * factor
            for value in item.corrections.values():
                rebuilt += value * factor
            if item.actual * factor != rebuilt:
                return False
        for ticket in snapshot.totals.values():
            if ticket.status != Status.ACTIVE:
                continue
            if not all(r in witness.readings for r in ticket.readings):
                continue
            total = sum(
                witness.readings[r].actual * _unit_factor(snapshot.readings[r].unit)[0]
                for r in ticket.readings
            )
            if not ticket.lower <= total <= ticket.upper:
                return False
        return True

    # -- conflict history ----------------------------------------------

    def issue(self, kind, *args, **kwargs):
        """Compute an output and record it as a versioned issuance.

        ``kind`` is ``'total'`` or ``'difference'``; the remaining
        arguments are forwarded to the matching request.  The request is
        pinned to the current batch version so it can be reopened later
        even after conflicting re-signings.
        """
        version = kwargs.pop("version", None) or self.store.current_version
        result = self._dispatch(kind, version, *args, **kwargs)
        issuance_id = self._next_issuance
        self._next_issuance += 1
        self._issuances[issuance_id] = Issuance(
            issuance_id, kind, args, kwargs, version, result,
        )
        return issuance_id, result

    def reopen(self, issuance_id):
        """Recompute a recorded issuance against its original version."""
        record = self._issuances[issuance_id]
        result = self._dispatch(
            record.kind, record.version, *record.args, **record.kwargs,
        )
        return record._replace(result=result)

    def issuance(self, issuance_id):
        """Return the recorded issuance without recomputing it."""
        return self._issuances[issuance_id]

    def _dispatch(self, kind, version, *args, **kwargs):
        if kind == "total":
            return self.total(*args, version=version, **kwargs)
        if kind == "difference":
            return self.difference(*args, version=version, **kwargs)
        raise ValueError(f"unknown issuance kind: {kind!r}")

    # -- conflict history ----------------------------------------------

    def conflicts(self, version=None):
        """Return infeasible components and the tickets contradicting."""
        snapshot = self.store.at(version)
        components, _ = self._components(snapshot)
        report = []
        for members in components.values():
            system = self._build(snapshot, members)
            status, conflict_ids = self._feasibility(system)
            if status == INFEASIBLE:
                report.append((tuple(members), tuple(conflict_ids)))
        return report

    def last_consistent_version(self):
        """Highest batch version with a feasible assignment everywhere."""
        last = None
        for version in self.store.versions():
            if not self.conflicts(version):
                last = version
        return last

    def scope_size(self, reading_numbers, version=None):
        """Number of variables/constraints a scoped query actually reads."""
        snapshot = self.store.at(version)
        system = self._build(snapshot, reading_numbers)
        return system.lp.num_vars, len(system.lp.rows)


class _RouteError(Exception):
    """Raised when a difference route cannot be resolved."""


@dataclass
class _ConstraintSystem:
    lp: object
    cal_tickets: list
    total_tickets: list
    readings: list
    reading_index: dict
    cal_index: dict
    indicated_sum: dict
    usable: dict
    roots: object


@dataclass(frozen=True)
class Issuance:
    """A recorded output pinned to the batch version it was issued at."""

    issuance_id: int
    kind: str
    args: tuple
    kwargs: dict
    version: int
    result: object

    def _replace(self, **changes):
        from dataclasses import replace
        return replace(self, **changes)


def _to_quantity(value, unit):
    from .. import Quantity
    return Quantity(float(value), unit)
