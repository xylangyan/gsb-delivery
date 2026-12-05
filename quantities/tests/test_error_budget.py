import copy
import pickle

import numpy as np

from .. import units as pq
from ..error_budget import (
    ErrorBudget,
    ErrorSource,
    ErrorSourceRange,
    covariance,
)
from ..quantity import Quantity
from ..uncertainquantity import UncertainQuantity
from .common import TestCase


class TestErrorBudgetBasics(TestCase):

    def test_creation_and_normal_uncertainty(self):
        reading = ErrorBudget(1, 'm', sources=[('A', 0.1 * pq.m)])
        self.assertQuantityEqual(reading.value, 1 * pq.m)
        self.assertQuantityEqual(reading.uncertainty, 0.1 * pq.m)
        self.assertEqual(reading.contributions('A')[0].coefficient, 0.1 * pq.m)

    def test_creation_shapes(self):
        sources = [ErrorSource('A', 0.1 * pq.m)]
        reading = ErrorBudget([1, 2, 3], 'm', sources=sources)
        self.assertQuantityEqual(reading.value, [1, 2, 3] * pq.m)
        self.assertQuantityEqual(reading.uncertainty, [0.1, 0.1, 0.1] * pq.m)

    def test_uncertainty_argument_is_one_independent_source(self):
        reading = ErrorBudget(2, 'm', uncertainty=0.2 * pq.m)
        self.assertQuantityEqual(reading.uncertainty, 0.2 * pq.m)
        self.assertEqual(len(reading.sources), 1)

    def test_exact_constants_and_unit_display(self):
        reading = ErrorBudget(2, 'm', sources=[('A', 0.1 * pq.m)])
        self.assertQuantityEqual((-reading).uncertainty, 0.1 * pq.m)
        self.assertQuantityEqual((reading * 3).uncertainty, 0.3 * pq.m)
        self.assertQuantityEqual((3 * reading).uncertainty, 0.3 * pq.m)
        self.assertQuantityEqual((reading / 2).uncertainty, 0.05 * pq.m)
        self.assertQuantityEqual((reading * 3).value, 6 * pq.m)
        self.assertQuantityEqual((reading / pq.s).uncertainty, 0.1 * pq.m / pq.s)

    def test_exact_addition(self):
        reading = ErrorBudget(1, 'm', sources=[('A', 0.1 * pq.m)])
        result = reading + 1 * pq.m
        self.assertQuantityEqual(result.value, 2 * pq.m)
        self.assertQuantityEqual(result.uncertainty, 0.1 * pq.m)
        result = 1 * pq.m + reading
        self.assertQuantityEqual(result.uncertainty, 0.1 * pq.m)
        result = 1 * pq.m - reading
        self.assertQuantityEqual(result.value, 0 * pq.m)
        self.assertQuantityEqual(result.uncertainty, 0.1 * pq.m)

    def test_reject_nonlinear_operations(self):
        a = ErrorBudget(1, 'm', sources=[('A', 0.1 * pq.m)])
        b = ErrorBudget(2, 'm', sources=[('B', 0.2 * pq.m)])
        with self.assertRaises(TypeError):
            a * b
        with self.assertRaises(TypeError):
            a / b

    def test_plain_uncertainquantity_interoperates(self):
        source = UncertainQuantity(2, 'm', 0.1)
        reading = ErrorBudget(source)
        self.assertQuantityEqual(reading.uncertainty, 0.1 * pq.m)
        result = reading + source
        self.assertQuantityEqual(result.uncertainty, (0.1 ** 2 + 0.1 ** 2) ** 0.5 * pq.m)

    def test_existing_uncertainquantity_unchanged(self):
        a = UncertainQuantity(1, 'm', 0.1)
        b = UncertainQuantity(10, 'cm', 0.02)
        result = a + b
        self.assertIsInstance(result, UncertainQuantity)
        self.assertQuantityEqual(result, 1.1 * pq.m)


