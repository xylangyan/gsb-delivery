r"""Shift-handover reports for segmentations with calibration offsets.

This module implements the "shift report" (交工况报告) workflow.  The night
shift records a sampling table (e.g. pressure and flow rate, ordered in time)
in which a few cells are still waiting for calibration offsets.  Each offset
takes a *single* value across the whole table, and a calibration sheet
describes, for every alternative gear (档), a closed interval for each offset
plus optional linear relations between offsets.  Gears may be disjoint.

Given the allowed cut positions, a fixed number of segments and a minimum
number of samples per segment, candidate segmentations are compared through
the sum, over channels, of squared errors to the segment mean.  All candidate
segmentations are compared on the *same* completed table for a given offset
assignment.

The report covers the *whole* allowed range exactly (costs are quadratic
polynomials in the offsets, so the allowed range is decomposed into cells on
which the set of optimal segmentations is constant).  It tells, for every
allowed cut position:

- ``"decidable"``: the cut appears in every optimal segmentation of every
  feasible offset assignment -- it can be finalized (写定) right now;
- ``"pending"``: the cut appears in some but not all optimal segmentations --
  it has to wait for the night-shift measurements.  Evidence is provided:
  complete optimal segmentations with and without the cut, the offsets used
  and the exact, verifiable costs.  When both kinds of optimal segmentations
  coexist for a single offset assignment, a side-by-side evidence is given;
  otherwise the report states that the two outcomes only appear under
  different assignments;
- ``"never_optimal"``: the cut never enters any optimal segmentation.

An infeasible calibration sheet (no feasible offset assignment) and an
impossible segmentation (given the allowed positions and the minimum segment
length) are reported separately.  Tables whose readings are already fully
determined can still be segmented the usual way with
:meth:`ShiftReport.segment`.

Numbers are compared exactly.  Calibration values given as strings or
:class:`~decimal.Decimal` are parsed as exact decimals (``"0.1"`` is exactly
one tenth); floats are interpreted as their exact binary value.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from functools import cmp_to_key
from math import gcd, isqrt
from typing import Optional, Union

from ruptures.exceptions import BadSegmentationParameters, UnsupportedCalibrationError

__all__ = [
    "OffsetEffect",
    "CalibrationGear",
    "CalibrationSheet",
    "Evidence",
    "SideBySide",
    "PositionConclusion",
    "ShiftReport",
    "analyze_shift",
]

NumberLike = Union[int, float, str, Fraction, Decimal]

DECIDABLE = "decidable"
PENDING = "pending"
NEVER_OPTIMAL = "never_optimal"

STATUS_OK = "ok"
STATUS_NO_FEASIBLE_OFFSET = "no_feasible_offset"
STATUS_NOT_SEGMENTABLE = "not_segmentable"
STATUS_NO_FEASIBLE_OFFSET_AND_NOT_SEGMENTABLE = (
    "no_feasible_offset_and_not_segmentable"
)


def _to_fraction(value) -> Fraction:
    """Convert a number to :class:`Fraction` without rounding."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise TypeError("boolean values are not valid numbers here")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(value)
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, str):
        return Fraction(value.strip())
    if hasattr(value, "item"):  # numpy scalars and the like
        return _to_fraction(value.item())
    raise TypeError(f"cannot interpret {value!r} as an exact number")


def _sgn(value: int) -> int:
    return (value > 0) - (value < 0)


def _sign_terms(terms) -> int:
    """Exact sign of a sum of terms ``coeff * sqrt(d)``.

    ``terms`` is an iterable of ``(coeff, d)`` integer pairs; ``d == 0``
    denotes the rational part.  At most two distinct non-zero radicands are
    supported (enough to compare two quadratic surds).
    """
    acc = {}
    for coeff, rad in terms:
        if coeff == 0:
            continue
        if rad < 0:
            raise ValueError("negative radicand")
        if rad:
            root = isqrt(rad)
            if root * root == rad:
                coeff, rad = coeff * root, 0
        acc[rad] = acc.get(rad, 0) + coeff
    rational = acc.get(0, 0)
    surds = [(rad, coeff) for rad, coeff in acc.items() if rad and coeff]
    if not surds:
        return _sgn(rational)
    if len(surds) == 1:
        (rad, coeff_b) = surds[0]
        if rational == 0:
            return _sgn(coeff_b)
        if rational * coeff_b > 0:
            return _sgn(rational)
        cmp = _sgn(rational * rational - coeff_b * coeff_b * rad)
        return _sgn(rational) * cmp
    if len(surds) == 2:
        (rad1, coeff_b), (rad2, coeff_c) = surds
        # sign of E = coeff_b*sqrt(rad1) + coeff_c*sqrt(rad2)
        if coeff_b * coeff_c > 0:
            sign_e = _sgn(coeff_b)
        else:
            cmp = _sgn(coeff_b * coeff_b * rad1 - coeff_c * coeff_c * rad2)
            sign_e = cmp if coeff_b > 0 else -cmp
        if rational == 0:
            return sign_e
        if sign_e == 0:
            return _sgn(rational)
        if rational * sign_e > 0:
            return sign_e
        # rational and E have opposite signs: compare their squares
        # E**2 = coeff_b**2*rad1 + coeff_c**2*rad2 + 2*coeff_b*coeff_c*sqrt(rad1*rad2)
        cmp2 = _sign_terms(
            [
                (rational * rational - coeff_b * coeff_b * rad1 - coeff_c * coeff_c * rad2, 0),
                (-2 * coeff_b * coeff_c, rad1 * rad2),
            ]
        )
        return cmp2 if rational > 0 else -cmp2
    raise ValueError("cannot handle more than two distinct radicands")


