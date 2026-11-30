"""Controlled validation of the offline Angstrom cross-check.

The dataset is deliberately tiny (four days in two two-day archive periods)
so every number can be recomputed by hand and with the pyet shortwave
formula. The two periods have different sunshine regimes: the first is sunny,
the second is mostly overcast and ends on a day with a recorded sunshine
duration of exactly zero.
"""
import unittest

import numpy as np
import pandas as pd

import pyet
from pyet import AngstromChecker

LAT = np.deg2rad(45.0)
ALBEDO = 0.23
AS_BOUNDS = (0.10, 0.40)
BS_BOUNDS = (0.30, 0.70)
INDEX = pd.date_range("2020-06-01", periods=4, freq="D")
SUN_RATIOS = [0.8, 0.7]
CLOUD_RATIOS = [0.10, 0.0]
PERIODS = {
    "sunny": ("2020-06-01", "2020-06-02"),
    "cloudy": ("2020-06-03", "2020-06-04"),
}


def build_data(ratios=None, albedo=ALBEDO):
    ratios = SUN_RATIOS + CLOUD_RATIOS if ratios is None else ratios
    nn = pd.Series(pyet.daylight_hours(INDEX, LAT), index=INDEX)
    n = pd.Series([r * v for r, v in zip(ratios, nn)], index=INDEX)
    return pd.DataFrame({"n": n, "nn": nn, "albedo": albedo}, index=INDEX)


def pyet_period_total(data, days, as1, bs1):
    """Reference period total built day by day from the pyet formula."""
    rs = pyet.calc_rad_sol_in(
        data["n"].loc[days], LAT, as1=as1, bs1=bs1, nn=data["nn"].loc[days]
    )
    rns = pyet.calc_rad_short(rs=rs, albedo=data["albedo"].loc[days])
    return float(np.asarray(rns).sum())


