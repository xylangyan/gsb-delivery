"""Helpers for value-exact ("lossless") batch appends.

The functions in this module never touch the target ``.npy`` file.  They
validate shards and write converted data to a staging file so that a failed
batch can be rejected without leaving any trace in the destination file.
"""

from collections import namedtuple

import warnings

import numpy as np


class RowInterval(namedtuple("RowInterval", "start stop")):
    """Half-open interval of growth-axis rows occupied by an append."""

    __slots__ = ()

    @property
    def count(self):
        return self.stop - self.start

    def __contains__(self, row):
        return self.start <= row < self.stop


class LosslessAppendError(ValueError):
    """Raised when a batch contains a value that is not exactly representable.

    The whole batch is rejected in this case; the target file is left
    untouched.  ``coordinate`` is the logical coordinate in the concatenated
    batch, ``flat_index`` its flat index (C or Fortran order, matching the
    file), and ``shard_index`` / ``shard_coordinate`` locate the offending
    value inside its shard.
    """

    def __init__(self, value, coordinate, flat_index, shard_index,
                 shard_coordinate, target_dtype, file_coordinate=None,
                 row_items=1, fortran_order=False, row_shape=()):
        self.value = value
        self.coordinate = tuple(coordinate)
        self.batch_coordinate = self.coordinate
        self.logical_coordinate = self.coordinate
        self.whole_batch_coordinate = self.coordinate
        self.index = self.coordinate
        self.flat_index = int(flat_index)
        self.index_flat = self.flat_index
        self.batch_flat_index = self.flat_index
        self.shard_index = int(shard_index)
        self.shard_coordinate = tuple(shard_coordinate)
        self.local_coordinate = self.shard_coordinate
        self.file_coordinate = (
            None if file_coordinate is None else tuple(file_coordinate)
        )
        self.target_dtype = np.dtype(target_dtype)
        self.row_items = int(row_items)
        self.fortran_order = bool(fortran_order)
        self.row_shape = tuple(row_shape)

        axis = -1 if self.fortran_order else 0
        self.row = self.coordinate[axis]
        self.row_index = self.row
        if len(self.coordinate) > 1:
            element = list(self.coordinate)
            del element[axis]
            self.element_coordinate = tuple(element)
        else:
            self.element_coordinate = ()
        if self.file_coordinate is not None:
            self.file_row = self.file_coordinate[axis]
            self.file_row_index = self.file_row
        else:
            self.file_row = self.file_row_index = None

        if self.file_coordinate is None:
            file_text = ""
        else:
            file_text = " (file coordinate {})".format(self.file_coordinate)

        msg = (
            "lossless append rejected: value {!r} at whole-batch logical "
            "coordinate {}{} cannot be represented exactly in dtype {} "
            "(flat index {}; shard index {}, shard coordinate {}); "
            "no data was written"
        ).format(
            self.value, self.coordinate, file_text, self.target_dtype,
            self.flat_index, self.shard_index, self.shard_coordinate,
        )
        super().__init__(msg)


def _bad_float_from_int(src, tgt):
    """True where integer/bool ``src`` is not exact in float ``tgt``."""
    if src.dtype.kind == "b":
        return np.zeros(src.shape, bool)
    precision = np.finfo(tgt).nmant + 1
    if precision >= 64:
        # Every int64/uint64 value is exactly representable.
        return np.zeros(src.shape, bool)
    with np.errstate(all="ignore"):
        conv = src.astype(tgt)
    bad = ~np.isfinite(conv)
    if src.dtype.kind == "u":
        big = src > np.uint64(1 << precision)
    else:
        big = (src > np.int64(1 << precision)) | \
              (src < np.int64(-(1 << precision)))
    if np.any(big):
        src_obj = src[big].astype(object)
        conv_obj = conv[big].astype(object)
        bad[big] |= np.asarray(src_obj != conv_obj)
    return bad


def _bad_float_from_float(src, tgt):
    with np.errstate(all="ignore"):
        conv = src.astype(tgt)
        return ~((conv == src) | (np.isnan(conv) & np.isnan(src)))


def _bad_bool_target(src):
    kind = src.dtype.kind
    if kind == "b":
        return np.zeros(src.shape, bool)
    if kind in "ui":
        return (src != 0) & (src != 1)
    if kind == "f":
        return ~((src == 0.0) | (src == 1.0))
    if kind == "c":
        return ~((src.imag == 0) & ((src.real == 0.0) | (src.real == 1.0)))
    return np.ones(src.shape, bool)


