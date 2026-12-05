"""Parse archive receipts into immutable check items.

Each item is extracted by its real source range, then parsed by Mistune on its
own.  Reference-link occurrences are re-attached to exact original lines and
columns by matching their source syntax inside that range.  Definitions are
snapshotted from the original document's ``ref_links`` environment, so an old
catalog can keep the URL that was actually defined at issue time.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple, cast

from ..markdown import Markdown
from ..util import unikey
from .locate import REFERENCE_DEFINITION, line_offsets, scan_runs
from .model import CheckItem, DefinitionSnapshot, ItemRef, LinkOccurrence, SourceDocument, SourceError, plain_text

REF_LINK_SYNTAX = re.compile(
    r"(?P<display>"
    r"!\??\[(?:[^\[\]\\]|\\.)*\]"
    r"|\*\*?\[(?:[^\[\]\\]|\\.)*\]\*\*?"
    r"|\*\[(?:[^\[\]\\]|\\.)*\]\*"
    r"|\[(?:[^\[\]\\]|\\.)*\]"
    r")"
    r"(?:\[(?P<label>(?:[^\[\]\\]|\\.)*)\])?"
)


def read_source(source: SourceDocument) -> str:
    if source.text is not None:
        return source.text
    assert source.path is not None
    try:
        with open(source.path, "rb") as handle:
            return handle.read().decode("utf-8")
    except OSError as error:
        raise SourceError("cannot read {}: {}".format(source.path, error)) from error


def digest_source(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def parse_receipt(source: SourceDocument) -> Tuple[CheckItem, ...]:
    text = read_source(source)
    digest = digest_source(text)
    runs = scan_runs(text)
    if not runs:
        raise SourceError("{} {} has no ordered check items".format(source.manual, source.edition))

    md = Markdown(renderer=None)
    parsed, _all_state = md.parse(text)
    assert isinstance(parsed, list)
    expected = _top_level_numbers(parsed)
    scanned_numbers = [item.number for run in runs for item in run.items]
    if scanned_numbers != expected:
        raise SourceError(
            "{} {}: scanned item numbers {} disagree with Mistune's read {}".format(
                source.manual, source.edition, scanned_numbers, expected
            )
        )

    definitions = _definitions(source, text, digest)
    items: List[CheckItem] = []
    occurrence = 1
    for run in runs:
        for scanned in run.items:
            item_state = md.block.state_cls()
            item_state.env["ref_links"] = {
                key: {"url": snap.url, "label": snap.label, **({"title": snap.title} if snap.title else {})}
                for key, snap in definitions.items()
            }
            parsed, _item_state = md.parse(scanned.text, item_state)
            assert isinstance(parsed, list)
            list_token, item_token = _single_list_item(parsed, scanned.number)
            refs = _ref_occurrences(
                scanned.text,
                scanned.offset,
                scanned.line,
                source,
                digest,
                definitions,
                item_token,
            )
            ref = ItemRef(
                manual=source.manual,
                edition=source.edition,
                content_digest=digest,
                offset=scanned.offset,
                line=scanned.line,
                number=scanned.number,
            )
            links = tuple(
                LinkOccurrence(
                    item=ref,
                    index=index,
                    display=display,
                    original_label=label,
                    key=key,
                    target_url=target,
                    title=title,
                    definition=definition,
                    line=line,
                    offset=offset,
                    style=cast(Literal["full", "collapsed", "shortcut"], style),
                    column=column,
                    document_offset=scanned.offset + offset,
                )
                for index, (display, label, key, target, title, definition, line, offset, style, column) in enumerate(refs)
            )
            body_lines = scanned.text.splitlines()
            items.append(
                CheckItem(
                    order=occurrence,
                    ref=ref,
                    source_path=source.path,
                    source_revision=source.source_revision,
                    start_line=scanned.line,
                    end_line=scanned.line + max(0, len(body_lines) - 1),
                    ordered=True,
                    marker=scanned.marker,
                    number=scanned.number,
                    tight=run.tight,
                    links=links,
                    tokens=tuple(item_token["children"]),
                )
            )
            occurrence += 1
    return tuple(items)


def _top_level_numbers(tokens: Sequence[Dict[str, Any]]) -> List[int]:
    numbers: List[int] = []

    def walk(token_list: Sequence[Dict[str, Any]], top: bool) -> None:
        for token in token_list:
            if token.get("type") == "list" and token.get("attrs", {}).get("ordered"):
                if top:
                    start = token.get("attrs", {}).get("start", 1)
                    children = [child for child in token.get("children", []) if child.get("type") == "list_item"]
                    numbers.extend(range(start, start + len(children)))
                walk(token.get("children", []), False)
            elif token.get("type") == "list":
                walk(token.get("children", []), False)
            else:
                walk(token.get("children", []), top)

    walk(tokens, True)
    return numbers


def _single_list_item(tokens: Sequence[Dict[str, Any]], number: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    lists = [token for token in tokens if token.get("type") == "list"]
    if len(lists) != 1:
        raise SourceError("item {} did not parse as exactly one list".format(number))
    list_token = lists[0]
    items = [child for child in list_token.get("children", []) if child.get("type") == "list_item"]
    if len(items) != 1:
        raise SourceError("item {} did not parse as exactly one list item".format(number))
    attrs = list_token.get("attrs", {})
    if attrs.get("start", 1) != number:
        raise SourceError("item number {} was not preserved".format(number))
    return list_token, items[0]


def _definitions(source: SourceDocument, text: str, digest: str) -> Dict[str, DefinitionSnapshot]:
    md = Markdown(renderer=None)
    _tokens, state = md.parse(text)
    refs = state.env.get("ref_links", {})
    offsets = line_offsets(text)
    result: Dict[str, DefinitionSnapshot] = {}
    for key, attrs in refs.items():
        label = attrs.get("label", key)
        line, offset = _find_definition(text, label, offsets)
        result[key] = DefinitionSnapshot(
            manual=source.manual,
            edition=source.edition,
            content_digest=digest,
            source_revision=source.source_revision,
            label=label,
            key=key,
            url=attrs.get("url", ""),
            title=attrs.get("title"),
            path=source.path,
            line=line,
            offset=offset,
        )
    return result


def _find_definition(text: str, label: str, offsets: Sequence[int]) -> Tuple[int, int]:
    target = unikey(label)
    for index, line in enumerate(text.splitlines()):
        match = REFERENCE_DEFINITION.match(line)
        if match is None:
            continue
        if unikey(match.group("label")) == target:
            return index + 1, offsets[index] + match.start("label")
    return 0, 0


def _ref_occurrences(
    item_text: str,
    base_offset: int,
    base_line: int,
    source: SourceDocument,
    digest: str,
    definitions: Dict[str, DefinitionSnapshot],
    item_token: Dict[str, Any],
) -> List[Tuple[str, str, str, str, Optional[str], DefinitionSnapshot, int, int, str, int]]:
    ast_links = list(_walk_links(item_token))
    result = []
    refs = _source_references(item_text, base_offset, base_line, definitions, ast_links)
    for index, (display, label, key, definition, line, offset, style, column) in enumerate(refs):
        if index >= len(ast_links):
            break
        ast_children, ast_attrs, ast_token = ast_links[index]
        ast_label = ast_token.get("label", "")
        if not ast_label and definition is None:
            continue
        result.append(
            (
                display,
                label,
                key,
                (definition.url if definition is not None else ast_attrs.get("url", "")),
                definition.title if definition is not None else ast_attrs.get("title"),
                definition if definition is not None else _missing_definition(source, digest, label, key, line, offset),
                line,
                offset,
                style,
                column,
            )
        )
    return result


def _source_references(
    item_text: str,
    base_offset: int,
    base_line: int,
    definitions: Dict[str, DefinitionSnapshot],
    ast_links: Sequence[Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]],
) -> List[Tuple[str, str, str, DefinitionSnapshot, int, int, str, int]]:
    found = []
    offsets = line_offsets(item_text)
    ast_index = 0
    for line_index, line in enumerate(item_text.splitlines()):
        position = 0
        while position < len(line):
            match = REF_LINK_SYNTAX.search(line, position)
            if match is None:
                break
            position = match.end()
            if line.startswith("(", match.end()):
                # Inline links are not reference links and cannot be granted.
                continue
            if match.start() > 0 and line[match.start() - 1] == ":":
                continue
            display = _clean_display(match.group("display"))
            label = match.group("label")
            style = "full"
            if label is None:
                if unikey(display) not in definitions:
                    continue
                label = display
                style = "shortcut"
            elif label == "":
                label = display
                style = "collapsed"
            key = unikey(label)
            definition = definitions.get(key)
            if definition is None:
                continue
            if ast_index >= len(ast_links):
                break
            ast_display = plain_text(ast_links[ast_index][0])
            ast_label = ast_links[ast_index][2].get("label", "")
            if ast_display != display:
                # Skip definitions or non-link bracket text before the next
                # actual reference-link AST node.
                continue
            if ast_label and unikey(ast_label) != key:
                continue
            ast_index += 1
            column = match.start("display")
            found.append(
                (
                    display,
                    label,
                    key,
                    definition,
                    base_line + line_index,
                    offsets[line_index] + column,
                    style,
                    column,
                )
            )
    return found


def _clean_display(raw: str) -> str:
    text = raw
    if text.startswith("!"):
        text = text[1:]
    text = text.strip("*_")
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text.replace("\\", "")


def _missing_definition(source: SourceDocument, digest: str, label: str, key: str, line: int, offset: int) -> DefinitionSnapshot:
    return DefinitionSnapshot(
        manual=source.manual,
        edition=source.edition,
        content_digest=digest,
        source_revision=source.source_revision,
        label=label,
        key=key,
        url="",
        title=None,
        path=source.path,
        line=line,
        offset=offset,
    )


def _walk_links(token: Dict[str, Any]) -> Iterable[Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]]:
    for child in token.get("children", []):
        if child.get("type") == "link":
            yield list(child.get("children", [])), child.get("attrs", {}), child
        if "children" in child:
            yield from _walk_links(child)


def item_text(item: CheckItem, text: str) -> str:
    """Extract the original item body for re-emission."""
    lines = text.splitlines(keepends=True)
    start_index = item.start_line - 1
    end_index = item.start_line - 1 + item.end_line - item.start_line + 1
    return "".join(lines[start_index:end_index])