class QuadSurd:
    """Exact number of the form ``(p + q * sqrt(d)) / r``.

    Used to represent critical offset values (roots of quadratic equations
    with rational coefficients) and the costs evaluated at those values.
    """

    __slots__ = ("p", "q", "d", "r")

    def __init__(self, p: int, q: int = 0, d: int = 0, r: int = 1):
        p, q, d, r = int(p), int(q), int(d), int(r)
        if d < 0:
            raise ValueError("negative radicand")
        if r == 0:
            raise ZeroDivisionError("QuadSurd with zero denominator")
        if q == 0:
            d = 0
        elif d == 0:
            q = 0
        if d:
            root = isqrt(d)
            if root * root == d:
                p, q, d = p + q * root, 0, 0
        if r < 0:
            p, q, r = -p, -q, -r
        common = gcd(gcd(abs(p), abs(q)), r)
        if common > 1:
            p, q, r = p // common, q // common, r // common
        self.p, self.q, self.d, self.r = p, q, d, r

    @classmethod
    def from_fraction(cls, value: Fraction) -> "QuadSurd":
        return cls(value.numerator, 0, 0, value.denominator)

    @classmethod
    def from_affine(cls, u: Fraction, v: Fraction, base: "QuadSurd") -> "QuadSurd":
        """Return ``u + v * base`` as a :class:`QuadSurd`."""
        f1 = u * base.r + v * base.p
        f2 = v * base.q
        lcm = f1.denominator * f2.denominator // gcd(f1.denominator, f2.denominator)
        return cls(int(f1 * lcm), int(f2 * lcm), base.d, base.r * lcm)

    @property
    def is_rational(self) -> bool:
        return self.q == 0

    def to_fraction(self) -> Fraction:
        if self.q != 0:
            raise ValueError(f"{self} is not rational")
        return Fraction(self.p, self.r)

    def compare(self, other) -> int:
        if isinstance(other, QuadSurd):
            pass
        elif isinstance(other, (int, Fraction)):
            other = QuadSurd.from_fraction(Fraction(other))
        else:
            return NotImplemented
        return _sign_terms(
            [
                (self.p * other.r - other.p * self.r, 0),
                (self.q * other.r, self.d),
                (-other.q * self.r, other.d),
            ]
        )

    def __eq__(self, other):
        if isinstance(other, (QuadSurd, int, Fraction)):
            return self.compare(other) == 0
        return NotImplemented

    def __lt__(self, other):
        cmp = self.compare(other)
        if cmp is NotImplemented:
            return NotImplemented
        return cmp < 0

    def __le__(self, other):
        cmp = self.compare(other)
        if cmp is NotImplemented:
            return NotImplemented
        return cmp <= 0

    def __gt__(self, other):
        cmp = self.compare(other)
        if cmp is NotImplemented:
            return NotImplemented
        return cmp > 0

    def __ge__(self, other):
        cmp = self.compare(other)
        if cmp is NotImplemented:
            return NotImplemented
        return cmp >= 0

    __hash__ = None  # exact equality does not come with a cheap hash

    def __float__(self) -> float:
        return (self.p + self.q * math.sqrt(self.d)) / self.r

    def __repr__(self):
        if self.q == 0:
            return str(Fraction(self.p, self.r))
        sign = "+" if self.q >= 0 else "-"
        body = f"{self.p} {sign} {abs(self.q)}*sqrt({self.d})"
        if self.r != 1:
            body = f"({body})/{self.r}"
        return f"{body} (~{float(self):.6g})"


def _floor_scaled(surd: QuadSurd, scale: int) -> int:
    """Exact value of ``floor(surd * scale)`` for a positive integer scale."""
    p, q, d, r = surd.p * scale, surd.q * scale, surd.d, surd.r
    if q == 0:
        return p // r

    def diff_sign(m: int) -> int:
        # sign of surd*scale - m
        return _sign_terms([(p - m * r, 0), (q, d)])

    approx = math.floor((p + q * math.sqrt(d)) / r)
    while diff_sign(approx) < 0:
        approx -= 1
    while diff_sign(approx + 1) >= 0:
        approx += 1
    return approx


def _rational_between(lo: QuadSurd, hi: QuadSurd) -> Fraction:
    """A rational number strictly between two distinct QuadSurds."""
    scale = 1
    while True:
        floor_lo = _floor_scaled(lo, scale)
        floor_hi = _floor_scaled(hi, scale)
        candidate = Fraction(floor_lo + 1, scale)
        if floor_hi >= floor_lo + 2 or (
            floor_hi == floor_lo + 1 and hi.compare(candidate) > 0
        ):
            return candidate
        scale *= 2


