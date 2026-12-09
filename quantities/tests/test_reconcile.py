"""Tests for the versioned reconciliation engine."""

import random
from fractions import Fraction

from .. import Quantity, units as pq
from ..reconcile import (
    CalibrationTicket,
    Reading,
    ReconciliationEngine,
    Status,
    TotalTicket,
    VersionedStore,
)
from ..reconcile.lp import ExactLP, INFEASIBLE, OPTIMAL, UNBOUNDED
from ..reconcile.units import ExactVolume, UnknownUnitError, UnitError, volume_quantity
from .common import TestCase


def _reading(number, meter, value, unit, uncertainty=0, dev=0):
    return Reading.create(
        number, meter, Quantity(value, unit), Quantity(uncertainty, unit),
        deviation_lower=-dev, deviation_upper=dev,
    )


class TestExactUnits(TestCase):

    def test_exact_decimal_factors(self):
        liter = volume_quantity(1, "L")
        milliliter = volume_quantity(1, "mL")
        self.assertEqual(liter.base, Fraction(1, 1000))
        self.assertEqual(milliliter.base, Fraction(1, 1000000))
        self.assertEqual(liter.base, 1000 * milliliter.base)

    def test_gallon_keeps_defining_decimal(self):
        gallon = volume_quantity(1, "US_liquid_gallon")
        self.assertEqual(gallon.base, Fraction(3785411784, 10**12))
        cubic_inch = volume_quantity(1, "inch**3")
        self.assertEqual(gallon.base, 231 * cubic_inch.base)

    def test_mixed_unit_equality_is_exact(self):
        self.assertEqual(
            volume_quantity(1000, "mL").base,
            volume_quantity(1, "L").base,
        )

    def test_unknown_unit_status(self):
        reading = Reading.create(1, "M", 10, unit="frobnicate")
        self.assertEqual(reading.status, Status.UNKNOWN_UNIT)
        self.assertFalse(reading.usable)
        with self.assertRaises(UnknownUnitError):
            volume_quantity(1, "frobnicate")

    def test_incompatible_dimension_status(self):
        reading = Reading.create(2, "M", Quantity(10, pq.kg))
        self.assertEqual(reading.status, Status.INCOMPATIBLE_DIMENSION)
        self.assertFalse(reading.usable)
        with self.assertRaises(UnitError):
            volume_quantity(Quantity(10, pq.kg))

    def test_rescale_is_exact(self):
        volume = volume_quantity(1, "L")
        self.assertEqual(volume.rescale("mL").magnitude, Fraction(1000))
        self.assertIsInstance(volume, ExactVolume)

    def test_reversed_intervals_are_rejected(self):
        with self.assertRaises(ValueError):
            Reading.create(1, "M", 1, unit="L",
                           deviation_lower=2, deviation_upper=1)
        with self.assertRaises(ValueError):
            CalibrationTicket.create("C", ["M"], [1], 2, 1, "L")
        with self.assertRaises(ValueError):
            TotalTicket.create("T", [1], "L", 2, 1)
        with self.assertRaises(ValueError):
            TotalTicket.create("T", [], "L", 0, 1)


class TestExactLP(TestCase):

    def _solve(self, rows, rhs, objective):
        lp = ExactLP(len(objective), objective)
        for index, (row, value) in enumerate(zip(rows, rhs)):
            lp.add_constraint(row, value, tag=index)
        return lp.solve()

    def test_interval_bounds(self):
        status, solution, _ = self._solve([[-1], [1]], [0, 10], [1])
        self.assertEqual(status, OPTIMAL)
        self.assertEqual(solution[0], 0)
        status, solution, _ = self._solve([[-1], [1]], [0, 10], [-1])
        self.assertEqual(solution[0], 10)

    def test_infeasible_reports_tag(self):
        lp = ExactLP(1, [1])
        lp.add_constraint([1], 2, tag="low")
        lp.add_constraint([-1], -3, tag="high")
        status, _, info = lp.solve()
        self.assertEqual(status, INFEASIBLE)
        self.assertIn("high", info)

    def test_unbounded_free_variable(self):
        lp = ExactLP(1, [1])
        lp.add_constraint([1], 5)
        status, _, _ = lp.solve()
        self.assertEqual(status, UNBOUNDED)

    def test_known_vertex_optimum(self):
        rows = [[2, 1], [2, 3], [3, 1], [-1, 0], [0, -1]]
        rhs = [18, 42, 24, 0, 0]
        status, solution, _ = self._solve(rows, rhs, [-3, -2])
        self.assertEqual(status, OPTIMAL)
        objective = 3 * solution[0] + 2 * solution[1]
        self.assertEqual(objective, 33)

    def test_randomized_feasibility(self):
        rng = random.Random(2026)
        for _ in range(400):
            n = rng.randint(1, 4)
            m = rng.randint(1, 7)
            rows = [[rng.choice([-2, -1, 0, 1, 2]) for _ in range(n)] for _ in range(m)]
            rhs = [rng.choice([-3, -1, 0, 2, 5]) for _ in range(m)]
            objective = [rng.choice([-1, 0, 1]) for _ in range(n)]
            lp = ExactLP(n, objective)
            for row, value in zip(rows, rhs):
                lp.add_constraint(row, value)
            status, solution, _ = lp.solve()
            if status == OPTIMAL:
                for row, value in zip(rows, rhs):
                    self.assertLessEqual(
                        sum(a * x for a, x in zip(row, solution)), value
                    )


