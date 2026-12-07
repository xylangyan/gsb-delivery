"""Explicit path-aware sampling-date difference summaries.

The sampling summary workflow deals with nested recording tables whose name
space deliberately contains two colliding-looking locations:

* a root-level literal field whose name is the dotted string ``"sample.day"``;
* a real nested field ``sample`` (a list of slips) containing ``day``.

The legacy ``where="sample.day"`` string lookup addresses the *literal* root
key (a plain field name).  Passing ``path=True`` (or any of the documented
path aliases) switches string ``where`` values to dotted paths, so
``where="sample.day"`` then addresses the nested ``("sample", "day")`` slot.
A tuple such as ``("sample.day",)`` always addresses the literal field named
``"sample.day"`` because tuple elements are literal field names (dots are never
split inside a tuple).

In addition to the path rules, this module provides:

* explicit bag/cell registration pairing (``pairing=``) which routes the
  second table by signed registration numbers instead of pandas labels or
  list positions;
* atomic multi-route quality-control write-back (``qc_day_diffs`` /
  ``write_day_diffs``) with same-slot deduplication and conflict reports.

The public ``days_between`` entry accepts Akimbo accessors, ``ak.Array``,
Arrow arrays/tables, pandas Series/DataFrames and plain nested sequences.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

import awkward as ak
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from akimbo.apply_tree import run_with_transform

# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------

#: Keyword names that explicitly opt into dotted-path interpretation of a
#: string ``where``.  ``path`` is the canonical spelling; the aliases keep
#: call sites written against the various natural vocabularies working.
PATH_FLAG_ALIASES = (
    "path",
    "paths",
    "use_path",
    "enable_path",
    "path_mode",
    "path_where",
    "where_path",
    "path_read",
    "dotted",
    "dotted_paths",
    "dot_paths",
    "dot_path",
    "dotpath",
    "dot_notation",
    "split_dots",
    "split_dot",
    "resolve_dots",
    "resolve_paths",
    "nested",
    "nested_path",
    "deep_path",
)

_TRUE_TOKENS = {"1", "true", "yes", "on", "dots", "dot", "path", "nested"}
_FALSE_TOKENS = {"0", "false", "no", "off", "literal", "field"}

#: Pairing-table column aliases, left/main side.
LEFT_BAG_KEYS = (
    "left_bag",
    "lbag",
    "main_bag",
    "left_bag_id",
    "lb",
    "bag",
    "bag_id",
    "bag_no",
    "bag_reg",
    "bag_code",
    "bag_number",
    "bag_register_no",
    "bagid",
    "bagno",
    "left_bag_no",
    "left_bag_reg",
    "main_bag_id",
    "左袋",
    "袋号",
    "左袋号",
    "采样袋",
)
LEFT_CELL_KEYS = (
    "left_cell",
    "lcell",
    "main_cell",
    "left_cell_id",
    "lc",
    "cell",
    "cell_id",
    "cell_no",
    "cell_reg",
    "cell_code",
    "cell_number",
    "cell_register_no",
    "cellid",
    "cellno",
    "left_cell_no",
    "left_cell_reg",
    "main_cell_id",
    "cell_name",
    "cell_key",
    "左格",
    "格号",
    "左格号",
    "采样格",
)
RIGHT_BAG_KEYS = (
    "right_bag",
    "rbag",
    "other_bag",
    "right_bag_id",
    "rb",
    "r_bag_id",
    "right_bag_no",
    "right_bag_reg",
    "rightbag",
    "rightbagid",
    "other_bag_id",
    "rbag_id",
    "右袋",
    "右袋号",
    "配对袋",
    "另一表袋",
)
RIGHT_CELL_KEYS = (
    "right_cell",
    "rcell",
    "other_cell",
    "right_cell_id",
    "rc",
    "r_cell_id",
    "right_cell_no",
    "right_cell_reg",
    "rightcell",
    "rightcellid",
    "other_cell_id",
    "rcell_id",
    "右格",
    "右格号",
    "配对格",
    "另一表格",
)

BAG_FIELD_ALIASES = (
    "bag_id",
    "bag_no",
    "bag_reg",
    "bag_reg_no",
    "bag_code",
    "bag_number",
    "bag_serial",
    "bag_sn",
    "bag_register_no",
    "bag_registration_no",
    "bag_registration",
    "bag_label",
    "bagid",
    "bagno",
    "bag",
    "registration_no",
    "reg_no",
    "register_no",
    "reg_number",
    "sample_bag_id",
    "袋号",
    "袋登记号",
    "采样袋号",
    "采样袋登记号",
)
CELL_FIELD_ALIASES = (
    "cell_id",
    "cell_no",
    "cell_reg",
    "cell_reg_no",
    "cell_code",
    "cell_number",
    "cell_serial",
    "cell_sn",
    "cell_register_no",
    "cell_registration_no",
    "cell_name",
    "cell_key",
    "cellid",
    "cellno",
    "registration_no",
    "reg_no",
    "register_no",
    "reg_number",
    "reg",
    "id",
    "name",
    "sample_cell_id",
    "格号",
    "格登记号",
    "采样格号",
    "采样格登记号",
    "编号",
)


def _coerce_flag(value: Any) -> bool:
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE_TOKENS:
            return True
        if token in _FALSE_TOKENS:
            return False
        return bool(token)
    return bool(value)


def _pop_path_mode(kwargs: dict) -> bool:
    """Remove every path-enable spelling from ``kwargs`` and return enabled."""
    enabled = False
    for name in PATH_FLAG_ALIASES:
        if name in kwargs:
            enabled = _coerce_flag(kwargs.pop(name)) or enabled
    return enabled


def resolve_path(where: Any, path_mode: bool = False) -> tuple[str, ...]:
    """Resolve a ``where`` specification to a tuple of literal field names.

    Parameters
    ----------
    where:
        A string or a sequence of field names.
    path_mode:
        When true, a dotted string is split into a nested path
        (``"sample.day" -> ("sample", "day")``).  When false (the legacy
        behaviour of the string ``where`` entry point), the whole string is
        one literal field name (``"sample.day" -> ("sample.day",)``).

    Tuple/list inputs are always taken as literal field-name sequences:
    ``("sample.day",)`` is the single literal key ``"sample.day"`` and
    ``("sample", "day")`` is the nested path.
    """
    if where is None:
        return ()
    if isinstance(where, str):
        if path_mode:
            return tuple(where.split("."))
        return (where,)
    return tuple(str(part) for part in where)


def _path_text(path: Sequence[str]) -> str:
    return ".".join(path)


# ---------------------------------------------------------------------------
# Errors and reports
# ---------------------------------------------------------------------------


class SamplingError(ValueError):
    """Base class for sampling summary failures."""


class PairingError(SamplingError):
    """An explicit bag/cell pairing cannot be resolved unambiguously.

    The whole operation is atomic: when this is raised no target column has
    been written.  ``unpaired`` lists the original slips that could not be
    paired together with the reason and candidate registrations.
    """

    def __init__(self, message: str, unpaired: Sequence[dict] | None = None):
        super().__init__(message)
        self.unpaired = list(unpaired or [])


class QcConflictError(SamplingError):
    """Multiple QC routes write different integers to the same real slot."""

    def __init__(self, message: str, conflicts: Sequence["QcConflict"] | None = None):
        super().__init__(message)
        self.conflicts = list(conflicts or [])


@dataclass
class QcConflict:
    slot: tuple[str, ...]
    targets: list[tuple[str, ...]]
    entries: list[dict] = field(default_factory=list)
    original_slip: Any = None

    def to_dict(self) -> dict:
        return {
            "slot": list(self.slot),
            "targets": [list(t) for t in self.targets],
            "entries": self.entries,
            "original_slip": self.original_slip,
        }


@dataclass
class RouteWrite:
    name: str | None
    target: tuple[str, ...]
    values: Any
    values_list: list
    spec: dict


@dataclass
class QcReport:
    ok: bool
    array: ak.Array | None = None
    writes: list[RouteWrite] = field(default_factory=list)
    merged_groups: list[list[str | None]] = field(default_factory=list)
    conflicts: list[QcConflict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    template: Any = None

    def to_list(self) -> list:
        return ak.to_list(self.array) if self.array is not None else None

    def to_output(self) -> Any:
        if self.array is None:
            return None
        return _output_like(self.array, self.template)


# ---------------------------------------------------------------------------
# Input normalization / output conversion
# ---------------------------------------------------------------------------


def to_ak(data: Any) -> ak.Array:
    """Convert Akimbo accessors, pandas, Arrow and nested Python data to ak."""
    if data is None:
        return None
    if isinstance(data, ak.Array):
        return data
    if isinstance(data, ak.Record):
        return ak.Array([data])
    if isinstance(data, pa.Array):
        return ak.from_arrow(data)
    if isinstance(data, pa.Table):
        return ak.from_arrow(data)
    if isinstance(data, np.ndarray):
        return ak.Array(data)
    if hasattr(data, "_akimbo_full_entry"):  # pragma: no cover - function guard
        return data
    if hasattr(data, "array") and hasattr(data, "_obj"):
        # EagerAccessor
        return data.array
    try:
        import pandas as pd
    except ImportError:  # pragma: no cover
        pd = None
    if pd is not None:
        if isinstance(data, pd.Series):
            from akimbo.pandas import PandasAwkwardAccessor

            return PandasAwkwardAccessor(data).array
        if isinstance(data, pd.DataFrame):
            return ak.from_arrow(pa.table(data))
    if hasattr(data, "ak"):
        try:
            return data.ak.array
        except Exception:
            pass
    if isinstance(data, (list, tuple)):
        return ak.Array(data)
    return ak.Array(data)


def _output_like(out: ak.Array, template: Any) -> Any:
    """Return ``out`` in the same container kind as the primary input."""
    try:
        import pandas as pd
    except ImportError:  # pragma: no cover
        pd = None
    if pd is not None:
        if isinstance(template, pd.Series):
            from akimbo.pandas import PandasAwkwardAccessor

            return PandasAwkwardAccessor(template).to_output(out)
        if isinstance(template, pd.DataFrame):
            from akimbo.pandas import PandasAwkwardAccessor

            return PandasAwkwardAccessor(template).to_output(out).ak.unpack()
    if isinstance(template, pa.Table):
        return ak.to_arrow_table(out)
    if isinstance(template, pa.Array):
        return ak.to_arrow(out)
    return out


# ---------------------------------------------------------------------------
# Kernel / shape helpers
# ---------------------------------------------------------------------------


def _dt_match(layout: Any, **_: Any) -> bool:
    return layout.is_leaf and layout.dtype.kind == "M"


def _run_days_between(a: ak.Array, b: ak.Array, **kernel_kwargs: Any) -> ak.Array:
    """Elementwise ``pc.days_between`` through nested/ragged trees.

    Nulls propagate (Arrow semantics) and empty lists stay empty; no fill to
    zero is ever applied.  The native convention is
    ``days_between(start, end) == end - start`` in days.
    """
    a, b = ak.broadcast_arrays(a, b)
    out = run_with_transform(
        a,
        pc.days_between,
        match=_dt_match,
        inmode="arrow",
        others=[b],
        **kernel_kwargs,
    )
    if not isinstance(out, ak.Array):
        out = ak.Array(out)
    return out


def _list_depth(layout: Any) -> int:
    depth = 0
    cur = layout
    while cur is not None:
        if isinstance(
            cur,
            (
                ak.contents.IndexedOptionArray,
                ak.contents.IndexedArray,
                ak.contents.UnmaskedArray,
            ),
        ):
            cur = cur.content
            continue
        if isinstance(
            cur,
            (ak.contents.ListOffsetArray, ak.contents.ListArray),
        ):
            depth += 1
            cur = cur.content
            continue
        break
    return depth


def _match_target_shape(out: ak.Array, target: ak.Array) -> ak.Array:
    """Reshape a diff result so it can be written at ``target``'s slot."""
    target_depth = _list_depth(target.layout)
    while _list_depth(out.layout) > target_depth:
        out = ak.firsts(out)
    if _list_depth(out.layout) < target_depth:
        out = ak.broadcast_arrays(out, target)[0]
    return out


