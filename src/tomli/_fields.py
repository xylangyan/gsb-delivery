# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2021 Taneli Hukkinen
# Licensed to PSF under a Contributor Agreement.

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from typing import Any, Callable, Tuple

    FieldPath = Tuple[Any, ...]  # str key segments and int occurrence indices


class _NumberSite:
    """Internal placeholder for a number token while parsing.

    Keeps the token's original literal, source position and token kind,
    plus the value produced by the default `parse_float` contract. The
    placeholder is replaced with the final value only after the whole
    document has parsed successfully.
    """

    __slots__ = ("pos", "literal", "kind", "value")

    def __init__(self, pos: int, literal: str, kind: str, value: Any) -> None:
        self.pos = pos
        self.literal = literal
        self.kind = kind
        self.value = value


@dataclass(frozen=True)
class NumberToken:
    """A number token finally selected for field conversion.

    Attributes:
        path: The effective field path in the parsed document. `str`
            segments are TOML keys (a quoted key such as `"limit.rate"` is
            a single segment) and `int` segments are array or
            array-of-tables occurrence indices.
        kind: The token kind: "float", "int", "hex_int", "oct_int" or
            "bin_int".
        pos: Index in `source` where the token starts.
        literal: The token's original text, e.g. "1.20" (trailing zeros
            preserved).
        source: The original document string passed to `loads`.
    """

    path: FieldPath
    kind: str
    pos: int
    literal: str
    source: str


@dataclass(frozen=True)
class FieldRule:
    """A rule selecting number tokens for custom conversion.

    Attributes:
        path: Field path to match. `str` segments match TOML keys and
            `int` segments match array/array-of-tables occurrence indices.
        convert: Callback receiving a `NumberToken` and returning the
            value to store. Called at most once per selected token, in
            the order the numbers appear in the document, and only after
            the document has parsed without errors.
        requires: Conditions on the final content of the table instance
            the field resides in. Maps a key path relative to that
            instance (a `str` for a single key, or a `tuple` of `str`)
            to the required value. Evaluated against the fully parsed
            document, so the declaring keys may appear after the number,
            e.g. in a later separately opened table.
    """

    path: FieldPath
    convert: Callable[[NumberToken], Any]
    requires: Mapping[Any, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for segment in self.path:
            if not isinstance(segment, (str, int)) or isinstance(segment, bool):
                raise TypeError(
                    f"FieldRule path segments must be str or int, not {segment!r}"
                )
        if not callable(self.convert):
            raise TypeError("FieldRule convert must be callable")
        normalized = {
            (key,) if isinstance(key, str) else tuple(key): value
            for key, value in self.requires.items()
        }
        object.__setattr__(self, "requires", normalized)


class FieldRuleConflictError(ValueError):
    """Raised when mutually exclusive field rules select the same position.

    Raised before any conversion callback is invoked. Adds the following
    attributes to ValueError:
    path: The effective field path where the rules collide
    pos: The index in the original document of the contested number token
    rules: The rules that matched the position
    """

    def __init__(self, path: FieldPath, pos: int, rules: list[FieldRule]):
        self.path = path
        self.pos = pos
        self.rules = rules
        super().__init__(
            f"Conflicting field rules for path {path!r} (at position {pos})"
        )


def finalize_fields(
    root: dict[str, Any],
    sites: list[_NumberSite],
    rules: Iterable[FieldRule],
    source: str,
) -> None:
    """Replace number placeholders in `root` with final values.

    `source` must be the original document string passed to `loads`
    (before newline normalization); token positions are mapped onto it.
    """
    rules = list(rules)
    located = _locate_sites(root)
    to_source_pos = _position_mapper(source)

    # Match rules against every token and detect conflicts before any
    # conversion callback is invoked.
    selected: dict[int, FieldRule] = {}
    for site in sites:
        path = located[id(site)][2]
        matched = [rule for rule in rules if _matches(rule, path, root)]
        if len(matched) > 1:
            raise FieldRuleConflictError(path, to_source_pos(site.pos), matched)
        if matched:
            selected[id(site)] = matched[0]

    # Apply conversions in the order the numbers appear in the document.
    # `sites` is in parse order, which is document order.
    for site in sites:
        container, key, path = located[id(site)]
        rule = selected.get(id(site))
        if rule is None:
            container[key] = site.value
            continue
        token = NumberToken(
            path=path,
            kind=site.kind,
            pos=to_source_pos(site.pos),
            literal=site.literal,
            source=source,
        )
        container[key] = rule.convert(token)


def _locate_sites(
    root: dict[str, Any],
) -> dict[int, tuple[Any, Any, FieldPath]]:
    """Map each placeholder to its container, key and effective path."""
    located: dict[int, tuple[Any, Any, FieldPath]] = {}
    stack: list[tuple[FieldPath, Any]] = [((), root)]
    while stack:
        prefix, node = stack.pop()
        items = node.items() if isinstance(node, dict) else enumerate(node)
        for key, value in items:
            if isinstance(value, _NumberSite):
                located[id(value)] = (node, key, prefix + (key,))
            elif isinstance(value, (dict, list)):
                stack.append((prefix + (key,), value))
    return located


def _matches(rule: FieldRule, path: FieldPath, root: dict[str, Any]) -> bool:
    if len(rule.path) != len(path):
        return False
    for want, got in zip(rule.path, path):
        if type(want) is not type(got) or want != got:
            return False
    instance = _instance_at(root, path)
    for rel_path, expected in rule.requires.items():
        node = instance
        for part in rel_path:
            if not isinstance(node, dict) or part not in node:
                return False
            node = node[part]
        if isinstance(node, _NumberSite):
            node = node.value
        if node != expected:
            return False
    return True


def _instance_at(root: dict[str, Any], path: FieldPath) -> dict[str, Any]:
    """Return the innermost table the field at `path` resides in."""
    instance = root
    node: Any = root
    for segment in path[:-1]:
        node = node[segment]
        if isinstance(node, dict):
            instance = node
    return instance


def _position_mapper(source: str) -> Callable[[int], int]:
    """Map positions in the newline-normalized document onto `source`."""
    if "\r\n" not in source:
        return lambda pos: pos
    # Normalized indices where a "\r" was dropped by the "\r\n" -> "\n"
    # normalization in loads().
    dropped = []
    shift = 0
    idx = source.find("\r\n")
    while idx != -1:
        dropped.append(idx - shift)
        shift += 1
        idx = source.find("\r\n", idx + 2)

    def map_pos(pos: int) -> int:
        return pos + bisect_left(dropped, pos)

    return map_pos
