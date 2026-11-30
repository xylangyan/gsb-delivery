"""Provenance-aware reporting for diffs of hierarchical rule documents.

Graphtage's ordinary diff answers "what changed?" by pairing nodes with a minimum-cost edit script. That is the right
answer for rendering a patch, but it is not always the right answer for reviewing a rule set. Two rules with identical
bodies are indistinguishable to a content matcher, so a rule that was moved from a shared section into a
month-specific section can be rendered as an unrelated removal and insertion. The report in this module answers a
different question: given stable rule identities, which rules really changed their content, which rules were moved
between sections, and which source partitions (months) does each rule actually read before and after the change?

The report is deliberately separate from :meth:`graphtage.TreeNode.diff`. It never annotates either input, never
changes the edit script, and is only computed when it is explicitly requested.

A rule document is any JSON/YAML-like tree with rules. A rule is a mapping with one of the configured identity fields
(by default ``id``, ``rule_id``, ``source_id``, ``source``, or ``key``), or a mapping that is a direct child of a
container named ``rules``, ``items``, ``entries``, ``macros``, or ``checks``. A section is a mapping that contains such
a rule container, contains nested sections, declares one of the scope fields (``months``, ``partitions``, …), or has a
name that is itself a month or month range. A section named ``default``, ``shared``, ``common``, or ``base`` is read
for every month in the document; any other section inherits its parent's months unless it declares its own.

Example:
    ``R1`` and ``R2`` start in the default section with identical bodies. ``R1`` is moved into January and its
    condition is edited; ``R2`` stays where it was::

        >>> before = {
        ...     "default": {"rules": [
        ...         {"id": "R1", "condition": "drop blank lines", "action": "drop"},
        ...         {"id": "R2", "condition": "drop blank lines", "action": "drop"},
        ...     ]},
        ...     "2026-01": {"months": ["2026-01"], "rules": []},
        ...     "2026-02": {"months": ["2026-02"], "rules": []},
        ... }
        >>> after = {
        ...     "default": {"rules": [
        ...         {"id": "R2", "condition": "drop blank lines", "action": "drop"},
        ...     ]},
        ...     "2026-01": {"months": ["2026-01"], "rules": [
        ...         {"id": "R1", "condition": "drop blank lines and comments", "action": "drop"},
        ...     ]},
        ...     "2026-02": {"months": ["2026-02"], "rules": []},
        ... }
        >>> report = lineage_report(before, after)
        >>> [move.rule_id for move in report.relocations]
        ['R1']
        >>> report.relocations[0].removed_months
        ('2026-02',)
        >>> [(change.rule_id, change.field) for change in report.content_changes]
        [('R1', 'condition')]
        >>> report.relocations[0].from_node and report.relocations[0].to_node
        {'id': 'R1', 'condition': 'drop blank lines and comments', 'action': 'drop'}

    The same shape with two anonymous identical rules on each side puts the rules in the default section before the
    change and in January afterwards. With no identity to distinguish the copies, more than one pairing is equally
    consistent with the evidence. The report does not name a move, but it still states the definite change in the
    months that are read::

        >>> anonymous_before = {
        ...     "default": {"rules": [
        ...         {"condition": "drop blank lines", "action": "drop"},
        ...         {"condition": "drop blank lines", "action": "drop"},
        ...     ]},
        ...     "2026-01": {"months": ["2026-01"], "rules": []},
        ...     "2026-02": {"months": ["2026-02"], "rules": []},
        ... }
        >>> anonymous_after = {
        ...     "default": {"rules": []},
        ...     "2026-01": {"months": ["2026-01"], "rules": [
        ...         {"condition": "drop blank lines", "action": "drop"},
        ...         {"condition": "drop blank lines", "action": "drop"},
        ...     ]},
        ...     "2026-02": {"months": ["2026-02"], "rules": []},
        ... }
        >>> ambiguous = lineage_report(anonymous_before, anonymous_after)
        >>> ambiguous.relocations
        []
        >>> [(change.content_label, change.added_months, change.removed_months)
        ...  for change in ambiguous.ambiguous_scope_changes]
        [('drop blank lines', (), ('2026-02',))]

"""

import argparse
import contextlib
import json
import os
import re
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .printer import Printer
from .tree import ContainerNode, TreeNode

MONTH_PATTERN = re.compile(r"(?<!\d)(\d{4})[-_/.](\d{2})(?!\d)")
"""A year and a month, written with a separator that is not another digit."""

RANGE_SEPARATORS = ("..", "~", " through ", " to ", " - ")
"""Separators that turn two month values into an inclusive range."""

DEFAULT_SECTION_NAMES = frozenset(("default", "defaults", "shared", "common", "base", "all", "*"))
"""Section names that mean "every partition in the document"."""

SCOPE_KEYS = ("months", "month", "partitions", "partition", "scope", "scopes", "visible_months", "applies_to")
"""Mapping keys that declare the partitions a section or rule is read for."""

RULE_CONTAINER_KEYS = ("rules", "rule", "items", "entries", "macros", "checks")
"""Mapping keys whose direct children are rules rather than nested sections."""

SECTION_CONTAINER_KEYS = ("sections", "partitions", "months", "groups", "children", "subsections")
"""Mapping keys whose direct children are nested sections."""

PLACEMENT_KEYS = frozenset((
    "section",
    "sections",
    "partition",
    "partitions",
    "path",
    "parent",
    "group",
    "groups",
    "scope",
    "scopes",
    *SCOPE_KEYS,
    "start_month",
    "end_month",
    "from_month",
    "to_month",
))
"""Keys that describe placement or scope rather than the content of a rule."""

UNIVERSAL_MONTH = "*"
"""The month label used when a document declares no months at all."""

DEFAULT_IDENTITY_KEYS = ("id", "rule_id", "source_id", "source", "key")
"""The identity fields tried when :class:`LineageOptions` does not name one."""

DEFAULT_SCOPE_KEYS = SCOPE_KEYS
DEFAULT_RULE_CONTAINER_KEYS = RULE_CONTAINER_KEYS
DEFAULT_SECTION_CONTAINER_KEYS = SECTION_CONTAINER_KEYS


class LineageError(ValueError):
    """Raised when an input cannot be interpreted as a rule document."""


def _sorted_months(months: Iterable[str]) -> tuple[str, ...]:
    """Sorts month labels naturally, keeping a universal label first."""
    return tuple(sorted(set(months), key=lambda month: (month != UNIVERSAL_MONTH, month)))


def _month_sequence(start: str, end: str) -> tuple[str, ...]:
    """Expands an inclusive range of ``YYYY-MM`` labels.

    Args:
        start: The first month in the range.
        end: The last month in the range.

    Returns:
        Tuple[str, ...]: Every month from ``start`` through ``end``, inclusive.

    Raises:
        ValueError: If either endpoint is not a ``YYYY-MM`` value, or if ``end`` precedes ``start``.

    """
    start_match = MONTH_PATTERN.search(start)
    end_match = MONTH_PATTERN.search(end)
    if start_match is None or end_match is None:
        raise ValueError(f"Not a month range: {start!r}..{end!r}")
    start_year, start_month = (int(part) for part in start_match.groups())
    end_year, end_month = (int(part) for part in end_match.groups())
    if (end_year, end_month) < (start_year, start_month):
        raise ValueError(f"Month range ends before it starts: {start!r}..{end!r}")
    months: list[str] = []
    year, month = start_year, start_month
    while (year, month) <= (end_year, end_month):
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            year += 1
            month = 1
    return tuple(months)


