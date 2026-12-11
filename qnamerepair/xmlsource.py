"""Source-preserving XML scanning, minimal editing and namespace resolution.

The repair work order has to be auditable at the level of individual markup
locations, so edits are applied as span replacements on the original document
text instead of round-tripping through a serializer.  Authoritative expanded
names are read back with lxml (the same kind of entry point a daily XML reader
uses).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # lxml is available in the task environment; resolution still has a
    # stdlib fallback path through the scanner's own namespace map.
    from lxml import etree as _lxml_etree
except ImportError:  # pragma: no cover
    _lxml_etree = None


QName = tuple[str | None, str]

_TOKEN_RE = re.compile(r"[^\s]+")


@dataclass
class AttrSpan:
    name: str
    value: str
    name_start: int
    name_end: int
    value_start: int
    value_end: int
    start: int
    end: int

    @property
    def key(self) -> str:
        return self.name


@dataclass
class StartTag:
    name: str
    prefix: str | None
    local: str
    start: int
    end: int
    name_start: int
    name_end: int
    close_pos: int
    self_closing: bool
    attrs: list[AttrSpan] = field(default_factory=list)

    def attr(self, name: str) -> AttrSpan | None:
        for attr in self.attrs:
            if attr.name == name:
                return attr
        return None

    @property
    def insertion_point(self) -> int:
        """Offset where a new attribute can be inserted."""
        return self.close_pos - (1 if self.self_closing else 0)


@dataclass
class Node:
    tag: StartTag
    parent: Node | None = None
    children: list[Node] = field(default_factory=list)
    text_ranges: list[tuple[int, int]] = field(default_factory=list)
    end: int = -1


@dataclass
class RawEdit:
    """One atomic mutation against the original text."""

    kind: str
    start: int
    end: int
    replacement: str
    location: str
    detail: dict[str, Any] = field(default_factory=dict)
    seq: int = 0


def line_col(text: str, offset: int) -> tuple[int, int]:
    line = text.count("\n", 0, offset) + 1
    last_nl = text.rfind("\n", 0, offset)
    return line, offset - last_nl


def _parse_attributes(text: str, tag_start: int, tag_end: int) -> list[AttrSpan]:
    attrs: list[AttrSpan] = []
    i = tag_start
    while i < tag_end:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == ">":
            break
        if ch == "/":
            i += 1
            continue
        name_start = i
        while i < tag_end and text[i] not in " \t\r\n=/>":
            i += 1
        name = text[name_start:i]
        name_end = i
        while i < tag_end and text[i] in " \t\r\n":
            i += 1
        if i < tag_end and text[i] == "=":
            i += 1
            while i < tag_end and text[i] in " \t\r\n":
                i += 1
            quote = text[i] if i < tag_end else ""
            if quote in ('"', "'"):
                i += 1
                value_start = i
                while i < tag_end and text[i] != quote:
                    i += 1
                value = text[value_start:i]
                value_end = i
                if i < tag_end:
                    i += 1
                attr_end = i
            else:
                value_start = value_end = i
                value = ""
                while i < tag_end and text[i] not in " \t\r\n/>":
                    i += 1
                attr_end = i
        else:
            value = ""
            value_start = value_end = i
            attr_end = i
        attrs.append(
            AttrSpan(
                name=name,
                value=value,
                name_start=name_start,
                name_end=name_end,
                value_start=value_start,
                value_end=value_end,
                start=name_start,
                end=attr_end,
            )
        )
    return attrs


def scan_tags(text: str) -> list[StartTag]:
    """Return every start tag with precise attribute spans."""
    tags: list[StartTag] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "<":
            i += 1
            continue
        if text.startswith("<!--", i):
            end = text.find("-->", i + 4)
            i = n if end == -1 else end + 3
            continue
        if text.startswith("<![CDATA[", i):
            end = text.find("]]>", i + 9)
            i = n if end == -1 else end + 3
            continue
        if text.startswith("<?", i) or text.startswith("<!", i):
            end = text.find(">", i)
            i = n if end == -1 else end + 1
            continue
        tag_start = i
        j = i + 1
        while j < n and text[j] != ">":
            j += 1
        if j >= n:
            break
        raw_name = text[i + 1 : j].strip().split()[0] if j > i + 1 else ""
        self_closing = text[j - 1] == "/"
        name_part = raw_name[:-1] if self_closing else raw_name
        prefix: str | None = None
        local = name_part
        if ":" in name_part:
            prefix, local = name_part.split(":", 1)
        name_start = i + 1
        name_end = name_start + len(name_part)
        attrs = _parse_attributes(text, name_end, j)
        tags.append(
            StartTag(
                name=name_part,
                prefix=prefix,
                local=local,
                start=tag_start,
                end=j + 1,
                name_start=name_start,
                name_end=name_end,
                close_pos=j,
                self_closing=self_closing,
                attrs=attrs,
            )
        )
        i = j + 1
    return tags


def build_tree(text: str) -> Node:
    """Build a lightweight element tree with source spans."""
    root = Node(tag=StartTag("", None, "#document", 0, 0, 0, 0, 0, False))
    stack: list[Node] = [root]
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "<":
            nxt = text.find("<", i)
            if nxt == -1:
                nxt = n
            if stack:
                stack[-1].text_ranges.append((i, nxt))
            i = nxt
            continue
        if text.startswith("<!--", i):
            end = text.find("-->", i + 4)
            i = n if end == -1 else end + 3
            continue
        if text.startswith("<![CDATA[", i):
            end = text.find("]]>", i + 9)
            i = n if end == -1 else end + 3
            continue
        if text.startswith("<?", i) or text.startswith("<!", i):
            end = text.find(">", i)
            i = n if end == -1 else end + 1
            continue
        if text.startswith("</", i):
            end = text.find(">", i)
            end = n if end == -1 else end + 1
            if len(stack) > 1:
                node = stack.pop()
                node.end = end
            i = end
            continue
        tags = scan_tags(text[i:])
        if not tags:
            i += 1
            continue
        tag = tags[0]
        tag.start += i
        tag.end += i
        tag.name_start += i
        tag.name_end += i
        tag.close_pos += i
        for attr in tag.attrs:
            attr.name_start += i
            attr.name_end += i
            attr.value_start += i
            attr.value_end += i
            attr.start += i
            attr.end += i
        node = Node(tag=tag, parent=stack[-1])
        stack[-1].children.append(node)
        if not tag.self_closing:
            stack.append(node)
        else:
            node.end = tag.end
        i = tag.end
    while len(stack) > 1:
        node = stack.pop()
        node.end = n
    return root


def _predicate_matches(tag: StartTag, predicate: str | None) -> bool:
    if not predicate:
        return True
    attr_name, _, expected = predicate.strip().strip("[]").partition("=")
    attr_name = attr_name.strip().lstrip("@")
    expected = expected.strip().strip("'\"")
    attr = tag.attr(attr_name)
    return attr is not None and attr.value == expected


def find_node(text: str, locator: str) -> Node:
    """Locate an element by a small XPath-ish path.

    Segments are ``local-name`` or ``prefix:local-name`` (prefix is ignored for
    matching) with an optional ``[@attr='value']`` predicate.  The first
    segment matches the document root element; a leading ``/`` is accepted.
    """
    tree = build_tree(text)
    body = locator.strip().lstrip("/")
    segments = [seg for seg in body.split("/") if seg]
    current = tree.children
    node: Node | None = None
    for segment in segments:
        if "[" in segment:
            name_part, predicate = segment.split("[", 1)
            predicate = "[" + predicate
        else:
            name_part, predicate = segment, None
        local = name_part.split(":", 1)[-1]
        matches = [
            child
            for child in current
            if child.tag.local == local and _predicate_matches(child.tag, predicate)
        ]
        if not matches:
            raise KeyError(
                f"locator {locator!r} matched no element at segment {segment!r}"
            )
        if len(matches) > 1:
            raise KeyError(f"locator {locator!r} is ambiguous at segment {segment!r}")
        node = matches[0]
        current = node.children
    if node is None:
        raise KeyError(f"empty locator {locator!r}")
    return node


def element_span(text: str, locator: str) -> tuple[int, int, Node]:
    node = find_node(text, locator)
    return node.tag.start, node.end, node


def extract_fragment(text: str, locator: str) -> tuple[str, int, int]:
    start, end, _ = element_span(text, locator)
    return text[start:end], start, end


def _navigate(node: Node, segments: list[str]) -> Node:
    current = node.children
    target = node
    for segment in segments:
        if "[" in segment:
            name_part, predicate = segment.split("[", 1)
            predicate = "[" + predicate
        else:
            name_part, predicate = segment, None
        local = name_part.split(":", 1)[-1]
        matches = [
            child
            for child in current
            if child.tag.local == local and _predicate_matches(child.tag, predicate)
        ]
        if not matches:
            raise KeyError(f"relative locator segment {segment!r} matched nothing")
        if len(matches) > 1:
            raise KeyError(f"relative locator segment {segment!r} ambiguous")
        target = matches[0]
        current = target.children
    return target


def find_relative_node(fragment_text: str, rel_locator: str) -> Node:
    """Resolve a path relative to a fragment's root element.

    ``"."`` or ``""`` selects the fragment root itself; otherwise segments are
    descendants of the fragment root.
    """
    tree = build_tree(fragment_text)
    if not tree.children:
        raise KeyError("fragment has no root element")
    root_node = tree.children[0]
    rel = (rel_locator or ".").strip()
    if rel in (".", "/"):
        return root_node
    segments = [seg for seg in rel.lstrip("/").split("/") if seg and seg != "."]
    return _navigate(root_node, segments)


def relative_token_edit(
    fragment_text: str,
    rel_locator: str,
    token_index: int,
    replacement_token: str,
    location: str,
    detail: dict[str, Any] | None = None,
    seq: int = 0,
) -> RawEdit:
    node = find_relative_node(fragment_text, rel_locator)
    for text_range in node.text_ranges:
        spans = token_spans(text_range, fragment_text)
        if token_index < len(spans):
            start, end, original = spans[token_index]
            line, column = line_col(fragment_text, start)
            return RawEdit(
                kind="replace_token",
                start=start,
                end=end,
                replacement=replacement_token,
                location=location,
                detail={
                    **(detail or {}),
                    "line": line,
                    "column": column,
                    "before_token": original,
                    "after_token": replacement_token,
                    "token_index": token_index,
                },
                seq=seq,
            )
    raise KeyError(f"token index {token_index} not found at relative {rel_locator!r}")


def relative_attr_insert_edit(
    fragment_text: str,
    rel_locator: str,
    attr_name: str,
    value: str,
    location: str,
    detail: dict[str, Any] | None = None,
    seq: int = 0,
) -> RawEdit:
    attr_text = f'{attr_name}="{value}"'
    node = find_relative_node(fragment_text, rel_locator)
    point = node.tag.insertion_point
    line, column = line_col(fragment_text, point)
    merged_detail = dict(detail or {})
    merged_detail.update(
        {"line": line, "column": column, "attribute": attr_name, "value": value}
    )
    return RawEdit(
        kind="insert_attr",
        start=point,
        end=point,
        replacement=f" {attr_text}",
        location=f"{location}:{attr_text}",
        detail=merged_detail,
        seq=seq,
    )


def parse_expanded_name(name: str) -> tuple[str | None, str]:
    if name.startswith("{"):
        uri, _, local = name[1:].partition("}")
        return uri or None, local
    return None, name


def token_spans(
    text_node_range: tuple[int, int], text: str
) -> list[tuple[int, int, str]]:
    """Return ``(start, end, token)`` spans for whitespace separated tokens."""
    lo, hi = text_node_range
    segment = text[lo:hi]
    tokens: list[tuple[int, int, str]] = []
    for match in _TOKEN_RE.finditer(segment):
        tokens.append((lo + match.start(), lo + match.end(), match.group(0)))
    return tokens


def apply_edits(text: str, edits: list[RawEdit]) -> str:
    ordered = sorted(edits, key=lambda edit: (edit.start, edit.end, edit.seq))
    pieces: list[str] = []
    cursor = 0
    for edit in ordered:
        if edit.start < cursor:
            raise ValueError(
                f"overlapping edits at {edit.location}: "
                f"[{edit.start},{edit.end}) overlaps cursor {cursor}"
            )
        pieces.append(text[cursor : edit.start])
        pieces.append(edit.replacement)
        cursor = edit.end
    pieces.append(text[cursor:])
    return "".join(pieces)


def insert_attribute_edit(
    text: str,
    locator: str,
    attr_text: str,
    location: str,
    detail: dict[str, Any] | None = None,
    seq: int = 0,
) -> RawEdit:
    """Create an edit inserting `` attr="value"`` into the located start tag."""
    _, _, node = element_span(text, locator)
    point = node.tag.insertion_point
    line, column = line_col(text, point)
    return RawEdit(
        kind="insert_attr",
        start=point,
        end=point,
        replacement=f" {attr_text}",
        location=f"{location}#{locator}:{attr_text}",
        detail={
            **(detail or {}),
            "line": line,
            "column": column,
            "attribute": attr_text,
        },
        seq=seq,
    )


def replace_token_edit(
    text: str,
    code_locator: str,
    token_index: int,
    replacement_token: str,
    location: str,
    detail: dict[str, Any] | None = None,
    seq: int = 0,
) -> RawEdit:
    """Create an edit replacing one whitespace token of the code element text."""
    node = find_node(text, code_locator)
    full_text = text
    for text_range in node.text_ranges:
        spans = token_spans(text_range, full_text)
        if token_index < len(spans):
            start, end, original = spans[token_index]
            line, column = line_col(full_text, start)
            return RawEdit(
                kind="replace_token",
                start=start,
                end=end,
                replacement=replacement_token,
                location=f"{location}#{code_locator}[{token_index}]",
                detail={
                    **(detail or {}),
                    "line": line,
                    "column": column,
                    "before_token": original,
                    "after_token": replacement_token,
                    "token_index": token_index,
                },
                seq=seq,
            )
    raise KeyError(f"token index {token_index} not found in {code_locator}")


def split_qname(token: str, nsmap: dict[str | None, str]) -> QName:
    if ":" in token:
        prefix, local = token.split(":", 1)
        if prefix not in nsmap:
            return (f"__undefined_prefix__:{prefix}", local)
        uri = nsmap[prefix]
        return (uri if uri else None, local)
    uri = nsmap.get(None)
    return (uri if uri else None, token)


@dataclass
class Resolution:
    target_id: str
    document: str
    locator: str
    token_index: int
    lexical: str
    prefix: str | None
    uri: str | None
    local: str
    expected_uri: str | None
    expected_local: str
    ok: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "document": self.document,
            "locator": self.locator,
            "token_index": self.token_index,
            "lexical": self.lexical,
            "prefix": self.prefix,
            "expanded_uri": self.uri,
            "local": self.local,
            "expected_uri": self.expected_uri,
            "expected_local": self.expected_local,
            "ok": self.ok,
        }


def _lxml_find(root: Any, locator: str) -> Any:
    body = locator.strip().lstrip("/")
    current = [root]
    node = root
    for segment in [seg for seg in body.split("/") if seg]:
        if "[" in segment:
            name_part, predicate = segment.split("[", 1)
            predicate = "[" + predicate
        else:
            name_part, predicate = segment, None
        local = name_part.split(":", 1)[-1]
        wanted_attr = None
        wanted_value = None
        if predicate:
            inner = predicate.strip("[]")
            attr_name, _, expected = inner.partition("=")
            wanted_attr = attr_name.strip().lstrip("@")
            wanted_value = expected.strip().strip("'\"")
        found: list[Any] = []
        for candidate in current:
            tag_local = etree_local(candidate.tag)
            if tag_local != local:
                continue
            if wanted_attr is not None and candidate.get(wanted_attr) != wanted_value:
                continue
            found.append(candidate)
        if len(found) != 1:
            raise KeyError(
                f"lxml locator {locator!r} segment {segment!r} found {len(found)}"
            )
        node = found[0]
        current = list(node)
    return node


def etree_local(tag: Any) -> str:
    if isinstance(tag, str) and tag.startswith("{"):
        return tag.split("}", 1)[1]
    return str(tag).rsplit(":", 1)[-1]


def resolve_document_slots(
    xml_text: str,
    document_id: str,
    slot_targets: list[dict[str, Any]],
    label_targets: list[dict[str, Any]] | None = None,
) -> tuple[list[Resolution], list[dict[str, Any]]]:
    """Resolve QName tokens and element labels in a parsed output document.

    ``slot_targets`` entries: ``{id, locator, index, expected_uri, local}``.
    ``label_targets`` entries: ``{id, locator, expected_uri, local, text?}``.
    """
    if _lxml_etree is None:  # pragma: no cover
        raise RuntimeError("lxml is required for authoritative resolution")
    root = _lxml_etree.fromstring(xml_text.encode("utf-8"))
    resolutions: list[Resolution] = []
    for target in slot_targets:
        code_el = _lxml_find(root, target["locator"])
        text = code_el.text or ""
        tokens = text.split()
        index = int(target["index"])
        lexical = tokens[index]
        uri, local = split_qname(lexical, dict(code_el.nsmap))
        expected_uri = target.get("expected_uri")
        expected_uri = expected_uri if expected_uri else None
        ok = (uri or None) == expected_uri and local == target.get("local", local)
        resolutions.append(
            Resolution(
                target_id=target["id"],
                document=document_id,
                locator=target["locator"],
                token_index=index,
                lexical=lexical,
                prefix=lexical.split(":", 1)[0] if ":" in lexical else None,
                uri=uri,
                local=local,
                expected_uri=expected_uri,
                expected_local=target.get("local", local),
                ok=ok,
            )
        )
    labels: list[dict[str, Any]] = []
    for target in label_targets or []:
        el = _lxml_find(root, target["locator"])
        tag = el.tag
        actual_uri = (
            tag.split("}", 1)[0][1:]
            if isinstance(tag, str) and tag.startswith("{")
            else None
        )
        actual_local = etree_local(tag)
        expected_uri = target.get("expected_uri") or None
        text_value = el.text or ""
        labels.append(
            {
                "id": target["id"],
                "document": document_id,
                "locator": target["locator"],
                "expanded_uri": actual_uri,
                "local": actual_local,
                "expected_uri": expected_uri,
                "expected_local": target.get("local", actual_local),
                "ok": (actual_uri or None) == expected_uri
                and actual_local == target.get("local", actual_local),
                "text": text_value,
                "text_matches": target.get("text") is None
                or text_value == target["text"],
            }
        )
    return resolutions, labels


def sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")
