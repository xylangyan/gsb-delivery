"""Sensitivity receipt reconciliation for knee-detection runs.

A *receipt* is a record of one :class:`~kneed.knee_locator.KneeLocator` run:
the sensitivity ``S`` that was used, whether the run was online, and the native
knee results that were announced. The original settings of a batch are often
lost, leaving only receipts. This module re-derives, from the curve itself,
exactly which sensitivity values can produce each announced result.

The Kneedle threshold rule is::

    y_difference[j] < y_difference[maximum] - S * mean(|diff(x_normalized)|)

For a given local maximum the rule is monotone in ``S`` and has a single
critical sensitivity. Every candidate peak therefore contributes one exact
float boundary, and the whole non-negative sensitivity line is partitioned
into intervals whose native result is constant. All membership decisions are
evaluated with the source expression above rather than a rounded ratio, so two
adjacent floating-point sensitivities are distinguished exactly.

The profile is built in ``O(N log N)`` time and ``O(N)`` memory. Appending or
correcting a receipt never re-runs preprocessing: it reuses the cached
candidate map and the interval partition.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .knee_locator import KneeLocator

__all__ = [
    "SensitivityReceipt",
    "PeakCandidate",
    "SensitivityInterval",
    "Selection",
    "ReceiptConflict",
    "CommonSettings",
    "ReceiptVerdict",
    "ReconciliationReport",
    "CurveSensitivityProfile",
    "ReceiptReviewer",
]


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SensitivityReceipt:
    """A recorded knee-detection run whose original settings must be audited.

    Parameters
    ----------
    receipt_id : str
        Unique identifier of the receipt inside a batch.
    online : bool
        Whether the run used online (correcting) mode.
    S : float
        The sensitivity recorded on the receipt. Must be finite and
        non-negative.
    knee : float or None
        The announced ``knee`` (native x value), or ``None`` when no knee was
        announced.
    norm_knee, knee_y, norm_knee_y : float or None
        The remaining announced scalar results.
    all_knees, all_norm_knees, all_knees_y, all_norm_knees_y : tuple
        The announced knee trajectories (populated by online runs).
    note : str
        Free-text annotation, e.g. why a receipt was corrected.
    """

    receipt_id: str
    online: bool
    S: float
    knee: Optional[float] = None
    norm_knee: Optional[float] = None
    knee_y: Optional[float] = None
    norm_knee_y: Optional[float] = None
    all_knees: Tuple[Any, ...] = ()
    all_norm_knees: Tuple[Any, ...] = ()
    all_knees_y: Tuple[Any, ...] = ()
    all_norm_knees_y: Tuple[Any, ...] = ()
    note: str = ""

    def __post_init__(self) -> None:
        S = float(self.S)
        if not math.isfinite(S) or S < 0.0:
            raise ValueError("S must be a finite, non-negative float.")
        object.__setattr__(self, "S", S)

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable representation."""
        return {
            "receipt_id": self.receipt_id,
            "online": bool(self.online),
            "S": self.S,
            "knee": _to_native(self.knee),
            "norm_knee": _to_native(self.norm_knee),
            "knee_y": _to_native(self.knee_y),
            "norm_knee_y": _to_native(self.norm_knee_y),
            "all_knees": [_to_native(v) for v in self.all_knees],
            "all_norm_knees": [_to_native(v) for v in self.all_norm_knees],
            "all_knees_y": [_to_native(v) for v in self.all_knees_y],
            "all_norm_knees_y": [_to_native(v) for v in self.all_norm_knees_y],
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SensitivityReceipt":
        """Build a receipt from a plain mapping, e.g. parsed JSON."""
        data = dict(data)
        for key in (
            "all_knees",
            "all_norm_knees",
            "all_knees_y",
            "all_norm_knees_y",
        ):
            data[key] = tuple(data.get(key, ()))
        return cls(**data)

    @classmethod
    def from_locator(
        cls,
        receipt_id: str,
        locator: KneeLocator,
        note: str = "",
    ) -> "SensitivityReceipt":
        """Capture a receipt directly from a live ``KneeLocator``."""
        return cls(
            receipt_id=receipt_id,
            online=bool(locator.online),
            S=float(locator.S),
            knee=_to_native(locator.knee),
            norm_knee=_to_native(locator.norm_knee),
            knee_y=_to_native(locator.knee_y),
            norm_knee_y=_to_native(locator.norm_knee_y),
            all_knees=tuple(_to_native(v) for v in locator.all_knees),
            all_norm_knees=tuple(_to_native(v) for v in locator.all_norm_knees),
            all_knees_y=tuple(_to_native(v) for v in locator.all_knees_y),
            all_norm_knees_y=tuple(_to_native(v) for v in locator.all_norm_knees_y),
            note=note,
        )


@dataclass(frozen=True)
class PeakCandidate:
    """One local maximum on the difference curve, treated as a knee candidate.

    Attributes
    ----------
    index : int
        Position of the maximum in the difference-curve arrays.
    x, norm_x, y, norm_y : float
        Native and normalized values assigned when this candidate fires.
    critical_S : float or None
        The critical sensitivity ``(yd[max] - min(yd[window])) / d_x``.
        ``None`` for a candidate that can never fire.
    fires_at_critical : bool or None
        Whether the source expression still fires when ``S == critical_S``.
        This decides which side of the boundary is closed.
    window : tuple
        The inclusive ``(lo, hi)`` difference-curve indices whose points are
        tested while this candidate's threshold is active.
    at_endpoint : bool
        ``True`` when the active window reaches the last data point, so a
        receipt can be pressed exactly against the curve endpoint.
    dead : bool
        ``True`` when the algorithm can never announce this candidate.
    dead_reason : str
        Explanation for a dead candidate (flat plateau deactivation or an
        empty active window).
    """

    index: int
    x: Any
    norm_x: Any
    y: Any
    norm_y: Any
    critical_S: Optional[float]
    fires_at_critical: Optional[bool]
    window: Tuple[int, int]
    at_endpoint: bool
    dead: bool = False
    dead_reason: str = ""


@dataclass(frozen=True)
class Selection:
    """The exact native result of one sensitivity evaluation."""

    S: float
    online: bool
    knee: Optional[float]
    norm_knee: Optional[float]
    knee_y: Optional[float]
    norm_knee_y: Optional[float]
    fired_indices: Tuple[int, ...] = ()
    all_knees: Tuple[Any, ...] = ()
    all_norm_knees: Tuple[Any, ...] = ()
    all_knees_y: Tuple[Any, ...] = ()
    all_norm_knees_y: Tuple[Any, ...] = ()

    @property
    def has_knee(self) -> bool:
        """Whether any knee is announced at this sensitivity."""
        return self.knee is not None


@dataclass(frozen=True)
class SensitivityInterval:
    """A maximal sensitivity range whose selected knee point is constant.

    The edges follow exact float semantics: ``lo`` is included when
    ``lo_inclusive`` is true and likewise for ``hi``. A ``hi`` of ``None``
    means the interval extends to positive infinity.

    ``selection`` carries the selected scalar knee point; full online
    trajectories for a concrete sensitivity inside the interval are available
    via :meth:`CurveSensitivityProfile.evaluate` at :attr:`witness`.
    """

    lo: float
    lo_inclusive: bool
    hi: Optional[float]
    hi_inclusive: bool
    online: bool
    selection: Selection

    def contains(self, S: float) -> bool:
        """Return whether ``S`` falls inside the interval, edges included."""
        S = float(S)
        if S < self.lo or (S == self.lo and not self.lo_inclusive):
            return False
        if self.hi is None:
            return True
        if S > self.hi or (S == self.hi and not self.hi_inclusive):
            return False
        return True

    @property
    def is_empty_region(self) -> bool:
        """Whether this interval announces no knee at all."""
        return not self.selection.has_knee

    @property
    def witness(self) -> float:
        """A concrete sensitivity guaranteed to lie inside the interval."""
        if self.lo_inclusive:
            return float(self.lo)
        candidate = math.nextafter(float(self.lo), math.inf)
        if self.contains(candidate):
            return candidate
        if self.hi is not None and self.hi_inclusive:
            return float(self.hi)
        return candidate

    def format_edges(self) -> str:
        """Render the interval with explicit open/closed bracket notation."""
        left = "[" if self.lo_inclusive else "("
        right = "]" if self.hi_inclusive else ")"
        hi = "∞" if self.hi is None else repr(float(self.hi))
        return f"{left}{float(self.lo)!r}, {hi}{right}"


@dataclass(frozen=True)
class ReceiptConflict:
    """Evidence that receipts cannot share a single sensitivity setting.

    Attributes
    ----------
    receipt_ids : tuple
        Receipts involved in the conflict.
    online : bool
        The mode the conflicting receipts run in.
    requested : dict
        Mapping of receipt id to the announced native knee.
    candidates : tuple
        The candidate peaks involved, with critical sensitivities and active
        windows taken from the real difference curve.
    message : str
        Human-readable explanation of the clashing boundaries.
    """

    receipt_ids: Tuple[str, ...]
    online: bool
    requested: Dict[str, Optional[float]]
    candidates: Tuple[PeakCandidate, ...]
    message: str


@dataclass(frozen=True)
class CommonSettings:
    """Sensitivity settings that reproduce every receipt in a valid group.

    Attributes
    ----------
    online : bool
        The shared mode.
    intervals : tuple
        The exact sensitivity intervals (open/closed edges included) that
        reproduce the group's common native result.
    knee : float or None
        The native knee every member of the group actually selects.
    receipt_ids : tuple
        Receipts covered by these settings.
    """

    online: bool
    intervals: Tuple[SensitivityInterval, ...]
    knee: Optional[float]
    receipt_ids: Tuple[str, ...]

    def contains(self, S: float) -> bool:
        """Whether ``S`` is covered by one of the common intervals."""
        return any(interval.contains(S) for interval in self.intervals)


@dataclass(frozen=True)
class ReceiptVerdict:
    """Validation outcome for one receipt against the curve."""

    receipt: SensitivityReceipt
    valid: bool
    native_selection: Selection
    intervals: Tuple[SensitivityInterval, ...]
    endpoint_pressed: bool
    boundary_pressed: bool
    mismatches: Tuple[str, ...]


@dataclass(frozen=True)
class ReconciliationReport:
    """Full re-interpretation of a receipt batch."""

    fingerprint: str
    verdicts: Tuple[ReceiptVerdict, ...]
    common_settings: Tuple[CommonSettings, ...]
    conflicts: Tuple[ReceiptConflict, ...]
    empty_regions: Tuple[SensitivityInterval, ...]

    @property
    def valid_receipt_ids(self) -> Tuple[str, ...]:
        """Ids of every receipt whose announced result is reproducible."""
        return tuple(v.receipt.receipt_id for v in self.verdicts if v.valid)

    @property
    def invalid_receipt_ids(self) -> Tuple[str, ...]:
        """Ids of receipts whose announced result cannot be reproduced."""
        return tuple(v.receipt.receipt_id for v in self.verdicts if not v.valid)


class CurveSensitivityProfile:
    """Precomputed sensitivity map for one fixed curve and shape setting.

    Building a profile runs the Kneedle preprocessing once; every later
    receipt check, interval query or correction only reuses the cached
    candidate peaks, which is what makes incremental re-checks cheap.
    """

    def __init__(
        self,
        x: Iterable[float],
        y: Iterable[float],
        curve: str = "concave",
        direction: str = "increasing",
        interp_method: str = "interp1d",
        polynomial_degree: int = 7,
    ):
        x_array = np.asarray(x)
        y_array = np.asarray(y)
        if x_array.shape != y_array.shape or x_array.ndim != 1:
            raise ValueError("x and y must be one-dimensional and the same length.")
        if x_array.size < 2 or np.ptp(x_array.astype(float)) == 0.0:
            raise ValueError("At least two distinct x values are required.")

        # Keep the native dtypes (e.g. integer x) so mapped knee values are
        # the same scalars KneeLocator would announce.
        self.x = x_array
        self.y = y_array
        self.curve = curve
        self.direction = direction
        self.interp_method = interp_method
        self.polynomial_degree = polynomial_degree
        self.N = int(self.x.size)
        self._fingerprint = self._compute_fingerprint()

        # Reuse the exact Kneedle preprocessing (smoothing, normalization,
        # transforms, extrema, threshold spacing) while skipping the O(N)
        # knee walk, which the sensitivity map does not need.
        seed = KneeLocator.__new__(KneeLocator)
        seed.x = np.array(self.x)
        seed.y = np.array(self.y)
        seed.N = self.N
        seed.S = 0.0
        seed.curve = curve
        seed.direction = direction
        seed.online = False
        seed.interp_method = interp_method
        seed.polynomial_degree = polynomial_degree
        seed.all_knees = []
        seed.all_norm_knees = []
        seed.all_knees_y = []
        seed.all_norm_knees_y = []
        seed._preprocess()
        self.x_normalized = seed.x_normalized
        self.y_normalized = seed.y_normalized
        self.y_difference = seed.y_difference
        self._d_x = float(np.abs(np.diff(self.x_normalized)).mean())
        self._maxima = seed.maxima_indices.tolist()
        self._minima_arr = seed.minima_indices
        self._minima = set(self._minima_arr.tolist())

        self.candidates, live_window_mins = self._build_candidates(seed)
        self._live = tuple(c for c in self.candidates if not c.dead)
        self._by_index = {c.index: c for c in self.candidates}
        self._index_arrays(np.asarray(live_window_mins, dtype=np.float64))

        self._interval_cache: Dict[bool, Tuple[SensitivityInterval, ...]] = {}
        self._interval_edges: Dict[bool, np.ndarray] = {}
        self._selected_index: Dict[bool, Dict[Any, List[SensitivityInterval]]] = {}

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------
    def _compute_fingerprint(self) -> str:
        payload = json.dumps(
            {
                "curve": self.curve,
                "direction": self.direction,
                "interp_method": self.interp_method,
                "polynomial_degree": self.polynomial_degree,
                "N": self.N,
                "x": np.asarray(self.x, dtype=float).tolist(),
                "y": np.asarray(self.y, dtype=float).tolist(),
            },
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @property
    def fingerprint(self) -> str:
        """Hash of the exact curve and shape settings."""
        return self._fingerprint

    def _build_candidates(self, seed: KneeLocator) -> Tuple[PeakCandidate, ...]:
        yd = self.y_difference
        d_x = self._d_x
        max_arr = np.asarray(self._maxima, dtype=np.int64)
        min_arr = np.asarray(sorted(self._minima), dtype=np.int64)

        # First strictly later maximum and minimum, via vectorized searches.
        next_max = np.r_[max_arr[1:], self.N]
        next_min_index = np.searchsorted(min_arr, max_arr, side="right")
        next_min = np.where(
            next_min_index < min_arr.size,
            min_arr[np.minimum(next_min_index, min_arr.size - 1)],
            self.N,
        )
        j_hi = np.minimum(np.minimum(next_max, next_min), self.N - 1)
        j_lo = max_arr + 1

        candidates: List[PeakCandidate] = []
        window_mins: List[float] = []
        # Active windows of successive maxima are disjoint, so this single
        # index walk is O(N) overall.
        window_cursor = 0
        for position, index in enumerate(max_arr.tolist()):
            lo = int(j_lo[position])
            hi = int(j_hi[position])
            mapped = self._map_index(seed, index)
            base = dict(
                index=index,
                x=mapped[0],
                norm_x=mapped[1],
                y=mapped[2],
                norm_y=mapped[3],
            )
            if index in self._minima:
                candidates.append(
                    PeakCandidate(
                        critical_S=None,
                        fires_at_critical=None,
                        window=(-1, -1),
                        at_endpoint=False,
                        dead=True,
                        dead_reason=(
                            "Flat plateau: the index is also a local minimum, so "
                            "detection is deactivated before the threshold can fire."
                        ),
                        **base,
                    )
                )
                continue
            if lo > hi:
                candidates.append(
                    PeakCandidate(
                        critical_S=None,
                        fires_at_critical=None,
                        window=(lo, hi),
                        at_endpoint=(hi == self.N - 1),
                        dead=True,
                        dead_reason="No trailing difference-curve points to test.",
                        **base,
                    )
                )
                continue

            window_min = math.inf
            if window_cursor < lo:
                window_cursor = lo
            while window_cursor <= hi:
                value = float(yd[window_cursor])
                if value < window_min:
                    window_min = value
                window_cursor += 1
            window_mins.append(float(window_min))
            drop = float(yd[index]) - window_min
            critical = drop / d_x if d_x > 0.0 else math.inf
            if not math.isfinite(critical):
                raise ValueError(
                    "Degenerate normalized x spacing; sensitivity map is undefined."
                )
            threshold = float(yd[index]) - (critical * d_x)
            fires = bool((yd[lo : hi + 1] < threshold).any())
            candidates.append(
                PeakCandidate(
                    critical_S=float(critical),
                    fires_at_critical=fires,
                    window=(lo, hi),
                    at_endpoint=(hi == self.N - 1),
                    **base,
                )
            )
        return tuple(candidates), window_mins

    def _index_arrays(self, live_window_mins: np.ndarray) -> None:
        live = self._live
        self._live_count = len(live)
        self._window_min = np.asarray(live_window_mins, dtype=np.float64)
        self._peak_yd = np.array(
            [float(self.y_difference[c.index]) for c in live],
            dtype=np.float64,
        )
        self._live_positions_by_x: Dict[Any, List[int]] = {}
        for position, candidate in enumerate(live):
            self._live_positions_by_x.setdefault(candidate.x, []).append(position)
        # Object arrays keep native dtypes while allowing C-level indexing.
        self._live_x = np.array([c.x for c in live], dtype=object)
        self._live_norm_x = np.array([c.norm_x for c in live], dtype=object)
        self._live_y = np.array([c.y for c in live], dtype=object)
        self._live_norm_y = np.array([c.norm_y for c in live], dtype=object)
        self._live_index = np.array(
            [c.index for c in live], dtype=np.int64
        )
        self._at_endpoint = np.array(
            [bool(c.at_endpoint) for c in live], dtype=bool
        )
        self._event = self._compute_events()

    def _compute_events(self) -> np.ndarray:
        """Smallest non-negative float S at which each peak stops firing.

        The boundary is located with the source expression itself
        (``window_min < peak - S * d_x``), not from the rounded ratio
        ``drop / d_x``: a float can satisfy ``S*d_x >= drop`` even when
        ``S < drop/d_x`` by one ULP. A binary search over the ordered bit
        patterns of non-negative float64 finds the exact first float on which
        the expression is false, so each peak fires precisely on
        ``[0, event)`` and is silent from ``event`` on.
        """
        d_x = self._d_x
        if d_x <= 0.0:
            return np.where(self._firing_mask(0.0), math.inf, 0.0)

        def firing(values: np.ndarray) -> np.ndarray:
            thresholds = self._peak_yd - (values * d_x)
            return self._window_min < thresholds

        count = self._live_count
        lo = np.zeros(count, dtype=np.uint64)
        largest_finite = np.full(count, np.uint64(0x7FEFFFFFFFFFFFFF))
        hi = largest_finite.copy()
        # Monotone lower-bound search for the first non-firing bit pattern.
        for _ in range(64):
            mid_bits = lo + np.right_shift(hi - lo, np.uint64(1))
            mid_values = mid_bits.view(np.float64)
            still_firing = firing(mid_values)
            lo = np.where(still_firing, mid_bits, lo)
            hi = np.where(still_firing, hi, mid_bits)
        events = hi.view(np.float64)
        # A peak still firing at the largest finite float never stops.
        events = np.where(firing(largest_finite.view(np.float64)),
                          np.inf, events)
        return events

    def _map_index(
        self, seed: KneeLocator, index: int
    ) -> Tuple[Any, Any, Any, Any]:
        # Direct positional mapping: normalized arrays are indexed in lockstep
        # with the difference curve, and mirrored orientations simply address
        # N-1-index. This avoids O(N) equality searches per candidate peak.
        mirrored = (self.curve, self.direction) in (
            ("convex", "increasing"),
            ("concave", "decreasing"),
        )
        native_pos = self.N - 1 - index if mirrored else index
        knee = seed.x[native_pos]
        norm_knee = seed.x_normalized[index]
        knee_y = seed.y[native_pos]
        norm_knee_y = seed.y_normalized[index]
        return (
            _to_native(knee),
            _to_native(norm_knee),
            _to_native(knee_y),
            _to_native(norm_knee_y),
        )

    # ------------------------------------------------------------------
    # Native-equivalent evaluation
    # ------------------------------------------------------------------
    def _firing_mask(self, S: float) -> np.ndarray:
        S = float(S)
        if not math.isfinite(S) or S < 0.0:
            raise ValueError("S must be a finite, non-negative float.")
        # Same operation order as KneeLocator.find_knee:
        # yd[j] < yd[maximum] - S * mean(|diff(x_normalized)|)
        thresholds = self._peak_yd - (S * self._d_x)
        return self._window_min < thresholds

    def _fired_positions(self, S: float) -> np.ndarray:
        return np.nonzero(self._firing_mask(S))[0]

    def evaluate(
        self, S: float, online: bool, include_trajectory: bool = False
    ) -> Selection:
        """Return the exact native selection produced by sensitivity ``S``.

        The default path is fully vectorized and builds only the selected
        scalar knee point. Pass ``include_trajectory=True`` to also reproduce
        the full online ``all_knees`` bookkeeping and fired-peak index tuple,
        which is only needed when auditing a receipt that records them.
        """
        S = float(S)
        online = bool(online)
        mask = self._firing_mask(S)
        if not mask.any():
            return Selection(S=S, online=online, knee=None, norm_knee=None,
                             knee_y=None, norm_knee_y=None)

        if online:
            chosen_pos = int(np.flatnonzero(mask)[-1])
        else:
            chosen_pos = int(np.argmax(mask))

        if not include_trajectory:
            return Selection(
                S=S,
                online=online,
                knee=_to_native(self._live_x[chosen_pos]),
                norm_knee=_to_native(self._live_norm_x[chosen_pos]),
                knee_y=_to_native(self._live_y[chosen_pos]),
                norm_knee_y=_to_native(self._live_norm_y[chosen_pos]),
            )

        positions = np.nonzero(mask)[0]
        fired_indices = tuple(
            int(index) for index in self._live_index[positions].tolist()
        )

        # Offline mode returns at the first firing peak, so only that knee is
        # recorded; online mode keeps every firing peak in traversal order,
        # de-duplicating repeated native x values exactly as the source.
        recorded_positions = positions if online else positions[:1]
        all_knees: List[Any] = []
        seen = set()
        all_norm: List[Any] = []
        all_y: List[Any] = []
        all_norm_y: List[Any] = []
        for pos in recorded_positions.tolist():
            knee_value = _to_native(self._live_x[pos])
            if knee_value in seen:
                continue
            seen.add(knee_value)
            all_knees.append(knee_value)
            all_norm.append(_to_native(self._live_norm_x[pos]))
            all_y.append(_to_native(self._live_y[pos]))
            all_norm_y.append(_to_native(self._live_norm_y[pos]))

        return Selection(
            S=S,
            online=online,
            knee=_to_native(self._live_x[chosen_pos]),
            norm_knee=_to_native(self._live_norm_x[chosen_pos]),
            knee_y=_to_native(self._live_y[chosen_pos]),
            norm_knee_y=_to_native(self._live_norm_y[chosen_pos]),
            fired_indices=fired_indices,
            all_knees=tuple(all_knees),
            all_norm_knees=tuple(all_norm),
            all_knees_y=tuple(all_y),
            all_norm_knees_y=tuple(all_norm_y),
        )

    def fired_indices(self, S: float) -> Tuple[int, ...]:
        """Difference-curve indices of every peak firing at ``S``."""
        positions = self._fired_positions(S)
        return tuple(int(index) for index in self._live_index[positions].tolist())

    def endpoint_pressed(self, S: float) -> bool:
        """Whether a firing peak's active window reaches the curve endpoint."""
        return bool((self._firing_mask(S) & self._at_endpoint).any())

    def boundary_pressed(self, S: float) -> bool:
        """Whether ``S`` is the exact float where a peak stops firing."""
        return bool((self._event == float(S)).any())

    # ------------------------------------------------------------------
    # Exact interval partition (O(M log M) sweep over stop-events)
    # ------------------------------------------------------------------
    def intervals(self, online: bool) -> Tuple[SensitivityInterval, ...]:
        """Return all maximal constant-result intervals for one mode.

        Each live peak stops firing at an exact float ``event`` located with
        the source threshold expression; on ``[0, event)`` it fires and from
        ``event`` on it is silent. Sweeping the distinct events therefore
        partitions the whole non-negative sensitivity line into intervals with
        exact open/closed edges.
        """
        online = bool(online)
        cached = self._interval_cache.get(online)
        if cached is not None:
            return cached

        if self._live_count == 0:
            empty = SensitivityInterval(
                lo=0.0,
                lo_inclusive=True,
                hi=None,
                hi_inclusive=False,
                online=online,
                selection=self.evaluate(0.0, online),
            )
            self._store_intervals(online, (empty,))
            return (empty,)

        finite_events = self._event[np.isfinite(self._event)]
        distinct = np.unique(finite_events)

        # A peak with event 0 never fires, even at S=0; all others fire at 0.
        active = self._event > 0.0
        min_heap: List[int] = list(range(self._live_count))
        max_heap: List[int] = list(range(-self._live_count + 1, 1))
        heapq.heapify(min_heap)
        heapq.heapify(max_heap)

        def chosen_position() -> int:
            heap = min_heap if not online else max_heap
            while heap:
                root = heap[0] if not online else -heap[0]
                if active[root]:
                    return int(root)
                heapq.heappop(heap)
            return -1

        def scalar_selection(pos: int, anchor: float) -> Selection:
            if pos < 0:
                return Selection(S=anchor, online=online, knee=None,
                                 norm_knee=None, knee_y=None, norm_knee_y=None)
            candidate = self._live[pos]
            return Selection(
                S=anchor,
                online=online,
                knee=candidate.x,
                norm_knee=candidate.norm_x,
                knee_y=candidate.y,
                norm_knee_y=candidate.norm_y,
            )

        intervals: List[SensitivityInterval] = []

        def emit(lo: float, lo_inc: bool, hi: Any, hi_inc: bool) -> None:
            if hi is not None and not _float_range_nonempty(lo, lo_inc, hi, hi_inc):
                return
            pos = chosen_position()
            selection = scalar_selection(pos, lo)
            if (
                intervals
                and intervals[-1].selection.knee == selection.knee
                and intervals[-1].hi == lo
                and (intervals[-1].hi_inclusive or lo_inc)
            ):
                previous = intervals[-1]
                intervals[-1] = SensitivityInterval(
                    lo=previous.lo,
                    lo_inclusive=previous.lo_inclusive,
                    hi=hi,
                    hi_inclusive=hi_inc,
                    online=online,
                    selection=previous.selection,
                )
                return
            intervals.append(
                SensitivityInterval(
                    lo=lo,
                    lo_inclusive=lo_inc,
                    hi=hi,
                    hi_inclusive=hi_inc,
                    online=online,
                    selection=selection,
                )
            )

        boundary_values = distinct.tolist()
        if not boundary_values or boundary_values[0] > 0.0:
            first_edge = boundary_values[0] if boundary_values else None
            emit(0.0, True, first_edge, False)

        for order_index, event in enumerate(boundary_values):
            event = float(event)
            # At S == event this whole group has just stopped firing.
            group = np.nonzero(self._event == event)[0]
            active[group] = False
            next_edge = (
                float(boundary_values[order_index + 1])
                if order_index + 1 < len(boundary_values)
                else None
            )
            emit(event, True, next_edge, False)

        self._store_intervals(online, tuple(intervals))
        return tuple(intervals)

    def _store_intervals(
        self, online: bool, intervals: Tuple[SensitivityInterval, ...]
    ) -> None:
        self._interval_cache[online] = intervals
        self._interval_edges[online] = np.array(
            [interval.lo for interval in intervals], dtype=np.float64
        )
        index: Dict[Any, List[SensitivityInterval]] = {}
        for interval in intervals:
            index.setdefault(interval.selection.knee, []).append(interval)
        self._selected_index[online] = index

    def locate_interval(self, S: float, online: bool) -> SensitivityInterval:
        """Return the unique interval containing ``S`` (binary search)."""
        S = float(S)
        intervals = self.intervals(online)
        edges = self._interval_edges[online]
        position = int(np.searchsorted(edges, S, side="right")) - 1
        if position < 0 or not intervals[position].contains(S):
            raise ValueError(f"No interval contains sensitivity {S!r}.")
        return intervals[position]

    def sensitivity_intervals(
        self,
        online: bool,
        knee: Optional[float] = None,
    ) -> Tuple[SensitivityInterval, ...]:
        """Return intervals announcing ``knee`` (or every interval if omitted)."""
        intervals = self.intervals(online)
        if knee is None:
            return intervals
        return tuple(self._selected_index[online].get(knee, ()))

    def empty_regions(self, online: bool) -> Tuple[SensitivityInterval, ...]:
        """Intervals where the algorithm announces no knee at all."""
        return tuple(
            interval for interval in self.intervals(online) if interval.is_empty_region
        )

    # ------------------------------------------------------------------
    # Receipt reconciliation
    # ------------------------------------------------------------------
    def validate_receipt(self, receipt: SensitivityReceipt) -> ReceiptVerdict:
        """Check one receipt against the curve and explain its valid range.

        The receipt is valid when its recorded sensitivity reproduces its
        announced native result. The returned intervals are the full
        sensitivity ranges producing the announced result, independent of the
        recorded value, so a corrected receipt still gets an explicit range.
        """
        include_trajectory = bool(
            receipt.all_knees
            or receipt.all_norm_knees
            or receipt.all_knees_y
            or receipt.all_norm_knees_y
        )
        selection = self.evaluate(
            receipt.S, receipt.online, include_trajectory=include_trajectory
        )
        mismatches = self._compare(receipt, selection)
        valid = not mismatches
        intervals = self._intervals_matching_receipt(receipt)
        endpoint_pressed = self.endpoint_pressed(receipt.S)
        boundary_pressed = self.boundary_pressed(receipt.S)
        return ReceiptVerdict(
            receipt=receipt,
            valid=valid,
            native_selection=selection,
            intervals=tuple(intervals),
            endpoint_pressed=endpoint_pressed,
            boundary_pressed=boundary_pressed,
            mismatches=tuple(mismatches),
        )

    def _intervals_matching_receipt(
        self, receipt: SensitivityReceipt
    ) -> List[SensitivityInterval]:
        self.intervals(receipt.online)
        return list(
            self._selected_index[receipt.online].get(receipt.knee, ())
        )

    @staticmethod
    def _selected_signature(receipt: SensitivityReceipt) -> Tuple[Any, ...]:
        """The native result actually selected (the announced knee point)."""
        return (
            receipt.online,
            receipt.knee,
            receipt.norm_knee,
            receipt.knee_y,
            receipt.norm_knee_y,
        )

    @staticmethod
    def _compare(receipt: SensitivityReceipt, selection: Selection) -> List[str]:
        mismatches: List[str] = []
        scalar_fields = (
            ("knee", receipt.knee, selection.knee),
            ("norm_knee", receipt.norm_knee, selection.norm_knee),
            ("knee_y", receipt.knee_y, selection.knee_y),
            ("norm_knee_y", receipt.norm_knee_y, selection.norm_knee_y),
        )
        for name, claimed, native in scalar_fields:
            if not _native_equal(claimed, native):
                mismatches.append(
                    f"{name}: receipt claims {claimed!r}, native result is {native!r}"
                )
        sequence_fields = (
            ("all_knees", receipt.all_knees, selection.all_knees),
            ("all_norm_knees", receipt.all_norm_knees, selection.all_norm_knees),
            ("all_knees_y", receipt.all_knees_y, selection.all_knees_y),
            ("all_norm_knees_y", receipt.all_norm_knees_y, selection.all_norm_knees_y),
        )
        for name, claimed, native in sequence_fields:
            claimed_tuple = tuple(claimed)
            if claimed_tuple and claimed_tuple != tuple(native):
                mismatches.append(
                    f"{name}: receipt claims {list(claimed_tuple)!r}, "
                    f"native result is {list(native)!r}"
                )
        return mismatches

    def common_settings(
        self, receipts: Iterable[SensitivityReceipt]
    ) -> Tuple[CommonSettings, ...]:
        """Find the exact settings each consistent receipt group shares.

        Receipts are grouped by the native knee point they actually select.
        A group is kept only when some sensitivity interval reproduces that
        point, so every member shares one identical native result even if
        their online knee trajectories differ.
        """
        receipts = list(receipts)
        groups: Dict[Tuple[Any, ...], List[SensitivityReceipt]] = {}
        for receipt in receipts:
            groups.setdefault(self._selected_signature(receipt), []).append(receipt)

        settings: List[CommonSettings] = []
        for signature, group in groups.items():
            online = bool(signature[0])
            representative = group[0]
            intervals = self._intervals_matching_receipt(representative)
            if not intervals:
                continue
            settings.append(
                CommonSettings(
                    online=online,
                    intervals=tuple(intervals),
                    knee=representative.knee,
                    receipt_ids=tuple(receipt.receipt_id for receipt in group),
                )
            )
        settings.sort(key=lambda item: (item.online, _none_sort_key(item.knee)))
        return tuple(settings)

    def explain_conflict(
        self, receipts: Sequence[SensitivityReceipt]
    ) -> Optional[ReceiptConflict]:
        """Build candidate-peak evidence when receipts cannot share a setting.

        A conflict is reported when one mode's receipts announce different
        native results, or when an announced result has no reproducing
        sensitivity. Evidence cites the real difference-curve peaks, their
        exact critical sensitivities (with open/closed boundary semantics) and
        active windows.
        """
        if not receipts:
            return None
        if len({receipt.online for receipt in receipts}) != 1:
            modes = sorted({receipt.online for receipt in receipts})
            return ReceiptConflict(
                receipt_ids=tuple(receipt.receipt_id for receipt in receipts),
                online=receipts[0].online,
                requested={receipt.receipt_id: receipt.knee for receipt in receipts},
                candidates=(),
                message=(
                    f"Receipts mix online modes {modes}; no single "
                    "mode/sensitivity setting covers them."
                ),
            )

        online = receipts[0].online
        selected = {self._selected_signature(receipt) for receipt in receipts}
        if len(selected) <= 1 and all(
            self._intervals_matching_receipt(receipt) for receipt in receipts
        ):
            return None

        requested = {receipt.receipt_id: receipt.knee for receipt in receipts}
        evidence_indices: set = set()
        lines = ["No single sensitivity reproduces every receipt in this group."]
        for receipt in receipts:
            native = self.evaluate(receipt.S, online)
            evidence_indices.update(self.fired_indices(receipt.S))
            matching = self._intervals_matching_receipt(receipt)
            if matching:
                ranges = ", ".join(interval.format_edges() for interval in matching)
                lines.append(
                    f"- {receipt.receipt_id}: announces knee {receipt.knee!r}; "
                    f"reproduced only for S in {ranges}; recorded S={receipt.S!r}"
                )
            else:
                lines.append(
                    f"- {receipt.receipt_id}: announces knee {receipt.knee!r}, "
                    "which no sensitivity produces on this curve; "
                    f"recorded S={receipt.S!r} actually selects knee {native.knee!r}"
                )
            for position in self._live_positions_by_x.get(receipt.knee, ()):
                evidence_indices.add(self._live[position].index)
        candidates = tuple(
            self._by_index[index] for index in sorted(evidence_indices)
        )
        return ReceiptConflict(
            receipt_ids=tuple(receipt.receipt_id for receipt in receipts),
            online=online,
            requested=requested,
            candidates=candidates,
            message="\n".join(lines),
        )

    def reconcile(
        self, receipts: Iterable[SensitivityReceipt]
    ) -> ReconciliationReport:
        """Validate every receipt and produce the full interpretation."""
        receipts = list(receipts)
        verdicts = tuple(self.validate_receipt(receipt) for receipt in receipts)
        common = self.common_settings(receipts)

        conflicts: List[ReceiptConflict] = []
        for online in sorted({receipt.online for receipt in receipts}):
            group = [receipt for receipt in receipts if receipt.online == online]
            conflict = self.explain_conflict(group)
            if conflict is not None:
                conflicts.append(conflict)

        empty = self.empty_regions(False) + self.empty_regions(True)
        return ReconciliationReport(
            fingerprint=self.fingerprint,
            verdicts=verdicts,
            common_settings=common,
            conflicts=tuple(conflicts),
            empty_regions=empty,
        )

    # ------------------------------------------------------------------
    # Auditing and bookkeeping
    # ------------------------------------------------------------------
    def native_audit(self, receipt: SensitivityReceipt) -> SensitivityReceipt:
        """Re-run ``KneeLocator`` itself and capture what it really announces."""
        locator = KneeLocator(
            self.x,
            self.y,
            S=receipt.S,
            curve=self.curve,
            direction=self.direction,
            interp_method=self.interp_method,
            polynomial_degree=self.polynomial_degree,
            online=receipt.online,
        )
        return SensitivityReceipt.from_locator(
            receipt.receipt_id, locator, note=receipt.note
        )

    def memory_bytes(self) -> int:
        """Retained array memory in bytes (excludes Python object overhead)."""
        arrays = (
            self.x,
            self.y,
            self.x_normalized,
            self.y_normalized,
            self.y_difference,
            self._window_min,
            self._peak_yd,
            self._event,
            self._live_index,
            self._at_endpoint,
            self._minima_arr,
        )
        return int(sum(np.asarray(array).nbytes for array in arrays))

    def to_dict(self) -> Dict[str, Any]:
        """JSON-serializable representation of the profile and its map."""
        return {
            "fingerprint": self.fingerprint,
            "settings": {
                "curve": self.curve,
                "direction": self.direction,
                "interp_method": self.interp_method,
                "polynomial_degree": self.polynomial_degree,
            },
            "x": np.asarray(self.x, dtype=float).tolist(),
            "y": np.asarray(self.y, dtype=float).tolist(),
            "candidates": [
                {
                    "index": c.index,
                    "x": _to_native(c.x),
                    "norm_x": _to_native(c.norm_x),
                    "y": _to_native(c.y),
                    "norm_y": _to_native(c.norm_y),
                    "critical_S": c.critical_S,
                    "fires_at_critical": c.fires_at_critical,
                    "window": list(c.window),
                    "at_endpoint": c.at_endpoint,
                    "dead": c.dead,
                    "dead_reason": c.dead_reason,
                }
                for c in self.candidates
            ],
        }


class ReceiptReviewer:
    """Incrementally reconcile receipt batches against cached curve profiles.

    The profile (Kneedle preprocessing plus the full sensitivity map) is built
    once per curve. Appending or correcting a receipt only reuses that map, so
    re-checking a batch costs cache lookups plus cheap interval tests instead
    of re-running the whole algorithm for every historical receipt.
    """

    def __init__(
        self,
        profiles: Mapping[str, CurveSensitivityProfile],
        receipts: Iterable[SensitivityReceipt] = (),
    ):
        self._profiles = dict(profiles)
        self._receipts: Dict[str, SensitivityReceipt] = {}
        for receipt in receipts:
            self._add(receipt)

    @classmethod
    def from_curve(
        cls,
        x: Iterable[float],
        y: Iterable[float],
        receipts: Iterable[SensitivityReceipt] = (),
        curve: str = "concave",
        direction: str = "increasing",
        interp_method: str = "interp1d",
        polynomial_degree: int = 7,
    ) -> "ReceiptReviewer":
        """Build a reviewer for a single curve."""
        profile = CurveSensitivityProfile(
            x,
            y,
            curve=curve,
            direction=direction,
            interp_method=interp_method,
            polynomial_degree=polynomial_degree,
        )
        return cls({profile.fingerprint: profile}, receipts)

    def _add(self, receipt: SensitivityReceipt) -> None:
        if receipt.receipt_id in self._receipts:
            raise ValueError(f"Duplicate receipt id: {receipt.receipt_id!r}")
        self._receipts[receipt.receipt_id] = receipt

    @property
    def receipts(self) -> Tuple[SensitivityReceipt, ...]:
        """All receipts currently held by the reviewer."""
        return tuple(self._receipts.values())

    @property
    def profiles(self) -> Tuple[CurveSensitivityProfile, ...]:
        """Cached curve profiles."""
        return tuple(self._profiles.values())

    def append(self, receipt: SensitivityReceipt) -> "ReceiptReviewer":
        """Return a new reviewer with one additional receipt."""
        reviewer = ReceiptReviewer(self._profiles, self._receipts.values())
        reviewer._add(receipt)
        return reviewer

    def corrected(self, receipt: SensitivityReceipt) -> "ReceiptReviewer":
        """Return a new reviewer with one receipt replaced by its correction."""
        if receipt.receipt_id not in self._receipts:
            raise KeyError(f"Unknown receipt id: {receipt.receipt_id!r}")
        remaining = [
            existing
            for existing in self._receipts.values()
            if existing.receipt_id != receipt.receipt_id
        ]
        return ReceiptReviewer(self._profiles, [*remaining, receipt])

    def report(self) -> ReconciliationReport:
        """Reconcile every receipt against the (single) cached curve."""
        return self._require_single_profile().reconcile(self._receipts.values())

    def recheck_appended(
        self, receipt: SensitivityReceipt
    ) -> Tuple["ReceiptReviewer", ReconciliationReport]:
        """Append one receipt and re-check the batch using the cached map."""
        reviewer = self.append(receipt)
        return reviewer, reviewer.report()

    def full_revalidation(self) -> ReconciliationReport:
        """Slow reference path: re-run ``KneeLocator`` for every receipt.

        The native reruns are turned into receipts and reconciled like any
        other batch, giving an independently reproducible baseline.
        """
        profile = self._require_single_profile()
        rerun = [
            profile.native_audit(receipt)
            for receipt in self._receipts.values()
        ]
        return profile.reconcile(rerun)

    def _require_single_profile(self) -> CurveSensitivityProfile:
        if len(self._profiles) != 1:
            raise ValueError(
                "A single-curve reviewer is required for this operation."
            )
        return next(iter(self._profiles.values()))


def _float_range_nonempty(
    lo: float, lo_inclusive: bool, hi: float, hi_inclusive: bool
) -> bool:
    if lo == hi:
        return lo_inclusive and hi_inclusive
    probe = math.nextafter(float(lo), math.inf) if not lo_inclusive else float(lo)
    return probe < hi or (probe == hi and hi_inclusive)


def _native_equal(claimed: Any, native: Any) -> bool:
    if claimed is None or native is None:
        return claimed is None and native is None
    if isinstance(claimed, np.generic):
        claimed = claimed.item()
    if isinstance(native, np.generic):
        native = native.item()
    try:
        return bool(claimed == native)
    except TypeError:
        return False


def _none_sort_key(value: Any) -> Tuple[int, float]:
    if value is None:
        return (1, 0.0)
    return (0, float(value))


def _to_native(value: Any) -> Any:
    """Convert numpy scalars to built-in Python scalars for exact storage."""
    if value is None:
        return None
    if isinstance(value, np.generic):
        return value.item()
    return value