def _select(arr: ak.Array, path: tuple[str, ...]) -> ak.Array:
    return arr[path] if path else arr


def _canonical_array(data: ak.Array) -> ak.Array:
    """Return a canonical-layout copy of a small sampling array.

    DataFrames/Series read through Arrow carry ``UnmaskedArray`` wrappers
    around lists and records.  Awkward's recursive ``with_field`` path
    assignment can mis-align a *nullable* nested replacement through those
    wrappers (collapsing a whole sibling record to null).  Sampling tables
    are small by design, so a Python-value round trip yields the canonical
    list/record layout while keeping every column, list boundary and value.
    """
    canonical = ak.Array(ak.to_list(data))
    if getattr(data, "attrs", None):
        canonical.attrs.update(dict(data.attrs))
    return canonical


def _write_at_path(main: ak.Array, what: ak.Array, path: tuple[str, ...]) -> ak.Array:
    """Write ``what`` at the structural field ``path`` in ``main``.

    Both sides are canonicalized first so that null propagation at nested
    slots survives the replacement and unrelated records stay intact.
    """
    if not path:
        return what if isinstance(what, ak.Array) else ak.Array(what)
    base = _canonical_array(main)
    payload = what if isinstance(what, ak.Array) else ak.Array(what)
    try:
        payload = _canonical_array(payload)
    except Exception:
        pass
    result = ak.with_field(base, payload, where=path)
    if getattr(main, "attrs", None):
        result.attrs.update(dict(main.attrs))
    return result


