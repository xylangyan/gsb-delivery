"""Nested left joins and on-demand left-join windows.

The public ``akimbo.join`` (and the ``.ak.join`` accessor method) keeps the
historical output format: a table copy with a nested list of matching right
records.  :class:`NestedJoinPlan` is the opt-in alternative.  Building the
plan only stores O(len(left) + len(right)) grouping information (a key
dictionary, group offsets and original row numbers), never one pointer per
actual matching pair and never a flattened copy of every nested value.
Windows are materialised only for the left rows that are actually requested.
"""

from __future__ import annotations

import math
from typing import Any

import awkward as ak
import numpy as np

__all__ = [
    "NestedJoinPlan",
    "JoinPlan",
    "join_array",
    "join_plan",
    "join_windows",
    "group_index",
    "make_plan",
]


def _key_values(array: ak.Array, field: str) -> tuple[np.ndarray, np.ndarray]:
    """Return (values, missing mask) for a scalar key field.

    Awkward returns a masked array for most nullable scalar types and a plain
    array containing NaN for nullable floats.  Both forms are normalised here.
    """
    try:
        values = ak.to_numpy(array[field])
    except (IndexError, TypeError):
        if len(array):
            raise
        return np.empty(0, dtype=object), np.zeros(0, dtype=bool)
    if isinstance(values, np.ma.MaskedArray):
        missing = np.ma.getmaskarray(values).astype(bool, copy=True)
        values = np.asarray(values.data)
    else:
        values = np.asarray(values)
        missing = np.zeros(len(values), dtype=bool)
    if values.ndim != 1:
        raise ValueError(f"join key {field!r} must be one-dimensional")
    if values.dtype.kind in "fc":
        missing |= np.isnan(values)
    elif values.dtype.kind == "O":
        for i, value in enumerate(values):
            if value is None:
                missing[i] = True
            elif isinstance(value, float) and math.isnan(value):
                missing[i] = True
    return values, missing


def _unique_inverse(
    left_values: np.ndarray, right_values: np.ndarray
) -> tuple[np.ndarray, list[Any]]:
    """Factorise two key arrays together.

    Returns the inverse code of every left and right value (in that order)
    and the list of distinct values.  The values need not be sortable or even
    have the same dtype; the fallback keeps key equality semantics of Python
    dictionaries.
    """
    if not len(left_values) and not len(right_values):
        return np.empty(0, dtype=np.int64), []
    numeric_kinds = set("iuf")
    left_kind = left_values.dtype.kind
    right_kind = right_values.dtype.kind
    both_numeric = left_kind in numeric_kinds and right_kind in numeric_kinds
    same_kind = left_kind == right_kind and left_kind in set("SUO")
    use_numpy = both_numeric or same_kind
    if use_numpy:
        # Numeric keys of different widths (int32/int64, int/float) compare
        # together.  Strings and objects are compared only with their own kind:
        # numpy would otherwise cast `"2"` to `2`, losing exact key semantics.
        values = np.concatenate([left_values, right_values])
        try:
            unique, inverse = np.unique(values, return_inverse=True)
            return inverse.astype(np.int64, copy=False), unique.tolist()
        except TypeError:
            pass
    # Mixed (string vs number) or otherwise exotic scalar values.  Plain
    # Python equality is used: `"2"` and `2` stay distinct, while `2` and
    # `2.0` compare equal as in a dictionary.
    mapping: dict[Any, int] = {}
    inverse = np.empty(len(left_values) + len(right_values), dtype=np.int64)
    for i, value in enumerate(list(left_values.tolist()) + list(right_values.tolist())):
        try:
            group = mapping.get(value)
        except TypeError:
            # Unhashable scalar (rare): fall back to linear equality.
            group = None
            for other, group0 in mapping.items():
                if other == value:
                    group = group0
                    break
        if group is None:
            mapping[value] = len(mapping)
            group = mapping[value]
        inverse[i] = group
    return inverse, list(mapping)


