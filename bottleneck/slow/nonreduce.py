import numbers

import numpy as np

__all__ = ["replace"]


class _NaN(Exception):
    """Internal sentinel: integer arrays never contain NaN."""


def _as_int_scalar(value, name):
    """Return `value` as an exact Python int, rejecting non-integers.

    Python ints, NumPy integer scalars and finite floats that represent an
    integer are accepted. NaN is special-cased by the caller. The value is
    taken from the object's real integral meaning, never from a rounded
    double, so int64 values above 2**53 stay distinct.
    """
    if isinstance(value, (bool, np.bool_)):
        return int(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (np.floating, numbers.Real)):
        as_float = float(value)
        if np.isnan(as_float):
            raise _NaN
        if not np.isfinite(as_float) or as_float != int(as_float):
            raise ValueError(f"Cannot safely cast `{name}` to int.")
        return int(as_float)
    raise TypeError(f"`{name}` must be a number")


def _int_bounds(dtype):
    info = np.iinfo(dtype)
    return int(info.min), int(info.max)


def replace(a, old, new):
    "Slow replace (inplace) used for unaccelerated dtypes."
    if type(a) is not np.ndarray:
        raise TypeError("`a` must be a numpy array.")
    if not issubclass(a.dtype.type, np.inexact):
        if a.dtype.kind not in "iu":
            raise TypeError("`a` must be an integer or floating array.")
        lo, hi = _int_bounds(a.dtype)
        try:
            old_int = _as_int_scalar(old, "old")
        except _NaN:
            # int arrays do not contain NaN; `new` still has to be valid.
            new_int = _as_int_scalar(new, "new")
            if not lo <= new_int <= hi:
                raise ValueError("Cannot safely cast `new` to int.") from None
            return a
        try:
            new_int = _as_int_scalar(new, "new")
        except _NaN:
            raise ValueError("Cannot safely cast `new` to int.") from None
        if not lo <= old_int <= hi or not lo <= new_int <= hi:
            raise ValueError(
                "Cannot safely cast `old` or `new` to the integer array dtype."
            )
        # NumPy compares and assigns by the exact integer value here; do not
        # route either side through a double.
        mask = a == old_int
        a[mask] = new_int
        return a
    if old != old:
        mask = np.isnan(a)
    else:
        mask = a == old
    np.putmask(a, mask, new)
    return a
