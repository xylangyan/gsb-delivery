"""Transactional batch replacement for Bottleneck.

The single-array ``replace`` API is intentionally small: ``replace(a, old,
new)``.  A batch of corrections needs stricter semantics:

* every ticket is evaluated against the cells as they were when the batch
  started (snapshot matching);
* no base cell is written until the complete batch has been validated;
* two tickets that would write different values to the same original cell
  are a conflict, not a last-writer-wins race;
* a ticket is limited to its own view;
* overlapping raw byte fields with different dtypes/endianness are checked at
  the physical byte level before anything is written.

The public entry point is :func:`replace_batch`.  ``replace_many`` and the
other aliases at the bottom of this module are the same callable under names
used by callers.
"""

from __future__ import annotations

import math
import numbers
import sys
from collections.abc import Mapping

import numpy as np

__all__ = [
    "BatchReplaceConflict",
    "ReplaceConflict",
    "batch_replace",
    "bulk_replace",
    "replace_batch",
    "replace_bulk",
    "replace_byte_batch",
    "replace_bytes",
    "replace_many",
    "replace_tickets",
]

_TICKET_KEYS = {
    "id",
    "ticket",
    "ticket_id",
    "name",
    "label",
    "order",
    "workorder",
    "job",
    "view",
    "a",
    "array",
    "target",
    "slice",
    "sl",
    "old",
    "from",
    "source",
    "old_value",
    "from_value",
    "src",
    "source_value",
    "new",
    "to",
    "target_value",
    "new_value",
    "dst",
    "replacement",
    "start",
    "start_byte",
    "offset",
    "byte_offset",
    "begin",
    "stride",
    "step",
    "byte_stride",
    "itemsize",
    "width",
    "element_width",
    "field_width",
    "dtype",
    "descr",
    "element_dtype",
    "byteorder",
    "byte_order",
    "endian",
    "endianness",
    "count",
    "length",
    "n",
    "nelems",
    "elements",
}

_ID_KEYS = ("id", "ticket", "ticket_id", "name", "label", "order", "workorder", "job")
_VIEW_KEYS = ("view", "a", "array", "target")
_SLICE_KEYS = ("slice", "sl")
_OLD_KEYS = ("old", "from", "source", "old_value", "from_value", "src", "source_value")
_NEW_KEYS = (
    "new",
    "to",
    "target_value",
    "new_value",
    "dst",
    "replacement",
)
_START_KEYS = ("start", "start_byte", "offset", "byte_offset", "begin")
_STRIDE_KEYS = ("stride", "step", "byte_stride")
_ITEMSIZE_KEYS = (
    "itemsize",
    "width",
    "element_width",
    "field_width",
    "size",
)
_DTYPE_KEYS = ("dtype", "descr", "element_dtype")
_ORDER_KEYS = ("byteorder", "byte_order", "endian", "endianness")
_COUNT_KEYS = ("count", "length", "n", "nelems", "elements")
_RAW_KEYS = frozenset(_START_KEYS + _STRIDE_KEYS + _DTYPE_KEYS + _ITEMSIZE_KEYS)


class _NaN(Exception):
    pass


class BatchReplaceConflict(ValueError):
    """The batch was rejected before writing anything.

    ``conflicts`` is a list of records describing each rejected overlap.  For
    ordinary tickets a record has ``ticket_ids``, ``cell`` and ``values``.
    For raw byte tickets it has ``byte``, ``ticket_ids``, ``originals``,
    ``targets`` and ``values``.
    """

    def __init__(self, message, conflicts=None):
        super().__init__(message)
        self.conflicts = list(conflicts or [])


ReplaceConflict = BatchReplaceConflict


# ---------------------------------------------------------------------------
# Scalar parsing


def _as_int(value, name):
    """Return an exact Python int or raise.

    NumPy integer scalars are converted through ``int()`` so their exact value
    is used.  Finite floats are accepted only when they represent an integer;
    they are converted after the check.  ``NaN`` is signalled separately.
    """
    if isinstance(value, (bool, np.bool_)):
        return int(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, np.ndarray):
        if value.ndim == 0 and value.dtype.kind in "iu":
            return int(value)
        raise TypeError(f"`{name}` must be a number")
    if isinstance(value, numbers.Real):
        as_float = float(value)
        if math.isnan(as_float):
            raise _NaN
        if not math.isfinite(as_float) or as_float != int(as_float):
            raise ValueError(f"Cannot safely cast `{name}` to int")
        return int(as_float)
    raise TypeError(f"`{name}` must be a number")


