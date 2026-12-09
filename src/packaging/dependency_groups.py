# This file is dual licensed under the terms of the Apache License, Version
# 2.0, and the BSD License. See the LICENSE file in the root of this repository
# for complete details.
from __future__ import annotations

__lazy_modules__ = {
    "collections.abc",
    f"{__spec__.parent}.errors",
    f"{__spec__.parent}.requirements",
}

import copy
import re
import threading
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from .errors import _ErrorCollector
from .requirements import InvalidRequirement, Requirement

__all__ = [
    "ApprovalService",
    "ApprovalSheet",
    "CyclicDependencyGroup",
    "DependencyGroupCatalog",
    "DependencyGroupInclude",
    "DependencyGroupResolver",
    "DependencyGroupVersions",
    "DependencyOccurrence",
    "DependencyReference",
    "DependencyReferenceHop",
    "DuplicateGroupNames",
    "ExpansionPlan",
    "InvalidDependencyGroupObject",
    "ReviewSheet",
    "ReviewSnapshot",
    "ReviewWindow",
    "open_review_sheet",
    "resolve_dependency_groups",
]


def __dir__() -> list[str]:
    return __all__


# -----------
# Error Types
# -----------


class DuplicateGroupNames(ValueError):
    """
    The same dependency groups were defined twice, with different non-normalized names.

    .. versionadded:: 26.1
    """


class CyclicDependencyGroup(ValueError):
    """
    The dependency group includes form a cycle.

    .. versionadded:: 26.1
    """

    def __init__(self, requested_group: str, group: str, include_group: str) -> None:
        self.requested_group = requested_group
        self.group = group
        self.include_group = include_group

        if include_group == group:
            reason = f"{group} includes itself"
        else:
            reason = f"{include_group} -> {group}, {group} -> {include_group}"
        super().__init__(
            "Cyclic dependency group include while resolving "
            f"{requested_group}: {reason}"
        )

    # Support pickling; ``args`` does not match ``__init__``'s signature.
    def __reduce__(self) -> tuple[type[CyclicDependencyGroup], tuple[str, str, str]]:
        return (self.__class__, (self.requested_group, self.group, self.include_group))


# in the PEP 735 spec, the tables in dependency group lists were described as
# "Dependency Object Specifiers", but the only defined type of object was a
# "Dependency Group Include" -- hence the naming of this error as "Object"
class InvalidDependencyGroupObject(ValueError):
    """
    A member of a dependency group was identified as a dict, but was not in a valid
    format.

    .. versionadded:: 26.1
    """


# ------------------------
# Object Model & Interface
# ------------------------


class DependencyGroupInclude:
    """
    A reference to another dependency group by name.

    .. versionadded:: 26.1
    """

    __slots__ = ("include_group",)

    def __init__(self, include_group: str) -> None:
        """
        Initialize a DependencyGroupInclude.

        :param include_group: The name of the group referred to by this include.
        """
        self.include_group = include_group

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.include_group!r})"