def _quadratic_roots(a: Fraction, b: Fraction, c: Fraction):
    """Exact roots of ``a*t**2 + b*t + c = 0``.

    Returns a list of ``(root, alpha, beta)`` where ``root`` is a
    :class:`QuadSurd` and ``alpha``, ``beta`` are fractions such that
    ``root**2 = alpha*root + beta`` (``None`` for rational roots).
    """
    if a == 0:
        if b == 0:
            return []
        return [(QuadSurd.from_fraction(-c / b), None, None)]
    disc = b * b - 4 * a * c
    if disc < 0:
        return []
    if disc == 0:
        return [(QuadSurd.from_fraction(-b / (2 * a)), None, None)]
    alpha, beta = -b / a, -c / a
    num, den = disc.numerator, disc.denominator
    # sqrt(disc) = sqrt(num*den) / den
    f1 = -b * den
    f2 = 2 * a * den
    lcm = f1.denominator * f2.denominator // gcd(f1.denominator, f2.denominator)
    n1 = int(f1 * lcm)
    n2 = int(f2 * lcm)
    rad = lcm * lcm * num * den
    return [
        (QuadSurd(n1, 1, rad, n2), alpha, beta),
        (QuadSurd(n1, -1, rad, n2), alpha, beta),
    ]


@dataclass(frozen=True)
class OffsetEffect:
    """One cell of the table affected by a calibration offset.

    The completed reading is ``base + multiplier * offset_value``.  The same
    offset takes a single value across the whole table.
    """

    offset: str
    row: int
    channel: int
    multiplier: NumberLike = 1

    def __post_init__(self):
        object.__setattr__(self, "multiplier", _to_fraction(self.multiplier))
        object.__setattr__(self, "row", int(self.row))
        object.__setattr__(self, "channel", int(self.channel))


@dataclass(frozen=True)
class CalibrationGear:
    """One alternative gear (档) of a calibration sheet.

    Args:
        intervals: mapping ``offset -> (low, high)`` closed bounds.  A bound
            may be ``None`` (unbounded).  Offsets missing from the mapping are
            unbounded in this gear.
        relations: optional linear relations between offsets, each given as
            ``(coefficients, rhs)`` meaning ``sum(coefficients[k] * k) == rhs``.
        label: free-form label for traceability.
    """

    intervals: dict = field(default_factory=dict)
    relations: tuple = ()
    label: Optional[str] = None

    def __post_init__(self):
        norm_intervals = {}
        for name, bounds in self.intervals.items():
            lo, hi = bounds
            norm_intervals[name] = (
                None if lo is None else _to_fraction(lo),
                None if hi is None else _to_fraction(hi),
            )
        object.__setattr__(self, "intervals", norm_intervals)
        norm_relations = tuple(
            (
                {name: _to_fraction(coeff) for name, coeff in coeffs.items()},
                _to_fraction(rhs),
            )
            for coeffs, rhs in self.relations
        )
        object.__setattr__(self, "relations", norm_relations)


class CalibrationSheet:
    """A calibration sheet: a list of alternative gears (档).

    The whole table uses a single gear; gears may leave gaps (断档) between
    them.  Keep a sheet object around to re-check (复核) an earlier report:
    analysing the same sheet again yields the same conclusions and evidence.
    """

    def __init__(self, gears, label: Optional[str] = None):
        gears = list(gears)
        if not gears:
            raise ValueError("a calibration sheet needs at least one gear")
        self.gears = gears
        self.label = label

    def __repr__(self):
        label = f", label={self.label!r}" if self.label else ""
        return f"CalibrationSheet({self.gears!r}{label})"


def _solve_linear_system(relations, variables):
    """Solve a linear system over the rationals.

    Returns ``(particular, basis, free_variables)`` where the solution set is
    ``particular + span(basis)`` (vectors aligned with ``variables``), or
    ``None`` when the system is inconsistent.
    """
    n_vars = len(variables)
    index = {name: i for i, name in enumerate(variables)}
    rows = []
    for coeffs, rhs in relations:
        row = [Fraction(0)] * (n_vars + 1)
        for name, coeff in coeffs.items():
            if name not in index:
                raise ValueError(f"linear relation mentions unknown offset {name!r}")
            row[index[name]] += coeff
        row[-1] = rhs
        rows.append(row)
    pivot_cols = []
    rank = 0
    for col in range(n_vars):
        pivot = next((i for i in range(rank, len(rows)) if rows[i][col] != 0), None)
        if pivot is None:
            continue
        rows[rank], rows[pivot] = rows[pivot], rows[rank]
        pivot_value = rows[rank][col]
        rows[rank] = [entry / pivot_value for entry in rows[rank]]
        for i in range(len(rows)):
            if i != rank and rows[i][col] != 0:
                factor = rows[i][col]
                rows[i] = [a - factor * b for a, b in zip(rows[i], rows[rank])]
        pivot_cols.append(col)
        rank += 1
    for row in rows[rank:]:
        if row[-1] != 0:
            return None
    free_cols = [col for col in range(n_vars) if col not in pivot_cols]
    particular = [Fraction(0)] * n_vars
    for row, col in zip(rows, pivot_cols):
        particular[col] = row[-1]
    basis = []
    for free_col in free_cols:
        vector = [Fraction(0)] * n_vars
        vector[free_col] = Fraction(1)
        for row, col in zip(rows, pivot_cols):
            vector[col] = -row[free_col]
        basis.append(vector)
    free_variables = [variables[col] for col in free_cols]
    return particular, basis, free_variables


