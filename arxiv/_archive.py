"""Optional archive extraction for full-text indexing of arXiv Atom feeds.

The default `arxiv.Client.results` / `Result` reading path is unchanged. This
module adds an opt-in extraction surface for repositories that index received
Atom response bytes: each `<title>` and `<summary>` field is returned together
with its original entry id, original field, declared content type, original
value, and a searchable text conversion.

Content handling follows the Atom content model declared by each field:

+ `text`: plain text. The Atom XML has already decoded entities, so the value
  is handed over verbatim, including any literal angle brackets.
+ `html`: escaped HTML markup in the field's text node. Only element content
  text is indexed; tag attributes are never used as text.
+ `xhtml`: an XHTML element child (in the XHTML namespace), whose content text
  is indexed.

For rich text, paragraphs and explicit line breaks share one newline rule:
block-level elements (`div`, `p`) and `br` separate lines, while inline
elements (`em`, `a`) keep adjacent words joined without inserted spaces. Only
`div`, `p`, `em`, `a`, and `br` are recognized; any other markup cannot be
verified, so the field is returned unverified with the raw original value for
manual review rather than a guessed conversion. No links are downloaded and no
content is executed.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal, Protocol, cast

# ty cannot inspect these compiled extensions without third-party stubs.
from lxml import etree, html  # ty: ignore[unresolved-import]

from ._feed import _parse_xml

_ATOM_NS = "http://www.w3.org/2005/Atom"
_XHTML_NS = "http://www.w3.org/1999/xhtml"

FieldName = Literal["title", "summary"]
ContentType = Literal["text", "html", "xhtml"]

# Rich-text tags this extractor knows how to flatten. Block-level tags and
# `<br>` break lines; inline tags contribute only their content text.
_INLINE_TAGS = frozenset({"em", "a"})
_BLOCK_TAGS = frozenset({"div", "p"})
_BREAK_TAGS = frozenset({"br"})
_KNOWN_TAGS = _INLINE_TAGS | _BLOCK_TAGS | _BREAK_TAGS

_FIELDS: tuple[FieldName, ...] = ("title", "summary")


def _localname(tag: object) -> str | None:
    """The local tag name, or None for non-element nodes (comments, PIs)."""
    if not isinstance(tag, str):
        return None
    return etree.QName(tag).localname


def _namespace(tag: object) -> str | None:
    """The tag namespace, or None for non-element nodes (comments, PIs)."""
    if not isinstance(tag, str):
        return None
    return etree.QName(tag).namespace


class _Element(Protocol):
    """The read-only element API used by this extractor.

    Clark-notation paths (`{namespace}localname`) let `find`/`iterfind` run
    without a namespace map. Compatibility with real lxml objects is covered
    by the archive tests.
    """

    tag: object
    text: str | None
    tail: str | None

    def get(self, key: str) -> str | None: ...

    def find(self, path: str) -> "_Element | None": ...

    def iterfind(self, path: str) -> Iterator["_Element"]: ...

    def __iter__(self) -> Iterator["_Element"]: ...

    def __len__(self) -> int: ...


@dataclass(frozen=True)
class ArchiveField:
    """One indexable title or summary field from an Atom entry."""

    entry_id: str
    """The entry's `<id>`, identifying the original entry."""

    field: FieldName
    """The original Atom field: `title` or `summary`."""

    content_type: ContentType
    """The content type declared by the field's `type` attribute."""

    text: str
    """The searchable text conversion of the field."""

    original: str
    """The original field value as carried by the parsed Atom document."""

    verified: bool
    """Whether `text` is a verified conversion; `False` flags manual review."""


def _rich_text(elem: _Element) -> tuple[str, bool]:
    """Flatten a supported rich-text element to content text.

    Returns the flattened text and a verification flag. Any element whose tag
    is outside the supported XHTML set makes the whole field unverified.
    Block-level tags and `br` contribute line breaks; inline tags join their
    content text to the surrounding words without added spaces.
    """
    tag = _localname(elem.tag)
    if tag is None or tag not in _KNOWN_TAGS:
        return "", False

    parts: list[str] = []

    def visit(node: _Element) -> bool:
        for child in node:
            child_tag = _localname(child.tag)
            if child_tag is None or child_tag not in _KNOWN_TAGS:
                return False
            if child_tag in _BLOCK_TAGS:
                if parts and not parts[-1].endswith("\n"):
                    parts.append("\n")
                if child.text:
                    parts.append(child.text)
            elif child_tag in _BREAK_TAGS:
                parts.append("\n")
            elif child.text:
                parts.append(child.text)
            if len(child) > 0 and not visit(child):
                return False
            if child_tag in _BLOCK_TAGS and parts and not parts[-1].endswith("\n"):
                parts.append("\n")
            if child_tag not in _BLOCK_TAGS and child.tail:
                parts.append(child.tail)
        return True

    if elem.text:
        parts.append(elem.text)
    verified = visit(elem)
    return "".join(parts).rstrip("\n"), verified


def _xhtml_text(container: _Element) -> tuple[str, bool]:
    """Extract content text from an `xhtml`-typed field's element child."""
    for child in container:
        if _namespace(child.tag) == _XHTML_NS:
            return _rich_text(child)
    return "", False


def _html_text(markup: str) -> tuple[str, bool]:
    """Parse escaped HTML markup and flatten it to content text.

    Markup lxml cannot parse as an HTML fragment is unverifiable, so it is
    returned for manual review instead of raising into feed iteration.
    """
    parser = html.HTMLParser(no_network=True, remove_comments=True)
    try:
        fragment = html.fragment_fromstring(markup, create_parent="div", parser=parser)
    except ValueError:
        return "", False
    return _rich_text(cast(_Element, fragment))


def _extract_field(entry: _Element, field: FieldName) -> ArchiveField | None:
    container = entry.find(f"{{{_ATOM_NS}}}{field}")
    if container is None:
        return None

    id_elem = entry.find(f"{{{_ATOM_NS}}}id")
    entry_id = id_elem.text if id_elem is not None and id_elem.text else ""

    declared = container.get("type")
    content_type: ContentType = (
        cast(ContentType, declared) if declared in ("text", "html", "xhtml") else "text"
    )

    if content_type == "xhtml":
        original = etree.tostring(container, encoding="unicode")
        text, verified = _xhtml_text(container)
    elif content_type == "html":
        original = container.text or ""
        text, verified = _html_text(original)
    else:
        original = container.text or ""
        text, verified = original, True

    return ArchiveField(
        entry_id=entry_id,
        field=field,
        content_type=content_type,
        text=text,
        original=original,
        verified=verified,
    )


def iter_archive_fields(content: bytes | bytearray) -> Iterator[ArchiveField]:
    """Yield indexable title/summary fields from a received arXiv Atom response.

    `content` is the raw Atom response body. The document is parsed with the
    same hardened settings as the feed parser (no network access, no entity
    resolution). Entries lacking an `<id>` are skipped, matching
    `arxiv._feed.parse`. Nothing is fetched or executed.
    """
    root = cast(_Element | None, _parse_xml(content))
    if root is None:
        return

    for entry in root.iterfind(f"{{{_ATOM_NS}}}entry"):
        id_elem = entry.find(f"{{{_ATOM_NS}}}id")
        if id_elem is None or not id_elem.text:
            continue
        for field in _FIELDS:
            extracted = _extract_field(entry, field)
            if extracted is not None:
                yield extracted