def dtype_for_bounds(base_dtype, view_dtype):
    """The dtype whose range governs exactness for a ticket."""
    return view_dtype if view_dtype.kind in "iu" else base_dtype


def _parse_bounded(value, name, dtype, allow_nan=False):
    """Parse and bounds-check an exact integer for ``dtype``."""
    try:
        parsed = _as_int(value, name)
    except _NaN:
        if allow_nan:
            return None
        raise ValueError(f"Cannot safely cast `{name}` to int") from None
    info = np.iinfo(dtype)
    if parsed < int(info.min) or parsed > int(info.max):
        raise ValueError(
            f"Cannot safely cast `{name}` to int: {parsed} is outside the "
            f"representable range of {np.dtype(dtype)}"
        )
    return parsed


# ---------------------------------------------------------------------------
# Locating tickets


def _pick(mapping, keys, default=None):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _ticket_id(mapping, index):
    value = _pick(mapping, _ID_KEYS)
    if value is None:
        return f"ticket {index}"
    return str(value)


def _is_mapping_ticket(mapping):
    return any(key in mapping for key in _TICKET_KEYS)


def _normalize_tickets(tickets):
    """Return a list of ``(id, ticket)`` pairs.

    A list/tuple of ticket dicts, a mapping of id -> ticket and a single ticket
    are all accepted.
    """
    if tickets is None:
        return []
    if isinstance(tickets, Mapping):
        if _is_mapping_ticket(tickets):
            return [(_ticket_id(tickets, 0), tickets)]
        return [(str(key), value) for key, value in tickets.items()]
    if isinstance(tickets, (list, tuple)):
        # A single (view, old, new[, id]) ticket may be passed without the
        # enclosing list.  A real list of tickets has ticket-like items.
        if (
            len(tickets) >= 3
            and not isinstance(tickets[0], (Mapping, list, tuple))
            and not _is_mapping_ticket(tickets[0])
        ):
            return [(_tuple_ticket_id(tickets, 0), tickets)]
        result = []
        for index, ticket in enumerate(tickets):
            if isinstance(ticket, Mapping):
                result.append((_ticket_id(ticket, index), ticket))
            elif isinstance(ticket, (list, tuple)):
                result.append((_tuple_ticket_id(ticket, index), ticket))
            else:
                raise TypeError("each ticket must be a mapping or a sequence")
        return result
    raise TypeError("`tickets` must be a sequence or mapping of tickets")


def _tuple_ticket_id(ticket, index):
    # (view/slice, old, new, id) or (start, stride, dtype, old, new, id)
    if len(ticket) >= 4 and isinstance(ticket[3], str):
        return ticket[3]
    if len(ticket) >= 6 and isinstance(ticket[5], str):
        return ticket[5]
    if len(ticket) >= 7 and isinstance(ticket[6], str):
        return ticket[6]
    return f"ticket {index}"


def _ticket_from_sequence(ticket, default_id):
    length = len(ticket)
    if length < 3:
        raise TypeError("a ticket must provide a view/slice, old and new")
    first = ticket[0]
    if isinstance(first, (Mapping, list, tuple)):
        raise TypeError("nested tickets are not supported")

    # Raw byte ticket: (start, stride, dtype/itemsize[, byteorder], old, new)
    if isinstance(first, (int, np.integer)) and length >= 5:
        mapping = {
            "id": default_id,
            "start": first,
            "stride": ticket[1],
            "dtype": ticket[2],
            "old": ticket[3],
            "new": ticket[4],
        }
        if length >= 6 and not isinstance(ticket[5], str):
            mapping["count"] = ticket[5]
        if length >= 6 and isinstance(ticket[5], str):
            mapping["id"] = ticket[5]
        return mapping, True

    mapping = {"id": default_id, "old": ticket[1], "new": ticket[2]}
    if isinstance(first, slice):
        mapping["slice"] = first
    else:
        mapping["view"] = first
    if length >= 4 and isinstance(ticket[3], str):
        mapping["id"] = ticket[3]
    return mapping, False


def _prepare_ticket(ticket, default_id, index=0, raw_base=False):
    """Return ``(mapping, raw_flag)`` for a normalized ticket."""
    if isinstance(ticket, Mapping):
        mapping = dict(ticket)
        if _pick(mapping, _ID_KEYS) is None:
            mapping["id"] = _ticket_id(ticket, index)
        explicit = any(key in mapping for key in _RAW_KEYS)
        return mapping, explicit or (
            raw_base
            and _pick(mapping, _VIEW_KEYS) is None
            and _pick(mapping, _SLICE_KEYS) is None
        )
    mapping, raw_flag = _ticket_from_sequence(ticket, default_id)
    explicit = any(key in mapping for key in _RAW_KEYS)
    return mapping, raw_flag or explicit or (
        raw_base
        and _pick(mapping, _VIEW_KEYS) is None
        and _pick(mapping, _SLICE_KEYS) is None
    )


