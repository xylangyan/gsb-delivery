"""Immutable records used by the handover catalog.

The objects in this module deliberately contain no parser state.  A receipt is
parsed once, then every issued catalog keeps frozen copies of the definitions and
locations that were true at issue time.  Later permission changes therefore
cannot rewrite an already issued handover.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Literal, Optional, Sequence, Tuple

from ..util import unikey


class HandoverError(Exception):
    """Base class for handover failures."""


class SourceError(HandoverError):
    """A source could not be read or claimed."""


class GrantError(HandoverError):
    """A permission grant does not describe a real reference link."""


@dataclass(frozen=True, order=True)
class ItemRef:
    """The real location that claims a check item.

    ``offset`` is the zero-based character offset of the item's list marker in
    the original receipt.  It is part of the identity because two manuals, or
    two editions of one manual, may both have an item number 3.
    """

    manual: str
    edition: str
    content_digest: str
    offset: int
    line: int
    number: Optional[int]

    @property
    def label(self) -> str:
        item = "item {}".format(self.number) if self.number is not None else "item at line {}".format(self.line)
        return "{} {} ({})".format(self.manual, self.edition, item)


@dataclass(frozen=True)
class ItemLocator:
    """How a permission table names an item.

    ``offset`` and ``line`` identify the real occurrence.  ``number`` is a
    convenience for the common case where the number is unique within one
    edition.  When several occurrences share a number, ``occurrence`` selects
    one; leaving it at zero is ambiguous and is reported instead of guessing.
    """

    manual: str
    edition: str
    offset: Optional[int] = None
    line: Optional[int] = None
    number: Optional[int] = None
    occurrence: int = 0


@dataclass(frozen=True)
class SourceDocument:
    """One Markdown manual edition received by the archive desk."""

    manual: str
    edition: str
    path: Optional[str] = None
    text: Optional[str] = None
    revision: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.manual or not self.edition:
            raise SourceError("manual and edition must be non-empty")
        if self.path is None and self.text is None:
            raise SourceError("source {!r} needs path or text".format(self.manual))

    @property
    def source_revision(self) -> str:
        return self.revision or (self.path if self.path is not None else "inline")


@dataclass(frozen=True)
class DefinitionSnapshot:
    """A reference definition exactly as it was read from the original."""

    manual: str
    edition: str
    content_digest: str
    source_revision: str
    label: str
    key: str
    url: str
    title: Optional[str]
    path: Optional[str]
    line: int
    offset: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "manual": self.manual,
            "edition": self.edition,
            "source_revision": self.source_revision,
            "label": self.label,
            "key": self.key,
            "url": self.url,
            "title": self.title,
            "path": self.path,
            "line": self.line,
            "offset": self.offset,
        }


@dataclass(frozen=True)
class LinkOccurrence:
    """A reference-link occurrence in one check item, before alias selection.

    ``offset`` is the offset inside the extracted item source, used for exact
    bracket substitution.  ``document_offset`` is the real offset in the
    original receipt and is what the provenance catalog reports.
    """

    item: ItemRef
    index: int
    display: str
    original_label: str
    key: str
    target_url: str
    title: Optional[str]
    definition: DefinitionSnapshot
    line: int
    offset: int
    style: Literal["full", "collapsed", "shortcut"]
    column: int = 0
    document_offset: int = 0

    @property
    def label(self) -> str:
        return "{} link {} [{}][{}]".format(self.item.label, self.index + 1, self.display, self.original_label)


@dataclass(frozen=True)
class AliasGrant:
    """One entry in the permission table.

    ``aliases`` are the candidate reference names for this link.  If ``locked``
    is true exactly one alias is allowed and it cannot be changed.  A link with
    no grant keeps its original label, which is the label signed in the clause.
    ``target`` pins the clause's target; it must agree with the definition read
    from the source rather than silently retargeting an original link.
    """

    item: ItemLocator
    aliases: Tuple[str, ...]
    link_index: int = 0
    locked: bool = False
    target: Optional[str] = None

    def __post_init__(self) -> None:
        clean = tuple(alias for alias in self.aliases if alias)
        object.__setattr__(self, "aliases", clean)
        if not clean:
            raise GrantError("a grant must name at least one candidate alias")
        if self.locked and len(clean) != 1:
            raise GrantError("a locked grant must name exactly one alias")
        for alias in clean:
            if "[" in alias or "]" in alias or "\n" in alias or "\r" in alias:
                raise GrantError("invalid reference alias {!r}".format(alias))


@dataclass(frozen=True)
class PermissionRevision:
    """The permission table for one manual edition at one revision."""

    manual: str
    edition: str
    revision: str
    grants: Tuple[AliasGrant, ...] = ()


@dataclass(frozen=True)
class PermissionSnapshot:
    """The permission revision that was current when a catalog was issued."""

    manual: str
    edition: str
    revision: str
    grants: Tuple[AliasGrant, ...]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "manual": self.manual,
            "edition": self.edition,
            "revision": self.revision,
            "grants": [
                {
                    "item": {
                        "offset": grant.item.offset,
                        "line": grant.item.line,
                        "number": grant.item.number,
                        "occurrence": grant.item.occurrence,
                    },
                    "link_index": grant.link_index,
                    "aliases": list(grant.aliases),
                    "locked": grant.locked,
                    "target": grant.target,
                }
                for grant in self.grants
            ],
        }


@dataclass(frozen=True)
class ResolvedLink:
    """A link after a compliant alias has been selected."""

    occurrence: LinkOccurrence
    selected_label: str
    selected_key: str
    target_url: str
    title: Optional[str]
    candidates: Tuple[str, ...]
    locked: bool
    changed: bool
    definition: DefinitionSnapshot

    @property
    def item(self) -> ItemRef:
        return self.occurrence.item


@dataclass(frozen=True)
class CheckItem:
    """A check item claimed from a receipt."""

    order: int
    ref: ItemRef
    source_path: Optional[str]
    source_revision: str
    start_line: int
    end_line: int
    ordered: bool
    marker: str
    number: Optional[int]
    tight: bool
    links: Tuple[LinkOccurrence, ...]
    tokens: Tuple[Dict[str, Any], ...] = field(default_factory=tuple, repr=False, compare=False)

    @property
    def position(self) -> str:
        return "{}:{}".format(self.source_path or "<inline>", self.start_line)


@dataclass(frozen=True)
class LinkRecord:
    """A link as it appears in an issued catalog."""

    link: ResolvedLink

    @property
    def item(self) -> ItemRef:
        return self.link.item

    def as_dict(self) -> Dict[str, Any]:
        link = self.link
        source = link.occurrence.definition
        return {
            "display": link.occurrence.display,
            "selected_label": link.selected_label,
            "selected_key": link.selected_key,
            "target_url": link.target_url,
            "title": link.title,
            "candidates": list(link.candidates),
            "locked": link.locked,
            "changed": link.changed,
            "occurrence": {
                "line": link.occurrence.line,
                "offset": link.occurrence.offset,
                "style": link.occurrence.style,
                "original_label": link.occurrence.original_label,
            },
            "definition": source.as_dict(),
        }

    def catalog_line(self) -> str:
        link = self.link
        original = link.occurrence.original_label
        selected = link.selected_label
        alias = original if original == selected else "{} -> {}".format(original, selected)
        return "{}: {} ({}), {}".format(
            link.occurrence.display,
            link.target_url,
            alias,
            "{}:{}".format(link.occurrence.definition.path or "<inline>", link.occurrence.definition.line),
        )


@dataclass(frozen=True)
class ItemRecord:
    """A check item and the links as issued."""

    order: int
    item: CheckItem
    links: Tuple[LinkRecord, ...]
    selected_tight: bool

    @property
    def ref(self) -> ItemRef:
        return self.item.ref

    @property
    def number(self) -> Optional[int]:
        return self.item.number

    def as_dict(self) -> Dict[str, Any]:
        return {
            "order": self.order,
            "manual": self.ref.manual,
            "edition": self.ref.edition,
            "number": self.number,
            "source": {
                "path": self.item.source_path,
                "revision": self.item.source_revision,
                "start_line": self.item.start_line,
                "end_line": self.item.end_line,
                "offset": self.ref.offset,
                "content_digest": self.ref.content_digest,
            },
            "structure": {
                "ordered": self.item.ordered,
                "marker": self.item.marker,
                "tight": self.selected_tight,
                "original_tight": self.item.tight,
            },
            "links": [link.as_dict() for link in self.links],
        }


@dataclass(frozen=True)
class CatalogSegment:
    """A contiguous run of items that can share one list block."""

    index: int
    items: Tuple[ItemRecord, ...]
    markdown: str
    ordered: bool
    start: Optional[int]
    tight: bool
    marker: str

    @property
    def refs(self) -> Tuple[ItemRef, ...]:
        return tuple(item.ref for item in self.items)


@dataclass(frozen=True)
class AliasBlocker:
    """Why one candidate alias cannot be used."""

    alias: str
    key: str
    target_url: str
    link: Optional[LinkRecord]

    def as_dict(self) -> Dict[str, Any]:
        blocked_by = None
        if self.link is not None:
            blocked_by = {
                "manual": self.link.item.manual,
                "edition": self.link.item.edition,
                "number": self.link.item.number,
                "line": self.link.item.line,
                "link_index": self.link.link.occurrence.index,
                "selected_label": self.link.link.selected_label,
                "target_url": self.link.link.target_url,
            }
        return {
            "alias": self.alias,
            "key": self.key,
            "target_url": self.target_url,
            "blocked_by": blocked_by,
        }


@dataclass(frozen=True)
class AliasConflict:
    """A group of permission names that cannot coexist in one manuscript."""

    item: ItemRef
    link_index: int
    candidates: Tuple[str, ...]
    blockers: Tuple[AliasBlocker, ...]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "item": {
                "manual": self.item.manual,
                "edition": self.item.edition,
                "number": self.item.number,
                "line": self.item.line,
                "offset": self.item.offset,
            },
            "link_index": self.link_index,
            "candidates": list(self.candidates),
            "blockers": [blocker.as_dict() for blocker in self.blockers],
        }

    def message(self) -> str:
        item = "{} edition {} item {} (line {})".format(
            self.item.manual, self.item.edition, self.item.number, self.item.line
        )
        names = ", ".join(self.candidates)
        if not self.blockers:
            return "{} link {} cannot use any granted alias ({})".format(item, self.link_index + 1, names)
        details_parts = []
        for blocker in self.blockers:
            if blocker.link is None:
                details_parts.append(
                    "{} ({}) is held to {} by another original definition".format(
                        blocker.alias, blocker.key, blocker.target_url
                    )
                )
                continue
            details_parts.append(
                "{} ({}) is held by {} edition {} item {} line {} to {}".format(
                    blocker.alias,
                    blocker.key,
                    blocker.link.item.manual,
                    blocker.link.item.edition,
                    blocker.link.item.number,
                    blocker.link.item.line,
                    blocker.target_url,
                )
            )
        details = "; ".join(details_parts)
        return "{} link {} has granted aliases ({}) but each is blocked: {}".format(
            item, self.link_index + 1, names, details
        )


@dataclass(frozen=True)
class StructureDamage:
    """A place where supplied Markdown no longer reads like the original."""

    path: Tuple[Any, ...]
    message: str
    segment: Optional[int] = None
    item: Optional[ItemRef] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "path": list(self.path),
            "segment": self.segment,
            "item": None
            if self.item is None
            else {
                "manual": self.item.manual,
                "edition": self.item.edition,
                "number": self.item.number,
                "line": self.item.line,
                "offset": self.item.offset,
            },
            "message": self.message,
        }


class NoCompliantManuscript(HandoverError):
    """Raised when no one manuscript can satisfy the permission table."""

    def __init__(
        self,
        conflicts: Sequence[AliasConflict] = (),
        damage: Sequence[StructureDamage] = (),
        message: Optional[str] = None,
    ):
        self.conflicts = tuple(conflicts)
        self.damage = tuple(damage)
        pieces = []
        if message:
            pieces.append(message)
        pieces.extend(conflict.message() for conflict in conflicts)
        pieces.extend(damage.message for damage in damage)
        if not pieces:
            pieces.append("no compliant manuscript exists")
        super().__init__("\n".join(pieces))


def normalize_alias(alias: str) -> str:
    """Use Mistune's own reference-key matching for alias equality."""
    return unikey(alias)


def plain_text(tokens: Iterable[Dict[str, Any]]) -> str:
    """Extract the visible text from inline tokens."""
    parts = []
    for token in tokens:
        if token.get("type") == "text":
            parts.append(token.get("raw", ""))
        elif token.get("type") == "codespan":
            parts.append(token.get("raw", ""))
        elif token.get("type") == "inline_html":
            continue
        children = token.get("children")
        if children:
            parts.append(plain_text(children))
    return "".join(parts)