def _parse_month_value(value: Any, default_names: Iterable[str] = DEFAULT_SECTION_NAMES) -> tuple[str, ...]:
    """Parses one scope value into month labels.

    Strings may be a single month (``"2026-01"``), a date (``"2026-01-31"``), a range (``"2026-01..2026-03"``), a
    universal label (``"*"``, ``"all"``), or a comma-separated combination of these. Mappings may hold
    ``start``/``end`` or ``from``/``to`` keys. Lists are parsed element by element.

    Args:
        value: The value of a scope key.
        default_names: Labels that mean "every partition".

    Returns:
        Tuple[str, ...]: The month labels named by ``value``.

    Raises:
        ValueError: If a range is malformed.

    """
    if value is None or value is False:
        return ()
    if isinstance(value, Mapping):
        start = value.get("start", value.get("from", value.get("begin")))
        end = value.get("end", value.get("to", value.get("finish")))
        if start is not None and end is not None:
            return _month_sequence(str(start), str(end))
        for key in ("months", "month", "values", "partitions", "scope"):
            if key in value:
                return _parse_month_value(value[key], default_names)
        return ()
    if isinstance(value, (list, tuple, set, frozenset)):
        months: list[str] = []
        for item in value:
            months.extend(_parse_month_value(item, default_names))
        return _sorted_months(months)
    text = str(value).strip()
    if not text:
        return ()
    if text.lower() in {name.lower() for name in default_names}:
        return (UNIVERSAL_MONTH,)
    for separator in RANGE_SEPARATORS:
        if separator in text:
            try:
                start, end = text.split(separator, 1)
                return _month_sequence(start.strip(), end.strip())
            except ValueError:
                continue
    matches = MONTH_PATTERN.findall(text)
    if matches:
        return _sorted_months(f"{year}-{month}" for year, month in matches)
    if "," in text:
        months = []
        for item in text.split(","):
            months.extend(_parse_month_value(item, default_names))
        return _sorted_months(months)
    return ()


def _explicit_months(
        mapping: Mapping[str, Any],
        scope_keys: Iterable[str] = SCOPE_KEYS,
        default_names: Iterable[str] = DEFAULT_SECTION_NAMES,
) -> tuple[str, ...]:
    """Returns the months a mapping declares through a recognized scope key.

    ``start_month``/``end_month`` are handled as a range in addition to the generic scope keys, because
    configurations commonly split a range over two fields rather than a list.

    Args:
        mapping: The mapping to inspect.
        scope_keys: The field names that declare a scope.
        default_names: Labels that mean "every partition".

    Returns:
        Tuple[str, ...]: The months declared by the mapping, or an empty tuple if it declares none.

    """
    months: list[str] = []
    start = mapping.get("start_month", mapping.get("from_month"))
    end = mapping.get("end_month", mapping.get("to_month"))
    if start is not None and end is not None:
        with contextlib.suppress(ValueError):
            months.extend(_month_sequence(str(start), str(end)))
    for key in scope_keys:
        if key in mapping:
            months.extend(_parse_month_value(mapping[key], default_names))
    return _sorted_months(months)


def _normalize(value: Any) -> Any:
    """Converts Graphtage nodes into their plain Python representation.

    Args:
        value: A :class:`graphtage.TreeNode`, a plain Python object, or a scalar.

    Returns:
        Any: A JSON-like value with no Graphtage-specific types.

    """
    if isinstance(value, TreeNode):
        return value.to_obj()
    return value


def _node_walk(value: Any, path: tuple[Any, ...], nodes: dict[tuple[Any, ...], Any]) -> None:
    """Records each Graphtage node under the path that the rule walker will report.

    Args:
        value: The node or plain value to walk.
        path: The path components from the root to ``value``.
        nodes: The map from paths to nodes, modified in place.

    """
    nodes[path] = value
    if isinstance(value, TreeNode):
        if isinstance(value, ContainerNode):
            if hasattr(value, "items"):
                for key, child in value.items():
                    _node_walk(child, (*path, _normalize(key)), nodes)
            else:
                for index, child in enumerate(value.children()):
                    _node_walk(child, (*path, index), nodes)
    elif isinstance(value, Mapping):
        for key, child in value.items():
            _node_walk(child, (*path, key), nodes)
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            _node_walk(child, (*path, index), nodes)


def _canonical(value: Any, excluded: frozenset[str]) -> Any:
    """Converts a value into a stable, JSON-comparable structure.

    Keys in ``excluded`` are dropped recursively so that identity and scope metadata never make two otherwise equal
    rule bodies look different. Mapping entries are sorted, so two documents that differ only in key order have the
    same signature.

    Args:
        value: The value to canonicalize.
        excluded: Keys to omit at every level.

    Returns:
        Any: A tuple/scalar representation suitable for equality and hashing.

    """
    if isinstance(value, Mapping):
        return tuple(sorted(
            (
                (str(key), _canonical(child, excluded))
                for key, child in value.items()
                if str(key) not in excluded
            ),
            key=lambda item: item[0],
        ))
    if isinstance(value, (list, tuple)):
        return tuple(_canonical(item, excluded) for item in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted((_canonical(item, excluded) for item in value), key=repr))
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _content_signature(value: Any, excluded: frozenset[str]) -> Any:
    """Returns a hashable signature of a rule's content, independent of key order."""
    return _canonical(value, excluded)


def _deep_changes(
        before: Any,
        after: Any,
        excluded: frozenset[str],
        prefix: str = "",
) -> Iterator[tuple[str, Any, Any]]:
    """Yields leaf-level changes between two values.

    Args:
        before: The old value.
        after: The new value.
        excluded: Keys to omit at every level.
        prefix: The field path accumulated so far.

    Yields:
        Tuple[str, Any, Any]: The field path, old value, and new value of each change.

    """
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        keys = list(before)
        keys.extend(key for key in after if key not in before)
        for key in keys:
            key_text = str(key)
            if key_text in excluded:
                continue
            child_prefix = f"{prefix}.{key_text}" if prefix else key_text
            if key not in before:
                yield child_prefix, None, after[key]
            elif key not in after:
                yield child_prefix, before[key], None
            else:
                yield from _deep_changes(before[key], after[key], excluded, child_prefix)
    elif isinstance(before, (list, tuple)) and isinstance(after, (list, tuple)):
        length = max(len(before), len(after))
        for index in range(length):
            child_prefix = f"{prefix}[{index}]" if prefix else f"[{index}]"
            if index >= len(before):
                yield child_prefix, None, after[index]
            elif index >= len(after):
                yield child_prefix, before[index], None
            else:
                yield from _deep_changes(before[index], after[index], excluded, child_prefix)
    elif before != after:
        yield prefix, before, after


def _identity_value(mapping: Mapping[str, Any], identity_keys: Sequence[str]) -> tuple[str, Any] | None:
    """Returns the first identity key present in a mapping and its value."""
    for key in identity_keys:
        if key in mapping and mapping[key] not in (None, ""):
            return key, mapping[key]
    return None


