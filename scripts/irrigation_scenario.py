"""Worked irrigation-report scenario (offline, existing pyet formulas only).

Station A, three consecutive days (2026-06-01 .. 2026-06-03) plus the previous
day's dew point required by the primary method on the first day.

Narrative
---------
1. Initial sealed report: D1/D3 wind is a real zero measurement; D2 has a
   valid temperature but its dew point is missing. D1 and D2 qualify for the
   primary method; D3 can only use the temperature-only fallback.
2. The real D2 dew point is supplemented: only D3 (which depends on the
   previous day's dew) is recomputed and moves from fallback to primary. D2's
   own value is unchanged because it never consumes its same-day dew point.
3. The supplemented D2 dew point is withdrawn: only the day that actually
   depends on it (D3) is recomputed; the unconfirmable old primary value
   remains queryable from the sealed version.
4. A new signed parameter version takes effect from D3 only: even when D1 and
   D3 end up using the same method name, each value keeps its own parameter
   provenance.

Run with the project interpreter:  .venv/bin/python scripts/irrigation_scenario.py
"""

from pandas import Series, Timestamp

import pyet as et
from pyet.irrigation_report import (
    FALLBACK,
    MISSING,
    PRIMARY,
    IrrigationReportEngine,
    ObservationStore,
    PolicyRegistry,
    PolicyVersion,
    RULE_VERSION,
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


def build_observations():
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
    return store


def print_record(engine, version, day):
    record = engine.get(version, day)
    if record.tier == MISSING:
        print(
            f"  {day.date()}  NOT PUBLISHED | tier={record.tier} | "
            f"missing raw items={record.missing} | "
            f"primary blockers={record.primary_blockers}"
        )
        return
    print(
        f"  {day.date()}  PET={record.value:8.4f} mm/d | tier={record.tier:8s} | "
        f"method={record.method}"
    )
    print(
        f"             policy={record.policy_version} | rule={record.rule_version} | "
        f"params={record.params or 'defaults'}"
    )
    print(f"             raw observations used={record.observations}")
    if record.primary_blockers:
        print(f"             primary was blocked by={record.primary_blockers}")
    if record.carried_from:
        print(f"             carried unchanged from {record.carried_from}")


def print_version(engine, version, title):
    print(f"\n=== {title} (report version {version}) ===")
    for day in DAYS:
        print_record(engine, version, day)


def main():
    print(f"pyet {et.__version__} | rule version {RULE_VERSION}")
    store = build_observations()
    registry = PolicyRegistry()
    registry.add(PolicyVersion(version="station-A-params-v1"))
    engine = IrrigationReportEngine("station-A", store, registry, LAT, ELEVATION, DAYS)

    # 1. Initial sealed report.
    engine.issue("r1.0", reason="initial daily report sealed")
    print_version(engine, "r1.0", "Initial report: D1/D2 primary, D3 fallback")

    # 2. Late D2 dew point -> only D3 depends on it.
    store.submit("tdew", D2, 10.0)
    affected = engine.affected_by_observations({"tdew": [D2]})
    print(f"\nImpact of supplementing tdew on {D2.date()}: "
          f"recompute {[d.date() for d in affected]}")
    engine.issue("r1.1", days=affected, reason="late D2 dew point supplied")
    print_version(engine, "r1.1", "D2 dew supplied: D3 promoted to primary")

    # 3. Withdraw the late dew point -> D3 falls back again; old value retained.
    store.withdraw("tdew", D2)
    affected = engine.affected_by_observations({"tdew": [D2]})
    print(f"\nImpact of withdrawing tdew on {D2.date()}: "
          f"recompute {[d.date() for d in affected]}")
    engine.issue("r1.2", days=affected, reason="D2 dew point withdrawn")
    print_version(engine, "r1.2", "D2 dew withdrawn: D3 back to fallback")
    print(
        f"  Old unconfirmable D3 primary value still readable in r1.1: "
        f"{engine.get('r1.1', D3).value:.4f} mm/d "
        f"({engine.get('r1.1', D3).method})"
    )

    # 4. New signed parameter version effective from D3 only.
    registry.add(
        PolicyVersion(
            version="station-A-params-v2",
            effective_from=D3,
            primary_params={"albedo": 0.20},
            fallback_params={"k": 0.014},
        )
    )
    affected = engine.affected_by_policy()
    print(f"\nImpact of new policy effective {D3.date()}: "
          f"recompute {[d.date() for d in affected]}")
    engine.issue("r2.0", days=affected, reason="new calibration parameters from D3")
    print_version(engine, "r2.0", "New parameters effective from D3")

    # Re-supply the dew so D1 and D3 share a method name but not parameters.
    store.submit("tdew", D2, 10.0)
    affected = engine.affected_by_observations({"tdew": [D2]})
    engine.issue("r2.1", days=affected, reason="D2 dew re-supplied under new policy")
    print_version(
        engine, "r2.1", "Same method name on D1/D3, distinct parameter source"
    )
    d1, d3 = engine.get("r2.1", D1), engine.get("r2.1", D3)
    print(
        f"\n  D1 method={d1.method} policy={d1.policy_version} params={d1.params}\n"
        f"  D3 method={d3.method} policy={d3.policy_version} params={d3.params}"
    )

    # Unpublishable raw gaps example.
    print("\n=== Unpublishable day example ===")
    gap_store = build_observations()
    gap_store.withdraw("tmean", D3)
    gap_store.withdraw("tmax", D3)
    gap_store.withdraw("tmin", D3)
    gap_registry = PolicyRegistry()
    gap_registry.add(PolicyVersion(version="station-A-params-v1"))
    gap_engine = IrrigationReportEngine(
        "station-A", gap_store, gap_registry, LAT, ELEVATION, DAYS
    )
    record = gap_engine.evaluate(D3)
    print(
        f"  {D3.date()} value={record.value} tier={record.tier} "
        f"missing={record.missing} primary_blockers={record.primary_blockers}"
    )

    # A stamped value must replay from its record even if live data is gone.
    print("\n=== Replay sealed values without the live observation store ===")
    kept = {
        version: {day: engine.get(version, day) for day in DAYS}
        for version in ("r1.0", "r1.1", "r1.2", "r2.0", "r2.1")
    }
    for kind in ("tmean", "wind", "rs", "tmax", "tmin", "tdew"):
        for day in [D0, D1, D2, D3]:
            store.withdraw(kind, day)
    for version in ("r1.0", "r2.1"):
        for day in DAYS:
            replayed = engine.recompute(version, day)
            print(
                f"  {version} {day.date()}: sealed={kept[version][day].value:.4f} "
                f"replayed={replayed:.4f}"
            )

    # Old vs new daily values across every sealed report version.
    print("\n=== Old vs new daily values across report versions ===")
    header = f"{'day':12s}" + "".join(f"{v:>28s}" for v in kept)
    print(header)
    for day in DAYS:
        cells = []
        for version, records in kept.items():
            record = records[day]
            if record.publishable:
                cells.append(
                    f"{record.value:9.4f} {record.tier[:4]}/{record.method[:7]}"
                )
            else:
                cells.append("          NOT PUBLISHED")
        print(f"{str(day.date()):12s}" + "".join(f"{cell:>28s}" for cell in cells))

    # Ordinary calculate_all usage is untouched.
    print("\n=== Ordinary calculate_all call (unchanged signature) ===")
    index = [D1, D2, D3]
    tmean = Series([18.0, 20.0, 22.0], index=index)
    pe = et.calculate_all(
        tmean,
        Series([2.0, 2.0, 2.0], index=index),
        Series([17.0, 17.0, 17.0], index=index),
        ELEVATION,
        LAT,
        tmax=tmean + 5.0,
        tmin=tmean - 5.0,
        rh=Series([60.0, 60.0, 60.0], index=index),
    )
    print(pe[["FAO-56", "Hargreaves"]].round(4))


if __name__ == "__main__":
    main()