class _Batch(TestCase):

    def setUp(self):
        super().setUp()
        self.store = VersionedStore()
        self.engine = ReconciliationEngine(self.store)
        # Meters A and B share calibration ticket C1; meter C is independent.
        self.store.add_reading(_reading(1, "A", 100, "L", 0.5, dev=1))
        self.store.add_reading(_reading(2, "B", 50000, "mL", 200, dev=2000))
        self.store.add_reading(_reading(3, "C", 20, "L", 0.1, dev=0))
        self.store.add_calibration(
            CalibrationTicket.create("C1", ["A", "B"], [1, 2], -2, 2, "L"))
        self.store.add_calibration(
            CalibrationTicket.create("C2", ["C"], [3], -1, 1, "L"))
        self.store.add_total(TotalTicket.create("T1", [1, 2], "L", 146, 154))


class TestReconciliation(_Batch):

    def test_total_honors_ticket_range(self):
        result = self.engine.total("T1")
        self.assertEqual(result.status, Status.ACTIVE)
        self.assertEqual((result.lower, result.upper), (Fraction(146), Fraction(154)))

    def test_endpoints_are_independently_reachable(self):
        result = self.engine.total("T1")
        expected_base = {
            result.lower: volume_quantity(result.lower, "L").base,
            result.upper: volume_quantity(result.upper, "L").base,
        }
        for witness, expected in (
            (result.lower_witness, result.lower),
            (result.upper_witness, result.upper),
        ):
            self.assertEqual(witness.value, expected)
            self.assertTrue(self.engine.verify_witness(witness, self.store.at()))
            total = sum(
                volume_quantity(item.actual, item.unit).base
                for number, item in witness.readings.items()
                if number in (1, 2)
            )
            self.assertEqual(total, expected_base[expected])

    def test_shared_correction_cancels_in_difference(self):
        result = self.engine.difference(1, 2)
        # Indicated volumes are 100 L and 50 L; deviations are +-1 L and
        # +-2 L and the shared C1 correction cancels, giving 50 +- 3 L
        # before T1 binds.  T1 restricts the joint deviation further.
        self.assertEqual(result.status, Status.ACTIVE)
        self.assertGreaterEqual(result.lower, 47)
        self.assertLessEqual(result.upper, 53)
        lower = result.lower_witness
        upper = result.upper_witness
        self.assertEqual(lower.corrections["C1"], upper.corrections["C1"])
        self.assertTrue(self.engine.verify_witness(lower, self.store.at()))
        self.assertTrue(self.engine.verify_witness(upper, self.store.at()))

    def test_shared_calibration_is_narrower_than_independent_treatment(self):
        # A second store gives each meter its own +-2 L ticket, mimicking
        # the old ledger that ignored the shared calibration.
        independent = VersionedStore()
        other = ReconciliationEngine(independent)
        independent.add_reading(_reading(1, "A", 100, "L", dev=1))
        independent.add_reading(_reading(2, "B", 50, "L", dev=2))
        independent.add_calibration(
            CalibrationTicket.create("CA", ["A"], [1], -2, 2, "L"))
        independent.add_calibration(
            CalibrationTicket.create("CB", ["B"], [2], -2, 2, "L"))
        wide = other.difference(1, 2)
        shared = self.engine.difference(1, 2)
        # Independent +-2 corrections stack to +-4; the shared one cancels.
        self.assertEqual(wide.width, Fraction(14))
        self.assertLess(shared.width, wide.width)

    def test_independent_meters_keep_full_width(self):
        # diff = 80 + c1 + d1 - c2; c1 in +-2 L, d1 in +-1 L, c2 in +-1 L
        # all stack independently, giving 80 +- 4 L.
        result = self.engine.difference(1, 3)
        self.assertEqual(result.lower, Fraction(76))
        self.assertEqual(result.upper, Fraction(84))

    def test_self_difference_is_confirmed_zero(self):
        result = self.engine.difference(1, 1)
        self.assertTrue(result.confirmed_zero)
        self.assertEqual(result.lower, 0)
        self.assertEqual(result.upper, 0)
        self.assertEqual(result.status, Status.CONFIRMED_ZERO)

    def test_unit_conversion_is_exact(self):
        litres = self.engine.difference(1, 2)
        millilitres = self.engine.difference(1, 2, unit="mL")
        self.assertEqual(millilitres.lower, litres.lower * 1000)
        self.assertEqual(millilitres.upper, litres.upper * 1000)
        self.assertEqual(millilitres.unit, "mL")

    def test_uncertainties_are_preserved(self):
        reading = self.store.at().readings[1]
        self.assertEqual(reading.uncertainty.base, Fraction(5, 10000))

    def test_infeasible_ticket_reports_conflict(self):
        self.store.add_total(TotalTicket.create("T1", [1, 2], "L", 1000, 1001))
        result = self.engine.total("T1")
        self.assertEqual(result.status, Status.INFEASIBLE)
        self.assertEqual(result.conflicts, ("T1",))
        self.assertEqual(self.engine.conflicts(), [((1, 2), ("T1",))])