def _format_path(path: Sequence[Any]) -> str:
    """Renders a path in a compact JSONPath-like form."""
    if not path:
        return "$"
    result = "$"
    for component in path:
        if isinstance(component, int):
            result += f"[{component}]"
        elif isinstance(component, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", component):
            result += f".{component}"
        else:
            result += f"[{json.dumps(component, ensure_ascii=False)}]"
    return result


def _format_section(section_path: Sequence[str]) -> str:
    """Renders a section path for human-readable reports."""
    return "/".join(section_path) if section_path else "$"


def _format_months(months: Sequence[str]) -> str:
    """Renders a month sequence for text output."""
    return f"[{', '.join(months)}]"


@dataclass(frozen=True)
class Scope:
    """The source partitions a rule is read for.

    Attributes:
        months: The month labels, such as ``("2026-01", "2026-02")``. A document with no month metadata uses
            ``("*",)``.
        source: How the scope was determined, one of ``"declared"``, ``"inherited"``, ``"section_name"``, or
            ``"root"``.

    """

    months: tuple[str, ...]
    source: str = "inherited"

    def __post_init__(self):
        object.__setattr__(self, "months", _sorted_months(self.months))

    @property
    def universal(self) -> bool:
        """Whether this scope covers every month in the document."""
        return UNIVERSAL_MONTH in self.months

    def difference(self, other: "Scope") -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Returns the months added and removed when moving from this scope to ``other``.

        Returns:
            Tuple[Tuple[str, ...], Tuple[str, ...]]: ``(added, removed)``.

        """
        return (
            _sorted_months(set(other.months) - set(self.months)),
            _sorted_months(set(self.months) - set(other.months)),
        )

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable representation."""
        return {"months": list(self.months), "source": self.source}

    def __iter__(self) -> Iterator[str]:
        return iter(self.months)

    def __len__(self) -> int:
        return len(self.months)

    def __str__(self) -> str:
        return ", ".join(self.months)


class LineageOptions:
    """Options controlling how a :class:`LineageReport` interprets a rule document.

    Args:
        identity: The field name, or sequence of field names, that carries a stable rule identity. The default tries
            ``id``, ``rule_id``, ``source_id``, ``source``, and ``key``. Passing an empty value disables identity
            matching entirely, which is useful for exercising the ambiguous-pairing path.
        scope_keys: Field names that declare the partitions a section or rule is read for.
        default_section_names: Section names that mean "every partition".
        rule_container_keys: Mapping keys whose direct children are rules.
        section_container_keys: Mapping keys whose direct children are nested sections.
        content_excluded_keys: Fields that describe identity or placement rather than rule content.
        content_keys: If given, only these fields are compared as rule content. Use this when a rule body carries
            volatile metadata that should not count as a content change.
        root_months: The partitions inherited by the root, or :const:`None` to infer every month mentioned in either
            document.
        is_rule: An optional predicate ``(mapping, path) -> bool`` that overrides rule detection.
        scope: An optional callable ``(mapping, path, section_path) -> Iterable[str]`` that overrides scope
            extraction for a mapping.
        require_identity_for_moves: When :const:`True`, a move is only reported for rules paired by a reliable
            identity. A unique exact-content pair is still reported as a scope change, but not as a relocation.
            Defaults to :const:`False`: a unique exact-content pair is a definite relocation.
        trust_duplicate_identities: When :const:`True`, duplicate identities are paired arbitrarily rather than
            reported as ambiguous. Defaults to :const:`False`.

    """

    def __init__(
            self,
            *,
            identity: str | Sequence[str] | None = DEFAULT_IDENTITY_KEYS,
            scope_keys: Sequence[str] = DEFAULT_SCOPE_KEYS,
            default_section_names: Iterable[str] = DEFAULT_SECTION_NAMES,
            rule_container_keys: Sequence[str] = DEFAULT_RULE_CONTAINER_KEYS,
            section_container_keys: Sequence[str] = DEFAULT_SECTION_CONTAINER_KEYS,
            content_excluded_keys: Iterable[str] = PLACEMENT_KEYS,
            content_keys: Sequence[str] | None = None,
            root_months: Iterable[str] | None = None,
            is_rule: Callable[[Mapping[str, Any], tuple[Any, ...]], bool] | None = None,
            scope: Callable[[Mapping[str, Any], tuple[Any, ...], tuple[str, ...]], Iterable[str] | None] | None = None,
            require_identity_for_moves: bool = False,
            trust_duplicate_identities: bool = False,
    ):
        if identity is None:
            identity_keys: tuple[str, ...] = ()
        elif isinstance(identity, str):
            identity_keys = (identity,)
        else:
            identity_keys = tuple(identity)
        self.identity_keys: tuple[str, ...] = identity_keys
        self.scope_keys: tuple[str, ...] = tuple(scope_keys)
        self.default_section_names: frozenset[str] = frozenset(name.lower() for name in default_section_names)
        self.rule_container_keys: frozenset[str] = frozenset(rule_container_keys)
        self.section_container_keys: frozenset[str] = frozenset(section_container_keys)
        self.content_keys: tuple[str, ...] | None = tuple(content_keys) if content_keys is not None else None
        self.content_excluded_keys: frozenset[str] = frozenset(content_excluded_keys) | frozenset(identity_keys)
        self.root_months: tuple[str, ...] | None = _sorted_months(root_months) if root_months is not None else None
        self.is_rule = is_rule
        self.scope = scope
        self.require_identity_for_moves = require_identity_for_moves
        self.trust_duplicate_identities = trust_duplicate_identities

    def content_signature(self, value: Any) -> Any:
        """Returns the content signature of a mapping under these options.

        With :attr:`content_keys` set, the signature is built from exactly those fields, which is useful when a rule
        body carries volatile metadata that should not make two rules look different.
        """
        if self.content_keys is not None and isinstance(value, Mapping):
            value = {key: value[key] for key in self.content_keys if key in value}
        return _content_signature(value, self.content_excluded_keys)

    def content_diff(self, before: Any, after: Any) -> Iterator[tuple[str, Any, Any]]:
        """Yields the content changes between two rule bodies under these options."""
        if self.content_keys is not None:
            for key in self.content_keys:
                old = before.get(key) if isinstance(before, Mapping) else None
                new = after.get(key) if isinstance(after, Mapping) else None
                if old != new:
                    yield key, old, new
            return
        yield from _deep_changes(before, after, self.content_excluded_keys)


@dataclass(frozen=True)
class RuleRecord:
    """One rule found in one version of a document."""

    identity: Any
    identity_key: str | None
    reliable_identity: bool
    signature: Any
    raw: Any
    path: tuple[Any, ...]
    section_path: tuple[str, ...]
    scope: Scope
    node: Any = None

    @property
    def display_identity(self) -> str:
        """A printable identity, or a content-derived label for anonymous rules."""
        if self.identity is not None:
            return str(self.identity)
        return self.content_label

    @property
    def content_label(self) -> str:
        """A readable label derived from the rule's content."""
        if isinstance(self.raw, Mapping):
            for key in ("id", "name", "condition", "pattern", "description"):
                if key in self.raw and self.raw[key] not in (None, ""):
                    return str(self.raw[key])
        return f"content:{hash(self.signature) & 0xFFFFFFFF:08x}"

    def __repr__(self) -> str:
        return f"RuleRecord(identity={self.identity!r}, path={self.path!r}, scope={self.scope!r})"


@dataclass
class ContentChange:
    """A real change to a rule's content, independent of where the rule is stored."""

    identity: Any
    from_path: tuple[Any, ...]
    to_path: tuple[Any, ...]
    field: str
    before: Any
    after: Any
    from_section: tuple[str, ...] = ()
    to_section: tuple[str, ...] = ()
    from_node: Any = None
    to_node: Any = None
    matched_by: str = "identity"
    content_label: str = ""

    @property
    def rule_id(self) -> Any:
        """An alias for :attr:`identity`."""
        return self.identity

    @property
    def old(self) -> Any:
        """An alias for :attr:`before`."""
        return self.before

    @property
    def new(self) -> Any:
        """An alias for :attr:`after`."""
        return self.after

    @property
    def display_identity(self) -> str:
        """A printable identity."""
        return str(self.identity) if self.identity is not None else self.content_label

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable representation."""
        return {
            "identity": self.identity,
            "from_path": _format_path(self.from_path),
            "to_path": _format_path(self.to_path),
            "from_section": _format_section(self.from_section),
            "to_section": _format_section(self.to_section),
            "field": self.field,
            "before": self.before,
            "after": self.after,
            "matched_by": self.matched_by,
        }

    def __str__(self) -> str:
        return f"content {self.display_identity}: {self.field}: {self.before!r} -> {self.after!r}"


@dataclass
class _PairedFinding:
    """Fields shared by relocations and scope changes."""

    identity: Any
    from_path: tuple[Any, ...]
    to_path: tuple[Any, ...]
    from_section: tuple[str, ...]
    to_section: tuple[str, ...]
    from_scope: Scope
    to_scope: Scope
    matched_by: str = "identity"
    from_node: Any = None
    to_node: Any = None
    content_label: str = ""

    @property
    def rule_id(self) -> Any:
        """An alias for :attr:`identity`."""
        return self.identity

    @property
    def added_months(self) -> tuple[str, ...]:
        """The months this rule reads after the change but did not read before it."""
        return self.from_scope.difference(self.to_scope)[0]

    @property
    def removed_months(self) -> tuple[str, ...]:
        """The months this rule read before the change but no longer reads."""
        return self.from_scope.difference(self.to_scope)[1]

    @property
    def old_scope(self) -> tuple[str, ...]:
        """An alias for the months in :attr:`from_scope`."""
        return self.from_scope.months

    @property
    def new_scope(self) -> tuple[str, ...]:
        """An alias for the months in :attr:`to_scope`."""
        return self.to_scope.months

    @property
    def display_identity(self) -> str:
        """A printable identity."""
        return str(self.identity) if self.identity is not None else self.content_label

    def _base_dict(self) -> dict[str, Any]:
        return {
            "identity": self.identity,
            "from_path": _format_path(self.from_path),
            "to_path": _format_path(self.to_path),
            "from_section": _format_section(self.from_section),
            "to_section": _format_section(self.to_section),
            "from_months": list(self.from_scope.months),
            "to_months": list(self.to_scope.months),
            "added_months": list(self.added_months),
            "removed_months": list(self.removed_months),
            "matched_by": self.matched_by,
        }

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable representation."""
        return self._base_dict()


@dataclass
class Relocation(_PairedFinding):
    """A rule that was found in a different section after the change."""

    definite: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable representation."""
        result = self._base_dict()
        result["definite"] = self.definite
        return result

    def __str__(self) -> str:
        scope = ""
        if self.from_scope != self.to_scope:
            scope = f" ({_format_months(self.from_scope.months)} -> {_format_months(self.to_scope.months)})"
        return (f"{self.display_identity} moved {_format_section(self.from_section)} -> "
                f"{_format_section(self.to_section)}{scope}")


@dataclass
class ScopeChange(_PairedFinding):
    """A rule whose effective partitions changed without moving to another section.

    This happens when a section's own scope declaration changes, or when a rule's own scope field changes. It is also
    where a content-paired move is reported when
    :attr:`LineageOptions.require_identity_for_moves` is set.
    """

    def __str__(self) -> str:
        return (f"{self.display_identity} scope {_format_months(self.from_scope.months)} -> "
                f"{_format_months(self.to_scope.months)}")


@dataclass
class AmbiguousScopeChange:
    """A definite partition change for rule content whose individual pairing is ambiguous.

    When two or more identical rules exist on a side and no reliable identity distinguishes them, more than one
    pairing is equally consistent with the evidence. The report does not choose one by similarity. It still reports
    the months that the content was read for before and after the change, because those sets are independent of the
    pairing.
    """

    signature: Any
    content: Any
    from_scopes: tuple[Scope, ...]
    to_scopes: tuple[Scope, ...]
    from_paths: tuple[tuple[Any, ...], ...]
    to_paths: tuple[tuple[Any, ...], ...]
    from_nodes: tuple[Any, ...] = ()
    to_nodes: tuple[Any, ...] = ()
    candidate_pairs: int = 0

    @property
    def content_label(self) -> str:
        """A readable label for the ambiguous content."""
        if isinstance(self.content, Mapping):
            for key in ("id", "name", "condition", "pattern", "description"):
                if key in self.content and self.content[key] not in (None, ""):
                    return str(self.content[key])
        return f"content:{hash(self.signature) & 0xFFFFFFFF:08x}"

    @property
    def from_months(self) -> tuple[str, ...]:
        """The union of the months the content was read for before the change."""
        return _sorted_months(month for scope in self.from_scopes for month in scope.months)

    @property
    def to_months(self) -> tuple[str, ...]:
        """The union of the months the content is read for after the change."""
        return _sorted_months(month for scope in self.to_scopes for month in scope.months)

    @property
    def added_months(self) -> tuple[str, ...]:
        """Months read after the change that were not read before it."""
        return _sorted_months(set(self.to_months) - set(self.from_months))

    @property
    def removed_months(self) -> tuple[str, ...]:
        """Months read before the change that are no longer read."""
        return _sorted_months(set(self.from_months) - set(self.to_months))

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable representation."""
        return {
            "content": self.content,
            "content_label": self.content_label,
            "from_months": list(self.from_months),
            "to_months": list(self.to_months),
            "added_months": list(self.added_months),
            "removed_months": list(self.removed_months),
            "from_scopes": [scope.to_dict() for scope in self.from_scopes],
            "to_scopes": [scope.to_dict() for scope in self.to_scopes],
            "from_paths": [_format_path(path) for path in self.from_paths],
            "to_paths": [_format_path(path) for path in self.to_paths],
            "candidate_pairs": self.candidate_pairs,
            "definite_move": False,
            "definite_scope_change": True,
        }

    def __str__(self) -> str:
        return (f"ambiguous {self.content_label}: "
                f"{_format_months(self.from_months)} -> {_format_months(self.to_months)}")


@dataclass
class RulePresence:
    """A rule present on only one side of the comparison."""

    identity: Any
    path: tuple[Any, ...]
    section: tuple[str, ...]
    scope: Scope
    content: Any
    node: Any = None
    present_in: str = "from"
    content_label: str = ""

    @property
    def rule_id(self) -> Any:
        """An alias for :attr:`identity`."""
        return self.identity

    @property
    def display_identity(self) -> str:
        """A printable identity."""
        return str(self.identity) if self.identity is not None else self.content_label

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable representation."""
        return {
            "identity": self.identity,
            "path": _format_path(self.path),
            "section": _format_section(self.section),
            "months": list(self.scope.months),
            "content": self.content,
            "present_in": self.present_in,
        }

    def __str__(self) -> str:
        verb = "added" if self.present_in == "to" else "removed"
        return f"{verb} {self.display_identity} at {_format_path(self.path)}"


@dataclass
class RuleProvenance:
    """The effective provenance of one rule identity across the two versions.

    A rule that is unchanged still has provenance, and the acceptance question often asks where an unchanged twin
    continues to be read. This view covers paired rules, rules present on only one side, and the candidate rules of an
    ambiguous group. For an ambiguous group the pairing is unknown, so :attr:`matched` is :const:`False` and
    :attr:`candidates` lists every rule whose content is involved.
    """

    identity: Any
    matched: bool
    content_label: str
    from_rules: tuple[RuleRecord, ...] = ()
    to_rules: tuple[RuleRecord, ...] = ()
    ambiguous: bool = False

    @property
    def rule_id(self) -> Any:
        """An alias for :attr:`identity`."""
        return self.identity

    @property
    def from_months(self) -> tuple[str, ...]:
        """The union of the months this rule was read for before the change."""
        return _sorted_months(month for record in self.from_rules for month in record.scope.months)

    @property
    def to_months(self) -> tuple[str, ...]:
        """The union of the months this rule is read for after the change."""
        return _sorted_months(month for record in self.to_rules for month in record.scope.months)

    @property
    def added_months(self) -> tuple[str, ...]:
        """Months read after the change but not before it."""
        return _sorted_months(set(self.to_months) - set(self.from_months))

    @property
    def removed_months(self) -> tuple[str, ...]:
        """Months read before the change but not after it."""
        return _sorted_months(set(self.from_months) - set(self.to_months))

    @property
    def from_sections(self) -> tuple[str, ...]:
        """The sections the rule appeared in before the change."""
        return tuple(dict.fromkeys(_format_section(record.section_path) for record in self.from_rules))

    @property
    def to_sections(self) -> tuple[str, ...]:
        """The sections the rule appears in after the change."""
        return tuple(dict.fromkeys(_format_section(record.section_path) for record in self.to_rules))

    @property
    def relocated(self) -> bool:
        """Whether a definite pairing exists and its section changed."""
        return self.matched and not self.ambiguous and self.from_sections != self.to_sections

    @property
    def candidates(self) -> tuple[RuleRecord, ...]:
        """Every rule involved, for an ambiguous group."""
        return (*self.from_rules, *self.to_rules)

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable representation."""
        return {
            "identity": self.identity,
            "matched": self.matched,
            "ambiguous": self.ambiguous,
            "content_label": self.content_label,
            "from_paths": [_format_path(record.path) for record in self.from_rules],
            "to_paths": [_format_path(record.path) for record in self.to_rules],
            "from_sections": list(self.from_sections),
            "to_sections": list(self.to_sections),
            "from_months": list(self.from_months),
            "to_months": list(self.to_months),
            "added_months": list(self.added_months),
            "removed_months": list(self.removed_months),
            "relocated": self.relocated,
        }

    def __str__(self) -> str:
        return (f"{self.identity!s}: {', '.join(self.from_sections) or '-'} "
                f"{_format_months(self.from_months)} -> {', '.join(self.to_sections) or '-'} "
                f"{_format_months(self.to_months)}")


@dataclass
class LineageReport:
    """The result of comparing two rule documents by identity, placement, and effective scope.

    Attributes:
        content_changes: Changes to fields of rules that were paired across the two versions.
        relocations: Rules that were paired but appear under a different section.
        scope_changes: Rules whose effective months changed without a relocation.
        ambiguous_scope_changes: Definite scope differences for content whose individual pairing is ambiguous.
        added: Rules present only in the destination.
        removed: Rules present only in the source.
        provenance: One :class:`RuleProvenance` per distinct rule identity (or ambiguous content group).
        from_source: A label for the source document.
        to_source: A label for the destination document.

    """

    content_changes: list[ContentChange] = field(default_factory=list)
    relocations: list[Relocation] = field(default_factory=list)
    scope_changes: list[ScopeChange] = field(default_factory=list)
    ambiguous_scope_changes: list[AmbiguousScopeChange] = field(default_factory=list)
    added: list[RulePresence] = field(default_factory=list)
    removed: list[RulePresence] = field(default_factory=list)
    provenance: list[RuleProvenance] = field(default_factory=list)
    from_rules: list[RuleRecord] = field(default_factory=list)
    to_rules: list[RuleRecord] = field(default_factory=list)
    from_source: str | None = None
    to_source: str | None = None

    @property
    def changes(self) -> list[ContentChange]:
        """An alias for :attr:`content_changes`."""
        return self.content_changes

    @property
    def content_edits(self) -> list[ContentChange]:
        """An alias for :attr:`content_changes`."""
        return self.content_changes

    @property
    def moves(self) -> list[Relocation]:
        """An alias for :attr:`relocations`."""
        return self.relocations

    @property
    def relocated(self) -> list[Relocation]:
        """An alias for :attr:`relocations`."""
        return self.relocations

    @property
    def ambiguous(self) -> list[AmbiguousScopeChange]:
        """An alias for :attr:`ambiguous_scope_changes`."""
        return self.ambiguous_scope_changes

    @property
    def ambiguous_scope_differences(self) -> list[AmbiguousScopeChange]:
        """An alias for :attr:`ambiguous_scope_changes`."""
        return self.ambiguous_scope_changes

    @property
    def findings(self) -> tuple[Any, ...]:
        """Every finding, in a stable order, as a tuple."""
        return (
            *self.content_changes,
            *self.relocations,
            *self.scope_changes,
            *self.ambiguous_scope_changes,
            *self.added,
            *self.removed,
        )

    @property
    def has_changes(self) -> bool:
        """Whether any finding was recorded."""
        return bool(self.findings)

    @property
    def is_clean(self) -> bool:
        """Whether the report recorded no findings at all."""
        return not self.has_changes

    def __len__(self) -> int:
        return len(self.findings)

    def __iter__(self) -> Iterator[Any]:
        return iter(self.findings)

    def to_dict(self) -> dict[str, Any]:
        """Returns a JSON-serializable representation of the report."""
        return {
            "from": self.from_source,
            "to": self.to_source,
            "content_changes": [change.to_dict() for change in self.content_changes],
            "relocations": [move.to_dict() for move in self.relocations],
            "scope_changes": [change.to_dict() for change in self.scope_changes],
            "ambiguous_scope_changes": [change.to_dict() for change in self.ambiguous_scope_changes],
            "added": [rule.to_dict() for rule in self.added],
            "removed": [rule.to_dict() for rule in self.removed],
            "provenance": [record.to_dict() for record in self.provenance],
        }

    def to_json(self, indent: int = 2) -> str:
        """Returns the report as JSON.

        Args:
            indent: The indentation to pass to :func:`json.dumps`.

        Returns:
            str: The JSON representation.

        """
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False, default=str)

    def render(self) -> str:
        """Returns a human-readable report."""
        lines: list[str] = []
        for change in self.content_changes:
            lines.append(str(change))
            lines.append(f"  rule: {_format_path(change.from_path)} -> {_format_path(change.to_path)}")
        for move in self.relocations:
            lines.append(str(move))
            lines.append(f"  rule: {_format_path(move.from_path)} -> {_format_path(move.to_path)}")
            lines.append(f"  months: {_format_months(move.from_scope.months)} -> "
                         f"{_format_months(move.to_scope.months)}")
        for change in self.scope_changes:
            lines.append(str(change))
            lines.append(f"  rule: {_format_path(change.from_path)} -> {_format_path(change.to_path)}")
        for change in self.ambiguous_scope_changes:
            lines.append(str(change))
            lines.append("  candidate rules: "
                         f"{', '.join(_format_path(path) for path in change.from_paths)} -> "
                         f"{', '.join(_format_path(path) for path in change.to_paths)}")
            lines.append("  individual moves are not asserted; the scope difference is definite")
        for rule in self.added:
            lines.append(str(rule))
        for rule in self.removed:
            lines.append(str(rule))
        return "\n".join(lines)

    def print(self, printer: Printer | None = None) -> None:
        """Prints the human-readable report, using the default printer if none is given."""
        if printer is None:
            from .printer import get_default_printer
            printer = get_default_printer()
        text = self.render()
        if text:
            printer.write(text)
            printer.newline()

    def __str__(self) -> str:
        return self.render()