class DependencyGroupResolver:
    """
    A resolver for Dependency Group data.

    This class handles caching, name normalization, cycle detection, and other
    parsing requirements. There are only two public methods for exploring the data:
    ``lookup()`` and ``resolve()``.

    :param dependency_groups: A mapping, as provided via pyproject
        ``[dependency-groups]``.

    .. versionadded:: 26.1
    """

    def __init__(
        self,
        dependency_groups: Mapping[str, Sequence[str | Mapping[str, str]]],
        *,
        parse_pool: dict[
            tuple[str, str], tuple[Requirement | DependencyGroupInclude, ...]
        ]
        | None = None,
    ) -> None:
        errors = _ErrorCollector()

        self.dependency_groups = _normalize_group_names(dependency_groups, errors)

        # a map of group names to parsed data
        self._parsed_groups: dict[
            str, tuple[Requirement | DependencyGroupInclude, ...]
        ] = {}
        # a cache of completed resolutions to Requirement lists
        self._resolve_cache: dict[str, tuple[Requirement, ...]] = {}
        # An optional content-addressed pool shared between resolvers (for
        # example the versions of a case). Unchanged group contents reuse the
        # parsed tuple, including the immutable Requirement templates.
        self._parse_pool = parse_pool

        errors.finalize("[dependency-groups] data was invalid")

    def lookup(self, group: str) -> tuple[Requirement | DependencyGroupInclude, ...]:
        """
        Lookup a group name, returning the parsed dependency data for that group.
        This will not resolve includes.

        :param group: the name of the group to lookup
        """
        group = _normalize_name(group)

        with _ErrorCollector().on_exit(
            f"[dependency-groups] data for {group!r} was malformed"
        ) as errors:
            return self._parse_group(group, errors)

    def resolve(self, group: str) -> tuple[Requirement, ...]:
        """
        Resolve a dependency group to a list of requirements.

        :param group: the name of the group to resolve
        """
        group = _normalize_name(group)

        if group not in self._resolve_cache:
            with _ErrorCollector().on_exit(
                f"[dependency-groups] data for {group!r} was malformed"
            ) as errors:
                self._validate(group, group, [], set(), errors)

        return self._resolve(group)

    def _validate(
        self,
        group: str,
        requested_group: str,
        stack: list[str],
        visited: set[str],
        errors: _ErrorCollector,
    ) -> None:
        """
        Parse every group reachable from ``group`` exactly once and record parse
        errors and include cycles in ``errors``.

        :param group: The normalized name of the group to validate.
        :param requested_group: The group which was used in the original, user-facing
            request.
        :param stack: The groups on the current include path.
        :param visited: The groups which were already validated in this call.
        :param errors: An error collector in active use.
        """
        visited.add(group)
        stack.append(group)
        for item in self._parse_group(group, errors):
            if isinstance(item, DependencyGroupInclude):
                include_group = _normalize_name(item.include_group)
                if include_group in stack:
                    errors.error(
                        CyclicDependencyGroup(requested_group, group, include_group)
                    )
                elif include_group not in visited:
                    self._validate(
                        include_group, requested_group, stack, visited, errors
                    )
        stack.pop()

    def _resolve(self, group: str) -> tuple[Requirement, ...]:
        """
        Resolve a group which ``_validate`` accepted, using the cache.

        :param group: The normalized name of the group to resolve.
        """
        if group not in self._resolve_cache:
            resolved: list[Requirement] = []
            for item in self._parsed_groups[group]:
                if isinstance(item, Requirement):
                    resolved.append(item)
                else:
                    resolved.extend(self._resolve(_normalize_name(item.include_group)))
            self._resolve_cache[group] = tuple(resolved)
        return self._resolve_cache[group]

    def _parse_group(
        self, group: str, errors: _ErrorCollector
    ) -> tuple[Requirement | DependencyGroupInclude, ...]:
        # short circuit -- never do the work twice
        if group in self._parsed_groups:
            return self._parsed_groups[group]

        if group not in self.dependency_groups:
            errors.error(LookupError(f"Dependency group '{group}' not found"))
            return ()

        raw_group = self.dependency_groups[group]
        if isinstance(raw_group, str):
            errors.error(
                TypeError(
                    f"Dependency group {group!r} contained a string rather than a list."
                )
            )
            return ()

        if not isinstance(raw_group, Sequence):
            errors.error(
                TypeError(f"Dependency group {group!r} is not a sequence type.")
            )
            return ()

        pool_key: tuple[str, str] | None = None
        if self._parse_pool is not None:
            pool_key = (group, _dependency_group_content_key(raw_group))
            shared_parsed = self._parse_pool.get(pool_key)
            if shared_parsed is not None:
                self._parsed_groups[group] = shared_parsed
                return shared_parsed

        elements: list[Requirement | DependencyGroupInclude] = []
        error_count_before_parse = len(errors.errors)
        for item in raw_group:
            if isinstance(item, str):
                # packaging.requirements.Requirement parsing ensures that this is a
                # valid PEP 508 Dependency Specifier. Collect InvalidRequirement
                # if it throws that.
                with errors.collect(InvalidRequirement):
                    elements.append(Requirement(item))
            elif isinstance(item, Mapping):
                if tuple(item.keys()) != ("include-group",):
                    errors.error(
                        InvalidDependencyGroupObject(
                            f"Invalid dependency group item: {item!r}"
                        )
                    )
                else:
                    include_group = item["include-group"]
                    if not isinstance(include_group, str):
                        msg = (
                            "Dependency group include-group value is not a string: "
                            f"{item!r}"
                        )
                        errors.error(TypeError(msg))
                    else:
                        elements.append(
                            DependencyGroupInclude(include_group=include_group)
                        )
            else:
                errors.error(TypeError(f"Invalid dependency group item: {item!r}"))

        # Return valid includes for validation even if other items failed.
        # Cache only complete, successful parses.
        parsed = tuple(elements)
        if len(errors.errors) == error_count_before_parse:
            self._parsed_groups[group] = parsed
            if self._parse_pool is not None and pool_key is not None:
                self._parse_pool[pool_key] = parsed
        return parsed


# --------------------
# Functional Interface
# --------------------