class TestErrorBudgetExample(TestCase):

    def setUp(self):
        super().setUp()
        self.A = ErrorBudget(1, 'm', sources=[('A', 0.1 * pq.m)])
        self.B = ErrorBudget(10, 'cm', sources=[('B', 2 * pq.cm)])
        self.L = (self.A + self.B).rescale('cm')
        self.R = (self.A - self.B).rescale('cm')
        self.total = self.L - self.R

    def test_per_branch_matches_independent_propagation(self):
        self.assertQuantityEqual(self.L.value, 110 * pq.cm)
        self.assertQuantityEqual(self.R.value, 90 * pq.cm)
        self.assertQuantityEqual(self.L.uncertainty, (10 ** 2 + 2 ** 2) ** 0.5 * pq.cm)
        self.assertQuantityEqual(self.R.uncertainty, (10 ** 2 + 2 ** 2) ** 0.5 * pq.cm)

    def test_merged_result_cancels_shared_source(self):
        self.assertQuantityEqual(self.total.value, 20 * pq.cm)
        self.assertQuantityEqual(self.total.uncertainty, 4 * pq.cm)
        self.assertQuantityEqual(self.total.contribution('A'), 0 * pq.cm)
        self.assertQuantityEqual(self.total.contribution('B'), 4 * pq.cm)

    def test_canceled_contributions_keep_paths(self):
        paths = self.total.contributions('A')
        self.assertEqual(len(paths), 2)
        self.assertQuantityEqual(paths[0].coefficient, 10 * pq.cm)
        self.assertQuantityEqual(paths[1].coefficient, -10 * pq.cm)
        self.assertEqual(self.total.canceled_sources(), ['A'])

    def test_covariance(self):
        self.assertQuantityEqual(self.L.covariance(self.R), (10 ** 2 - 2 ** 2) * pq.cm ** 2)
        self.assertQuantityEqual(covariance(self.L, self.R), self.L.covariance(self.R))
        self.assertQuantityEqual(self.total.covariance(self.total), self.total.variance)

    def test_unit_change_preserves_coefficients(self):
        in_m = (self.A + self.B).rescale('m')
        self.assertQuantityEqual(in_m.uncertainty, (0.1 ** 2 + 0.02 ** 2) ** 0.5 * pq.m)
        self.assertQuantityEqual(in_m.contribution('A'), 0.1 * pq.m)
        self.assertQuantityEqual(in_m.contribution('B'), 0.02 * pq.m)

    def test_same_value_different_source_is_independent(self):
        A2 = ErrorBudget(1, 'm', sources=[('A2', 0.1 * pq.m)])
        R2 = (A2 - self.B).rescale('cm')
        total2 = self.L - R2
        self.assertQuantityEqual(total2.value, 20 * pq.cm)
        self.assertQuantityEqual(total2.contribution('B'), 4 * pq.cm)
        self.assertQuantityEqual(total2.contribution('A'), 10 * pq.cm)
        self.assertQuantityEqual(total2.contribution('A2'), -10 * pq.cm)
        expected = ((10 * pq.cm) ** 2 + (-10 * pq.cm) ** 2 + (4 * pq.cm) ** 2) ** 0.5
        self.assertQuantityEqual(total2.uncertainty, expected)

    def test_identical_bytes_are_still_independent(self):
        x = ErrorBudget(1, 'm', sources=[('one', 0.1 * pq.m)])
        y = ErrorBudget(1, 'm', sources=[('two', 0.1 * pq.m)])
        self.assertEqual(x.tobytes(), y.tobytes())
        self.assertQuantityEqual(x.covariance(y), 0 * pq.m ** 2)
        self.assertQuantityEqual((x + y).uncertainty, (0.1 ** 2 + 0.1 ** 2) ** 0.5 * pq.m)


class TestBroadcastAndAccounting(TestCase):

    def test_same_measurement_broadcast_is_not_three_samples(self):
        measurement = ErrorBudget(1, 'm', sources=[('M', 0.1 * pq.m)])
        copied = measurement.broadcast_to((3,))
        self.assertQuantityEqual(copied.value, [1, 1, 1] * pq.m)
        self.assertQuantityEqual(copied.uncertainty, [0.1, 0.1, 0.1] * pq.m)
        total = copied.sum()
        self.assertQuantityEqual(total.value, 3 * pq.m)
        self.assertQuantityEqual(total.uncertainty, 0.3 * pq.m)
        self.assertQuantityEqual(total.contribution('M'), 0.3 * pq.m)

    def test_tile_reuses_the_same_source(self):
        measurement = ErrorBudget(np.array([1.0]), 'm', sources=[('M', 0.1 * pq.m)])
        copied = measurement.tile(3)
        self.assertQuantityEqual(copied.sum().uncertainty, 0.3 * pq.m)

    def test_repeated_explicit_ids(self):
        repeated = ErrorBudget(
            [1, 1, 1], 'm',
            sources=[{'ids': ['x', 'x', 'x'], 'coefficients': 0.1 * pq.m}],
        )
        self.assertQuantityEqual(repeated.uncertainty, [0.1, 0.1, 0.1] * pq.m)
        self.assertQuantityEqual(repeated.sum().uncertainty, 0.3 * pq.m)
        self.assertQuantityEqual(repeated.sum().contribution('x'), 0.3 * pq.m)

    def test_same_id_reused_across_readings(self):
        first = ErrorBudget(1, 'm', sources=[('shared', 0.1 * pq.m)])
        second = ErrorBudget(2, 'm', sources=[('shared', 0.2 * pq.m)])
        total = first + second
        self.assertQuantityEqual(total.uncertainty, 0.3 * pq.m)
        self.assertQuantityEqual(total.contribution('shared'), 0.3 * pq.m)

    def test_cancelling_same_reading(self):
        reading = ErrorBudget(1, 'm', sources=[('A', 0.1 * pq.m)])
        difference = reading - reading
        self.assertQuantityEqual(difference.value, 0 * pq.m)
        self.assertQuantityEqual(difference.uncertainty, 0 * pq.m)
        self.assertEqual(len(difference.contributions('A')), 2)


