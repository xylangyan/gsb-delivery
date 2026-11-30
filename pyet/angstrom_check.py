"""Offline cross-check of archived shortwave net radiation totals.

The archive only keeps the total net shortwave radiation :math:`R_{ns}` for
complete archive periods (e.g. months) together with the daily sunshine
records. The two Angstrom coefficients that were originally used to derive
incoming solar radiation are not stored. This module does **not** estimate or
select a single pair of coefficients. Instead it keeps the premise that one
common pair of Angstrom coefficients
(:math:`a_s`, :math:`b_s`) applies to every day and derives, purely from the
archived period totals and the permitted coefficient ranges, the full set of
coefficient pairs that can jointly satisfy all accepted period totals.

Daily radiation follows the same equations used elsewhere in pyet
(:cite:t:`allen_crop_1998`, equations 35 and 38):

.. math::

    R_s = \\left(a_s + b_s \\frac{n}{N}\\right) R_a

    R_{ns} = (1 - \\alpha) R_s

For a single day the net shortwave radiation is therefore linear in the
coefficients,

.. math::

    R_{ns, d} = P_d a_s + Q_d b_s,

with :math:`P_d = (1-\\alpha_d) R_{a,d}` and
:math:`Q_d = (1-\\alpha_d) R_{a,d}\\, n_d / N_d`. An archived period total is
the same linear expression summed over its days, so each accepted total with
bounds :math:`[L, U]` defines a strip of half-plane constraints on
:math:`(a_s, b_s)`. The jointly feasible parameter set is the intersection of
the coefficient box with all strips and is an (possibly empty) convex polygon.

A day on which any formula input is missing cannot contribute to a complete
period total; such periods are reported as incomplete and are not used as
constraints. A recorded sunshine duration of zero is a valid observation and
is processed with the regular formula, it is not treated as missing.
"""

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .meteo_utils import extraterrestrial_r

# Tolerance [MJ m-2] when comparing linear totals against archived bounds.
_TOL = 1e-9


def _clip_polygon(polygon, grad_a, grad_b, bound, side):
    """Clip a convex polygon against one linear half-plane.

    The half-plane is ``grad_a * as + grad_b * bs <= bound`` when
    ``side == "upper"`` and ``>= bound`` when ``side == "lower"``.
    """
    if not polygon:
        return polygon

    def inside(point):
        value = grad_a * point[0] + grad_b * point[1]
        if side == "upper":
            return value <= bound + _TOL
        return value >= bound - _TOL

    def intersect(start, end):
        start_value = grad_a * start[0] + grad_b * start[1]
        end_value = grad_a * end[0] + grad_b * end[1]
        ratio = (bound - start_value) / (end_value - start_value)
        return (
            start[0] + ratio * (end[0] - start[0]),
            start[1] + ratio * (end[1] - start[1]),
        )

    clipped = []
    start = polygon[-1]
    start_inside = inside(start)
    for end in polygon:
        end_inside = inside(end)
        if end_inside:
            if not start_inside:
                clipped.append(intersect(start, end))
            clipped.append(end)
        elif start_inside:
            clipped.append(intersect(start, end))
        start = end
        start_inside = end_inside
    return _deduplicate(clipped)


def _deduplicate(polygon):
    """Drop repeated vertices produced by clipping."""
    unique = []
    for point in polygon:
        if not unique or abs(point[0] - unique[-1][0]) > _TOL or abs(
            point[1] - unique[-1][1]
        ) > _TOL:
            unique.append(point)
    if (
        len(unique) > 1
        and abs(unique[0][0] - unique[-1][0]) <= _TOL
        and abs(unique[0][1] - unique[-1][1]) <= _TOL
    ):
        unique.pop()
    return unique


def _box_polygon(as_bounds, bs_bounds):
    as_lo, as_hi = as_bounds
    bs_lo, bs_hi = bs_bounds
    if as_hi < as_lo or bs_hi < bs_lo:
        raise ValueError("Coefficient bounds must be given as (lower, upper).")
    return [
        (as_lo, bs_lo),
        (as_hi, bs_lo),
        (as_hi, bs_hi),
        (as_lo, bs_hi),
    ]


