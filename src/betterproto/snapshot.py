"""
Dictionary snapshot export for :class:`betterproto.Message` trees.

This module adds an opt-in "pick order" (取件单) entry point on top of the
existing :meth:`betterproto.Message.to_pydict` export.  A pick order names a
number of real navigation paths (Python field names, map keys and list
indices) together with the same ``casing`` and ``include_default_values``
options supported by :meth:`~betterproto.Message.to_pydict`.

The exported data is built from the native ``to_pydict`` field values and
default handling, but the snapshot layer additionally guarantees:

* every returned container is a detached plain ``dict``/``list`` graph, so
  later mutation of the source message cannot change an issued snapshot and
  mutating a returned dictionary cannot reach the message;
* within one pick order, two positions that select the very same actual
  sub-message with the same options share one dictionary node (identity is
  preserved for annotating a single node);
* value-equal but distinct objects produce distinct dictionaries, and the same
  object exported with different options produces separate dictionaries;
* sharing is scoped to a single order, so readers of different orders can never
  influence each other;
* only the selected nodes (and their native ``to_pydict`` expansion) are
  exposed -- unselected branches of the message are never expanded.

Only plain :class:`~betterproto.Message` instances, ordinary acyclic lists and
dictionaries are supported, as stated for this entry point.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from .casing import (
    camel_case,
    pascal_case,
    snake_case,
)


# A path segment is a real message field name (str), a map key (str/int/bool/
# ...) or a list index (int).
Segment = Union[str, int, bool]
PathSpec = Union[str, Sequence[Segment], Segment]
CasingOption = Union[Callable[[str], str], str, None]

_CASING_ALIASES: Dict[str, Callable[[str], str]] = {
    "camel": camel_case,
    "camelcase": camel_case,
    "camel_case": camel_case,
    "lower_camel": camel_case,
    "lowercamel": camel_case,
    "snake": snake_case,
    "snakecase": snake_case,
    "snake_case": snake_case,
    "pascal": pascal_case,
    "pascalcase": pascal_case,
    "pascal_case": pascal_case,
}

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SnapshotError(Exception):
    """Base class for errors raised while building a dictionary snapshot."""


class SnapshotPathError(SnapshotError):
    """A pick path cannot be resolved against the message tree."""

    def __init__(
        self,
        path: Sequence[Segment],
        segment: Any = None,
        reason: str = "",
        cause: Optional[BaseException] = None,
    ) -> None:
        self.path: Tuple[Segment, ...] = tuple(path)
        self.segment = segment
        self.reason = reason
        message = f"Cannot resolve pick path {format_path(self.path)!r}"
        if segment is not None:
            message += f" at segment {segment!r}"
        if reason:
            message += f": {reason}"
        super().__init__(message)
        if cause is not None:
            self.__cause__ = cause


def coerce_casing(casing: CasingOption) -> Callable[[str], str]:
    """Normalize a ``casing`` option to the one-argument name function used by
    :meth:`Message.to_pydict`."""
    if casing is None:
        return camel_case
    if callable(casing):
        return casing
    if isinstance(casing, str):
        key = casing.strip().lower().replace("-", "_")
        try:
            return _CASING_ALIASES[key]
        except KeyError:
            supported = ", ".join(sorted(_CASING_ALIASES))
            raise SnapshotError(
                f"Unsupported casing option {casing!r}; expected one of "
                f"{supported} or a callable name-mapping function."
            ) from None
    raise SnapshotError(
        f"Invalid casing option {casing!r}; expected a Casing export function, "
        "a casing name string or None."
    )


def parse_path(text: str) -> Tuple[Segment, ...]:
    """Parse the small path notation used by pick specs.

    Supported forms::

        by_station["P"]
        checked[0]
        station['P']
        outer.inner[3]["key"]
        bare_field

    Quoted bracket keys are decoded with :func:`ast.literal_eval`, so string
    keys containing brackets or quotes work as long as they are properly
    quoted.
    """
    if not isinstance(text, str):
        raise SnapshotPathError((text,), text, "path string required")

    segments: List[Segment] = []
    i = 0
    length = len(text)

    while i < length:
        char = text[i]

        if char == ".":
            i += 1
            continue

        if char == "[":
            closing = _find_closing_bracket(text, i)
            inner = text[i + 1 : closing].strip()
            if not inner:
                raise SnapshotPathError((text,), text, "empty bracket segment")
            if inner[0] in ("'", '"'):
                try:
                    segment: Segment = ast.literal_eval(inner)
                except (SyntaxError, ValueError) as exc:
                    raise SnapshotPathError(
                        (text,), inner, "invalid quoted map key", exc
                    ) from exc
            elif re.fullmatch(r"[+-]?\d+", inner):
                segment = int(inner)
            else:
                segment = inner
            segments.append(segment)
            i = closing + 1
            continue

        if char in ("'", '"'):
            quote = char
            j = i + 1
            while j < length:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == quote:
                    break
                j += 1
            if j >= length:
                raise SnapshotPathError((text,), text[i:], "unterminated quoted key")
            try:
                segments.append(ast.literal_eval(text[i : j + 1]))
            except (SyntaxError, ValueError) as exc:
                raise SnapshotPathError(
                    (text,), text[i:j], "invalid quoted key", exc
                ) from exc
            i = j + 1
            continue

        j = i
        while j < length and text[j] not in ".[":
            j += 1
        token = text[i:j]
        if not token:
            raise SnapshotPathError((text,), char, "empty field segment")
        segments.append(token)
        i = j

    if not segments:
        raise SnapshotPathError((text,), text, "path contains no segments")
    return tuple(segments)


def _find_closing_bracket(text: str, open_index: int) -> int:
    quote: Optional[str] = None
    i = open_index + 1
    while i < len(text):
        char = text[i]
        if quote is not None:
            if char == "\\":
                i += 2
                continue
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "]":
            return i
        i += 1
    raise SnapshotPathError((text,), text[open_index:], "unterminated bracket segment")


def coerce_path(spec: PathSpec) -> Tuple[Segment, ...]:
    """Normalize a path specification into a tuple of segments.

    A string is parsed with :func:`parse_path`; a tuple/list is taken as the
    ordered segments of one path; a bare scalar is a single-segment path.
    """
    if isinstance(spec, str):
        return parse_path(spec)
    if isinstance(spec, (tuple, list)):
        segments: List[Segment] = []
        for segment in spec:
            if isinstance(segment, (str, bool, int)):
                segments.append(segment)
            else:
                raise SnapshotPathError(
                    tuple(spec),
                    segment,
                    "path segments must be field name strings, map keys or "
                    "integer list indices",
                )
        return tuple(segments)
    if isinstance(spec, (int, bool)):
        return (spec,)
    raise SnapshotPathError(
        [repr(spec)],
        spec,
        "path must be a string, a sequence of segments or a segment",
    )


def format_path(
    path: Sequence[Segment], trail: Optional[Sequence[Tuple[str, Any]]] = None
) -> str:
    """Render a path (optionally with resolved step kinds) in the compact
    ``field["key"][0]`` notation used in the task description."""
    if trail is not None and len(trail) == len(path):
        parts: List[str] = []
        for kind, value in trail:
            if kind == "field":
                parts.append(str(value) if not parts else f".{value}")
            elif kind == "map":
                parts.append(f"[{json.dumps(value, ensure_ascii=False)}]")
            else:  # index
                parts.append(f"[{value}]")
        return "".join(parts)

    parts = []
    for index, segment in enumerate(path):
        if isinstance(segment, str) and _IDENTIFIER_RE.match(segment) and index == 0:
            parts.append(segment)
        elif isinstance(segment, str) and _IDENTIFIER_RE.match(segment):
            parts.append(f".{segment}")
        elif isinstance(segment, str):
            parts.append(f"[{json.dumps(segment, ensure_ascii=False)}]")
        else:
            parts.append(f"[{segment}]")
    return "".join(parts)


class Pick:
    """A single position inside a :class:`PickOrder`.

    Parameters
    ----------
    path:
        Real navigation path from the snapshot root.  Accepted forms are a
        tuple/list of segments (field names, map keys, list indices), a path
        string such as ``'by_station["P"]'`` or ``"checked[0]"``, or a single
        segment.
    label:
        Optional stable label used for path-based lookup in the result.
        Defaults to the compact rendering of the resolved path.
    casing:
        Optional per-pick override of the export field-name casing.  ``None``
        inherits the order's option.
    include_default_values:
        Optional per-pick override of the default-value inclusion.  ``None``
        inherits the order's option.
    """

    __slots__ = ("path", "label", "casing", "include_default_values")

    def __init__(
        self,
        path: PathSpec,
        label: Optional[str] = None,
        casing: CasingOption = None,
        include_default_values: Optional[bool] = None,
    ) -> None:
        self.path = coerce_path(path)
        self.label = label
        self.casing = casing
        self.include_default_values = include_default_values

    def __repr__(self) -> str:
        return f"Pick({format_path(self.path)!r})"

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, Pick):
            return NotImplemented
        return self.path == other.path and self.label == other.label

    def __hash__(self) -> int:
        return hash((self.path, self.label))


def coerce_pick(spec: Union[Pick, PathSpec, Mapping[str, Any]]) -> Pick:
    """Coerce a pick specification (a :class:`Pick`, a path or a mapping) into
    a :class:`Pick`."""
    if isinstance(spec, Pick):
        return spec
    if isinstance(spec, Mapping):
        data = dict(spec)
        path = data.pop("path", data.pop("paths", None))
        if path is None:
            raise SnapshotError("Pick mapping requires a 'path' (or 'paths') entry")
        return Pick(path=path, **data)
    return Pick(spec)


class PickOrder:
    """An ordered list of picks plus the native ``to_pydict`` export options
    shared (by default) by every pick in the order.

    Parameters
    ----------
    picks:
        The ordered pick specifications.  Each may be a :class:`Pick`, a path
        tuple/list or a path string.
    casing:
        Field-name casing passed to :meth:`Message.to_pydict` (the
        ``betterproto.Casing.CAMEL`` / ``Casing.SNAKE`` functions, a casing
        name string or a callable).  Defaults to camelCase, matching
        ``to_pydict``.
    include_default_values:
        Whether default-valued fields are kept, matching the ``to_pydict``
        option of the same name.  Defaults to ``False`` (omit defaults).
    name:
        Optional name used to select this order from a :class:`Snapshot`.
    paths:
        Alternative keyword for ``picks``; convenient when constructing an
        order from bare paths.
    """

    __slots__ = ("picks", "casing", "include_default_values", "name")

    def __init__(
        self,
        picks: Optional[Sequence[Union[Pick, PathSpec, Mapping[str, Any]]]] = None,
        casing: CasingOption = camel_case,
        include_default_values: bool = False,
        name: Optional[str] = None,
        paths: Optional[Sequence[PathSpec]] = None,
        include_defaults: Optional[bool] = None,
        **_options: Any,
    ) -> None:
        if paths is not None:
            if picks:
                raise SnapshotError("Pass only one of 'picks' or 'paths' to PickOrder")
            picks = list(paths)
        if include_defaults is not None:
            include_default_values = include_defaults
        self.picks: List[Pick] = [coerce_pick(pick) for pick in (picks or [])]
        self.casing = coerce_casing(casing)
        self.include_default_values = bool(include_default_values)
        self.name = name

    @classmethod
    def from_paths(
        cls,
        paths: Sequence[PathSpec],
        *,
        casing: CasingOption = camel_case,
        include_default_values: bool = False,
        name: Optional[str] = None,
    ) -> "PickOrder":
        """Build an order from bare path specifications."""
        return cls(
            picks=list(paths),
            casing=casing,
            include_default_values=include_default_values,
            name=name,
        )

    def __repr__(self) -> str:
        casing_name = getattr(self.casing, "__name__", repr(self.casing))
        options = f"casing={casing_name!r}"
        options += f", include_default_values={self.include_default_values}"
        if self.name is not None:
            options += f", name={self.name!r}"
        return f"PickOrder({len(self.picks)} picks, {options})"


@dataclass
class _Slot:
    pick: Pick
    path: Tuple[Segment, ...]
    label: str
    node: Any
    trail: List[Tuple[str, Any]]


class OrderResult(list):
    """The exported data for one :class:`PickOrder`.

    It is an ordered list whose elements are the exported dictionary nodes,
    aligned with the order's picks.  Two positions backed by the same actual
    sub-message and the same options hold the *same* dictionary object.

    In addition to positional indexing, nodes can be fetched by path (tuple of
    segments, compact label string or path notation) and the whole order can be
    turned into a ``label -> node`` mapping with :meth:`to_dict`.
    """

    def __init__(self, order: PickOrder, entries: Sequence[_Slot]) -> None:
        super().__init__(entry.node for entry in entries)
        self.order = order
        self.entries: List[_Slot] = list(entries)
        self.labels: List[str] = [entry.label for entry in self.entries]
        self.paths: List[Tuple[Segment, ...]] = [entry.path for entry in self.entries]
        self._label_index: Dict[str, int] = {}
        self._segment_index: Dict[Tuple[Segment, ...], int] = {}
        for index, entry in enumerate(self.entries):
            self._segment_index.setdefault(entry.path, index)
            self._label_index.setdefault(entry.label, index)
            if entry.pick.label is not None:
                self._label_index.setdefault(entry.pick.label, index)

    def _index_for_key(self, key: Any) -> Optional[int]:
        if isinstance(key, Pick):
            key = key.path
        if isinstance(key, str):
            if key in self._label_index:
                return self._label_index[key]
            try:
                segments = coerce_path(key)
            except SnapshotPathError:
                return None
            return self._segment_index.get(segments)
        if isinstance(key, tuple):
            return self._segment_index.get(key)
        return None

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, (int, slice)) and not isinstance(key, bool):
            return super().__getitem__(key)
        index = self._index_for_key(key)
        if index is not None:
            return super().__getitem__(index)
        raise KeyError(key)

    def get(self, key: Any, default: Any = None) -> Any:
        index = self._index_for_key(key)
        if index is None:
            return default
        return super().__getitem__(index)

    def __contains__(self, key: Any) -> bool:  # type: ignore[override]
        if isinstance(key, int):
            return -len(self) <= key < len(self)
        return self._index_for_key(key) is not None

    def nodes(self) -> List[Any]:
        """Return the ordered exported nodes as a plain list."""
        return list(self)

    def to_list(self) -> List[Any]:
        """Return the ordered exported nodes as a plain list."""
        return list(self)

    def to_dict(self) -> Dict[str, Any]:
        """Return a ``compact path label -> exported node`` mapping.

        Shared positions still reference the same node object.
        """
        return {label: node for label, node in zip(self.labels, self)}

    @property
    def by_path(self) -> Dict[str, Any]:
        """Mapping of compact path labels to their exported nodes."""
        return self.to_dict()

    def items(self) -> Iterator[Tuple[str, Any]]:
        return iter(zip(self.labels, self))

    def keys(self) -> List[str]:
        return list(self.labels)

    def values(self) -> List[Any]:
        return list(self)

    def __repr__(self) -> str:
        return f"OrderResult({len(self)} nodes, order={self.order!r})"


class Snapshot(list):
    """The result of issuing a dictionary snapshot for several orders.

    It is an ordered list of :class:`OrderResult` objects (one per input order,
    in input order).  Orders with a ``name`` can also be selected by name.
    """

    def __init__(
        self,
        message: Any,
        orders: Any,
        results: Optional[Sequence[OrderResult]] = None,
    ) -> None:
        if results is None:
            # Allow ``Snapshot(message, orders)`` to be used directly as the
            # entry point; the module-level ``snapshot_pydicts`` builds the
            # results itself and passes them in explicitly.
            orders = normalize_orders(orders)
            results = [build_order_result(message, order) for order in orders]
        super().__init__(results)
        self.message = message
        self.orders: List[PickOrder] = list(orders)
        self.results: List[OrderResult] = list(results)
        self._name_index: Dict[str, int] = {}
        for index, order in enumerate(self.orders):
            if order.name is not None:
                self._name_index.setdefault(order.name, index)

    @classmethod
    def take(cls, message: Any, orders: Any) -> "Snapshot":
        """Construct and issue a snapshot directly from message and orders."""
        return cls(message, orders)

    issue = take
    create = take

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            index = self._name_index.get(key)
            if index is not None:
                return super().__getitem__(index)
            raise KeyError(key)
        return super().__getitem__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        if isinstance(key, str):
            index = self._name_index.get(key)
            if index is None:
                return default
            return super().__getitem__(index)
        try:
            return super().__getitem__(key)
        except (IndexError, TypeError):
            return default

    def to_lists(self) -> List[List[Any]]:
        """Return every order as an ordered list of exported nodes."""
        return [result.to_list() for result in self]

    def to_dicts(self) -> List[Dict[str, Any]]:
        """Return every order as a ``path label -> node`` mapping."""
        return [result.to_dict() for result in self]

    def __repr__(self) -> str:
        names = [order.name or f"#{index}" for index, order in enumerate(self.orders)]
        return f"Snapshot(orders={names!r})"


def resolve_path(
    root: Any, path: Sequence[Segment]
) -> Tuple[Any, List[Tuple[str, Any]]]:
    """Walk ``path`` from ``root`` using real field names, mapping keys and
    sequence indices.  Returns the endpoint and a kind-tagged trail used for
    rendering stable labels."""
    from . import Message

    current = root
    trail: List[Tuple[str, Any]] = []

    for segment in path:
        if isinstance(current, Message):
            if not isinstance(segment, str):
                raise SnapshotPathError(
                    path,
                    segment,
                    "a message field segment must be the real Python field name "
                    "(str), not a map key or index",
                )
            try:
                current = getattr(current, segment)
            except AttributeError as exc:
                raise SnapshotPathError(
                    path, segment, "message has no accessible field of that name", exc
                ) from exc
            trail.append(("field", segment))
        elif isinstance(current, Mapping):
            try:
                current = current[segment]
            except KeyError as exc:
                raise SnapshotPathError(
                    path, segment, "map has no key for this pick segment", exc
                ) from exc
            trail.append(("map", segment))
        elif isinstance(current, Sequence) and not isinstance(
            current, (str, bytes, bytearray)
        ):
            if isinstance(segment, bool) or not isinstance(segment, int):
                raise SnapshotPathError(
                    path, segment, "a list index segment must be an integer"
                )
            try:
                current = current[segment]
            except IndexError as exc:
                raise SnapshotPathError(
                    path, segment, "list index is out of range", exc
                ) from exc
            trail.append(("index", segment))
        else:
            raise SnapshotPathError(
                path,
                segment,
                f"cannot descend into {type(current).__name__!r}; path must only "
                "cross messages, maps and lists",
            )

    return current, trail


def _convert_value(
    value: Any,
    casing: Any,
    include_default_values: bool,
    message_cache: Dict[Tuple[int, int, bool], Any],
    container_cache: Dict[int, Any],
    keepalive: List[Any],
) -> Any:
    """Convert a resolved endpoint into a fully detached plain-data graph.

    Messages are exported through their native ``to_pydict`` so field names
    and default handling are exactly those of the existing exporter.  Plain
    dicts/lists are copied recursively.  Identity memos are scoped to one order
    build: equal ``(message, casing, defaults)`` endpoints reuse one node and
    aliased containers inside an export graph keep their aliasing in the copy.
    """
    from . import Message

    if isinstance(value, Message):
        key = (id(value), id(casing), include_default_values)
        if key in message_cache:
            return message_cache[key]
        raw = value.to_pydict(
            casing=casing, include_default_values=include_default_values
        )
        keepalive.append(raw)
        node = _convert_value(
            raw,
            casing,
            include_default_values,
            message_cache,
            container_cache,
            keepalive,
        )
        message_cache[key] = node
        return node

    if isinstance(value, Mapping):
        container_id = id(value)
        if container_id in container_cache:
            return container_cache[container_id]
        keepalive.append(value)
        copied: Dict[Any, Any] = {}
        container_cache[container_id] = copied
        for key, item in value.items():
            copied[key] = _convert_value(
                item,
                casing,
                include_default_values,
                message_cache,
                container_cache,
                keepalive,
            )
        return copied

    if isinstance(value, list):
        container_id = id(value)
        if container_id in container_cache:
            return container_cache[container_id]
        keepalive.append(value)
        copied_list: List[Any] = []
        container_cache[container_id] = copied_list
        for item in value:
            copied_list.append(
                _convert_value(
                    item,
                    casing,
                    include_default_values,
                    message_cache,
                    container_cache,
                    keepalive,
                )
            )
        return copied_list

    # Immutable native leaves (str/int/float/bool/bytes/None/enum members/
    # datetime/timedelta) are safe to share directly.
    return value


def build_order_result(root: Any, order: PickOrder) -> OrderResult:
    """Resolve every pick of ``order`` against ``root`` and export the order's
    detached, identity-preserving :class:`OrderResult`."""
    message_cache: Dict[Tuple[int, int, bool], Any] = {}
    container_cache: Dict[int, Any] = {}
    # Keep every source/raw container alive for the duration of the build so
    # id()-based memo keys can never be reused for a different container.
    keepalive: List[Any] = []

    slots: List[_Slot] = []

    for pick in order.picks:
        endpoint, trail = resolve_path(root, pick.path)
        casing = coerce_casing(pick.casing if pick.casing is not None else order.casing)
        include_default_values = (
            pick.include_default_values
            if pick.include_default_values is not None
            else order.include_default_values
        )
        node = _convert_value(
            endpoint,
            casing,
            bool(include_default_values),
            message_cache,
            container_cache,
            keepalive,
        )
        label = pick.label or format_path(pick.path, trail)
        slot = _Slot(pick=pick, path=pick.path, label=label, node=node, trail=trail)
        slots.append(slot)

    return OrderResult(order, slots)


def _coerce_order_spec(spec: Any) -> PickOrder:
    if isinstance(spec, PickOrder):
        return spec
    if isinstance(spec, Mapping):
        data = dict(spec)
        picks = data.pop("picks", data.pop("paths", None))
        if picks is None:
            raise SnapshotError("Order mapping requires a 'picks' or 'paths' entry")
        return PickOrder(picks=picks, **data)
    return PickOrder(picks=[spec])


def _all_order_like(spec: Sequence[Any]) -> bool:
    """True when a non-empty sequence consists solely of order specs."""
    return bool(spec) and all(isinstance(item, (PickOrder, Mapping)) for item in spec)


def normalize_orders(
    orders: Any,
    extra_orders: Sequence[Any] = (),
    *,
    casing: CasingOption = None,
    include_default_values: bool = False,
) -> List[PickOrder]:
    """Normalize the flexible ``orders`` argument of :func:`snapshot_pydicts`
    into a list of :class:`PickOrder`."""
    raw_args: List[Any] = []
    if orders is not None:
        raw_args.append(orders)
    raw_args.extend(extra_orders)

    if not raw_args:
        raise SnapshotError(
            "snapshot requires at least one PickOrder (or path specification)"
        )

    default_casing = coerce_casing(casing)
    normalized: List[PickOrder] = []

    for arg in raw_args:
        if isinstance(arg, PickOrder):
            normalized.append(arg)
        elif isinstance(arg, Mapping):
            normalized.append(_coerce_order_spec(arg))
        elif isinstance(arg, list) and _all_order_like(arg):
            for item in arg:
                normalized.append(_coerce_order_spec(item))
        elif isinstance(arg, list):
            # A list of pick specs defines one order.
            normalized.append(
                PickOrder(
                    picks=arg,
                    casing=default_casing,
                    include_default_values=include_default_values,
                )
            )
        else:
            # A single Pick, path string, path tuple or scalar segment.
            normalized.append(
                PickOrder(
                    picks=[arg],
                    casing=default_casing,
                    include_default_values=include_default_values,
                )
            )

    return normalized


def snapshot_pydicts(
    message: Any,
    orders: Any = None,
    *extra_orders: Any,
    casing: CasingOption = None,
    include_default_values: bool = False,
) -> Snapshot:
    """Issue a dictionary snapshot of ``message`` for several ordered pick
    orders.

    Parameters
    ----------
    message:
        The root :class:`betterproto.Message` (or a plain dict/list tree) to
        pick from.  The message is never modified by the snapshot.
    orders:
        One or more :class:`PickOrder` instances, a sequence of them, an order
        mapping, or a bare sequence of path specs (treated as one order).
    *extra_orders:
        Additional orders, allowing ``snapshot_pydicts(message, order_a, order_b)``.
    casing:
        Default field-name casing for orders synthesized from bare paths.
        Mirrors ``Message.to_pydict(casing=...)`` (default camelCase).
    include_default_values:
        Default-value inclusion for orders synthesized from bare paths.
        Mirrors ``Message.to_pydict(include_default_values=...)`` (default
        ``False``).

    Returns
    -------
    Snapshot
        An ordered sequence of :class:`OrderResult`, one per input order.
    """
    order_list = normalize_orders(
        orders,
        extra_orders,
        casing=casing,
        include_default_values=include_default_values,
    )
    results = [build_order_result(message, order) for order in order_list]
    return Snapshot(message, order_list, results)


# Convenience aliases for the entry point.
snapshot = snapshot_pydicts
snapshot_dicts = snapshot_pydicts
dictionary_snapshot = snapshot_pydicts
snapshot_pydict = snapshot_pydicts
take_snapshot = snapshot_pydicts
take_dict_snapshot = snapshot_pydicts
create_snapshot = snapshot_pydicts
dict_snapshot = snapshot_pydicts
pydict_snapshot = snapshot_pydicts
pick_snapshot = snapshot_pydicts
snapshot_pick_orders = snapshot_pydicts
export_pick_orders = snapshot_pydicts

# Common alternative names for the order/pick types.
PickList = PickOrder
PickTicket = PickOrder
PickOrderSpec = PickOrder
Order = PickOrder
PickPath = Pick
PathPick = Pick
PickSpec = Pick
DictionarySnapshot = Snapshot
PickSnapshot = Snapshot
SnapshotResult = Snapshot
PickResult = OrderResult
OrderExport = OrderResult
