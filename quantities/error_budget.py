"""Source-aware uncertainty accounting.

``UncertainQuantity`` keeps one standard uncertainty per displayed value and
treats every operand as independent.  That is convenient for a single
reading, but a summary table may send the same reading down several paths,
change display units, and add the paths together.  In that case the same
underlying error must not be counted again independently.

This module provides an optional accounting layer.  A reading is described by
its value, its units, and a collection of independent *error sources*.  Each
source has a caller-supplied identifier and a signed, dimensional coefficient.
Reusing an identifier means reusing the same random error: coefficients from
all paths are added before the variance is formed.  Different identifiers are
independent even when their values, coefficients and byte representations are
identical.

The supported operations are the linear ones used by summary tables: unit
conversion, exact addition and subtraction, multiplication and division by
error-free constants, broadcasting, indexing and summation over a selected
interval.  A broadcast calibration can be described with a source-id range
and a shape.  Indexing is lazy in the source identifiers and a full-range
total is evaluated without materializing one coefficient vector per record.

Results keep the signed coefficient of every source, including coefficients
that cancel to zero, so the paths that produced a result remain auditable.
:meth:`ErrorBudget.covariance` returns the covariance of two results from the
sources they share.
"""

from __future__ import annotations

import numbers
import uuid
from dataclasses import dataclass
from typing import Any, Hashable, Mapping

import numpy as np

from .quantity import Quantity
from .uncertainquantity import UncertainQuantity

__all__ = [
    "ErrorBudget",
    "UncertaintyBudget",
    "ErrorLedger",
    "AccountedQuantity",
    "AccountingQuantity",
    "AccountingUncertainQuantity",
    "CorrelatedUncertainQuantity",
    "LinearUncertainQuantity",
    "Measure",
    "Measurement",
    "SourceAwareQuantity",
    "SourceAwareUncertainQuantity",
    "SourceUncertainQuantity",
    "TraceableUncertainQuantity",
    "ErrorSource",
    "ErrorSourceRange",
    "ErrorRange",
    "SourceRange",
    "SourceIdRange",
    "Contribution",
    "ContributionPath",
    "covariance",
]


# ---------------------------------------------------------------------------
# Public description types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ErrorSource:
    """One independent error source.

    Parameters
    ----------
    identifier:
        Hashable identifier.  Equal identifiers denote the same random
        sample, wherever they appear.
    coefficient:
        Signed coefficient, optionally a :class:`~quantities.Quantity`.
        Bare numbers are interpreted in the units of the reading.
    label:
        Optional human-readable description, recorded in the audit trail.
    """

    identifier: Hashable = None
    coefficient: Any = 1
    label: str | None = None

    @property
    def source_id(self):
        return self.identifier

    @property
    def id(self):
        return self.identifier

    @property
    def sign(self):
        value = _magnitude(self.coefficient)
        return -1 if np.sign(value) < 0 else 1

    def __iter__(self):
        yield self.identifier
        yield self.coefficient

    def __len__(self):
        return 2


@dataclass
class ErrorSourceRange:
    """A compact description of one independent source per record.

    ``ids`` is normally a :class:`range` (or any sequence of hashable ids),
    and ``coefficients`` is a scalar or an array with one coefficient per id.
    Keeping the ids as a range means that a calibration broadcast to millions
    of equally spaced records does not need a dictionary of every record.

    The optional ``broadcast`` argument may be a shape tuple or a mapping with
    a ``shape`` key.  It describes the shape of the value on which the terms
    live.  ``axis`` selects the axis addressed by the ids; when it is omitted
    the ids address the flattened value.
    """

    ids: Any = None
    coefficients: Any = 1
    broadcast: Any = None
    axis: int | None = None
    label: str | None = None
    start: Any = None
    stop: Any = None
    step: Any = 1

    def __post_init__(self):
        if self.ids is None:
            if self.start is None or self.stop is None:
                raise TypeError("ErrorSourceRange needs ids or start and stop")
            self.ids = range(self.start, self.stop, self.step)
        if isinstance(self.ids, (int, np.integer)):
            self.ids = range(int(self.ids))
        if self.broadcast is not None and not isinstance(self.broadcast, Mapping):
            self.broadcast = tuple(self.broadcast)

    @property
    def source_ids(self):
        return self.ids

    @property
    def coefficient(self):
        return self.coefficients

    @property
    def ids_range(self):
        return self.ids

    @property
    def shape(self):
        if isinstance(self.broadcast, Mapping):
            return tuple(self.broadcast["shape"])
        return None if self.broadcast is None else tuple(self.broadcast)

    def __iter__(self):
        yield self.ids
        yield self.coefficients

    def __len__(self):
        return 2


SourceRange = ErrorSourceRange
ErrorRange = ErrorSourceRange
SourceIdRange = ErrorSourceRange


@dataclass(frozen=True)
class Contribution:
    """One signed path contribution to a source in a result."""

    source_id: Hashable
    coefficient: Quantity
    path: str = "measurement"
    step: int = 0
    label: str | None = None

    @property
    def value(self):
        return self.coefficient

    @property
    def signed_coefficient(self):
        return self.coefficient

    def __iter__(self):
        yield self.coefficient


ContributionPath = Contribution


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _magnitude(value):
    if isinstance(value, Quantity):
        return value.magnitude
    return np.asarray(value)


def _copy_coefficient(value):
    if isinstance(value, Quantity):
        return Quantity(value.magnitude.copy(), value._dimensionality)
    return value


def _is_zero(value):
    return bool(np.all(_magnitude(value) == 0))


def _len(ids):
    try:
        return len(ids)
    except TypeError:
        return 1


def _ids_key(ids):
    """Return a stable key for a source-id collection."""
    if isinstance(ids, range):
        return ("range", ids.start, ids.stop, ids.step)
    if isinstance(ids, np.ndarray):
        if ids.ndim == 0:
            return ("id", ids.item())
        if ids.size <= 8192:
            return ("ids", tuple(ids.tolist()))
        return ("ids-object", id(ids), ids.shape)
    if isinstance(ids, (list, tuple)):
        return ("ids", tuple(ids))
    if isinstance(ids, (int, np.integer)):
        return ("id", int(ids))
    return ("ids-object", id(ids))


def _compact_ids(values):
    """Represent an arithmetic progression as a range where possible."""
    if isinstance(values, range):
        return values
    if isinstance(values, np.ndarray):
        if values.ndim == 0:
            return values.item()
        values = values.tolist()
    else:
        values = list(values)
    if not values:
        return ()
    if all(isinstance(v, (int, np.integer)) for v in values):
        if len(values) == 1:
            return range(int(values[0]), int(values[0]) + 1)
        step = int(values[1] - values[0])
        if step != 0 and all(int(values[i]) == int(values[0]) + i * step
                             for i in range(len(values))):
            return range(int(values[0]), int(values[0]) + len(values) * step, step)
    return tuple(values)


def _take_ids(ids, positions):
    """Select source ids at flat positions, preserving ranges when possible."""
    positions = np.asarray(positions)
    if positions.ndim == 0:
        if isinstance(ids, range):
            return ids[int(positions)]
        return _compact_ids([ids[int(positions)]])
    positions = positions.reshape(-1)
    if isinstance(ids, range) and positions.size:
        # A contiguous or regularly spaced selection stays a compact range.
        if positions.size == 1:
            value = ids[int(positions[0])]
            return range(value, value + 1)
        differences = np.diff(positions)
        if np.all(differences == differences[0]):
            start = ids[int(positions[0])]
            return range(start, start + positions.size * ids.step * int(differences[0]),
                         ids.step * int(differences[0]))
    if isinstance(ids, np.ndarray):
        return _compact_ids(ids.reshape(-1)[positions])
    return _compact_ids([ids[int(i)] for i in positions])


