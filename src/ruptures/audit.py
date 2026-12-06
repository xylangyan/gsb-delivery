"""Offline audit for the legacy Binseg condition report.

The production "condition report" (``工况快报``) segments integer-valued
samples with :class:`ruptures.detection.Binseg` (``model="l2"``) and a
shift-supplied penalty.  This module adds a read-only *offline review entry
point* that answers, for a closed interval of non-negative integer penalty
values:

1. For which penalties is the actual Binseg report still *one* global optimum
   of the penalised L2 segmentation problem (ties allowed)?
2. Which integer penalties make the report miss a strictly cheaper global
   segmentation?
3. A replayable globally cheaper witness (original sample positions and true
   segment costs) for any failing penalty.

The global candidate universe is the same grid the library can use: internal
cuts lie on the absolute ``jump`` grid (``jump, 2*jump, ...``) and every
segment has length at least the effective ``min_size`` (the one stored on the
fitted :class:`Binseg` instance, which already accounts for the cost's own
minimum).  Review accounting follows CostL2 exactly: each segment costs its
sum of squared deviations (kept as an exact :class:`~fractions.Fraction` for
integer samples), and every *real* breakpoint adds one penalty; the terminal
``n_samples`` marker returned by ``Binseg.predict`` is an end marker and is
never charged.

The expensive work is shared once per review: the Binseg fit (and its cached
``single_bkp`` gains) is recorded as a penalty-independent greedy chain, and
the exact per-breakpoint-count optimum costs ``D_k`` are produced by one
memoised-style dynamic program.  Penalty intervals are then derived from the
piecewise-linear cost lines without re-fitting Binseg for every integer.

The original :mod:`ruptures.detection.binseg` interface and jobs are untouched;
this module only reads them.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from typing import Any, Optional, Sequence

import numpy as np
from numpy.typing import NDArray

from ruptures.detection.binseg import Binseg
from ruptures.detection.dynp import Dynp
from ruptures.utils import pairwise

#: The worked example fixed by the archive review brief.
CANONICAL_SIGNAL: tuple[int, ...] = (0, 0, 10, 0, 0)
CANONICAL_MIN_SIZE = 1
CANONICAL_JUMP = 1
CANONICAL_PEN_LOW = 0
CANONICAL_PEN_HIGH = 50


# ---------------------------------------------------------------------------
# Input helpers and exact CostL2 arithmetic
# ---------------------------------------------------------------------------


def as_integer_samples(signal: Sequence[Any] | NDArray[Any]) -> list[int]:
    """Coerce a finite, integer-valued 1-D sample sequence to Python ints.

    The review is specified for finite integer samples ordered by original
    time.  Integer dtypes are accepted directly; floating arrays are accepted
    only when every value is finite and integral (e.g. ``[0.0, 10.0]``).
    """
    arr = np.asarray(signal)
    if arr.ndim != 1:
        raise ValueError(
            f"audit expects a 1-D sequence of integer samples, got shape {arr.shape}."
        )
    if arr.size == 0:
        raise ValueError("audit expects at least one sample.")
    if not np.all(np.isfinite(arr)):
        raise ValueError("audit expects finite samples (no NaN/inf).")

    samples: list[int] = []
    for value in arr:
        if isinstance(value, (int, np.integer)):
            samples.append(int(value))
        elif isinstance(value, (float, np.floating)):
            fvalue = float(value)
            if not math.isfinite(fvalue) or not fvalue.is_integer():
                raise ValueError(
                    f"audit only accepts integer-valued samples; got {value!r}."
                )
            samples.append(int(fvalue))
        else:
            raise ValueError(
                f"audit only accepts integer-valued samples; got {value!r} "
                f"of type {type(value).__name__}."
            )
    return samples


def build_prefix_sums(samples: Sequence[int]) -> tuple[list[int], list[int]]:
    """Return prefix sums of ``x`` and ``x**2`` (Python arbitrary ints)."""
    pref1 = [0]
    pref2 = [0]
    sum_x = 0
    sum_x2 = 0
    for value in samples:
        sum_x += value
        sum_x2 += value * value
        pref1.append(sum_x)
        pref2.append(sum_x2)
    return pref1, pref2


def exact_segment_cost(
    pref1: Sequence[int],
    pref2: Sequence[int],
    start: int,
    end: int,
) -> Fraction:
    """Exact CostL2 sum of squared deviations on ``signal[start:end]``.

    For segment length ``L``, ``S = sum x`` and ``Q = sum x**2``::

        SSD = sum (x - mean)^2 = Q - S**2 / L = (L*Q - S**2) / L

    which is exactly the rational number that ``CostL2.error`` approximates
    in floating point (``var(ddof=0) * L``).
    """
    length = end - start
    if length <= 0:
        raise ValueError(f"empty segment [{start}, {end}).")
    sum_x = pref1[end] - pref1[start]
    sum_x2 = pref2[end] - pref2[start]
    numerator = length * sum_x2 - sum_x * sum_x
    return Fraction(numerator, length)


def partition_exact_cost(
    pref1: Sequence[int],
    pref2: Sequence[int],
    cuts: Sequence[int],
    n_samples: int,
) -> Fraction:
    """Exact data cost of a partition given its real breakpoints."""
    boundaries = (0, *cuts, n_samples)
    total = Fraction(0)
    for start, end in pairwise(boundaries):
        total += exact_segment_cost(pref1, pref2, start, end)
    return total


def grid_cuts(n_samples: int, jump: int) -> tuple[int, ...]:
    """Admissible absolute jump-grid internal cut positions.

    Mirrors the positions that ``Binseg.single_bkp`` can ever select from the
    root segment (and hence from every grid-anchored child segment): positive
    multiples of ``jump`` strictly inside ``[0, n_samples)``.  The terminal
    ``n_samples`` marker is excluded.
    """
    if not isinstance(jump, (int, np.integer)) or jump < 1:
        raise ValueError(f"jump must be a positive integer, got {jump!r}.")
    return tuple(range(int(jump), n_samples, int(jump)))


def fraction_ceil(value: Fraction) -> int:
    """Ceiling of a non-negative :class:`Fraction` without float rounding."""
    return (value.numerator + value.denominator - 1) // value.denominator


# ---------------------------------------------------------------------------
# Result records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """One admissible cut candidate of a segment with its gain breakdown."""

    position: int
    exact_gain: Fraction
    float_gain: float
    left_cost: Fraction
    right_cost: Fraction
    left_float: float
    right_float: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "exact_gain": str(self.exact_gain),
            "exact_gain_float": float(self.exact_gain),
            "float_gain": self.float_gain,
            "left_cost": str(self.left_cost),
            "right_cost": str(self.right_cost),
            "left_float": self.left_float,
            "right_float": self.right_float,
        }


@dataclass(frozen=True)
class ChainStep:
    """One iteration of the real Binseg selection loop, recorded once."""

    order: int
    seg_start: int
    seg_end: int
    position: Optional[int]
    gain_raw: Any
    gain_float: float
    exact_gain: Optional[Fraction]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order": self.order,
            "segment": [self.seg_start, self.seg_end],
            "chosen_position": self.position,
            "float_gain": self.gain_float,
            "exact_gain": None if self.exact_gain is None else str(self.exact_gain),
        }


@dataclass(frozen=True)
class BinsegChain:
    """Penalty-independent greedy decision chain of the fitted Binseg.

    The chain is produced by driving the same cached
    :meth:`Binseg.single_bkp` calls and the same ``max`` selection as
    :meth:`Binseg._seg`, only recording every iteration instead of stopping.
    Replaying the strict library rule ``gain > pen`` yields exactly the
    breakpoints ``Binseg.predict(pen=pen)`` returns (the trailing ``n``
    marker is stripped here).
    """

    steps: tuple[ChainStep, ...]

    def outcome(self, pen: int, *, exact: bool = False) -> tuple[int, ...]:
        """Return the real (non-terminal) breakpoints for ``pen``.

        ``exact=False`` replays the native floating-point comparison used by
        the library.  ``exact=True`` replays with the hand-checkable rational
        gains, used to expose floating-rounding criticality.
        """
        cuts: list[int] = []
        for step in self.steps:
            if step.position is None:
                break
            if exact:
                gain = step.exact_gain
                if gain is None:
                    break
                accepted = gain > pen
            else:
                accepted = step.gain_raw > pen
            if not accepted:
                break
            cuts.append(step.position)
        return tuple(sorted(cuts))


@dataclass(frozen=True)
class BreakpointOption:
    """Best exact data cost for a fixed number of real breakpoints."""

    k: int
    exact_cost: Fraction
    cuts: tuple[int, ...]
    float_cost: float

    @property
    def line_intercept(self) -> Fraction:
        return self.exact_cost

    def line_total(self, pen: int) -> Fraction:
        return self.exact_cost + Fraction(self.k) * pen

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_breakpoints": self.k,
            "cut_positions": list(self.cuts),
            "data_cost_exact": str(self.exact_cost),
            "data_cost_decimal": float(self.exact_cost),
            "data_cost_float": self.float_cost,
            "penalty_term": self.k,
        }


@dataclass(frozen=True)
class SegmentBreakdown:
    start: int
    end: int
    values: list[int]
    exact_cost: Fraction
    float_cost: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "samples": self.values,
            "cost_exact": str(self.exact_cost),
            "cost_decimal": float(self.exact_cost),
            "cost_float": self.float_cost,
        }


@dataclass(frozen=True)
class Witness:
    """A replayable globally cheaper segmentation for one failing penalty."""

    penalty: int
    k: int
    cuts: tuple[int, ...]
    segments: tuple[SegmentBreakdown, ...]
    data_cost_exact: Fraction
    penalty_cost: Fraction
    total_exact: Fraction
    report_total_exact: Fraction
    saving_exact: Fraction
    replay_snippet: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "penalty": self.penalty,
            "n_breakpoints": self.k,
            "cut_positions": list(self.cuts),
            "segments": [seg.to_dict() for seg in self.segments],
            "data_cost_exact": str(self.data_cost_exact),
            "penalty_cost_exact": str(self.penalty_cost),
            "global_total_exact": str(self.total_exact),
            "report_total_exact": str(self.report_total_exact),
            "saving_exact": str(self.saving_exact),
            "replay": self.replay_snippet,
        }


@dataclass(frozen=True)
class PenaltyVerdict:
    penalty: int
    report_cuts: tuple[int, ...]
    report_data_cost: Fraction
    report_total: Fraction
    report_total_float: float
    global_k: int
    global_cuts: tuple[int, ...]
    global_data_cost: Fraction
    global_total: Fraction
    global_total_float: float
    passed: bool
    margin: Fraction
    tied_global_ks: tuple[int, ...]
    witness: Optional[Witness]

    def to_dict(self) -> dict[str, Any]:
        return {
            "penalty": self.penalty,
            "report_cut_positions": list(self.report_cuts),
            "report_n_breakpoints": len(self.report_cuts),
            "report_data_cost_exact": str(self.report_data_cost),
            "report_total_exact": str(self.report_total),
            "report_total_float": self.report_total_float,
            "global_n_breakpoints": self.global_k,
            "global_cut_positions": list(self.global_cuts),
            "global_data_cost_exact": str(self.global_data_cost),
            "global_total_exact": str(self.global_total),
            "global_total_float": self.global_total_float,
            "passed": self.passed,
            "margin_exact": str(self.margin),
            "tied_global_breakpoint_counts": list(self.tied_global_ks),
            "witness": None if self.witness is None else self.witness.to_dict(),
        }


@dataclass(frozen=True)
class IntInterval:
    """Inclusive integer penalty interval."""

    start: int
    end: int
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start, "end": self.end, "passes_report": self.passed}


@dataclass(frozen=True)
class DynpCheck:
    k: int
    dynp_bkps: Optional[list[int]]
    cuts: Optional[tuple[int, ...]]
    float_data_cost: Optional[float]
    exact_dk: str
    matches_exact_dk: Optional[bool]
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_breakpoints": self.k,
            "dynp_predict_bkps": self.dynp_bkps,
            "cut_positions": None if self.cuts is None else list(self.cuts),
            "dynp_data_cost_float": self.float_data_cost,
            "audit_dk_exact": self.exact_dk,
            "cost_matches": self.matches_exact_dk,
            "error": self.error,
        }


@dataclass
class RoundingReport:
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    critical_ambiguity: bool = False
    outcome_mismatch_penalties: list[int] = field(default_factory=list)
    integer_ties: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "notes": self.notes,
            "warnings": self.warnings,
            "critical_ambiguity": self.critical_ambiguity,
            "float_exact_outcome_mismatch_penalties": self.outcome_mismatch_penalties,
            "integer_cost_ties": self.integer_ties,
        }


# ---------------------------------------------------------------------------
# The review sheet
# ---------------------------------------------------------------------------


class AuditSheet:
    """Shared offline review computation for one signal and report parameters.

    Build once (one ``Binseg.fit`` plus one breakpoint-count DP); then query
    any integer penalty through :meth:`verdict` or obtain the whole pass/fail
    interval map through :meth:`intervals`.
    """

    def __init__(
        self,
        samples: list[int],
        min_size: int,
        jump: int,
        pen_low: int,
        pen_high: int,
        *,
        algo: Optional[Binseg] = None,
        chain: Optional[BinsegChain] = None,
        by_k: Optional[list[BreakpointOption]] = None,
        rounding: Optional[RoundingReport] = None,
    ) -> None:
        self.samples = samples
        self.n_samples = len(samples)
        self.min_size = min_size
        self.jump = jump
        self.pen_low = pen_low
        self.pen_high = pen_high
        self.pref1, self.pref2 = build_prefix_sums(samples)
        self.cuts = grid_cuts(self.n_samples, jump)
        self.algo = algo if algo is not None else self._build_algo()
        self.chain = (
            chain
            if chain is not None
            else record_binseg_chain(self.algo, self.n_samples, self.pref1, self.pref2)
        )
        self.by_k = (
            by_k
            if by_k is not None
            else compute_breakpoint_costs(
                self.samples,
                self.pref1,
                self.pref2,
                self.cuts,
                self.min_size,
                self.algo,
            )
        )
        self._rounding = rounding

    # -- construction -------------------------------------------------------

    @classmethod
    def build(
        cls,
        signal: Sequence[Any] | NDArray[Any],
        pen_low: int = 0,
        pen_high: int = 0,
        min_size: int = 2,
        jump: int = 5,
    ) -> "AuditSheet":
        """Validate inputs and run the shared one-time computations."""
        low, high = _validate_penalty_range(pen_low, pen_high)
        if not isinstance(min_size, (int, np.integer)) or min_size < 1:
            raise ValueError(f"min_size must be a positive integer, got {min_size!r}.")
        min_size = int(min_size)
        if not isinstance(jump, (int, np.integer)) or jump < 1:
            raise ValueError(f"jump must be a positive integer, got {jump!r}.")
        jump = int(jump)
        samples = as_integer_samples(signal)
        if min_size > len(samples):
            raise ValueError(
                f"min_size={min_size} exceeds n_samples={len(samples)}; the "
                "Binseg report cannot form even the root segment."
            )
        sheet = cls(
            samples=samples,
            min_size=min_size,
            jump=jump,
            pen_low=low,
            pen_high=high,
        )
        sheet._rounding = sheet.compute_rounding_report()
        return sheet

    def _build_algo(self) -> Binseg:
        signal_arr = np.asarray(self.samples, dtype=np.int64)
        algo = Binseg(model="l2", min_size=self.min_size, jump=self.jump)
        algo.fit(signal_arr)
        # Binseg raises min_size to the cost's own minimum (CostL2 -> 1);
        # keep the effective value used by the library for the global rules.
        self.min_size = int(algo.min_size)
        return algo

    # -- candidate tables (hand verification) -------------------------------

    def candidate_table(self, start: int, end: int) -> list[Candidate]:
        """All admissible cuts of ``[start, end)`` with exact/float gains.

        The floating gains are evaluated with the fitted report's own
        ``CostL2.error`` expression, so they are bit-identical to the gains
        inside :meth:`Binseg.single_bkp`.
        """
        segment_float = self.algo.cost.error(start, end)
        segment_exact = exact_segment_cost(self.pref1, self.pref2, start, end)
        rows: list[Candidate] = []
        for position in range(start, end, self.jump):
            if position - start >= self.min_size and end - position >= self.min_size:
                left_float = self.algo.cost.error(start, position)
                right_float = self.algo.cost.error(position, end)
                float_gain = segment_float - left_float - right_float
                left_exact = exact_segment_cost(self.pref1, self.pref2, start, position)
                right_exact = exact_segment_cost(self.pref1, self.pref2, position, end)
                exact_gain = segment_exact - left_exact - right_exact
                rows.append(
                    Candidate(
                        position=position,
                        exact_gain=exact_gain,
                        float_gain=float(float_gain),
                        left_cost=left_exact,
                        right_cost=right_exact,
                        left_float=float(left_float),
                        right_float=float(right_float),
                    )
                )
        return rows

    def root_candidate_table(self) -> list[Candidate]:
        return self.candidate_table(0, self.n_samples)

    def actual_first_cut(self) -> tuple[int, float]:
        """The real first cut selected by the fitted Binseg (root iteration)."""
        position, gain = self.algo.single_bkp(0, self.n_samples)
        return position, float(gain)

    # -- per-penalty queries -------------------------------------------------

    def verdict(self, pen: int) -> PenaltyVerdict:
        """Full review verdict for one non-negative integer penalty."""
        if isinstance(pen, bool) or not isinstance(pen, (int, np.integer)):
            raise ValueError(f"penalty must be an integer, got {pen!r}.")
        pen = int(pen)
        if pen < 0:
            raise ValueError(f"penalty must be non-negative, got {pen}.")

        report_cuts = self.chain.outcome(pen)
        report_data = partition_exact_cost(
            self.pref1, self.pref2, report_cuts, self.n_samples
        )
        report_total = report_data + Fraction(len(report_cuts)) * pen
        report_total_float = float(report_data) + len(report_cuts) * pen

        totals: list[tuple[BreakpointOption, Fraction]] = [
            (option, option.line_total(pen)) for option in self.by_k
        ]
        global_total = min(total for _, total in totals)
        tied_options = [option for option, total in totals if total == global_total]
        global_k = min(option.k for option in tied_options)
        global_option = next(option for option in tied_options if option.k == global_k)

        passed = report_total == global_total
        margin = report_total - global_total

        witness: Optional[Witness] = None
        if not passed:
            witness = self._build_witness(
                pen=pen,
                option=global_option,
                global_total=global_total,
                report_total=report_total,
            )

        global_total_float = global_option.float_cost + global_k * pen
        return PenaltyVerdict(
            penalty=pen,
            report_cuts=report_cuts,
            report_data_cost=report_data,
            report_total=report_total,
            report_total_float=report_total_float,
            global_k=global_k,
            global_cuts=global_option.cuts,
            global_data_cost=global_option.exact_cost,
            global_total=global_total,
            global_total_float=global_total_float,
            passed=passed,
            margin=margin,
            tied_global_ks=tuple(sorted(option.k for option in tied_options)),
            witness=witness,
        )

    def query(self, pen: int) -> PenaltyVerdict:
        """Alias for :meth:`verdict` (the per-penalty review query)."""
        return self.verdict(pen)

    def _build_witness(
        self,
        pen: int,
        option: BreakpointOption,
        global_total: Fraction,
        report_total: Fraction,
    ) -> Witness:
        boundaries = (0, *option.cuts, self.n_samples)
        segments: list[SegmentBreakdown] = []
        for start, end in pairwise(boundaries):
            segments.append(
                SegmentBreakdown(
                    start=start,
                    end=end,
                    values=list(self.samples[start:end]),
                    exact_cost=exact_segment_cost(self.pref1, self.pref2, start, end),
                    float_cost=float(self.algo.cost.error(start, end)),
                )
            )
        snippet = (
            "from ruptures import Dynp\\n"
            f"Dynp(model='l2', min_size={self.min_size}, jump={self.jump})"
            f".fit({self.samples!r}).predict(n_bkps={option.k})"
        )
        return Witness(
            penalty=pen,
            k=option.k,
            cuts=option.cuts,
            segments=tuple(segments),
            data_cost_exact=option.exact_cost,
            penalty_cost=Fraction(option.k) * pen,
            total_exact=global_total,
            report_total_exact=report_total,
            saving_exact=report_total - global_total,
            replay_snippet=snippet,
        )

    # -- intervals -----------------------------------------------------------

    def classification_atoms(self) -> list["ClassificationAtom"]:
        """Tile the integer domain into runs of constant pass/fail label.

        Run starts are all integer positions where either the report outcome
        can change (native float gain thresholds) or two global/report cost
        lines cross (rational crossovers, with exact integer ties isolated).
        """
        marks = {self.pen_low, self.pen_high + 1}

        # Report outcome change thresholds under the native float rule.
        for step in self.chain.steps:
            if step.position is None:
                continue
            threshold = math.ceil(step.gain_float)
            if self.pen_low < threshold <= self.pen_high:
                marks.add(threshold)

        # All cost lines that can enter the comparison: every global D_k line
        # plus every report-prefix outcome line recorded by the chain.
        lines: list[tuple[Fraction, int]] = [
            (option.exact_cost, option.k) for option in self.by_k
        ]
        seen_outcomes: set[tuple[int, ...]] = set()
        for prefix_len in range(len(self.chain.steps) + 1):
            # Prefix outcomes as the unconditional chain would produce them;
            # order matters only for the cut set, cost is partition-based.
            prefix_cuts = tuple(
                sorted(
                    step.position
                    for step in self.chain.steps[:prefix_len]
                    if step.position is not None
                )
            )
            if prefix_cuts in seen_outcomes:
                continue
            seen_outcomes.add(prefix_cuts)
            data_cost = partition_exact_cost(
                self.pref1, self.pref2, prefix_cuts, self.n_samples
            )
            lines.append((data_cost, len(prefix_cuts)))

        for i, (intercept_i, slope_i) in enumerate(lines):
            for intercept_j, slope_j in lines[i + 1 :]:
                if slope_i == slope_j:
                    continue
                crossover = (intercept_j - intercept_i) / (slope_i - slope_j)
                if crossover < 0:
                    continue
                ceiling = fraction_ceil(crossover)
                if self.pen_low < ceiling <= self.pen_high:
                    marks.add(ceiling)
                if (
                    crossover.denominator == 1
                    and self.pen_low < ceiling + 1 <= self.pen_high + 1
                ):
                    marks.add(ceiling + 1)

        ordered = sorted(marks)
        atoms: list[ClassificationAtom] = []
        for start_mark, end_mark in pairwise(ordered):
            start = start_mark
            end = min(end_mark - 1, self.pen_high)
            if start > end or start > self.pen_high:
                continue
            verdict = self.verdict(start)
            atoms.append(
                ClassificationAtom(
                    start=start,
                    end=end,
                    passed=verdict.passed,
                    report_k=len(verdict.report_cuts),
                    global_k=verdict.global_k,
                    verdict=verdict,
                )
            )
        return atoms

    def intervals(self, *, verify: bool = False) -> IntervalReport:
        """Maximal inclusive integer pass/fail intervals over the domain.

        ``verify`` additionally evaluates every integer (only for ranges of at
        most 5000 integers) and asserts the sweep matches brute force.
        """
        atoms = self.classification_atoms()
        intervals: list[IntInterval] = []
        for atom in atoms:
            if (
                intervals
                and intervals[-1].passed == atom.passed
                and intervals[-1].end + 1 == atom.start
            ):
                previous = intervals.pop()
                intervals.append(IntInterval(previous.start, atom.end, previous.passed))
            else:
                intervals.append(IntInterval(atom.start, atom.end, atom.passed))

        report = IntervalReport(
            low=self.pen_low,
            high=self.pen_high,
            intervals=tuple(intervals),
        )
        width = self.pen_high - self.pen_low + 1
        if verify and width <= 5000:
            brute = self.brute_force_intervals()
            if (list(report.pass_intervals), list(report.fail_intervals)) != (
                list(brute.pass_intervals),
                list(brute.fail_intervals),
            ):
                raise AssertionError(
                    "interval sweep disagrees with per-integer enumeration: "
                    f"sweep={report.pass_intervals}/{report.fail_intervals} "
                    f"brute={brute.pass_intervals}/{brute.fail_intervals}"
                )
        return report

    def brute_force_intervals(self) -> IntervalReport:
        """Evaluate :meth:`verdict` at every integer in the closed range."""
        intervals: list[IntInterval] = []
        for pen in range(self.pen_low, self.pen_high + 1):
            passed = self.verdict(pen).passed
            if (
                intervals
                and intervals[-1].passed == passed
                and intervals[-1].end + 1 == pen
            ):
                previous = intervals.pop()
                intervals.append(IntInterval(previous.start, pen, passed))
            else:
                intervals.append(IntInterval(pen, pen, passed))
        return IntervalReport(
            low=self.pen_low,
            high=self.pen_high,
            intervals=tuple(intervals),
        )

    def envelope_regions(self) -> list[dict[str, Any]]:
        """Group the integer domain by the set of globally optimal counts.

        Each row is an inclusive integer penalty run with the breakpoint
        counts ``k`` attaining ``min_k(D_k + k*P)`` (several at exact ties).
        Small ranges are scanned exactly; very wide ranges reuse the event
        atoms from the interval sweep.
        """
        width = self.pen_high - self.pen_low + 1
        if width <= 5000:
            regions: list[dict[str, Any]] = []
            for pen in range(self.pen_low, self.pen_high + 1):
                optimal_ks = list(self.verdict(pen).tied_global_ks)
                if (
                    regions
                    and regions[-1]["optimal_k"] == optimal_ks
                    and regions[-1]["end"] + 1 == pen
                ):
                    regions[-1]["end"] = pen
                else:
                    regions.append({"start": pen, "end": pen, "optimal_k": optimal_ks})
            return regions
        return [
            {
                "start": atom.start,
                "end": atom.end,
                "optimal_k": list(self.verdict(atom.start).tied_global_ks),
            }
            for atom in self.classification_atoms()
        ]

    # -- cross-checks --------------------------------------------------------

    def report_predict_crosscheck(
        self, penalties: Optional[Sequence[int]] = None
    ) -> list[dict[str, Any]]:
        """Compare chain replay with the real ``Binseg.predict`` per penalty."""
        if penalties is None:
            width = self.pen_high - self.pen_low + 1
            if width <= 5000:
                penalties = list(range(self.pen_low, self.pen_high + 1))
            else:
                boundaries = {self.pen_low, self.pen_high}
                for step in self.chain.steps:
                    if step.position is not None:
                        threshold = math.ceil(step.gain_float)
                        if self.pen_low <= threshold <= self.pen_high:
                            boundaries.update({threshold - 1, threshold})
                penalties = sorted(boundaries)
        mismatches: list[dict[str, Any]] = []
        for pen in penalties:
            predicted = tuple(
                sorted(
                    bkp
                    for bkp in self.algo.predict(pen=float(int(pen)))
                    if bkp != self.n_samples
                )
            )
            replayed = self.chain.outcome(int(pen))
            if predicted != replayed:
                mismatches.append(
                    {
                        "penalty": int(pen),
                        "predict_bkps": list(predicted),
                        "chain_bkps": list(replayed),
                    }
                )
        return mismatches

    def dynp_crosscheck(self) -> list[DynpCheck]:
        """Cross-check every ``D_k`` against the library's exact Dynp."""
        checks: list[DynpCheck] = []
        signal_arr = np.asarray(self.samples, dtype=np.int64)
        for option in self.by_k:
            try:
                dynp = Dynp(model="l2", min_size=self.min_size, jump=self.jump)
                dynp.fit(signal_arr)
                bkps = list(dynp.predict(n_bkps=option.k))
                cuts = tuple(bkp for bkp in bkps if bkp != self.n_samples)
                boundaries = (0, *cuts, self.n_samples)
                float_cost = sum(
                    float(dynp.cost.error(start, end))
                    for start, end in pairwise(boundaries)
                )
                exact_of_dynp = partition_exact_cost(
                    self.pref1, self.pref2, cuts, self.n_samples
                )
                matches = exact_of_dynp == option.exact_cost
                checks.append(
                    DynpCheck(
                        k=option.k,
                        dynp_bkps=bkps,
                        cuts=cuts,
                        float_data_cost=float_cost,
                        exact_dk=str(option.exact_cost),
                        matches_exact_dk=matches,
                    )
                )
            except Exception as exc:  # cross-check must not hide the sheet
                checks.append(
                    DynpCheck(
                        k=option.k,
                        dynp_bkps=None,
                        cuts=None,
                        float_data_cost=None,
                        exact_dk=str(option.exact_cost),
                        matches_exact_dk=None,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
        return checks

    def compute_rounding_report(self) -> RoundingReport:
        """Detect decisions/tie readings that native float rounding could change."""
        report = RoundingReport()

        # 1) Direct float-vs-exact replay over the queried integer domain.
        width = self.pen_high - self.pen_low + 1
        if width <= 20000:
            for pen in range(self.pen_low, self.pen_high + 1):
                if self.chain.outcome(pen, exact=False) != self.chain.outcome(
                    pen, exact=True
                ):
                    report.outcome_mismatch_penalties.append(pen)
        if report.outcome_mismatch_penalties:
            report.critical_ambiguity = True
            report.warnings.append(
                "Native float Binseg gains and exact rational L2 gains give "
                "different report breakpoints at penalties "
                f"{report.outcome_mismatch_penalties}; the interval verdict "
                "follows the native float report, while costs are accounted "
                "exactly."
            )

        # 2) First-cut symmetry tie and float tie behaviour.
        root_table = self.root_candidate_table()
        if root_table:
            top_exact = max(row.exact_gain for row in root_table)
            exact_tied = [row for row in root_table if row.exact_gain == top_exact]
            actual_pos, actual_gain = self.actual_first_cut()
            if len(exact_tied) > 1:
                positions = [row.position for row in exact_tied]
                float_gains = [row.float_gain for row in exact_tied]
                bits_equal = len({g for g in float_gains}) == 1
                report.notes.append(
                    "Root first-cut exact tie at positions "
                    f"{positions} with gain {top_exact}; native float gains "
                    f"bit-identical={bits_equal}; the library tuple "
                    "(gain, position) tie-break selects position "
                    f"{actual_pos} (float gain {actual_gain!r})."
                )
                if not bits_equal and actual_pos not in positions:
                    report.critical_ambiguity = True
                    report.warnings.append(
                        "The exact root tie is broken by native float rounding "
                        f"towards position {actual_pos}, which is not an exact "
                        f"top-tie position {positions}."
                    )
                elif not bits_equal:
                    report.warnings.append(
                        "The exact root tie has slightly different float gains; "
                        f"the report still selects {actual_pos}. Hand verification "
                        "should use the exact rational table."
                    )

        # 3) True global ties at integer penalties inside the domain.  The
        #    review passes whenever the report is one of several global
        #    optima, so only envelope-level ties are recorded -- not every
        #    pair of cost lines that happens to cross.
        tied_penalties: list[int] = []
        if width <= 20000:
            for pen in range(self.pen_low, self.pen_high + 1):
                if len(self.verdict(pen).tied_global_ks) > 1:
                    tied_penalties.append(pen)
        else:
            candidates = {self.pen_low, self.pen_high}
            lines = [(option.exact_cost, option.k) for option in self.by_k]
            for idx, (intercept_i, slope_i) in enumerate(lines):
                for intercept_j, slope_j in lines[idx + 1 :]:
                    if slope_i == slope_j:
                        continue
                    crossover = (intercept_j - intercept_i) / (slope_i - slope_j)
                    if (
                        crossover.denominator == 1
                        and self.pen_low <= int(crossover) <= self.pen_high
                    ):
                        candidates.add(int(crossover))
            tied_penalties = [
                pen
                for pen in sorted(candidates)
                if len(self.verdict(pen).tied_global_ks) > 1
            ]

        options_by_k = {option.k: option for option in self.by_k}
        for pen in tied_penalties:
            verdict = self.verdict(pen)
            tied_options = [options_by_k[k] for k in verdict.tied_global_ks]
            float_totals = [
                option.float_cost + option.k * pen for option in tied_options
            ]
            float_gap = max(float_totals) - min(float_totals)
            report.integer_ties.append(
                {
                    "penalty": pen,
                    "options": [
                        {
                            "k": option.k,
                            "cuts": list(option.cuts),
                            "float_total": float_total,
                        }
                        for option, float_total in zip(tied_options, float_totals)
                    ],
                    "float_totals_equal": float_gap == 0.0,
                    "float_gap": float_gap,
                }
            )
            if float_gap > 0.0 and float_gap <= 1e-9:
                report.warnings.append(
                    f"At integer penalty {pen} the exact global cost lines tie, "
                    f"but native float totals differ by {float_gap:.3e}; the "
                    "exact review treats every tied segmentation as optimal."
                )

        if not report.warnings:
            report.notes.append(
                "No native float-rounding critical ambiguity detected on the "
                "queried integer domain; interval boundaries are exact rational "
                "thresholds away from rounding-sensitive points."
            )
        return report

    def to_dict(self, *, include_verdicts: Optional[bool] = None) -> dict[str, Any]:
        width = self.pen_high - self.pen_low + 1
        if include_verdicts is None:
            include_verdicts = width <= 2000
        payload: dict[str, Any] = {
            "signal": list(self.samples),
            "n_samples": self.n_samples,
            "min_size": self.min_size,
            "jump": self.jump,
            "penalty_interval": [self.pen_low, self.pen_high],
            "admissible_grid_cuts": list(self.cuts),
            "cost_by_breakpoint_count": [option.to_dict() for option in self.by_k],
            "binseg_chain": [step.to_dict() for step in self.chain.steps],
            "root_candidate_table": [
                row.to_dict() for row in self.root_candidate_table()
            ],
            "envelope_regions": self.envelope_regions(),
            "rounding": (self._rounding or self.compute_rounding_report()).to_dict(),
        }
        if include_verdicts:
            payload["verdicts"] = [
                self.verdict(pen).to_dict()
                for pen in range(self.pen_low, self.pen_high + 1)
            ]
        return payload


@dataclass(frozen=True)
class ClassificationAtom:
    start: int
    end: int
    passed: bool
    report_k: int
    global_k: int
    verdict: PenaltyVerdict


@dataclass(frozen=True)
class IntervalReport:
    low: int
    high: int
    intervals: tuple[IntInterval, ...]

    @property
    def pass_intervals(self) -> list[tuple[int, int]]:
        return [(item.start, item.end) for item in self.intervals if item.passed]

    @property
    def fail_intervals(self) -> list[tuple[int, int]]:
        return [(item.start, item.end) for item in self.intervals if not item.passed]

    def label(self, pen: int) -> str:
        for item in self.intervals:
            if item.start <= pen <= item.end:
                return "pass" if item.passed else "fail"
        raise ValueError(f"penalty {pen} outside [{self.low}, {self.high}]")

    def to_dict(self) -> dict[str, Any]:
        return {
            "penalty_interval": [self.low, self.high],
            "pass_intervals": self.pass_intervals,
            "fail_intervals": self.fail_intervals,
            "intervals": [item.to_dict() for item in self.intervals],
        }


@dataclass
class AuditReport:
    sheet: AuditSheet
    intervals: IntervalReport
    rounding: RoundingReport
    dynp_checks: list[DynpCheck] = field(default_factory=list)
    predict_mismatches: list[dict[str, Any]] = field(default_factory=list)
    predict_checked: bool = True

    def query(self, pen: int) -> PenaltyVerdict:
        return self.sheet.verdict(pen)

    def to_dict(self, *, include_verdicts: Optional[bool] = None) -> dict[str, Any]:
        payload = self.sheet.to_dict(include_verdicts=include_verdicts)
        payload["interval_report"] = self.intervals.to_dict()
        payload["dynp_crosscheck"] = [check.to_dict() for check in self.dynp_checks]
        payload["report_predict_mismatches"] = self.predict_mismatches
        payload["report_predict_checked"] = self.predict_checked
        return payload


# ---------------------------------------------------------------------------
# Shared computation functions
# ---------------------------------------------------------------------------


def _validate_penalty_range(pen_low: int, pen_high: int) -> tuple[int, int]:
    if isinstance(pen_low, bool) or not isinstance(pen_low, (int, np.integer)):
        raise ValueError(f"penalty low must be an integer, got {pen_low!r}.")
    if isinstance(pen_high, bool) or not isinstance(pen_high, (int, np.integer)):
        raise ValueError(f"penalty high must be an integer, got {pen_high!r}.")
    low, high = int(pen_low), int(pen_high)
    if low < 0 or high < 0:
        raise ValueError("penalty interval bounds must be non-negative integers.")
    if low > high:
        raise ValueError(f"penalty range empty: low={low} > high={high}.")
    return low, high


def record_binseg_chain(
    algo: Binseg,
    n_samples: int,
    pref1: Sequence[int],
    pref2: Sequence[int],
) -> BinsegChain:
    """Record the penalty-independent selection chain of a fitted Binseg.

    Mirrors the loop in :meth:`Binseg._seg` exactly (same cached
    ``single_bkp`` calls, same ``max(..., key=gain)`` first-tie semantics) but
    keeps every iteration so that any penalty can be replayed without
    refitting.  Each recorded choice also carries its exact rational gain
    for hand verification and float-rounding checks.
    """
    steps: list[ChainStep] = []
    bkps = [n_samples]
    order = 0
    while True:
        order += 1
        if order > n_samples + 2:
            raise RuntimeError("Binseg chain did not terminate; refusing to loop.")
        segments = list(pairwise([0] + bkps))
        new_bkps = [algo.single_bkp(start, end) for start, end in segments]
        winner = max(
            ((start, end, result) for (start, end), result in zip(segments, new_bkps)),
            key=lambda item: item[2][1],
        )
        seg_start, seg_end, (position, gain) = winner
        exact_gain: Optional[Fraction] = None
        if position is not None:
            segment_exact = exact_segment_cost(pref1, pref2, seg_start, seg_end)
            left_exact = exact_segment_cost(pref1, pref2, seg_start, position)
            right_exact = exact_segment_cost(pref1, pref2, position, seg_end)
            exact_gain = segment_exact - left_exact - right_exact
        steps.append(
            ChainStep(
                order=order,
                seg_start=seg_start,
                seg_end=seg_end,
                position=position,
                gain_raw=gain,
                gain_float=float(gain),
                exact_gain=exact_gain,
            )
        )
        if position is None:
            break
        bkps.append(position)
        bkps.sort()
    return BinsegChain(steps=tuple(steps))


def compute_breakpoint_costs(
    samples: Sequence[int],
    pref1: Sequence[int],
    pref2: Sequence[int],
    cuts: Sequence[int],
    min_size: int,
    algo: Binseg,
) -> list[BreakpointOption]:
    """Exact per-breakpoint-count optimum ``D_k`` with backtracked witnesses.

    Dynamic programming over the admissible grid boundaries: ``dp[t][j]`` is
    the minimum exact CostL2 data cost to partition ``[0, bd[j])`` into ``t``
    segments.  Subproblems are shared across breakpoint counts.
    """
    n_samples = len(samples)
    boundaries = (0, *tuple(cuts), n_samples)
    n_boundaries = len(boundaries)

    # dp[t][j]: best cost for t segments ending at boundaries[j].
    dp: list[list[Optional[Fraction]]] = [
        [None] * n_boundaries for _ in range(n_boundaries + 1)
    ]
    back: list[list[int]] = [[-1] * n_boundaries for _ in range(n_boundaries + 1)]

    for j in range(n_boundaries):
        if boundaries[j] - boundaries[0] >= min_size:
            dp[1][j] = exact_segment_cost(pref1, pref2, 0, boundaries[j])

    options: list[BreakpointOption] = []
    for segment_count in range(1, n_boundaries + 1):
        if segment_count >= 2:
            for j in range(1, n_boundaries):
                end = boundaries[j]
                best_cost: Optional[Fraction] = None
                best_h = -1
                for h in range(j):
                    previous = dp[segment_count - 1][h]
                    if previous is None:
                        continue
                    if end - boundaries[h] < min_size:
                        continue
                    candidate = previous + exact_segment_cost(
                        pref1, pref2, boundaries[h], end
                    )
                    if best_cost is None or candidate < best_cost:
                        best_cost = candidate
                        best_h = h
                if best_cost is not None:
                    dp[segment_count][j] = best_cost
                    back[segment_count][j] = best_h

        final_cost = dp[segment_count][n_boundaries - 1]
        if final_cost is None:
            # No larger breakpoint count can become feasible afterwards.
            if segment_count >= 2:
                break
            continue

        cut_positions = _backtrack_cuts(
            back, segment_count, n_boundaries - 1, boundaries
        )
        float_cost = 0.0
        bounds = (0, *cut_positions, n_samples)
        for start, end in pairwise(bounds):
            float_cost += float(algo.cost.error(start, end))
        options.append(
            BreakpointOption(
                k=segment_count - 1,
                exact_cost=final_cost,
                cuts=cut_positions,
                float_cost=float_cost,
            )
        )
    return options


def _backtrack_cuts(
    back: Sequence[Sequence[int]],
    segment_count: int,
    end_index: int,
    boundaries: Sequence[int],
) -> tuple[int, ...]:
    path_endpoints = [boundaries[end_index]]
    t = segment_count
    j = end_index
    while t > 1:
        h = back[t][j]
        if h < 0:  # pragma: no cover - guarded by DP feasibility
            raise RuntimeError("broken DP backpointer")
        path_endpoints.append(boundaries[h])
        j = h
        t -= 1
    path_endpoints.append(boundaries[0])
    path_endpoints.reverse()
    return tuple(path_endpoints[1:-1])


def enumerate_partitions_by_k(
    samples: Sequence[int],
    min_size: int,
    jump: int,
    k: int,
) -> list[tuple[int, ...]]:
    """Brute-force enumerate all feasible k-cut grid partitions (short samples).

    Useful as an independent oracle for the DP and for tie audits.
    """
    n_samples = len(samples)
    cuts = grid_cuts(n_samples, jump)
    results: list[tuple[int, ...]] = []
    for chosen in combinations(cuts, k):
        boundaries = (0, *chosen, n_samples)
        if all(end - start >= min_size for start, end in pairwise(boundaries)):
            results.append(chosen)
    return results


def review_binseg(
    signal: Sequence[Any] | NDArray[Any],
    pen_low: int = CANONICAL_PEN_LOW,
    pen_high: int = CANONICAL_PEN_HIGH,
    min_size: int = CANONICAL_MIN_SIZE,
    jump: int = CANONICAL_JUMP,
    *,
    dynp_check: bool = True,
    crosscheck_predict: bool = True,
    verify_intervals: bool = True,
) -> AuditReport:
    """Run the offline Binseg penalty review over an integer penalty interval.

    This is the main programmatic entry point.  It performs one shared fit and
    breakpoint-count DP, derives the pass/fail integer intervals, optionally
    cross-checks every count with :class:`Dynp` and every replayed report
    decision with the real :meth:`Binseg.predict`, and returns an
    :class:`AuditReport` with per-penalty queries and replayable witnesses.
    """
    sheet = AuditSheet.build(
        signal,
        pen_low=pen_low,
        pen_high=pen_high,
        min_size=min_size,
        jump=jump,
    )
    intervals = sheet.intervals(verify=verify_intervals)
    dynp_checks = sheet.dynp_crosscheck() if dynp_check else []
    predict_mismatches = sheet.report_predict_crosscheck() if crosscheck_predict else []
    return AuditReport(
        sheet=sheet,
        intervals=intervals,
        rounding=sheet._rounding or sheet.compute_rounding_report(),
        dynp_checks=dynp_checks,
        predict_mismatches=predict_mismatches,
        predict_checked=crosscheck_predict,
    )


# ---------------------------------------------------------------------------
# Human-readable report and CLI
# ---------------------------------------------------------------------------


def _format_fraction(value: Fraction) -> str:
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator} ({float(value):.6g})"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(str(cell)))
    line = "  ".join(header.ljust(widths[i]) for i, header in enumerate(headers))
    sep = "  ".join("-" * widths[i] for i in range(len(headers)))
    body = "\n".join(
        "  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row))
        for row in rows
    )
    return "\n".join([line, sep, body])


def render_text_report(report: AuditReport) -> str:
    """Render the Chinese archive-review sheet for the canonical/general case."""
    sheet = report.sheet
    lines: list[str] = []
    add = lines.append

    add("=" * 78)
    add("工况快报（ruptures Binseg + CostL2）离线校对单")
    add("=" * 78)
    add(f"采样序列(按原时点): {list(sheet.samples)}")
    add(f"样本数 n={sheet.n_samples}  min_size={sheet.min_size}  jump={sheet.jump}")
    add(
        "候选落刀绝对网格: "
        + (", ".join(str(b) for b in sheet.cuts) if sheet.cuts else "(无内部网格点)")
    )
    add(f"整数罚值闭区间: [{sheet.pen_low}, {sheet.pen_high}]")
    add("计费约定: 段成本=CostL2 段内平方离差和(精确有理核算); 每个真实断点加一份罚值;")
    add("          末尾 n 仅为结束标记, 不收断点费。位置为 ruptures 0 基半开切分索引。")
    add("")

    add("-" * 78)
    add("一、按断点数共享的全局成本线 D_k（D_k=恰有 k 个断点时的最小数据代价）")
    add("-" * 78)
    rows = []
    for option in sheet.by_k:
        rows.append(
            [
                str(option.k),
                str(list(option.cuts)),
                _format_fraction(option.exact_cost),
                f"{option.float_cost:.12g}",
            ]
        )
    add(_table(["断点数 k", "全局最优落刀位置", "D_k 精确", "D_k 原生浮点"], rows))
    add("全局复核总成本线: G(P)=min_k (D_k + k*P), P 为非负整数罚值。")
    envelope_rows = [
        [
            f"[{region['start']},{region['end']}]",
            ", ".join(str(k) for k in region["optimal_k"]),
        ]
        for region in sheet.envelope_regions()
    ]
    add("")
    add("全局成本线在查询区间内的实际最快断点数决定（并列 k 均为全局最优）:")
    add(_table(["整数罚值区间 P", "全局最优断点数 k*"], envelope_rows))
    add("")

    add("-" * 78)
    add("二、快报真实决策链（只 fit 一次；按库内原始浮点收益与平局规则回放）")
    add("-" * 78)
    rows = []
    for step in sheet.chain.steps:
        exact_gain = (
            _format_fraction(step.exact_gain) if step.exact_gain is not None else "-"
        )
        rows.append(
            [
                str(step.order),
                f"[{step.seg_start},{step.seg_end})",
                str(step.position),
                f"{step.gain_float:.17g}",
                exact_gain,
            ]
        )
    add(_table(["迭代", "当前段", "库选落刀", "浮点收益", "精确收益"], rows))
    first_pos, first_gain = sheet.actual_first_cut()
    add(f"快报实际第一刀: 位置 {first_pos}（root single_bkp 浮点收益 {first_gain!r}）")
    add("")

    add("-" * 78)
    add("三、首刀多候选同收益短表（手核样本；收益=整段平方离差-左右两段之和）")
    add("-" * 78)
    rows = []
    for candidate in sheet.root_candidate_table():
        marker = "  <== 快报实际首刀" if candidate.position == first_pos else ""
        rows.append(
            [
                str(candidate.position),
                _format_fraction(candidate.exact_gain),
                f"{candidate.float_gain:.17g}",
                _format_fraction(candidate.left_cost),
                _format_fraction(candidate.right_cost),
                marker,
            ]
        )
    add(
        _table(
            ["落刀 b", "精确收益", "浮点收益", "左段成本", "右段成本", "备注"],
            rows,
        )
    )
    add("")

    add("-" * 78)
    add("四、罚值区间结论（快报分段总费 == 全局最低总费 即通过；同费异段也算通过）")
    add("-" * 78)
    p_intervals = (
        ", ".join(f"[{a},{b}]" for a, b in report.intervals.pass_intervals) or "无"
    )
    f_intervals = (
        ", ".join(f"[{a},{b}]" for a, b in report.intervals.fail_intervals) or "无"
    )
    add(f"快报仍可作为全局最优解释的通过区间: {p_intervals}")
    add(f"快报单看会错过全局更低结果的失效区间: {f_intervals}")
    add("")

    add("-" * 78)
    add("五、失效罚值的可重放全局更省见证（逐罚值可用 query 细查）")
    add("-" * 78)
    fail_points = [
        pen
        for pen in range(sheet.pen_low, sheet.pen_high + 1)
        if not sheet.verdict(pen).passed
    ]
    anchor_points: list[int] = []
    if fail_points:
        anchor_points.append(fail_points[0])
        canonical_anchor = 20
        if (
            sheet.pen_low <= canonical_anchor <= sheet.pen_high
            and canonical_anchor in fail_points
        ):
            anchor_points.append(canonical_anchor)
        if fail_points[-1] != anchor_points[0]:
            anchor_points.append(fail_points[-1])
    for pen in anchor_points:
        verdict = sheet.verdict(pen)
        witness = verdict.witness
        if witness is None:
            continue
        add(
            f"罚值 P={pen}: 快报断点 {list(verdict.report_cuts)} "
            f"总费 {_format_fraction(verdict.report_total)}; "
            f"全局见证断点 {list(witness.cuts)} (k={witness.k}) "
            f"数据费 {_format_fraction(witness.data_cost_exact)} + "
            f"罚值 {_format_fraction(witness.penalty_cost)} = "
            f"{_format_fraction(witness.total_exact)}; "
            f"少花 {_format_fraction(witness.saving_exact)}。"
        )
        seg_rows = [
            [
                f"[{seg.start},{seg.end})",
                str(seg.values),
                _format_fraction(seg.exact_cost),
                f"{seg.float_cost:.12g}",
            ]
            for seg in witness.segments
        ]
        add(_table(["段", "样本值", "平方离差(精确)", "CostL2浮点"], seg_rows))
        add("重放: " + witness.replay_snippet.replace("\\n", "\n      "))
        add("")
    if len(fail_points) > len(anchor_points):
        add(
            f"失效整数共 {len(fail_points)} 个；其余罚值用 "
            "`python -m ruptures.audit query --pen <P> ...` 查看完整见证。"
        )

    add("-" * 78)
    add("六、对照与舍入核查")
    add("-" * 78)
    if report.dynp_checks:
        rows = []
        for check in report.dynp_checks:
            rows.append(
                [
                    str(check.k),
                    str(check.dynp_bkps),
                    str(check.exact_dk),
                    ""
                    if check.matches_exact_dk is None
                    else str(check.matches_exact_dk),
                    check.error or "",
                ]
            )
        add(
            _table(
                ["k", "Dynp.predict 返回(含n)", "复核 D_k", "成本一致", "错误"], rows
            )
        )
    else:
        add("Dynp 按断点数对照: 未运行（CLI 加 --check；短样推荐用 Dynp 枚举复核）。")
    if report.predict_checked:
        add(
            "快报链回放 vs 真实 Binseg.predict 不一致项: "
            + (
                str(report.predict_mismatches)
                if report.predict_mismatches
                else "无（查询范围一致）"
            )
        )
    else:
        add("快报链回放 vs 真实 Binseg.predict: 未运行。")
    add(f"浮点临界不明: {'是' if report.rounding.critical_ambiguity else '否'}")
    for note in report.rounding.notes:
        add("  [说明] " + note)
    for warning in report.rounding.warnings:
        add("  [警告] " + warning)
    add("=" * 78)
    return "\n".join(lines)


def render_verdict_text(verdict: PenaltyVerdict) -> str:
    """Human-readable detail for one ``query --pen`` call."""
    lines = [
        f"罚值 P={verdict.penalty}",
        f"快报真实断点(不含末尾n): {list(verdict.report_cuts)}",
        f"快报数据费(精确): {_format_fraction(verdict.report_data_cost)}"
        f"  + 断点罚值 {len(verdict.report_cuts)}*{verdict.penalty}"
        f" = 总费 {_format_fraction(verdict.report_total)}"
        f" (浮点 {verdict.report_total_float:.12g})",
        f"全局最优: k={verdict.global_k} 落刀 {list(verdict.global_cuts)}"
        f" 数据费 {_format_fraction(verdict.global_data_cost)}"
        f" = 总费 {_format_fraction(verdict.global_total)}"
        f" (浮点 {verdict.global_total_float:.12g})",
        f"同费全局断点数候选: {list(verdict.tied_global_ks)}",
        f"结论: {'快报是全局最优解释之一（通过，允许同费异段）' if verdict.passed else '快报失效：单看快报会错过全局更低分段'}",
    ]
    if not verdict.passed and verdict.witness is not None:
        witness = verdict.witness
        lines.append(
            f"见证分段总费 {_format_fraction(witness.total_exact)}，"
            f"比快报少 {_format_fraction(witness.saving_exact)}。"
        )
        rows = [
            [
                f"[{seg.start},{seg.end})",
                str(seg.values),
                _format_fraction(seg.exact_cost),
                f"{seg.float_cost:.12g}",
            ]
            for seg in witness.segments
        ]
        lines.append(_table(["段", "样本值", "平方离差(精确)", "CostL2浮点"], rows))
        lines.append("可重放: " + witness.replay_snippet.replace("\\n", "\n        "))
    return "\n".join(lines)


def parse_signal_text(text: str) -> list[int]:
    cleaned = text.strip().strip("[]()")
    tokens = [token for token in __import__("re").split(r"[,\s]+", cleaned) if token]
    samples: list[int] = []
    for token in tokens:
        try:
            value = int(token)
        except ValueError:
            fvalue = float(token)
            if not fvalue.is_integer():
                raise ValueError(f"sample token {token!r} is not an integer.")
            value = int(fvalue)
        samples.append(value)
    if not samples:
        raise ValueError("empty signal.")
    return samples


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ruptures.audit",
        description=(
            "Offline audit of the legacy Binseg L2 condition report against "
            "exact global penalised segmentations over an integer penalty interval."
        ),
    )
    sub = parser.add_subparsers(dest="command")

    canonical = sub.add_parser(
        "canonical",
        help="Run the fixed [0,0,10,0,0], min_size=1, jump=1, P=0..50 review.",
    )
    canonical.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )
    canonical.add_argument(
        "--check", action="store_true", help="run Dynp/predict/sweep checks"
    )
    canonical.add_argument("--out", type=str, default=None, help="write report to file")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--signal", type=str, default=None, help="comma/space separated integers"
    )
    common.add_argument(
        "--input", type=str, default=None, help="JSON file with signal/params"
    )
    common.add_argument("--min-size", type=int, default=2)
    common.add_argument("--jump", type=int, default=5)
    common.add_argument("--pen-low", type=int, default=0)
    common.add_argument("--pen-high", type=int, default=0)
    common.add_argument("--json", action="store_true")
    common.add_argument("--check", action="store_true")
    common.add_argument("--out", type=str, default=None)

    review = sub.add_parser("review", parents=[common], help="review a custom signal")
    review.set_defaults(func=_cmd_review)

    query = sub.add_parser(
        "query", parents=[common], help="full verdict + witness for one penalty"
    )
    query.add_argument("--pen", type=int, required=True)
    query.set_defaults(func=_cmd_query)

    table = sub.add_parser(
        "table", parents=[common], help="print candidate/chain tables only"
    )
    table.set_defaults(func=_cmd_table)

    canonical.set_defaults(func=_cmd_canonical)
    return parser


