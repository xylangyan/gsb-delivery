# Unless explicitly stated otherwise all files in this repository are licensed
# under the Apache License 2.0.
# This product includes software developed at Datadog (https://www.datadoghq.com/).
# Copyright 2020 Datadog, Inc.

"""Merging per-station DDSketch summaries into one sketch per column.

Raw samples are often discarded after a station emits a protobuf summary. The
summaries of a single column are individually valid but may use different
mapping index offsets, so they cannot be combined with :meth:`merge` directly.
This module rebuilds each summary under one canonical mapping per column and
merges the stations in a fixed order. Merging is order independent for
compatible sketches, so the same call order can be reused for every column.
"""

import copy

from .mapping import LogarithmicMapping
from .store import CollapsingHighestDenseStore
from .store import CollapsingLowestDenseStore
from .store import DenseStore


class IncompatibleStationsError(ValueError):
    """Raised when station summaries of a column cannot be merged together."""

    def __init__(self, column, station_a, station_b, reason):
        self.column = column
        self.station_a = station_a
        self.station_b = station_b
        self.reason = reason
        super(IncompatibleStationsError, self).__init__(
            "column %r: stations %r and %r are incompatible: %s"
            % (column, station_a, station_b, reason)
        )


def _empty_store_like(prototype):
    # type: (object) -> object
    """Create a new empty store of the same kind and limit as ``prototype``."""
    if isinstance(prototype, CollapsingLowestDenseStore):
        return CollapsingLowestDenseStore(prototype.bin_limit)
    if isinstance(prototype, CollapsingHighestDenseStore):
        return CollapsingHighestDenseStore(prototype.bin_limit)
    return DenseStore()


def _station_signature(sketch):
    # type: (object) -> tuple
    return (
        type(sketch._store),
        getattr(sketch._store, "bin_limit", None),
        type(sketch._negative_store),
        getattr(sketch._negative_store, "bin_limit", None),
    )


def _shifted_key_copy(store, shift):
    # type: (object, int) -> object
    """Copy a store with every bin key shifted by ``shift``.

    Bin keys are the absolute values ``index + offset``. Shifting ``offset``,
    ``min_key`` and ``max_key`` by the same amount relabels the bins without
    touching their counts. A fractional shift is refused: it would change the
    value each bin reconstructs.
    """
    if shift != int(shift):
        raise ValueError("cannot shift bin keys by a fractional amount: %r" % shift)
    shift = int(shift)
    shifted = _empty_store_like(store)
    if store.count == 0:
        return shifted
    shifted.bins = store.bins[:]
    shifted.count = store.count
    shifted.min_key = int(store.min_key) + shift
    shifted.max_key = int(store.max_key) + shift
    shifted.offset = int(store.offset) + shift
    if hasattr(store, "is_collapsed"):
        shifted.is_collapsed = store.is_collapsed
    return shifted


def _rebase(sketch, mapping):
    # type: (object, object) -> object
    """Return a copy of ``sketch`` whose stores use ``mapping``."""
    shift = mapping._offset - sketch._mapping._offset
    rebased = copy.copy(sketch)
    rebased._mapping = mapping
    rebased._relative_accuracy = mapping.relative_accuracy
    rebased._store = _shifted_key_copy(sketch._store, shift)
    rebased._negative_store = _shifted_key_copy(sketch._negative_store, shift)
    return rebased


def _empty_like(sketch, mapping):
    # type: (object, object) -> object
    result = copy.copy(sketch)
    result._mapping = mapping
    result._relative_accuracy = mapping.relative_accuracy
    result._store = _empty_store_like(sketch._store)
    result._negative_store = _empty_store_like(sketch._negative_store)
    result._zero_count = 0.0
    result._count = 0
    result._min = float("+inf")
    result._max = float("-inf")
    result._sum = 0.0
    return result