@dataclass
class _GearPlan:
    """Feasible set of one gear, reduced to at most one free variable."""

    gear_index: int
    particular: dict  # offset -> Fraction (value when the free variable is 0)
    direction: dict  # offset -> Fraction (coefficient of the free variable)
    lo: Optional[Fraction]  # bounds on the free variable (None = unbounded)
    hi: Optional[Fraction]


def _prepare_gear(gear_index, gear: CalibrationGear, offsets) -> Optional[_GearPlan]:
    """Reduce one gear to a one-dimensional feasible interval.

    Returns ``None`` when the gear admits no feasible assignment.
    """
    solution = _solve_linear_system(gear.relations, offsets)
    if solution is None:
        return None
    particular, basis, free_variables = solution
    if len(free_variables) > 1:
        raise UnsupportedCalibrationError(
            "the calibration sheet leaves more than one free offset "
            f"({', '.join(free_variables)}); exact coverage of the allowed "
            "range is only supported when the intervals and linear relations "
            "pin all but one offset"
        )
    particular = dict(zip(offsets, particular))
    if not free_variables:
        for name in offsets:
            lo, hi = gear.intervals.get(name, (None, None))
            value = particular[name]
            if lo is not None and value < lo:
                return None
            if hi is not None and value > hi:
                return None
        return _GearPlan(gear_index, particular, {name: Fraction(0) for name in offsets}, Fraction(0), Fraction(0))
    direction = dict(zip(offsets, basis[0]))
    lo_bound, hi_bound = None, None
    for name in offsets:
        coeff = direction[name]
        lo, hi = gear.intervals.get(name, (None, None))
        if coeff == 0:
            value = particular[name]
            if lo is not None and value < lo:
                return None
            if hi is not None and value > hi:
                return None
            continue
        if lo is not None:
            bound = (lo - particular[name]) / coeff
            if coeff > 0:
                lo_bound = bound if lo_bound is None else max(lo_bound, bound)
            else:
                hi_bound = bound if hi_bound is None else min(hi_bound, bound)
        if hi is not None:
            bound = (hi - particular[name]) / coeff
            if coeff > 0:
                hi_bound = bound if hi_bound is None else min(hi_bound, bound)
            else:
                lo_bound = bound if lo_bound is None else max(lo_bound, bound)
    if lo_bound is not None and hi_bound is not None and lo_bound > hi_bound:
        return None
    return _GearPlan(gear_index, particular, direction, lo_bound, hi_bound)