def resolve_dependency_groups(
    dependency_groups: Mapping[str, Sequence[str | Mapping[str, str]]], /, *groups: str
) -> tuple[str, ...]:
    """
    Resolve a dependency group to a tuple of requirements, as strings.

    :param dependency_groups: the parsed contents of the ``[dependency-groups]`` table
        from ``pyproject.toml``
    :param groups: the name of the group(s) to resolve

    .. versionadded:: 26.1
    """
    resolver = DependencyGroupResolver(dependency_groups)
    return tuple(str(r) for group in groups for r in resolver.resolve(group))


# -------------------------------------------------------------
# Approval sheets: per-occurrence trial values and shared cases
# -------------------------------------------------------------
#
# The resolver above expands a group table into canonical requirement
# objects and caches them by normalized group name. That is exactly right
# for a plain expansion, but an approval service opens many "review sheets"
# (windows) over one large case and lets an approver trial-edit individual
# dependency items. Two properties then matter:
#
# * every *occurrence* of a dependency in an ordered expansion is a distinct
#   item with its own trial value -- the same group reached through two
#   differently-spelled includes from different scopes, or the same
#   requirement written directly next to an include, must not share editable
#   state;
# * all windows share one immutable loaded case (parsed graph and expansion
#   skeleton), so memory stays proportional to one case plus per-sheet state,
#   while each sheet's edits are isolated.
#
# Provenance is kept separately from the editable value: a
# :class:`DependencyOccurrence` always points at its
# :class:`DependencyReference`, which records the original raw requirement
# site and every include edge (with the spellings and indices as written).


class DependencyReferenceHop:
    """
    One include edge on the path from a requested root group to the group
    that directly contains an expanded dependency.

    The include spelling is preserved exactly as written at the reference
    site; graph resolution uses the normalized :attr:`target` name.

    .. versionadded:: 26.4
    """

    __slots__ = (
        "declared_group",
        "group",
        "include_group",
        "index",
        "target",
        "target_declared",
    )

    def __init__(
        self,
        *,
        group: str,
        declared_group: str,
        index: int,
        include_group: str,
        target: str,
        target_declared: str,
    ) -> None:
        self.group = group
        """Normalized name of the group containing the include site."""
        self.declared_group = declared_group
        """Original key used to declare the containing group."""
        self.index = index
        """Position of the include object in the containing group's list."""
        self.include_group = include_group
        """The include-group spelling exactly as written."""
        self.target = target
        """Normalized name of the included group."""
        self.target_declared = target_declared
        """Original key used to declare the included group."""

    def _as_tuple(self) -> tuple[Any, ...]:
        return (
            self.group,
            self.declared_group,
            self.index,
            self.include_group,
            self.target,
            self.target_declared,
        )

    def __repr__(self) -> str:
        return (
            "DependencyReferenceHop("
            f"group={self.declared_group!r}, index={self.index}, "
            f"include_group={self.include_group!r} -> {self.target!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DependencyReferenceHop):
            return NotImplemented
        return self._as_tuple() == other._as_tuple()

    def __hash__(self) -> int:
        return hash(self._as_tuple())


class DependencyReference:
    """
    The original reference location of one dependency occurrence.

    The terminal fields locate the raw requirement string in its declaring
    group; :attr:`hops` records the include chain traversed to reach that
    group. Names are normalized for resolution but the original spellings
    and list indices are retained, so a query can always point back to the
    reference as it was written -- even when a trial value replaces the
    displayed requirement.

    .. versionadded:: 26.4
    """

    __slots__ = (
        "declared_group",
        "group",
        "hops",
        "index",
        "raw",
        "root",
        "root_declared",
    )

    def __init__(
        self,
        *,
        root: str,
        root_declared: str,
        hops: tuple[DependencyReferenceHop, ...],
        group: str,
        declared_group: str,
        index: int,
        raw: str,
    ) -> None:
        self.root = root
        """Normalized name of the root group the sheet was opened for."""
        self.root_declared = root_declared
        """Original spelling of the requested root group."""
        self.hops = hops
        """Include edges from the root to the group containing the item."""
        self.group = group
        """Normalized name of the group containing the raw requirement."""
        self.declared_group = declared_group
        """Original key used to declare the group containing the item."""
        self.index = index
        """Position of the raw requirement in its group's list."""
        self.raw = raw
        """The requirement string exactly as written in the group table."""

    @property
    def path(self) -> tuple[str, ...]:
        """Normalized group-name chain from the root to the item's group."""
        return (self.root, *(hop.target for hop in self.hops))

    @property
    def spelling_path(self) -> tuple[str, ...]:
        """Declared spellings of the groups on :attr:`path`."""
        return (
            self.root_declared,
            *(hop.target_declared for hop in self.hops),
        )

    @property
    def source(self) -> str:
        """The original raw requirement text at the reference site."""
        return self.raw

    @property
    def location(self) -> str:
        """A stable, human-readable coordinate of the reference site."""
        segments: list[str] = []
        if self.hops:
            first = self.hops[0]
            segments.append(
                f"{first.declared_group}[{first.index}] include {first.include_group!r}"
            )
            segments.extend(
                f"{hop.declared_group}[{hop.index}] include {hop.include_group!r}"
                for hop in self.hops[1:]
            )
        segments.append(f"{self.declared_group}[{self.index}] {self.raw!r}")
        return " -> ".join(segments)

    def __str__(self) -> str:
        return self.location

    def __repr__(self) -> str:
        return f"DependencyReference({self.location!r})"

    def _as_tuple(self) -> tuple[Any, ...]:
        return (
            self.root,
            self.root_declared,
            self.hops,
            self.group,
            self.declared_group,
            self.index,
            self.raw,
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DependencyReference):
            return NotImplemented
        return self._as_tuple() == other._as_tuple()

    def __hash__(self) -> int:
        return hash(self._as_tuple())


class _ExpansionEntry:
    """One ordered slot of an :class:`ExpansionPlan`."""

    __slots__ = ("reference", "template")

    def __init__(self, reference: DependencyReference, template: Requirement) -> None:
        self.reference = reference
        self.template = template


class ExpansionPlan:
    """
    The immutable, ordered expansion skeleton for one root group.

    A plan contains one entry per dependency that actually occurs in the
    expansion, in the original depth-first order -- repeated occurrences
    (diamonds, duplicate direct dependencies, case-variant includes) are
    all retained. Plans are shared by every :class:`ReviewSheet` opened for
    the same root on the same :class:`DependencyGroupCatalog`.

    .. versionadded:: 26.4
    """

    __slots__ = ("entries", "root", "values")

    def __init__(self, root: str, entries: Sequence[_ExpansionEntry]) -> None:
        self.root = root
        self.entries: tuple[_ExpansionEntry, ...] = tuple(entries)
        # The canonical ordered strings, identical to
        # ``resolve_dependency_groups(groups, root)``.
        self.values: tuple[str, ...] = tuple(
            str(entry.template) for entry in self.entries
        )

    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self) -> Iterator[_ExpansionEntry]:
        return iter(self.entries)

    def __repr__(self) -> str:
        return f"ExpansionPlan(root={self.root!r}, entries={len(self.entries)})"


