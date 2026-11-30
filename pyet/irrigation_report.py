"""Versioned daily PET selection for irrigation monthly reports.

The module deliberately contains no evapotranspiration formula of its own.
Every daily value is produced by an existing pyet method; this layer only

* decides, per day and per signed policy/parameter version, which method is
  admissible (the primary combination method first, the temperature-only
  fallback otherwise),
* records the exact raw observations, calibration parameters and rule
  version consumed by each value, and
* keeps every sealed report version immutable so that a stamped daily value
  can always be recomputed from the observations and rules in force at the
  time, while late observations or a new calibration口径 open a new version
  that states explicitly which days have to be recalculated.

Selection rules (rule version :data:`RULE_VERSION`)

* **Primary** (``pm_fao56``): the station parameters and radiation already on
  file, plus the day's wind speed and mean temperature, and the actual vapour
  pressure derived from the *previous* day's measured dew point following the
  station calibration口径 (``ea = e0(Tdew_prev)``, FAO-56 eq. 14).
* **Fallback** (``hargreaves``): the day's mean/max/min temperature and the
  station parameters already on file. Used when a primary input is missing.
* If neither tier is admissible the day is not published and the raw items
  blocking publication are listed.
"""

from dataclasses import dataclass, field, replace
from math import isfinite

from pandas import Series, Timestamp, DateOffset

from .combination import pm_fao56
from .meteo_utils import calc_e0
from .radiation import hargreaves
from .version import __version__ as _pyet_version

#: Version of the selection/provenance rules in this module. Bumped whenever
#: the admissibility or provenance logic changes; old sealed reports keep the
#: rule version they were issued under.
RULE_VERSION = f"irrigation-rules-1.0.0+pyet-{_pyet_version}"

PRIMARY = "primary"
FALLBACK = "fallback"
MISSING = "missing"

PM_FAO56 = "pm_fao56"
HARGREAVES = "hargreaves"

_OBS_KINDS = ("tmean", "wind", "rs", "tmax", "tmin", "tdew")


def _is_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(float(value))
    )


def vapor_pressure_from_dewpoint(tdew):
    """Actual vapour pressure from a measured dew point [kPa].

    Implements FAO-56 eq. 14 (``ea = 0.6108 * exp(17.27 * Tdew /
    (Tdew + 237.3))``) through the existing :func:`pyet.calc_e0` formula,
    i.e. the station calibration口径 turning a previous-day dew point into
    the vapour pressure required by the primary method.
    """
    return calc_e0(tdew)


@dataclass
class ObservationStore:
    """Append-only raw observations for one station.

    A missing key (or a withdrawn value) means the raw item was never
    received; NaN is never silently treated as a measurement.
    """

    tmean: dict = field(default_factory=dict)
    wind: dict = field(default_factory=dict)
    rs: dict = field(default_factory=dict)
    tmax: dict = field(default_factory=dict)
    tmin: dict = field(default_factory=dict)
    tdew: dict = field(default_factory=dict)

    @classmethod
    def from_series(cls, **series):
        """Build a store from pandas.Series indexed by a DatetimeIndex.

        Only the known observation kinds are consumed; series may cover days
        outside the report window (e.g. the previous day's dew point).
        """
        store = cls()
        for kind, values in series.items():
            if kind not in _OBS_KINDS or values is None:
                continue
            for day, value in values.items():
                if _is_number(value):
                    getattr(store, kind)[Timestamp(day).normalize()] = float(value)
        return store

    def get(self, kind, day):
        return getattr(self, kind).get(Timestamp(day).normalize())

    def submit(self, kind, day, value):
        """Register (or correct) a raw observation."""
        if kind not in _OBS_KINDS:
            raise KeyError(f"Unknown observation kind: {kind}")
        if not _is_number(value):
            raise ValueError(f"{kind} for {day} must be a finite number")
        getattr(self, kind)[Timestamp(day).normalize()] = float(value)

    def withdraw(self, kind, day):
        """Remove a previously submitted observation (late item revoked)."""
        if kind not in _OBS_KINDS:
            raise KeyError(f"Unknown observation kind: {kind}")
        getattr(self, kind).pop(Timestamp(day).normalize(), None)


@dataclass(frozen=True)
class PolicyVersion:
    """A signed, station-specific fallback policy and parameter set.

    Parameters
    ----------
    version:
        Issued identifier of this policy/parameter version.
    primary / fallback:
        Method names selected at each tier.
    effective_from:
        First day (inclusive) the version applies to; ``None`` applies from
        the beginning of the record.
    primary_params / fallback_params:
        Calibration parameters forwarded verbatim to the pyet method, so the
        parameter provenance of each value is explicit.
    sealed:
        Signed ("盖章") versions are never modified in place.
    """

    version: str
    primary: str = PM_FAO56
    fallback: str = HARGREAVES
    effective_from: Timestamp | None = None
    primary_params: dict = field(default_factory=dict)
    fallback_params: dict = field(default_factory=dict)
    sealed: bool = True

    def __post_init__(self):
        if self.effective_from is not None:
            object.__setattr__(
                self, "effective_from", Timestamp(self.effective_from).normalize()
            )