# ---------------------------------------------------------------------------
# Pairing table normalization and keyed routing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Correspondence:
    left_bag: Any
    left_cell: Any
    right_bag: Any
    right_cell: Any
    raw: dict = field(default_factory=dict, compare=False)


def _alias_lookup(row: dict, aliases: Sequence[str]) -> Any:
    lowered = {str(k).strip().lower(): k for k in row.keys()}
    for alias in aliases:
        key = lowered.get(alias.lower())
        if key is not None:
            value = row[key]
            if value is not None:
                return value
    return None


def _normalize_pairing(pairing: Any) -> list[Correspondence]:
    """Normalize a pairing table into explicit bag/cell correspondences.

    Accepted forms:

    * sequence of mappings with recognizable column names (a pandas
      DataFrame, Arrow table, ak.Array of records or list of dicts);
    * sequence of ``(left_bag, left_cell, right_bag, right_cell)`` tuples;
    * mapping ``{(left_bag, left_cell): (right_bag, right_cell)}`` or
      ``{left_bag: {left_cell: (right_bag, right_cell)}}``.
    """
    if pairing is None:
        return []

    pandas_df = _pandas_dataframe_type()
    if pandas_df is not None and isinstance(pairing, pandas_df):
        records = pairing.to_dict("records")
    elif isinstance(pairing, pa.Table):
        records = pairing.to_pylist()
    elif isinstance(pairing, ak.Array):
        records = ak.to_list(pairing)
    elif isinstance(pairing, dict):
        return _normalize_pairing_dict(pairing)
    elif isinstance(pairing, (list, tuple)):
        records = list(pairing)
    else:
        # e.g. a pandas DataFrame-like without pandas imported above
        if hasattr(pairing, "to_dict"):
            records = pairing.to_dict("records")
        elif hasattr(pairing, "to_pylist"):
            records = pairing.to_pylist()
        else:
            raise PairingError(
                "pairing must be a table/sequence of pair records or a mapping, "
                f"got {type(pairing).__name__}"
            )

    result: list[Correspondence] = []
    for record in records:
        if isinstance(record, dict):
            lb = _alias_lookup(record, LEFT_BAG_KEYS)
            lc = _alias_lookup(record, LEFT_CELL_KEYS)
            rb = _alias_lookup(record, RIGHT_BAG_KEYS)
            rc = _alias_lookup(record, RIGHT_CELL_KEYS)
            # Allow a compact 4-key dict using positional-ish short names.
            if lb is None and "lb" in record:
                lb = record["lb"]
            if lc is None and "lc" in record:
                lc = record["lc"]
            if rb is None and "rb" in record:
                rb = record["rb"]
            if rc is None and "rc" in record:
                rc = record["rc"]
            result.append(Correspondence(lb, lc, rb, rc, raw=dict(record)))
        elif isinstance(record, (list, tuple)):
            if len(record) == 4:
                lb, lc, rb, rc = record
            elif (
                len(record) == 2
                and isinstance(record[1], (list, tuple))
                and len(record[1]) == 2
            ):
                lb, lc = record[0]
                rb, rc = record[1]
            else:
                raise PairingError(
                    "pairing rows must be (left_bag, left_cell, right_bag, "
                    f"right_cell); got {record!r}"
                )
            result.append(Correspondence(lb, lc, rb, rc))
        else:
            raise PairingError(f"unsupported pairing row: {record!r}")
    return result