def _ticket_view(mapping, base, raw_base=False, use_slice=True):
    if any(key in mapping for key in _VIEW_KEYS):
        view = _pick(mapping, _VIEW_KEYS)
        if not isinstance(view, np.ndarray):
            raise TypeError("a ticket view must be a NumPy array")
        return view
    expression = _pick(mapping, _SLICE_KEYS)
    if use_slice and expression is not None:
        if base is None:
            raise TypeError("a slice ticket requires an explicit base array")
        if isinstance(expression, slice):
            return base[expression]
        # Also accept a slice expression object such as np.s_[1::2], which
        # numpy exposes as a tuple of (slice,) plus any extra indices.
        if isinstance(expression, tuple) and all(
            isinstance(item, (slice, int, type(Ellipsis), np.integer))
            for item in expression
        ):
            return base[expression]
        raise TypeError("a ticket `slice` must be a slice expression")
    return None


# ---------------------------------------------------------------------------
# Raw byte helpers


def _byteorder_token(value, dtype=None):
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode()
    text = str(value).strip().lower()
    if text in (">", "big", "be", "big-endian", "big endian"):
        return ">"
    if text in ("<", "little", "le", "little-endian", "little endian"):
        return "<"
    if text in ("s", "swap", "swapped", "byteswapped"):
        return "<" if sys.byteorder == "big" else ">"
    if text in ("=", "native", "|"):
        if dtype is not None and text == "=":
            return dtype.byteorder
        return "="
    raise ValueError(f"unknown byte order {value!r}")


def _byte_dtype(mapping, default_itemsize=8):
    """Determine a ticket's physical dtype, including byte order."""
    dtype_obj = _pick(mapping, _DTYPE_KEYS)
    order_value = _pick(mapping, _ORDER_KEYS)

    if dtype_obj is None:
        itemsize = _pick(mapping, _ITEMSIZE_KEYS, default_itemsize)
        try:
            itemsize = int(itemsize)
        except (TypeError, ValueError):
            raise TypeError("ticket `itemsize` must be an integer") from None
        if itemsize not in (1, 2, 4, 8):
            raise ValueError("ticket element width must be 1, 2, 4 or 8 bytes")
        kind = "i"
        dtype = np.dtype(f"{kind}{itemsize}")
    else:
        try:
            dtype = np.dtype(dtype_obj)
        except TypeError:
            raise TypeError("ticket `dtype` must be a NumPy dtype") from None
        if dtype.kind not in "iu":
            raise TypeError("raw byte tickets require an integer dtype")
        if _pick(mapping, _ITEMSIZE_KEYS) is not None:
            itemsize = int(_pick(mapping, _ITEMSIZE_KEYS))
            if itemsize != dtype.itemsize:
                raise ValueError("ticket element width does not match the ticket dtype")

    order = _byteorder_token(order_value, dtype)
    if order is not None:
        dtype = dtype.newbyteorder(order)
    if dtype.kind not in "iu":
        raise TypeError("raw byte tickets require an integer dtype")
    return dtype


def _byte_layout(mapping, view):
    """Return ``(start, stride, count, dtype)`` for a raw byte ticket."""
    dtype = _byte_dtype(mapping, 8 if view is None else view.itemsize)
    if np.dtype(dtype).kind not in "iu":
        raise TypeError("raw byte tickets require an integer dtype")
    start = _pick(mapping, _START_KEYS)
    if start is None:
        raise TypeError("a raw byte ticket must provide a starting byte offset")
    start = int(start)
    stride = _pick(mapping, _STRIDE_KEYS)
    if stride is None:
        stride = np.dtype(dtype).itemsize if view is None else int(view.strides[0])
    stride = int(stride)
    count = _pick(mapping, _COUNT_KEYS)
    if count is None:
        if view is not None:
            if view.ndim != 1:
                raise TypeError("raw byte ticket views must be one-dimensional")
            count = view.shape[0]
        else:
            count = 1
    count = int(count)
    if count < 0:
        raise ValueError("ticket count cannot be negative")
    return start, stride, count, np.dtype(dtype)