class _PrefixSums:
    """Prefix sums of the base table and of the offset multipliers."""

    def __init__(self, samples, effects, offsets):
        self.n_samples = len(samples)
        self.n_channels = len(samples[0]) if samples else 0
        self.offsets = list(offsets)
        # per-cell multipliers: {(row, channel): {offset: Fraction}}
        self.multipliers = {}
        for effect in effects:
            cell = self.multipliers.setdefault((effect.row, effect.channel), {})
            cell[effect.offset] = cell.get(effect.offset, Fraction(0)) + effect.multiplier
        pairs = [
            (self.offsets[i], self.offsets[j])
            for i in range(len(self.offsets))
            for j in range(i, len(self.offsets))
        ]
        self.base1, self.base2 = [], []
        self.mult1 = {name: [] for name in self.offsets}
        self.cross1 = {name: [] for name in self.offsets}
        self.mult2 = {pair: [] for pair in pairs}
        for channel in range(self.n_channels):
            acc_base1 = acc_base2 = Fraction(0)
            acc_mult1 = {name: Fraction(0) for name in self.offsets}
            acc_cross1 = {name: Fraction(0) for name in self.offsets}
            acc_mult2 = {pair: Fraction(0) for pair in pairs}
            col_base1, col_base2 = [acc_base1], [acc_base2]
            col_mult1 = {name: [acc_mult1[name]] for name in self.offsets}
            col_cross1 = {name: [acc_cross1[name]] for name in self.offsets}
            col_mult2 = {pair: [acc_mult2[pair]] for pair in pairs}
            for row in range(self.n_samples):
                base = samples[row][channel]
                mults = self.multipliers.get((row, channel), {})
                acc_base1 += base
                acc_base2 += base * base
                for name in self.offsets:
                    mult = mults.get(name, Fraction(0))
                    acc_mult1[name] += mult
                    acc_cross1[name] += base * mult
                for name_i, name_j in pairs:
                    acc_mult2[(name_i, name_j)] += mults.get(name_i, Fraction(0)) * mults.get(
                        name_j, Fraction(0)
                    )
                col_base1.append(acc_base1)
                col_base2.append(acc_base2)
                for name in self.offsets:
                    col_mult1[name].append(acc_mult1[name])
                    col_cross1[name].append(acc_cross1[name])
                for pair in pairs:
                    col_mult2[pair].append(acc_mult2[pair])
            self.base1.append(col_base1)
            self.base2.append(col_base2)
            for name in self.offsets:
                self.mult1[name].append(col_mult1[name])
                self.cross1[name].append(col_cross1[name])
            for pair in pairs:
                self.mult2[pair].append(col_mult2[pair])

    def segment_polynomial(self, start: int, end: int, plan: _GearPlan):
        """Quadratic cost polynomial of ``signal[start:end]``.

        Returns ``(A, B, C)`` fractions such that the segment cost is
        ``A*t**2 + B*t + C`` where ``t`` is the plan's free variable.
        """
        length = end - start
        total_a = total_b = total_c = Fraction(0)
        offsets = self.offsets
        pairs = list(self.mult2)
        for channel in range(self.n_channels):
            sum_x = self.base1[channel][end] - self.base1[channel][start]
            sum_xx = self.base2[channel][end] - self.base2[channel][start]
            sum_m = Fraction(0)
            sum_mm = Fraction(0)
            sum_xm = Fraction(0)
            for name in offsets:
                delta_u = self.mult1[name][channel][end] - self.mult1[name][channel][start]
                delta_v = self.cross1[name][channel][end] - self.cross1[name][channel][start]
                particular, direction = plan.particular[name], plan.direction[name]
                sum_x += particular * delta_u
                sum_xx += 2 * particular * delta_v
                sum_m += direction * delta_u
                sum_xm += direction * delta_v
            for name_i, name_j in pairs:
                delta_w = self.mult2[(name_i, name_j)][channel][end] - self.mult2[(name_i, name_j)][
                    channel
                ][start]
                pi, pj = plan.particular[name_i], plan.particular[name_j]
                di, dj = plan.direction[name_i], plan.direction[name_j]
                if name_i == name_j:
                    sum_xx += pi * pj * delta_w
                    sum_mm += di * dj * delta_w
                    sum_xm += pi * dj * delta_w
                else:
                    sum_xx += 2 * pi * pj * delta_w
                    sum_mm += 2 * di * dj * delta_w
                    sum_xm += (pi * dj + pj * di) * delta_w
            total_a += sum_mm - sum_m * sum_m / length
            total_b += 2 * (sum_xm - sum_x * sum_m / length)
            total_c += sum_xx - sum_x * sum_x / length
        return total_a, total_b, total_c

    def segment_cost(self, start: int, end: int) -> Fraction:
        """Plain sum of squared errors to the segment mean (all channels)."""
        length = end - start
        total = Fraction(0)
        for channel in range(self.n_channels):
            sum_x = self.base1[channel][end] - self.base1[channel][start]
            sum_xx = self.base2[channel][end] - self.base2[channel][start]
            total += sum_xx - sum_x * sum_x / length
        return total


def _enumerate_segmentations(positions, n_samples, n_segments, min_size, max_segmentations):
    """All cut sets: ``n_segments - 1`` cuts among ``positions``, gaps >= min_size."""
    if n_segments < 1:
        raise BadSegmentationParameters("n_segments must be at least 1")
    if n_segments == 1:
        return [()] if n_samples >= min_size else []
    positions = sorted(positions)
    result = []

    def recurse(start_index, previous, cuts_left, acc):
        if cuts_left == 0:
            if n_samples - previous >= min_size:
                result.append(tuple(acc))
                if len(result) > max_segmentations:
                    raise BadSegmentationParameters(
                        "too many candidate segmentations for the exact "
                        f"analysis (more than {max_segmentations}); restrict "
                        "the allowed cut positions or raise max_segmentations"
                    )
            return
        for index in range(start_index, len(positions)):
            cut = positions[index]
            if cut - previous < min_size:
                continue
            if n_samples - cut < cuts_left * min_size:
                break
            acc.append(cut)
            recurse(index + 1, cut, cuts_left - 1, acc)
            acc.pop()

    recurse(0, 0, n_segments - 1, [])
    return result


@dataclass
class _Region:
    """One cell of a gear's feasible range with a constant optimal set."""

    tau: QuadSurd  # representative value of the free variable
    optset: list  # indices of the optimal segmentations
    cost: QuadSurd


def _optimal_at_rational(polys, value: Fraction):
    costs = [a * value * value + b * value + c for a, b, c in polys]
    best = min(costs)
    return [i for i, cost in enumerate(costs) if cost == best], QuadSurd.from_fraction(best)


def _optimal_at_surd(polys, surd: QuadSurd, alpha: Fraction, beta: Fraction):
    costs = [
        QuadSurd.from_affine(a * beta + c, a * alpha + b, surd) for a, b, c in polys
    ]
    best = min(costs, key=cmp_to_key(lambda x, y: x.compare(y)))
    return [i for i, cost in enumerate(costs) if cost == best], best