def _pandas_dataframe_type():
    try:
        import pandas as pd

        return pd.DataFrame
    except ImportError:  # pragma: no cover
        return None


def _normalize_pairing_dict(pairing: dict) -> list[Correspondence]:
    result: list[Correspondence] = []
    for key, value in pairing.items():
        if isinstance(key, tuple) and len(key) == 2:
            lb, lc = key
            if isinstance(value, dict):
                rb = _alias_lookup(value, RIGHT_BAG_KEYS)
                rc = _alias_lookup(value, RIGHT_CELL_KEYS)
            elif isinstance(value, (list, tuple)) and len(value) == 2:
                rb, rc = value
            else:
                rb, rc = None, value
            result.append(
                Correspondence(lb, lc, rb, rc, raw={"key": key, "value": value})
            )
        elif not isinstance(key, tuple):
            lb = key
            if isinstance(value, dict):
                for lc, target in value.items():
                    if isinstance(target, dict):
                        rb = _alias_lookup(target, RIGHT_BAG_KEYS)
                        rc = _alias_lookup(target, RIGHT_CELL_KEYS)
                    elif isinstance(target, (list, tuple)) and len(target) == 2:
                        rb, rc = target
                    else:
                        rb, rc = lb, target
                    result.append(Correspondence(lb, lc, rb, rc))
            else:
                raise PairingError(
                    "mapping pairing with scalar bag key must map cell keys to "
                    f"(right_bag, right_cell); got {value!r}"
                )
        else:
            raise PairingError(f"unsupported pairing mapping key: {key!r}")
    return result


def _field_value(record: Any, field: Any) -> Any:
    if field is None:
        return None
    if isinstance(field, (list, tuple)):
        cur = record
        for part in field:
            if isinstance(cur, dict):
                cur = cur.get(part)
            else:
                cur = cur[part]
        return cur
    if isinstance(record, dict):
        if field in record:
            return record[field]
        lowered = {str(k).strip().lower(): k for k in record}
        actual = lowered.get(str(field).strip().lower())
        return record[actual] if actual is not None else None
    return record[field]


def _auto_field(
    fields: Sequence[str], aliases: Sequence[str], contains: Sequence[str]
) -> str | None:
    lowered = {str(f).strip().lower(): f for f in fields}
    for alias in aliases:
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    for needle in contains:
        for low, original in lowered.items():
            if needle in low:
                return original
    return None