class TestCompactRanges(TestCase):

    def setUp(self):
        super().setUp()
        self.n = 10
        self.readings = ErrorBudget(
            np.ones(self.n), 'm',
            sources=[ErrorSourceRange(range(100, 100 + self.n), 0.1 * pq.m)],
        )

    def test_range_sources_are_independent(self):
        self.assertQuantityEqual(self.readings.uncertainty, [0.1] * self.n * pq.m)
        total = self.readings.sum()
        self.assertQuantityEqual(total.uncertainty, 0.1 * self.n ** 0.5 * pq.m)
        self.assertQuantityEqual(total.contribution(100), 0.1 * pq.m)

    def test_window_total(self):
        window = self.readings[2:5]
        self.assertQuantityEqual(window.uncertainty, [0.1, 0.1, 0.1] * pq.m)
        self.assertQuantityEqual(window.sum().uncertainty, 0.1 * 3 ** 0.5 * pq.m)
        self.assertQuantityEqual(window.sum(start=1, stop=2).uncertainty, 0.1 * pq.m)

    def test_local_edit_does_not_materialize_whole_vector(self):
        edited = self.readings.with_source_coefficient(105, 0.5 * pq.m)
        self.assertEqual(len(edited.terms[0].overrides), 1)
        self.assertQuantityEqual(edited.uncertainty[5], 0.5 * pq.m)
        self.assertQuantityEqual(edited.sum().uncertainty, (9 * 0.01 + 0.25) ** 0.5 * pq.m)
        self.assertQuantityEqual(edited[3:6].sum().uncertainty, (0.01 + 0.01 + 0.25) ** 0.5 * pq.m)
        self.assertQuantityEqual(self.readings.uncertainty[5], 0.1 * pq.m)

    def test_broadcast_compact_range(self):
        repeated = ErrorBudget(
            np.zeros(5), 'm',
            sources=[ErrorSourceRange(range(10, 15), 0.1 * pq.m)],
        ).broadcast_to((2, 5))
        self.assertQuantityEqual(repeated.sum().uncertainty, 0.1 * 5 ** 0.5 * 2 * pq.m)
        fresh = ErrorBudget(
            np.zeros(5), 'm',
            sources=[ErrorSourceRange(range(10, 15), 0.1 * pq.m)],
        ).broadcast_to((2, 5), source_ids=ErrorSourceRange(range(20, 30), 0.1 * pq.m))
        self.assertQuantityEqual(fresh.sum().uncertainty, 0.1 * 10 ** 0.5 * pq.m)

    def test_range_covariance(self):
        other = ErrorBudget(
            np.zeros(5), 'm',
            sources=[ErrorSourceRange(range(103, 108), 0.2 * pq.m)],
        )
        self.assertQuantityEqual(
            self.readings.sum().covariance(other.sum()),
            5 * 0.1 * 0.2 * pq.m ** 2,
        )


class TestPersistenceAndCompatibility(TestCase):

    def test_pickle_and_deepcopy(self):
        result = ErrorBudget(1, 'm', sources=[('A', 0.1 * pq.m)])
        for clone in (pickle.loads(pickle.dumps(result)), copy.deepcopy(result)):
            self.assertQuantityEqual(clone.value, 1 * pq.m)
            self.assertQuantityEqual(clone.uncertainty, 0.1 * pq.m)
            self.assertEqual(clone.contribution('A').magnitude, 0.1)

    def test_unknown_source(self):
        result = ErrorBudget(1, 'm', sources=[('A', 0.1 * pq.m)])
        with self.assertRaises(KeyError):
            result.contribution('B')