@dataclass
class PeriodTerms:
    """Linear coefficients of one archive period in (as, bs) space."""

    label: object
    days: pd.DatetimeIndex
    p: float
    q: float
    lower: float
    upper: float
    standalone_feasible: bool
    total_min: float | None = None
    total_max: float | None = None
    min_pair: tuple[float, float] | None = None
    max_pair: tuple[float, float] | None = None


@dataclass
class IncompletePeriod:
    """A period that cannot be used as a complete total constraint."""

    label: object
    missing: dict = field(default_factory=dict)
    usable_days: pd.DatetimeIndex = None


@dataclass
class AngstromResult:
    """Result of the offline Angstrom cross-check.

    Attributes
    ----------
    feasible: bool
        True if at least one coefficient pair satisfies every accepted period
        total within the permitted coefficient ranges.
    as_bounds, bs_bounds: tuple of float
        Permitted ranges of the two coefficients supplied by the caller.
    as_range, bs_range: tuple of float or None
        Smallest ranges covering the jointly feasible polygon. None when the
        feasible set is empty.
    vertices: list of tuple of float
        Vertices of the feasible convex polygon in ``(as, bs)`` space.
    periods: dict of PeriodTerms
        Every complete period, including the total extrema attained on the
        feasible polygon and the coefficient pairs at which they occur.
    incomplete_periods: dict of IncompletePeriod
        Periods rejected because at least one day misses a formula input, with
        the missing field names per date and the days that remain usable.
    conflicts: list of tuple
        Pairs of period labels whose total constraints have no common
        coefficient pair, even considered together with only the coefficient
        box.
    first_unsatisfied: str or None
        Label of the first constraint that empties the polygon while clipping,
        useful as a diagnostic when ``feasible`` is False.
    """

    feasible: bool
    as_bounds: tuple
    bs_bounds: tuple
    as_range: tuple | None
    bs_range: tuple | None
    vertices: list
    periods: dict
    incomplete_periods: dict
    conflicts: list
    first_unsatisfied: str | None

    @property
    def usable_periods(self):
        """Labels of the complete periods used as total constraints."""
        return list(self.periods.keys())