def _looks_like_section(mapping: Mapping[str, Any], options: LineageOptions) -> bool:
    """Returns whether a mapping contains rules or nested sections."""
    if any(key in mapping for key in (*options.section_container_keys, *options.rule_container_keys)):
        return True
    if _explicit_months(mapping, options.scope_keys, options.default_section_names):
        return True
    for value in mapping.values():
        if isinstance(value, Mapping) and _identity_value(value, options.identity_keys) is not None:
            return True
    return False


def _key_months(key: Any, options: LineageOptions) -> tuple[str, ...]:
    """Returns the months named by a section key, if any."""
    if not isinstance(key, str):
        return ()
    return tuple(label for label in _parse_month_value(key, options.default_section_names) if label != UNIVERSAL_MONTH)


class _RuleWalker:
    """Walks one input tree and records every rule with its path, section, and inherited scope."""

    def __init__(self, value: Any, options: LineageOptions, root_months: tuple[str, ...], nodes: dict[tuple[Any, ...], Any]):
        self.value = value
        self.options = options
        self.root_months = root_months
        self.nodes = nodes
        self.rules: list[RuleRecord] = []
        self._container_key: Any = None

    def walk(self) -> list[RuleRecord]:
        """Records and returns every rule in the document."""
        self._walk(
            self.value,
            path=(),
            section_path=(),
            scope=Scope(self.root_months, "root"),
            key=None,
            container_key=None,
        )
        return self.rules

    def _is_rule(self, mapping: Mapping[str, Any], path: tuple[Any, ...], container_key: Any) -> bool:
        if self.options.is_rule is not None:
            return bool(self.options.is_rule(mapping, path))
        has_rule_container = any(key in mapping for key in self.options.rule_container_keys)
        structural_keys = self.options.section_container_keys - frozenset(self.options.scope_keys)
        has_structural_container = any(key in mapping for key in structural_keys)
        if _identity_value(mapping, self.options.identity_keys) is not None:
            # A rule may also carry a ``months`` field. ``months`` and ``partitions`` are scope fields, not structural
            # section containers, so they cannot disqualify an identity-bearing mapping. A section that nests rules
            # under ``children``, ``sections``, or ``groups`` is still a section even though it has an identity.
            return not has_rule_container and not has_structural_container
        if container_key not in self.options.rule_container_keys or has_rule_container:
            return False
        # ``"rules": {"strip-blank-lines": {...}}`` is a container keyed by rule name, not one rule. Its children are
        # the rules. A rule body's own fields are scalars or lists, so a mapping of mappings is the container.
        return not _is_keyed_rule_container(mapping)

    def _section_scope(
            self,
            mapping: Mapping[str, Any],
            path: tuple[Any, ...],
            section_path: tuple[str, ...],
            inherited: Scope,
            key: Any,
    ) -> tuple[Scope, str | None, bool]:
        """Returns the effective scope of a mapping, its section name, and whether it is a section."""
        if self.options.scope is not None:
            custom = self.options.scope(mapping, path, section_path)
            if custom is not None:
                return Scope(_sorted_months(custom), "declared"), _section_name(key, mapping), True

        name = _section_name(key, mapping)
        months = _explicit_months(mapping, self.options.scope_keys, self.options.default_section_names)
        if months:
            return Scope(months, "declared"), name, True
        if name is not None and name.lower() in self.options.default_section_names:
            return Scope(self.root_months, "root"), name, True
        key_months = _key_months(key, self.options)
        if key_months:
            return Scope(key_months, "section_name"), name, True
        if name is not None:
            name_months = tuple(
                month for month in _parse_month_value(name, self.options.default_section_names)
                if month != UNIVERSAL_MONTH
            )
            if name_months:
                return Scope(name_months, "section_name"), name, True
        return inherited, name, _looks_like_section(mapping, self.options)

    def _walk(
            self,
            value: Any,
            path: tuple[Any, ...],
            section_path: tuple[str, ...],
            scope: Scope,
            key: Any,
            container_key: Any,
    ) -> None:
        if isinstance(value, Mapping):
            if self._is_rule(value, path, container_key):
                identity_value = _identity_value(value, self.options.identity_keys)
                if identity_value is not None:
                    identity = identity_value[1]
                    identity_key = identity_value[0]
                    reliable_identity = True
                elif container_key in self.options.rule_container_keys and isinstance(key, str):
                    # A rule set keyed by name, such as {"rules": {"strip-blank-lines": {...}}}. The key is the
                    # identity the document itself uses.
                    identity = key
                    identity_key = None
                    reliable_identity = True
                else:
                    identity = None
                    identity_key = None
                    reliable_identity = False
                raw = dict(value)
                rule_months = _explicit_months(value, self.options.scope_keys, self.options.default_section_names)
                self.rules.append(RuleRecord(
                    identity=identity,
                    identity_key=identity_key,
                    reliable_identity=reliable_identity,
                    signature=self.options.content_signature(raw),
                    raw=raw,
                    path=path,
                    section_path=section_path,
                    scope=Scope(rule_months, "declared") if rule_months else scope,
                    node=self.nodes.get(path),
                ))
                return

            mapping_scope, name, is_section = self._section_scope(value, path, section_path, scope, key)
            child_section_path = section_path
            if is_section and name is not None:
                child_section_path = (*section_path, name)
            keyed_rules = container_key in self.options.rule_container_keys and _is_keyed_rule_container(value)
            for child_key, child in value.items():
                self._walk(
                    child,
                    path=(*path, child_key),
                    section_path=child_section_path,
                    scope=mapping_scope,
                    key=child_key,
                    container_key=container_key if keyed_rules else child_key,
                )
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                self._walk(
                    item,
                    path=(*path, index),
                    section_path=section_path,
                    scope=scope,
                    key=index,
                    container_key=container_key,
                )


