"""Re-read a merged manuscript and check it against the original claims."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..markdown import Markdown
from ..util import unikey
from .model import CheckItem, DefinitionSnapshot, ItemRecord, NoCompliantManuscript, StructureDamage, plain_text
from .receipt import _walk_links


@dataclass(frozen=True)
class ManuscriptReadback:
    """What a fresh parse of the merged manuscript actually reads."""

    number: Optional[int]
    tight: bool
    paragraphs: int
    links: Tuple[Tuple[str, str, str, str], ...] = ()


def verify_manuscript(
    items: Sequence[CheckItem],
    records: Sequence[ItemRecord],
    markdown: str,
    *,
    path: Optional[str] = None,
) -> Tuple[ManuscriptReadback, ...]:
    """Compare the manuscript with each original item and its selected target."""
    md = Markdown(renderer=None)
    tokens, _state = md.parse(markdown)
    assert isinstance(tokens, list)
    readback_items = _walk_ordered_items(tokens)
    if len(readback_items) != len(items):
        raise NoCompliantManuscript(
            damage=(
                StructureDamage(
                    path=("items",),
                    message="merged manuscript reads {} items, expected {}".format(
                        len(readback_items), len(items)
                    ),
                ),
            )
        )

    result = []
    for index, (item, record, readback) in enumerate(zip(items, records, readback_items)):
        number, tight, paragraphs, item_token, list_token = readback
        damage = _structure_damage(item, record, number, tight, paragraphs, index)
        links = list(_walk_links(item_token))
        expected_links = record.links
        if len(links) != len(expected_links):
            damage.append(
                StructureDamage(
                    path=("items", index, "links"),
                    message="item {} reads {} links, expected {}".format(
                        item.number, len(links), len(expected_links)
                    ),
                    item=item.ref,
                )
            )
        for link_index, record_link in enumerate(expected_links):
            expected = record_link.link
            if link_index >= len(links):
                break
            children, attrs, link_token = links[link_index]
            display = plain_text(children)
            if display != expected.occurrence.display:
                damage.append(
                    StructureDamage(
                        path=("items", index, "links", link_index, "display"),
                        message="link display changed from {!r} to {!r}".format(
                            expected.occurrence.display, display
                        ),
                        item=item.ref,
                    )
                )
            if attrs.get("url", "") != expected.target_url:
                damage.append(
                    StructureDamage(
                        path=("items", index, "links", link_index, "url"),
                        message="link target reads {!r}, expected {!r}".format(
                            attrs.get("url", ""), expected.target_url
                        ),
                        item=item.ref,
                    )
                )
            if expected.occurrence.style in ("full", "collapsed", "shortcut") and not link_token.get("label"):
                damage.append(
                    StructureDamage(
                        path=("items", index, "links", link_index, "style"),
                        message="reference link became an inline link; signed reference names may not be bypassed",
                        item=item.ref,
                    )
                )
        if damage:
            raise NoCompliantManuscript(damage=tuple(damage))
        result.append(
            ManuscriptReadback(
                number=number,
                tight=tight,
                paragraphs=paragraphs,
                links=tuple(
                    (
                        plain_text(children),
                        attrs.get("url", ""),
                        link_token.get("label", ""),
                        unikey(link_token.get("label", "")),
                    )
                    for children, attrs, link_token in links
                ),
            )
        )
    return tuple(result)


def compare_structure(
    items: Sequence[CheckItem],
    markdown: str,
    *,
    label: str = "supplied manuscript",
) -> Tuple[StructureDamage, ...]:
    """Report every place where a re-read changes the original item shape.

    The report is deliberately complete instead of stopping at the first
    difference, so callers can point at both the removed blank line (tightness)
    and the extracted paragraph in one diagnosis.
    """
    md = Markdown(renderer=None)
    tokens, _state = md.parse(markdown)
    assert isinstance(tokens, list)
    readback_items = _walk_ordered_items(tokens)
    damage: List[StructureDamage] = []
    if len(readback_items) != len(items):
        damage.append(
            StructureDamage(
                path=("items",),
                message="{} reads {} items, expected {}".format(label, len(readback_items), len(items)),
            )
        )
    for index, item in enumerate(items):
        if index >= len(readback_items):
            break
        number, tight, paragraphs, _item_token, _list_token = readback_items[index]
        damage.extend(_structure_damage(item, None, number, tight, paragraphs, index))
    return tuple(damage)


def _structure_damage(
    item: CheckItem,
    record: Optional[ItemRecord],
    number: Optional[int],
    tight: bool,
    paragraphs: int,
    index: int,
) -> List[StructureDamage]:
    damage: List[StructureDamage] = []
    if item.number is not None and number != item.number:
        damage.append(
            StructureDamage(
                path=("items", index, "number"),
                message="{}: item number changed from {} to {}".format(item.ref.label, item.number, number),
                item=item.ref,
            )
        )
    if tight != item.tight:
        damage.append(
            StructureDamage(
                path=("items", index, "tight"),
                message="{}: {} changed from {} to {}; a removed blank line between list items can cause this".format(
                    item.ref.label,
                    "item {}".format(item.number),
                    "tight" if item.tight else "loose",
                    "tight" if tight else "loose",
                ),
                item=item.ref,
            )
        )
    expected_paragraphs = _paragraph_count(item.tokens)
    if paragraphs != expected_paragraphs:
        damage.append(
            StructureDamage(
                path=("items", index, "paragraphs"),
                message="{}: item {} has {} paragraph(s), expected {}; a paragraph may have been extracted from the list item".format(
                    item.ref.label, item.number, paragraphs, expected_paragraphs
                ),
                item=item.ref,
            )
        )
    return damage


def _paragraph_count(tokens: Sequence[Dict[str, object]]) -> int:
    count = 0
    for token in tokens:
        if token.get("type") in ("paragraph", "block_text"):
            count += 1
    return max(1, count)


def read_back(
    items: Sequence[CheckItem],
    records: Sequence[ItemRecord],
    markdown: str,
) -> Tuple[ManuscriptReadback, ...]:
    """Audit an emitted manuscript against the claims it was built from."""
    return verify_manuscript(items, records, markdown)


def _definitions_from_manuscript(markdown: str) -> Dict[str, DefinitionSnapshot]:
    md = Markdown(renderer=None)
    parsed, state = md.parse(markdown)
    assert isinstance(parsed, list)
    result = {}
    for key, attrs in state.env.get("ref_links", {}).items():
        result[key] = DefinitionSnapshot(
            manual="",
            edition="",
            content_digest="",
            source_revision="",
            label=attrs.get("label", key),
            key=key,
            url=attrs.get("url", ""),
            title=attrs.get("title"),
            path=None,
            line=0,
            offset=0,
        )
    return result


def _walk_ordered_items(
    tokens: Sequence[Dict[str, Any]],
) -> List[Tuple[Optional[int], bool, int, Dict[str, Any], Dict[str, Any]]]:
    found = []
    for token in tokens:
        if token.get("type") == "list" and token.get("attrs", {}).get("ordered"):
            tight = bool(token.get("tight", True))
            start = token.get("attrs", {}).get("start", 1)
            children = [child for child in token.get("children", []) if child.get("type") == "list_item"]
            for index, child in enumerate(children):
                paragraphs = _paragraph_count(child.get("children", []))
                found.append((start + index, tight, paragraphs, child, token))
        else:
            found.extend(_walk_ordered_items(token.get("children", [])))
    return found
