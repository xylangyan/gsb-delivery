"""Explicit layout manifests for netCDF compound variables.

This module provides the small amount of machinery needed to describe how a
compound record is laid out *physically* and how each member should be
interpreted when data are read back.  The important rule is that no member is
ever classified by looking at the dtype kind, its string short name, or the
length of an array.  Every member role is declared explicitly and that
declaration is stored next to the data.

Three member roles are supported:

``text``
    A fixed width run of character cells.  It is read as a fixed width byte
    string (``S<n>``) while physically occupying ``n`` one byte cells.

``bytes``
    Raw one byte cells which keep their declared dimensions.  They are read as
    an ``S1`` array of exactly the declared shape.

``number``
    A numeric scalar member.  Its dtype and value are kept as they are stored
    in the file.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np

#: Name of the HDF5/netCDF attribute used to persist a layout with the data.
COMPOUND_LAYOUT_ATTR = "_h5netcdf_compound_layout"

_TEXT_KINDS = {
    "text",
    "string",
    "str",
    "fixed",
    "fixed_string",
    "fixed-width",
    "fixed_width",
    "fixed-width-text",
    "fixed_width_text",
}
_BYTES_KINDS = {
    "bytes",
    "byte",
    "raw",
    "raw_bytes",
    "raw-bytes",
    "char",
    "chars",
    "cell",
    "cells",
}
_NUMBER_KINDS = {
    "number",
    "numeric",
    "scalar",
    "value",
    "primitive",
    "int",
    "float",
}


def _normalize_kind(kind: str) -> str:
    key = str(kind).strip().lower().replace(" ", "-")
    if key in _TEXT_KINDS:
        return "text"
    if key in _BYTES_KINDS:
        return "bytes"
    if key in _NUMBER_KINDS:
        return "number"
    raise ValueError(
        f"unknown compound member kind {kind!r}; expected one of "
        "'text', 'bytes' or 'number'"
    )


def _as_shape(shape: Any) -> tuple[int, ...]:
    if shape is None:
        raise ValueError("raw byte members require an explicit shape")
    if isinstance(shape, (int, np.integer)):
        shape = (int(shape),)
    shape = tuple(int(s) for s in shape)
    if not shape:
        raise ValueError("raw byte members require a non-empty shape")
    if any(s < 0 for s in shape):
        raise ValueError(f"invalid raw byte member shape {shape!r}")
    return shape


@dataclass(frozen=True)
class CompoundMember:
    """One member of an explicitly described compound record.

    Parameters
    ----------
    name : str
        Member name as stored in the compound type.
    offset : int
        Byte offset of the member inside one record.
    kind : {"text", "bytes", "number"}
        Explicit interpretation of the member.
    width : int, optional
        Number of character cells for ``text`` members.
    shape : tuple of int, optional
        Exact cell shape for ``bytes`` members.
    dtype : numpy.dtype, optional
        Storage dtype for ``number`` members.  When omitted it is taken from
        the physical compound dtype.
    """

    name: str
    offset: int
    kind: str = "number"
    width: int | None = None
    shape: tuple[int, ...] | None = None
    dtype: Any | None = field(default=None, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "name", str(self.name))
        object.__setattr__(self, "offset", int(self.offset))
        kind = _normalize_kind(self.kind)
        object.__setattr__(self, "kind", kind)
        if self.offset < 0:
            raise ValueError(f"member {self.name!r} has negative offset")
        if kind == "text":
            if self.width is None:
                raise ValueError(f"text member {self.name!r} requires a width")
            width = int(self.width)
            if width <= 0:
                raise ValueError(f"text member {self.name!r} has invalid width")
            object.__setattr__(self, "width", width)
            object.__setattr__(self, "shape", None)
        elif kind == "bytes":
            object.__setattr__(self, "shape", _as_shape(self.shape))
            object.__setattr__(self, "width", None)
        else:
            if self.width is not None or self.shape is not None:
                raise ValueError(
                    f"number member {self.name!r} cannot declare width/shape"
                )
            if self.dtype is not None:
                object.__setattr__(self, "dtype", np.dtype(self.dtype))

    @property
    def cell_count(self) -> int:
        """Number of one byte cells occupied by this member."""
        if self.kind == "text":
            return self.width
        if self.kind == "bytes":
            return int(np.prod(self.shape))
        return np.dtype(self.dtype).itemsize

    @property
    def itemsize(self) -> int:
        return self.cell_count

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompoundMember:
        data = dict(data)
        kind = data.get("kind")
        if kind is None:
            # Accept explicit boolean flags as an alternative spelling.
            if data.get("text") or data.get("string"):
                kind = "text"
            elif data.get("bytes") or data.get("raw"):
                kind = "bytes"
            else:
                kind = "number"
        width = data.get("width", data.get("length"))
        shape = data.get("shape")
        if kind and _normalize_kind(kind) == "text" and width is None:
            width = data.get("size")
        if kind and _normalize_kind(kind) == "bytes" and shape is None:
            shape = data.get("dims")
        return cls(
            name=data["name"],
            offset=data.get("offset", 0),
            kind=kind,
            width=width,
            shape=shape,
            dtype=data.get("dtype"),
        )

    def to_dict(self) -> dict:
        out = {"name": self.name, "offset": self.offset, "kind": self.kind}
        if self.kind == "text":
            out["width"] = self.width
        elif self.kind == "bytes":
            out["shape"] = list(self.shape)
        elif self.dtype is not None:
            out["dtype"] = self.dtype.str
        return out

    def view_dtype(self, physical_dtype: np.dtype | None = None) -> np.dtype:
        """Return the dtype used for this member in the read view."""
        if self.kind == "text":
            return np.dtype(f"S{self.width}")
        if self.kind == "bytes":
            return np.dtype(("S1", self.shape))
        if physical_dtype is not None and self.name in physical_dtype.fields:
            return physical_dtype.fields[self.name][0]
        if self.dtype is not None:
            return self.dtype
        raise ValueError(
            f"number member {self.name!r} has no dtype in the layout and no "
            "physical dtype was supplied"
        )

    def physical_dtype(self) -> np.dtype:
        """Return the physical storage dtype this member declares."""
        if self.kind == "text":
            return np.dtype(("S1", (self.width,)))
        if self.kind == "bytes":
            return np.dtype(("S1", self.shape))
        if self.dtype is None:
            raise ValueError(
                f"number member {self.name!r} requires a dtype to create storage"
            )
        return self.dtype


@dataclass(frozen=True)
class CompoundLayout:
    """An explicit, persistable interpretation of a compound record.

    The layout keeps the member order as declared, together with exact byte
    offsets and the total record size.  It is deliberately independent of the
    HDF5 type short name and of the array length.

    Parameters
    ----------
    members : sequence of CompoundMember
        Members in their original order.
    itemsize : int
        Total number of bytes in one record, including any padding.
    """

    members: tuple[CompoundMember, ...]
    itemsize: int
    version: int = 1

    def __post_init__(self):
        members = tuple(
            m if isinstance(m, CompoundMember) else CompoundMember.from_dict(m)
            for m in self.members
        )
        object.__setattr__(self, "members", members)
        object.__setattr__(self, "itemsize", int(self.itemsize))
        if self.itemsize <= 0:
            raise ValueError("compound layout itemsize must be positive")
        names = [m.name for m in members]
        if len(set(names)) != len(names):
            raise ValueError("compound layout member names must be unique")
        last_end = -1
        for m in members:
            end = m.offset + m.itemsize
            if end > self.itemsize:
                raise ValueError(
                    f"member {m.name!r} ends at byte {end}, beyond the declared "
                    f"record size {self.itemsize}"
                )
            if m.offset < last_end:
                raise ValueError(
                    "compound layout members must be declared in offset order "
                    "and must not overlap"
                )
            last_end = m.offset + m.itemsize

    def __len__(self) -> int:
        return len(self.members)

    def __iter__(self):
        return iter(self.members)

    def __getitem__(self, name: str) -> CompoundMember:
        for m in self.members:
            if m.name == name:
                return m
        raise KeyError(name)

    def member(self, name: str) -> CompoundMember:
        return self[name]

    def kind(self, name: str) -> str:
        return self[name].kind

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(m.name for m in self.members)

    @property
    def text_members(self) -> tuple[CompoundMember, ...]:
        return tuple(m for m in self.members if m.kind == "text")

    @property
    def byte_members(self) -> tuple[CompoundMember, ...]:
        return tuple(m for m in self.members if m.kind == "bytes")

    @property
    def number_members(self) -> tuple[CompoundMember, ...]:
        return tuple(m for m in self.members if m.kind == "number")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompoundLayout:
        if isinstance(data, cls):
            return data
        members = data.get("members")
        if members is None:
            raise ValueError("compound layout requires a 'members' entry")
        itemsize = data.get("itemsize")
        if itemsize is None:
            itemsize = max(
                (
                    int(m.get("offset", 0))
                    + (
                        int(m.get("width", m.get("length", 0)))
                        if _normalize_kind(m.get("kind", "number")) == "text"
                        else 1
                    )
                    for m in members
                ),
                default=0,
            )
        return cls(members=members, itemsize=itemsize, version=data.get("version", 1))

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "itemsize": self.itemsize,
            "members": [m.to_dict() for m in self.members],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, value: str) -> CompoundLayout:
        if isinstance(value, bytes):
            value = value.decode("ascii")
        return cls.from_dict(json.loads(value))

    def view_dtype(self, physical_dtype: np.dtype | None = None) -> np.dtype:
        """Build the exact read-view dtype for this layout.

        Offsets and the record itemsize are passed through unchanged, so a
        record keeps its original stride.
        """
        if physical_dtype is not None:
            physical_dtype = np.dtype(physical_dtype)
        return np.dtype(
            {
                "names": [m.name for m in self.members],
                "formats": [m.view_dtype(physical_dtype) for m in self.members],
                "offsets": [m.offset for m in self.members],
                "itemsize": self.itemsize,
            }
        )

    def storage_dtype(
        self, physical_dtype: Any | None = None, data: Any = None
    ) -> np.dtype:
        """Return the physical dtype to store, filling in number dtypes."""
        if physical_dtype is not None:
            dtype = np.dtype(physical_dtype)
            self.validate(dtype)
            return dtype
        data = None if data is None else np.asanyarray(data)
        formats = []
        for m in self.members:
            if m.kind == "number" and m.dtype is None:
                if (
                    data is not None
                    and data.dtype.names
                    and m.name in data.dtype.fields
                ):
                    fmt = data.dtype.fields[m.name][0]
                else:
                    raise ValueError(
                        f"number member {m.name!r} requires a dtype when no "
                        "physical dtype is given"
                    )
                formats.append(fmt)
            else:
                formats.append(m.physical_dtype())
        return np.dtype(
            {
                "names": [m.name for m in self.members],
                "formats": formats,
                "offsets": [m.offset for m in self.members],
                "itemsize": self.itemsize,
            }
        )

    def validate(self, physical_dtype: Any) -> np.dtype:
        """Check this layout against a physical compound dtype.

        Both offsets and the record itemsize must match exactly.  The member
        roles themselves come from the layout, never from the dtype.
        """
        dtype = np.dtype(physical_dtype)
        if dtype.names is None:
            raise ValueError("compound layout requires a structured dtype")
        if dtype.itemsize != self.itemsize:
            raise ValueError(
                f"compound layout record size {self.itemsize} does not match "
                f"physical dtype itemsize {dtype.itemsize}"
            )
        for m in self.members:
            if m.name not in dtype.fields:
                raise ValueError(
                    f"compound layout member {m.name!r} is not present in the "
                    f"physical dtype {dtype}"
                )
            fmt, offset = dtype.fields[m.name]
            if offset != m.offset:
                raise ValueError(
                    f"compound layout member {m.name!r} is at offset {m.offset} "
                    f"but the physical dtype stores it at offset {offset}"
                )
            if m.kind in ("text", "bytes"):
                if fmt.itemsize != m.itemsize:
                    raise ValueError(
                        f"compound layout member {m.name!r} occupies "
                        f"{m.itemsize} byte cells but the physical dtype field "
                        f"occupies {fmt.itemsize}"
                    )
            else:
                phys = np.dtype(m.dtype) if m.dtype is not None else fmt
                if phys.itemsize != fmt.itemsize:
                    raise ValueError(
                        f"compound layout number member {m.name!r} has itemsize "
                        f"{phys.itemsize}, physical dtype has {fmt.itemsize}"
                    )
        return dtype

    def encode(self) -> np.ndarray:
        """Encode this layout as a fixed length ASCII attribute value."""
        text = self.to_json().encode("ascii")
        return np.array(text, dtype=f"S{len(text)}")

    @classmethod
    def decode(cls, value: Any) -> CompoundLayout:
        if isinstance(value, np.ndarray):
            if value.shape == ():
                value = value[()]
            elif value.size == 1:
                value = value.flat[0]
        if isinstance(value, np.bytes_):
            value = bytes(value)
        if isinstance(value, bytes):
            value = value.decode("ascii")
        return cls.from_json(value)


def _coerce_layout(layout: Any) -> CompoundLayout | None:
    if layout is None:
        return None
    if isinstance(layout, CompoundLayout):
        return layout
    if isinstance(layout, Mapping):
        return CompoundLayout.from_dict(layout)
    raise TypeError(
        "compound_layout must be a CompoundLayout or a mapping describing one"
    )


def _layout_from_attrs(attrs, name: str = COMPOUND_LAYOUT_ATTR):
    if name not in attrs:
        return None
    return CompoundLayout.decode(attrs[name])


def _layout_to_attrs(attrs, layout: CompoundLayout, name: str = COMPOUND_LAYOUT_ATTR):
    if layout is None:
        if name in attrs:
            del attrs[name]
        return
    attrs[name] = layout.encode()


def to_storage(data: Any, layout: CompoundLayout, physical_dtype: Any) -> np.ndarray:
    """Convert read-view data and physical data into physical storage form."""
    dtype = layout.validate(physical_dtype)
    arr = np.asanyarray(data)
    if arr.dtype == dtype:
        return arr
    if arr.dtype.names is None:
        raise ValueError("compound data must be a structured array with named members")
    try:
        return arr.view(dtype)
    except (TypeError, ValueError):
        pass

    # Fall back to a member-by-member conversion.  This matters when callers
    # hand in Python values rather than an array with the exact view dtype.
    out = np.zeros(arr.shape, dtype=dtype)
    for m in layout.members:
        if m.name not in arr.dtype.names:
            raise ValueError(f"data is missing compound member {m.name!r}")
        values = np.asanyarray(arr[m.name])
        if m.kind == "text":
            target = np.dtype(("S1", (m.width,)))
            values = np.asarray(values, dtype=f"S{m.width}")
            values = values.view(target)
        elif m.kind == "bytes":
            values = np.asarray(values, dtype="S1").reshape(
                values.shape[: -len(m.shape)] + m.shape
            )
        out[m.name] = values
    return out


def storage_to_view(
    data: Any, layout: CompoundLayout, physical_dtype: Any
) -> np.ndarray:
    """Reinterpret physical data using the layout's read view."""
    dtype = layout.validate(physical_dtype)
    arr = np.asanyarray(data)
    view = layout.view_dtype(dtype)
    return arr.view(view)


# Friendly aliases for the names used in different API descriptions.
CompoundManifest = CompoundLayout
CompoundSchema = CompoundLayout
CompoundApproval = CompoundLayout
CompoundLayoutMember = CompoundMember

__all__ = [
    "COMPOUND_LAYOUT_ATTR",
    "CompoundLayout",
    "CompoundLayoutMember",
    "CompoundManifest",
    "CompoundMember",
    "CompoundSchema",
    "CompoundApproval",
]