def _is_keyed_rule_container(mapping: Mapping[str, Any]) -> bool:
    """Returns whether a mapping maps rule names directly to mapping bodies.

    ``{"strip-blank-lines": {"condition": ..., "action": ...}}`` is keyed by rule name. A rule body such as
    ``{"condition": "x", "action": "drop"}`` has only scalar or list values, so it is not mistaken for a container.
    """
    if not mapping:
        return False
    for child in mapping.values():
        if not isinstance(child, Mapping) or not child:
            return False
        if any(isinstance(value, Mapping) for value in child.values()):
            return False
    return True


def _section_name(key: Any, mapping: Mapping[str, Any] | None = None) -> str | None:
    """Returns the name of a section mapping.

    A list index is not a name; a section in a list must declare ``name`` to be named.
    """
    if mapping is not None:
        name = mapping.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    if not isinstance(key, str):
        return None
    return key


def _collect_months(value: Any, options: LineageOptions) -> set[str]:
    """Collects every month label declared by fields or section names in a document."""
    months: set[str] = set()

    def walk(item: Any, key: Any = None, container_key: Any = None):
        if isinstance(item, Mapping):
            months.update(label for label in _explicit_months(
                item, options.scope_keys, options.default_section_names
            ) if label != UNIVERSAL_MONTH)
            if _is_section_like(item, options, key, container_key):
                months.update(_key_months(key, options))
            for child_key, child in item.items():
                walk(child, child_key, child_key)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child, None, container_key)

    walk(value)
    return months