def _byte_data(base):
    """Return a writable one-dimensional uint8 view of *base* and its start."""
    if isinstance(base, np.ndarray):
        if not base.flags.writeable:
            raise TypeError("raw byte base must be writable")
        if not base.flags.c_contiguous:
            raise TypeError("raw byte base must be C contiguous")
        data = base.view(np.uint8).reshape(-1)
        return data, int(base.__array_interface__["data"][0])
    if isinstance(base, (bytearray, memoryview)):
        try:
            data = np.frombuffer(base, dtype=np.uint8)
        except (TypeError, ValueError) as exc:
            raise TypeError(f"raw byte base is not usable: {exc}") from None
        if not data.flags.writeable:
            raise TypeError("raw byte base must be writable")
        return data, int(data.__array_interface__["data"][0])
    raise TypeError("raw byte base must be a writable bytearray, memoryview or ndarray")


def _raw_root_base(view):
    """Return ``(ndarray_root, byte_container)`` for a NumPy view."""
    node = view
    array_root = view
    while isinstance(node, np.ndarray):
        array_root = node
        node = node.base
    container = None
    probe = node
    while probe is not None:
        if isinstance(probe, (bytearray, bytes)):
            container = probe
            break
        if isinstance(probe, memoryview):
            obj = getattr(probe, "obj", None)
            if isinstance(obj, (bytearray, bytes)):
                container = obj
                break
            probe = getattr(probe, "base", None)
            continue
        break
    return array_root, container


def _same_byte_volume(first, second):
    """Whether two ndarray roots describe the same physical byte volume."""
    if first is second:
        return True
    if first.dtype != second.dtype or first.size != second.size:
        return False
    first_ptr = int(first.__array_interface__["data"][0])
    second_ptr = int(second.__array_interface__["data"][0])
    first_end = first_ptr + (first.size - 1) * int(first.strides[0]) + first.itemsize
    second_end = second_ptr + (
        (second.size - 1) * int(second.strides[0]) + second.itemsize
    )
    return max(first_ptr, second_ptr) < min(first_end, second_end) and (
        (second_ptr - first_ptr) % int(first.strides[0]) == 0
    )


def _infer_base(tickets):
    """Infer a shared base array or byte volume when the caller omits it."""
    array_roots = []
    containers = []
    for index, (ticket_id, ticket) in enumerate(tickets):
        mapping, _ = _prepare_ticket(ticket, ticket_id, index, raw_base=True)
        view = _pick(mapping, _VIEW_KEYS)
        if view is None or not isinstance(view, np.ndarray):
            continue
        array_root, container = _raw_root_base(view)
        array_roots.append(array_root)
        if container is not None:
            containers.append(container)

    if containers:
        first = containers[0]
        if all(container is first for container in containers):
            return first
    if array_roots:
        first = array_roots[0]
        if all(
            isinstance(root, np.ndarray) and _same_byte_volume(first, root)
            for root in array_roots
        ):
            if isinstance(first.base, np.ndarray):
                return first.base
            return first
    return None


def _strided_view(data, start, stride, dtype, count):
    """A real strided read port into the raw byte volume."""
    if count == 0:
        return np.empty(0, dtype=dtype)
    if start < 0 or start >= data.size:
        raise ValueError("ticket starts outside the byte volume")
    last = start + (count - 1) * stride
    if last < 0 or last + dtype.itemsize > data.size:
        raise ValueError("ticket reads outside the byte volume")
    try:
        return np.ndarray(
            shape=(count,),
            dtype=dtype,
            buffer=data,
            offset=start,
            strides=(stride,),
        )
    except (TypeError, ValueError):
        return np.lib.stride_tricks.as_strided(
            data[start:], shape=(count,), strides=(stride,), writeable=False
        )


def _field_bytes(values, dtype):
    """Return a ``(len(values), itemsize)`` uint8 byte matrix."""
    dtype = np.dtype(dtype)
    itemsize = dtype.itemsize
    unsigned = values.astype(np.uint64, copy=False)
    columns = np.empty((values.size, itemsize), dtype=np.uint8)
    byteorder = dtype.byteorder
    if byteorder == "=":
        byteorder = ">" if sys.byteorder == "big" else "<"
    if byteorder == ">":
        for column in range(itemsize):
            shift = 8 * (itemsize - 1 - column)
            columns[:, column] = (unsigned >> np.uint64(shift)) & 0xFF
    else:
        for column in range(itemsize):
            shift = 8 * column
            columns[:, column] = (unsigned >> np.uint64(shift)) & 0xFF
    return columns


def _sample_text(values, limit=8):
    values = np.asarray(values).reshape(-1)
    shown = ", ".join(str(int(v)) for v in values[:limit])
    if values.size > limit:
        shown += f", ... ({values.size} total)"
    return shown


