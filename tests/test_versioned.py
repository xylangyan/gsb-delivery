"""Tests for the versioned, evidence-aware Oudin workflow."""
import unittest

import numpy as np
import pandas as pd
from xarray import DataArray

import pyet as et
from pyet.utils import deg_to_rad
from pyet.versioned import LatitudeCatalog, VersionedOudin

D1 = pd.Timestamp("2020-01-15")
D2 = pd.Timestamp("2020-01-16")
TIME = pd.DatetimeIndex([D1, D2])
YDIM = [0, 1]
XDIM = [0, 1]

# Four cells with distinct latitudes and temperatures, two consecutive days.
TEMPERATURE = DataArray(
    np.array([[[10.0, 11.0], [12.0, 13.0]],
              [[14.0, 15.0], [16.0, 17.0]]]),
    coords=[("time", TIME), ("y", YDIM), ("x", XDIM)], name="tmean",
)
WEIGHTS = DataArray(
    np.array([[1.0, 2.0], [3.0, 4.0]]),
    coords=[("y", YDIM), ("x", XDIM)], name="area",
)


def grid(values):
    return DataArray(np.array(values, dtype=float),
                     coords=[("y", YDIM), ("x", XDIM)])


def build_catalog():
    # v0 baseline in degrees; cell (0, 1) has not reported yet.
    v0 = grid([[40.0, np.nan], [42.0, 43.0]])
    # Sparse correction for cell (0, 0) only, published on the second day.
    v1 = grid([[50.0, np.nan], [np.nan, np.nan]])
    # Two contradictory latitudes for cell (0, 1), published together on day 2.
    v2a = grid([[np.nan, 44.0], [np.nan, np.nan]])
    v2b = grid([[np.nan, 47.0], [np.nan, np.nan]])
    return LatitudeCatalog.from_records({
        "v0": ("2020-01-10", v0),
        "v1": ("2020-01-16", v1),
        "v2a": ("2020-01-16", v2a),
        "v2b": ("2020-01-16", v2b),
    })


AS_OF = {D1: "2020-01-15", D2: "2020-01-16"}


class TestLatitudeCatalog(unittest.TestCase):
    def test_snapshot_statuses(self):
        catalog = build_catalog()
        lat_day1, status_day1, source_day1 = catalog.snapshot(D1)
        lat_day2, status_day2, source_day2 = catalog.snapshot(D2)

        self.assertEqual(status_day1.sel(y=0, x=0).values, "ok")
        self.assertEqual(status_day1.sel(y=0, x=1).values, "missing")
        self.assertTrue(np.isnan(lat_day1.sel(y=0, x=1)))
        # Correction for cell (0, 0) is not yet published on day 1.
        self.assertEqual(lat_day1.sel(y=0, x=0).values, 40.0)
        self.assertEqual(source_day1.sel(y=0, x=0).values, "v0")

        # Day 2: correction becomes effective and the contradictory cell conflicts.
        self.assertEqual(lat_day2.sel(y=0, x=0).values, 50.0)
        self.assertEqual(source_day2.sel(y=0, x=0).values, "v1")
        self.assertEqual(status_day2.sel(y=0, x=1).values, "conflict")
        self.assertTrue(np.isnan(lat_day2.sel(y=0, x=1)))
        self.assertEqual(
            set(str(source_day2.sel(y=0, x=1).values).split("|")),
            {"v2a", "v2b"})
        # Cells untouched by the sparse records keep their v0 latitude.
        self.assertEqual(lat_day2.sel(y=1, x=1).values, 43.0)
        self.assertEqual(source_day2.sel(y=1, x=1).values, "v0")

    def test_publication_gating(self):
        catalog = build_catalog()
        lat, status, _ = catalog.snapshot(pd.Timestamp("2020-01-09"))
        self.assertTrue((status == "missing").all())
        self.assertTrue(np.isnan(lat).all())

    def test_validation(self):
        with self.assertRaises(ValueError):
            LatitudeCatalog(grid([[10.0, 20.0]]).expand_dims(record=[0]))
        bad = build_catalog().evidence.copy(deep=True)
        bad.values[0, 0, 0] = 120.0
        with self.assertRaises(ValueError):
            LatitudeCatalog(bad)