class TestVersioning(_Batch):

    def test_snapshots_are_immutable_and_reopenable(self):
        good_version = self.store.current_version
        good = self.engine.total("T1", version=good_version)
        self.store.add_total(TotalTicket.create("T1", [1, 2], "L", 1000, 1001))
        self.assertEqual(self.engine.total("T1").status, Status.INFEASIBLE)
        reopened = self.engine.total("T1", version=good_version)
        self.assertEqual(reopened.status, Status.ACTIVE)
        self.assertEqual((reopened.lower, reopened.upper),
                         (good.lower, good.upper))

    def test_ticket_history_keeps_each_version(self):
        self.store.add_total(TotalTicket.create("T1", [1, 2], "L", 140, 160))
        history = self.store.history("T1")
        self.assertEqual([ticket.version for ticket in history], [1, 2])
        self.assertEqual(history[0].lower, Fraction(146, 1000))

    def test_supersede_marks_ticket_without_losing_history(self):
        self.store.supersede_calibration("C2", "re-signed under C3")
        current = self.store.at().calibrations["C2"]
        self.assertEqual(current.status, Status.SUPERSEDED)
        self.assertTrue(self.store.history("C2"))

    def test_last_consistent_version(self):
        good = self.store.current_version
        self.store.add_total(TotalTicket.create("T1", [1, 2], "L", 1000, 1001))
        self.assertEqual(self.engine.last_consistent_version(), good)


class TestScoping(_Batch):

    def test_independent_growth_does_not_widen_read_scope(self):
        before = self.engine.scope_size([1])
        for index in range(10, 20):
            self.store.add_reading(_reading(index, "D", index, "L"))
            self.store.add_calibration(
                CalibrationTicket.create(f"C{index}", ["D"], [index], 0, 0, "L"))
        after = self.engine.scope_size([1])
        self.assertEqual(before, after)
        self.assertEqual(before, (3, 8))

    def test_connected_ticket_expands_scope_once(self):
        # A total ticket joining readings 1 and 3 merges their components.
        self.store.add_total(TotalTicket.create("T2", [1, 3], "L", 115, 125))
        variables, constraints = self.engine.scope_size([1])
        self.assertIn(self.store.at().readings[3].number,
                      self.engine._build(self.store.at(), [1]).readings)
        self.assertGreater(variables, 3)

    def test_re_sign_only_touches_affected_component(self):
        before = self.engine.scope_size([3])
        self.store.add_total(TotalTicket.create("T1", [1, 2], "L", 1000, 1001))
        # Meter 3's component stays feasible and identically scoped.
        self.assertEqual(self.engine.scope_size([3]), before)
        self.assertEqual(self.engine.difference(3, 3).status,
                         Status.CONFIRMED_ZERO)


class TestRoutesAndIssuance(_Batch):

    def test_group_route_matches_ticket_route(self):
        via_group = self.engine.difference([1, 2], [3])
        via_ticket = self.engine.difference("T1", [3])
        self.assertEqual(via_group.reference, via_ticket.reference)
        self.assertEqual(via_group.lower, via_ticket.lower)
        self.assertEqual(via_group.upper, via_ticket.upper)
        self.assertTrue(self.engine.verify_witness(
            via_group.lower_witness, self.store.at()))

    def test_overlapping_routes_cancel_shared_readings(self):
        result = self.engine.difference([1, 2], [2, 3])
        # Reading 2 appears on both sides and cancels, leaving 1 - 3.
        direct = self.engine.difference(1, 3)
        self.assertEqual(result.lower, direct.lower)
        self.assertEqual(result.upper, direct.upper)

    def test_group_self_difference_is_confirmed_zero(self):
        result = self.engine.difference([1, 2], [1, 2])
        self.assertTrue(result.confirmed_zero)

    def test_issuance_pins_version_and_reopens(self):
        issuance_id, issued = self.engine.issue("total", "T1")
        good_version = self.store.current_version
        self.store.add_total(TotalTicket.create("T1", [1, 2], "L", 1000, 1001))
        self.assertEqual(self.engine.total("T1").status, Status.INFEASIBLE)
        record = self.engine.issuance(issuance_id)
        self.assertEqual(record.version, good_version)
        reopened = self.engine.reopen(issuance_id).result
        self.assertEqual(reopened.status, Status.ACTIVE)
        self.assertEqual((reopened.lower, reopened.upper),
                         (issued.lower, issued.upper))

    def test_difference_issuance_reopens_identically(self):
        issuance_id, issued = self.engine.issue("difference", 1, 2, unit="mL")
        self.store.add_total(TotalTicket.create("T1", [1, 2], "L", 1000, 1001))
        reopened = self.engine.reopen(issuance_id).result
        self.assertEqual(reopened.lower, issued.lower)
        self.assertEqual(reopened.upper, issued.upper)
        self.assertEqual(reopened.unit, "mL")