def _is_section_like(value: Any, options: LineageOptions, key: Any, container_key: Any) -> bool:
    """A side-effect-free section test used only for month collection."""
    if not isinstance(value, Mapping):
        return False
    if container_key in options.rule_container_keys and _identity_value(value, options.identity_keys) is None:
        return False
    return _looks_like_section(value, options) or key in options.section_container_keys


def _records(value: Any, options: LineageOptions, root_months: tuple[str, ...]) -> list[RuleRecord]:
    """Walks one document and returns its rule records."""
    plain = _normalize(value)
    nodes: dict[tuple[Any, ...], Any] = {}
    _node_walk(value, (), nodes)
    return _RuleWalker(plain, options, root_months, nodes).walk()


def _pair_identity(
        from_rules: Sequence[RuleRecord],
        to_rules: Sequence[RuleRecord],
        options: LineageOptions,
) -> tuple[
    list[tuple[RuleRecord, RuleRecord]],
    list[RuleRecord],
    list[RuleRecord],
    list[tuple[Any, list[RuleRecord], list[RuleRecord]]],
]:
    """Pairs rules that have exactly one occurrence of the same reliable identity on each side.

    A duplicated identity is not reliable evidence of which copy is which, so those records are returned separately
    instead of being paired arbitrarily. They then fall through to exact-content grouping, which still reports a
    definite scope difference when the content is equal but paired with more than one candidate.
    """
    from_by_id: dict[Any, list[RuleRecord]] = defaultdict(list)
    to_by_id: dict[Any, list[RuleRecord]] = defaultdict(list)
    for record in from_rules:
        if record.reliable_identity:
            from_by_id[record.identity].append(record)
    for record in to_rules:
        if record.reliable_identity:
            to_by_id[record.identity].append(record)

    pairs: list[tuple[RuleRecord, RuleRecord]] = []
    duplicates: list[tuple[Any, list[RuleRecord], list[RuleRecord]]] = []
    matched_from: set[int] = set()
    matched_to: set[int] = set()
    for identity, from_matches in from_by_id.items():
        to_matches = to_by_id.get(identity, [])
        if not to_matches:
            continue
        if len(from_matches) == 1 and len(to_matches) == 1:
            pairs.append((from_matches[0], to_matches[0]))
            matched_from.add(id(from_matches[0]))
            matched_to.add(id(to_matches[0]))
        elif options.trust_duplicate_identities:
            for from_record, to_record in zip(from_matches, to_matches, strict=False):
                pairs.append((from_record, to_record))
                matched_from.add(id(from_record))
                matched_to.add(id(to_record))
        else:
            duplicates.append((identity, list(from_matches), list(to_matches)))

    unmatched_from = [record for record in from_rules if id(record) not in matched_from]
    unmatched_to = [record for record in to_rules if id(record) not in matched_to]
    return pairs, unmatched_from, unmatched_to, duplicates