class PolicyRegistry:
    """Ordered collection of issued policy versions for a station."""

    def __init__(self):
        self._policies = []

    def add(self, policy):
        if any(p.version == policy.version for p in self._policies):
            raise ValueError(f"Policy version {policy.version} already issued")
        self._policies.append(policy)
        return policy

    def policy_for(self, day):
        """Latest issued version effective on ``day`` (sealed versions only)."""
        day = Timestamp(day).normalize()
        selected = None
        for policy in self._policies:
            if not policy.sealed:
                continue
            if policy.effective_from is None or policy.effective_from <= day:
                selected = policy
        if selected is None:
            raise LookupError(f"No sealed policy version applies on {day.date()}")
        return selected


@dataclass
class DailyRecord:
    """Provenance and result for one day under one report version."""

    day: Timestamp
    value: float | None
    tier: str
    method: str | None
    policy_version: str | None
    rule_version: str | None
    params: dict
    observations: dict
    primary_blockers: list
    missing: list
    carried_from: str | None = None
    station_lat: float | None = None
    station_elevation: float | None = None

    @property
    def publishable(self):
        return self.value is not None


def recompute_record(record):
    """Recalculate a sealed value from its recorded inputs only.

    The calculation does not touch the live observation store or policy
    registry: only the raw observations, calibration parameters, station
    geometry and rule version frozen into ``record`` are used, so any stamped
    daily value can be reproduced from what was in force at the time.
    Returns ``None`` for days that were not publishable.
    """
    if record.rule_version != RULE_VERSION:
        raise ValueError(
            f"Record was sealed under {record.rule_version!r}; this engine "
            f"implements {RULE_VERSION!r}, so it cannot replay older rules."
        )
    day = Timestamp(record.day).normalize()
    obs = record.observations
    if record.tier == PRIMARY:
        value = pm_fao56(
            Series([obs["tmean"]], index=[day]),
            Series([obs["wind"]], index=[day]),
            rs=Series([obs["rs"]], index=[day]),
            elevation=record.station_elevation,
            lat=record.station_lat,
            ea=Series([obs["ea_from_dewpoint"]], index=[day]),
            **record.params,
        ).iloc[0]
    elif record.tier == FALLBACK:
        value = hargreaves(
            Series([obs["tmean"]], index=[day]),
            Series([obs["tmax"]], index=[day]),
            Series([obs["tmin"]], index=[day]),
            record.station_lat,
            **record.params,
        ).iloc[0]
    else:
        return None
    return float(value)