# ---------------------------------------------------------------------------
# Batch planning: ordinary array views


def _normal_view(base, mapping, view, ticket_id):
    if base.ndim != 1:
        raise TypeError("a batch base must be a one-dimensional array")
    if base.dtype.kind not in "iu":
        raise TypeError("batch replacement requires an integer base array")
    if view is None:
        raise TypeError(f"{ticket_id} does not provide a view or slice")
    if view.ndim != 1:
        raise TypeError(f"{ticket_id} must use a one-dimensional view")
    if view.dtype != base.dtype:
        raise TypeError(
            f"{ticket_id} view dtype {view.dtype} does not match "
            f"base dtype {base.dtype}"
        )

    base_ptr = int(base.__array_interface__["data"][0])
    base_stride = int(base.strides[0])
    view_ptr = int(view.__array_interface__["data"][0])
    view_stride = int(view.strides[0])
    if base_stride == 0:
        raise TypeError("batch base must have a non-zero stride")
    delta = view_ptr - base_ptr
    if delta % base_stride != 0 or view_stride % base_stride != 0:
        raise TypeError(f"{ticket_id} view does not share the base's layout")
    start = delta // base_stride
    step = view_stride // base_stride
    if step == 0 and view.size > 1:
        raise TypeError(f"{ticket_id} view is not a real slice of the base")
    if view.size and (
        start + (view.size - 1) * step < 0
        or start + (view.size - 1) * step >= base.size
    ):
        raise TypeError(f"{ticket_id} view lies outside the base")

    old = _parse_bounded(
        _pick(mapping, _OLD_KEYS),
        "old",
        dtype_for_bounds(base.dtype, view.dtype),
        allow_nan=True,
    )
    new = _parse_bounded(
        _pick(mapping, _NEW_KEYS),
        "new",
        dtype_for_bounds(base.dtype, view.dtype),
        False,
    )
    if old is None:
        return start, step, view, new, None
    return start, step, view, new, old


def _run_views(base, tickets):
    plans = []
    for ticket_id, ticket in tickets:
        mapping, _ = _prepare_ticket(ticket, ticket_id)
        raw = any(key in mapping for key in _RAW_KEYS)
        if raw:
            raise TypeError("raw byte tickets need the byte batch entry point")
        view = _ticket_view(mapping, base)
        start, step, view, new, old = _normal_view(
            base, mapping, view, mapping.get("id", ticket_id)
        )

        if old is not None and view.size:
            mask = view == old
            local = np.nonzero(mask)[0]
        else:
            local = np.empty(0, dtype=np.intp)
        positions = start + local * step
        new_values = np.full(local.size, new, dtype=np.int64)
        plans.append((mapping.get("id", ticket_id), positions, new_values))

    positions = [plan[1] for plan in plans if plan[1].size]
    values = [plan[2] for plan in plans if plan[1].size]
    ticket_ids = [
        np.full(plan[1].size, index, dtype=np.intp)
        for index, plan in enumerate(plans)
        if plan[1].size
    ]
    if not positions:
        return base

    all_positions = np.concatenate(positions)
    all_values = np.concatenate(values)
    all_tickets = np.concatenate(ticket_ids)

    order = np.lexsort((all_values, all_positions))
    sorted_positions = all_positions[order]
    sorted_values = all_values[order]
    repeated = sorted_positions[1:] == sorted_positions[:-1]
    differing = repeated & (sorted_values[1:] != sorted_values[:-1])
    if np.any(differing):
        conflicting = np.unique(sorted_positions[:-1][differing])
        conflicts = []
        for position in conflicting:
            local = np.nonzero(all_positions == position)[0]
            values_here = all_values[local]
            values_here = values_here[np.argsort(values_here, kind="stable")]
            first = int(np.min(all_values[local]))
            second = int(np.max(all_values[local]))
            ticket_a = int(all_tickets[local[np.argmin(all_values[local])]])
            ticket_b = int(all_tickets[local[np.argmax(all_values[local])]])
            conflicts.append(
                {
                    "cell": int(position),
                    "ticket_ids": (
                        plans[ticket_a][0],
                        plans[ticket_b][0],
                    ),
                    "values": (first, second),
                    "original": int(np.asarray(base)[int(position)]),
                }
            )
        details = "; ".join(
            f"cell {item['cell']} (original {item['original']}) is assigned "
            f"{item['values'][0]} by {item['ticket_ids'][0]!r} and "
            f"{item['values'][1]} by {item['ticket_ids'][1]!r}"
            for item in conflicts[:8]
        )
        if len(conflicts) > 8:
            details += f"; ... ({len(conflicts)} conflicting cells)"
        raise BatchReplaceConflict(
            "replace_batch conflict, no cells were written: " + details,
            conflicts,
        )

    unique_positions, first = np.unique(all_positions, return_index=True)
    unique_values = all_values[first]
    base[unique_positions] = unique_values.astype(base.dtype, copy=False)
    return base