class DependencyOccurrence:
    """
    One dependency item that actually occurs in an opened review sheet.

    Occurrences are distinct objects even when they render the same
    requirement: two includes reaching the same group through different
    scopes or spellings, or a direct requirement adjacent to an include of
    a group containing the same requirement, each get their own occurrence
    and their own trial value.

    The original :class:`~packaging.requirements.Requirement` template is
    shared read-only with the catalog's parsed graph; trial edits are stored
    as an independent string (and a private parsed requirement), so editing
    one occurrence can never change another occurrence, another sheet, or
    the cached case data.

    .. versionadded:: 26.4
    """

    __slots__ = (
        "_entry",
        "_index",
        "_original_requirement",
        "_trial",
        "_trial_requirement",
    )

    def __init__(self, index: int, entry: _ExpansionEntry) -> None:
        self._index = index
        self._entry = entry
        self._trial: str | None = None
        self._trial_requirement: Requirement | None = None
        self._original_requirement: Requirement | None = None

    @property
    def id(self) -> str:
        """Stable sheet-local identifier (the zero-based position)."""
        return str(self._index)

    @property
    def index(self) -> int:
        """Position of this occurrence in the sheet's ordered expansion."""
        return self._index

    @property
    def reference(self) -> DependencyReference:
        """The immutable original reference location of this occurrence."""
        return self._entry.reference

    @property
    def template(self) -> Requirement:
        """The shared parsed requirement from the loaded case (read-only)."""
        return self._entry.template

    @property
    def original_value(self) -> str:
        """The original requirement string, before any trial edit."""
        return str(self._entry.template)

    @property
    def trial_value(self) -> str | None:
        """The independent trial value, or ``None`` when unedited."""
        return self._trial

    @property
    def is_trial(self) -> bool:
        """Whether this occurrence currently carries a trial value."""
        return self._trial is not None

    @property
    def value(self) -> str:
        """The effective rendered value: the trial if set, else original."""
        if self._trial is not None:
            return self._trial
        return self.original_value

    @property
    def requirement(self) -> Requirement:
        """
        An independent :class:`Requirement` for the effective value.

        For a trialed occurrence this is the privately parsed trial
        requirement. For an unedited occurrence a private copy of the shared
        template is created on first access, so mutating the returned object
        cannot leak into the catalog or other occurrences.
        """
        if self._trial_requirement is not None:
            return self._trial_requirement
        if self._original_requirement is None:
            self._original_requirement = copy.copy(self._entry.template)
        return self._original_requirement

    def set_trial_value(self, value: str | Requirement | None) -> None:
        """
        Set this occurrence's independent trial value.

        Pass a PEP 508 string (for example ``"requests[security]"`` to trial
        a different extras set), a :class:`Requirement`, or ``None``/
        :meth:`reset_trial` to restore the original value. An invalid string
        raises :class:`~packaging.requirements.InvalidRequirement` and leaves
        the previous trial value unchanged.
        """
        if value is None:
            self.reset_trial()
            return
        if isinstance(value, Requirement):
            trial_text = str(value)
        elif isinstance(value, str):
            trial_text = value
        else:
            raise TypeError(
                "trial value must be a requirement string, a Requirement, "
                f"or None, not {type(value).__name__}"
            )
        # Parse before touching state so a rejected edit is atomic.
        parsed_trial = Requirement(trial_text)
        self._trial = trial_text
        self._trial_requirement = parsed_trial
        self._original_requirement = None

    def reset_trial(self) -> None:
        """Clear this occurrence's trial value and restore the original."""
        self._trial = None
        self._trial_requirement = None
        self._original_requirement = None

    def __repr__(self) -> str:
        state = f", trial={self._trial!r}" if self._trial is not None else ""
        return (
            f"DependencyOccurrence(id={self.id!r}, value={self.value!r}"
            f"{state}, reference={self.reference.location!r})"
        )