def _params_from_args(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "input", None):
        data = json.loads(Path(args.input).read_text(encoding="utf-8"))
        signal = data["signal"]
        return {
            "signal": signal,
            "min_size": int(data.get("min_size", args.min_size)),
            "jump": int(data.get("jump", args.jump)),
            "pen_low": int(data.get("penalty_low", data.get("pen_low", args.pen_low))),
            "pen_high": int(
                data.get("penalty_high", data.get("pen_high", args.pen_high))
            ),
        }
    if getattr(args, "signal", None):
        return {
            "signal": parse_signal_text(args.signal),
            "min_size": args.min_size,
            "jump": args.jump,
            "pen_low": args.pen_low,
            "pen_high": args.pen_high,
        }
    raise SystemExit(
        "Provide --signal '0,0,10,0,0' or --input params.json "
        "(or run the `canonical` subcommand)."
    )


def _write_output(text: str, out_path: Optional[str]) -> None:
    if out_path:
        Path(out_path).write_text(text, encoding="utf-8")
        print(f"report written to {out_path}")
    else:
        print(text)


def _cmd_canonical(args: argparse.Namespace) -> int:
    # The fixed worked example is tiny: always run the Dynp, real-predict and
    # sweep-vs-brute-force cross-checks so the printed sheet is self-verifying.
    report = review_binseg(
        CANONICAL_SIGNAL,
        pen_low=CANONICAL_PEN_LOW,
        pen_high=CANONICAL_PEN_HIGH,
        min_size=CANONICAL_MIN_SIZE,
        jump=CANONICAL_JUMP,
        dynp_check=True,
        crosscheck_predict=True,
        verify_intervals=True,
    )
    if args.json:
        _write_output(
            json.dumps(
                report.to_dict(include_verdicts=True), ensure_ascii=False, indent=2
            ),
            args.out,
        )
    else:
        _write_output(render_text_report(report), args.out)
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    params = _params_from_args(args)
    if params["pen_high"] < params["pen_low"]:
        params["pen_high"] = params["pen_low"]
    report = review_binseg(
        **params,
        dynp_check=args.check,
        crosscheck_predict=True,
        verify_intervals=args.check,
    )
    if args.json:
        _write_output(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2), args.out
        )
    else:
        _write_output(render_text_report(report), args.out)
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    params = _params_from_args(args)
    sheet = AuditSheet.build(
        params["signal"],
        pen_low=min(params["pen_low"], args.pen),
        pen_high=max(params["pen_high"], args.pen),
        min_size=params["min_size"],
        jump=params["jump"],
    )
    verdict = sheet.verdict(args.pen)
    if args.json:
        text = json.dumps(verdict.to_dict(), ensure_ascii=False, indent=2)
    else:
        text = render_verdict_text(verdict)
    _write_output(text, args.out)
    return 0