class AngstromChecker:
    """Cross-check archived shortwave totals against the Angstrom formula.

    Parameters
    ----------
    data: pandas.DataFrame
        Daily observations indexed by a ``pandas.DatetimeIndex``. Must contain
        the columns ``n`` (actual sunshine duration [hour]) and ``nn``
        (maximum possible sunshine duration / daylight hours [hour]). A
        column ``albedo`` [-] may be supplied per day, otherwise the scalar
        ``albedo`` argument is used. Missing (NaN) inputs invalidate the
        archive period containing that day; an observed ``n`` of zero is a
        valid value and is not missing.
    lat: float
        Station latitude [rad].
    albedo: float, optional
        Station surface albedo [-] used when ``data`` has no ``albedo``
        column.
    as_bounds: tuple of float
        Permitted (lower, upper) range of the Angstrom regression constant
        ``as``. There is no default; the approved range must be supplied.
    bs_bounds: tuple of float
        Permitted (lower, upper) range of the Angstrom coefficient ``bs``.
        There is no default; the approved range must be supplied.

    Notes
    -----
    The checker never selects a conventional coefficient pair and never
    modifies the archive. It only represents the parameter region that is
    compatible with the supplied totals and permitted coefficient ranges.
    """

    def __init__(self, data, lat, as_bounds, bs_bounds, albedo=0.23):
        if not isinstance(data.index, pd.DatetimeIndex):
            raise TypeError("data must be indexed by a pandas.DatetimeIndex.")
        if "n" not in data or "nn" not in data:
            raise KeyError("data must contain both 'n' and 'nn' columns.")
        if lat is None:
            raise ValueError("Station latitude [rad] is required.")
        self.data = data.sort_index()
        self.lat = lat
        self.albedo = albedo
        self.as_bounds = tuple(as_bounds)
        self.bs_bounds = tuple(bs_bounds)
        self._result = None
        self._day_terms = self._prepare_daily_terms()

    def _prepare_daily_terms(self):
        """Compute per-day P, Q and the missing formula inputs per day."""
        index = self.data.index
        ra = pd.Series(extraterrestrial_r(index, self.lat), index=index)
        if "albedo" in self.data:
            albedo = self.data["albedo"]
        else:
            albedo = pd.Series(self.albedo, index=index)
        ratio = self.data["n"] / self.data["nn"]
        factor = (1.0 - albedo) * ra
        terms = pd.DataFrame(index=index)
        terms["ra"] = ra
        terms["albedo"] = albedo
        terms["ratio"] = ratio
        terms["p"] = factor
        terms["q"] = factor * ratio
        required = ["n", "nn"]
        if "albedo" in self.data:
            required = required + ["albedo"]
        missing_fields = {}
        for day in index:
            day_missing = [
                name
                for name in required
                if not np.isfinite(self.data.loc[day, name])
            ]
            if not np.isfinite(ra.loc[day]):
                day_missing.append("extraterrestrial_r")
            if (
                np.isfinite(self.data.loc[day, "n"])
                and np.isfinite(self.data.loc[day, "nn"])
                and not np.isfinite(ratio.loc[day])
            ):
                day_missing.append("n_over_nn")
            if day_missing:
                missing_fields[day] = day_missing
        terms["missing"] = pd.Series(
            {day: True for day in missing_fields}, dtype=bool
        ).reindex(index, fill_value=False)
        terms["missing_fields"] = pd.Series(missing_fields, dtype=object).reindex(
            index
        )
        return terms

    def _period_terms(self, label, start, end, bounds):
        days = self.data.loc[start:end].index
        if len(days) == 0:
            raise KeyError(f"Period {label!r} contains no days in the data.")
        terms = self._day_terms.loc[days]
        missing = {
            day: list(terms.loc[day, "missing_fields"])
            for day in days
            if terms.loc[day, "missing"]
        }
        lower, upper = bounds
        if upper < lower:
            raise ValueError(f"Period {label!r} bounds must be (lower, upper).")
        if missing:
            usable = days.difference(pd.DatetimeIndex(list(missing.keys())))
            return None, IncompletePeriod(
                label=label, missing=missing, usable_days=usable
            )
        p = float(terms["p"].sum())
        q = float(terms["q"].sum())
        return (
            PeriodTerms(
                label=label,
                days=days,
                p=p,
                q=q,
                lower=float(lower),
                upper=float(upper),
                standalone_feasible=False,
            ),
            None,
        )

    def _build_polygon(self, periods):
        polygon = _box_polygon(self.as_bounds, self.bs_bounds)
        first_unsatisfied = None
        for period in periods:
            for grad_a, grad_b, bound, side, name in (
                (period.p, period.q, period.lower, "lower", f"{period.label}:lower"),
                (period.p, period.q, period.upper, "upper", f"{period.label}:upper"),
            ):
                polygon = _clip_polygon(polygon, grad_a, grad_b, bound, side)
                if not polygon and first_unsatisfied is None:
                    first_unsatisfied = name
                    break
        return polygon, first_unsatisfied

    def solve(self, periods, totals):
        """Compute the parameter region satisfying all complete period totals.

        Parameters
        ----------
        periods: dict
            Mapping of a period label to a ``(start, end)`` pair parseable by
            pandas, both endpoints inclusive.
        totals: dict
            Mapping of the same period labels to the accepted
            ``(lower, upper)`` total net shortwave radiation
            [MJ m-2 per period].

        Returns
        -------
        AngstromResult
        """
        complete = {}
        incomplete = {}
        for label, (start, end) in periods.items():
            if label not in totals:
                raise KeyError(f"Missing accepted total bounds for period {label!r}.")
            period, bad = self._period_terms(label, start, end, totals[label])
            if bad is not None:
                incomplete[label] = bad
            else:
                complete[label] = period

        for period in complete.values():
            polygon, _ = self._build_polygon([period])
            period.standalone_feasible = len(polygon) > 0

        polygon, first_unsatisfied = self._build_polygon(list(complete.values()))
        feasible = len(polygon) > 0

        conflicts = []
        labels = list(complete.keys())
        for i in range(len(labels)):
            for j in range(i + 1, len(labels)):
                pair_polygon, _ = self._build_polygon(
                    [complete[labels[i]], complete[labels[j]]]
                )
                if not pair_polygon:
                    conflicts.append((labels[i], labels[j]))

        if feasible:
            as_range = (
                min(point[0] for point in polygon),
                max(point[0] for point in polygon),
            )
            bs_range = (
                min(point[1] for point in polygon),
                max(point[1] for point in polygon),
            )
            for period in complete.values():
                values = [
                    (period.p * point[0] + period.q * point[1], point)
                    for point in polygon
                ]
                total_min, min_pair = min(values, key=lambda item: item[0])
                total_max, max_pair = max(values, key=lambda item: item[0])
                period.total_min = total_min
                period.total_max = total_max
                period.min_pair = min_pair
                period.max_pair = max_pair
        else:
            as_range = None
            bs_range = None

        result = AngstromResult(
            feasible=feasible,
            as_bounds=self.as_bounds,
            bs_bounds=self.bs_bounds,
            as_range=as_range,
            bs_range=bs_range,
            vertices=polygon,
            periods=complete,
            incomplete_periods=incomplete,
            conflicts=conflicts,
            first_unsatisfied=first_unsatisfied,
        )
        self._result = result
        return result

    def day_range(self, day):
        """Possible net shortwave radiation for one day.

        Parameters
        ----------
        day: object
            Date present in ``data``.

        Returns
        -------
        dict
            ``minimum`` and ``maximum`` radiation [MJ m-2 d-1] attainable on
            the feasible polygon, together with the ``as_pair`` and
            ``bs_pair`` coefficient pairs at which the two extrema occur.
        """
        if self._result is None or not self._result.feasible:
            raise ValueError("Run solve() with a feasible result first.")
        day = pd.Timestamp(day)
        terms = self._day_terms.loc[day]
        if terms["missing"]:
            raise ValueError(f"Day {day.date()} has missing formula inputs.")
        values = [
            (terms["p"] * point[0] + terms["q"] * point[1], point)
            for point in self._result.vertices
        ]
        minimum, min_pair = min(values, key=lambda item: item[0])
        maximum, max_pair = max(values, key=lambda item: item[0])
        return {
            "day": day,
            "minimum": minimum,
            "maximum": maximum,
            "min_pair": min_pair,
            "max_pair": max_pair,
        }

    def day_assessment(self, day, lower, upper):
        """Assess a day against a target band using only the parameter range.

        Parameters
        ----------
        day: object
            Date present in ``data``.
        lower, upper: float
            Accepted net shortwave radiation band [MJ m-2 d-1].

        Returns
        -------
        dict
            The day's possible range plus one of three statuses: ``within``
            (every feasible pair satisfies the band), ``outside`` (no
            feasible pair satisfies the band) or ``undecided`` (the band and
            the possible range overlap), so compliance can sometimes be
            settled without fixing the coefficients.
        """
        assessment = self.day_range(day)
        if (
            assessment["maximum"] < lower - _TOL
            or assessment["minimum"] > upper + _TOL
        ):
            status = "outside"
        elif (
            assessment["minimum"] >= lower - _TOL
            and assessment["maximum"] <= upper + _TOL
        ):
            status = "within"
        else:
            status = "undecided"
        assessment["status"] = status
        assessment["target_band"] = (float(lower), float(upper))
        return assessment