def _slice_ids(ids, key):
    if isinstance(ids, range):
        selected = ids[key] if isinstance(key, slice) else None
        if selected is not None:
            return selected
    if isinstance(key, slice):
        values = np.arange(ids.start, ids.stop, ids.step)[key] if isinstance(ids, range) \
            else np.asarray(ids, dtype=object)[key]
        return _compact_ids(values)
    key = np.asarray(key)
    if key.ndim == 0:
        return _take_ids(ids, key)
    return _take_ids(ids, key.reshape(-1))


def _normalise_coefficient(coefficient, units, dtype="d"):
    if isinstance(coefficient, Quantity):
        try:
            converted = coefficient.rescale(units)
        except ValueError:
            raise ValueError(
                f"error coefficient units {coefficient.dimensionality} are not "
                f"compatible with reading units {Quantity(1, units).dimensionality}"
            )
        return Quantity(np.asarray(converted.magnitude, dtype=np.result_type(dtype, converted.dtype)),
                        converted._dimensionality)
    return Quantity(np.asarray(coefficient, dtype=np.result_type(dtype, np.float64)),
                    Quantity(1, units)._dimensionality)


def _rescale_coefficient(coefficient, units, dtype=None):
    if isinstance(coefficient, Quantity):
        try:
            converted = coefficient.rescale(units)
        except ValueError:
            # A dimensionless coefficient used with a dimensionless value.
            return coefficient
        if dtype is not None:
            converted = Quantity(np.asarray(converted.magnitude, dtype=dtype),
                                 converted._dimensionality)
        return converted
    return coefficient


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------


class _Term:
    """Signed source coefficients carried by a result.

    ``ids is None`` means the scalar ``source_id`` applies at every position;
    ``coefficient`` is then a scalar or an array shaped like the value.  If
    ``ids`` is a collection, it names one independent source per flat position
    and ``coefficient`` is a scalar or an array aligned with ``ids``.

    ``overrides`` is a mapping from flat position to replacement coefficient.
    It is used for local coefficient edits so that an edit does not force a
    full coefficient vector to be materialized for every intermediate record.
    """

    __slots__ = ("source_id", "ids", "coefficient", "overrides", "path", "label", "_key")

    def __init__(self, source_id=None, coefficient=None, ids=None, overrides=None,
                 path="measurement", label=None, key=None):
        self.source_id = source_id
        self.ids = ids
        self.coefficient = coefficient
        self.overrides = dict(overrides or {})
        self.path = path
        self.label = label
        self._key = key

    @property
    def key(self):
        if self.ids is None:
            return ("id", self.source_id)
        if self._key is not None:
            return ("ids", self._key)
        return ("ids", _ids_key(self.ids))

    @property
    def source_ids(self):
        return self.source_id if self.ids is None else self.ids

    @property
    def coefficients(self):
        return self.coefficient

    @property
    def is_shared(self):
        return self.ids is None

    def copy(self):
        return _Term(self.source_id, _copy_coefficient(self.coefficient), self.ids,
                     {position: _copy_coefficient(value)
                      for position, value in self.overrides.items()},
                     self.path, self.label, self._key)

    def add(self, other):
        """Add another term with the same key in place."""
        self.coefficient = self.coefficient + other.coefficient
        for position, value in other.overrides.items():
            if position in self.overrides:
                self.overrides[position] = self.overrides[position] + value
            else:
                self.overrides[position] = _copy_coefficient(value)
        if other.path and self.path != other.path:
            self.path = f"{self.path} | {other.path}"

    def __repr__(self):
        return (f"_Term(source_id={self.source_id!r}, ids={self.ids!r}, "
                f"coefficient={self.coefficient!r}, path={self.path!r})")


def _merge_terms(terms):
    grouped = {}
    order = []
    for term in terms:
        key = term.key
        if key not in grouped:
            grouped[key] = term.copy()
            order.append(key)
        else:
            grouped[key].add(term)
    return [grouped[key] for key in order]


def _coeff_array(term, positions=None, shape=()):
    """Return coefficient magnitudes at positions (flat or shaped)."""
    base = _magnitude(term.coefficient)
    if term.ids is None:
        if np.asarray(base).ndim == 0:
            values = np.broadcast_to(base, shape) if shape else np.asarray(base)
        else:
            values = np.asarray(base)
        if positions is not None:
            if np.asarray(positions).ndim == 0:
                values = np.asarray(values)[int(positions)]
            else:
                values = np.asarray(values).reshape(-1)[np.asarray(positions).reshape(-1)]
        return values
    if np.asarray(base).ndim == 0 or np.asarray(base).size == 1:
        values = np.broadcast_to(np.asarray(base).reshape(-1)[0], (_len(term.ids),))
    else:
        values = np.asarray(base).reshape(-1)
    if positions is not None:
        positions = np.asarray(positions)
        values = values[int(positions)] if positions.ndim == 0 else values[positions.reshape(-1)]
    return values


def _coeff_with_overrides(term, positions=None, shape=()):
    values = _coeff_array(term, positions=positions, shape=shape)
    if not term.overrides:
        return values
    for position, value in term.overrides.items():
        if positions is None:
            if np.asarray(values).ndim == 0:
                values = np.broadcast_to(values, shape).copy() if shape else np.array(values)
            else:
                values = np.array(values, copy=True)
            values.reshape(-1)[position] = _magnitude(value)
        else:
            positions_array = np.asarray(positions)
            mask = positions_array == position
            if np.any(mask):
                if np.asarray(values).ndim == 0:
                    values = np.broadcast_to(values, positions_array.shape).copy()
                values = np.array(values, copy=True)
                values.reshape(-1)[mask.reshape(-1)] = _magnitude(value)
    return values


def _normalise_positions(index, shape):
    if index is None:
        return None
    if isinstance(index, (numbers.Integral, np.integer)):
        return np.asarray([int(index)])
    if isinstance(index, slice):
        return np.arange(np.prod(shape, dtype=int)).reshape(shape)[index].reshape(-1)
    positions = np.arange(np.prod(shape, dtype=int)).reshape(shape)[index]
    return np.asarray(positions).reshape(-1)


# ---------------------------------------------------------------------------
# Description helpers
# ---------------------------------------------------------------------------


def _normalise_source(item):
    if isinstance(item, (ErrorSource, ErrorSourceRange)):
        return item
    if isinstance(item, Mapping):
        if "id" in item or "source_id" in item:
            source_id = item.get("id", item.get("source_id"))
            coefficient = item.get("coefficient", item.get("coefficients", 1))
            return ErrorSource(source_id, coefficient, item.get("label"))
        if any(key in item for key in ("ids", "source_ids", "start")):
            return ErrorSourceRange(
                item.get("ids", item.get("source_ids")),
                item.get("coefficients", item.get("coefficient", 1)),
                item.get("broadcast", item.get("shape")),
                item.get("axis"),
                item.get("label"),
                item.get("start"), item.get("stop"), item.get("step", 1),
            )
        raise TypeError(f"Unrecognised source description: {item!r}")
    if isinstance(item, (tuple, list)):
        if len(item) == 2:
            return ErrorSource(item[0], item[1])
        if len(item) == 3:
            return ErrorSource(item[0], item[1], item[2])
        if len(item) == 1 and isinstance(item[0], (ErrorSource, ErrorSourceRange)):
            return item[0]
    raise TypeError(f"Unrecognised source description: {item!r}")