def merge_column(column, stations, relative_accuracy=None, station_order=None):
    # type: (object, dict, float, list) -> object
    """Merge the per-station summaries of a single column.

    Args:
        column: the column name, used in error messages.
        stations (dict): maps a station name to its DDSketch summary.
        relative_accuracy (float, optional): accuracy to rebuild every station
            under. Defaults to the first station's accuracy.
        station_order (list, optional): explicit merge order. Defaults to the
            sorted station names so the same order is used for every column.

    Returns:
        The merged sketch, or ``None`` if ``stations`` is empty.

    Raises:
        IncompatibleStationsError: if two stations disagree on the store kind
        or bin limit, in which case no common product can be produced.
    """
    if not stations:
        return None

    order = list(station_order) if station_order is not None else sorted(stations)
    missing = [station for station in order if station not in stations]
    extra = [station for station in stations if station not in order]
    if missing or extra:
        raise IncompatibleStationsError(
            column,
            missing[0] if missing else order[0],
            extra[0] if extra else order[-1],
            "station order does not match the stations of this column",
        )

    if relative_accuracy is None:
        relative_accuracy = stations[order[0]]._mapping.relative_accuracy
    mapping = LogarithmicMapping(
        relative_accuracy, offset=stations[order[0]]._mapping._offset
    )

    reference = stations[order[0]]
    signature = _station_signature(reference)
    gamma = reference._mapping.gamma
    for station in order[1:]:
        if stations[station]._mapping.gamma != gamma:
            raise IncompatibleStationsError(
                column,
                order[0],
                station,
                "different relative accuracy (gamma)",
            )
        if _station_signature(stations[station]) != signature:
            raise IncompatibleStationsError(
                column, order[0], station, "different store kind or bin limit"
            )
        shift = mapping._offset - stations[station]._mapping._offset
        if shift != int(shift):
            raise IncompatibleStationsError(
                column,
                order[0],
                station,
                "index offsets differ by a fractional amount",
            )

    result = None
    for station in order:
        sketch = stations[station]
        candidate = _rebase(sketch, copy.copy(mapping))
        if result is None:
            result = candidate
        else:
            result.merge(candidate)

    return result


class ColumnMerger(object):
    """Incrementally merge the summaries of one column.

    The merged sketch is kept under a canonical mapping. When a late station
    is delivered, only its summary is rebased and merged, so a supplement that
    touches just the last segment does not replay the whole column.
    """

    def __init__(self, column, relative_accuracy=None, offset=None):
        self.column = column
        self._relative_accuracy = relative_accuracy
        self._offset = offset
        self._mapping = None
        self._signature = None
        self._stations = {}
        self._merged = None

    @property
    def sketch(self):
        return self._merged

    @property
    def stations(self):
        return dict(self._stations)

    def add(self, station, sketch):
        """Add a station and merge just that station in.

        Adding an unknown station costs one rebase and one merge. Replacing a
        station cannot subtract its old counts, so it rebuilds the column.
        """
        if self._mapping is None:
            relative_accuracy = (
                self._relative_accuracy
                if self._relative_accuracy is not None
                else sketch._mapping.relative_accuracy
            )
            offset = (
                self._offset if self._offset is not None else sketch._mapping._offset
            )
            self._mapping = LogarithmicMapping(relative_accuracy, offset=offset)
            self._signature = _station_signature(sketch)
            self._relative_accuracy = relative_accuracy

        self._check_compatible(station, sketch)
        replacing = station in self._stations
        self._stations[station] = sketch

        if self._merged is None:
            self._merged = _rebase(sketch, copy.copy(self._mapping))
        elif replacing:
            self._rebuild()
        else:
            self._merged.merge(_rebase(sketch, copy.copy(self._mapping)))
        return self._merged

    def _rebuild(self):
        self._merged = None
        for name in sorted(self._stations):
            candidate = _rebase(self._stations[name], copy.copy(self._mapping))
            if self._merged is None:
                self._merged = candidate
            else:
                self._merged.merge(candidate)

    def _check_compatible(self, station, sketch):
        if sketch._mapping.gamma != self._mapping.gamma:
            raise IncompatibleStationsError(
                self.column,
                self._first_station(),
                station,
                "different relative accuracy (gamma)",
            )
        if _station_signature(sketch) != self._signature:
            raise IncompatibleStationsError(
                self.column,
                self._first_station(),
                station,
                "different store kind or bin limit",
            )
        shift = self._mapping._offset - sketch._mapping._offset
        if shift != int(shift):
            raise IncompatibleStationsError(
                self.column,
                self._first_station(),
                station,
                "index offsets differ by a fractional amount",
            )

    def _first_station(self):
        return next(iter(self._stations), None)