def _analyze_plan(polys, lo: Optional[Fraction], hi: Optional[Fraction]):
    """Decompose the feasible interval into regions of constant optimal set."""
    if lo is not None and hi is not None and lo == hi:
        # single feasible point: no cell to sweep, skip the pairwise roots
        optset, cost = _optimal_at_rational(polys, lo)
        return [_Region(QuadSurd.from_fraction(lo), optset, cost)]
    lo_surd = QuadSurd.from_fraction(lo) if lo is not None else None
    hi_surd = QuadSurd.from_fraction(hi) if hi is not None else None
    critical = []
    if lo_surd is not None:
        critical.append((lo_surd, None, None))
    if hi_surd is not None and hi_surd != lo_surd:
        critical.append((hi_surd, None, None))
    for i in range(len(polys)):
        a1, b1, c1 = polys[i]
        for j in range(i + 1, len(polys)):
            a2, b2, c2 = polys[j]
            da, db, dc = a1 - a2, b1 - b2, c1 - c2
            if da == 0 and db == 0:
                continue
            for root, alpha, beta in _quadratic_roots(da, db, dc):
                if lo_surd is not None and root < lo_surd:
                    continue
                if hi_surd is not None and root > hi_surd:
                    continue
                critical.append((root, alpha, beta))
    critical.sort(key=cmp_to_key(lambda left, right: left[0].compare(right[0])))
    points = []
    for entry in critical:
        if not points or points[-1][0] != entry[0]:
            points.append(entry)

    regions = []

    def add_point(surd, alpha, beta):
        if surd.is_rational:
            optset, cost = _optimal_at_rational(polys, surd.to_fraction())
        else:
            optset, cost = _optimal_at_surd(polys, surd, alpha, beta)
        regions.append(_Region(surd, optset, cost))

    def add_cell(lower, upper):
        if lower is None and upper is None:
            sample = Fraction(0)
        elif lower is None:
            sample = Fraction(_floor_scaled(upper, 1) - 1)
        elif upper is None:
            sample = Fraction(_floor_scaled(lower, 1) + 1)
        else:
            sample = _rational_between(lower, upper)
        optset, cost = _optimal_at_rational(polys, sample)
        regions.append(_Region(QuadSurd.from_fraction(sample), optset, cost))

    if not points:
        add_cell(None, None)
        return regions
    if lo_surd is None:
        add_cell(None, points[0][0])
    for index, (surd, alpha, beta) in enumerate(points):
        add_point(surd, alpha, beta)
        if index + 1 < len(points):
            add_cell(surd, points[index + 1][0])
    if hi_surd is None:
        add_cell(points[-1][0], None)
    return regions


@dataclass(frozen=True)
class Evidence:
    """One verifiable record: an optimal segmentation under one assignment.

    Attributes:
        gear_index: which gear (档) of the calibration sheet was used.
        offsets: the offset assignment (exact values).
        segmentation: the complete optimal segmentation (cut positions).
        cost: the exact optimal cost; recompute it with
            :meth:`ShiftReport.evaluate` to double-check (可核对的代价).
    """

    gear_index: int
    offsets: dict
    segmentation: tuple
    cost: QuadSurd

    def offsets_as_float(self) -> dict:
        return {name: float(value) for name, value in self.offsets.items()}


@dataclass(frozen=True)
class SideBySide:
    """Two kinds of optimal segmentations tied under a single assignment."""

    gear_index: int
    offsets: dict
    cost: QuadSurd
    segmentations_with: list
    segmentations_without: list

    def offsets_as_float(self) -> dict:
        return {name: float(value) for name, value in self.offsets.items()}


@dataclass
class PositionConclusion:
    """Conclusion for one allowed cut position."""

    position: int
    verdict: str  # DECIDABLE, PENDING or NEVER_OPTIMAL
    evidence_with: Optional[Evidence] = None
    evidence_without: Optional[Evidence] = None
    side_by_side: Optional[SideBySide] = None

    @property
    def same_assignment_possible(self) -> bool:
        """True when both kinds of optimal segmentations coexist for one
        offset assignment; False means they only appear under different
        supplementary measurements."""
        return self.side_by_side is not None