# ---------------------------------------------------------------------------
# Batch planning: raw byte volume


def _run_bytes(base, tickets):
    data, base_ptr = _byte_data(base)
    fields = []
    ticket_specs = []

    for index, (ticket_id, ticket) in enumerate(tickets):
        mapping, _ = _prepare_ticket(ticket, ticket_id, index, raw_base=True)
        ident = mapping.get("id", ticket_id)
        view = _ticket_view(mapping, None, raw_base=True, use_slice=False)

        has_raw = any(key in mapping for key in _RAW_KEYS)
        if has_raw:
            try:
                start, stride, count, dtype = _byte_layout(mapping, view)
            except (TypeError, ValueError):
                raise
        elif view is not None:
            if view.ndim != 1:
                raise TypeError(f"{ident} must use a one-dimensional view")
            start = int(view.__array_interface__["data"][0]) - base_ptr
            stride = int(view.strides[0])
            count = view.shape[0]
            dtype = np.dtype(view.dtype)
        else:
            raise TypeError(f"{ident} does not provide a byte layout")

        if dtype.kind not in "iu":
            raise TypeError("raw byte tickets require an integer dtype")
        if start < 0:
            raise TypeError(f"{ident} starts outside the byte volume")
        last = start + (count - 1) * stride if count else start
        if start >= data.size or (
            count and (last < 0 or last + dtype.itemsize > data.size)
        ):
            raise ValueError(f"{ident} reads outside the byte volume")

        old = _parse_bounded(_pick(mapping, _OLD_KEYS), "old", dtype, allow_nan=True)
        new = _parse_bounded(_pick(mapping, _NEW_KEYS), "new", dtype, False)

        if view is not None:
            originals = np.asarray(view).astype(dtype, copy=False)
        else:
            originals = _strided_view(data, start, stride, dtype, count)

        if old is None or count == 0:
            local = np.empty(0, dtype=np.intp)
        else:
            local = np.nonzero(originals == old)[0]

        if local.size:
            field_start = start + local * stride
            originals_local = np.asarray(originals)[local]
            fields.append(
                {
                    "id": ident,
                    "start": field_start,
                    "original": originals_local.astype(np.int64, copy=False),
                    "target": np.full(local.size, new, dtype=np.int64),
                    "dtype": dtype,
                }
            )
        ticket_specs.append(
            {
                "id": ident,
                "mapping": mapping,
                "view": view,
                "start": start,
                "stride": stride,
                "count": count,
                "dtype": dtype,
                "old": old,
                "new": new,
                "local": local,
            }
        )

    if not fields:
        return base

    byte_offsets = []
    byte_values = []
    byte_tickets = []
    byte_originals = []
    byte_targets = []
    field_ids = []
    for field_index, field in enumerate(fields):
        itemsize = field["dtype"].itemsize
        offsets = field["start"][:, None] + np.arange(itemsize, dtype=np.int64)[None, :]
        values = _field_bytes(field["target"], field["dtype"])
        byte_offsets.append(offsets.reshape(-1))
        byte_values.append(values.reshape(-1))
        byte_tickets.append(np.full(offsets.size, field_index, dtype=np.intp))
        byte_originals.append(np.repeat(field["original"], itemsize))
        byte_targets.append(np.repeat(field["target"], itemsize))
        field_ids.append(field["id"])

    offsets = np.concatenate(byte_offsets)
    values = np.concatenate(byte_values)
    tickets_for_byte = np.concatenate(byte_tickets)
    originals = np.concatenate(byte_originals)
    targets = np.concatenate(byte_targets)

    order = np.lexsort((values, offsets))
    sorted_offsets = offsets[order]
    sorted_values = values[order]
    repeated = sorted_offsets[1:] == sorted_offsets[:-1]
    differing = repeated & (sorted_values[1:] != sorted_values[:-1])
    if np.any(differing):
        conflicts = []
        conflicting = np.unique(sorted_offsets[:-1][differing])
        for byte_offset in conflicting:
            local = np.nonzero(offsets == byte_offset)[0]
            local_values = values[local]
            first_index = local[np.argmin(local_values)]
            second_index = local[np.argmax(local_values)]
            first_field = int(tickets_for_byte[first_index])
            second_field = int(tickets_for_byte[second_index])
            conflicts.append(
                {
                    "byte": int(byte_offset),
                    "ticket_ids": (
                        field_ids[first_field],
                        field_ids[second_field],
                    ),
                    "originals": (
                        int(originals[first_index]),
                        int(originals[second_index]),
                    ),
                    "targets": (
                        int(targets[first_index]),
                        int(targets[second_index]),
                    ),
                    "values": (
                        int(values[first_index]),
                        int(values[second_index]),
                    ),
                }
            )
        details = "; ".join(
            f"byte {item['byte']} would be {item['values'][0]:#04x} from "
            f"{item['ticket_ids'][0]!r} (original {item['originals'][0]}, "
            f"target {item['targets'][0]}) and {item['values'][1]:#04x} "
            f"from {item['ticket_ids'][1]!r} (original "
            f"{item['originals'][1]}, target {item['targets'][1]})"
            for item in conflicts[:8]
        )
        if len(conflicts) > 8:
            details += f"; ... ({len(conflicts)} conflicting bytes)"
        raise BatchReplaceConflict(
            "replace_batch byte conflict, no bytes were written: " + details,
            conflicts,
        )

    unique_offsets, first = np.unique(offsets, return_index=True)
    unique_values = values[first]
    data[unique_offsets] = unique_values

    # Re-open each ticket's declared read port and verify the committed
    # bytes, rather than trusting the write plan.
    for spec in ticket_specs:
        if spec["local"].size == 0:
            continue
        dtype = spec["dtype"]
        committed = _strided_view(
            data, spec["start"], spec["stride"], dtype, spec["count"]
        )
        expected = np.full(spec["local"].size, spec["new"], dtype=dtype)
        observed = committed[spec["local"]]
        if not np.array_equal(observed.astype(np.int64), expected.astype(np.int64)):
            raise RuntimeError(
                f"failed to verify byte ticket {spec['id']!r} after commit"
            )
    return base