def _bad_int_target(src, tgt):
    bits = tgt.itemsize * 8
    signed = tgt.kind == "i"
    kind = src.dtype.kind

    if kind == "b":
        return np.zeros(src.shape, bool)

    if kind in "ui":
        bad = np.zeros(src.shape, bool)
        if signed:
            limit = (1 << (bits - 1)) - 1
            if kind == "u":
                bad = src > np.uint64(limit)
            elif bits < 64:
                bad = (src < np.int64(-(1 << (bits - 1)))) | \
                      (src > np.int64(limit))
            # bits == 64: every int64 value fits.
        else:
            if kind == "i":
                bad = src < 0
            if bits < 64:
                limit = (1 << bits) - 1
                if kind == "u":
                    bad |= src > np.uint64(limit)
                else:
                    bad |= src > np.int64(limit)
        return bad

    if kind in "fc":
        real = src.real if kind == "c" else src
        bad = (src.imag != 0) if kind == "c" else np.zeros(src.shape, bool)
        # Promote narrow floats so the bounds comparisons are reliable.
        value = real.astype(np.float64) if real.dtype.itemsize < 8 else real
        with np.errstate(all="ignore"):
            finite = np.isfinite(value)
            integral = finite & (np.trunc(value) == value)
            if signed:
                bound = 2.0 ** (bits - 1)
                inrange = (value >= -bound) & (value < bound)
            else:
                inrange = (value >= 0.0) & (value < 2.0 ** bits)
            conv = real.astype(tgt)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                back = conv.astype(real.dtype)
            equal = back == real
        return bad | ~(integral & inrange & equal)

    return np.ones(src.shape, bool)


def bad_mask(values, target_dtype):
    """Return a boolean mask that is True for values not exactly representable.

    A value is representable if converting it to ``target_dtype`` and reading
    it back yields the same value (NaNs count as equal to NaNs).
    """

    src = np.asarray(values)
    tgt = np.dtype(target_dtype)
    skind, tkind = src.dtype.kind, tgt.kind

    if src.dtype.hasobject or tgt.hasobject:
        return np.ones(src.shape, bool)
    if src.dtype == tgt:
        return np.zeros(src.shape, bool)

    if tkind == "b":
        return _bad_bool_target(src)
    if tkind in "iu":
        return _bad_int_target(src, tgt)
    if tkind == "f":
        if skind == "b":
            return np.zeros(src.shape, bool)
        if skind in "ui":
            return _bad_float_from_int(src, tgt)
        if skind == "f":
            return _bad_float_from_float(src, tgt)
        if skind == "c":
            return _bad_float_from_float(src.real.copy(), tgt) | \
                   (src.imag != 0)
    if tkind == "c":
        component = np.empty((), dtype=tgt).real.dtype
        if skind == "b":
            return np.zeros(src.shape, bool)
        if skind in "ui":
            return _bad_float_from_int(src, component)
        if skind == "f":
            return _bad_float_from_float(src, component)
        if skind == "c":
            return _bad_float_from_float(src.real.copy(), component) | \
                   _bad_float_from_float(src.imag.copy(), component)

    # Structured/other dtypes: fall back to a round-trip value comparison.
    if skind in "VOMm" or tkind in "VOMm":
        return np.ones(src.shape, bool)
    try:
        with np.errstate(all="ignore"):
            conv = src.astype(tgt)
            back = conv.astype(src.dtype)
            equal = np.asarray(back == src, dtype=bool)
            try:
                equal |= np.isnan(back) & np.isnan(src)
            except (TypeError, ValueError):
                pass
        return ~equal
    except Exception:
        return np.ones(src.shape, bool)


def losslessly_representable(values, target_dtype):
    """True if every value can be converted without changing its value."""

    return not bool(np.any(bad_mask(values, target_dtype)))


def normalize_shard(shard, row_shape, fortran_order, shard_index=None):
    """Return ``shard`` as an array with a well-defined growth axis.

    For C order the result has shape ``(n, *row_shape)`` and for Fortran order
    ``(*row_shape, n)``.  A one-dimensional shard is interpreted as a flat
    sequence of complete rows.
    """

    arr = np.asarray(shard)
    if arr.dtype.hasobject:
        raise ValueError(
            "shard {} has object dtype and cannot be appended "
            "losslessly".format(shard_index)
        )
    if arr.ndim == 0:
        raise ValueError(
            "shard {} is a scalar; a batch shard needs at least one "
            "dimension".format(shard_index)
        )

    row_shape = tuple(int(x) for x in row_shape)
    row_items = int(np.prod(row_shape, dtype=object)) if row_shape else 1

    if fortran_order:
        expected = row_shape + (None,)
        if arr.ndim == len(expected) and arr.shape[:-1] == row_shape:
            return arr
        if arr.shape == row_shape:
            return arr.reshape(row_shape + (1,), order="F")
        if arr.ndim == 1 and arr.size % row_items == 0:
            n_rows = arr.size // row_items
            return arr.reshape(row_shape + (n_rows,), order="F")
        raise ValueError(
            "shard {} has shape {} but rows of the file have trailing shape "
            "{} (Fortran order)".format(shard_index, arr.shape, row_shape)
        )

    expected = (None,) + row_shape
    if arr.ndim == len(expected) and arr.shape[1:] == row_shape:
        return arr
    if arr.shape == row_shape:
        return arr.reshape((1,) + row_shape)
    if arr.ndim == 1 and arr.size % row_items == 0:
        n_rows = arr.size // row_items
        return arr.reshape((n_rows,) + row_shape)
    raise ValueError(
        "shard {} has shape {} but rows of the file have trailing shape "
        "{} (C order)".format(shard_index, arr.shape, row_shape)
    )