def _paired_diff(
    main: ak.Array,
    other: ak.Array,
    date_path: tuple[str, ...],
    pairing: Any,
    bag_field: str | tuple | None,
    cell_field: str | tuple | None,
    right_date_path: tuple[str, ...] | None = None,
    right_bag_field: str | tuple | None = None,
    right_cell_field: str | tuple | None = None,
    **kernel_kwargs: Any,
) -> ak.Array:
    """Route right-hand dates by signed bag/cell IDs and compute diffs.

    The returned array has exactly ``main[date_path]``'s nested structure, so
    it can be written back at the main table's original bag/cell slots.
    """
    correspondences = _normalize_pairing(pairing)
    if not correspondences:
        raise PairingError("a pairing table is required for keyed routing")

    r_date_path = right_date_path or date_path
    cell_path = date_path[:-1]
    if not cell_path:
        raise SamplingError(
            "paired routing needs a nested date path such as "
            "('sample', 'day') so that bag/cell containers can be located"
        )
    if len(cell_path) != 1:
        raise SamplingError(
            "explicit bag/cell pairing currently supports a single cell-list "
            f"segment; got path {list(date_path)!r}"
        )
    cells_key = cell_path[0]

    main_rows = ak.to_list(main)
    other_rows = ak.to_list(other)
    main_dates = ak.to_list(main[date_path])
    other_dates = ak.to_list(other[r_date_path])

    main_fields = list(main.fields) if hasattr(main, "fields") else []
    sample_records = main[cell_path]
    cell_fields = ak.fields(sample_records) if hasattr(sample_records, "fields") else []
    if not cell_fields:
        for row in main_rows:
            cells = row.get(cells_key) if isinstance(row, dict) else None
            if cells:
                cell_fields = list(cells[0].keys())
                break

    bf = bag_field or _auto_field(
        main_fields, BAG_FIELD_ALIASES, ("bag", "袋", "registration")
    )
    cf = cell_field or _auto_field(
        cell_fields, CELL_FIELD_ALIASES, ("cell", "格", "reg", "id", "name")
    )
    rbf = right_bag_field or bf
    rcf = right_cell_field or cf
    if bf is None or cf is None:
        raise SamplingError(
            "could not detect bag/cell registration fields; pass bag_field and "
            f"cell_field explicitly (main fields={main_fields}, cell fields={cell_fields})"
        )

    # Index the right table by (signed bag registration, cell registration).
    right_index: dict[tuple[Any, Any], list[tuple[int, int]]] = {}
    right_bags: list[Any] = []
    for oi, row in enumerate(other_rows):
        rb = _field_value(row, rbf)
        right_bags.append(rb)
        cells = row.get(cells_key, []) if isinstance(row, dict) else []
        for oj, cell in enumerate(cells or []):
            rc = _field_value(cell, rcf)
            right_index.setdefault((rb, rc), []).append((oi, oj))

    main_index: dict[tuple[Any, Any], list[tuple[int, int]]] = {}
    main_bags: list[Any] = []
    main_cell_ids: list[list[Any]] = []
    for i, row in enumerate(main_rows):
        mb = _field_value(row, bf)
        main_bags.append(mb)
        cells = row.get(cells_key, []) if isinstance(row, dict) else []
        ids = [_field_value(cell, cf) for cell in (cells or [])]
        main_cell_ids.append(ids)
        for j, mc in enumerate(ids):
            main_index.setdefault((mb, mc), []).append((i, j))

    pair_map: dict[tuple[int, int], tuple[int, int]] = {}
    problems: list[dict] = []

    for corr in correspondences:
        main_slots = main_index.get((corr.left_bag, corr.left_cell), [])
        slip = {
            "left_bag": corr.left_bag,
            "left_cell": corr.left_cell,
            "right_bag": corr.right_bag,
            "right_cell": corr.right_cell,
        }
        if not main_slots:
            problems.append(
                {
                    **slip,
                    "reason": "main original slip not found by signed bag/cell registration",
                    "table": "main",
                    "candidate_bags": main_bags,
                }
            )
            continue
        if len(main_slots) > 1:
            problems.append(
                {
                    **slip,
                    "reason": "pairing does not distinguish the main table's real slips",
                    "table": "main",
                    "slots": main_slots,
                }
            )
            continue

        if corr.right_bag is None:
            # The pairing only names a cell; it must be unique across bags.
            right_slots = [
                slot
                for (rb, rc), slots in right_index.items()
                if rc == corr.right_cell
                for slot in slots
            ]
            candidate_bags = sorted({right_bags[oi] for oi, _ in right_slots})
        else:
            right_slots = right_index.get((corr.right_bag, corr.right_cell), [])
            candidate_bags = [corr.right_bag]

        if not right_slots:
            problems.append(
                {
                    **slip,
                    "reason": "paired right original slip not found by signed bag/cell registration",
                    "table": "other",
                    "candidate_bags": right_bags,
                }
            )
            continue
        if len(right_slots) > 1:
            problems.append(
                {
                    **slip,
                    "reason": "pairing does not distinguish the right table's two real bags/cells",
                    "table": "other",
                    "candidate_right_bags": candidate_bags,
                    "right_slots": right_slots,
                }
            )
            continue

        pair_map[main_slots[0]] = right_slots[0]

    # Every main date-bearing cell must be covered by the explicit pairing.
    for i, ids in enumerate(main_cell_ids):
        for j, mc in enumerate(ids):
            if (i, j) not in pair_map:
                problems.append(
                    {
                        "left_bag": main_bags[i],
                        "left_cell": mc,
                        "reason": "main original slip has no pairing entry",
                        "table": "main",
                        "row_index": i,
                        "cell_index": j,
                    }
                )

    if problems:
        raise PairingError(
            f"{len(problems)} sampling slip(s) could not be paired unambiguously; "
            "no target column was modified",
            unpaired=problems,
        )

    # Rebuild the right date values in the main table's exact slot order.
    routed_py: list[list[Any]] = []
    for i, row_dates in enumerate(main_dates):
        routed_row: list[Any] = []
        for j in range(len(row_dates)):
            oi, oj = pair_map[(i, j)]
            right_row_dates = other_dates[oi]
            routed_row.append(
                right_row_dates[oj] if oj < len(right_row_dates) else None
            )
        routed_py.append(routed_row)

    arrow_type = ak.to_arrow(other[r_date_path], extensionarray=False).type
    routed = ak.from_arrow(pa.array(routed_py, type=arrow_type))
    return _run_days_between(main[date_path], routed, **kernel_kwargs)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def days_between(
    left: Any,
    right: Any = None,
    *,
    where: Any = None,
    path: bool = False,
    target: Any = None,
    left_where: Any = None,
    right_where: Any = None,
    pairing: Any = None,
    bag_field: Any = None,
    cell_field: Any = None,
    right_bag_field: Any = None,
    right_cell_field: Any = None,
    routes: Sequence[dict] | None = None,
    writes: Sequence[dict] | None = None,
    orders: Sequence[dict] | None = None,
    strict: bool = True,
    report: bool = False,
    **kernel_kwargs: Any,
) -> Any:
    """Day difference between two selected sampling-date positions.

    Parameters
    ----------
    left, right:
        The main table and the other sampling table.  Any Akimbo data
        (pandas Series/DataFrame with the ``.ak`` accessor), ``ak.Array``,
        Arrow array/table or nested Python sequence is accepted.
    where:
        Location of the date field in both tables (and the default write-back
        target in ``left``).  With ``path=False`` (default) a string is one
        literal field name (``"sample.day"`` -> the root literal key).  With
        ``path=True`` the string is a dotted nested path
        (``"sample.day"`` -> ``("sample", "day")``).  A tuple is always a
        literal field path, so ``("sample.day",)`` selects the root literal
        key while ``("sample", "day")`` selects the nested field.
    path:
        Explicit opt-in for dotted-string path semantics.  Any of the aliases
        in :data:`PATH_FLAG_ALIASES` (e.g. ``dotted=True``) is accepted too.
    target:
        Optional explicit write-back location in ``left``; defaults to
        ``where`` resolved with the same path rule.
    left_where, right_where:
        Per-side selection when the two tables use different paths (for
        example two fields of one short QC document).
    pairing:
        Explicit bag/cell registration pairing table.  When given, the right
        dates are routed by signed registration numbers rather than by label
        or list position.  Ambiguous/missing pairings raise
        :class:`PairingError` and nothing is written.
    routes/writes/orders:
        A sequence of QC write orders; when supplied the call delegates to
        :func:`qc_day_diffs`.
    strict:
        For route delegation, raise on conflicts instead of returning a
        failed :class:`QcReport`.
    report:
        For route delegation, always return the :class:`QcReport`.

    Returns
    -------
    The updated main container (same kind as ``left``) with the day
    differences written at the selected original position.  Nulls propagate
    and empty lists stay empty.
    """
    route_specs = (
        routes if routes is not None else writes if writes is not None else orders
    )
    if route_specs is not None:
        qc_report = qc_day_diffs(
            left,
            route_specs,
            other=right,
            path=path,
            pairing=pairing,
            bag_field=bag_field,
            cell_field=cell_field,
            right_bag_field=right_bag_field,
            right_cell_field=right_cell_field,
            strict=strict,
            **kernel_kwargs,
        )
        if report:
            return qc_report
        if qc_report.ok:
            return _output_like(qc_report.array, left)
        if strict:
            raise QcConflictError(
                "QC day-difference writes conflict", conflicts=qc_report.conflicts
            )
        return qc_report

    path_mode = _coerce_flag(path) or _pop_path_mode(kernel_kwargs)
    if right is None:
        raise TypeError(
            "days_between requires two date-bearing inputs (main table and "
            "the other sampling table)"
        )

    main = to_ak(left)
    other = to_ak(right)
    if main is None or other is None:
        raise TypeError("days_between requires two non-None inputs")

    main_path = resolve_path(left_where if left_where is not None else where, path_mode)
    other_path = resolve_path(
        right_where if right_where is not None else where, path_mode
    )
    target_path = resolve_path(target if target is not None else where, path_mode)

    if pairing is not None:
        diff = _paired_diff(
            main,
            other,
            main_path,
            pairing,
            bag_field,
            cell_field,
            right_date_path=other_path or main_path,
            right_bag_field=right_bag_field,
            right_cell_field=right_cell_field,
            **kernel_kwargs,
        )
    else:
        main_sel = _select(main, main_path)
        other_sel = _select(other, other_path)
        target_sel = _select(main, target_path)
        diff = _run_days_between(main_sel, other_sel, **kernel_kwargs)
        diff = _match_target_shape(diff, target_sel)

    result = _write_at_path(main, diff, target_path) if target_path else diff
    return _output_like(result, left)


