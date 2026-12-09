"""Data model for the array-Struct compatibility checker.

Terminology
-----------
site
    One real declaration location, such as a field or stored message whose
    annotation is an array-like tagged union.
member
    One distinct real subtype in that union.  Its display label is recorded for
    reports only; two members may display the same label and still be different
    runtime classes.
generation
    One release version of a member: a live msgspec Struct class plus the label
    the declaration approves for that version.
candidate
    One complete nested value, encoded as bytes.  A candidate is never a single
    field fragment; a witness must be a whole value.
"""

from __future__ import annotations

import dataclasses
from typing import Any

MISSING = object()
"""Sentinel for a field position absent from a decoded value."""


@dataclasses.dataclass(frozen=True)
class FieldInfo:
    """One positional field of an array-like Struct."""

    name: str
    encode_name: str
    annotation: Any
    required: bool


@dataclasses.dataclass(frozen=True)
class StructSpec:
    """Wire-level description of an array-like Struct generation."""

    cls: type
    module: str
    qualname: str
    fields: tuple[FieldInfo, ...]
    runtime_tag: str | int | None
    tag_field: str | None
    array_like: bool
    forbid_unknown_fields: bool
    n_trailing_defaults: int

    @property
    def nfields(self) -> int:
        return len(self.fields)

    @property
    def min_items(self) -> int:
        """Minimum positional item count, excluding an optional tag."""
        return len(self.fields) - self.n_trailing_defaults

    @property
    def display(self) -> str:
        if self.module:
            return f"{self.module}.{self.qualname}"
        return self.qualname


@dataclasses.dataclass(frozen=True)
class Generation:
    """One release version of one union member."""

    version: str
    spec: StructSpec
    approved_tag: str | int | None = None

    @property
    def tag(self) -> str | int | None:
        return self.spec.runtime_tag if self.approved_tag is None else self.approved_tag

    @property
    def runtime_tag(self) -> str | int | None:
        return self.spec.runtime_tag

    @property
    def cls(self) -> type:
        return self.spec.cls



@dataclasses.dataclass(frozen=True)
class Member:
    """A distinct real subtype in a site's declared union."""

    name: str
    generations: tuple[Generation, ...]
    display: str = ""

    def __post_init__(self) -> None:
        if not self.generations:
            raise ValueError(f"member {self.name!r} has no generations")
        versions = [g.version for g in self.generations]
        if len(set(versions)) != len(versions):
            raise ValueError(f"member {self.name!r} repeats a generation version")

    def generation(self, version: str | None = None) -> Generation:
        if version is None:
            return self.generations[-1]
        for gen in self.generations:
            if gen.version == version:
                return gen
        raise KeyError(
            f"member {self.name!r} has no generation {version!r}; "
            f"available: {[g.version for g in self.generations]}"
        )

    @property
    def current(self) -> Generation:
        return self.generations[-1]

    @property
    def versions(self) -> tuple[str, ...]:
        return tuple(g.version for g in self.generations)

    @property
    def approved_tag(self) -> str | int | None:
        gen = self.current
        return gen.runtime_tag if gen.approved_tag is None else gen.approved_tag


@dataclasses.dataclass(frozen=True)
class Candidate:
    """One complete value to be accepted by every generation.

    ``value`` is in canonical ``msgspec.to_builtins`` form.  For array-like
    Structs that means ``[tag, field0, field1, ...]``.  ``source_version`` names
    the generation that produced the bytes.  The source generation's native
    read-back is the reference value for every other generation.
    """

    source: str
    member: str
    value: Any
    source_version: str
    protocol: str | None = None


@dataclasses.dataclass(frozen=True)
class Site:
    """One application declaration location under test."""

    name: str
    members: tuple[Member, ...]
    candidates: tuple[Candidate, ...] = ()
    representations: tuple[str, ...] = ("json", "msgpack")

    def member(self, name: str) -> Member:
        for member in self.members:
            if member.name == name:
                return member
        raise KeyError(f"site {self.name!r} has no member {name!r}")

    @property
    def versions(self) -> tuple[str, ...]:
        """Generation versions, taken from the first member."""
        return self.members[0].versions


@dataclasses.dataclass(frozen=True)
class Failure:
    """One concrete incompatibility with its real read-back difference."""

    kind: str
    message: str
    site: str = ""
    candidate: str | None = None
    member: str | None = None
    versions: tuple[str, ...] = ()
    expected: Any = MISSING
    actual: Any = MISSING
    path: str | None = None

    def summary(self) -> str:
        parts = [f"{self.kind}: {self.message}"]
        if self.member:
            parts.append(f"subtype={self.member}")
        if self.versions:
            parts.append("versions=" + ",".join(self.versions))
        if self.path:
            parts.append(f"path={self.path}")
        if self.expected is not MISSING or self.actual is not MISSING:
            exp = "position absent" if self.expected is MISSING else repr(self.expected)
            act = "position absent" if self.actual is MISSING else repr(self.actual)
            parts.append(f"expected={exp} actual={act}")
        return " | ".join(parts)


@dataclasses.dataclass(frozen=True)
class Readback:
    """What one native decoder actually produced for one candidate."""

    site: str
    member: str
    version: str
    protocol: str
    candidate: str
    role: str
    ok: bool
    cls: str = ""
    display: str = ""
    value: Any = None
    error: str | None = None
    bytes_len: int | None = None

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        return (self.member, self.version, self.protocol, self.candidate, self.role)


@dataclasses.dataclass
class SiteResult:
    """The verdict for one site and the evidence behind it."""

    site: str
    compatible: bool
    failures: list[Failure]
    witness: Candidate | None
    member_witnesses: dict[str, Candidate]
    reads: list[Readback]

    def failing_members(self) -> tuple[str, ...]:
        return tuple(sorted({f.member for f in self.failures if f.member}))

    def failing_versions(self) -> tuple[str, ...]:
        return tuple(sorted({v for f in self.failures for v in f.versions}))


