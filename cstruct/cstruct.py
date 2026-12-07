#!/usr/bin/env python
# Copyright (c) 2013-2025 Andrea Bonomi <andrea.bonomi@gmail.com>
#
# Published under the terms of the MIT license.
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to
# deal in the Software without restriction, including without limitation the
# rights to use, copy, modify, merge, publish, distribute, sublicense, and/or
# sell copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.  IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
# FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
# IN THE SOFTWARE.
#

import re
import struct
from typing import Any, List, Optional, Tuple

from .abstract import AbstractCStruct
from .base import CHAR_ZERO
from .field import FieldType, align, calculate_padding


class CStructArray(List[Any]):
    """
    List of struct/union values whose length can change at runtime.

    Mutations notify the owner so that a sibling count field (for example
    ``uint8_t count; struct Item items[self.count];``) and the field length
    stay in sync with the actual layout.

    The list stores value objects, not copies at fixed offsets. A value
    obtained before an insertion/removal keeps referring to the same logical
    slot, while a removed value is detached and can no longer change the
    owner.
    """

    def __init__(self, values: List[Any], name: str, parent: "CStruct", notify: bool = True) -> None:
        super().__init__(values)
        self.name = name
        self.parent = parent
        self.notify = notify

    def _coerce(self, value: Any) -> Any:
        return self.parent._coerce_array_item(self.name, value)

    def _changed(self) -> None:
        if self.notify:
            self.parent._on_array_change(self.name)

    def __setitem__(self, key: Any, value: Any) -> None:
        if isinstance(key, slice):
            super().__setitem__(key, [self._coerce(x) for x in value])
        else:
            super().__setitem__(key, self._coerce(value))
        self._changed()

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        self._changed()

    def append(self, value: Any) -> None:
        super().append(self._coerce(value))
        self._changed()

    def extend(self, values: Any) -> None:
        super().extend([self._coerce(x) for x in values])
        self._changed()

    def insert(self, index: int, value: Any) -> None:
        super().insert(index, self._coerce(value))
        self._changed()

    def pop(self, index: int = -1) -> Any:
        value = super().pop(index)
        self._changed()
        return value

    def remove(self, value: Any) -> None:
        super().remove(value)
        self._changed()

    def clear(self) -> None:
        super().clear()
        self._changed()

    def __iadd__(self, values: Any) -> "CStructArray":
        self.extend(values)
        return self


class UnionArrayView(list):
    """
    Live view over an array member of a union.

    Elements are read from, and written to, the union storage on every access,
    so all union members keep aliasing the same bytes.
    """

    def __init__(self, parent: "CStruct", name: str) -> None:
        super().__init__()
        self.parent = parent
        self.name = name

    def _field_type(self) -> FieldType:
        return self.parent.__fields_types__[self.name]

    def _values(self) -> List[Any]:
        field_type = self._field_type()
        return list(struct.unpack_from(field_type.fmt, self.parent._storage, field_type.offset))

    def _single_format(self) -> str:
        field_type = self._field_type()
        if self.parent.__byte_order__ is not None and field_type.native_format:
            return self.parent.__byte_order__ + field_type.native_format
        return field_type.native_format

    def __len__(self) -> int:
        return len(self._values())

    def __getitem__(self, index: Any) -> Any:
        return self._values()[index]

    def __iter__(self):
        return iter(self._values())

    def __eq__(self, other: Any) -> bool:
        values = self._values()
        if isinstance(other, (bytes, bytearray, tuple, list)):
            return values == list(other)
        return False

    def __repr__(self) -> str:
        return repr(self._values())

    def __bytes__(self) -> bytes:
        return bytes(self._values())

    def __setitem__(self, index: Any, value: Any) -> None:
        field_type = self._field_type()
        fmt = self._single_format()
        size = struct.calcsize(fmt)
        if isinstance(index, slice):
            for j, item in enumerate(value):
                addr = field_type.offset + size * j
                self.parent._storage[addr : addr + size] = struct.pack(fmt, item)
        else:
            addr = field_type.offset + size * index
            self.parent._storage[addr : addr + size] = struct.pack(fmt, value)

    def __delitem__(self, index: Any) -> None:
        raise TypeError("union array length is fixed")