# Mark this function as a self-contained entry so the generic accessor
# wrapper forwards `where`/`path`/`pairing` without doing its own selection.
days_between._akimbo_full_entry = True  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Multi-route quality-control write-back
# ---------------------------------------------------------------------------


_ROUTE_TARGET_KEYS = ("target", "where", "to", "write_to", "dest", "destination")
_ROUTE_LEFT_KEYS = ("left", "start", "a", "lhs", "left_path", "left_where", "source_a")
_ROUTE_RIGHT_KEYS = (
    "right",
    "end",
    "b",
    "rhs",
    "right_path",
    "right_where",
    "source_b",
)
_ROUTE_NAME_KEYS = ("name", "label", "draft", "draft_name", "id", "title", "稿件")


def _route_get(spec: dict, keys: Sequence[str], default: Any = None) -> Any:
    lowered = {str(k).strip().lower(): k for k in spec.keys()}
    for key in keys:
        actual = lowered.get(key.lower())
        if actual is not None:
            return spec[actual]
    return default


def _coerce_route(spec: Any, global_path: bool) -> dict:
    if isinstance(spec, DayWrite):
        return {
            "name": spec.name,
            "target": spec.target,
            "left": spec.left,
            "right": spec.right,
            "other": spec.other,
            "path": spec.path if spec.path is not None else global_path,
            "pairing": spec.pairing,
            "bag_field": spec.bag_field,
            "cell_field": spec.cell_field,
            "right_bag_field": spec.right_bag_field,
            "right_cell_field": spec.right_cell_field,
            "reverse": spec.reverse,
        }
    if not isinstance(spec, dict):
        raise TypeError(f"each QC route must be a dict or DayWrite, got {type(spec)!r}")
    target = _route_get(spec, _ROUTE_TARGET_KEYS)
    where = spec.get("where")
    if target is None:
        target = where
    return {
        "name": _route_get(spec, _ROUTE_NAME_KEYS),
        "target": target,
        "left": _route_get(spec, _ROUTE_LEFT_KEYS),
        "right": _route_get(spec, _ROUTE_RIGHT_KEYS),
        "other": spec.get("other"),
        "path": _coerce_flag(spec["path"]) if "path" in spec else global_path,
        "pairing": spec.get("pairing"),
        "bag_field": spec.get("bag_field"),
        "cell_field": spec.get("cell_field"),
        "right_bag_field": spec.get("right_bag_field"),
        "right_cell_field": spec.get("right_cell_field"),
        "reverse": _coerce_flag(spec["reverse"]) if "reverse" in spec else False,
        "raw": dict(spec),
    }