class TestVersionedOudin(unittest.TestCase):
    def setUp(self):
        self.engine = VersionedOudin(TEMPERATURE, build_catalog(), weights=WEIGHTS)
        self.report = self.engine.run(AS_OF, "signed")

    def test_cell_day_equals_independent_oudin(self):
        # Every confirmed cell-day is its own scalar oudin call on exact inputs.
        for date in TIME:
            for y in YDIM:
                for x in XDIM:
                    lat_deg = self.report.lat_deg.sel(time=date, y=y, x=x)
                    if not np.isfinite(float(lat_deg)):
                        continue
                    series = pd.Series(
                        [float(TEMPERATURE.sel(time=date, y=y, x=x))],
                        index=pd.DatetimeIndex([date]))
                    expected = float(
                        et.oudin(series, float(deg_to_rad(lat_deg))).iloc[0])
                    np.testing.assert_allclose(
                        float(self.report.pet.sel(time=date, y=y, x=x)), expected)

    def test_unresolved_cell_days_stay_empty(self):
        # Cell (0, 1): missing on day 1, conflicting on day 2 -> never filled.
        self.assertTrue(np.isnan(self.report.pet.sel(time=D1, y=0, x=1)))
        self.assertTrue(np.isnan(self.report.pet.sel(time=D2, y=0, x=1)))
        self.assertEqual(self.report.pet.notnull().sum().values, 6)

    def test_transposed_reversed_catalog_aligns_by_label(self):
        evidence = build_catalog().evidence
        reshuffled = evidence.transpose("record", "x", "y").isel(
            x=slice(None, None, -1))
        engine = VersionedOudin(
            TEMPERATURE, LatitudeCatalog(reshuffled), weights=WEIGHTS)
        report = engine.run(AS_OF, "reshuffled")
        np.testing.assert_allclose(
            report.pet.values, self.report.pet.values, equal_nan=True)

    def test_monthly_numerator_and_denominator(self):
        valid = self.report.pet.notnull()
        expected_den = float(WEIGHTS.where(valid).sum())
        expected_num = float((self.report.pet * WEIGHTS.where(valid)).sum())
        monthly = self.report.monthly

        self.assertAlmostEqual(float(monthly.denominator.sum()), expected_den)
        self.assertAlmostEqual(float(monthly.numerator.sum()), expected_num)
        self.assertAlmostEqual(
            float(monthly.weighted_pet.sum()), expected_num / expected_den)
        # Weight-2 cell is excluded both days: 1+3+4 + 1+3+4 = 16.
        self.assertAlmostEqual(expected_den, 16.0)

        # A single call on averaged temperature and latitude must not reproduce it.
        mean_lat = float(self.report.lat_deg.where(valid).mean())
        mean_temp = TEMPERATURE.where(valid).mean(dim=("y", "x"))
        naive = float(et.oudin(
            mean_temp.to_series(), float(deg_to_rad(mean_lat))).mean())
        self.assertNotAlmostEqual(
            naive, float(monthly.weighted_pet.sum()), places=4)

    def test_recompute_touches_only_affected_cell_days(self):
        fix = grid([[np.nan, 45.0], [np.nan, np.nan]])
        catalog = LatitudeCatalog.from_records({
            "v0": ("2020-01-10", grid([[40.0, np.nan], [42.0, 43.0]])),
            "v1": ("2020-01-16", grid([[50.0, np.nan], [np.nan, np.nan]])),
            "v2fix": ("2020-01-17", fix),
        })
        engine = VersionedOudin(TEMPERATURE, catalog, weights=WEIGHTS)
        old = engine.run(AS_OF, "v-old")
        new = engine.recompute(
            "v-old", {D1: "2020-01-15", D2: "2020-01-17"}, "v-fixed")

        changed = 0
        for date in TIME:
            for y in YDIM:
                for x in XDIM:
                    before = float(old.pet.sel(time=date, y=y, x=x))
                    after = float(new.pet.sel(time=date, y=y, x=x))
                    if np.isnan(before) and np.isnan(after):
                        continue
                    if not np.isclose(before, after):
                        changed += 1
                        self.assertEqual((date, y, x), (D2, 0, 1))
        self.assertEqual(changed, 1)

        # The previously conflicting cell-day now contributes; old report survives.
        self.assertTrue(np.isfinite(new.pet.sel(time=D2, y=0, x=1)))
        self.assertIn("v-old", engine.reports)
        self.assertTrue(np.isnan(old.pet.sel(time=D2, y=0, x=1)))
        self.assertAlmostEqual(float(new.monthly.denominator.sum()), 18.0)
        self.assertAlmostEqual(float(old.monthly.denominator.sum()), 16.0)

        evidence = new.cell_evidence(D2, y=0, x=1)
        self.assertEqual(evidence["status"], "ok")
        self.assertEqual(evidence["source"], "v2fix")
        self.assertEqual(evidence["lat_deg"], 45.0)


class TestPlainPyetCalls(unittest.TestCase):
    def test_pandas_series_and_scalar_latitude(self):
        series = pd.Series(
            [10.0, 11.0], index=pd.DatetimeIndex([D1, D2]))
        result = et.oudin(series, float(deg_to_rad(40.0)))
        self.assertIsInstance(result, pd.Series)
        self.assertEqual(len(result), 2)

    def test_grid_dataarray_with_static_latitude_grid(self):
        # The ordinary labelled-but-not-versioned xarray path keeps working.
        lat_rad = deg_to_rad(
            DataArray([[40.0, 41.0], [42.0, 43.0]],
                      coords=[("y", YDIM), ("x", XDIM)]))
        result = et.oudin(TEMPERATURE, lat_rad)
        self.assertEqual(result.shape, TEMPERATURE.shape)
        self.assertTrue(np.isfinite(result.values).all())
        self.assertEqual(result.name, "Oudin")


if __name__ == "__main__":
    unittest.main()