class TestAngstromCheck(unittest.TestCase):
    def setUp(self):
        self.data = build_data()
        self.checker = AngstromChecker(
            self.data, LAT, AS_BOUNDS, BS_BOUNDS, albedo=ALBEDO
        )

    def test_daily_terms_match_pyet_formula(self):
        # The linear per-day coefficients P, Q must reproduce the pyet
        # Angstrom / net-shortwave equations for arbitrary coefficient pairs.
        terms = self.checker._day_terms
        for as1, bs1 in [(0.10, 0.30), (0.25, 0.50), (0.40, 0.70)]:
            for day in INDEX:
                rs = pyet.calc_rad_sol_in(
                    pd.Series([self.data["n"].loc[day]], index=[day]),
                    LAT,
                    as1=as1,
                    bs1=bs1,
                    nn=pd.Series([self.data["nn"].loc[day]], index=[day]),
                )
                expected = float((1 - ALBEDO) * rs.iloc[0])
                computed = (
                    terms.loc[day, "p"] * as1 + terms.loc[day, "q"] * bs1
                )
                np.testing.assert_allclose(computed, expected, rtol=1e-12)

    def test_zero_sunshine_is_not_missing(self):
        # The last day has a known reading of zero sunshine: it stays in the
        # complete periods and only depends on as (its q term is zero).
        zero_day = INDEX[-1]
        terms = self.checker._day_terms
        self.assertFalse(terms.loc[zero_day, "missing"])
        self.assertEqual(terms.loc[zero_day, "q"], 0.0)
        rs = pyet.calc_rad_sol_in(
            pd.Series([0.0], index=[zero_day]),
            LAT,
            as1=0.25,
            bs1=0.5,
            nn=pd.Series([self.data["nn"].loc[zero_day]], index=[zero_day]),
        )
        np.testing.assert_allclose(
            (1 - ALBEDO) * rs.iloc[0],
            terms.loc[zero_day, "p"] * 0.25,
            rtol=1e-12,
        )

    def test_conflicting_periods_have_no_common_band(self):
        # Each period can be fitted on its own, but the required parameter
        # bands do not overlap.
        totals = {"sunny": (50.0, 53.0), "cloudy": (10.0, 13.0)}
        result = self.checker.solve(PERIODS, totals)
        self.assertFalse(result.feasible)
        self.assertEqual(result.conflicts, [("sunny", "cloudy")])
        self.assertTrue(result.periods["sunny"].standalone_feasible)
        self.assertTrue(result.periods["cloudy"].standalone_feasible)
        self.assertEqual(result.incomplete_periods, {})
        self.assertIsNotNone(result.first_unsatisfied)

    def test_relaxed_bound_leaves_feasible_region(self):
        totals = {"sunny": (50.0, 53.0), "cloudy": (10.0, 24.0)}
        result = self.checker.solve(PERIODS, totals)
        self.assertTrue(result.feasible)
        self.assertEqual(result.conflicts, [])
        self.assertGreaterEqual(len(result.vertices), 3)
        # The feasible region stays inside the approved coefficient box.
        for as1, bs1 in result.vertices:
            self.assertGreaterEqual(as1, AS_BOUNDS[0] - 1e-12)
            self.assertLessEqual(as1, AS_BOUNDS[1] + 1e-12)
            self.assertGreaterEqual(bs1, BS_BOUNDS[0] - 1e-12)
            self.assertLessEqual(bs1, BS_BOUNDS[1] + 1e-12)
        # Recompute both archived totals with the pyet daily formula at the
        # pairs reported at the extrema: every total stays in its band.
        for label, days in PERIODS.items():
            period = result.periods[label]
            for pair in (period.min_pair, period.max_pair):
                total = pyet_period_total(self.data, pd.date_range(*days), *pair)
                self.assertGreaterEqual(total, period.lower - 1e-9)
                self.assertLessEqual(total, period.upper + 1e-9)
            np.testing.assert_allclose(
                period.total_min,
                pyet_period_total(
                    self.data, pd.date_range(*days), *period.min_pair
                ),
                rtol=1e-12,
            )
            np.testing.assert_allclose(
                period.total_max,
                pyet_period_total(
                    self.data, pd.date_range(*days), *period.max_pair
                ),
                rtol=1e-12,
            )

    def test_day_range_and_assessment_without_fixing_coefficients(self):
        totals = {"sunny": (50.0, 53.0), "cloudy": (10.0, 24.0)}
        self.checker.solve(PERIODS, totals)
        day = INDEX[0]
        info = self.checker.day_range(day)
        terms = self.checker._day_terms.loc[day]
        # Extrema occur on polygon vertices and follow the linear formula.
        for bound, pair in (
            (info["minimum"], info["min_pair"]),
            (info["maximum"], info["max_pair"]),
        ):
            expected = terms["p"] * pair[0] + terms["q"] * pair[1]
            np.testing.assert_allclose(bound, expected, rtol=1e-12)
            rs = pyet.calc_rad_sol_in(
                pd.Series([self.data["n"].loc[day]], index=[day]),
                LAT,
                as1=pair[0],
                bs1=pair[1],
                nn=pd.Series([self.data["nn"].loc[day]], index=[day]),
            )
            np.testing.assert_allclose(
                bound, (1 - ALBEDO) * rs.iloc[0], rtol=1e-10
            )
        self.assertLess(info["minimum"], info["maximum"])
        # A target band fully inside the possible range can already be ruled
        # out; a band covering it is guaranteed met without choosing as, bs.
        outside = self.checker.day_assessment(
            day, info["maximum"] + 1, info["maximum"] + 2
        )
        within = self.checker.day_assessment(
            day, info["minimum"] - 1, info["maximum"] + 1
        )
        undecided = self.checker.day_assessment(
            day, info["minimum"], info["minimum"] + 0.01
        )
        self.assertEqual(outside["status"], "outside")
        self.assertEqual(within["status"], "within")
        self.assertEqual(undecided["status"], "undecided")

    def test_missing_input_excludes_period_but_keeps_others(self):
        data = build_data()
        data.loc[INDEX[1], "n"] = np.nan  # breaks the sunny period only
        checker = AngstromChecker(data, LAT, AS_BOUNDS, BS_BOUNDS, albedo=ALBEDO)
        totals = {"sunny": (50.0, 53.0), "cloudy": (10.0, 24.0)}
        result = checker.solve(PERIODS, totals)
        self.assertIn("sunny", result.incomplete_periods)
        bad = result.incomplete_periods["sunny"]
        self.assertEqual(bad.missing[INDEX[1]], ["n"])
        self.assertIn(INDEX[0], bad.usable_days)
        self.assertNotIn(INDEX[1], bad.usable_days)
        # The cloudy period remains a usable complete constraint.
        self.assertEqual(result.usable_periods, ["cloudy"])
        self.assertTrue(result.feasible)
        cloud = result.periods["cloudy"]
        self.assertGreaterEqual(cloud.total_min, cloud.lower - 1e-9)
        self.assertLessEqual(cloud.total_max, cloud.upper + 1e-9)

    def test_wide_bounds_keep_full_coefficient_box(self):
        totals = {"sunny": (0.0, 1e4), "cloudy": (0.0, 1e4)}
        result = self.checker.solve(PERIODS, totals)
        self.assertTrue(result.feasible)
        self.assertEqual(result.as_range, AS_BOUNDS)
        self.assertEqual(result.bs_range, BS_BOUNDS)

    def test_polar_night_with_zero_daylight_is_incomplete(self):
        # At high latitude a day can have zero daylight hours: n/nn is
        # undefined, so the period cannot be a complete total constraint.
        polar_lat = np.deg2rad(80.0)
        index = pd.date_range("2020-12-20", periods=2, freq="D")
        nn = pd.Series(pyet.daylight_hours(index, polar_lat), index=index)
        n = pd.Series([0.0, 1.0], index=index)
        data = pd.DataFrame({"n": n, "nn": nn}, index=index)
        checker = AngstromChecker(
            data, polar_lat, AS_BOUNDS, BS_BOUNDS, albedo=ALBEDO
        )
        result = checker.solve(
            {"winter": ("2020-12-20", "2020-12-21")},
            {"winter": (0.0, 1000.0)},
        )
        # With no complete constraints the coefficient box itself stays open.
        self.assertTrue(result.feasible)
        self.assertEqual(result.usable_periods, [])
        bad = result.incomplete_periods["winter"]
        self.assertEqual(bad.missing[index[0]], ["n_over_nn"])
        self.assertEqual(bad.missing[index[1]], ["n_over_nn"])


if __name__ == "__main__":
    unittest.main()