@dataclass
class DayWrite:
    """One QC write order: compute a day difference and write it to a slot."""

    target: Any = None
    left: Any = None
    right: Any = None
    where: Any = None
    other: Any = None
    path: bool | None = None
    pairing: Any = None
    bag_field: Any = None
    cell_field: Any = None
    right_bag_field: Any = None
    right_cell_field: Any = None
    reverse: bool = False
    name: str | None = None


def _evaluate_route(
    main: ak.Array,
    route: dict,
    global_other: Any,
    global_pairing: Any,
    kernel_kwargs: dict,
) -> RouteWrite:
    path_mode = bool(route["path"])
    target_raw = route["target"]
    target_path = resolve_path(target_raw, path_mode)
    if not target_path:
        raise SamplingError("each QC route needs a target/where path")

    pairing = route["pairing"] if route["pairing"] is not None else global_pairing
    other_template = route["other"] if route["other"] is not None else global_other

    if pairing is not None:
        if other_template is None:
            raise PairingError("paired QC route requires the other sampling table")
        other = to_ak(other_template)
        date_raw = route["left"] if route["left"] is not None else target_raw
        date_path = resolve_path(date_raw, path_mode)
        diff = _paired_diff(
            main,
            other,
            date_path,
            pairing,
            route["bag_field"],
            route["cell_field"],
            right_date_path=resolve_path(route["right"], path_mode)
            if route["right"] is not None
            else None,
            right_bag_field=route["right_bag_field"],
            right_cell_field=route["right_cell_field"],
            **kernel_kwargs,
        )
    else:
        other = to_ak(other_template) if other_template is not None else main
        left_raw = route["left"] if route["left"] is not None else target_raw
        right_raw = route["right"] if route["right"] is not None else target_raw
        left_path = resolve_path(left_raw, path_mode)
        right_path = resolve_path(right_raw, path_mode)
        left_sel = _select(main, left_path)
        right_sel = _select(other, right_path)
        target_sel = _select(main, target_path)
        if route["reverse"]:
            diff = _run_days_between(right_sel, left_sel, **kernel_kwargs)
        else:
            diff = _run_days_between(left_sel, right_sel, **kernel_kwargs)
        diff = _match_target_shape(diff, target_sel)

    values_list = ak.to_list(diff)
    return RouteWrite(
        name=route["name"],
        target=target_path,
        values=diff,
        values_list=values_list,
        spec=route.get("raw", route),
    )


