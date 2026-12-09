# Copyright (C) 2012-2025 Ben Kurtovic <ben.kurtovic@gmail.com>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Stable identities for document nodes and section anchors.

A *fingerprint* is a content hash of a single node (its type plus its wikicode
representation). Fingerprints are cheap to compute and do not depend on a
node's position, so they survive insertions and deletions elsewhere in the
document.

A :class:`SectionAnchor` is the identity of a whole section. It records the
heading fingerprint, a short chain of fingerprints of the nodes immediately
before the heading (used to tell same-titled neighbor sections apart), and a
fingerprint of the section body. Anchors are embedded in grants and travel
with every request, so authorization never relies on a title alone.
"""

from __future__ import annotations

__all__ = [
    "PREFIX_CHAIN_LENGTH",
    "SectionAnchor",
    "fingerprint_node",
    "fingerprint_nodes",
    "normalize_title",
    "prefix_score",
    "section_bounds",
    "find_headings",
    "locate_anchor",
]

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..nodes import Heading

if TYPE_CHECKING:
    from ..nodes import Node
    from ..wikicode import Wikicode

PREFIX_CHAIN_LENGTH = 8
_DIGEST_SIZE = 16


def _digest(data: str) -> str:
    return hashlib.blake2b(
        data.encode("utf8"), digest_size=_DIGEST_SIZE
    ).hexdigest()


def fingerprint_node(node: Node) -> str:
    """Return a stable content fingerprint for a single node."""
    return _digest(f"{type(node).__name__}\x00{node}")


def fingerprint_nodes(nodes) -> str:
    """Return a fingerprint for an ordered sequence of nodes."""
    parts = [str(len(nodes))]
    parts.extend(fingerprint_node(node) for node in nodes)
    return _digest("\x00".join(parts))


def section_bounds(nodes: list[Node], heading_index: int) -> tuple[int, int]:
    """Return the ``[start, stop)`` root-node span of a section.

    A section starts at its heading and ends just before the next heading
    whose level is less than or equal to its own. Subsections are included.
    This mirrors the boundary logic of
    :meth:`.Wikicode.get_sections`.
    """
    heading = nodes[heading_index]
    if not isinstance(heading, Heading):
        raise ValueError(f"node at index {heading_index} is not a Heading")
    level = heading.level
    stop = len(nodes)
    for index in range(heading_index + 1, len(nodes)):
        node = nodes[index]
        if isinstance(node, Heading) and node.level <= level:
            stop = index
            break
    return heading_index, stop


def normalize_title(title: str) -> str:
    """Normalize a heading title the way :meth:`.Wikicode.matches` would.

    Underscores become spaces and the first letter is upper-cased.
    """
    title = title.replace("_", " ")
    return title[0].upper() + title[1:] if title else title


def find_headings(code: Wikicode, title: str | None = None) -> list[int]:
    """Return root-node indices of headings, optionally filtered by title.

    Title comparison uses the same loose matching as
    :meth:`.Wikicode.matches` (case/whitespace/underscore normalization).
    """
    wanted = normalize_title(title) if title is not None else None
    result = []
    for index, node in enumerate(code.nodes):
        if not isinstance(node, Heading):
            continue
        if wanted is None or normalize_title(str(node.title).strip()) == wanted:
            result.append(index)
    return result


def prefix_score(nodes: list[Node], heading_index: int, prefix_fps) -> int:
    """Score how well a candidate matches the recorded prefix chain.

    The score is the length of the longest matching suffix of fingerprints
    immediately preceding the candidate heading.
    """
    if not prefix_fps:
        return 0
    score = 0
    for offset, expected in enumerate(reversed(prefix_fps), start=1):
        candidate_index = heading_index - offset
        if candidate_index < 0:
            break
        if fingerprint_node(nodes[candidate_index]) != expected:
            break
        score += 1
    return score


@dataclass
class SectionAnchor:
    """Identity of a section, independent of its current position.

    Anchors identify sections by node content rather than by title or index,
    so a grant remains valid after the section is moved or after neighboring
    sections are edited.
    """

    anchor_id: str
    title: str
    level: int | None
    heading_fp: str | None
    prefix_fps: list[str]
    body_fp: str
    span: tuple[int, int]
    revision: int
    is_lead: bool = False
    tombstone: bool = field(default=False, repr=False)

    def to_dict(self) -> dict:
        """Serialize the anchor to a JSON-safe dict."""
        return {
            "anchor_id": self.anchor_id,
            "title": self.title,
            "level": self.level,
            "heading_fp": self.heading_fp,
            "prefix_fps": list(self.prefix_fps),
            "body_fp": self.body_fp,
            "span": list(self.span),
            "revision": self.revision,
            "is_lead": self.is_lead,
            "tombstone": self.tombstone,
        }

    @classmethod
    def from_dict(cls, data: dict) -> SectionAnchor:
        """Rebuild an anchor from :meth:`to_dict` output."""
        return cls(
            anchor_id=data["anchor_id"],
            title=data["title"],
            level=data["level"],
            heading_fp=data["heading_fp"],
            prefix_fps=list(data["prefix_fps"]),
            body_fp=data["body_fp"],
            span=tuple(data["span"]),
            revision=data["revision"],
            is_lead=data.get("is_lead", False),
            tombstone=data.get("tombstone", False),
        )

    @staticmethod
    def for_span(
        code: Wikicode,
        start: int,
        stop: int,
        revision: int,
        *,
        is_lead: bool = False,
    ) -> SectionAnchor:
        """Build an anchor for the root-node span ``[start, stop)``."""
        nodes = code.nodes
        if is_lead:
            body = nodes[start:stop]
            anchor_id = _digest(
                "lead\x00" + fingerprint_nodes(body)
            )
            return SectionAnchor(
                anchor_id=anchor_id,
                title="",
                level=None,
                heading_fp=None,
                prefix_fps=[],
                body_fp=fingerprint_nodes(body),
                span=(start, stop),
                revision=revision,
                is_lead=True,
            )

        heading = nodes[start]
        if not isinstance(heading, Heading):
            raise ValueError(f"node at index {start} is not a Heading")
        heading_fp = fingerprint_node(heading)
        chain_start = max(0, start - PREFIX_CHAIN_LENGTH)
        prefix_fps = [
            fingerprint_node(node) for node in nodes[chain_start:start]
        ]
        body_fp = fingerprint_nodes(nodes[start + 1 : stop])
        anchor_id = _digest(
            "section\x00"
            + heading_fp
            + "\x00"
            + fingerprint_nodes(nodes[chain_start:start])
        )
        return SectionAnchor(
            anchor_id=anchor_id,
            title=str(heading.title).strip(),
            level=heading.level,
            heading_fp=heading_fp,
            prefix_fps=prefix_fps,
            body_fp=body_fp,
            span=(start, stop),
            revision=revision,
        )


def locate_anchor(
    code: Wikicode,
    anchor: SectionAnchor,
    registry: dict[str, Node | None] | None = None,
) -> tuple[int, int]:
    """Locate an anchor on the current document.

    Returns the current ``[start, stop)`` root-node span. Raises
    :class:`ValueError` (wrapped by the service layer into a domain error)
    when the section cannot be found or when only a same-titled neighbor
    matches.

    Lookup order:

    1. The server's identity registry, which tracks the exact heading node
       across moves and heading replacements.
    2. Fingerprint matching, disambiguated by the prefix chain so that
       same-titled neighbor sections can never be selected by mistake.
    """
    nodes = code.nodes

    if anchor.is_lead:
        if not nodes or not isinstance(nodes[0], Heading) or anchor.span[0] == 0:
            first_heading = next(
                (i for i, n in enumerate(nodes) if isinstance(n, Heading)),
                len(nodes),
            )
            return 0, first_heading
        raise ValueError("lead section no longer exists at document start")

    if anchor.tombstone:
        raise ValueError("section was deleted")

    if registry is not None and anchor.anchor_id in registry:
        tracked = registry[anchor.anchor_id]
        if tracked is None:
            raise ValueError("section was deleted")
        for index, node in enumerate(nodes):
            if node is tracked:
                return section_bounds(nodes, index)
        raise ValueError("tracked heading node is no longer in the document")

    candidates = [
        index
        for index, node in enumerate(nodes)
        if isinstance(node, Heading)
        and fingerprint_node(node) == anchor.heading_fp
    ]
    if not candidates:
        raise ValueError(
            "heading identity changed beyond the recorded anchor; "
            "the grant cannot be re-bound to a same-titled neighbor"
        )

    if len(candidates) == 1 and not anchor.prefix_fps:
        heading_index = candidates[0]
    else:
        ranked = sorted(
            candidates,
            key=lambda index: prefix_score(
                nodes, index, anchor.prefix_fps
            ),
            reverse=True,
        )
        best = ranked[0]
        best_score = prefix_score(nodes, best, anchor.prefix_fps)
        if anchor.prefix_fps and best_score == 0:
            raise ValueError(
                "only same-titled neighbor sections match; prefix identity "
                "does not correspond to the granted section"
            )
        if len(ranked) > 1 and best_score == prefix_score(
            nodes, ranked[1], anchor.prefix_fps
        ):
            raise ValueError("section anchor is ambiguous after edits")
        heading_index = best

    return section_bounds(nodes, heading_index)