class IrrigationReportEngine:
    """Computes and archives immutable, versioned daily PET values."""

    def __init__(self, station_id, observations, registry, lat, elevation, report_days):
        self.station_id = station_id
        self.observations = observations
        self.registry = registry
        self.lat = lat
        self.elevation = elevation
        self.report_days = [Timestamp(day).normalize() for day in report_days]
        self.versions = {}
        self.version_meta = {}

    # -- selection ---------------------------------------------------------

    def evaluate(self, day):
        """Select a method and calculate one day from the current state.

        The returned :class:`DailyRecord` is not archived; call
        :meth:`issue` to seal it into a report version.
        """
        day = Timestamp(day).normalize()
        policy = self.registry.policy_for(day)
        prev_day = day - DateOffset(days=1)

        tmean = self.observations.get("tmean", day)
        wind = self.observations.get("wind", day)
        rs = self.observations.get("rs", day)
        tdew_prev = self.observations.get("tdew", prev_day)

        blockers = []
        if tmean is None:
            blockers.append("tmean")
        if wind is None:
            blockers.append("wind")
        if rs is None:
            blockers.append("rs")
        if tdew_prev is None:
            blockers.append(f"tdew@{prev_day.date()}")

        if not blockers:
            if policy.primary != PM_FAO56:
                raise NotImplementedError(
                    f"Primary method {policy.primary!r} is not wired to the rules"
                )
            ea = vapor_pressure_from_dewpoint(tdew_prev)
            value = pm_fao56(
                Series([tmean], index=[day]),
                Series([wind], index=[day]),
                rs=Series([rs], index=[day]),
                elevation=self.elevation,
                lat=self.lat,
                ea=Series([ea], index=[day]),
                **policy.primary_params,
            ).iloc[0]
            return DailyRecord(
                day=day,
                value=float(value),
                tier=PRIMARY,
                method=PM_FAO56,
                policy_version=policy.version,
                rule_version=RULE_VERSION,
                params=dict(policy.primary_params),
                observations={
                    "tmean": tmean,
                    "wind": wind,
                    "rs": rs,
                    f"tdew@{prev_day.date()}": tdew_prev,
                    "ea_from_dewpoint": float(ea),
                },
                primary_blockers=[],
                missing=[],
                station_lat=self.lat,
                station_elevation=self.elevation,
            )

        tmax = self.observations.get("tmax", day)
        tmin = self.observations.get("tmin", day)
        fallback_missing = []
        if tmean is None:
            fallback_missing.append("tmean")
        if tmax is None:
            fallback_missing.append("tmax")
        if tmin is None:
            fallback_missing.append("tmin")

        if not fallback_missing:
            if policy.fallback != HARGREAVES:
                raise NotImplementedError(
                    f"Fallback method {policy.fallback!r} is not wired to the rules"
                )
            value = hargreaves(
                Series([tmean], index=[day]),
                Series([tmax], index=[day]),
                Series([tmin], index=[day]),
                self.lat,
                **policy.fallback_params,
            ).iloc[0]
            return DailyRecord(
                day=day,
                value=float(value),
                tier=FALLBACK,
                method=HARGREAVES,
                policy_version=policy.version,
                rule_version=RULE_VERSION,
                params=dict(policy.fallback_params),
                observations={"tmean": tmean, "tmax": tmax, "tmin": tmin},
                primary_blockers=blockers,
                missing=[],
                station_lat=self.lat,
                station_elevation=self.elevation,
            )

        return DailyRecord(
            day=day,
            value=None,
            tier=MISSING,
            method=None,
            policy_version=policy.version,
            rule_version=RULE_VERSION,
            params={},
            observations={},
            primary_blockers=blockers,
            missing=fallback_missing,
            station_lat=self.lat,
            station_elevation=self.elevation,
        )

    # -- versioning --------------------------------------------------------

    @property
    def latest_version(self):
        return next(reversed(self.versions)) if self.versions else None

    def issue(self, version, days=None, reason=""):
        """Seal a new report version.

        Days in ``days`` are recomputed from the current observations and
        policies; every other day is carried over unchanged from the latest
        sealed version. Earlier versions remain untouched and queryable.
        """
        if version in self.versions:
            raise ValueError(f"Report version {version} already issued")
        if days:
            targets = {Timestamp(day).normalize() for day in days}
        else:
            targets = set(self.report_days)
        unknown = targets - set(self.report_days)
        if unknown:
            raise ValueError(f"Days outside the report window: {sorted(unknown)}")

        previous = self.versions.get(self.latest_version, {})
        records = {}
        recomputed, carried = [], []
        for day in self.report_days:
            if day in targets:
                records[day] = self.evaluate(day)
                recomputed.append(day)
            else:
                if day not in previous:
                    raise LookupError(
                        f"Cannot carry {day.date()}: no sealed value exists yet"
                    )
                records[day] = replace(previous[day], carried_from=self.latest_version)
                carried.append(day)
        self.versions[version] = records
        self.version_meta[version] = {
            "reason": reason,
            "recomputed": recomputed,
            "carried": carried,
        }
        return records

    def get(self, version, day):
        """Return a defensive copy of the sealed record of a day."""
        record = self.versions[version][Timestamp(day).normalize()]
        return replace(
            record,
            params=dict(record.params),
            observations=dict(record.observations),
            primary_blockers=list(record.primary_blockers),
            missing=list(record.missing),
        )

    def recompute(self, version, day):
        """Replay a sealed day's value from the record alone (no live state)."""
        return recompute_record(self.get(version, day))

    # -- change impact -----------------------------------------------------

    @staticmethod
    def _signature(record):
        value = None if record.value is None else round(record.value, 12)
        return (
            record.tier,
            record.method,
            record.policy_version,
            value,
            tuple(sorted(record.params.items())),
            tuple(sorted(record.observations.items())),
        )

    def _candidate_days(self, changed):
        """Days whose inputs may move when ``changed`` observations move."""
        candidates = set()
        for kind, days in changed.items():
            for day in days:
                day = Timestamp(day).normalize()
                # A dew point feeds the *following* day's primary method;
                # every other observation is consumed on its own day.
                candidates.add(day + DateOffset(days=1) if kind == "tdew" else day)
        return candidates & set(self.report_days)

    def affected_by_observations(self, changed):
        """Report days whose sealed value would change after an obs update.

        ``changed`` maps an observation kind to the days that were
        supplemented, corrected or withdrawn.
        """
        if self.latest_version is None:
            return sorted(self._candidate_days(changed))
        affected = []
        for day in self._candidate_days(changed):
            fresh = self.evaluate(day)
            sealed = self.versions[self.latest_version][day]
            if self._signature(fresh) != self._signature(sealed):
                affected.append(day)
        return sorted(affected)

    def affected_by_policy(self):
        """Report days affected by the currently registered policy versions."""
        if self.latest_version is None:
            return list(self.report_days)
        affected = []
        for day in self.report_days:
            fresh = self.evaluate(day)
            sealed = self.versions[self.latest_version][day]
            if self._signature(fresh) != self._signature(sealed):
                affected.append(day)
        return sorted(affected)