def _first_bad_location(bad, fortran_order):
    """Return ``(local_row, within)`` for the first bad value."""

    moved = np.moveaxis(bad, -1, 0) if fortran_order else bad
    index = tuple(int(x) for x in np.argwhere(moved)[0])
    return index[0], index[1:]


def stage_lossless_shard(
    shard, out_fp, target_dtype, row_shape, fortran_order, shard_index,
    batch_row_offset, file_row_offset, chunk_bytes=16 * 1024 ** 2,
    abort=None,
):
    """Validate one shard and write its converted bytes to ``out_fp``.

    Returns ``(row_count, batch_interval)``.  Raises
    :class:`LosslessAppendError` if a value is not exactly representable.
    ``out_fp`` is a staging file owned by the caller and may contain rows
    staged before the offending value; the destination file is never touched.

    ``abort`` is an optional callable invoked at safe checkpoints.  Raising
    from it simulates a process exit between staging and commit.
    """

    arr = normalize_shard(shard, row_shape, fortran_order, shard_index)
    row_count = arr.shape[-1] if fortran_order else arr.shape[0]

    row_items = (int(np.prod(row_shape, dtype=object)) if row_shape else 1)
    target_itemsize = max(int(np.dtype(target_dtype).itemsize), 1)
    max_rows = max(1, int(chunk_bytes) // max(row_items * target_itemsize, 1))

    order = "F" if fortran_order else "C"

    for start in range(0, int(row_count), max_rows):
        if abort is not None:
            abort("stage_shard", shard_index, start)
        stop = min(start + max_rows, int(row_count))
        if fortran_order:
            chunk = arr[..., start:stop]
        else:
            chunk = arr[start:stop]

        bad = bad_mask(chunk, target_dtype)
        if np.any(bad):
            local_row, within = _first_bad_location(bad, fortran_order)
            local_row_in_shard = start + local_row
            batch_row = batch_row_offset + local_row_in_shard
            file_row = file_row_offset + local_row_in_shard

            if fortran_order:
                shard_coordinate = within + (local_row_in_shard,)
                batch_coordinate = within + (batch_row,)
                file_coordinate = within + (file_row,)
                value = arr[within + (local_row_in_shard,)].item()
            else:
                shard_coordinate = (local_row_in_shard,) + within
                batch_coordinate = (batch_row,) + within
                file_coordinate = (file_row,) + within
                value = arr[(local_row_in_shard,) + within].item()

            if fortran_order:
                batch_shape = tuple(row_shape) + (
                    batch_row_offset + int(row_count),
                )
            else:
                batch_shape = (batch_row_offset + int(row_count),) + \
                    tuple(row_shape)
            flat_index = int(np.ravel_multi_index(
                batch_coordinate, batch_shape, order=order
            ))

            raise LosslessAppendError(
                value=value,
                coordinate=batch_coordinate,
                flat_index=flat_index,
                shard_index=shard_index,
                shard_coordinate=shard_coordinate,
                target_dtype=target_dtype,
                file_coordinate=file_coordinate,
                row_items=row_items,
                fortran_order=fortran_order,
                row_shape=row_shape,
            )

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with np.errstate(all="ignore"):
                converted = chunk.astype(np.dtype(target_dtype), copy=False)
        out_fp.write(converted.flatten(order=order).tobytes())

    interval = RowInterval(batch_row_offset, batch_row_offset + int(row_count))
    return int(row_count), interval


def flatten_batch_shards(shards):
    """Return an iterator over shards, treating an ndarray as one shard."""

    if isinstance(shards, np.ndarray):
        yield shards
        return
    if isinstance(shards, (str, bytes, bytearray)):
        raise TypeError("shards must be an iterable of array-like objects")
    try:
        iterator = iter(shards)
    except TypeError:
        yield shards
        return
    yield from iterator