class ReviewSnapshot:
    """
    An immutable point-in-time capture of a :class:`ReviewSheet`.

    A snapshot keeps the ordered original values, the preview values at
    capture time, the per-occurrence trial state and the original references.
    Later edits to the sheet (or to any other sheet) never change it.

    .. versionadded:: 26.4
    """

    __slots__ = (
        "name",
        "occurrence_ids",
        "original_values",
        "preview_values",
        "references",
        "root",
        "trial_values",
    )

    def __init__(self, sheet: ReviewSheet) -> None:
        self.name = sheet.name
        self.root = sheet.root
        self.occurrence_ids: tuple[str, ...] = tuple(
            occurrence.id for occurrence in sheet.occurrences
        )
        self.original_values: tuple[str, ...] = sheet.values()
        self.preview_values: tuple[str, ...] = sheet.preview()
        self.trial_values: tuple[str | None, ...] = sheet.trial_values()
        self.references: tuple[DependencyReference, ...] = tuple(
            occurrence.reference for occurrence in sheet.occurrences
        )

    def values(self) -> tuple[str, ...]:
        """The original ordered output captured in this snapshot."""
        return self.original_values

    def preview(self) -> tuple[str, ...]:
        """The trial-applied preview captured in this snapshot."""
        return self.preview_values

    def __repr__(self) -> str:
        return (
            f"ReviewSnapshot(root={self.root!r}, "
            f"occurrences={len(self.occurrence_ids)})"
        )


