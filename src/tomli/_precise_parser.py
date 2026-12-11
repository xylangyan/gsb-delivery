# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2021 Taneli Hukkinen
# Licensed to PSF under a Contributor Agreement.

"""Opt-in TOML reader that preserves attosecond date-times and byte spans.

``tomli.loads`` keeps its documented behavior and returns ``datetime``
objects. This module exposes :class:`PreciseDateTime` values and the exact
source location of every value. Quoted strings are always strings: a quoted
value that merely looks like a timestamp is never promoted to a date-time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import IO, Any

from . import _parser
from ._precise import (
    SourceMap,
    SourceSpan,
    parse_precise_datetime,
    parse_precise_localtime,
)
from ._types import ParseDateTime, ParseFloat, ParseLocalTime


@dataclass(frozen=True)
class LocatedValue:
    """A parsed value and the exact source span of its token."""

    value: Any
    span: SourceSpan
    key_span: SourceSpan | None = None


@dataclass(frozen=True)
class PreciseDocument:
    """The result of :func:`loads_precise`."""

    data: dict[str, Any]
    source: SourceMap
    locations: dict[tuple[Any, ...], LocatedValue] = field(default_factory=dict)

    def get_location(self, *path: Any) -> LocatedValue:
        """Return the entry at a path of mapping keys and sequence indices."""
        key = tuple(path)
        try:
            return self.locations[key]
        except KeyError:
            pass
        normalized: list[Any] = []
        node: Any = self.data
        for part in key:
            if isinstance(node, list):
                index = int(part)
                normalized.append(index)
                node = node[index]
            else:
                stem = str(part)
                normalized.append(stem)
                node = node[stem]
        try:
            return self.locations[tuple(normalized)]
        except KeyError as exc:
            raise KeyError(tuple(normalized)) from exc

    def find(self, *path: Any) -> LocatedValue:
        """Alias for :meth:`get_location`."""
        return self.get_location(*path)

    def token(self, *path: Any) -> str:
        """Return the exact source token at a path."""
        located = self.get_location(*path)
        return self.source.normalized[located.span.start : located.span.end]

    def byte_slice(self, *path: Any) -> bytes:
        """Return the exact original UTF-8 bytes of a value token."""
        located = self.get_location(*path)
        span = located.span
        return self.source.original.encode("utf-8")[
            span.start_byte : span.end_byte
        ]

    def path_of(self, value: Any) -> tuple[Any, ...]:
        """Find the path of a value by identity, for locating array elements."""
        found = self._path_of(value, self.data, ())
        if found is None:
            raise LookupError("value is not part of this document")
        return found

    def location_of(self, value: Any) -> LocatedValue:
        """Return the location of a value by identity."""
        return self.get_location(*self.path_of(value))

    def _path_of(
        self, target: Any, node: Any, prefix: tuple[Any, ...]
    ) -> tuple[Any, ...] | None:
        if node is target:
            return prefix
        if isinstance(node, dict):
            for key, child in node.items():
                found = self._path_of(target, child, prefix + (key,))
                if found is not None:
                    return found
        elif isinstance(node, list):
            for index, child in enumerate(node):
                found = self._path_of(target, child, prefix + (index,))
                if found is not None:
                    return found
        return None


class _LocationContext:
    """Collect value spans against the containers that own them."""

    parse_datetime: ParseDateTime | None = None
    parse_localtime: ParseLocalTime | None = None

    def __init__(self) -> None:
        self._value_spans: dict[tuple[int, str] | tuple[int, int], tuple[int, int]] = {}
        self._key_spans: dict[tuple[int, str], tuple[int, int]] = {}
        self._container_spans: dict[int, tuple[int, int]] = {}
        self._deferred_spans: dict[int, tuple[int, int]] = {}

    def register_span(self, value: Any, start: int, end: int) -> None:
        self._container_spans[id(value)] = (start, end)

    def record_element(
        self, array: list[Any], index: int, value: Any, start: int, end: int
    ) -> None:
        self._value_spans[(id(array), index)] = (start, end)
        if isinstance(value, (dict, list)):
            self._container_spans[id(value)] = (start, end)
        elif hasattr(value, "with_span"):
            self._deferred_spans[id(value)] = (start, end)

    def register_table(self, table: dict[str, Any], start: int, end: int) -> None:
        self._container_spans[id(table)] = (start, end)

    def register_value(
        self,
        container: dict[str, Any],
        key: str,
        value: Any,
        key_span: tuple[int, int],
        value_span: tuple[int, int],
    ) -> None:
        self._key_spans[(id(container), key)] = key_span
        self._value_spans[(id(container), key)] = value_span
        if isinstance(value, (dict, list)):
            self._container_spans[id(value)] = value_span
        elif hasattr(value, "with_span"):
            self._deferred_spans[id(value)] = value_span


def _apply_deferred_spans(
    ctx: _LocationContext, source: SourceMap, root: dict[str, Any]
) -> None:
    """Attach source spans to parsed timestamp values, in place.

    Timestamp classes are immutable, so replacement is done through their
    owning container. Large documents are still traversed once only.
    """
    if not ctx._deferred_spans:
        return

    def locate(child: Any) -> Any:
        bounds = ctx._deferred_spans.get(id(child))
        if bounds is not None and hasattr(child, "with_span"):
            return child.with_span(source.span(*bounds))
        return child

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            for key, child in list(node.items()):
                node[key] = locate(child)
                visit(node[key])
        elif isinstance(node, list):
            for index, child in enumerate(node):
                node[index] = locate(child)
                visit(node[index])

    visit(root)


def _build_locations(
    ctx: _LocationContext, source: SourceMap, root: dict[str, Any]
) -> dict[tuple[Any, ...], LocatedValue]:
    locations: dict[tuple[Any, ...], LocatedValue] = {}

    def visit(node: Any, path: tuple[Any, ...], parent: Any, key: Any) -> None:
        value_bounds: tuple[int, int] | None = None
        key_bounds: tuple[int, int] | None = None
        if isinstance(parent, dict):
            value_bounds = ctx._value_spans.get((id(parent), key))
            key_bounds = ctx._key_spans.get((id(parent), key))
        elif isinstance(parent, list):
            value_bounds = ctx._value_spans.get((id(parent), key))
        if value_bounds is None:
            value_bounds = ctx._container_spans.get(id(node))
        if value_bounds is not None:
            locations[path] = LocatedValue(
                value=node,
                span=source.span(*value_bounds),
                key_span=source.span(*key_bounds) if key_bounds else None,
            )
        if isinstance(node, dict):
            for child_key, child in node.items():
                visit(child, path + (child_key,), node, child_key)
        elif isinstance(node, list):
            for index, child in enumerate(node):
                visit(child, path + (index,), node, index)

    visit(root, (), None, None)
    return locations


class TimestampHooks(_LocationContext):
    """A minimal context used by the public ``parse_datetime`` hook."""

    def __init__(
        self,
        parse_datetime: ParseDateTime | None,
        parse_localtime: ParseLocalTime | None,
    ) -> None:
        super().__init__()
        self.parse_datetime = parse_datetime
        self.parse_localtime = parse_localtime


def loads_precise(
    __s: str,
    *,
    parse_float: ParseFloat = float,
    parse_datetime: ParseDateTime | None = parse_precise_datetime,
    parse_localtime: ParseLocalTime | None = parse_precise_localtime,
) -> PreciseDocument:
    """Parse TOML while retaining exact timestamps and source positions.

    Validity is half-open: a window ``[start, end)`` includes ``start`` and
    excludes ``end``. Fractional seconds keep up to eighteen digits, so a
    value that ordinary reading rounds to the same microsecond remains
    distinguishable here.
    """
    try:
        source = SourceMap(__s)
    except (AttributeError, TypeError):
        raise TypeError(
            f"Expected str object, not '{type(__s).__qualname__}'"
        ) from None
    ctx = _LocationContext()
    ctx.parse_datetime = parse_datetime
    ctx.parse_localtime = parse_localtime
    try:
        out = _parser._loads(
            __s,
            parse_float=parse_float,
            parse_datetime=parse_datetime,
            parse_localtime=parse_localtime,
            ctx=ctx,
        )
    except (AttributeError, TypeError):
        raise
    _apply_deferred_spans(ctx, source, out.data.dict)
    locations = _build_locations(ctx, source, out.data.dict)
    return PreciseDocument(data=out.data.dict, source=source, locations=locations)


def load_precise(
    __fp: IO[bytes],
    *,
    parse_float: ParseFloat = float,
    parse_datetime: ParseDateTime | None = parse_precise_datetime,
    parse_localtime: ParseLocalTime | None = parse_precise_localtime,
) -> PreciseDocument:
    """Parse TOML from a binary file object, retaining exact positions."""
    b = __fp.read()
    try:
        s = b.decode()
    except AttributeError:
        raise TypeError(
            "File must be opened in binary mode, e.g. use `open('foo.toml', 'rb')`"
        ) from None
    return loads_precise(
        s,
        parse_float=parse_float,
        parse_datetime=parse_datetime,
        parse_localtime=parse_localtime,
    )