def _cmd_table(args: argparse.Namespace) -> int:
    params = _params_from_args(args)
    sheet = AuditSheet.build(
        params["signal"],
        pen_low=params["pen_low"],
        pen_high=max(params["pen_high"], params["pen_low"]),
        min_size=params["min_size"],
        jump=params["jump"],
    )
    lines = [
        "Root candidate table:",
        _table(
            ["b", "exact_gain", "float_gain", "left", "right"],
            [
                [
                    str(row.position),
                    str(row.exact_gain),
                    f"{row.float_gain:.17g}",
                    str(row.left_cost),
                    str(row.right_cost),
                ]
                for row in sheet.root_candidate_table()
            ],
        ),
        "",
        "Chain:",
        _table(
            ["order", "segment", "position", "float_gain", "exact_gain"],
            [
                [
                    str(step.order),
                    f"[{step.seg_start},{step.seg_end})",
                    str(step.position),
                    f"{step.gain_float:.17g}",
                    "-" if step.exact_gain is None else str(step.exact_gain),
                ]
                for step in sheet.chain.steps
            ],
        ),
    ]
    _write_output("\n".join(lines), args.out)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "func", None) is None:
        # Zero-argument entry runs the fixed archive worked example so the
        # offline review is one command away.
        return _cmd_canonical(argparse.Namespace(json=False, check=False, out=None))
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