class _GroupIndex:
    """Key grouping shared by whole joins and window plans.

    ``left_group[row]`` is -1 for rows with a null key (which never match).
    ``right_sorted`` contains original right positions in key groups, in
    original right order within each group.  ``starts`` and ``counts`` give
    the slice of ``right_sorted`` belonging to each key group.
    """

    def __init__(
        self,
        left_values: np.ndarray,
        left_missing: np.ndarray,
        right_values: np.ndarray,
        right_missing: np.ndarray,
    ):
        self.n_left = len(left_values)
        self.n_right = len(right_values)
        self.left_missing = left_missing
        self.right_missing = right_missing

        inverse, unique = _unique_inverse(
            left_values[~left_missing], right_values[~right_missing]
        )
        self.unique = unique
        n_groups = len(unique)
        n_left_valid = int((~left_missing).sum())

        self.left_group = np.full(self.n_left, -1, dtype=np.int64)
        self.left_group[~left_missing] = inverse[:n_left_valid]
        self.right_group = np.full(self.n_right, -1, dtype=np.int64)
        self.right_group[~right_missing] = inverse[n_left_valid:]

        self.right_counts = np.bincount(
            self.right_group[self.right_group >= 0], minlength=n_groups
        ).astype(np.int64, copy=False)
        self.starts = np.concatenate(
            [np.zeros(1, dtype=np.int64), np.cumsum(self.right_counts)]
        )

        # Stable sort keeps multiple right records for one key in original
        # right-table order.  Only original row numbers are stored: one per
        # right row, never one per matching pair.
        right_order = np.argsort(self.right_group[self.right_group >= 0], kind="stable")
        self.right_original = np.nonzero(~right_missing)[0]
        self.right_sorted = self.right_original[right_order]

        self.left_counts = np.zeros(self.n_left, dtype=np.int64)
        left_groups = self.left_group
        valid = left_groups >= 0
        self.left_counts[valid] = self.right_counts[left_groups[valid]]

    def group_positions(self, group: int) -> np.ndarray:
        if group < 0:
            return np.empty(0, dtype=np.int64)
        return self.right_sorted[self.starts[group] : self.starts[group + 1]]

    def flat_positions(self, rowids: np.ndarray) -> np.ndarray:
        """Original right positions for a vector of left row numbers."""
        if not len(rowids):
            return np.empty(0, dtype=np.int64)
        counts = self.left_counts[rowids]
        total = int(counts.sum())
        if total == 0:
            return np.empty(0, dtype=np.int64)
        groups = self.left_group[rowids]
        prior = np.concatenate([[0], np.cumsum(counts)[:-1]])
        offsets = np.repeat(self.starts[groups] - prior, counts)
        return self.right_sorted[offsets + np.arange(total)]

    def window_sources(self, positions: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Counts and flat right positions for selected left positions."""
        counts = self.left_counts[positions].astype(np.int64, copy=False)
        return counts, self.flat_positions(positions)


def group_index(
    left: ak.Array, right: ak.Array, key: str, rkey: str | None = None
) -> _GroupIndex:
    left_values, left_missing = _key_values(left, key)
    right_values, right_missing = _key_values(right, rkey or key)
    return _GroupIndex(left_values, left_missing, right_values, right_missing)


def join_array(
    left: ak.Array,
    right: ak.Array,
    key: str,
    colname: str = "match",
    rkey: str | None = None,
    source: bool = False,
    positions: bool = False,
    key_field: str = "_ak_key",
    source_field: str = "_ak_source",
    position_field: str = "_ak_position",
) -> ak.Array:
    """Whole-table nested left join, preserving left row order.

    This is the implementation behind ``akimbo.join``.  Unlike the old
    forward-only merge cursor, grouping is looked up independently for every
    left row, so a second left row with the same key still gets the complete
    group.  ``sort`` is not needed: sorting/grouping is internal and does not
    reorder the output.
    """
    grouping = group_index(left, right, key, rkey)
    flat = grouping.flat_positions(np.arange(grouping.n_left, dtype=np.int64))
    nested = ak.unflatten(right[flat], grouping.left_counts)
    out = ak.with_field(left, nested, colname)

    if positions:
        out = ak.with_field(
            out,
            ak.Array(np.arange(grouping.n_left, dtype=np.int64)),
            position_field,
        )
    if source:
        source_lists = ak.unflatten(
            ak.Array(flat.astype(np.int64, copy=False)), grouping.left_counts
        )
        out = ak.with_field(out, source_lists, source_field)
    if positions or source:
        # The actual key is also useful when the two tables use different
        # key field names.
        out = ak.with_field(out, left[key], key_field)
    return out


def _labels_from_object(obj: Any) -> Any:
    """Best-effort pandas index for a dataframe/series-like object."""
    index = getattr(obj, "index", None)
    if index is None:
        return None
    try:
        return index.copy()
    except AttributeError:
        return index


def _as_ak(obj: Any) -> tuple[ak.Array, Any]:
    """Accept awkward arrays as well as pandas-like objects.

    Pandas index labels are captured separately.  A pandas frame whose index
    is stored in the awkward record (named, or as ``__index_level_0__``) is
    reduced back to its columns so the join output is a clean record array.
    """
    if isinstance(obj, ak.Array):
        return obj, _labels_from_object(obj)
    if isinstance(obj, ak.Record):
        return ak.Array([obj]), None
    if hasattr(obj, "ak") and hasattr(obj.ak, "array"):
        array = obj.ak.array
        labels = _labels_from_object(obj)
        index_names = _index_field_names(obj, array.fields)
        if index_names and index_names <= set(array.fields):
            array = array[[_ for _ in array.fields if _ not in index_names]]
        return array, labels
    return ak.Array(ak.to_layout(obj)), None


def _index_field_names(obj: Any, fields=None) -> set[str]:
    """Arrow field names used by the object's pandas index, if present.

    PyArrow renames an index level to ``__index_level_<n>__`` when its name
    collides with a data column (or is unnamed).  This mirrors that rule
    without converting the full object to arrow.
    """
    index = getattr(obj, "index", None)
    if index is None:
        return set()
    if hasattr(obj, "columns"):
        column_names = {str(_) for _ in obj.columns}
    elif getattr(obj, "name", None) is not None:
        column_names = {str(obj.name)}
    else:
        column_names = set()

    names = set()
    for level in range(getattr(index, "nlevels", 1)):
        name = index.names[level]
        fallback = f"__index_level_{level}__"
        if name is None or str(name) in column_names:
            names.add(fallback)
        else:
            names.add(str(name))
    if fields is not None:
        names = {_ for _ in names if _ in fields}
    return names


class _LocIndexer:
    def __init__(self, plan: NestedJoinPlan, by: str):
        self._plan = plan
        self._by = by

    def __getitem__(self, item):
        return self._plan.window(item, by=self._by)


class NestedJoinPlan:
    """A reusable, compact nested left-join plan with on-demand windows.

    The plan retains the original left and right arrays and O(n) key grouping
    data.  It does not materialise nested match lists until :meth:`window` (or
    one of its aliases) is called.  A window therefore costs only the rows
    requested and their right match groups.

    Parameters
    ----------
    left, right: awkward arrays, or pandas-like objects with an ``.ak``
        accessor.  Pandas index labels, including duplicate labels, are
        captured when the plan is created.
    key: field name of the left match key.
    rkey: field name of the right match key, defaults to ``key``.
    colname: output field name for the nested right records.
    labels: optional pandas index labels for the left rows.  When the left
        object is a pandas object, its index is used automatically.
    """

    def __init__(
        self,
        left,
        right,
        key: str,
        colname: str = "match",
        rkey: str | None = None,
        labels=None,
        source_field: str = "_ak_source",
        position_field: str = "_ak_position",
        key_field: str = "_ak_key",
        include_source: bool = True,
        include_position: bool = True,
        include_key: bool = True,
    ):
        self.left, labels0 = _as_ak(left)
        self.right, _ = _as_ak(right)
        if labels is None:
            labels = labels0
        self.key = key
        self.rkey = rkey or key
        self.colname = colname
        self.source_field = source_field
        self.position_field = position_field
        self.key_field = key_field
        self.include_source = include_source
        self.include_position = include_position
        self.include_key = include_key

        if colname in self.left.fields:
            raise ValueError(f"{colname!r} already exists in the left table")

        self.grouping = group_index(self.left, self.right, key, self.rkey)
        self._labels = self._coerce_labels(labels)
        self._labels_np = self._labels_values()

    # ------------------------------------------------------------------
    # basic plan information
    @property
    def labels(self):
        """The captured left index labels (pandas Index when available)."""
        return self._labels

    @property
    def positions(self) -> np.ndarray:
        """Original zero-based left-row positions."""
        return np.arange(len(self.left), dtype=np.int64)

    @property
    def tickets(self):
        return self._labels

    @property
    def n_left(self) -> int:
        return len(self.left)

    @property
    def n_right(self) -> int:
        return len(self.right)

    def __len__(self) -> int:
        return len(self.left)

    def __repr__(self) -> str:
        return (
            f"<NestedJoinPlan {self.n_left} left rows, {self.n_right} right rows, "
            f"key={self.key!r}, colname={self.colname!r}>"
        )

    def _coerce_labels(self, labels):
        try:
            import pandas as pd
        except ImportError:  # pragma: no cover - pandas is optional
            if labels is None:
                return np.arange(self.n_left, dtype=np.int64)
            return np.asarray(labels)
        if labels is None:
            return pd.RangeIndex(self.n_left)
        if isinstance(labels, pd.Index):
            return labels.copy()
        return pd.Index(labels)

    def _labels_values(self) -> np.ndarray:
        try:
            import pandas as pd

            if isinstance(self._labels, pd.MultiIndex):
                return np.asarray(self._labels.tolist(), dtype=object)
        except ImportError:  # pragma: no cover
            pass
        return np.asarray(self._labels)

    def label_at(self, position: int):
        return self._labels[position]

    def position_of(self, ticket, all: bool = False):
        """Original position(s) carrying a pandas label/ticket."""
        positions = self._positions_for_tickets(ticket)
        if all:
            return positions
        if not len(positions):
            raise KeyError(ticket)
        return int(positions[0])

    def source_of(self, position: int) -> list[int]:
        """Original right positions in one left row's complete match group."""
        group = int(self.grouping.left_group[position])
        return self.grouping.group_positions(group).tolist()

    def record(self, position: int | None = None, ticket=None) -> dict:
        """Metadata for one left ticket without materialising the window."""
        if position is None:
            position = self.position_of(ticket)
        position = int(position)
        if position < 0:
            position += self.n_left
        if position < 0 or position >= self.n_left:
            raise IndexError(position)
        return {
            "position": position,
            "ticket": self.label_at(position),
            "key": self.left[self.key][position],
            "source": self.source_of(position),
        }

    # ------------------------------------------------------------------
    # window selection
    def _positions_for_tickets(self, tickets) -> np.ndarray:
        if tickets is None:
            return np.empty(0, dtype=np.int64)
        if isinstance(tickets, (str, bytes)) or not isinstance(
            tickets, (list, tuple, set, np.ndarray)
        ):
            tickets = [tickets]
        lookup = self._ticket_lookup()
        positions: set[int] = set()
        found_all = True
        for ticket in tickets:
            if _is_missing_label(ticket):
                positions.update(self._missing_label_positions())
                continue
            try:
                found = lookup.get(ticket)
            except TypeError:  # pragma: no cover - unhashable label
                found = None
            if found is None:
                found_all = False
                continue
            positions.update(found)
        if not found_all:
            # Fall back to elementwise equality for labels that cannot be
            # dictionary keys (or that are absent, e.g. NaN edge cases).
            labels = self._labels_np
            for ticket in tickets:
                try:
                    equal = np.asarray(labels == ticket, dtype=bool)
                except (TypeError, ValueError):
                    equal = np.array([value == ticket for value in labels], dtype=bool)
                if equal.ndim == 1:
                    positions.update(np.nonzero(equal)[0].tolist())
        if not positions:
            return np.empty(0, dtype=np.int64)
        return np.array(sorted(positions), dtype=np.int64)

    def _ticket_lookup(self) -> dict:
        lookup = getattr(self, "_ticket_lookup_cache", None)
        if lookup is None:
            lookup = {}
            try:
                values = self._labels_np.tolist()
            except AttributeError:  # pragma: no cover
                values = list(self._labels_np)
            for position, value in enumerate(values):
                if _is_missing_label(value):
                    continue
                try:
                    lookup.setdefault(value, []).append(position)
                except TypeError:  # pragma: no cover - unhashable label
                    pass
            self._ticket_lookup_cache = lookup
        return lookup

    def _missing_label_positions(self) -> list[int]:
        positions = getattr(self, "_missing_label_cache", None)
        if positions is None:
            positions = [
                i for i, value in enumerate(self._labels_np) if _is_missing_label(value)
            ]
            self._missing_label_cache = positions
        return positions

    def _positions_for_keys(self, keys) -> np.ndarray:
        if keys is None:
            return np.empty(0, dtype=np.int64)
        if isinstance(keys, (str, bytes)):
            keys = [keys]
        elif not isinstance(keys, (list, tuple, set, np.ndarray)):
            keys = [keys]
        lookup = self._key_lookup()
        groups = set()
        for key in keys:
            try:
                group = lookup.get(key)
            except TypeError:  # pragma: no cover - unhashable key values
                group = None
            if group is not None:
                groups.add(group)
            else:
                groups.update(
                    group
                    for group, value in enumerate(self.grouping.unique)
                    if value == key
                )
        if not groups:
            return np.empty(0, dtype=np.int64)
        return np.nonzero(np.isin(self.grouping.left_group, list(groups)))[0]

    def _key_lookup(self) -> dict:
        lookup = getattr(self, "_key_lookup_cache", None)
        if lookup is None:
            lookup = {}
            for group, value in enumerate(self.grouping.unique):
                try:
                    lookup[value] = group
                except TypeError:  # pragma: no cover
                    pass
            self._key_lookup_cache = lookup
        return lookup

    @staticmethod
    def _as_positions(values) -> np.ndarray:
        if isinstance(values, slice):
            if values.stop is None:
                raise ValueError("open-ended position slices are not supported")
            return np.arange(
                values.start or 0, values.stop, values.step or 1, dtype=np.int64
            )
        if isinstance(values, (int, np.integer)):
            return np.array([int(values)], dtype=np.int64)
        return np.asarray(values, dtype=np.int64)

    def _select(
        self,
        selector=None,
        by: str | None = None,
        position=None,
        positions=None,
        original_position=None,
        original_positions=None,
        pos=None,
        rows=None,
        ticket=None,
        tickets=None,
        label=None,
        labels=None,
        index=None,
        indexes=None,
        original_ticket=None,
        original_tickets=None,
        key=None,
        keys=None,
        match_key=None,
        limit: int | None = None,
        all: bool = False,
    ) -> np.ndarray:
        selectors = {
            "position": _first_not_none(
                position, positions, original_position, original_positions, pos, rows
            ),
            "ticket": _first_not_none(
                ticket,
                tickets,
                label,
                labels,
                index,
                indexes,
                original_ticket,
                original_tickets,
            ),
            "key": _first_not_none(key, keys, match_key),
        }
        if selector is not None and not any(
            value is not None for value in selectors.values()
        ):
            if by is None:
                by = "position"
            selectors[by] = selector
        elif selector is not None:
            raise TypeError("pass window selectors either positionally or by keyword")

        masks = []
        for name, value in selectors.items():
            if value is None:
                continue
            if name == "position":
                pos_values = self._as_positions(value)
                # Negative positions count from the end, as in pandas/awkward.
                pos_values = np.where(
                    pos_values < 0, pos_values + self.n_left, pos_values
                )
                mask = np.zeros(self.n_left, dtype=bool)
                valid = (pos_values >= 0) & (pos_values < self.n_left)
                if not valid.all():
                    bad = pos_values[~valid]
                    if len(bad):
                        raise IndexError(f"position out of range: {bad.tolist()}")
                mask[pos_values[valid]] = True
                masks.append(mask)
            elif name == "ticket":
                positions = self._positions_for_tickets(value)
                mask = np.zeros(self.n_left, dtype=bool)
                mask[positions] = True
                masks.append(mask)
            else:
                positions = self._positions_for_keys(value)
                mask = np.zeros(self.n_left, dtype=bool)
                mask[positions] = True
                masks.append(mask)

        if not masks:
            if not all:
                raise ValueError(
                    "no window selector given; pass position=, ticket=, key=, "
                    "or all=True for the whole table"
                )
            mask = np.ones(self.n_left, dtype=bool)
        elif all:
            mask = np.ones(self.n_left, dtype=bool)
        else:
            mask = masks[0]
            for other in masks[1:]:
                mask &= other
        positions = np.nonzero(mask)[0]
        if limit is not None:
            positions = positions[: int(limit)]
        return positions

    def _labels_for(self, positions: np.ndarray):
        try:
            import pandas as pd

            if isinstance(self._labels, pd.Index):
                return self._labels.take(positions)
        except ImportError:  # pragma: no cover
            pass
        return np.asarray(self._labels)[positions]

    def _materialise(
        self,
        positions: np.ndarray,
        *,
        include_source: bool | None = None,
        include_position: bool | None = None,
        include_key: bool | None = None,
        source_field: str | None = None,
        position_field: str | None = None,
        key_field: str | None = None,
    ) -> ak.Array:
        if include_source is None:
            include_source = self.include_source
        if include_position is None:
            include_position = self.include_position
        if include_key is None:
            include_key = self.include_key
        source_field = source_field or self.source_field
        position_field = position_field or self.position_field
        key_field = key_field or self.key_field

        grouping = self.grouping
        counts, flat = grouping.window_sources(positions)
        nested = ak.unflatten(self.right[flat], counts)
        out = ak.with_field(self.left[positions], nested, self.colname)
        if include_position:
            out = ak.with_field(
                out,
                ak.Array(positions.astype(np.int64, copy=False)),
                position_field,
            )
        if include_source:
            sources = ak.unflatten(ak.Array(flat.astype(np.int64, copy=False)), counts)
            out = ak.with_field(out, sources, source_field)
        if include_key:
            out = ak.with_field(out, out[self.key], key_field)
        return out

    def _to_pandas(self, array: ak.Array, positions: np.ndarray, series: bool = False):
        try:
            import pandas as pd
        except ImportError as exc:  # pragma: no cover - pandas is optional
            raise ImportError(
                "pandas is required for pandas windows; use as_pandas=False"
            ) from exc
        arrow = ak.to_arrow(array, extensionarray=False)
        labels = self._labels_for(positions)
        if series:
            return pd.Series(pd.arrays.ArrowExtensionArray(arrow), index=labels)
        table = ak.to_arrow_table(array, extensionarray=False)
        frame = table.to_pandas(types_mapper=pd.ArrowDtype)
        frame.index = labels
        return frame

    def window(
        self,
        selector=None,
        by: str | None = None,
        *,
        position=None,
        positions=None,
        original_position=None,
        original_positions=None,
        pos=None,
        rows=None,
        ticket=None,
        tickets=None,
        label=None,
        labels=None,
        index=None,
        indexes=None,
        original_ticket=None,
        original_tickets=None,
        key=None,
        keys=None,
        match_key=None,
        limit: int | None = None,
        all: bool = False,
        as_pandas: bool = True,
        series: bool = False,
        source_field: str | None = None,
        position_field: str | None = None,
        key_field: str | None = None,
        include_source: bool | None = None,
        include_position: bool | None = None,
        include_key: bool | None = None,
    ):
        """Materialise a window for selected left tickets.

        Select by original position (``position=``/``positions=`` or the
        first positional argument), by pandas label/ticket (``ticket=`` or
        ``by="ticket"``), or by left key (``key=``).  Rows are returned in
        original intake order with their original pandas labels, even when a
        label occurs more than once.

        Metadata fields (``_ak_position``, ``_ak_key`` and ``_ak_source``)
        identify each left row's original position and key, and every right
        list item's original right-table position.
        """
        selected = self._select(
            selector,
            by=by,
            position=position,
            positions=positions,
            original_position=original_position,
            original_positions=original_positions,
            pos=pos,
            rows=rows,
            ticket=ticket,
            tickets=tickets,
            label=label,
            labels=labels,
            index=index,
            indexes=indexes,
            original_ticket=original_ticket,
            original_tickets=original_tickets,
            key=key,
            keys=keys,
            match_key=match_key,
            limit=limit,
            all=all,
        )
        array = self._materialise(
            selected,
            include_source=include_source,
            include_position=include_position,
            include_key=include_key,
            source_field=source_field,
            position_field=position_field,
            key_field=key_field,
        )
        if not as_pandas:
            return array
        return self._to_pandas(array, selected, series=series)

    windows = window
    get_window = window
    take = window
    open = window
    query = window
    select = window

    def at_position(self, position, **kwargs):
        """Window by one original zero-based left position."""
        return self.window(position=position, **kwargs)

    def by_position(self, position, **kwargs):
        """Window by one or more original left positions."""
        return self.window(positions=position, **kwargs)

    def by_ticket(self, ticket, **kwargs):
        """Window by pandas label; duplicate labels return all their rows."""
        return self.window(ticket=ticket, **kwargs)

    def by_key(self, key, **kwargs):
        """Window by left match key."""
        return self.window(key=key, **kwargs)

    def to_pandas(self, series: bool = False):
        """Materialise the whole table; use only for small tables."""
        return self.window(all=True, as_pandas=True, series=series)

    def to_arrow(self, all: bool = True):
        if all:
            return ak.to_arrow_table(
                self._materialise(self.positions), extensionarray=False
            )
        raise ValueError("pass a window selector")

    def __getitem__(self, item):
        return self.window(item)

    @property
    def iloc(self):
        return _LocIndexer(self, "position")

    @property
    def loc(self):
        return _LocIndexer(self, "ticket")

    def __call__(self, *args, **kwargs):
        return self.window(*args, **kwargs)


JoinPlan = NestedJoinPlan


def make_plan(
    left,
    right,
    key: str,
    colname: str = "match",
    rkey: str | None = None,
    **kwargs,
) -> NestedJoinPlan:
    """Build a reusable :class:`NestedJoinPlan` (alias for its constructor)."""
    return NestedJoinPlan(left, right, key, colname=colname, rkey=rkey, **kwargs)


def join_windows(
    left, right, key: str, colname: str = "match", rkey: str | None = None, **kwargs
) -> NestedJoinPlan:
    """Build a reusable nested-left-join plan with on-demand windows."""
    return NestedJoinPlan(left, right, key, colname=colname, rkey=rkey, **kwargs)


join_plan = join_windows


def _first_not_none(*values):
    for value in values:
        if value is not None:
            return value
    return None


def _is_missing_label(value) -> bool:
    if value is None:
        return True
    try:
        return bool(np.isnan(value))
    except (TypeError, ValueError):
        return False
