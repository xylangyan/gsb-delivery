"""
Support for serialization of numpy data types with msgpack.
This is a heavily modified fork of a very old version of msgpack-numpy.
"""

# Copyright (c) 2013-2018, Lev E. Givon
# All rights reserved.
# Distributed under the terms of the BSD license:
# http://www.opensource.org/licenses/bsd-license
try:
    import numpy as np

    has_numpy = True
except ImportError:
    has_numpy = False

try:
    import cupy

    has_cupy = True
except ImportError:
    has_cupy = False


def encode_numpy(obj):
    """
    Data encoder for serializing numpy data types.
    """
    if not has_numpy:
        return obj
    if has_cupy and isinstance(obj, cupy.ndarray):
        obj = obj.get()
    if isinstance(obj, np.ndarray):
        # If the dtype is structured, store the interface description;
        # otherwise, store the corresponding array protocol type string:
        if obj.dtype.kind == "V":
            kind = b"V"
            try:
                descr = obj.dtype.descr
            except ValueError as exc:
                # dtype.descr is undefined for overlapping or out-of-order
                # fields. Fail loudly with the offending layout instead of
                # silently substituting a narrower compatible-looking dtype.
                raise ValueError(
                    "Cannot serialize structured array with overlapping or "
                    f"out-of-order fields: fields={obj.dtype.fields}, "
                    f"itemsize={obj.dtype.itemsize} ({exc})"
                ) from exc
        else:
            kind = b""
            descr = obj.dtype.str
        if obj.flags["C_CONTIGUOUS"]:
            data = obj.data
        elif obj.dtype.kind == "V":
            # ndarray.tobytes() copies structured arrays field-by-field and
            # leaves padding bytes undefined. Copy the raw records through a
            # plain void view so reserved bytes survive the round trip.
            data = obj.view(f"|V{obj.dtype.itemsize}").tobytes()
        else:
            data = obj.tobytes()
        return {
            b"nd": True,
            b"type": descr,
            b"kind": kind,
            b"shape": obj.shape,
            b"data": data,
        }
    if isinstance(obj, (np.bool_, np.number)):
        return {b"nd": False, b"type": obj.dtype.str, b"data": obj.data}

    return obj


def _normalize_descr(descr):
    """Normalize a structured dtype descr received over msgpack.

    Msgpack delivers every sequence as a list, but numpy is picky about
    container types inside a descr: field titles must be tuples, nested
    descrs must be lists and subarray shapes must be tuples.
    """
    normalized = []
    for entry in descr:
        entry = list(entry)
        name = entry[0]
        if isinstance(name, list):
            # (title, name) pairs arrive as lists over msgpack
            name = tuple(name)
        if isinstance(name, bytes):
            name = name.decode()
        fmt = entry[1]
        if isinstance(fmt, bytes):
            fmt = fmt.decode()
        elif isinstance(fmt, list):
            fmt = _normalize_descr(fmt)
        if len(entry) > 2:
            normalized.append((name, fmt, tuple(entry[2])))
        else:
            normalized.append((name, fmt))
    return normalized


def _dtype_from_descr(descr):
    """Rebuild a dtype from a normalized descr, preserving the real layout.

    Unnamed padding fields (reserved bytes) can only be reconstructed via
    the names/formats/offsets/itemsize form: the descr form silently turns
    them into ordinary auto-named fields on modern numpy.
    """
    has_padding = any(isinstance(d[0], str) and d[0] == "" for d in descr)
    if not has_padding:
        return np.dtype(descr)
    names, formats, offsets = [], [], []
    itemsize = 0
    for entry in descr:
        name, fmt = entry[0], entry[1]
        if isinstance(name, tuple):
            # Titles cannot be expressed in the dict form; keep the field name
            name = name[1]
        if isinstance(fmt, list):
            fmt = _dtype_from_descr(fmt)
        dt = np.dtype(fmt)
        shape = entry[2] if len(entry) > 2 else ()
        count = 1
        for dim in shape:
            count *= dim
        if name:
            names.append(name)
            formats.append((dt, shape) if shape else dt)
            offsets.append(itemsize)
        itemsize += dt.itemsize * count
    return np.dtype(
        {"names": names, "formats": formats, "offsets": offsets, "itemsize": itemsize}
    )


def decode_numpy(obj):
    """
    Decoder for deserializing numpy data types.
    """
    if b"nd" not in obj:
        return obj

    # Crash with a clean ModuleNotFoundError if numpy is not available
    # instead of AttributeError
    import numpy  # noqa: F401

    if obj[b"nd"]:
        # Check if "kind" is in obj to enable decoding of data
        # serialized with older versions (#20):
        if b"kind" in obj and obj[b"kind"] == b"V":
            descr = _normalize_descr(obj[b"type"])
            dtype = _dtype_from_descr(descr)
        else:
            dtype = np.dtype(obj[b"type"])
        return np.frombuffer(obj[b"data"], dtype=dtype).reshape(obj[b"shape"])
    else:
        # NumPy scalar
        descr = obj[b"type"]
        return np.frombuffer(obj[b"data"], dtype=np.dtype(descr))[0]