class ShiftReport:
    """Result of :func:`analyze_shift`: a shift-handover report (交工况报告)."""

    def __init__(
        self,
        samples,
        effects,
        allowed_positions,
        n_segments,
        min_size,
        calibration,
        segmentable,
        calibration_feasible,
        gear_intervals,
        conclusions,
        prefix,
    ):
        self.n_samples = len(samples)
        self.n_segments = n_segments
        self.min_size = min_size
        self.allowed_positions = tuple(allowed_positions)
        self.calibration = calibration
        self.segmentable = segmentable
        self.calibration_feasible = calibration_feasible
        self.gear_intervals = gear_intervals
        self.conclusions = conclusions
        self._samples = samples
        self._effects = list(effects)
        self._prefix = prefix

    @property
    def status(self) -> str:
        if self.segmentable and self.calibration_feasible:
            return STATUS_OK
        if not self.segmentable and not self.calibration_feasible:
            return STATUS_NO_FEASIBLE_OFFSET_AND_NOT_SEGMENTABLE
        if not self.segmentable:
            return STATUS_NOT_SEGMENTABLE
        return STATUS_NO_FEASIBLE_OFFSET

    def conclusion(self, position: int) -> PositionConclusion:
        """Conclusion for one allowed cut position (any candidate point can
        be queried, including those that never entered an optimal
        segmentation)."""
        return self.conclusions[position]

    def positions(self, verdict: str) -> list:
        return sorted(pos for pos, concl in self.conclusions.items() if concl.verdict == verdict)

    def decidable_positions(self) -> list:
        """Cut positions that can be finalized (写定) right now."""
        return self.positions(DECIDABLE)

    def pending_positions(self) -> list:
        """Cut positions that must wait for the night-shift measurements."""
        return self.positions(PENDING)

    def never_optimal_positions(self) -> list:
        """Candidate cut positions that never entered an optimal segmentation."""
        return self.positions(NEVER_OPTIMAL)

    def _completed_samples(self, offsets):
        offsets = offsets or {}
        values = {name: _to_fraction(value) for name, value in offsets.items()}
        missing = {e.offset for e in self._effects} - set(values)
        if missing:
            raise ValueError(f"missing offset values for: {sorted(missing)}")
        samples = [list(row) for row in self._samples]
        for effect in self._effects:
            samples[effect.row][effect.channel] += effect.multiplier * values[effect.offset]
        return samples

    def evaluate(self, bkps, offsets=None) -> Fraction:
        """Exact cost of a segmentation of the completed table.

        Args:
            bkps: segment end indices, the last one being the number of
                samples (ruptures convention).
            offsets: offset values for the cells still waiting for
                calibration; omit when the table is fully determined.

        Returns:
            the exact sum, over channels, of squared errors to the segment
            means.
        """
        bkps = [int(bkp) for bkp in bkps]
        if not bkps or bkps[-1] != self.n_samples or bkps != sorted(bkps):
            raise BadSegmentationParameters(f"invalid breakpoints {bkps}")
        prefix = _PrefixSums(self._completed_samples(offsets), [], [])
        start = 0
        total = Fraction(0)
        for end in bkps:
            total += prefix.segment_cost(start, end)
            start = end
        return total

    def segment(self, offsets=None) -> list:
        """Optimal segmentation of a fully determined table (usual way).

        Solves the same dynamic program as :class:`ruptures.Dynp` (sum of
        squared errors to the segment means), restricted to the allowed cut
        positions, the fixed number of segments and the minimum segment
        length.  Returns the breakpoints (segment ends, the last one being
        the number of samples).
        """
        prefix = _PrefixSums(self._completed_samples(offsets), [], [])
        bounds = [0] + sorted(self.allowed_positions) + [self.n_samples]
        n_bounds = len(bounds)
        infinity = None
        dp = [[infinity] * n_bounds for _ in range(self.n_segments + 1)]
        parent = [[None] * n_bounds for _ in range(self.n_segments + 1)]
        dp[0][0] = Fraction(0)
        for n_seg in range(1, self.n_segments + 1):
            for j in range(1, n_bounds):
                for i in range(j):
                    if bounds[j] - bounds[i] < self.min_size:
                        continue
                    previous = dp[n_seg - 1][i]
                    if previous is None:
                        continue
                    candidate = previous + prefix.segment_cost(bounds[i], bounds[j])
                    if dp[n_seg][j] is None or candidate < dp[n_seg][j]:
                        dp[n_seg][j] = candidate
                        parent[n_seg][j] = i
        if dp[self.n_segments][n_bounds - 1] is None:
            raise BadSegmentationParameters(
                "no segmentation satisfies the allowed positions, the number "
                "of segments and the minimum segment length"
            )
        bkps = []
        n_seg, j = self.n_segments, n_bounds - 1
        while n_seg > 0:
            bkps.append(bounds[j])
            j = parent[n_seg][j]
            n_seg -= 1
        return sorted(bkps)

    def __repr__(self):
        if self.status != STATUS_OK:
            return f"ShiftReport(status={self.status!r})"
        return (
            f"ShiftReport(status='ok', decidable={self.decidable_positions()}, "
            f"pending={self.pending_positions()}, "
            f"never_optimal={self.never_optimal_positions()})"
        )


def _parse_samples(samples):
    if hasattr(samples, "tolist"):
        samples = samples.tolist()
    rows = [list(row) if isinstance(row, (list, tuple)) else [row] for row in samples]
    if not rows:
        raise ValueError("the sampling table is empty")
    n_channels = len(rows[0])
    if any(len(row) != n_channels for row in rows):
        raise ValueError("all rows of the sampling table must have the same length")
    return [[_to_fraction(value) for value in row] for row in rows]


