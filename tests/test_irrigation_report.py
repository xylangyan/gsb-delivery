"""Tests for versioned daily PET selection in irrigation monthly reports."""

import unittest

from pandas import Series, Timestamp, date_range

import pyet as et
from pyet import irrigation_report as ir
from pyet.irrigation_report import (
    FALLBACK,
    HARGREAVES,
    MISSING,
    PM_FAO56,
    PRIMARY,
    IrrigationReportEngine,
    ObservationStore,
    PolicyRegistry,
    PolicyVersion,
)
from pyet.utils import deg_to_rad

D0, D1, D2, D3 = (
    Timestamp("2026-05-31"),
    Timestamp("2026-06-01"),
    Timestamp("2026-06-02"),
    Timestamp("2026-06-03"),
)
DAYS = [D1, D2, D3]
LAT = deg_to_rad(45.0)
ELEVATION = 100.0


def build_store(with_d2_dew=False):
    """Raw observations of the worked scenario.

    Wind is a real zero measurement on D1 and D3 (present, not missing).
    Only the D2 dew point is absent initially; D0 and D1 dew points exist.
    """
    store = ObservationStore()
    for day, tmean, wind, rs in [
        (D1, 18.0, 0.0, 16.0),
        (D2, 20.0, 2.5, 18.0),
        (D3, 22.0, 0.0, 17.0),
    ]:
        store.submit("tmean", day, tmean)
        store.submit("wind", day, wind)
        store.submit("rs", day, rs)
        store.submit("tmax", day, tmean + 5.0)
        store.submit("tmin", day, tmean - 5.0)
    store.submit("tdew", D0, 8.0)
    store.submit("tdew", D1, 9.0)
    if with_d2_dew:
        store.submit("tdew", D2, 10.0)
    return store


def build_engine(store):
    registry = PolicyRegistry()
    registry.add(
        PolicyVersion(
            version="station-A-params-v1",
            primary_params={},
            fallback_params={},
        )
    )
    return IrrigationReportEngine(
        "station-A", store, registry, LAT, ELEVATION, DAYS
    ), registry