class ReviewSheet:
    """
    An opened review sheet -- one approval window -- for a single root group.

    A sheet has the same ordered expansion as
    :func:`resolve_dependency_groups` for its root, but each
    :class:`DependencyOccurrence` carries an independent trial value. Sheets
    opened from the same :class:`DependencyGroupCatalog` share the loaded
    graph and expansion plan, yet their edits are fully isolated from each
    other and from the underlying case.

    Obtain sheets with :meth:`DependencyGroupCatalog.open_sheet` or
    :func:`open_review_sheet`.

    .. versionadded:: 26.4
    """

    __slots__ = ("catalog", "name", "occurrences", "root")

    def __init__(
        self,
        catalog: DependencyGroupCatalog,
        root: str,
        occurrences: Sequence[DependencyOccurrence],
        name: str | None,
    ) -> None:
        self.catalog = catalog
        """The shared catalog this sheet was opened from."""
        self.root = root
        """Normalized root group name."""
        self.name = name
        """Optional window/sheet label."""
        self.occurrences: tuple[DependencyOccurrence, ...] = tuple(occurrences)
        """The ordered, individually editable dependency occurrences."""

    def __len__(self) -> int:
        return len(self.occurrences)

    def __iter__(self) -> Iterator[DependencyOccurrence]:
        return iter(self.occurrences)

    def __getitem__(self, key: int | str) -> DependencyOccurrence:
        if isinstance(key, str):
            return self.get_occurrence(key)
        return self.occurrences[key]

    def __repr__(self) -> str:
        label = f" name={self.name!r}" if self.name is not None else ""
        return (
            f"ReviewSheet(root={self.root!r}{label}, "
            f"occurrences={len(self.occurrences)})"
        )

    def get_occurrence(
        self, key: int | str | DependencyOccurrence
    ) -> DependencyOccurrence:
        """
        Resolve an occurrence by position (``int``), sheet-local id
        (``str``) or an existing :class:`DependencyOccurrence` of this sheet.
        """
        if isinstance(key, DependencyOccurrence):
            if key not in self.occurrences:
                raise ValueError(
                    f"occurrence {key.id!r} does not belong to sheet "
                    f"for root {self.root!r}"
                )
            return key
        if isinstance(key, int):
            return self.occurrences[key]
        if isinstance(key, str):
            for occurrence in self.occurrences:
                if occurrence.id == key:
                    return occurrence
            raise KeyError(f"no occurrence with id {key!r} on sheet {self.root!r}")
        raise TypeError(
            "occurrence key must be an int, str id or DependencyOccurrence, "
            f"not {type(key).__name__}"
        )

    def find(self, name: str) -> tuple[DependencyOccurrence, ...]:
        """Return occurrences whose original requirement name matches."""
        wanted = _normalize_name(name)
        return tuple(
            occurrence
            for occurrence in self.occurrences
            if _normalize_name(occurrence.template.name) == wanted
        )

    def values(self) -> tuple[str, ...]:
        """
        The normal ordered result as strings -- exactly the output of
        ``resolve_dependency_groups(groups, root)``, including order and
        every duplicate occurrence.
        """
        return tuple(occurrence.original_value for occurrence in self.occurrences)

    def resolve(self) -> tuple[Requirement, ...]:
        """
        The normal ordered result as :class:`Requirement` objects.

        The objects are the catalog's shared parsed templates, matching
        :meth:`DependencyGroupResolver.resolve` element for element. Treat
        them as read-only; use :meth:`preview_requirements` for independent
        copies of the effective (trial-applied) requirements.
        """
        return tuple(occurrence.template for occurrence in self.occurrences)

    def preview(self) -> tuple[str, ...]:
        """
        The preview ordered output with this sheet's trial values applied.

        The tuple has the same length and order as :meth:`values`; only
        occurrences with trial edits differ.
        """
        return tuple(occurrence.value for occurrence in self.occurrences)

    def preview_requirements(self) -> tuple[Requirement, ...]:
        """Independent :class:`Requirement` objects for the preview output."""
        return tuple(occurrence.requirement for occurrence in self.occurrences)

    def trial_values(self) -> tuple[str | None, ...]:
        """The current trial string of every occurrence, aligned with order."""
        return tuple(occurrence.trial_value for occurrence in self.occurrences)

    def set_trial_value(
        self,
        target: int | str | DependencyOccurrence,
        value: str | Requirement | None,
    ) -> DependencyOccurrence:
        """Set the trial value of one occurrence and return it."""
        occurrence = self.get_occurrence(target)
        occurrence.set_trial_value(value)
        return occurrence

    def reset_trial(
        self, target: int | str | DependencyOccurrence | None = None
    ) -> None:
        """Reset one occurrence's trial, or all trials when ``target`` is None."""
        if target is None:
            for occurrence in self.occurrences:
                occurrence.reset_trial()
        else:
            self.get_occurrence(target).reset_trial()

    def reference_of(
        self, target: int | str | DependencyOccurrence
    ) -> DependencyReference:
        """Return the original reference location of an occurrence."""
        return self.get_occurrence(target).reference

    def snapshot(self) -> ReviewSnapshot:
        """Capture an immutable point-in-time copy of this sheet's state."""
        return ReviewSnapshot(self)