def _group_by_signature(from_rules: Sequence[RuleRecord], to_rules: Sequence[RuleRecord]):
    """Groups two sets of unmatched records by content signature."""
    from_by_signature: dict[Any, list[RuleRecord]] = defaultdict(list)
    to_by_signature: dict[Any, list[RuleRecord]] = defaultdict(list)
    for record in from_rules:
        from_by_signature[record.signature].append(record)
    for record in to_rules:
        to_by_signature[record.signature].append(record)
    for signature in from_by_signature:
        if signature in to_by_signature:
            yield signature, from_by_signature[signature], to_by_signature[signature]


def _ambiguous_scope_change(
        signature: Any,
        from_records: Sequence[RuleRecord],
        to_records: Sequence[RuleRecord],
) -> AmbiguousScopeChange | None:
    """Builds an ambiguous scope change, or returns :const:`None` if the scopes agree."""
    from_scopes = tuple(sorted({(record.scope.months, record.scope.source) for record in from_records}))
    to_scopes = tuple(sorted({(record.scope.months, record.scope.source) for record in to_records}))
    from_months = _sorted_months(month for months, _ in from_scopes for month in months)
    to_months = _sorted_months(month for months, _ in to_scopes for month in months)
    if from_months == to_months:
        return None
    content = from_records[0].raw if from_records else {}
    return AmbiguousScopeChange(
        signature=signature,
        content=content,
        from_scopes=tuple(Scope(months, source) for months, source in from_scopes),
        to_scopes=tuple(Scope(months, source) for months, source in to_scopes),
        from_paths=tuple(record.path for record in from_records),
        to_paths=tuple(record.path for record in to_records),
        from_nodes=tuple(record.node for record in from_records),
        to_nodes=tuple(record.node for record in to_records),
        candidate_pairs=len(from_records) * len(to_records),
    )


def _content_changes(before: RuleRecord, after: RuleRecord, options: LineageOptions, matched_by: str) -> list[ContentChange]:
    """Builds content changes for one pair of rules."""
    label = before.content_label if before.identity is None else ""
    return [
        ContentChange(
            identity=before.identity if before.identity is not None else after.identity,
            from_path=before.path,
            to_path=after.path,
            field=field,
            before=old,
            after=new,
            from_section=before.section_path,
            to_section=after.section_path,
            from_node=before.node,
            to_node=after.node,
            matched_by=matched_by,
            content_label=label,
        )
        for field, old, new in options.content_diff(before.raw, after.raw)
    ]


def _load(value: Any, label: str | None) -> tuple[Any, str | None]:
    """Loads a path or returns an in-memory value unchanged."""
    if isinstance(value, (str, os.PathLike)):
        path = os.fspath(value)
        from . import graphtage as graphtage_module
        try:
            filetype = graphtage_module.get_filetype(path)
        except ValueError as e:
            raise LineageError(f"Could not determine the filetype of {path}: {e!s}") from e
        try:
            tree = filetype.build_tree(path)
        except Exception as e:
            raise LineageError(f"Could not parse {path}: {e!s}") from e
        return tree, label if label is not None else path
    return value, label


def lineage_report(
        from_value: Any,
        to_value: Any,
        options: LineageOptions | None = None,
        *,
        from_source: str | None = None,
        to_source: str | None = None,
) -> LineageReport:
    """Compares two rule documents by identity, placement, and effective partition scope.

    Args:
        from_value: The source document. This may be a :class:`graphtage.TreeNode`, a Python :class:`dict`/``list``,
            or a path to a file that Graphtage can parse.
        to_value: The destination document, in any of the same forms.
        options: How to interpret identities and scopes. Defaults to :class:`LineageOptions`.
        from_source: A label for the source in the report. Defaults to a file path when one is given.
        to_source: A label for the destination in the report.

    Returns:
        LineageReport: The provenance-aware report.

    Raises:
        LineageError: If a file cannot be parsed, or if an input is not a tree-like document.

    """
    if options is None:
        options = LineageOptions()
    from_value, from_label = _load(from_value, from_source)
    to_value, to_label = _load(to_value, to_source)
    from_plain = _normalize(from_value)
    to_plain = _normalize(to_value)

    if options.root_months is not None:
        root_months = options.root_months
    else:
        declared = _collect_months(from_plain, options) | _collect_months(to_plain, options)
        root_months = _sorted_months(declared) if declared else (UNIVERSAL_MONTH,)

    from_rules = _records(from_value, options, root_months)
    to_rules = _records(to_value, options, root_months)

    report = LineageReport(
        from_source=from_label,
        to_source=to_label,
        from_rules=from_rules,
        to_rules=to_rules,
    )
    identity_pairs, pending_from, pending_to, duplicate_identities = _pair_identity(from_rules, to_rules, options)
    duplicate_by_record: dict[int, tuple[Any, list[RuleRecord], list[RuleRecord]]] = {}
    for duplicate in duplicate_identities:
        _, from_records, to_records = duplicate
        for record in (*from_records, *to_records):
            duplicate_by_record[id(record)] = duplicate

    content_pairs: list[tuple[RuleRecord, RuleRecord]] = []
    ambiguous_groups: list[tuple[Any, Sequence[RuleRecord], Sequence[RuleRecord]]] = []
    grouped_from: set[int] = set()
    grouped_to: set[int] = set()
    for signature, from_group, to_group in _group_by_signature(pending_from, pending_to):
        grouped_from.update(id(record) for record in from_group)
        grouped_to.update(id(record) for record in to_group)
        if len(from_group) == 1 and len(to_group) == 1:
            content_pairs.append((from_group[0], to_group[0]))
        else:
            ambiguous_groups.append((signature, from_group, to_group))

    for before, after in identity_pairs:
        report.content_changes.extend(_content_changes(before, after, options, "identity"))
        if before.section_path != after.section_path:
            report.relocations.append(Relocation(
                identity=before.identity,
                from_path=before.path,
                to_path=after.path,
                from_section=before.section_path,
                to_section=after.section_path,
                from_scope=before.scope,
                to_scope=after.scope,
                matched_by="identity",
                from_node=before.node,
                to_node=after.node,
            ))
        elif before.scope != after.scope:
            report.scope_changes.append(ScopeChange(
                identity=before.identity,
                from_path=before.path,
                to_path=after.path,
                from_section=before.section_path,
                to_section=after.section_path,
                from_scope=before.scope,
                to_scope=after.scope,
                matched_by="identity",
                from_node=before.node,
                to_node=after.node,
            ))

    for before, after in content_pairs:
        report.content_changes.extend(_content_changes(before, after, options, "content"))
        if before.section_path != after.section_path and not options.require_identity_for_moves:
            report.relocations.append(Relocation(
                identity=before.identity if before.identity is not None else before.content_label,
                from_path=before.path,
                to_path=after.path,
                from_section=before.section_path,
                to_section=after.section_path,
                from_scope=before.scope,
                to_scope=after.scope,
                matched_by="content",
                from_node=before.node,
                to_node=after.node,
                content_label=before.content_label,
            ))
        elif before.scope != after.scope:
            report.scope_changes.append(ScopeChange(
                identity=before.identity if before.identity is not None else after.identity,
                from_path=before.path,
                to_path=after.path,
                from_section=before.section_path,
                to_section=after.section_path,
                from_scope=before.scope,
                to_scope=after.scope,
                matched_by="content",
                from_node=before.node,
                to_node=after.node,
                content_label=before.content_label,
            ))

    for signature, from_group, to_group in ambiguous_groups:
        change = _ambiguous_scope_change(signature, from_group, to_group)
        if change is not None:
            report.ambiguous_scope_changes.append(change)
        identity = None
        for record in (*from_group, *to_group):
            duplicate = duplicate_by_record.get(id(record))
            if duplicate is not None and identity is None:
                identity = duplicate[0]
        report.provenance.append(RuleProvenance(
            identity=identity,
            matched=False,
            content_label=from_group[0].content_label,
            from_rules=tuple(from_group),
            to_rules=tuple(to_group),
            ambiguous=True,
        ))

    for before, after in (*identity_pairs, *content_pairs):
        report.provenance.append(RuleProvenance(
            identity=before.identity if before.identity is not None else before.content_label,
            matched=True,
            content_label=before.content_label,
            from_rules=(before,),
            to_rules=(after,),
        ))

    for record in pending_from:
        if id(record) in grouped_from:
            continue
        report.provenance.append(RuleProvenance(
            identity=record.identity if record.identity is not None else record.content_label,
            matched=False,
            content_label=record.content_label,
            from_rules=(record,),
        ))
        report.removed.append(RulePresence(
            identity=record.identity,
            path=record.path,
            section=record.section_path,
            scope=record.scope,
            content=record.raw,
            node=record.node,
            present_in="from",
            content_label=record.content_label,
        ))
    for record in pending_to:
        if id(record) in grouped_to:
            continue
        report.provenance.append(RuleProvenance(
            identity=record.identity if record.identity is not None else record.content_label,
            matched=False,
            content_label=record.content_label,
            to_rules=(record,),
        ))
        report.added.append(RulePresence(
            identity=record.identity,
            path=record.path,
            section=record.section_path,
            scope=record.scope,
            content=record.raw,
            node=record.node,
            present_in="to",
            content_label=record.content_label,
        ))

    return report