class TestIrrigationReport(unittest.TestCase):
    def test_initial_selection_and_provenance(self):
        engine, _ = build_engine(build_store())
        engine.issue("r1.0", reason="initial sealed report")

        d1 = engine.get("r1.0", D1)
        d2 = engine.get("r1.0", D2)
        d3 = engine.get("r1.0", D3)

        # D1: primary admissible thanks to the previous-day (D0) dew point,
        # even though the measured wind speed is zero.
        self.assertEqual(d1.tier, PRIMARY)
        self.assertEqual(d1.method, PM_FAO56)
        self.assertEqual(d1.policy_version, "station-A-params-v1")
        self.assertIsNotNone(d1.rule_version)
        self.assertEqual(d1.observations["wind"], 0.0)
        self.assertEqual(d1.observations[f"tdew@{D0.date()}"], 8.0)
        self.assertAlmostEqual(
            d1.observations["ea_from_dewpoint"],
            et.calc_e0(8.0),
        )

        # D2: primary admissible; it consumes D1's dew, not its own.
        self.assertEqual(d2.tier, PRIMARY)
        self.assertEqual(d2.method, PM_FAO56)
        self.assertEqual(d2.observations[f"tdew@{D1.date()}"], 9.0)

        # D3: D2 dew missing -> only the temperature-only fallback is possible.
        self.assertEqual(d3.tier, FALLBACK)
        self.assertEqual(d3.method, HARGREAVES)
        self.assertIn(f"tdew@{D2.date()}", d3.primary_blockers)
        self.assertTrue(d3.publishable)

    def test_values_come_from_existing_pyet_formulas(self):
        engine, _ = build_engine(build_store())
        engine.issue("r1.0")

        d1 = engine.get("r1.0", D1)
        expected_primary = et.pm_fao56(
            Series([18.0], index=[D1]),
            Series([0.0], index=[D1]),
            rs=Series([16.0], index=[D1]),
            elevation=ELEVATION,
            lat=LAT,
            ea=Series([et.calc_e0(8.0)], index=[D1]),
        ).iloc[0]
        self.assertAlmostEqual(d1.value, expected_primary)

        d3 = engine.get("r1.0", D3)
        expected_fallback = et.hargreaves(
            Series([22.0], index=[D3]),
            Series([27.0], index=[D3]),
            Series([17.0], index=[D3]),
            LAT,
        ).iloc[0]
        self.assertAlmostEqual(d3.value, expected_fallback)

    def test_supplement_dewpoint_only_recomputes_dependent_day(self):
        engine, _ = build_engine(build_store())
        engine.issue("r1.0")
        d2_before = engine.get("r1.0", D1).value, engine.get("r1.0", D2).value

        engine.observations.submit("tdew", D2, 10.0)
        affected = engine.affected_by_observations({"tdew": [D2]})
        self.assertEqual(affected, [D3])

        engine.issue("r1.1", days=affected, reason="late D2 dew point supplied")
        d3 = engine.get("r1.1", D3)
        self.assertEqual(d3.tier, PRIMARY)
        self.assertEqual(d3.method, PM_FAO56)
        self.assertEqual(d3.observations[f"tdew@{D2.date()}"], 10.0)

        # D1 and D2 are carried over, not recomputed; D2 does not use its own
        # same-day dew point, so its value is byte-for-byte unchanged.
        self.assertEqual(engine.version_meta["r1.1"]["recomputed"], [D3])
        self.assertEqual(engine.get("r1.1", D2).carried_from, "r1.0")
        self.assertEqual(engine.get("r1.1", D1).value, d2_before[0])
        self.assertEqual(engine.get("r1.1", D2).value, d2_before[1])

    def test_withdraw_dewpoint_and_old_version_remains_queryable(self):
        engine, _ = build_engine(build_store())
        engine.issue("r1.0")
        engine.observations.submit("tdew", D2, 10.0)
        engine.issue(
            "r1.1",
            days=engine.affected_by_observations({"tdew": [D2]}),
        )
        primary_d3 = engine.get("r1.1", D3)
        self.assertEqual(primary_d3.tier, PRIMARY)

        engine.observations.withdraw("tdew", D2)
        affected = engine.affected_by_observations({"tdew": [D2]})
        self.assertEqual(affected, [D3])
        engine.issue("r1.2", days=affected, reason="D2 dew point withdrawn")

        d3 = engine.get("r1.2", D3)
        self.assertEqual(d3.tier, FALLBACK)
        # Same observations and policy as r1.0 -> the fallback value repeats.
        self.assertAlmostEqual(d3.value, engine.get("r1.0", D3).value)
        # The old primary value is still available from the sealed version.
        self.assertEqual(engine.get("r1.1", D3).tier, PRIMARY)
        self.assertAlmostEqual(engine.get("r1.1", D3).value, primary_d3.value)
        # Independent days are untouched across every version.
        for version in ("r1.0", "r1.1", "r1.2"):
            self.assertEqual(
                engine.get(version, D2).value, engine.get("r1.0", D2).value
            )

    def test_new_policy_version_effective_from_d3_keeps_provenance_distinct(self):
        engine, registry = build_engine(build_store())
        engine.issue("r1.0")
        engine.observations.submit("tdew", D2, 10.0)
        engine.issue(
            "r1.1",
            days=engine.affected_by_observations({"tdew": [D2]}),
        )
        engine.observations.withdraw("tdew", D2)
        engine.issue(
            "r1.2",
            days=engine.affected_by_observations({"tdew": [D2]}),
        )

        registry.add(
            PolicyVersion(
                version="station-A-params-v2",
                effective_from=D3,
                primary_params={"albedo": 0.20},
                fallback_params={"k": 0.014},
            )
        )
        affected = engine.affected_by_policy()
        self.assertEqual(affected, [D3])
        engine.issue("r2.0", days=affected, reason="new calibration from D3")

        d1 = engine.get("r2.0", D1)
        d3 = engine.get("r2.0", D3)
        self.assertEqual(d1.policy_version, "station-A-params-v1")
        self.assertEqual(d3.policy_version, "station-A-params-v2")
        self.assertEqual(d3.params, {"k": 0.014})
        self.assertNotAlmostEqual(d3.value, engine.get("r1.2", D3).value)

        # Re-supply the dew point: D1 and D3 then share the method name
        # pm_fao56, but their parameter provenance must remain distinguishable.
        engine.observations.submit("tdew", D2, 10.0)
        engine.issue(
            "r2.1",
            days=engine.affected_by_observations({"tdew": [D2]}),
        )
        d1 = engine.get("r2.1", D1)
        d3 = engine.get("r2.1", D3)
        self.assertEqual(d1.method, PM_FAO56)
        self.assertEqual(d3.method, PM_FAO56)
        self.assertEqual(d1.policy_version, "station-A-params-v1")
        self.assertEqual(d3.policy_version, "station-A-params-v2")
        self.assertEqual(d1.params, {})
        self.assertEqual(d3.params, {"albedo": 0.20})
        self.assertNotAlmostEqual(d1.value, d3.value)

    def test_unpublishable_day_reports_raw_gaps(self):
        store = build_store()
        store.withdraw("tmean", D3)
        store.withdraw("tmax", D3)
        store.withdraw("tmin", D3)
        engine, _ = build_engine(store)
        record = engine.evaluate(D3)
        self.assertIsNone(record.value)
        self.assertEqual(record.tier, MISSING)
        self.assertFalse(record.publishable)
        self.assertIn("tmean", record.missing)
        self.assertIn("tmax", record.missing)
        self.assertIn("tmin", record.missing)
        self.assertIn(f"tdew@{D2.date()}", record.primary_blockers)

    def test_sealed_versions_are_immutable_and_unique(self):
        engine, _ = build_engine(build_store())
        engine.issue("r1.0")
        with self.assertRaises(ValueError):
            engine.issue("r1.0")
        sealed = engine.get("r1.0", D1)
        sealed.value = -999.0
        # Mutating the returned object does not touch the archived record.
        self.assertNotEqual(engine.get("r1.0", D1).value, -999.0)

    def test_observation_store_rejects_nan_and_zero_is_a_measurement(self):
        store = ObservationStore()
        store.submit("wind", D1, 0.0)
        self.assertEqual(store.get("wind", D1), 0.0)
        with self.assertRaises(ValueError):
            store.submit("wind", D2, float("nan"))
        self.assertIsNone(store.get("wind", D2))
        store.submit("tdew", D2, 10.0)
        store.withdraw("tdew", D2)
        self.assertIsNone(store.get("tdew", D2))

    def test_dewpoint_uses_existing_saturation_formula(self):
        self.assertAlmostEqual(
            ir.vapor_pressure_from_dewpoint(10.0), et.calc_e0(10.0)
        )

    def test_sealed_value_recomputes_from_record_alone(self):
        engine, _ = build_engine(build_store())
        engine.issue("r1.0")
        engine.observations.submit("tdew", D2, 10.0)
        engine.issue(
            "r1.1",
            days=engine.affected_by_observations({"tdew": [D2]}),
        )
        sealed = {
            version: {day: engine.get(version, day) for day in DAYS}
            for version in ("r1.0", "r1.1")
        }

        # Destroy the live observation state; replay must rely on the record.
        for kind in ("tmean", "wind", "rs", "tmax", "tmin", "tdew"):
            for day in [D0, D1, D2, D3]:
                engine.observations.withdraw(kind, day)

        for version, records in sealed.items():
            for day, record in records.items():
                replayed = engine.recompute(version, day)
                self.assertEqual(record.rule_version, ir.RULE_VERSION)
                self.assertIsNotNone(record.station_lat)
                self.assertIsNotNone(record.station_elevation)
                self.assertAlmostEqual(replayed, record.value)
                self.assertEqual(ir.recompute_record(record), record.value)

    def test_recompute_missing_day_returns_none(self):
        store = build_store()
        store.withdraw("tmean", D3)
        store.withdraw("tmax", D3)
        store.withdraw("tmin", D3)
        engine, _ = build_engine(store)
        record = engine.evaluate(D3)
        self.assertIsNone(ir.recompute_record(record))

    def test_store_from_series_treats_nan_as_absent(self):
        from pandas import Series

        wind = Series([0.0, 2.5], index=[D1, D2])
        tdew = Series([8.0, float("nan")], index=[D0, D1])
        store = ObservationStore.from_series(wind=wind, tdew=tdew)
        self.assertEqual(store.get("wind", D1), 0.0)
        self.assertEqual(store.get("wind", D2), 2.5)
        self.assertEqual(store.get("tdew", D0), 8.0)
        self.assertIsNone(store.get("tdew", D1))

    def test_missing_policy_raises(self):
        engine = IrrigationReportEngine(
            "station-A", build_store(), PolicyRegistry(), LAT, ELEVATION, DAYS
        )
        with self.assertRaises(LookupError):
            engine.evaluate(D1)

    def test_candidate_days_shift_dewpoint_forward_only(self):
        engine, _ = build_engine(build_store())
        candidates = engine._candidate_days({"wind": [D1], "tdew": [D2]})
        self.assertEqual(sorted(candidates), [D1, D3])

    def test_calculate_all_signature_remains_intact(self):
        index = date_range("2026-06-01", periods=3)
        tmean = Series([18.0, 20.0, 22.0], index=index)
        result = et.calculate_all(
            tmean,
            tmean * 0 + 2.0,
            tmean * 0 + 17.0,
            ELEVATION,
            LAT,
            tmax=tmean + 5.0,
            tmin=tmean - 5.0,
            rh=tmean * 0 + 60.0,
        )
        self.assertEqual(len(result), 3)
        self.assertIn("FAO-56", result.columns)
        self.assertIn("Hargreaves", result.columns)


if __name__ == "__main__":
    unittest.main()