def qc_day_diffs(
    main: Any,
    routes: Sequence[dict | DayWrite],
    other: Any = None,
    *,
    path: bool = False,
    pairing: Any = None,
    bag_field: Any = None,
    cell_field: Any = None,
    right_bag_field: Any = None,
    right_cell_field: Any = None,
    strict: bool = True,
    **kernel_kwargs: Any,
) -> QcReport:
    """Evaluate several QC write orders from the original document and apply
    all of them together.

    Routes resolving to the same real structural slot with equal integers are
    deduplicated (one write).  Routes resolving to the same slot with different
    integers produce a :class:`QcConflict` carrying the original slip and the
    two target paths; in strict mode (default) :class:`QcConflictError` is
    raised before any write.  Routes that merely share a display text such as
    ``"sample.day"`` but resolve to different real slots (nested vs literal)
    remain independent writes.
    """
    path_mode = _coerce_flag(path) or _pop_path_mode(kernel_kwargs)
    original = to_ak(main)
    if not isinstance(routes, (list, tuple)):
        routes = list(routes)
    coerced = [_coerce_route(route, path_mode) for route in routes]
    for route in coerced:
        if route["bag_field"] is None:
            route["bag_field"] = bag_field
        if route["cell_field"] is None:
            route["cell_field"] = cell_field
        if route["right_bag_field"] is None:
            route["right_bag_field"] = right_bag_field
        if route["right_cell_field"] is None:
            route["right_cell_field"] = right_cell_field

    evaluations: list[RouteWrite] = []
    errors: list[str] = []
    for route in coerced:
        try:
            evaluations.append(
                _evaluate_route(original, route, other, pairing, kernel_kwargs)
            )
        except SamplingError as exc:
            if strict:
                raise
            errors.append(str(exc))

    if errors and not strict:
        return QcReport(ok=False, errors=errors, template=main)

    groups: dict[tuple[str, ...], list[RouteWrite]] = {}
    for ev in evaluations:
        groups.setdefault(ev.target, []).append(ev)

    conflicts: list[QcConflict] = []
    distinct_writes: list[RouteWrite] = []
    merged_groups: list[list[str | None]] = []
    original_slip = ak.to_list(original)

    for slot, evs in groups.items():
        signatures = [ev.values_list for ev in evs]
        first = signatures[0]
        if all(sig == first for sig in signatures[1:]):
            distinct_writes.append(evs[0])
            if len(evs) > 1:
                merged_groups.append([ev.name for ev in evs])
        else:
            targets = [ev.target for ev in evs]
            entries = []
            for ev in evs:
                entries.append(
                    {
                        "name": ev.name,
                        "target": list(ev.target),
                        "values": ev.values_list,
                        "spec": _safe_spec(ev.spec),
                    }
                )
            conflicts.append(
                QcConflict(
                    slot=slot,
                    targets=targets,
                    entries=entries,
                    original_slip=original_slip,
                )
            )

    if conflicts:
        message = (
            f"{len(conflicts)} QC slot(s) received conflicting day differences; "
            "no write-back was applied"
        )
        report = QcReport(
            ok=False,
            conflicts=conflicts,
            writes=evaluations,
            merged_groups=merged_groups,
            template=main,
        )
        if strict:
            raise QcConflictError(message, conflicts=conflicts)
        return report

    result = original
    for write in distinct_writes:
        result = _write_at_path(result, write.values, write.target)

    return QcReport(
        ok=True,
        array=result,
        writes=distinct_writes,
        merged_groups=merged_groups,
        conflicts=[],
        template=main,
    )


def write_day_diffs(
    main: Any,
    routes: Sequence[dict | DayWrite],
    other: Any = None,
    **kwargs: Any,
) -> Any:
    """Strict QC write-back returning the updated main container."""
    report = qc_day_diffs(main, routes, other=other, strict=True, **kwargs)
    return _output_like(report.array, main)


# Descriptive aliases for the same workflow entry points.
pair_days_between = days_between
summarize_day_diffs = qc_day_diffs
summarize_sample_days = qc_day_diffs
qc_days_between = qc_day_diffs
apply_day_routes = qc_day_diffs


def _safe_spec(spec: Any) -> Any:
    try:
        return (
            repr(spec)
            if not isinstance(spec, (str, int, float, bool, type(None), list, dict))
            else spec
        )
    except Exception:
        return str(spec)