class DependencyGroupCatalog:
    """
    A shared, immutable-in-practice loaded dependency-group case.

    A catalog owns one :class:`DependencyGroupResolver` (preserving all
    parsing, normalization, cycle and error semantics) and a cache of
    :class:`ExpansionPlan` skeletons. Opening many :class:`ReviewSheet`
    windows on one catalog shares the parsed requirement templates and the
    ordered reference skeleton; each sheet only adds its own occurrence
    objects and trial values.

    :param dependency_groups: the parsed ``[dependency-groups]`` mapping.
    :param name: optional label (for example a release/branch name).
    :param parse_pool: optional content-addressed parse pool shared with
        other catalogs, as used by :class:`DependencyGroupVersions`.

    .. versionadded:: 26.4
    """

    def __init__(
        self,
        dependency_groups: Mapping[str, Sequence[str | Mapping[str, str]]],
        *,
        name: str | None = None,
        parse_pool: dict[
            tuple[str, str], tuple[Requirement | DependencyGroupInclude, ...]
        ]
        | None = None,
    ) -> None:
        self.name = name
        self._parse_pool = parse_pool
        self._resolver = DependencyGroupResolver(
            dependency_groups, parse_pool=parse_pool
        )
        # Preserve the exact declared spelling of every normalized group.
        self._declared_names: dict[str, str] = {
            _normalize_name(group_name): group_name for group_name in dependency_groups
        }
        self._plans: dict[str, ExpansionPlan] = {}
        self._plan_lock = threading.RLock()

    @property
    def resolver(self) -> DependencyGroupResolver:
        """The underlying resolver carrying the original validation behavior."""
        return self._resolver

    @property
    def groups(self) -> Mapping[str, Sequence[str | Mapping[str, str]]]:
        """The normalized group table held by the catalog."""
        return self._resolver.dependency_groups

    def open_sheet(self, root: str, *, name: str | None = None) -> ReviewSheet:
        """
        Open a new review sheet (window) for ``root``.

        Raises the same aggregated malformed/cyclic error as
        :meth:`DependencyGroupResolver.resolve` when the root cannot be
        expanded; no sheet or partial plan is published in that case.
        """
        plan = self.plan(root)
        occurrences = [
            DependencyOccurrence(index, entry)
            for index, entry in enumerate(plan.entries)
        ]
        return ReviewSheet(
            self,
            plan.root,
            occurrences,
            name=name if name is not None else self.name,
        )

    def plan(self, root: str) -> ExpansionPlan:
        """
        Return the shared ordered expansion plan for ``root``.

        The plan is built once per catalog and root and reused by every
        sheet opened for that root.
        """
        root_norm = _normalize_name(root)
        cached = self._plans.get(root_norm)
        if cached is not None:
            return cached
        with self._plan_lock:
            cached = self._plans.get(root_norm)
            if cached is not None:
                return cached
            plan = self._build_plan(root_norm)
            self._plans[root_norm] = plan
            return plan

    def _build_plan(self, root_norm: str) -> ExpansionPlan:
        # Run the stock resolution first. It performs the exact validation,
        # cycle detection and error aggregation and raises the original
        # ExceptionGroup for malformed or cyclic data. On success the parsed
        # graph is fully populated and the canonical ordered result is cached.
        self._resolver.resolve(root_norm)

        parsed_groups = self._resolver._parsed_groups
        raw_groups = self._resolver.dependency_groups
        declared_names = self._declared_names
        root_declared = declared_names.get(root_norm, root_norm)

        entries: list[_ExpansionEntry] = []
        # Iterative depth-first traversal with the same inline ordering as
        # DependencyGroupResolver._resolve, but no recursion-depth limit.
        frames: list[list[Any]] = [[root_norm, (), 0]]
        while frames:
            frame = frames[-1]
            group_norm: str = frame[0]
            hops: tuple[DependencyReferenceHop, ...] = frame[1]
            item_index: int = frame[2]
            parsed_group = parsed_groups[group_norm]

            if item_index >= len(parsed_group):
                frames.pop()
                continue

            frame[2] = item_index + 1
            item = parsed_group[item_index]
            raw_item = raw_groups[group_norm][item_index]

            if isinstance(item, Requirement):
                reference = DependencyReference(
                    root=root_norm,
                    root_declared=root_declared,
                    hops=hops,
                    group=group_norm,
                    declared_group=declared_names.get(group_norm, group_norm),
                    index=item_index,
                    raw=raw_item if isinstance(raw_item, str) else str(item),
                )
                entries.append(_ExpansionEntry(reference, item))
            else:
                include_spelling = item.include_group
                target = _normalize_name(include_spelling)
                hop = DependencyReferenceHop(
                    group=group_norm,
                    declared_group=declared_names.get(group_norm, group_norm),
                    index=item_index,
                    include_group=include_spelling,
                    target=target,
                    target_declared=declared_names.get(target, target),
                )
                frames.append([target, (*hops, hop), 0])

        return ExpansionPlan(root_norm, entries)

    def resolve(self, group: str) -> tuple[Requirement, ...]:
        """Delegate to the shared :class:`DependencyGroupResolver`."""
        return self._resolver.resolve(group)

    def resolve_strings(self, group: str) -> tuple[str, ...]:
        """The normal ordered result as strings for ``group``."""
        return tuple(str(requirement) for requirement in self._resolver.resolve(group))

    def locations(self, root: str) -> tuple[DependencyReference, ...]:
        """Return the original reference locations in expansion order."""
        return tuple(entry.reference for entry in self.plan(root).entries)