# ---------------------------------------------------------------------------
# Public entry point


def _resolve_batch_arguments(args, kwargs):
    """Resolve all supported public call forms into ``(base, tickets)``.

    Accepted forms::

        replace_batch(a, tickets)
        replace_batch(a, tickets, base=...)
        replace_batch(tickets)                  # base inferred from views
        replace_batch(a, old, new)              # one whole-array ticket
        replace_batch(a, old, new, view=v)
        replace_batch(a, old, new, slice=s)
        replace_batch(a, view=v, old=old, new=new)
        replace_batch(a, view=s, old=old, new=new)   # slice expression
        replace_batch(a, jobs=[...])

    Keyword aliases ``jobs``, ``orders``, ``corrections`` and ``byte_tickets``
    all name the ticket list.
    """
    allowed = {
        "base",
        "jobs",
        "orders",
        "corrections",
        "byte_tickets",
        "view",
        "slice",
        "old",
        "new",
        "ticket_id",
    }
    unknown = set(kwargs) - allowed
    if unknown:
        names = ", ".join(sorted(unknown))
        raise TypeError(f"unexpected keyword argument(s): {names}")

    ticket_keywords = [
        kwargs[name]
        for name in ("jobs", "orders", "corrections", "byte_tickets")
        if kwargs.get(name) is not None
    ]
    if len(ticket_keywords) > 1:
        raise TypeError(
            "provide only one of `jobs`, `orders`, `corrections` or `byte_tickets`"
        )
    keyword_tickets = ticket_keywords[0] if ticket_keywords else None
    base_keyword = kwargs.get("base")
    view = kwargs.get("view")
    slice_ = kwargs.get("slice")
    old = kwargs.get("old")
    new = kwargs.get("new")
    ticket_id = kwargs.get("ticket_id")

    if ticket_id is not None or view is not None or slice_ is not None:
        if len(args) > 3:
            raise TypeError("a single view/slice ticket takes at most (base, old, new)")
        if keyword_tickets is not None:
            raise TypeError("pass either tickets or a single view/slice ticket")
        if len(args) == 3:
            if old is not None or new is not None:
                raise TypeError("pass old/new positionally or by keyword, not both")
            old, new = args[1], args[2]
        elif len(args) == 2:
            if old is not None or new is not None:
                raise TypeError("pass old/new positionally or by keyword, not both")
            old, new = args[1], None
        base = args[0] if args else base_keyword
        ticket = {"id": ticket_id if ticket_id is not None else "ticket"}
        if view is not None:
            if not isinstance(view, np.ndarray):
                raise TypeError("a ticket view must be a NumPy array")
            ticket["view"] = view
        elif slice_ is not None:
            ticket["slice"] = slice_
        else:
            ticket["view"] = base
        if old is not None:
            ticket["old"] = old
        if new is not None:
            ticket["new"] = new
        if "view" not in ticket and "slice" not in ticket:
            raise TypeError("a scalar ticket requires a view or slice")
        return base, [ticket]

    if len(args) == 3:
        if keyword_tickets is not None:
            raise TypeError("pass either tickets or old/new, not both")
        base, old, new = args
        return base, [{"id": "ticket", "view": base, "old": old, "new": new}]

    if len(args) == 2:
        base, tickets = args
        if keyword_tickets is not None:
            raise TypeError("tickets were provided twice")
        if base_keyword is not None:
            if base is not None:
                raise TypeError("base was provided twice")
            base = base_keyword
        return base, tickets

    if len(args) == 1:
        first = args[0]
        if isinstance(first, (np.ndarray, bytearray, memoryview, bytes)):
            # replace_batch(a, old=..., new=...)
            if keyword_tickets is not None:
                return base_keyword, keyword_tickets
            if old is None or new is None:
                raise TypeError("provide tickets or `old`/`new`")
            if base_keyword is not None and base_keyword is not first:
                raise TypeError("base was provided twice")
            return first, [{"id": "ticket", "view": first, "old": old, "new": new}]
        # replace_batch(tickets), with an optional explicit base keyword
        if keyword_tickets is not None:
            raise TypeError("tickets were provided twice")
        return base_keyword, first

    if len(args) == 0:
        base = base_keyword
        if keyword_tickets is None:
            raise TypeError("provide tickets")
        return base, keyword_tickets

    raise TypeError("too many positional arguments")