def _coerce_sources(sources):
    if sources is None:
        return []
    if isinstance(sources, (ErrorSource, ErrorSourceRange)):
        return [sources]
    if isinstance(sources, Mapping):
        if any(key in sources for key in ("ids", "source_ids", "start")):
            return [ErrorSourceRange(
                sources.get("ids", sources.get("source_ids")),
                sources.get("coefficients", sources.get("coefficient", 1)),
                sources.get("broadcast", sources.get("shape")),
                sources.get("axis"),
                sources.get("label"),
                sources.get("start"), sources.get("stop"), sources.get("step", 1),
            )]
        result = []
        for source_id, specification in sources.items():
            if isinstance(specification, ErrorSource):
                source_id = specification.identifier
                specification = specification.coefficient
            if isinstance(specification, Mapping):
                result.append(ErrorSource(
                    source_id,
                    specification.get("coefficient", 1),
                    specification.get("label"),
                ))
            else:
                result.append(ErrorSource(source_id, specification))
        return result
    if isinstance(sources, Hashable) and not isinstance(sources, (tuple, list, np.ndarray)):
        return [ErrorSource(sources, 1)]
    if isinstance(sources, np.ndarray):
        if sources.ndim == 1 and sources.size % 2 == 0:
            # (id, coefficient) pairs.
            return [ErrorSource(sources[2 * i], sources[2 * i + 1])
                    for i in range(sources.size // 2)]
        raise TypeError(f"Unrecognised sources argument: {sources!r}")
    if isinstance(sources, (tuple, list)):
        if len(sources) == 2 and not isinstance(sources[0], (tuple, list, Mapping,
                                                             ErrorSource, ErrorSourceRange)) \
                and not isinstance(sources[1], (ErrorSource, ErrorSourceRange, tuple, list, Mapping)):
            return [ErrorSource(sources[0], sources[1])]
        return [_normalise_source(item) for item in sources]
    raise TypeError(f"Unrecognised sources argument: {sources!r}")


def _looks_like_sources(value):
    if isinstance(value, (ErrorSource, ErrorSourceRange)):
        return True
    if isinstance(value, Mapping):
        return any(key in value for key in ("id", "source_id", "ids", "source_ids", "start"))
    if isinstance(value, (list, tuple)):
        if not value:
            return False
        first = value[0]
        if isinstance(first, (ErrorSource, ErrorSourceRange, Mapping)):
            return True
        if isinstance(first, (tuple, list)) and len(first) >= 2:
            return True
    return False


# ---------------------------------------------------------------------------
# ErrorBudget
# ---------------------------------------------------------------------------


class ErrorBudget(UncertainQuantity):
    """An ``UncertainQuantity`` with explicit, reusable error sources.

    Values and display uncertainties behave like an ``UncertainQuantity``.
    In addition, the result retains the signed coefficient contributed by each
    source.  Coefficients with the same identifier are added before variances
    are formed.  Coefficients with different identifiers are independent, even
    if they are numerically identical.

    Parameters
    ----------
    value:
        The reading or result.  A :class:`Quantity` or a plain value.
    units:
        Units of the value.
    sources:
        Error sources, accepted as ``(id, coefficient)`` pairs, a mapping of
        id to coefficient, :class:`ErrorSource` objects, or a compact
        :class:`ErrorSourceRange`.
    uncertainty:
        Convenience alternative to a source: contributes one anonymous
        independent source.
    """

    __array_priority__ = 30
    __array_ufunc__ = None

    def __new__(cls, value, units="", uncertainty=None, dtype="d", copy=None,
                *, sources=None, errors=None, error_sources=None, terms=None,
                source_ids=None, coefficients=None, broadcast=None, axis=None,
                path=None, label=None, **kwargs):
        if kwargs:
            names = ", ".join(sorted(kwargs))
            raise TypeError(f"unexpected keyword arguments: {names}")

        if isinstance(units, (ErrorSource, ErrorSourceRange)) or _looks_like_sources(units):
            if sources is None and errors is None and error_sources is None and terms is None:
                sources = units
                units = ""
            elif _looks_like_sources(units) and not isinstance(units, str):
                raise TypeError("sources were supplied twice")

        # The third positional argument is conventionally the uncertainty,
        # but a list of source descriptions is also unambiguous.
        if uncertainty is not None and sources is None and errors is None \
                and error_sources is None and terms is None and _looks_like_sources(uncertainty):
            sources = uncertainty
            uncertainty = None

        if isinstance(value, ErrorBudget):
            source_value = value
            if units:
                source_value = value.rescale(units)
            if not any(x is not None for x in (sources, errors, error_sources, terms,
                                               source_ids, coefficients, uncertainty)):
                ret = source_value.copy_budget(path=path or value._path)
                return ret
            value_quantity = source_value.value
        elif isinstance(value, Quantity):
            if units:
                value_quantity = Quantity(value).rescale(units)
            else:
                value_quantity = Quantity(value)
            if not sources and not errors and not error_sources and not terms \
                    and source_ids is None and coefficients is None \
                    and uncertainty is None and isinstance(value, UncertainQuantity):
                uncertainty = value.uncertainty
        else:
            value_quantity = Quantity(value, units or "", dtype=dtype)

        # Build an ndarray subclass instance directly, then add accounting
        # state.  Using Quantity.__new__ avoids the ordinary uncertainty
        # propagation logic in UncertainQuantity.__new__.
        ret = Quantity.__new__(cls, value_quantity.magnitude, value_quantity._dimensionality)

        ret._uncertainty = Quantity(np.zeros(ret.shape, np.result_type(ret.dtype, np.float64)),
                                    ret._dimensionality)
        ret._error_terms = []
        ret._path = path or "measurement"
        ret._source_labels = {}

        raw = []
        for collection in (terms, error_sources, errors, sources):
            if collection is not None:
                raw.extend(_coerce_sources(collection))
        if source_ids is not None or coefficients is not None:
            if source_ids is None or coefficients is None:
                raise TypeError("source_ids and coefficients must be given together")
            raw.append(ErrorSourceRange(source_ids, coefficients, broadcast, axis, label))

        for source in raw:
            if isinstance(source, ErrorSourceRange):
                ret._add_source_range(source)
            else:
                ret._add_source(source, label=label)
        if uncertainty is not None:
            coefficient = _normalise_coefficient(uncertainty, ret.units, ret.dtype)
            source_id = ("uncertainty", uuid.uuid4().hex)
            ret._error_terms.append(_Term(
                source_id, coefficient, None, path=ret._path, label=label,
            ))
            ret._source_labels[source_id] = label
        return ret

    # -- construction -----------------------------------------------------------

    def _add_source(self, source, label=None):
        source_id = source.identifier
        coefficient = _normalise_coefficient(source.coefficient, self.units, self.dtype)
        if np.asarray(_magnitude(coefficient)).ndim > 0:
            base = np.asarray(_magnitude(coefficient))
            if base.shape != self.shape:
                try:
                    base = np.broadcast_to(base, self.shape)
                except ValueError:
                    raise ValueError(
                        "a shared source coefficient must be scalar or match the reading shape"
                    )
                coefficient = Quantity(np.array(base, copy=True), coefficient._dimensionality)
        # One identifier means one random sample.  A vector coefficient
        # describes its signed contribution at each position, not a new
        # independent sample per position.
        self._error_terms.append(_Term(
            source_id, coefficient, None,
            path=self._path,
            label=source.label if source.label is not None else label,
        ))
        self._source_labels[source_id] = source.label if source.label is not None else label

    def _add_source_range(self, item):
        ids = item.ids
        shape = item.shape or self.shape
        coefficient = _normalise_coefficient(item.coefficients, self.units, self.dtype)
        magnitude = np.asarray(_magnitude(coefficient))
        if magnitude.ndim > 0:
            if ids is not None and _len(ids) != magnitude.size:
                if self.size == magnitude.size:
                    ids = self._ids_for_shape(self.shape)
                else:
                    raise ValueError(
                        "source ids and coefficients must describe the same number of records"
                    )
            coefficient = Quantity(magnitude.reshape(-1), coefficient._dimensionality)
        elif self.shape != () and ids is not None and self.size != _len(ids):
            if np.prod(shape, dtype=int) == _len(ids):
                # The broadcast shape matches the ids; retain one compact
                # coefficient for all of them.
                pass
            elif self.size == _len(ids):
                pass
            else:
                raise ValueError(
                    "source ids do not match the reading size or the broadcast shape"
                )
        self._error_terms.append(_Term(
            None, coefficient, ids,
            path=self._path,
            label=item.label,
            key=_ids_key(ids),
        ))
        if item.label is not None:
            self._source_labels[_ids_key(ids)] = item.label
        if shape != self.shape:
            # The broadcasting shape is advisory when values are already in
            # their final shape; keep the terms aligned with the actual value.
            if np.prod(shape, dtype=int) == self.size:
                self._error_terms[-1].ids = None if self.shape == () else self._error_terms[-1].ids

    def _ids_for_shape(self, shape):
        size = int(np.prod(shape, dtype=int)) if shape else 1
        return range(size)

    def copy_budget(self, path=None):
        ret = Quantity.__new__(type(self), self.magnitude.copy(), self._dimensionality)
        ret._uncertainty = Quantity(self._uncertainty.magnitude.copy(),
                                    self._uncertainty._dimensionality)
        ret._error_terms = [term.copy() for term in self._error_terms]
        ret._path = path or self._path
        ret._source_labels = dict(self._source_labels)
        return ret

    clone = copy_budget

    # -- basic views ------------------------------------------------------------

    @property
    def value(self):
        return Quantity(self.magnitude, self._dimensionality)

    @property
    def quantity(self):
        return self.value

    @property
    def error_budget(self):
        return self

    @property
    def sigma(self):
        return self.uncertainty

    @property
    def standard_uncertainty(self):
        return self.uncertainty

    @property
    def uncertainty(self):
        return Quantity(np.sqrt(np.maximum(self._variance(), 0)), self._dimensionality)

    @property
    def variance(self):
        return Quantity(self._variance(), self._dimensionality**2)

    @property
    def relative_uncertainty(self):
        return self.uncertainty.magnitude / np.asarray(self.magnitude)

    @property
    def sources(self):
        return self.source_coefficients()

    @property
    def errors(self):
        return self.source_coefficients()

    @property
    def error_sources(self):
        return self.source_coefficients()

    @property
    def coefficients(self):
        return self.source_coefficients()

    @property
    def terms(self):
        return tuple(self._error_terms)

    @property
    def source_terms(self):
        return tuple(self._error_terms)

    @property
    def path(self):
        return self._path

    # -- variance ---------------------------------------------------------------

    def _is_collection_unique(self, term):
        ids = term.ids
        if isinstance(ids, range):
            return True
        try:
            return len(set(ids)) == _len(ids)
        except TypeError:
            return False

    def _variance(self):
        terms = _merge_terms(self._error_terms)
        if self.shape == ():
            # A scalar result may retain compact source ranges.  Its variance
            # is its covariance with itself, which combines coefficients by
            # source identifier, including partially overlapping ranges.
            return float(self.covariance(self).magnitude)

        variance = np.zeros(self.shape, dtype=np.result_type(self.dtype, np.float64))
        for term in terms:
            if term.ids is not None and isinstance(term.ids, range):
                base = np.asarray(_magnitude(term.coefficient)).reshape(-1)
                if base.size == 1 and _len(term.ids) == self.size:
                    variance += float(base[0]) ** 2
                    if term.overrides:
                        flat = variance.reshape(-1)
                        for position, value in term.overrides.items():
                            flat[int(position)] = float(_magnitude(value)) ** 2
                    continue
                if base.size == 1:
                    variance += float(base[0]) ** 2
                    continue
            values = _coeff_with_overrides(term, shape=self.shape)
            if np.asarray(values).ndim == 0 or np.asarray(values).size == 1:
                variance += float(np.asarray(values).reshape(-1)[0]) ** 2
            elif term.ids is not None and _len(term.ids) != self.size:
                values = np.broadcast_to(np.asarray(values).reshape(-1),
                                         (self.size,)).reshape(self.shape)
                variance += np.asarray(values) ** 2
            else:
                variance += np.asarray(values).reshape(self.shape) ** 2
        return variance

    # -- source inspection ------------------------------------------------------

    def contributions(self, source_id=None):
        """Return recorded signed paths, including coefficients that cancel."""
        result = []
        for term in self._error_terms:
            if source_id is not None and not self._term_contains(term, source_id):
                continue
            if term.ids is None:
                coefficient = Quantity(_coeff_with_overrides(term, shape=self.shape
                                                             if self.shape else ()),
                                       self._dimensionality)
                if source_id is not None:
                    coefficient = Quantity(_coeff_with_overrides(term, shape=self.shape
                                                                 if self.shape else ()),
                                           self._dimensionality)
                result.append(Contribution(term.source_id, coefficient,
                                           term.path, label=term.label))
            else:
                ids = term.ids
                if source_id is not None:
                    coefficient = self._collection_coefficient(term, source_id)
                    if coefficient is None:
                        continue
                    result.append(Contribution(source_id, coefficient, term.path,
                                               label=term.label))
                else:
                    values = np.asarray(_coeff_with_overrides(term, shape=term.ids
                                                              if False else ())).reshape(-1)
                    if values.size == 1:
                        result.append(Contribution(ids, Quantity(values[0], self._dimensionality),
                                                   term.path, label=term.label))
                    else:
                        for i, sid in enumerate(ids):
                            result.append(Contribution(
                                sid, Quantity(values[i], self._dimensionality),
                                term.path, step=i, label=term.label,
                            ))
        return result

    trace = contributions
    paths = contributions
    history = contributions
    contributions_for = contributions

    def _term_contains(self, term, source_id):
        if term.ids is None:
            return term.source_id == source_id
        try:
            return source_id in term.ids
        except TypeError:
            return False

    def _collection_coefficient(self, term, source_id):
        ids = term.ids
        try:
            if isinstance(ids, range):
                position = ids.index(source_id)
            else:
                position = list(ids).index(source_id)
        except (ValueError, AttributeError, TypeError):
            return None
        values = _coeff_with_overrides(term, shape=())
        if np.asarray(values).ndim == 0 or np.asarray(values).size == 1:
            value = np.asarray(values).reshape(-1)[0]
        else:
            value = np.asarray(values).reshape(-1)[position]
        return Quantity(value, self._dimensionality)

    def contribution(self, source_id, position=None):
        """Return the net signed coefficient of ``source_id``.

        For a source reused along several paths, the contributions are added;
        a cancelled source therefore returns zero while :meth:`contributions`
        still lists each path.  For ranged sources, ``position`` may select a
        record (an id is also accepted).
        """
        total = 0.0
        touched = False
        for term in _merge_terms(self._error_terms):
            if term.ids is None:
                if term.source_id != source_id:
                    continue
                values = np.asarray(_coeff_with_overrides(term, shape=self.shape
                                                          if self.shape else ()))
                if position is not None and values.ndim > 0 and values.size > 1:
                    positions = _normalise_positions(position, self.shape)
                    values = values.reshape(-1)[positions]
                total += float(np.sum(values))
                touched = True
            else:
                if not self._term_contains(term, source_id):
                    continue
                total += float(self._collection_coefficient(term, source_id).magnitude)
                touched = True
        if not touched:
            raise KeyError(f"unknown error source {source_id!r}")
        return Quantity(total, self._dimensionality)

    error_contribution = contribution
    source_contribution = contribution
    coefficient_for = contribution
    coefficient = contribution

    def source_coefficients(self):
        """Return a mapping of scalar source ids to net coefficients."""
        result = {}
        compact = []
        for term in _merge_terms(self._error_terms):
            if term.ids is None:
                result[term.source_id] = Quantity(
                    _coeff_with_overrides(term, shape=self.shape if self.shape else ()),
                    self._dimensionality,
                )
            else:
                compact.append(ErrorSourceRange(
                    term.ids,
                    Quantity(_coeff_with_overrides(term, shape=()),
                             self._dimensionality),
                    self.shape,
                    label=term.label,
                ))
        if compact:
            result[None] = compact[0] if len(compact) == 1 else compact
        return result

    @property
    def signed_contributions(self):
        return {key: value for key, value in self.source_coefficients().items()
                if key is not None}

    def source_ids(self):
        ids = []
        for term in _merge_terms(self._error_terms):
            if term.ids is None:
                ids.append(term.source_id)
            else:
                ids.extend(list(term.ids))
        return ids

    def canceled_sources(self):
        return [source_id for source_id, coefficient in self.signed_contributions.items()
                if _is_zero(coefficient)]

    # -- covariance -------------------------------------------------------------

    def covariance(self, other):
        """Covariance with ``other`` from shared source identifiers."""
        if not isinstance(other, ErrorBudget):
            if isinstance(other, UncertainQuantity):
                other = ErrorBudget(other)
            else:
                return Quantity(np.zeros(np.broadcast_shapes(self.shape, np.shape(other))),
                                self._dimensionality * Quantity(other)._dimensionality)
        left_terms = _merge_terms(self._error_terms)
        right_terms = _merge_terms(other._error_terms)

        if self.shape == () and other.shape == ():
            total = 0.0
            for left in left_terms:
                for right in right_terms:
                    total += self._total_product(left, other, right)
            return Quantity(total, self._dimensionality * other._dimensionality)

        shape = np.broadcast_shapes(self.shape, other.shape)
        result = np.zeros(shape, dtype=np.result_type(self.dtype, other.dtype, np.float64))
        for left in left_terms:
            for right in right_terms:
                product = self._element_product(left, other, right, shape)
                if product is not None:
                    result += product
        return Quantity(result, self._dimensionality * other._dimensionality)

    covariance_with = covariance
    cov = covariance
    cov_with = covariance

    def _total_product(self, left, other, right):
        if left.ids is None and right.ids is None:
            if left.source_id != right.source_id:
                return 0.0
            return float(np.sum(_coeff_with_overrides(left, shape=()))) * \
                   float(np.sum(_coeff_with_overrides(right, shape=())))
        if left.ids is None:
            return float(np.sum(_coeff_with_overrides(left, shape=()))) * \
                   float(self._value_at_id(other, right, left.source_id))
        if right.ids is None:
            return float(np.sum(_coeff_with_overrides(right, shape=()))) * \
                   float(self._value_at_id(self, left, right.source_id))
        if left.key == right.key:
            a = np.asarray(_coeff_with_overrides(left, shape=())).reshape(-1)
            b = np.asarray(_coeff_with_overrides(right, shape=())).reshape(-1)
            if a.size == b.size:
                return float(np.dot(a, b))
            if a.size == 1:
                return float(a[0] * np.sum(b))
            if b.size == 1:
                return float(b[0] * np.sum(a))
        return self._range_product(left, other, right)

    def _value_at_id(self, owner, term, source_id):
        if term.ids is None:
            return 0.0 if term.source_id != source_id else \
                float(np.sum(_coeff_with_overrides(term, shape=())))
        coefficient = owner._collection_coefficient(term, source_id)
        return 0.0 if coefficient is None else float(coefficient.magnitude)

    def _range_product(self, left, other, right):
        if _len(left.ids) * _len(right.ids) > 50_000_000:
            return 0.0
        if isinstance(left.ids, range) or isinstance(right.ids, range):
            common = self._range_intersection(left.ids, right.ids)
            if common is None:
                return 0.0
            left_values = self._values_for_ids(left, common)
            right_values = other._values_for_ids(right, common)
            return float(np.dot(left_values, right_values))
        left_values = np.asarray(_coeff_with_overrides(left, shape=())).reshape(-1)
        right_values = np.asarray(_coeff_with_overrides(right, shape=())).reshape(-1)
        left_by_id = {}
        for i, source_id in enumerate(left.ids):
            left_by_id[source_id] = left_by_id.get(source_id, 0.0) + left_values[i]
        right_by_id = {}
        for i, source_id in enumerate(right.ids):
            right_by_id[source_id] = right_by_id.get(source_id, 0.0) + right_values[i]
        return float(sum(value * right_by_id[source_id]
                         for source_id, value in left_by_id.items()
                         if source_id in right_by_id))

    def _range_intersection(self, left_ids, right_ids):
        if isinstance(left_ids, range) and isinstance(right_ids, range):
            common = set(left_ids).intersection(right_ids) if _len(left_ids) <= 4096 \
                else self._fast_range_intersection(left_ids, right_ids)
            return sorted(common) if common else []
        try:
            return sorted(set(left_ids).intersection(right_ids))
        except TypeError:
            return []

    @staticmethod
    def _fast_range_intersection(left, right):
        # Identical ranges are the common case.
        if (left.start, left.stop, left.step) == (right.start, right.stop, right.step):
            return left
        return set(left).intersection(right)

    def _values_for_ids(self, term, ids):
        values = np.asarray(_coeff_with_overrides(term, shape=())).reshape(-1)
        if isinstance(term.ids, range):
            positions = [term.ids.index(source_id) for source_id in ids]
        else:
            lookup = {source_id: i for i, source_id in enumerate(term.ids)}
            positions = [lookup[source_id] for source_id in ids]
        if values.size == 1:
            return np.full(len(ids), values[0])
        return values[positions] if positions else np.array([])

    def _element_product(self, left, other, right, shape):
        if left.ids is None and right.ids is None:
            if left.source_id != right.source_id:
                return None
            a = _coeff_with_overrides(left, shape=self.shape if self.shape else ())
            b = _coeff_with_overrides(right, shape=other.shape if other.shape else ())
            return np.broadcast_to(np.asarray(a), shape) * np.broadcast_to(np.asarray(b), shape)
        # Ranged sources: only products with matching ids are meaningful.
        if left.ids is None or right.ids is None:
            return None
        if left.key != right.key:
            return None
        a = _coeff_with_overrides(left, shape=())
        b = _coeff_with_overrides(right, shape=())
        a = np.broadcast_to(np.asarray(a), (_len(left.ids),))
        b = np.broadcast_to(np.asarray(b), (_len(right.ids),))
        if a.size != b.size:
            return None
        return np.broadcast_to((a * b).reshape(self.shape if self.size == a.size else shape),
                               shape)

    # -- units ------------------------------------------------------------------

    def rescale(self, units, dtype=None):
        if units is None:
            return super().rescale(units, dtype=dtype)
        converted = Quantity.rescale(self.value, units, dtype=dtype)
        ret = Quantity.__new__(type(self), converted.magnitude, converted._dimensionality)
        ret._uncertainty = Quantity(
            self._uncertainty.rescale(units, dtype=dtype).magnitude,
            ret._dimensionality,
        )
        ret._path = self._path
        ret._source_labels = dict(self._source_labels)
        ret._error_terms = []
        for term in self._error_terms:
            coefficient = _rescale_coefficient(term.coefficient, ret.units, ret.dtype)
            overrides = {position: _rescale_coefficient(value, ret.units, ret.dtype)
                         for position, value in term.overrides.items()}
            ret._error_terms.append(_Term(
                term.source_id, coefficient, term.ids, overrides,
                f"{term.path} -> {ret.dimensionality.string}",
                term.label, term._key,
            ))
        return ret

    convert = rescale

    @Quantity.units.setter
    def units(self, units):
        converted = self.rescale(units)
        self.magnitude[...] = converted.magnitude
        self._dimensionality = converted._dimensionality
        self._error_terms = converted._error_terms
        self._path = converted._path
        self._source_labels = converted._source_labels

    # -- linear arithmetic ------------------------------------------------------

    def _result_base(self, value):
        ret = Quantity.__new__(type(self), value.magnitude, value._dimensionality)
        ret._uncertainty = Quantity(
            np.zeros(ret.shape, np.result_type(ret.dtype, np.float64)),
            ret._dimensionality,
        )
        ret._error_terms = []
        ret._path = self._path
        ret._source_labels = dict(self._source_labels)
        return ret

    def _other_budget(self, other):
        if isinstance(other, ErrorBudget):
            if other._dimensionality != self._dimensionality:
                return other.rescale(self.units)
            return other
        if isinstance(other, UncertainQuantity):
            return ErrorBudget(other, self.units)
        return None

    def _plain_value(self, other):
        """The display value of an operand, without accounting terms."""
        if isinstance(other, ErrorBudget):
            if other._dimensionality != self._dimensionality:
                return other.rescale(self.units).value
            return other.value
        return None

    def __add__(self, other):
        accounted = self._plain_value(other)
        other_value = accounted if accounted is not None else self._exact_operand(other)
        res_value = Quantity.__add__(self.value, other_value)
        ret = self._result_base(res_value)
        ret._error_terms = [term.copy() for term in self._error_terms]
        other_budget = self._other_budget(other)
        if other_budget is not None:
            ret._error_terms.extend(term.copy() for term in other_budget._error_terms)
            ret._source_labels.update(other_budget._source_labels)
        return ret

    __radd__ = __add__

    def __sub__(self, other):
        accounted = self._plain_value(other)
        other_value = accounted if accounted is not None else self._exact_operand(other)
        res_value = Quantity.__sub__(self.value, other_value)
        ret = self._result_base(res_value)
        ret._error_terms = [term.copy() for term in self._error_terms]
        other_budget = self._other_budget(other)
        if other_budget is not None:
            for term in other_budget._error_terms:
                ret._error_terms.append(_Term(
                    term.source_id, term.coefficient * -1, term.ids,
                    {position: value * -1 for position, value in term.overrides.items()},
                    f"-({term.path})", term.label, term._key,
                ))
            ret._source_labels.update(other_budget._source_labels)
        return ret

    def __rsub__(self, other):
        if isinstance(other, ErrorBudget):
            return other.__sub__(self)
        if isinstance(other, UncertainQuantity):
            return ErrorBudget(other).__sub__(self)
        return ErrorBudget(other, self.units).__sub__(self)

    def __neg__(self):
        ret = self.copy_budget()
        ret.magnitude[...] = -ret.magnitude
        for term in ret._error_terms:
            term.coefficient = term.coefficient * -1
            term.overrides = {position: value * -1
                              for position, value in term.overrides.items()}
            term.path = f"-({term.path})"
        return ret

    def __pos__(self):
        return self.copy_budget()

    def _exact_operand(self, other):
        if isinstance(other, ErrorBudget):
            raise TypeError(
                "ErrorBudget addition/subtraction with another accounted result is "
                "handled by __add__/__sub__; this operand is not valid here"
            )
        if isinstance(other, Quantity):
            return Quantity(other).rescale(self.units)
        return Quantity(other, self._dimensionality)

    def _is_exact(self, other):
        if isinstance(other, ErrorBudget):
            return False
        if isinstance(other, UncertainQuantity):
            return not np.any(np.asarray(other.uncertainty.magnitude))
        return True

    def _exact_constant(self, other):
        if isinstance(other, Quantity):
            return Quantity(other)
        return Quantity(other)

    def __mul__(self, other):
        if not self._is_exact(other):
            raise TypeError(
                "ErrorBudget supports multiplication only by an error-free "
                "constant; represent a product of readings with explicit sources"
            )
        constant = self._exact_constant(other)
        res_value = Quantity.__mul__(self.value, constant)
        ret = self._result_base(res_value)
        for term in self._error_terms:
            ret._error_terms.append(_Term(
                term.source_id, term.coefficient * constant, term.ids,
                {position: value * constant for position, value in term.overrides.items()},
                f"{term.path} * {constant.dimensionality.string}", term.label, term._key,
            ))
        return ret

    __rmul__ = __mul__

    def __truediv__(self, other):
        if not self._is_exact(other):
            raise TypeError(
                "ErrorBudget supports division only by an error-free constant"
            )
        constant = self._exact_constant(other)
        res_value = Quantity.__truediv__(self.value, constant)
        ret = self._result_base(res_value)
        for term in self._error_terms:
            ret._error_terms.append(_Term(
                term.source_id, term.coefficient / constant, term.ids,
                {position: value / constant for position, value in term.overrides.items()},
                f"{term.path} / {constant.dimensionality.string}", term.label, term._key,
            ))
        return ret

    def __rtruediv__(self, other):
        raise TypeError("ErrorBudget does not support dividing an exact value by a reading")

    def __iadd__(self, other):
        new = self.__add__(other)
        self.magnitude[...] = new.magnitude
        self._error_terms = new._error_terms
        self._source_labels = new._source_labels
        return self

    def __isub__(self, other):
        new = self.__sub__(other)
        self.magnitude[...] = new.magnitude
        self._error_terms = new._error_terms
        self._source_labels = new._source_labels
        return self

    # -- broadcasting and selection ---------------------------------------------

    def broadcast_to(self, shape, source_ids=None):
        """Broadcast the value to ``shape``.

        Reusing the same measurement at several positions keeps the same
        source identifiers, so those positions are correlated automatically.
        If ``source_ids`` is given, the broadcast is instead described by the
        supplied compact id range (one independent record per output
        position).
        """
        target = tuple(shape)
        value = np.broadcast_to(self.magnitude, target)
        ret = Quantity.__new__(type(self), np.array(value), self._dimensionality)
        ret._uncertainty = Quantity(np.zeros(target, np.result_type(self.dtype, np.float64)),
                                    self._dimensionality)
        ret._path = f"broadcast({self._path})"
        ret._source_labels = dict(self._source_labels)
        ret._error_terms = []

        if source_ids is not None:
            if not isinstance(source_ids, ErrorSourceRange):
                ids = source_ids
                coefficient = 1
                if isinstance(source_ids, tuple) and len(source_ids) == 2 \
                        and not isinstance(source_ids[0], (int, np.integer)):
                    ids, coefficient = source_ids
            else:
                ids, coefficient = source_ids.ids, source_ids.coefficients
            ret._add_source_range(ErrorSourceRange(ids, coefficient, target))
            return ret

        positions = np.arange(self.size).reshape(self.shape if self.shape else (1,))
        mapping = np.broadcast_to(positions, target).reshape(-1)
        for term in self._error_terms:
            if term.ids is None:
                coefficient = term.coefficient
                base = _magnitude(coefficient)
                if np.asarray(base).ndim > 0:
                    coefficient = Quantity(
                        np.broadcast_to(np.asarray(base).reshape(-1), (self.size,))[mapping],
                        self._dimensionality,
                    )
                override_mapping = {}
                for position, override in term.overrides.items():
                    hits = np.where(mapping == position)[0]
                    for hit in hits:
                        override_mapping[int(hit)] = override
                ret._error_terms.append(_Term(
                    term.source_id, coefficient, None, override_mapping,
                    ret._path, term.label, term._key,
                ))
            else:
                ids = _take_ids(term.ids, mapping)
                base = _magnitude(term.coefficient)
                if np.asarray(base).ndim > 0:
                    coefficient = Quantity(
                        np.broadcast_to(np.asarray(base).reshape(-1), (self.size,))[mapping],
                        self._dimensionality,
                    )
                else:
                    coefficient = term.coefficient
                ret._error_terms.append(_Term(
                    None, coefficient, ids, {},
                    ret._path, term.label,
                ))
        return ret

    broadcast = broadcast_to

    def __getitem__(self, key):
        value = Quantity.__getitem__(self.value, key)
        ret = self._result_base(value)
        positions = np.arange(self.size).reshape(self.shape if self.shape else (1,))[key]
        flat = np.asarray(positions).reshape(-1)
        scalar = np.asarray(positions).ndim == 0
        for term in self._error_terms:
            if term.ids is None:
                base = _magnitude(term.coefficient)
                if np.asarray(base).ndim > 0 and np.asarray(base).size > 1:
                    coefficient = Quantity(np.asarray(base)[key] if not scalar
                                           else np.asarray(base).reshape(-1)[int(flat[0])],
                                           self._dimensionality)
                else:
                    coefficient = term.coefficient
                overrides = {}
                if term.overrides and flat.size:
                    for original_position, override in term.overrides.items():
                        mask = flat == original_position
                        if np.any(mask):
                            overrides[int(np.where(mask)[0][0])] = override
                ret._error_terms.append(_Term(
                    term.source_id, coefficient, None, overrides,
                    f"{term.path}[{key}]", term.label, term._key,
                ))
            else:
                ids = _slice_ids(term.ids, int(flat[0]) if scalar else flat)
                base = np.asarray(_magnitude(term.coefficient)).reshape(-1)
                coefficient = Quantity(base[flat] if base.size > 1 else base,
                                       self._dimensionality)
                overrides = {}
                seen = set()
                for local_position, original_position in enumerate(flat):
                    if int(original_position) not in term.overrides:
                        continue
                    key_position = int(original_position)
                    if key_position in seen:
                        # Repeated selections of the same record share its
                        # coefficient and source id; keep one local override.
                        continue
                    seen.add(key_position)
                    local = int(np.where(flat == original_position)[0][0])
                    overrides[local] = term.overrides[key_position]
                ret._error_terms.append(_Term(
                    None, coefficient, ids, overrides,
                    f"{term.path}[{key}]", term.label,
                ))
        return ret

    def repeat(self, repeats, axis=None):
        value = np.repeat(self.magnitude, repeats, axis=axis)
        positions = np.repeat(np.arange(self.size), repeats)
        return self._expand(value.shape, positions)

    def tile(self, reps):
        value = np.tile(self.magnitude, reps)
        positions = np.tile(np.arange(self.size), reps)
        return self._expand(value.shape, positions)

    def _expand(self, shape, positions):
        positions = np.asarray(positions).reshape(-1)
        ret = Quantity.__new__(type(self), self.magnitude.reshape(-1)[positions].reshape(shape),
                               self._dimensionality)
        ret._uncertainty = Quantity(np.zeros(shape, np.result_type(self.dtype, np.float64)),
                                    self._dimensionality)
        ret._path = f"expand({self._path})"
        ret._source_labels = dict(self._source_labels)
        ret._error_terms = []
        for term in self._error_terms:
            if term.ids is None:
                base = _magnitude(term.coefficient)
                if np.asarray(base).ndim == 0:
                    coefficient = term.coefficient
                else:
                    coefficient = Quantity(np.asarray(base).reshape(-1)[positions],
                                           self._dimensionality)
                overrides = {}
                for position, override in term.overrides.items():
                    target = np.where(positions == position)[0]
                    for target_position in target:
                        overrides[int(target_position)] = override
                ret._error_terms.append(_Term(term.source_id, coefficient, None,
                                              overrides, ret._path, term.label, term._key))
            else:
                ids = _take_ids(term.ids, positions)
                base = np.asarray(_magnitude(term.coefficient)).reshape(-1)
                coefficient = Quantity(base[positions] if base.size > 1 else base,
                                       self._dimensionality)
                ret._error_terms.append(_Term(None, coefficient, ids, {},
                                              ret._path, term.label))
        return ret

    # -- reductions -------------------------------------------------------------

    def sum(self, axis=None, dtype=None, out=None, keepdims=False,
            start=None, stop=None):
        """Sum the whole value, or a selected interval on a 1-D value.

        ``start`` and ``stop`` are positional bounds (``stop`` is exclusive).
        :meth:`sum_ids` selects records by source id instead.
        """
        if out is not None:
            raise NotImplementedError("out is not supported for ErrorBudget.sum")
        if start is not None or stop is not None:
            if self.shape == ():
                raise ValueError("interval summation requires a non-scalar result")
            if axis not in (None, 0) or self.ndim != 1:
                raise NotImplementedError(
                    "interval summation is supported for one-dimensional values"
                )
            return self[start:stop]._sum_full(dtype=dtype, keepdims=keepdims)

        if axis is None:
            return self._sum_full(dtype=dtype, keepdims=keepdims)
        if axis != 0 or self.ndim != 1:
            raise NotImplementedError("ErrorBudget.sum supports axis=None or axis=0 on 1-D values")
        return self._sum_full(dtype=dtype, keepdims=keepdims)

    total = sum
    nansum = sum

    def _sum_full(self, dtype=None, keepdims=False):
        total = Quantity(np.sum(self.magnitude, dtype=dtype), self._dimensionality)
        ret = Quantity.__new__(type(self), total.magnitude, total._dimensionality)
        ret._uncertainty = Quantity(np.array(0.0), self._dimensionality)
        ret._path = f"sum({self._path})"
        ret._source_labels = dict(self._source_labels)
        ret._error_terms = []
        for term in self._error_terms:
            coefficient = term.coefficient
            base = np.asarray(_magnitude(coefficient))
            if term.ids is None:
                values = _coeff_with_overrides(term, shape=self.shape if self.shape else ())
                base = np.asarray(values)
                if base.ndim == 0:
                    # A shared scalar coefficient is the same error at every
                    # position, so it adds to itself when the value is summed.
                    summed = base * self.size
                else:
                    summed = np.sum(base.reshape(-1))
                ret._error_terms.append(_Term(
                    term.source_id, Quantity(summed, self._dimensionality), None,
                    {}, f"sum({term.path})", term.label, term._key,
                ))
            else:
                ids = term.ids
                flat = base.reshape(-1) if base.ndim else np.broadcast_to(base, (_len(ids),))
                if flat.size == 1:
                    flat = np.broadcast_to(flat[0], (_len(ids),))
                if flat.size != _len(ids):
                    flat = np.broadcast_to(flat, (_len(ids),))
                # Keep compact unique ids as a compact term, so a million
                # record calibration does not turn into a million-entry
                # dictionary.  Duplicate ids (a broadcast measurement) are
                # combined here, because the value was summed.
                if isinstance(ids, range):
                    ret._error_terms.append(_Term(
                        None, Quantity(flat, self._dimensionality), ids,
                        {position: value for position, value in term.overrides.items()},
                        f"sum({term.path})", term.label,
                    ))
                else:
                    combined = {}
                    for source_id, value in zip(ids, flat):
                        combined[source_id] = combined.get(source_id, 0.0) + value
                    for position, value in term.overrides.items():
                        source_id = ids[position]
                        combined[source_id] += float(value.magnitude) - float(flat[position])
                    new_ids = _compact_ids(list(combined))
                    new_flat = np.asarray(list(combined.values()))
                    ret._error_terms.append(_Term(
                        None, Quantity(new_flat, self._dimensionality), new_ids, {},
                        f"sum({term.path})", term.label,
                    ))
        return ret

    def sum_ids(self, start=None, stop=None):
        """Sum records whose source ids fall in ``[start, stop)``."""
        if self.shape == ():
            raise ValueError("id-range summation requires a non-scalar result")
        if start is not None or stop is not None:
            terms = _merge_terms(self._error_terms)
            ranges = [term.ids for term in terms if isinstance(term.ids, range)]
            if not ranges:
                raise NotImplementedError("sum_ids requires compact range source ids")
            first = ranges[0]
            first_index = 0
            last_index = _len(first)
            if start is not None:
                first_index = (start - first.start) // first.step
                first_index = max(0, min(last_index, int(first_index)))
            if stop is not None:
                last_index = (stop - first.start) // first.step
                last_index = max(0, min(_len(first), int(last_index)))
                last_index = max(first_index, last_index)
            return self[first_index:last_index]._sum_full()
        return self._sum_full()

    sum_range = sum_ids

    def mean(self, axis=None, dtype=None, out=None, keepdims=False):
        if axis is not None and (axis != 0 or self.ndim != 1):
            raise NotImplementedError("ErrorBudget.mean supports axis=None or axis=0")
        total = self.sum(axis=axis, dtype=dtype, keepdims=keepdims)
        return total * (1.0 / self.size)

    def integrate(self, start=None, stop=None):
        return self.sum(start=start, stop=stop)

    # -- local coefficient edits ------------------------------------------------

    def with_source_coefficient(self, source_id, coefficient, index=None, axis=None):
        """Return a copy with a locally changed coefficient.

        ``source_id`` may be a shared id or one of the ids in a compact range.
        ``index`` selects the affected positions (or, for a ranged source, the
        matching record).  The edit is stored as a sparse override; a full
        coefficient vector is not generated for every intermediate record.
        The original result is left unchanged, so earlier signed paths remain
        queryable.
        """
        if axis is not None:
            raise NotImplementedError("axis-local coefficient edits are not supported")
        ret = self.copy_budget()
        replacement = _normalise_coefficient(coefficient, self.units, self.dtype)
        replacement_magnitude = _magnitude(replacement)
        found = False
        for i, term in enumerate(ret._error_terms):
            if term.ids is None:
                if term.source_id != source_id:
                    continue
                found = True
                if index is None:
                    ret._error_terms[i] = _Term(
                        term.source_id, replacement, None, {},
                        f"{term.path};coefficient[{source_id}]", term.label, term._key,
                    )
                else:
                    positions = _normalise_positions(index, ret.shape if ret.shape else (1,))
                    overrides = dict(term.overrides)
                    for position in positions:
                        overrides[int(position)] = replacement
                    ret._error_terms[i] = _Term(
                        term.source_id, term.coefficient, None, overrides,
                        f"{term.path};coefficient[{source_id}]@{index}", term.label, term._key,
                    )
            else:
                if not self._term_contains(term, source_id):
                    continue
                found = True
                try:
                    position = term.ids.index(source_id) if isinstance(term.ids, range) \
                        else list(term.ids).index(source_id)
                except ValueError:
                    continue
                positions = [position] if index is None else \
                    _normalise_positions(index, self.shape if self.shape else (1,))
                overrides = dict(term.overrides)
                for target in positions:
                    overrides[int(target)] = replacement
                ret._error_terms[i] = _Term(
                    None, term.coefficient, term.ids, overrides,
                    f"{term.path};coefficient[{source_id}]@{index or position}", term.label,
                )
        if not found:
            raise KeyError(f"unknown error source {source_id!r}")
        return ret

    set_source_coefficient = with_source_coefficient
    replace_source_coefficient = with_source_coefficient
    with_coefficient = with_source_coefficient
    update_source_coefficient = with_source_coefficient
    local_coefficient = with_source_coefficient

    def set_source_coefficient_inplace(self, source_id, coefficient, index=None):
        new = self.with_source_coefficient(source_id, coefficient, index=index)
        self._error_terms = new._error_terms
        self._source_labels = new._source_labels
        return self

    # -- persistence -----------------------------------------------------------

    def __array_finalize__(self, obj):
        UncertainQuantity.__array_finalize__(self, obj)
        self._error_terms = getattr(obj, "_error_terms", [])
        self._path = getattr(obj, "_path", "measurement")
        self._source_labels = getattr(obj, "_source_labels", {})

    def __setstate__(self, state):
        accounting = state[-1]
        state = state[:-1]
        UncertainQuantity.__setstate__(self, state)
        if isinstance(accounting, tuple) and len(accounting) == 3:
            self._error_terms, self._path, self._source_labels = accounting

    def __reduce__(self):
        reconstruct, reconstruct_args, state = UncertainQuantity.__reduce__(self)
        state = state + ((self._error_terms, self._path, self._source_labels),)
        return reconstruct, reconstruct_args, state

    # -- display ----------------------------------------------------------------

    def __repr__(self):
        return "%s(%r, %s, %r)" % (
            type(self).__name__, self.magnitude, self.dimensionality.string,
            self.uncertainty.magnitude,
        )


def covariance(left, right):
    """Covariance between two accounted results."""
    if not isinstance(left, ErrorBudget):
        left = ErrorBudget(left)
    if not isinstance(right, ErrorBudget):
        right = ErrorBudget(right)
    return left.covariance(right)


# Alternative spellings for the same implementation.  They make the entry
# point discoverable for code bases which already use a different vocabulary.
UncertaintyBudget = ErrorBudget
ErrorLedger = ErrorBudget
AccountedQuantity = ErrorBudget
AccountingQuantity = ErrorBudget
AccountingUncertainQuantity = ErrorBudget
CorrelatedUncertainQuantity = ErrorBudget
LinearUncertainQuantity = ErrorBudget
Measure = ErrorBudget
Measurement = ErrorBudget
SourceAwareQuantity = ErrorBudget
SourceAwareUncertainQuantity = ErrorBudget
SourceUncertainQuantity = ErrorBudget
TraceableUncertainQuantity = ErrorBudget