class DependencyGroupVersions:
    """
    A registry of coexisting releases (versions) of a dependency-group case.

    Each published version keeps its own :class:`DependencyGroupCatalog` and
    remains queryable after a newer release is published. Catalogs share one
    content-addressed parse pool: a release that changes only one branch
    reuses the parsed graph of every unchanged group, so queries for
    unaffected roots do not pay for re-parsing the whole case.

    .. versionadded:: 26.4
    """

    def __init__(self) -> None:
        self._parse_pool: dict[
            tuple[str, str], tuple[Requirement | DependencyGroupInclude, ...]
        ] = {}
        self._catalogs: dict[str, DependencyGroupCatalog] = {}
        self._current: str | None = None

    def publish(
        self,
        version: str,
        dependency_groups: Mapping[str, Sequence[str | Mapping[str, str]]],
        *,
        name: str | None = None,
        current: bool = True,
    ) -> DependencyGroupCatalog:
        """Publish a new case version and return its catalog."""
        if version in self._catalogs:
            raise ValueError(
                f"dependency group version {version!r} is already published"
            )
        catalog = DependencyGroupCatalog(
            dependency_groups,
            name=name if name is not None else f"version:{version}",
            parse_pool=self._parse_pool,
        )
        self._catalogs[version] = catalog
        if current or self._current is None:
            self._current = version
        return catalog

    def get(self, version: str) -> DependencyGroupCatalog:
        """Return the catalog for a published version."""
        try:
            return self._catalogs[version]
        except KeyError:
            known = ", ".join(self._catalogs) or "<none>"
            raise KeyError(
                f"unknown dependency-group version {version!r}; known versions: {known}"
            ) from None

    def __getitem__(self, version: str) -> DependencyGroupCatalog:
        return self.get(version)

    def __contains__(self, version: object) -> bool:
        return version in self._catalogs

    @property
    def versions(self) -> tuple[str, ...]:
        """The published version labels, in publication order."""
        return tuple(self._catalogs)

    @property
    def current(self) -> str | None:
        """The most recently published version marked current."""
        return self._current


def open_review_sheet(
    dependency_groups: Mapping[str, Sequence[str | Mapping[str, str]]],
    root: str,
    /,
    *,
    name: str | None = None,
) -> ReviewSheet:
    """
    Load a dependency-group case and open one review sheet for ``root``.

    For several parallel windows over the same large case, create one
    :class:`DependencyGroupCatalog` and call
    :meth:`DependencyGroupCatalog.open_sheet` once per window so the parsed
    graph and expansion plans are shared.

    .. versionadded:: 26.4
    """
    catalog = DependencyGroupCatalog(dependency_groups, name=name)
    return catalog.open_sheet(root, name=name)


# Domain-vocabulary aliases for the package-group approval workflow.
ApprovalService = DependencyGroupCatalog
ApprovalSheet = ReviewSheet
ReviewWindow = ReviewSheet


# ----------------
# internal helpers
# ----------------


_NORMALIZE_PATTERN = re.compile(r"[-_.]+")


def _normalize_name(name: str) -> str:
    return _NORMALIZE_PATTERN.sub("-", name).lower()


def _dependency_group_content_key(value: object) -> str:
    """
    Build a stable structural key for a raw dependency-group value.

    The cross-version parse pool keys parsed groups by normalized name plus
    this key, so equal contents (across releases or mapping rebuilds) reuse
    the parsed tuple while changed branches get fresh parses.
    """
    if isinstance(value, Mapping):
        items = sorted(value.items(), key=lambda item: str(item[0]))
        return (
            "m{"
            + ",".join(
                f"{_dependency_group_content_key(key)}:"
                f"{_dependency_group_content_key(item_value)}"
                for key, item_value in items
            )
            + "}"
        )
    if isinstance(value, str):
        return "s:" + value
    if isinstance(value, Sequence):
        return (
            "l[" + ",".join(_dependency_group_content_key(item) for item in value) + "]"
        )
    return "o:" + repr(value)


def _normalize_group_names(
    dependency_groups: Mapping[str, Sequence[str | Mapping[str, str]]],
    errors: _ErrorCollector,
) -> dict[str, Sequence[str | Mapping[str, str]]]:
    original_names: dict[str, list[str]] = {}
    normalized_groups: dict[str, Sequence[str | Mapping[str, str]]] = {}

    for group_name, value in dependency_groups.items():
        normed_group_name = _normalize_name(group_name)
        original_names.setdefault(normed_group_name, []).append(group_name)
        normalized_groups[normed_group_name] = value

    for normed_name, names in original_names.items():
        if len(names) > 1:
            errors.error(
                DuplicateGroupNames(
                    "Duplicate dependency group names: "
                    f"{normed_name} ({', '.join(names)})"
                )
            )

    return normalized_groups