def _replace_batch_impl(*args, **kwargs):
    base, raw_tickets = _resolve_batch_arguments(args, kwargs)
    tickets = _normalize_tickets(raw_tickets)
    if not tickets:
        if base is None:
            raise TypeError("`a` or `base` must be provided")
        return base

    if base is None:
        base = _infer_base(tickets)
    if base is None:
        raise TypeError("`a` or `base` must be provided")

    byte_mode = isinstance(base, (bytes, bytearray, memoryview))
    if isinstance(base, np.ndarray) and base.dtype.kind not in "iu":
        byte_mode = True
    raw_base = isinstance(base, (bytes, bytearray, memoryview)) or (
        isinstance(base, np.ndarray) and base.dtype == np.uint8
    )
    prepared = []
    for index, (ticket_id, ticket) in enumerate(tickets):
        mapping, raw_flag = _prepare_ticket(ticket, ticket_id, index, raw_base)
        if raw_flag:
            byte_mode = True
        elif isinstance(base, np.ndarray):
            if base.dtype == np.uint8 and any(key in mapping for key in _SLICE_KEYS):
                raise TypeError(
                    f"{mapping.get('id', ticket_id)}: byte tickets must "
                    "supply an explicit view or byte offsets"
                )
            view = _ticket_view(mapping, base)
            if view is not None and view.dtype != base.dtype and base.dtype == np.uint8:
                byte_mode = True
        prepared.append((ticket_id, ticket))

    try:
        if byte_mode:
            return _run_bytes(base, prepared)
        return _run_views(base, prepared)
    except BatchReplaceConflict:
        raise
    except (TypeError, ValueError) as exc:
        raise type(exc)(str(exc)) from None


def replace_batch(*args, **kwargs):
    """Apply a set of ``replace`` corrections as one transaction.

    The usual form is ``replace_batch(a, tickets)`` where ``tickets`` is a
    sequence of mappings (or tuples).  For convenience the scalar replace
    form is also accepted: ``replace_batch(a, old, new)`` performs one
    transactional ticket.  Tickets may be given through the ``jobs``,
    ``orders``, ``corrections`` or ``byte_tickets`` keywords.

    Each ordinary ticket supplies a view (or slice) plus ``old`` and ``new``.
    All matches are decided against the original contents, the whole batch is
    validated before any write and conflicting writes are rejected.

    Raw byte tickets supply ``start``, ``stride``, a ``dtype`` or element
    width and a byte order, plus ``old`` and ``new``.  They may target
    overlapping fields with different dtypes; overlap is resolved at the
    physical-byte level.

    Returns the base array, matching the in-place return value of
    :func:`bottleneck.replace`.
    """
    return _replace_batch_impl(*args, **kwargs)


batch_replace = replace_batch
bulk_replace = replace_batch
replace_bulk = replace_batch
replace_byte_batch = replace_batch
replace_bytes = replace_batch
replace_many = replace_batch
replace_tickets = replace_batch