class CStruct(AbstractCStruct):
    """
    Convert C struct definitions into Python classes.

    Attributes:
        __struct__ (str): definition of the struct (or union) in C syntax
        __byte_order__ (str): byte order, valid values are LITTLE_ENDIAN, BIG_ENDIAN, NATIVE_ORDER
        __is_union__ (bool): True for union definitions, False for struct definitions
        __size__ (int): size of the structure in bytes (flexible array member size is omitted)
        __fields__ (list): list of structure fields
        __fields_types__ (dict): dictionary mapping field names to types
    """

    def __init__(self, buffer: Optional[bytes] = None, flexible_array_length: Optional[int] = None, **kargs: Any) -> None:
        object.__setattr__(self, "_storage", None)
        super().__init__(buffer, flexible_array_length, **kargs)

    def __getattr__(self, attr: str) -> Any:
        field_type = self.__dict__.get("__fields_types__", {}).get(attr)
        storage = self.__dict__.get("_storage")
        if field_type is None or not self.__is_union__ or storage is None:
            raise AttributeError(f"`{attr}` not found")
        if field_type.is_array:
            return UnionArrayView(self, attr)
        if field_type.is_struct or field_type.is_union:
            instance = field_type.ref()
            instance.unpack_from(bytes(storage), field_type.offset)
            return instance
        return field_type.unpack_from(storage, field_type.offset)

    def __setattr__(self, attr: str, value: Any) -> None:
        field_type = self.__dict__.get("__fields_types__", {}).get(attr)
        if field_type is not None and self.__is_union__ and self.__dict__.get("_storage") is not None:
            self._write_union_field(field_type, value)
        elif field_type is not None and self._is_dynamic_field(field_type):
            items = [self._coerce_array_item(attr, item) for item in value]
            object.__setattr__(self, attr, CStructArray(items, attr, self, notify=False))
            self._on_array_change(attr)
        else:
            object.__setattr__(self, attr, value)

    def _write_union_field(self, field_type: FieldType, value: Any) -> None:
        "Write a union member into the shared union storage"
        if field_type.is_struct or field_type.is_union:
            data = value.pack() if hasattr(value, "pack") else bytes(value)
            self._storage[field_type.offset : field_type.offset + len(data)] = data
        elif field_type.is_array:
            data = field_type.pack(list(value))
            self._storage[field_type.offset : field_type.offset + len(data)] = data
        else:
            data = field_type.pack(value)
            self._storage[field_type.offset : field_type.offset + len(data)] = data

    def _is_declared_array(self, field_type: FieldType) -> bool:
        "True when the field was declared with ``[...]``, regardless of its current length"
        return field_type.vlen_expr is not None or field_type.flexible_array or field_type.vlen != 1

    def _is_dynamic_field(self, field_type: FieldType) -> bool:
        "True for a struct/union array whose length is part of the runtime layout"
        if not (field_type.is_struct or field_type.is_union) or not self._is_declared_array(field_type):
            return False
        return field_type.flexible_array or self._is_runtime_expression(field_type.vlen_expr)

    def _is_runtime_expression(self, expression: Optional[str]) -> bool:
        return bool(expression and "self" in expression)

    def _coerce_array_item(self, name: str, value: Any) -> Any:
        field_type = self.__fields_types__[name]
        if field_type.is_struct or field_type.is_union:
            # Keep compatible values, so a reference obtained from this
            # structure stays live after it is appended or reinserted.
            if isinstance(value, AbstractCStruct):
                return value
            if isinstance(value, dict):
                return field_type.ref(**value)
            if isinstance(value, int):
                # A scalar value is assigned to the first member, which is the
                # natural way to append a union value such as Reading(0x2310).
                first_field = field_type.ref.__fields__[0]
                first_type = field_type.ref.__fields_types__[first_field]
                if first_type.is_native and not first_type.is_array:
                    return field_type.ref(**{first_field: value})
                return field_type.ref()
            if isinstance(value, (bytes, bytearray)):
                return field_type.ref(bytes(value))
            return field_type.ref()
        return value

    def _array_length(self, name: str, field_type: FieldType) -> int:
        values = self.__dict__.get(name)
        if self._is_dynamic_field(field_type) and isinstance(values, (CStructArray, list)):
            return len(values)
        try:
            return field_type.vlen
        except Exception:
            # A runtime length expression such as self.count may not be
            # available yet while default memory is being created.
            return 0

    def _field_size(self, name: str, field_type: FieldType) -> int:
        if field_type.is_struct or field_type.is_union:
            return self._array_length(name, field_type) * field_type.ref.sizeof()
        if field_type.vlen == 0:
            return 0
        return struct.calcsize(field_type.fmt)

    def _field_padding(self, field_type: FieldType, offset: int) -> int:
        if align(field_type.byte_order) and field_type.c_type != "char":
            return calculate_padding(field_type.byte_order, field_type.alignment, offset)
        return 0

    def _field_starts(self) -> List[Tuple[str, FieldType, int, int]]:
        "Return (name, field_type, offset, size) for the current runtime layout"
        result: List[Tuple[str, FieldType, int, int]] = []
        offset = 0
        for name, field_type in self.__fields_types__.items():
            if self.__is_union__:  # all union members start at offset 0
                result.append((name, field_type, 0, self._field_size(name, field_type)))
                continue
            offset += self._field_padding(field_type, offset)
            size = self._field_size(name, field_type)
            result.append((name, field_type, offset, size))
            offset += size
        return result

    def _refresh_offsets(self) -> None:
        "Update the instance field offsets from the current runtime layout"
        for _, field_type, offset, _ in self._field_starts():
            field_type.offset = offset

    def _on_array_change(self, name: str) -> None:
        """
        Keep the field length and its count field in sync with the list.
        """
        field_type = self.__fields_types__[name]
        values = self.__dict__.get(name)
        if not isinstance(values, (CStructArray, list)):
            return
        length = len(values)
        # The array is authoritative, so future layout calculations use its
        # actual length instead of re-evaluating the original expression.
        field_type.vlen_ex = length
        for count_name in self._count_fields(field_type.vlen_expr):
            count_type = self.__fields_types__.get(count_name)
            if count_type is not None and count_type.is_native and not count_type.is_array:
                object.__setattr__(self, count_name, length)
        self._refresh_offsets()

    def _count_fields(self, expression: Optional[str]) -> List[str]:
        "Return the names of the fields used by a length expression"
        if not expression:
            return []
        result = re.findall(r"self\s*\.\s*([A-Za-z_]\w*)", expression)
        if not result:
            token = expression.strip()
            if token in self.__fields_types__:
                result.append(token)
        return result

    def unpack_from(self, buffer: Optional[bytes], offset: int = 0, flexible_array_length: Optional[int] = None) -> bool:
        """
        Unpack bytes containing packed C structure data

        Args:
            buffer: bytes to be unpacked
            offset: optional buffer offset
            flexible_array_length: optional flexible array length (number of elements)
        """
        self.set_flexible_array_length(flexible_array_length)
        if buffer is None:
            buffer = CHAR_ZERO * self.size
        if self.__is_union__:
            raw = bytes(buffer[offset : offset + self.size])
            object.__setattr__(self, "_storage", bytearray(raw))
            self._refresh_offsets()
            return True
        for name, field_type in self.__fields_types__.items():
            # Recalculate the layout after each field: a count read above can
            # change the size and position of the following fields.
            starts = {field_name: (field, offset, size) for field_name, field, offset, size in self._field_starts()}
            _, field_offset, _ = starts[name]
            field_type.offset = field_offset
            if field_type.is_struct or field_type.is_union:
                if not self._is_declared_array(field_type):
                    value: Any = field_type.ref()
                    value.unpack_from(buffer, offset + field_offset)
                else:
                    items = []
                    for j in range(field_type.vlen):
                        item = field_type.ref()
                        item.unpack_from(buffer, offset + field_offset + j * field_type.ref.sizeof())
                        items.append(item)
                    value = CStructArray(items, name, self, notify=False)
                    value.notify = self._is_dynamic_field(field_type)
                object.__setattr__(self, name, value)
            else:
                object.__setattr__(self, name, field_type.unpack_from(buffer, offset))
        self._refresh_offsets()
        return True

    def pack(self) -> bytes:
        """
        Pack the structure data into bytes

        Returns:
            bytes: The packed structure
        """
        if self.__is_union__:
            storage = self.__dict__.get("_storage")
            return bytes(storage) if storage is not None else CHAR_ZERO * self.size

        result: List[bytes] = []
        cursor = 0
        for name, field_type, field_offset, field_size in self._field_starts():
            result.append(CHAR_ZERO * (field_offset - cursor))
            if field_type.is_struct or field_type.is_union:
                value = self.__dict__.get(name)
                if not self._is_declared_array(field_type):
                    data = (value if value is not None else field_type.ref()).pack()
                    result.append(data)
                else:
                    values = value if value is not None else []
                    for j in range(self._array_length(name, field_type)):
                        data = (values[j] if j < len(values) else field_type.ref()).pack()
                        result.append(data)
            else:
                data = self.__dict__.get(name)
                if data is None:
                    data = self._default_native_value(field_type)
                result.append(field_type.pack(data))
            cursor = field_offset + field_size
        return bytes().join(result)

    def _default_native_value(self, field_type: FieldType) -> Any:
        fmt = field_type.fmt
        value = struct.unpack(fmt, CHAR_ZERO * struct.calcsize(fmt))
        return list(value) if field_type.is_array else value[0]

    @property
    def size(self) -> int:
        "Actual structure size (in bytes)"
        if not self.__fields_types__:
            return 0
        if self.__is_union__:
            return max(self._field_size(name, field_type) for name, field_type in self.__fields_types__.items())
        fields = self._field_starts()
        end = fields[-1][2] + fields[-1][3]
        return end + calculate_padding(self.__byte_order__, self.__alignment__, end)

    def set_flexible_array_length(self, flexible_array_length: Optional[int]) -> None:
        """
        Set flexible array length (i.e. number of elements)

        Args:
            flexible_array_length: flexible array length
        """
        if flexible_array_length is None:
            return
        for name, field_type in self.__fields_types__.items():
            if field_type.flexible_array:
                values = self.__dict__.get(name)
                items = list(values) if isinstance(values, list) else []
                while len(items) < flexible_array_length:
                    items.append(self._coerce_array_item(name, None))
                del items[flexible_array_length:]
                object.__setattr__(self, name, CStructArray(items, name, self, notify=False))
                field_type.vlen_ex = len(items)
                break