def analyze_shift(
    samples,
    offset_effects=(),
    allowed_positions=None,
    n_segments: int = 2,
    min_size: int = 2,
    calibration: Optional[CalibrationSheet] = None,
    max_segmentations: int = 1024,
) -> ShiftReport:
    """Build a shift-handover report (交工况报告) for a sampling table.

    Args:
        samples: the time-ordered sampling table, one row per reading, one
            column per channel (e.g. pressure and flow rate).
        offset_effects: iterable of :class:`OffsetEffect` (or
            ``(offset, row, channel, multiplier)`` tuples) describing which
            cells receive which calibration offsets.
        allowed_positions: cut positions that are allowed (a cut "after the
            i-th reading" is position ``i``); defaults to every position.
        n_segments: fixed number of segments.
        min_size: minimum number of samples per segment.
        calibration: the :class:`CalibrationSheet`; required when offsets are
            declared.  Pass an older sheet again to re-check (复核) the
            conclusions and evidence of that version.
        max_segmentations: safety cap on the number of candidate
            segmentations examined by the exact analysis.

    Returns:
        a :class:`ShiftReport`.  Its ``status`` is ``"ok"``,
        ``"no_feasible_offset"`` (the calibration sheet admits no feasible
        assignment), ``"not_segmentable"`` (no segmentation satisfies the
        allowed positions and the minimum segment length) or a combination of
        the latter two.
    """
    samples = _parse_samples(samples)
    n_samples = len(samples)
    n_channels = len(samples[0])
    effects = [
        effect if isinstance(effect, OffsetEffect) else OffsetEffect(*effect)
        for effect in offset_effects
    ]
    for effect in effects:
        if not 0 <= effect.row < n_samples or not 0 <= effect.channel < n_channels:
            raise ValueError(f"offset effect {effect} points outside the table")
    offsets = sorted({effect.offset for effect in effects})
    if allowed_positions is None:
        allowed_positions = list(range(1, n_samples))
    allowed_positions = sorted({int(pos) for pos in allowed_positions})
    for pos in allowed_positions:
        if not 1 <= pos < n_samples:
            raise ValueError(f"cut position {pos} is outside the table")
    if offsets and calibration is None:
        raise ValueError("a calibration sheet is required when offsets are declared")
    if min_size < 1:
        raise BadSegmentationParameters("min_size must be at least 1")

    segmentations = _enumerate_segmentations(
        allowed_positions, n_samples, n_segments, min_size, max_segmentations
    )
    segmentable = len(segmentations) > 0

    # Reduce every gear to its feasible interval; None marks infeasible gears.
    if offsets:
        gear_plans = [
            _prepare_gear(gear_index, gear, offsets)
            for gear_index, gear in enumerate(calibration.gears)
        ]
    else:
        gear_plans = [
            _GearPlan(
                0,
                {name: Fraction(0) for name in offsets},
                {name: Fraction(0) for name in offsets},
                Fraction(0),
                Fraction(0),
            )
        ]
    calibration_feasible = any(plan is not None for plan in gear_plans)
    gear_intervals = [
        None if plan is None else (plan.lo, plan.hi) for plan in gear_plans
    ]

    prefix = _PrefixSums(samples, effects, offsets)
    conclusions = {pos: PositionConclusion(pos, NEVER_OPTIMAL) for pos in allowed_positions}
    regions = []
    if segmentable and calibration_feasible:
        for plan in gear_plans:
            if plan is None:
                continue
            polys = []
            for cuts in segmentations:
                total_a = total_b = total_c = Fraction(0)
                bounds = (0,) + cuts + (n_samples,)
                for start, end in zip(bounds, bounds[1:]):
                    a, b, c = prefix.segment_polynomial(start, end, plan)
                    total_a += a
                    total_b += b
                    total_c += c
                polys.append((total_a, total_b, total_c))
            for region in _analyze_plan(polys, plan.lo, plan.hi):
                regions.append((plan, region))

    seen_with = {pos: False for pos in allowed_positions}
    seen_without = {pos: False for pos in allowed_positions}
    for plan, region in regions:
        region_offsets = {
            name: QuadSurd.from_affine(plan.particular[name], plan.direction[name], region.tau)
            for name in offsets
        }
        optset = region.optset
        for pos in allowed_positions:
            with_pos = [i for i in optset if pos in segmentations[i]]
            without_pos = [i for i in optset if pos not in segmentations[i]]
            conclusion = conclusions[pos]
            if with_pos:
                seen_with[pos] = True
                if conclusion.evidence_with is None:
                    conclusion.evidence_with = Evidence(
                        plan.gear_index,
                        region_offsets,
                        segmentations[with_pos[0]],
                        region.cost,
                    )
            if without_pos:
                seen_without[pos] = True
                if conclusion.evidence_without is None:
                    conclusion.evidence_without = Evidence(
                        plan.gear_index,
                        region_offsets,
                        segmentations[without_pos[0]],
                        region.cost,
                    )
            if with_pos and without_pos and conclusion.side_by_side is None:
                conclusion.side_by_side = SideBySide(
                    plan.gear_index,
                    region_offsets,
                    region.cost,
                    [segmentations[i] for i in with_pos],
                    [segmentations[i] for i in without_pos],
                )
    for pos in allowed_positions:
        conclusion = conclusions[pos]
        if not seen_with[pos]:
            conclusion.verdict = NEVER_OPTIMAL
        elif seen_without[pos]:
            conclusion.verdict = PENDING
        else:
            conclusion.verdict = DECIDABLE

    return ShiftReport(
        samples,
        effects,
        allowed_positions,
        n_segments,
        min_size,
        calibration,
        segmentable,
        calibration_feasible,
        gear_intervals,
        conclusions,
        prefix,
    )
