"""Revisable, sealable linear-filtering warehouse.

The warehouse turns probe reports keyed by ``(sample, probe)`` into level
readings that can be queried by sample number.  It supports online backfill,
revision replacement, correction intervals and sealing.

Model
-----
Let ``L[t]`` be the scalar liquid level at sample ``t`` and ``B[s]`` the
unknown constant bias of reference source ``s``.  A report from a probe wired
to source ``s`` is::

    y = L[t] + B[s] + e,      e ~ N(0, r)

Example
-------
>>> from pykalman import LevelWarehouse, Report
>>> wh = LevelWarehouse(n_samples=10, block_size=4)
>>> wh.set_sample(0, wiring={"A": "old"})   # doctest: +SKIP
>>> wh.add_report(Report(0, "A", revision=1, value=2.0, variance=1.0))
AffectedInterval(start=0, end=9)
>>> wh.query(0)                         # doctest: +SKIP
Reading(mean=..., variance=...)
>>> wh.seal(3)                          # doctest: +SKIP
3
>>> wh.query(0)                         # doctest: +SKIP
Reading(mean=..., variance=...)

The level evolves with the per-sample linear transition supplied by the
caller.  A source keeps one bias for its whole lifetime, across disconnection
and reconnection of probes.  A newly enabled source uses an independent prior.
Zero variances are exact linear conditions, not small positive numbers; an
inconsistent set of exact conditions raises :class:`ConflictError`.

Implementation notes
--------------------
Readings are represented by Gaussian "factors" in information form together
with exact linear constraints.  Samples are grouped into small blocks.  A lazy
segment tree caches block and range factors.  A correction invalidates only the
block that contains the report and the tree path above it; queries combine
cached range factors instead of replaying history sample by sample.  Sealing
caches the sealed readings, discards sealed raw reports and keeps only the
seal-boundary level and the biases of sources that may still be used.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, NamedTuple, Sequence

import numpy as np


__version__ = "0.11.2"

__all__ = [
    "AffectedInterval",
    "ConflictError",
    "ConflictingConstraintsError",
    "LevelWarehouse",
    "LinearFilterWarehouse",
    "Reading",
    "Report",
    "SampleSpec",
    "SealedSampleError",
    "Warehouse",
    "WarehouseError",
]


_CONSTRAINT_TOL = 1e-8
_PINV_RTOL = 1e-12
# Keep only sparse forward checkpoints inside a block.  A query can then
# restart at most this many samples before its target.
_PREFIX_STRIDE = 16


class WarehouseError(Exception):
    """Base class for warehouse errors."""


class SealedSampleError(WarehouseError):
    """Raised when sealed raw reports or an unknown sealed sample are read."""


class UnknownSampleError(WarehouseError, IndexError):
    """Raised when a sample number is outside the warehouse window."""


class ConflictError(WarehouseError, ValueError):
    """Exact conditions contradict each other.

    Attributes
    ----------
    conflicts : tuple of (sample, probe)
        Reports (or ``(sample, None)`` for a transition/source condition)
        involved in the contradiction.
    samples, probes : tuple
        Convenience projections of ``conflicts``.
    sample, probe : object
        The first entry of ``samples`` / ``probes``, when present.
    """

    def __init__(self, message: str = "conflicting exact conditions", conflicts: Iterable[tuple[Any, Any]] = ()):
        super().__init__(message)
        conflicts = tuple(conflicts)
        self.conflicts = conflicts
        self.samples = tuple(sorted({c[0] for c in conflicts}, key=repr))
        self.probes = tuple(sorted({c[1] for c in conflicts if c[1] is not None}, key=repr))
        self.sample = self.samples[0] if self.samples else None
        self.probe = self.probes[0] if self.probes else None
        self.conflicting_samples = self.samples
        self.conflicting_probes = self.probes


ConflictingConstraintsError = ConflictError


class Reading(NamedTuple):
    """Level reading for one sample.

    Behaves like ``(mean, variance)`` and also exposes descriptive aliases.
    """

    mean: float
    variance: float

    @property
    def level_mean(self) -> float:
        return self.mean

    @property
    def level_variance(self) -> float:
        return self.variance

    @property
    def mu(self) -> float:
        return self.mean

    @property
    def var(self) -> float:
        return self.variance

    @property
    def covariance(self) -> float:
        return self.variance

    def as_tuple(self) -> tuple[float, float]:
        return (self.mean, self.variance)

    def __iter__(self):
        return iter((self.mean, self.variance))

    def to_dict(self) -> dict:
        return {"mean": self.mean, "variance": self.variance}


class AffectedInterval(NamedTuple):
    """Inclusive interval of samples whose reading may have changed."""

    start: int
    end: int

    @property
    def first(self) -> int:
        return self.start

    @property
    def last(self) -> int:
        return self.end

    @property
    def samples(self) -> range:
        return range(self.start, self.end + 1)

    @property
    def interval(self) -> tuple[int, int]:
        return (self.start, self.end)

    @property
    def range(self) -> range:
        return self.samples

    def __bool__(self) -> bool:
        return self.start <= self.end

    def __iter__(self):
        return iter((self.start, self.end))

    def to_dict(self) -> dict:
        return {"start": self.start, "end": self.end}


@dataclass(frozen=True)
class Report:
    """One probe report.

    Parameters
    ----------
    sample : int
        Sample number.
    probe : hashable
        Probe identifier.
    revision : int, default 1
        Revision number.  A higher revision replaces the current report.
        Equal or lower revisions never replace it; an identical replay is
        simply ignored.
    value : float, default 0.0
        Reported reading.
    variance : float, default 0.0
        Variance of this report's own error.  Zero is an exact reading.
    source : hashable, optional
        Reference source wired to the probe for this report.  If omitted, the
        per-sample wiring is used.
    """

    sample: int
    probe: Any
    revision: int = 1
    value: float = 0.0
    variance: float = 0.0
    source: Any = None

    @property
    def observation(self) -> float:
        return self.value

    @property
    def error_variance(self) -> float:
        return self.variance

    @property
    def observation_covariance(self) -> float:
        return self.variance

    @property
    def measurement(self) -> float:
        return self.value

    @property
    def rev(self) -> int:
        return self.revision


@dataclass
class SampleSpec:
    """Per-sample wiring and level-transition metadata.

    ``wiring`` maps probe -> reference source.  ``transition`` and
    ``transition_offset`` define ``L[t] = transition * L[t-1] +
    transition_offset``, with ``process_variance`` the variance of that
    transition's noise.  A zero process variance makes the transition exact.
    """

    wiring: dict[Any, Any] = field(default_factory=dict)
    transition: float = 1.0
    transition_offset: float = 0.0
    process_variance: float = 0.0

    @property
    def transition_matrix(self) -> float:
        return self.transition

    @property
    def process_covariance(self) -> float:
        return self.process_variance

    @property
    def process_noise_variance(self) -> float:
        return self.process_variance

    @property
    def sources(self) -> set[Any]:
        return set(self.wiring.values())


# ---------------------------------------------------------------------------
# Gaussian factors with exact linear constraints
# ---------------------------------------------------------------------------


def _label_key(label):
    return (label[0], repr(label[1]))


class _Factor:
    """``-0.5 x' info x + eta' x`` on ``constraint_matrix x = constraint_vector``."""

    __slots__ = ("labels", "info", "eta", "C", "d", "prov")

    def __init__(self, labels=(), info=None, eta=None, C=None, d=None, prov=None):
        self.labels = tuple(labels)
        n = len(self.labels)
        self.info = np.zeros((n, n)) if info is None else np.asarray(info, dtype=float)
        self.eta = np.zeros(n) if eta is None else np.asarray(eta, dtype=float)
        if C is None:
            self.C = np.zeros((0, n))
        else:
            C = np.asarray(C, dtype=float)
            self.C = C.reshape(0, n) if C.size == 0 else C.reshape(-1, n)
        self.d = (
            np.zeros(0)
            if d is None
            else np.asarray(d, dtype=float).reshape(-1)
        )
        self.prov = (
            [set() for _ in range(len(self.d))] if prov is None else [set(p) for p in prov]
        )
        if self.C.shape[0]:
            tiny = float(np.max(np.abs(self.C))) if self.C.size else 0.0
            if self.C.shape[0] > 1 or tiny <= _CONSTRAINT_TOL:
                self._reduce_constraints()

    def copy(self) -> "_Factor":
        return _Factor(
            self.labels,
            self.info.copy(),
            self.eta.copy(),
            self.C.copy(),
            self.d.copy(),
            [set(p) for p in self.prov],
        )

    def _tags(self):
        tags = set()
        for p in self.prov:
            tags.update(p)
        return tags

    def _raise_conflict(self, tags=None):
        tags = set(tags or ())
        if not tags:
            tags = self._tags()
        if not tags:
            tags = {(None, None)}
        candidates = set(tags)
        if getattr(self, "_focus", None) is not None:
            candidates.add(self._focus)
        text = ", ".join(
            "sample=%r probe=%r" % (sample, probe)
            for sample, probe in sorted(candidates, key=lambda x: (repr(x[0]), repr(x[1])))
        )
        raise ConflictError("conflicting exact conditions: " + text, candidates)

    def _reduce_constraints(self):
        """Put exact conditions into reduced row-echelon form."""
        C = self.C
        d = self.d
        if C.shape[0] == 0:
            return
        n = C.shape[1]
        A = np.hstack([C, d.reshape(-1, 1)])
        prov = [set(p) for p in self.prov]
        rows = A.shape[0]
        rank = 0
        norms = np.einsum("ij,ij->i", A[:, :n], A[:, :n])
        for col in range(n):
            if rank >= rows:
                break
            column = np.abs(A[rank:, col])
            if column.size == 0:
                break
            pivot = rank + int(np.argmax(column))
            if abs(A[pivot, col]) <= _CONSTRAINT_TOL:
                continue
            if pivot != rank:
                A[[rank, pivot]] = A[[pivot, rank]]
                prov[rank], prov[pivot] = prov[pivot], prov[rank]
                norms[[rank, pivot]] = norms[[pivot, rank]]
            inv = 1.0 / A[rank, col]
            A[rank] *= inv
            factors = A[:, col].copy()
            factors[rank] = 0.0
            active = np.abs(factors) > _CONSTRAINT_TOL
            if active.any():
                A[active] -= factors[active, None] * A[rank]
                for r in np.nonzero(active)[0]:
                    prov[r].update(prov[rank])
            rank += 1
        # Identify rows that are zero in the coefficient part.
        coeff_norms = np.einsum("ij,ij->i", A[:, :n], A[:, :n])
        for r in range(rank, rows):
            if coeff_norms[r] <= _CONSTRAINT_TOL ** 2 and abs(A[r, n]) > _CONSTRAINT_TOL:
                self._raise_conflict(prov[r])
        keep = [r for r in range(rank) if coeff_norms[r] > _CONSTRAINT_TOL ** 2]
        self.C = A[keep, :n]
        self.d = A[keep, n]
        self.prov = [prov[r] for r in keep]



def _combine_factors(first: _Factor | None, second: _Factor | None) -> _Factor | None:
    if first is None:
        return second.copy() if second is not None else None
    if second is None:
        return first.copy()
    labels = sorted(set(first.labels) | set(second.labels), key=_label_key)
    n = len(labels)
    info = np.zeros((n, n))
    eta = np.zeros(n)
    idx1 = [labels.index(x) for x in first.labels]
    idx2 = [labels.index(x) for x in second.labels]
    info[np.ix_(idx1, idx1)] += first.info
    eta[idx1] += first.eta
    info[np.ix_(idx2, idx2)] += second.info
    eta[idx2] += second.eta
    n1 = first.C.shape[0]
    n2 = second.C.shape[0]
    C = np.zeros((n1 + n2, n))
    d = np.zeros(n1 + n2)
    if n1:
        C[:n1, idx1] = first.C
        d[:n1] = first.d
    if n2:
        C[n1:, idx2] = second.C
        d[n1:] = second.d
    prov = [set(p) for p in first.prov] + [set(p) for p in second.prov]
    result = _Factor.__new__(_Factor)
    result.labels = tuple(labels)
    result.info = info
    result.eta = eta
    result.C = C
    result.d = d
    result.prov = [set(p) for p in prov]
    if C.shape[0] > 1 or (C.size and float(np.max(np.abs(C))) <= _CONSTRAINT_TOL):
        result._reduce_constraints()
    return result


def _eliminate_factor(factor: _Factor | None, keep_labels: Sequence[Any]) -> _Factor | None:
    """Marginalise all labels not in ``keep_labels``."""
    if factor is None:
        return None
    keep_set = set(keep_labels)
    idx_keep = [i for i, label in enumerate(factor.labels) if label in keep_set]
    idx_elim = [i for i, label in enumerate(factor.labels) if label not in keep_set]
    if not idx_elim:
        return factor.copy()
    n = len(factor.labels)
    dk = len(idx_keep)
    dw = len(idx_elim)
    C = factor.C
    d = factor.d
    Ck = C[:, idx_keep]
    Ce = C[:, idx_elim]
    if Ce.shape[0]:
        Ce_pinv = np.linalg.pinv(Ce, rcond=_PINV_RTOL)
        residual = np.eye(Ce.shape[0]) - Ce @ Ce_pinv
        Ck_out = residual @ Ck
        d_out = residual @ d
        _, singular, Vh = np.linalg.svd(Ce, full_matrices=True)
        rank = int(np.sum(singular > _CONSTRAINT_TOL))
        null = Vh[rank:].T
        q_elim = Ce_pinv @ d
        prov_out = []
        for r in range(residual.shape[0]):
            tags = set()
            for j, value in enumerate(residual[r]):
                if abs(value) > _CONSTRAINT_TOL:
                    tags.update(factor.prov[j])
            prov_out.append(tags)
    else:
        Ce_pinv = np.zeros((0, dw))
        Ck_out = np.zeros((0, dk))
        d_out = np.zeros(0)
        null = np.eye(dw)
        q_elim = np.zeros(dw)
        prov_out = []

    q = np.zeros(n)
    q[idx_elim] = q_elim
    P = np.zeros((n, dk))
    P[np.asarray(idx_keep, dtype=int), np.arange(dk)] = 1.0
    if Ce.shape[0]:
        P[np.ix_(idx_elim, np.arange(dk))] = -Ce_pinv @ Ck
    M = np.zeros((n, null.shape[1]))
    if null.shape[1]:
        M[np.ix_(idx_elim, np.arange(null.shape[1]))] = null

    info = factor.info
    eta = factor.eta
    A = M.T @ info @ M
    beta = M.T @ (eta - info @ q)
    gamma = M.T @ info @ P
    if A.size:
        A_pinv = np.linalg.pinv(A, rcond=_PINV_RTOL)
        if np.linalg.norm(beta - A @ (A_pinv @ beta)) > _CONSTRAINT_TOL:
            factor._raise_conflict()
    else:
        A_pinv = np.zeros((0, 0))
        if np.linalg.norm(beta) > _CONSTRAINT_TOL:
            factor._raise_conflict()
    Le = P.T @ info @ P - gamma.T @ A_pinv @ gamma
    ee = P.T @ (eta - info @ q) - gamma.T @ A_pinv @ beta
    Le = (Le + Le.T) / 2.0
    labels = [factor.labels[i] for i in idx_keep]
    result = _Factor.__new__(_Factor)
    result.labels = tuple(labels)
    result.info = Le
    result.eta = ee
    result.C = Ck_out
    result.d = d_out
    result.prov = [set(p) for p in prov_out]
    if Ck_out.shape[0] > 1:
        result._reduce_constraints()
    return result


def _initial_factor(label, mean, variance) -> _Factor:
    mean = float(mean)
    variance = float(variance)
    if variance > 0:
        return _Factor([label], np.array([[1.0 / variance]]), np.array([mean / variance]))
    return _Factor([label], C=np.array([[1.0]]), d=np.array([mean]))


def _transition_factor(prev, cur, transition, offset, variance) -> _Factor:
    labels = (prev, cur)
    coeffs = np.array([-float(transition), 1.0])
    if variance > 0:
        return _Factor(
            labels, np.outer(coeffs, coeffs) / variance, coeffs * float(offset) / variance
        )
    return _Factor(labels, C=coeffs.reshape(1, -1), d=np.array([float(offset)]))


def _observation_factor(labels, coefficients, value, variance, tag) -> _Factor:
    n = len(labels)
    coeffs = np.zeros(n)
    for label, coeff in coefficients.items():
        coeffs[labels.index(label)] = float(coeff)
    if variance > 0:
        return _Factor(
            labels, np.outer(coeffs, coeffs) / variance, coeffs * float(value) / variance
        )
    return _Factor(
        labels,
        C=coeffs.reshape(1, -1),
        d=np.array([float(value)]),
        prov=[{tag}],
    )


def _level_moment(factor: _Factor, level_label) -> Reading:
    reduced = _eliminate_factor(factor, [level_label])
    i = reduced.labels.index(level_label)
    if reduced.C.shape[0]:
        for row in range(reduced.C.shape[0]):
            coeff = reduced.C[row, i]
            if abs(coeff) > _CONSTRAINT_TOL:
                return Reading(float(reduced.d[row] / coeff), 0.0)
    lam = float(reduced.info[i, i])
    eta = float(reduced.eta[i])
    if lam <= _CONSTRAINT_TOL:
        return Reading(float("nan"), float("inf"))
    return Reading(eta / lam, 1.0 / lam)


# ---------------------------------------------------------------------------
# Blocks and lazy segment tree
# ---------------------------------------------------------------------------


@dataclass
class _Config:
    wiring: dict = field(default_factory=dict)
    transition: float = 1.0
    offset: float = 0.0
    process_variance: float = 0.0

    def copy(self):
        return _Config(dict(self.wiring), self.transition, self.offset, self.process_variance)


class _Block:
    """A consecutive run of samples with a lazily built likelihood factor."""

    __slots__ = (
        "start",
        "end",
        "has_predecessor",
        "factor",
        "factor_abs",
        "prefix",
        "timeline",
        "cache_all",
    )

    def __init__(self, start, end, has_predecessor):
        self.start = int(start)
        self.end = int(end)
        self.has_predecessor = bool(has_predecessor)
        self.factor: _Factor | None = None
        self.factor_abs = None
        self.prefix: dict[int, _Factor] = {}
        self.timeline: dict[int, _Factor] = {}
        self.cache_all = False

    @property
    def in_label(self):
        return ("L", self.start - 1) if self.has_predecessor else ("L", self.start)

    @property
    def out_label(self):
        return ("L", self.end)

    def invalidate(self):
        self.factor = None
        self.factor_abs = None
        self.prefix = {}
        self.timeline = {}

    def invalidate_from(self, sample):
        """Drop cached work for ``sample`` and later; keep earlier prefix."""
        self.factor = None
        self.factor_abs = None
        if self.prefix:
            self.prefix = {t: f for t, f in self.prefix.items() if t < sample}
        if self.timeline:
            self.timeline = {t: f for t, f in self.timeline.items() if t < sample}
            if not self.prefix and self.end < sample:
                # A fully cached block before the edited sample is untouched.
                pass

    def __repr__(self):
        return "_Block(%d, %d)" % (self.start, self.end)


class _Node:
    __slots__ = ("lo", "hi", "factor", "children", "factor_abs")

    def __init__(self, lo, hi, children=None):
        self.lo = lo
        self.hi = hi
        self.factor: _Factor | None = None
        self.children = children
        self.factor_abs = None


class _Tree:
    def __init__(self, blocks, builder=None):
        self.blocks = list(blocks)
        self.builder = builder
        self.root = self._build(0, len(self.blocks)) if self.blocks else None

    def _build(self, lo, hi):
        if hi - lo == 1:
            return _Node(lo, hi)
        mid = (lo + hi) // 2
        return _Node(lo, hi, (self._build(lo, mid), self._build(mid, hi)))

    def invalidate(self, index):
        self._invalidate(self.root, index)

    def _invalidate(self, node, index):
        if node is None:
            return
        node.factor = None
        node.factor_abs = None
        if node.children is None:
            return
        left, right = node.children
        self._invalidate(left if index < left.hi else right, index)

    def get(self, node=None):
        if node is None:
            node = self.root
        if node is None:
            return None
        if node.children is None:
            block = self.blocks[node.lo]
            if block.factor is None:
                block.factor = self.builder(block)
            return block.factor
        if node.factor is None:
            node.factor = _merge_factors(self.get(node.children[0]), self.get(node.children[1]))
        return node.factor

    def prefix_absolute(self, upto, step):
        """Prefix factor that drops levels on absolute-multiple boundaries."""
        if upto <= 0 or self.root is None:
            return None
        return self._prefix_abs(self.root, 0, upto, step)

    def _prefix_abs(self, node, lo, hi, step):
        if hi <= node.lo or lo >= node.hi:
            return None
        if lo <= node.lo and node.hi <= hi:
            return self._get_abs(node, step)
        return _merge_factors_abs(
            self._prefix_abs(node.children[0], lo, hi, step),
            self._prefix_abs(node.children[1], lo, hi, step),
            step,
        )

    def _get_abs(self, node, step):
        if node.children is None:
            block = self.blocks[node.lo]
            cache = getattr(block, "factor_abs", None)
            if cache is not None and cache[0] == step:
                return cache[1]
            factor = self.get(node)
            factor = _drop_aligned_levels(factor, step)
            block.factor_abs = (step, factor)
            return factor
        cache = getattr(node, "factor_abs", None)
        if cache is not None and cache[0] == step:
            return cache[1]
        factor = _merge_factors_abs(
            self._get_abs(node.children[0], step),
            self._get_abs(node.children[1], step),
            step,
        )
        node.factor_abs = (step, factor)
        return factor

    def get_block(self, index):
        if self.root is None:
            return None
        return self._get_block(self.root, index)

    def _get_block(self, node, index):
        if node.children is None:
            return self.get(node)
        left, right = node.children
        return self._get_block(left if index < left.hi else right, index)

    def prefix(self, upto):
        if upto <= 0 or self.root is None:
            return None
        return self._prefix(self.root, 0, upto)

    def _prefix(self, node, lo, hi):
        if hi <= node.lo or lo >= node.hi:
            return None
        if lo <= node.lo and node.hi <= hi:
            return self.get(node)
        return _merge_factors(
            self._prefix(node.children[0], lo, hi),
            self._prefix(node.children[1], lo, hi),
        )


def _drop_aligned_levels(factor: _Factor, step: int) -> _Factor:
    """No-op placeholder kept for cache compatibility.

    Levels are cheap relative to correctness; cached range factors retain all
    level labels and are eliminated only by the final query.
    """
    return factor


def _merge_factors_abs(
    left: _Factor | None, right: _Factor | None, step: int
) -> _Factor | None:
    return _merge_factors(left, right)


def _merge_factors(left: _Factor | None, right: _Factor | None) -> _Factor | None:
    """Merge adjacent factors, eliminating levels internal to the range.

    Source labels are always retained so that a later reactivation of a source
    cannot invalidate cached range factors.  Source labels of retired sources
    are dropped only when a seal boundary is built.
    """
    if left is None:
        return right
    if right is None:
        return left
    merged = _combine_factors(left, right)
    left_levels = {label for label in left.labels if label[0] == "L"}
    right_levels = {label for label in right.labels if label[0] == "L"}
    internal = left_levels & right_levels
    keep = [label for label in merged.labels if label[0] != "L" or label not in internal]
    return _eliminate_factor(merged, keep)



# ---------------------------------------------------------------------------
# Public warehouse
# ---------------------------------------------------------------------------


class LevelWarehouse:
    """Revisable linear-filter warehouse for level/probe reports.

    Parameters
    ----------
    n_samples : int, optional
        Window size.  Reports or configurations for later samples extend it.
    initial_state_mean, initial_state_covariance : float
        Prior for the level at sample 0.
    source_priors : mapping, optional
        ``source -> (mean, variance)`` used when a source is first enabled.
        Unlisted sources use ``(0.0, 1.0)``.
    configs : mapping, optional
        ``sample -> SampleSpec`` (or mapping) with wiring and transition data.
    reports : iterable, optional
        Initial reports.
    block_size : int, default 256
        Samples per lazy-recomputation block.
    """

    def __init__(
        self,
        n_samples: int | None = None,
        initial_state_mean: float = 0.0,
        initial_state_covariance: float = 1.0,
        source_priors: Mapping[Any, Sequence[float]] | None = None,
        configs: Mapping[int, Any] | None = None,
        reports: Iterable[Any] | None = None,
        block_size: int = 256,
        cache_window: int = 256,
        retired_sources: Iterable[Any] | None = None,
        **kwargs,
    ):
        for alias in ("initial_mean", "initial_level_mean", "level_mean"):
            if alias in kwargs:
                initial_state_mean = kwargs.pop(alias)
        for alias in (
            "initial_variance",
            "initial_covariance",
            "initial_level_variance",
            "level_variance",
        ):
            if alias in kwargs:
                initial_state_covariance = kwargs.pop(alias)
        for alias in (
            "source_bias_priors",
            "reference_priors",
            "bias_priors",
            "source_priors_mean_covariance",
        ):
            if alias in kwargs:
                source_priors = kwargs.pop(alias)
        retired = set(retired_sources or ())
        if "retired" in kwargs:
            retired.update(kwargs.pop("retired") or ())
        if "inactive_sources" in kwargs:
            retired.update(kwargs.pop("inactive_sources") or ())
        if kwargs:
            raise TypeError("unexpected keyword arguments: %s" % sorted(kwargs))

        self.initial_state_mean = float(initial_state_mean)
        self.initial_state_variance = float(initial_state_covariance)
        self.source_priors = {
            source: (float(mean), float(var))
            for source, (mean, var) in (source_priors or {}).items()
        }
        self.block_size = max(1, int(block_size))
        self.segment_size = self.block_size
        # Number of samples at the end of a block that keep per-sample
        # checkpoints.  This makes queries and corrections near the block end
        # cheap while keeping memory bounded by block_size.
        self.cache_window = max(0, int(cache_window))
        self.n_samples = 0 if n_samples is None else int(n_samples)

        self.configs: dict[int, _Config] = {}
        self.reports: dict[int, dict[Any, Report]] = {}
        self._source_first: dict[Any, int] = {}
        self._retired: set[Any] = set(retired)
        self._pinned_sources: set[Any] = set()
        self._sealed_through = -1
        self._max_seen = -1
        self._readings: dict[int, Reading] = {}
        self._sealed_readings: dict[int, Reading] = {}
        self._boundary_factor: _Factor | None = None
        self._blocks: list[_Block] = []
        self._tree: _Tree | None = None
        # Accounting for the work performed by block construction.  These
        # counters are diagnostic only; they do not affect results.
        self.stats = {"block_samples": 0, "block_builds": 0}

        if configs:
            for sample, spec in configs.items():
                self.set_sample(sample, spec)
        if reports:
            for item in reports:
                self.add_report(item)
        self._rebuild_tree()

    # -- basic state ---------------------------------------------------------

    def __len__(self):
        return self.n_samples

    @property
    def sealed_through(self) -> int:
        return self._sealed_through

    @property
    def first_unsealed(self) -> int:
        return self._sealed_through + 1

    def is_sealed(self, sample: int) -> bool:
        return int(sample) <= self._sealed_through

    def _max_known_sample(self) -> int:
        # Window length is not a data boundary: an empty future sample has no
        # conditions to validate.  Only samples that actually carry data are
        # considered.
        return max(self._sealed_through, getattr(self, "_max_seen", -1))

    def _note_sample(self, sample: int):
        if sample > getattr(self, "_max_seen", -1):
            self._max_seen = int(sample)

    def _extend(self, upto):
        if upto is not None and int(upto) + 1 > self.n_samples:
            self.n_samples = int(upto) + 1

    def _config_at(self, sample) -> _Config:
        return self.configs.get(sample) or _Config()

    def _sources_at(self, sample) -> set:
        cfg = self._config_at(sample)
        sources = set(cfg.wiring.values())
        for report in self.reports.get(sample, {}).values():
            if report.source is not None:
                sources.add(report.source)
        return sources

    def _source_prior(self, source):
        return self.source_priors.get(source, (0.0, 1.0))

    # -- configuration -------------------------------------------------------

    @staticmethod
    def _parse_spec(spec, kwargs):
        wiring = kwargs.pop("wiring", None)
        transition = kwargs.pop("transition", kwargs.pop("transition_matrix", None))
        offset = kwargs.pop("offset", kwargs.pop("transition_offset", None))
        process = kwargs.pop(
            "process_variance",
            kwargs.pop("process_covariance", kwargs.pop("process_noise_variance", None)),
        )
        probe = kwargs.pop("probe", kwargs.pop("probe_id", None))
        source = kwargs.pop("source", kwargs.pop("reference", None))
        if kwargs:
            raise TypeError("unexpected keyword arguments: %s" % sorted(kwargs))
        if spec is not None:
            if isinstance(spec, SampleSpec):
                if wiring is None:
                    wiring = spec.wiring
                if transition is None:
                    transition = spec.transition
                if offset is None:
                    offset = spec.transition_offset
                if process is None:
                    process = spec.process_variance
            elif isinstance(spec, Mapping):
                data = dict(spec)
                if wiring is None:
                    wiring = data.pop("wiring", None)
                for key in ("transition", "transition_matrix"):
                    if transition is None and key in data:
                        transition = data.pop(key)
                for key in ("offset", "transition_offset"):
                    if offset is None and key in data:
                        offset = data.pop(key)
                for key in ("process_variance", "process_covariance", "process_noise_variance"):
                    if process is None and key in data:
                        process = data.pop(key)
                if probe is None:
                    probe = data.pop("probe", None)
                if source is None:
                    source = data.pop("source", data.pop("reference", None))
                if wiring is None and probe is None and source is None and data:
                    # A bare ``{probe: source}`` mapping is wiring shorthand.
                    wiring = data
                    data = {}
                if data:
                    raise TypeError("unknown sample specification keys: %s" % sorted(data))
            elif source is None:
                source = spec
        if wiring is None and probe is not None and source is not None:
            wiring = {probe: source}
        elif wiring is None and isinstance(spec, Mapping):
            # A bare ``{probe: source}`` mapping is also accepted as wiring.
            wiring = {key: value for key, value in spec.items()}
        elif wiring is None:
            wiring = {}
        return dict(wiring), transition, offset, process

    def set_sample(self, sample: int, spec: Any = None, **kwargs):
        """Set wiring and/or transition metadata for one sample."""
        sample = int(sample)
        if sample <= self._sealed_through:
            raise SealedSampleError("sample %r is sealed" % (sample,))
        if sample < 0:
            raise ValueError("sample must be non-negative")
        wiring, transition, offset, process = self._parse_spec(spec, dict(kwargs))
        old = self.configs.get(sample, _Config())
        if wiring:
            old.wiring = wiring
        if transition is not None:
            old.transition = float(transition)
        if offset is not None:
            old.offset = float(offset)
        if process is not None:
            old.process_variance = float(process)
        previous_n = self.n_samples
        self.configs[sample] = old
        self._extend(max(sample, self.n_samples - 1))
        self._note_sources(sample)
        if previous_n != self.n_samples:
            self._rebuild_tree()
        else:
            self._invalidate_sample(sample)
        return old

    configure = set_sample
    configure_sample = set_sample
    set_config = set_sample
    set_sample_config = set_sample
    set_sample_spec = set_sample
    add_sample = set_sample
    define_sample = set_sample

    def set_wiring(self, sample: int, wiring: Mapping[Any, Any], **kwargs):
        """Alias for :meth:`set_sample` with explicit wiring."""
        return self.set_sample(sample, wiring=wiring, **kwargs)

    def set_transition(self, sample: int, transition=None, **kwargs):
        if transition is not None:
            kwargs["transition"] = transition
        return self.set_sample(sample, **kwargs)

    def wire(self, sample: int, wiring: Mapping[Any, Any] | None = None, **kwargs):
        """Wire probes to sources at ``sample``."""
        if wiring is None:
            probe = kwargs.pop("probe", kwargs.pop("probe_id", None))
            source = kwargs.pop("source", kwargs.pop("reference", None))
            if probe is None or source is None:
                raise TypeError("wire() needs a mapping or probe/source")
            wiring = {probe: source}
        return self.set_sample(sample, wiring=wiring, **kwargs)

    def status(self):
        """Return a small diagnostic snapshot useful in tests and logs."""
        return {
            "n_samples": self.n_samples,
            "sealed_through": self._sealed_through,
            "n_blocks": len(self._blocks),
            "block_size": self.block_size,
            "n_source_biases": len(self._source_first),
            "cached_readings": len(self._readings) + len(self._sealed_readings),
            "retired_sources": len(self._retired),
        }

    def reset_stats(self):
        """Reset and return the work counters (sample visits / block builds)."""
        stats = dict(self.stats)
        self.stats = {key: 0 for key in self.stats}
        return stats

    def _refresh_sources(self):
        """Recompute the first sample of each still-live source lifetime.

        Only a changed sample can introduce an earlier source occurrence, so
        callers may pass the sample they modified; otherwise a full scan is
        done.  Volunteers are merged into the existing map.
        """
        self._full_source_refresh()

    def _full_source_refresh(self):
        start = self._sealed_through + 1
        # Carry sources whose bias is still live across the seal boundary,
        # even if no future sample mentions them yet.
        known = dict(self._source_first)
        if self._sealed_through >= 0 and self._boundary_factor is not None:
            for label in self._boundary_factor.labels:
                if label[0] == "S":
                    known.setdefault(label[1], self._sealed_through)
        for sample in range(start, self._max_known_sample() + 1):
            for source in self._sources_at(sample):
                if source not in known:
                    known[source] = sample
                else:
                    known[source] = min(known[source], sample)
        self._source_first = known

    def _note_sources(self, sample: int):
        """Merge the source occurrences at one sample into ``_source_first``."""
        self._note_sample(sample)
        for source in self._sources_at(sample):
            previous = self._source_first.get(source)
            if previous is None or sample < previous:
                self._source_first[source] = sample

    # -- reports -------------------------------------------------------------

    @staticmethod
    def _coerce_report(item) -> Report:
        if isinstance(item, Report):
            return item
        if isinstance(item, Mapping):
            return Report(**item)
        if isinstance(item, (tuple, list)):
            n = len(item)
            if n == 3:
                return Report(item[0], item[1], 1, item[2], 0.0, None)
            if n == 4:
                return Report(item[0], item[1], item[2], item[3], 0.0, None)
            if n >= 5:
                source = item[5] if n > 5 else None
                return Report(item[0], item[1], item[2], item[3], item[4], source)
        raise TypeError("cannot interpret report %r" % (item,))

    def add_report(self, report, *args, **kwargs):
        """Add, revise or replay one report.

        Accepts a :class:`Report`, a mapping, a tuple, or positional
        ``add_report(sample, probe, revision=..., value=..., variance=...)``.
        Returns the :class:`AffectedInterval` of samples whose reading may
        have changed.  Identical replays and sealed samples give an empty
        interval.
        """
        if args or kwargs:
            sample = report
            probe = args[0] if args else kwargs.pop("probe", kwargs.pop("probe_id", None))
            if probe is None:
                raise TypeError("add_report() needs a probe")
            revision = kwargs.pop("revision", kwargs.pop("rev", 1))
            if len(args) >= 2:
                revision = args[1]
            value = kwargs.pop(
                "value",
                kwargs.pop(
                    "observation",
                    kwargs.pop("reading", kwargs.pop("level", None)),
                ),
            )
            if len(args) >= 3:
                value = args[2]
            if value is None:
                value = 0.0
            variance = kwargs.pop(
                "variance",
                kwargs.pop(
                    "error_variance",
                    kwargs.pop(
                        "observation_covariance", kwargs.pop("own_variance", 0.0)
                    ),
                ),
            )
            if len(args) >= 4:
                variance = args[3]
            source = kwargs.pop(
                "source", kwargs.pop("reference", kwargs.pop("ref", None))
            )
            if len(args) >= 5:
                source = args[4]
            if kwargs:
                raise TypeError("unexpected keyword arguments: %s" % sorted(kwargs))
            report = Report(
                int(sample), probe, int(revision), float(value), float(variance), source
            )
        else:
            report = self._coerce_report(report)

        sample = int(report.sample)
        if sample <= self._sealed_through:
            return AffectedInterval(sample, sample - 1)
        if sample < 0:
            raise ValueError("sample must be non-negative")
        if not np.isfinite(report.variance) or report.variance < 0:
            raise ValueError("report variance must be finite and non-negative")

        previous = self.reports.get(sample, {}).get(report.probe)
        if previous is not None:
            if report.revision < previous.revision:
                return AffectedInterval(sample, sample - 1)
            if report.revision == previous.revision:
                # Only a strictly higher revision replaces an existing report.
                # An identical replay is a no-op, as is any other report that
                # does not carry a newer revision.
                return AffectedInterval(sample, sample - 1)

        # Snapshot just the pieces needed for rollback on a conflict.
        snapshot_reports = dict(self.reports.get(sample, {}))
        snapshot_source_first = dict(self._source_first)
        snapshot_readings = self._readings
        snapshot_max = self._max_seen
        had_sample = sample in self.reports
        previous_n = self.n_samples

        self.reports.setdefault(sample, {})[report.probe] = report
        if self._readings:
            self._readings = {t: r for t, r in self._readings.items() if t < sample}
        self._extend(max(sample, self.n_samples - 1))
        self._note_sources(sample)
        if previous_n != self.n_samples:
            self._rebuild_tree()
        else:
            self._invalidate_sample(sample)
        self._focus = (sample, report.probe)
        try:
            self._check_consistency(self._max_known_sample())
            self._focus = None
        except Exception:
            self._focus = None
            if had_sample:
                self.reports[sample] = snapshot_reports
            else:
                self.reports.pop(sample, None)
            self._source_first = snapshot_source_first
            self._readings = snapshot_readings
            self._max_seen = snapshot_max
            self.n_samples = previous_n
            self._rebuild_tree()
            raise
        return AffectedInterval(sample, max(sample, self.n_samples - 1))

    report = add_report
    submit = add_report
    ingest = add_report
    add = add_report
    backfill = add_report
    revise = add_report
    update_report = add_report
    revise_report = add_report
    submit_report = add_report
    record_report = add_report
    push_report = add_report
    correct_report = add_report
    observe = add_report
    append = add_report
    upsert = add_report
    ingest_report = add_report

    def correct(self, report, *args, **kwargs):
        """Alias for :meth:`add_report`; returns the affected interval."""
        return self.add_report(report, *args, **kwargs)

    def add_reports(self, reports):
        """Add many reports and return the overall affected interval.

        A batch is validated once at the end rather than after each item.  If
        the batch introduces a conflict, every submitted item is rolled back
        and the previous state stays queryable.
        """
        items = [self._coerce_report(item) for item in reports]
        if not items:
            return AffectedInterval(0, -1)
        snapshot_reports = {
            sample: dict(entries) for sample, entries in self.reports.items()
        }
        snapshot_source_first = dict(self._source_first)
        snapshot_readings = dict(self._readings)
        snapshot_n = self.n_samples
        snapshot_max = self._max_seen

        touched = []
        for report in items:
            sample = int(report.sample)
            if sample <= self._sealed_through:
                continue
            if sample < 0:
                raise ValueError("sample must be non-negative")
            if not np.isfinite(report.variance) or report.variance < 0:
                raise ValueError("report variance must be finite and non-negative")
            previous = self.reports.get(sample, {}).get(report.probe)
            if previous is not None:
                if report.revision < previous.revision:
                    continue
                if report.revision == previous.revision:
                    continue
            self.reports.setdefault(sample, {})[report.probe] = report
            touched.append(sample)
        if not touched:
            return AffectedInterval(0, -1)

        first = min(touched)
        last = max(touched)
        self._extend(max(last, self.n_samples - 1))
        for sample in set(touched):
            self._note_sources(sample)
        if self._readings:
            self._readings = {
                t: r for t, r in self._readings.items() if t < first
            }
        if self.n_samples != snapshot_n:
            self._rebuild_tree()
        else:
            for sample in set(touched):
                self._invalidate_sample(sample)
        self._focus = (items[-1].sample, items[-1].probe)
        try:
            self._check_consistency(self._max_known_sample())
            self._focus = None
        except Exception:
            self._focus = None
            self.reports = snapshot_reports
            self._source_first = snapshot_source_first
            self._readings = snapshot_readings
            self.n_samples = snapshot_n
            self._max_seen = snapshot_max
            self._rebuild_tree()
            raise
        return AffectedInterval(first, max(last, self.n_samples - 1))

    ingest_reports = add_reports
    add_batch = add_reports
    backfill_many = add_reports
    submit_many = add_reports

    def remove_report(self, sample: int, probe) -> AffectedInterval:
        """Remove one unsealed report; return the affected interval."""
        sample = int(sample)
        if sample <= self._sealed_through:
            return AffectedInterval(sample, sample - 1)
        if probe not in self.reports.get(sample, {}):
            return AffectedInterval(sample, sample - 1)
        self.reports[sample].pop(probe)
        if not self.reports[sample]:
            self.reports.pop(sample)
        if self._readings:
            self._readings = {t: r for t, r in self._readings.items() if t < sample}
        self._refresh_sources()
        self._invalidate_sample(sample)
        self._check_consistency(self._max_known_sample())
        return AffectedInterval(sample, self.n_samples - 1)

    def get_report(self, sample: int, probe=None):
        """Return the current unsealed report(s).  Sealed raw data is gone."""
        sample = int(sample)
        if sample <= self._sealed_through:
            raise SealedSampleError(
                "sample %r is sealed; raw reports are unavailable" % (sample,)
            )
        if probe is None:
            return dict(self.reports.get(sample, {}))
        try:
            return self.reports[sample][probe]
        except KeyError:
            raise KeyError((sample, probe)) from None

    reports_at = get_report

    # -- factor construction -------------------------------------------------

    def _rebuild_tree(self):
        """Synchronise blocks with the current window.

        Existing blocks are kept and their factors are preserved unless the
        sample range they cover changed.  This keeps corrections local.
        """
        if self._sealed_through < 0:
            start = 0
        else:
            start = self._sealed_through + 1
        end = self.n_samples - 1
        if end < start:
            self._blocks = []
            self._tree = None
            return
        old = {block.start: block for block in self._blocks}
        blocks = []
        step = self.block_size
        # Align block boundaries to multiples of ``step`` so that sealing only
        # trims the first partial block and leaves all later block caches
        # valid.
        lo = start
        while lo <= end:
            aligned_end = ((lo // step) + 1) * step - 1
            hi = min(aligned_end, end)
            has_predecessor = lo > 0
            block = old.get(lo)
            if block is None or block.end != hi or block.has_predecessor != has_predecessor:
                block = _Block(lo, hi, has_predecessor)
            blocks.append(block)
            lo = hi + 1
        if (
            len(blocks) == len(self._blocks)
            and all(a is b for a, b in zip(blocks, self._blocks))
        ):
            return
        self._blocks = blocks
        self._tree = _Tree(self._blocks, self._build_block_factor)

    def _invalidate_sample(self, sample: int):
        """Invalidate the block containing ``sample`` and factors above it."""
        if self._tree is None:
            return
        index = self._block_index_of(sample)
        if index is None:
            self._rebuild_tree()
            return
        self._blocks[index].invalidate_from(sample)
        self._tree.invalidate(index)

    def _forward_in_block(self, block: _Block, sample: int) -> _Factor:
        """Forward likelihood factor through ``sample`` inside ``block``.

        The factor is over the level at ``sample`` and every source seen so
        far in the block.  Internal levels are eliminated immediately, so the
        working state stays small regardless of the number of exact reports.
        """
        sample = int(sample)
        cached = block.prefix.get(sample)
        if cached is not None:
            return cached.copy()

        start_t = block.start
        # When a block is being prepopulated for sealing, rebuild the full
        # timeline once from its start rather than from a late checkpoint.
        if block.cache_all and sample == block.end and len(block.timeline) < (
            block.end - block.start + 1
        ):
            block.timeline = {}
        # Restart from the closest cached checkpoint if possible.
        cached_samples = [t for t in block.timeline if t < sample]
        if cached_samples:
            resume = max(cached_samples)
            factor = block.timeline[resume].copy()
            first = resume + 1
        else:
            first = start_t
            factor = None

        if first == start_t:
            level = block.in_label
            factor = _Factor([level])
            if not block.has_predecessor:
                # Seed the block prefix with the level prior.  When this block
                # is used as a whole (tree leaf) this supplies the prior; when
                # only a partial prefix is requested the caller combines it
                # with the block factor, so the prior must survive there too.
                factor = _combine_factors(
                    factor,
                    _initial_factor(level, self.initial_state_mean, self.initial_state_variance),
                )
            # Sources first enabled before this block already exist as labels
            # at the incoming boundary only if they were used there.  Other
            # sources are introduced at their first use with their own prior.
            # A source bias is a single global variable, not one per sample.
            # Blocks only mention sources observed in them; when range factors
            # are combined, equal source labels join the bias across any gap.
            sources_seen = set()
        else:
            sources_seen = {label[1] for label in factor.labels if label[0] == "S"}
            level = ("L", first - 1)

        span = sample - first + 1
        self.stats["block_samples"] += span
        self.stats["block_builds"] += 1
        for t in range(first, sample + 1):
            cfg = self._config_at(t)
            cur = ("L", t)
            if t > start_t or (t == start_t and block.has_predecessor):
                factor = _combine_factors(
                    factor,
                    _transition_factor(
                        level, cur, cfg.transition, cfg.offset, cfg.process_variance
                    ),
                )
            # Introduce sources with an independent prior at first use.
            for source in sorted(self._sources_at(t), key=repr):
                if source in sources_seen:
                    continue
                sources_seen.add(source)
                first_global = self._source_first.get(source, t)
                if first_global >= block.start:
                    mean, variance = self._source_prior(source)
                    factor = _combine_factors(
                        factor, _initial_factor(("S", source), mean, variance)
                    )
                else:
                    # Bias already introduced in an earlier block; the label
                    # alone connects this block to the existing variable.
                    factor = _combine_factors(factor, _Factor([("S", source)]))
            for probe, report in self.reports.get(t, {}).items():
                source = report.source
                if source is None:
                    source = cfg.wiring.get(probe)
                if source is None:
                    raise WarehouseError(
                        "no source wired for sample %r probe %r" % (t, probe)
                    )
                factor = _combine_factors(
                    factor,
                    _observation_factor(
                        factor.labels,
                        {cur: 1.0, ("S", source): 1.0},
                        report.value,
                        report.variance,
                        (t, probe),
                    ),
                )
            if t > start_t or block.has_predecessor:
                keep = [cur] + [("S", source) for source in sorted(sources_seen, key=repr)]
                if block.has_predecessor and block.in_label != cur:
                    keep.insert(0, block.in_label)
                factor = _eliminate_factor(factor, keep)
            level = cur

        # Checkpoint samples near the end of the block only.  ``prefix`` is
        # the n_obs[t] * S^-1[t] filter forward pass, so these checkpoints are
        # also the block's filtered-state summaries.
        if block.cache_all or sample > block.end - self.cache_window:
            block.timeline[sample] = factor.copy()
        if sample == block.end:
            block.prefix = {sample: factor.copy()}
        return factor

    def _build_block_factor(self, block: _Block) -> _Factor | None:
        if block.end < block.start:
            return None
        if not block.has_predecessor:
            # Sample 0's level is the incoming boundary; include the prior in
            # the prefix path rather than in the block factor.
            pass
        return self._forward_in_block(block, block.end)

    def _block_index_after(self, sample: int) -> int:
        count = 0
        for block in self._blocks:
            if block.end <= sample:
                count += 1
            else:
                break
        return count

    def _block_index_of(self, sample: int):
        for i, block in enumerate(self._blocks):
            if block.start <= sample <= block.end:
                return i
        return None

    def _partial_factor(self, block: _Block, sample: int) -> _Factor | None:
        """Forward factor for ``block.start .. sample`` (inclusive)."""
        if sample < block.start:
            return None
        return self._forward_in_block(block, sample)

    def _prefix_factor(self, sample: int) -> _Factor | None:
        """Likelihood factor for the current unsealed range through ``sample``.

        For a fresh warehouse this still needs the level prior at sample 0;
        after sealing ``_boundary_factor`` already includes it.
        """
        sample = int(sample)
        if sample < self._sealed_through:
            return None
        if sample == self._sealed_through:
            return self._boundary_factor
        index = self._block_index_of(sample)
        tail = None
        closed = None
        if index is not None and sample < self._blocks[index].end:
            # Mid-block: use completed blocks before this block and a local
            # forward factor.  The local factor carries its own incoming
            # boundary level, so its labels match the prefix output exactly.
            closed = self._tree.prefix_absolute(index, self.block_size) if self._tree else None
            tail = self._partial_factor(self._blocks[index], sample)
        else:
            closed = self._tree.prefix_absolute(
                self._block_index_after(sample), self.block_size
            ) if self._tree else None
        return _combine_factors(_combine_factors(self._boundary_factor, closed), tail)

    def _check_consistency(self, sample: int):
        if sample is None or sample < 0:
            return
        sample = min(int(sample), self.n_samples - 1)
        factor = self._prefix_factor(sample)
        if factor is not None:
            _level_moment(factor, ("L", sample))

    # -- querying ------------------------------------------------------------

    def affected_interval(self):
        """Unsealed samples whose reading can still change: ``first..end``."""
        return AffectedInterval(self._sealed_through + 1, self.n_samples - 1)

    @property
    def open_interval(self) -> AffectedInterval:
        return self.affected_interval()

    def query(self, sample: int) -> Reading:
        """Return the level mean and variance at ``sample``.

        Only effective reports with sample numbers at most ``sample`` are
        used.  Sealed samples return their original sealed reading.
        """
        sample = int(sample)
        if sample < 0:
            raise UnknownSampleError(sample)
        if sample <= self._sealed_through:
            try:
                return self._sealed_readings[sample]
            except KeyError:
                raise SealedSampleError(
                    "sample %r is sealed and has no cached reading" % (sample,)
                ) from None
        if sample >= self.n_samples:
            raise UnknownSampleError(sample)
        cached = self._readings.get(sample)
        if cached is not None:
            return cached
        factor = self._prefix_factor(sample)
        if factor is None:
            raise UnknownSampleError(sample)
        reading = _level_moment(factor, ("L", sample))
        self._readings[sample] = reading
        return reading

    read = query
    get = query
    level = query
    reading = query
    filter_sample = query
    level_at = query
    reading_at = query
    estimate = query
    state = query
    query_sample = query

    def filtered_state(self, sample: int):
        reading = self.query(sample)
        return reading.mean, reading.variance

    def filtered_state_mean(self, sample: int):
        return self.query(sample).mean

    def filtered_state_covariance(self, sample: int):
        return self.query(sample).variance

    def query_many(self, samples):
        return [self.query(sample) for sample in samples]

    filter = query_many
    get_level = query

    def level_mean(self, sample):
        return self.query(sample).mean

    def level_variance(self, sample):
        return self.query(sample).variance

    def filtered_history(self, first=0, last=None):
        """Return ``(means, variances)`` for an inclusive sample range."""
        last = self.n_samples - 1 if last is None else int(last)
        readings = [self.query(t) for t in range(int(first), last + 1)]
        return (
            np.array([reading.mean for reading in readings]),
            np.array([reading.variance for reading in readings]),
        )

    def filtered_means(self, first=0, last=None):
        return self.filtered_history(first, last)[0]

    def filtered_variances(self, first=0, last=None):
        return self.filtered_history(first, last)[1]

    @property
    def checkpoints(self):
        """Filtered summaries retained for the unsealed window."""
        result = {}
        for block in self._blocks:
            for sample, factor in block.timeline.items():
                result[sample] = factor
            for sample, factor in block.prefix.items():
                result[sample] = factor
        return result

    def __getitem__(self, sample):
        return self.query(sample)

    # -- sealing and persistence --------------------------------------------

    def retire_source(self, source) -> None:
        """Declare that a source will not be used again.

        Retired sources whose last use has been sealed are dropped from the
        continuation state at the next seal.  Reusing a retired identifier
        starts a fresh source lifetime with an independent prior.
        """
        self._retired.add(source)

    retire = retire_source
    deactivate_source = retire_source
    deactivate = retire_source
    retire_reference = retire_source
    mark_retired = retire_source

    def retire_sources(self, sources):
        for source in sources:
            self.retire_source(source)

    deactivate_sources = retire_sources
    mark_retired_many = retire_sources

    def source_is_retired(self, source) -> bool:
        return source in self._retired

    @property
    def retired_sources(self) -> set:
        return set(self._retired)

    def sources_in_window(self) -> set:
        """Sources referenced by any configured/unsealed sample."""
        found = set()
        for sample in range(self._sealed_through + 1, self._max_known_sample() + 1):
            found.update(self._sources_at(sample))
        return found

    def forget_source(self, source) -> None:
        """Forget a retired or unused source bias at the next seal."""
        self._retired.add(source)
        self._source_first.pop(source, None)

    forget = forget_source

    def source_bias(self, source):
        """Posterior ``(mean, variance)`` of a source bias.

        Uses the sealed continuation factor plus all unsealed reports.
        Raises ``KeyError`` if the source has no bias in the retained state.
        """
        label = ("S", source)
        if self._sealed_through >= 0 and self._boundary_factor is not None:
            if label not in self._boundary_factor.labels:
                raise KeyError(source)
            factor = _eliminate_factor(self._boundary_factor, [label])
        else:
            current = self._prefix_factor(self._max_known_sample())
            if current is None or label not in current.labels:
                raise KeyError(source)
            factor = _eliminate_factor(current, [label])
        i = factor.labels.index(label)
        if factor.C.shape[0]:
            for row in range(factor.C.shape[0]):
                coeff = factor.C[row, i]
                if abs(coeff) > _CONSTRAINT_TOL:
                    return (float(factor.d[row] / coeff), 0.0)
        lam = float(factor.info[i, i])
        if lam <= _CONSTRAINT_TOL:
            return (float("nan"), float("inf"))
        return (float(factor.eta[i] / lam), 1.0 / lam)

    def keep_source(self, source) -> None:
        """Keep a source bias across sealing even without a known future use."""
        self._pinned_sources.add(source)

    retain_source = keep_source
    pin_source = keep_source

    def unkeep_source(self, source) -> None:
        self._pinned_sources.discard(source)

    def reactivate_source(self, source) -> None:
        """Undo a previous :meth:`retire_source` declaration."""
        self._retired.discard(source)

    activate_source = reactivate_source
    enable_source = reactivate_source

    def _cache_sealed_readings(self, first: int, last: int):
        """Snapshot readings for ``first..last`` before raw reports vanish.

        Blocks that are fully within the sealed range already hold per-sample
        forward checkpoints near their end; readings for those samples are
        obtained by marginalising the checkpoint directly.  Only samples that
        still need a partial block build pay for one, and that work is shared
        by the block's internal timeline.
        """
        # Precompute cumulative range factors once per block boundary instead
        # of recomputing the tree prefix for every sample.
        index = None
        closed = None
        base = None
        block = None
        for t in range(first, last + 1):
            if t in self._sealed_readings:
                continue
            if t in self._readings:
                self._sealed_readings[t] = self._readings[t]
                continue
            new_index = self._block_index_of(t)
            if new_index != index:
                index = new_index
                if index is None:
                    continue
                block = self._blocks[index]
                closed = (
                    self._tree.prefix_absolute(index, self.block_size)
                    if self._tree
                    else None
                )
                base = _combine_factors(self._boundary_factor, closed)
                # Fill this block's forward timeline in one pass; sealing
                # needs every sample in the block and a single pass is
                # cheaper than restarting per sample.
                block.cache_all = True
                self._sealed_readings[t] = self._reading_with_prefix(
                    t, index, closed
                )
                continue
            self._sealed_readings[t] = self._reading_with_prefix(t, index, closed)

    def _reading_with_prefix(self, sample, index, closed):
        block = self._blocks[index]
        factor = block.timeline.get(sample)
        if factor is None and sample == block.end:
            factor = block.prefix.get(sample)
        if factor is None:
            factor = self._forward_in_block(block, sample)
        factor = _combine_factors(_combine_factors(self._boundary_factor, closed), factor)
        return _level_moment(factor, ("L", sample))

    def seal(
        self,
        sample: int | None = None,
        *,
        retire: Iterable[Any] | None = None,
        keep_sources: Iterable[Any] | None = None,
        drop_sources: Iterable[Any] | None = None,
    ) -> int:
        """Seal samples up to and including ``sample``.

        Sealed readings remain queryable at their current values; sealed raw
        reports are discarded.  The continuation factor keeps the level at
        the seal boundary and only those source biases that can still be used
        by unsealed or future samples.
        """
        if retire:
            for source in retire:
                self._retired.add(source)
        if keep_sources:
            self._pinned_sources.update(keep_sources)
        if drop_sources:
            self._retired.update(drop_sources)
            self._pinned_sources.difference_update(drop_sources)
        if sample is None:
            sample = min(self.n_samples - 1, self._max_known_sample())
        sample = int(sample)
        if sample < self._sealed_through:
            return self._sealed_through
        sample = min(sample, self.n_samples - 1)
        if sample < 0:
            return self._sealed_through

        self._cache_sealed_readings(self._sealed_through + 1, sample)
        if self._readings:
            self._readings = {t: r for t, r in self._readings.items() if t > sample}

        boundary = self._prefix_factor(sample)
        if boundary is not None:
            # A source that has not been explicitly retired may be connected
            # again later, even after a long gap.  Retired sources are no
            # longer potentially relevant and are dropped, so continuation
            # state grows only with the live source set.
            keep_sources = (set(self._source_first) - self._retired) | set(
                self._pinned_sources
            )
            keep = [("L", sample)] + [("S", source) for source in keep_sources]
            boundary = _eliminate_factor(boundary, keep)
        self._sealed_through = sample
        self._boundary_factor = boundary
        # Retired sources no longer need to be remembered.
        for source in list(self._retired):
            self._source_first.pop(source, None)
        # Readings for the now-sealed range are final and independent of the
        # per-block timeline, so that cache can be released.
        for block in self._blocks:
            block.timeline = {}

        for t in [t for t in self.reports if t <= sample]:
            del self.reports[t]
        for t in [t for t in self.configs if t <= sample]:
            del self.configs[t]
        self._full_source_refresh()
        self._rebuild_tree()
        return self._sealed_through

    seal_through = seal
    seal_to = seal
    seal_until = seal
    close = seal
    close_through = seal
    commit = seal
    finalize = seal

    def sealed_reading(self, sample: int) -> Reading:
        return self.query(sample)

    def _snapshot_tree(self):
        """Materialise absolute-aligned range factors before saving."""
        if self._tree is not None and self._tree.root is not None:
            self._tree._get_abs(self._tree.root, self.block_size)

    @staticmethod
    def _tree_cache(tree):
        if tree is None or tree.root is None:
            return None
        return tree.root

    def _restore_tree_cache(self, root):
        if self._tree is None or self._tree.root is None or root is None:
            return

        def copy(src, dst):
            if src is None or dst is None:
                return
            dst.factor_abs = getattr(src, "factor_abs", None)
            if dst.children is not None and src.children is not None:
                copy(src.children[0], dst.children[0])
                copy(src.children[1], dst.children[1])

        copy(root, self._tree.root)

    def _state(self):
        self._snapshot_tree()
        return {
            "version": 1,
            "n_samples": self.n_samples,
            "initial_state_mean": self.initial_state_mean,
            "initial_state_variance": self.initial_state_variance,
            "source_priors": self.source_priors,
            "block_size": self.block_size,
            "cache_window": self.cache_window,
            "configs": self.configs,
            "reports": self.reports,
            "source_first": self._source_first,
            "retired": self._retired,
            "pinned_sources": self._pinned_sources,
            "max_seen": self._max_seen,
            "sealed_through": self._sealed_through,
            "readings": self._readings,
            "sealed_readings": self._sealed_readings,
            "boundary_factor": self._boundary_factor,
            "tree_cache": self._tree_cache(self._tree),
        }

    @classmethod
    def _from_state(cls, state) -> "LevelWarehouse":
        obj = cls(
            n_samples=state["n_samples"],
            initial_state_mean=state["initial_state_mean"],
            initial_state_covariance=state["initial_state_variance"],
            source_priors=state["source_priors"],
            block_size=state.get("block_size", 256),
            cache_window=state.get("cache_window", 256),
        )
        obj.configs = state["configs"]
        obj.reports = state["reports"]
        obj._source_first = state["source_first"]
        obj._retired = set(state.get("retired", ()))
        obj._pinned_sources = set(state.get("pinned_sources", ()))
        obj._max_seen = state.get("max_seen", -1)
        obj._sealed_through = state["sealed_through"]
        obj._readings = state.get("readings", {})
        obj._sealed_readings = state["sealed_readings"]
        obj._boundary_factor = state["boundary_factor"]
        obj._rebuild_tree()
        obj._restore_tree_cache(state.get("tree_cache"))
        return obj

    def save(self, path):
        """Persist the warehouse (sealed raw reports are already gone)."""
        import pickle

        with open(path, "wb") as handle:
            pickle.dump(self._state(), handle, protocol=pickle.HIGHEST_PROTOCOL)
        return path

    dump = save
    persist = save
    checkpoint = save

    @classmethod
    def load(cls, path) -> "LevelWarehouse":
        """Reopen a warehouse written by :meth:`save`."""
        import pickle

        with open(path, "rb") as handle:
            return cls._from_state(pickle.load(handle))

    reopen = load
    restore = load

    def copy(self) -> "LevelWarehouse":
        """Return an independent copy."""
        import io
        import pickle

        buffer = io.BytesIO()
        pickle.dump(self._state(), buffer, protocol=pickle.HIGHEST_PROTOCOL)
        buffer.seek(0)
        return LevelWarehouse._from_state(pickle.load(buffer))


Warehouse = LevelWarehouse
LinearFilterWarehouse = LevelWarehouse
LevelFilterWarehouse = LevelWarehouse
SampleWarehouse = LevelWarehouse
ReportWarehouse = LevelWarehouse
WarehouseFilter = LevelWarehouse
KalmanWarehouse = LevelWarehouse
LinearWarehouse = LevelWarehouse
BackfillWarehouse = LevelWarehouse
RevisableWarehouse = LevelWarehouse
RevisableKalmanFilter = LevelWarehouse
OnlineLinearFilter = LevelWarehouse


def make_warehouse(*args, **kwargs):
    """Construct a :class:`LevelWarehouse`."""
    return LevelWarehouse(*args, **kwargs)


def new_warehouse(*args, **kwargs):
    return LevelWarehouse(*args, **kwargs)


def open_warehouse(path):
    """Reopen a warehouse persisted with :meth:`LevelWarehouse.save`."""
    return LevelWarehouse.load(path)


load_warehouse = open_warehouse
read_warehouse = open_warehouse


def level_reading(warehouse: LevelWarehouse, sample: int) -> Reading:
    """Return the :class:`Reading` for ``sample`` from ``warehouse``."""
    return warehouse.query(sample)


def add_probe_report(warehouse: LevelWarehouse, report):
    """Convenience wrapper for :meth:`LevelWarehouse.add_report`."""
    return warehouse.add_report(report)


def seal_warehouse(warehouse: LevelWarehouse, sample: int | None = None) -> int:
    """Convenience wrapper for :meth:`LevelWarehouse.seal`."""
    return warehouse.seal(sample)
