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

"""Tests for node fingerprints and section anchors."""

from __future__ import annotations

import pytest

from mwparserfromhell import parse
from mwparserfromhell.collab.identity import (
    SectionAnchor,
    fingerprint_node,
    fingerprint_nodes,
    find_headings,
    locate_anchor,
    normalize_title,
    prefix_score,
    section_bounds,
)


def test_fingerprint_is_content_based_and_stable():
    code = parse("== H ==\nbody\n")
    first = fingerprint_node(code.nodes[0])
    again = fingerprint_node(parse("== H ==").nodes[0])
    assert first == again
    assert first != fingerprint_node(parse("== X ==").nodes[0])


def test_fingerprint_includes_node_type():
    text_node = parse("foo").nodes[0]
    # A heading and text with different types never collide on type alone.
    heading_node = parse("== foo ==").nodes[0]
    assert fingerprint_node(text_node) != fingerprint_node(heading_node)


def test_fingerprint_nodes_is_order_sensitive():
    a = parse("foo").nodes
    b = parse("bar").nodes
    combined = a + b
    assert fingerprint_nodes(a + b) != fingerprint_nodes(b + a)
    assert fingerprint_nodes(combined) == fingerprint_nodes(list(combined))


def test_normalize_title_matches_loose_rules():
    assert normalize_title("foo bar") == "Foo bar"
    assert normalize_title("foo_bar") == "Foo bar"
    assert normalize_title("") == ""


def test_section_bounds_includes_subsections():
    code = parse("== H ==\na\n=== S ===\nb\n== H2 ==\nc\n")
    h_index = find_headings(code, "H")[0]
    h2_index = find_headings(code, "H2")[0]
    start, stop = section_bounds(code.nodes, h_index)
    assert code.nodes[start] is code.nodes[h_index]
    # The section ends at the next same-or-higher level heading (H2).
    assert stop == h2_index
    assert "=== S ===" in "".join(str(n) for n in code.nodes[start:stop])


def test_find_headings_filters_duplicate_titles():
    code = parse("== Topic ==\na\n== Topic ==\nb\n== Other ==\nc\n")
    assert len(find_headings(code, "Topic")) == 2
    assert len(find_headings(code, "topic")) == 2  # case-insensitive
    assert find_headings(code, "Missing") == []


def test_anchor_round_trips_through_dict():
    code = parse("== H ==\nbody\n")
    start, stop = section_bounds(code.nodes, find_headings(code)[0])
    anchor = SectionAnchor.for_span(code, start, stop, 3)
    data = anchor.to_dict()
    rebuilt = SectionAnchor.from_dict(data)
    assert rebuilt == anchor
    assert rebuilt.span == (start, stop)
    assert rebuilt.revision == 3


def test_locate_anchor_finds_moved_section():
    code = parse("== A ==\na\n== B ==\nb\n")
    a_index = find_headings(code, "A")[0]
    start, stop = section_bounds(code.nodes, a_index)
    anchor = SectionAnchor.for_span(code, start, stop, 0)

    # Physically move section A (heading plus its body) after B, preserving
    # node order via inserts rather than appends.
    moving = list(code.nodes[start:stop])
    length = len(moving)
    del code.nodes[start:stop]
    destination = len(code.nodes)
    for node in reversed(moving):
        code.nodes.insert(destination, node)

    new_start, new_stop = locate_anchor(code, anchor)
    assert new_start != start
    moved_text = "".join(str(n) for n in code.nodes[new_start:new_stop])
    assert moved_text == "".join(str(n) for n in moving)
    assert "a" in moved_text


def test_locate_anchor_distinguishes_same_titled_neighbors():
    code = parse(
        "lead text\n== T ==\nfirst\n== M ==\nmiddle\n== T ==\nsecond\n"
    )
    first_index = find_headings(code, "T")[0]
    start, stop = section_bounds(code.nodes, first_index)
    anchor = SectionAnchor.for_span(code, start, stop, 0)
    assert anchor.prefix_fps  # the lead gives a disambiguating prefix chain

    # Content-only lookup uses the prefix chain to pick the first section.
    located_start, _ = locate_anchor(code, anchor)
    assert located_start == first_index


def test_locate_anchor_with_registry_pins_exact_heading():
    code = parse("== T ==\nfirst\n== T ==\nsecond\n")
    first_index = find_headings(code, "T")[0]
    second_index = find_headings(code, "T")[1]
    start, stop = section_bounds(code.nodes, first_index)
    anchor = SectionAnchor.for_span(code, start, stop, 0)
    registry = {anchor.anchor_id: code.nodes[first_index]}

    located_start, _ = locate_anchor(code, anchor, registry)
    assert located_start == first_index

    # Pointing the registry at the other heading follows that exact node.
    registry[anchor.anchor_id] = code.nodes[second_index]
    located_start, _ = locate_anchor(code, anchor, registry)
    assert located_start == second_index


def test_locate_anchor_via_registry_rejects_deleted_section():
    code = parse("lead text\n== T ==\nfirst\n== T ==\nsecond\n")
    first_index = find_headings(code, "T")[0]
    start, stop = section_bounds(code.nodes, first_index)
    anchor = SectionAnchor.for_span(code, start, stop, 0)
    heading_node = code.nodes[first_index]
    registry = {anchor.anchor_id: heading_node}

    # The service tracks the exact heading node. Deleting that section leaves
    # only a same-titled neighbor, which must not be accepted as the anchor.
    del code.nodes[start:stop]
    with pytest.raises(ValueError):
        locate_anchor(code, anchor, registry)

    # A registry entry explicitly marked deleted is rejected directly.
    registry[anchor.anchor_id] = None
    with pytest.raises(ValueError):
        locate_anchor(code, anchor, registry)


def test_prefix_score_rewards_adjacent_match():
    # The comment forces the surrounding prose into separate Text nodes, so
    # the heading has two distinct prefix nodes to match against.
    code = parse("p0\n<!-- c -->\np1\n== H ==\nbody\n")
    heading_index = find_headings(code)[0]
    prefix_fps = [
        fingerprint_node(code.nodes[heading_index - 2]),
        fingerprint_node(code.nodes[heading_index - 1]),
    ]
    assert prefix_score(code.nodes, heading_index, prefix_fps) == 2
    # The closest single prefix node still matches for a score of one.
    assert prefix_score(code.nodes, heading_index, prefix_fps[-1:]) == 1
    assert prefix_score(code.nodes, heading_index, ["nope"]) == 0