def build_report(
        from_value: Any,
        to_value: Any,
        options: LineageOptions | None = None,
        *,
        from_source: str | None = None,
        to_source: str | None = None,
) -> LineageReport:
    """An alias for :func:`lineage_report`."""
    return lineage_report(from_value, to_value, options=options, from_source=from_source, to_source=to_source)


def report(
        from_value: Any,
        to_value: Any,
        options: LineageOptions | None = None,
        *,
        from_source: str | None = None,
        to_source: str | None = None,
) -> LineageReport:
    """An alias for :func:`lineage_report`."""
    return lineage_report(from_value, to_value, options=options, from_source=from_source, to_source=to_source)


def relocation_report(
        from_value: Any,
        to_value: Any,
        options: LineageOptions | None = None,
        *,
        from_source: str | None = None,
        to_source: str | None = None,
) -> LineageReport:
    """An alias for :func:`lineage_report`."""
    return lineage_report(from_value, to_value, options=options, from_source=from_source, to_source=to_source)


def diff_lineage(
        from_value: Any,
        to_value: Any,
        options: LineageOptions | None = None,
        *,
        from_source: str | None = None,
        to_source: str | None = None,
) -> LineageReport:
    """An alias for :func:`lineage_report`."""
    return lineage_report(from_value, to_value, options=options, from_source=from_source, to_source=to_source)


def acceptance_report(
        from_value: Any,
        to_value: Any,
        options: LineageOptions | None = None,
        *,
        from_source: str | None = None,
        to_source: str | None = None,
) -> LineageReport:
    """An alias for :func:`lineage_report`."""
    return lineage_report(from_value, to_value, options=options, from_source=from_source, to_source=to_source)


# Common names for the same report type. They are aliases rather than subclasses so that ``isinstance`` works no
# matter which name a caller discovered first.
Lineage = LineageReport
RelocationReport = LineageReport
AcceptanceReport = LineageReport
Report = LineageReport
ReportOptions = LineageOptions


def main(argv: Sequence[str] | None = None) -> int:
    """Runs the provenance-aware report over two files.

    Args:
        argv: The command line arguments, including the program name. Defaults to :data:`sys.argv`.

    Returns:
        int: ``0`` when no finding was recorded, ``1`` when the documents differ, and ``2`` when they could not be
        read or interpreted.

    """
    parser = argparse.ArgumentParser(
        prog="graphtage-lineage",
        description="report rule content changes, relocations, and source-partition scope changes",
    )
    parser.add_argument("FROM_PATH", help="the source document; pass '-' to read from STDIN")
    parser.add_argument("TO_PATH", help="the document to compare against; pass '-' to read from STDIN")
    parser.add_argument(
        "--identity",
        action="append",
        default=None,
        help="a field name that carries a stable rule identity; may be repeated (default: id, rule_id, source_id, "
             "source, key)",
    )
    parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    parser.add_argument("--no-color", action="store_true", help="accepted for symmetry with graphtage")
    args = parser.parse_args(argv[1:] if argv is not None else sys.argv[1:])

    from .printer import enable_ansi_support
    from .utils import Tempfile

    enable_ansi_support()

    def open_path(path: str):
        if path == "-":
            return Tempfile(sys.stdin.buffer.read())
        return _NullContext(path)

    try:
        with open_path(args.FROM_PATH) as from_path, open_path(args.TO_PATH) as to_path:
            report_object = lineage_report(
                from_path,
                to_path,
                options=LineageOptions(identity=args.identity) if args.identity is not None else None,
                from_source=args.FROM_PATH,
                to_source=args.TO_PATH,
            )
    except (LineageError, OSError) as e:
        sys.stderr.write(f"Error: {e!s}\n")
        return 2

    if args.json:
        sys.stdout.write(report_object.to_json())
        sys.stdout.write("\n")
    else:
        printer = Printer(sys.stdout, ansi_color=False, quiet=True)
        with printer:
            report_object.print(printer)
    return 1 if report_object.has_changes else 0


class _NullContext:
    """A context manager that yields its value unchanged."""

    def __init__(self, value: Any):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


__all__ = (
    "AcceptanceReport",
    "AmbiguousScopeChange",
    "ContentChange",
    "Lineage",
    "LineageError",
    "LineageOptions",
    "LineageReport",
    "Relocation",
    "RelocationReport",
    "Report",
    "ReportOptions",
    "RulePresence",
    "RuleProvenance",
    "Scope",
    "ScopeChange",
    "acceptance_report",
    "build_report",
    "diff_lineage",
    "lineage_report",
    "main",
    "relocation_report",
    "report",
)


if __name__ == "__main__":
    sys.exit(main())
