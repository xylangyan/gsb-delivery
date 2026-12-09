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

"""Tests for :class:`.CollabService` request handling and authorization."""

from __future__ import annotations

import pytest

from mwparserfromhell import parse
from mwparserfromhell.collab import (
    AmbiguousAnchorError,
    AppendRequest,
    AuthorizationError,
    BoundaryError,
    CollabService,
    InsertRequest,
    MoveSectionRequest,
    RemoveNodeRequest,
    ReplaceNodeRequest,
    SectionMovedError,
    SectionNotFoundError,
    SetHeadingLevelRequest,
    StaleRevisionError,
)
from mwparserfromhell.collab.identity import fingerprint_node


def make_append(view, request_id, text, *, client_id=None):
    return AppendRequest(
        request_id=request_id,
        client_id=client_id or view.grant.client_id,
        grant=view.grant,
        base_revision=view.revision,
        text=text,
    )


# --------------------------------------------------------------------------
# Detached views and tab isolation
# --------------------------------------------------------------------------


def test_same_title_sections_get_distinct_anchors(service):
    first = service.open_section("a", "Topic", occurrence=0)
    second = service.open_section("b", "Topic", occurrence=1)
    assert first.grant.anchor.anchor_id != second.grant.anchor.anchor_id
    assert "alpha" in first.section_text
    assert "beta" in second.section_text


def test_duplicate_title_requires_disambiguation(service):
    with pytest.raises(AmbiguousAnchorError) as info:
        service.open_section("a", "Topic")
    assert info.value.matches == 2


def test_snapshot_is_detached_from_authoritative_tree(service):
    view = service.open_section("a", "Topic", occurrence=0)
    draft = parse(view.section_text)
    draft.append("mutated only in the draft\n")
    assert "mutated only in the draft" not in service.document_text()


def test_snapshot_fingerprints_match_live_nodes(service):
    view = service.open_section("a", "Other")
    start = view.grant.anchor.span[0]
    live = service.code.nodes[start : start + len(view.node_fingerprints)]
    assert view.node_fingerprints == [
        fingerprint_node(node) for node in live
    ]


def test_append_in_one_tab_does_not_leak_into_neighbor_tab(service):
    first = service.open_section("a", "Topic", occurrence=0)
    second = service.open_section("b", "Topic", occurrence=1)
    second_before = second.section_text

    service.submit(make_append(first, "r1", "postscript\n"))

    second_after = service.open_by_grant("b", second.grant)
    assert second_after.section_text == second_before
    assert "postscript" in service.open_by_grant("a", first.grant).section_text


# --------------------------------------------------------------------------
# Incremental edit operations
# --------------------------------------------------------------------------


def test_insert_before_and_after_marker(service):
    view = service.open_section("a", "Other")
    body_fp = view.node_fingerprints[1]
    service.submit(
        InsertRequest(
            request_id="ins",
            client_id="a",
            grant=view.grant,
            base_revision=0,
            marker_fp=body_fp,
            text="before-body\n",
            before=True,
        )
    )
    text = service.open_by_grant("a", view.grant).section_text
    assert text.index("before-body") < text.index("gamma")


def test_replace_node(service):
    view = service.open_section("a", "Other")
    body_fp = view.node_fingerprints[1]
    service.submit(
        ReplaceNodeRequest(
            request_id="rep",
            client_id="a",
            grant=view.grant,
            base_revision=0,
            node_fp=body_fp,
            text="replaced body\n",
        )
    )
    assert "replaced body" in service.open_by_grant("a", view.grant).section_text
    assert "gamma line" not in service.document_text()


def test_remove_node_inside_section(service):
    view = service.open_section("a", "Other")
    body_fp = view.node_fingerprints[1]
    service.submit(
        RemoveNodeRequest(
            request_id="rm",
            client_id="a",
            grant=view.grant,
            base_revision=0,
            node_fp=body_fp,
        )
    )
    assert "gamma line" not in service.open_by_grant("a", view.grant).section_text


def test_removing_heading_is_rejected(service):
    view = service.open_section("a", "Other")
    heading_fp = view.node_fingerprints[0]
    with pytest.raises(BoundaryError):
        service.submit(
            RemoveNodeRequest(
                request_id="rmh",
                client_id="a",
                grant=view.grant,
                base_revision=0,
                node_fp=heading_fp,
            )
        )


# --------------------------------------------------------------------------
# Boundary enforcement
# --------------------------------------------------------------------------


def test_cross_section_marker_reports_exact_offending_index(service):
    view = service.open_section("b", "Other")
    outside_node = service.code.nodes[0]  # lead paragraph node
    outside_fp = fingerprint_node(outside_node)
    with pytest.raises(BoundaryError) as info:
        service.submit(
            InsertRequest(
                request_id="cross",
                client_id="b",
                grant=view.grant,
                base_revision=0,
                marker_fp=outside_fp,
                text="x",
                before=True,
            )
        )
    assert info.value.offending_index == 0
    assert info.value.granted_start > 0
    # Nothing was written.
    assert "x" not in service.document_text().replace("=== Nested ===", "")


def test_missing_node_is_a_not_found_not_a_silent_write(service):
    view = service.open_section("b", "Other")
    with pytest.raises(SectionNotFoundError):
        service.submit(
            RemoveNodeRequest(
                request_id="gone",
                client_id="b",
                grant=view.grant,
                base_revision=0,
                node_fp="deadbeef",
            )
        )


# --------------------------------------------------------------------------
# Heading promotion and section moves
# --------------------------------------------------------------------------


def test_promote_heading_and_old_grant_reads_it_back(service):
    view = service.open_section("c", "Other")
    service.submit(
        SetHeadingLevelRequest(
            request_id="promo",
            client_id="c",
            grant=view.grant,
            base_revision=0,
            level=1,
        )
    )
    reopened = service.open_by_grant("c", view.grant)
    assert reopened.section_text.startswith("= Other =")
    # The nested level-3 section is now absorbed differently as levels shift.
    assert service.revision == 1


def test_move_section_and_read_through_old_grant(service):
    source = service.open_section("a", "Topic", occurrence=0)
    target = service.open_section("c", "Other")
    issued_position = source.grant.anchor.span[0]

    service.submit(
        MoveSectionRequest(
            request_id="move",
            client_id="a",
            grant=source.grant,
            base_revision=0,
            target_grant=target.grant,
            before=True,
        )
    )

    with pytest.raises(SectionMovedError) as info:
        service.read_granted(source.grant)
    assert info.value.old_index == issued_position
    assert info.value.new_index != issued_position

    moved = service.open_by_grant("a", source.grant)
    assert "alpha line" in moved.section_text


def test_move_keeps_section_content_intact(service):
    source = service.open_section("a", "Topic", occurrence=0)
    target = service.open_section("c", "Other")
    before_text = source.section_text
    service.submit(
        MoveSectionRequest(
            request_id="move2",
            client_id="a",
            grant=source.grant,
            base_revision=0,
            target_grant=target.grant,
            before=False,
        )
    )
    assert (
        service.open_by_grant("a", source.grant).section_text == before_text
    )


def test_move_with_unissued_target_grant_is_rejected(service):
    source = service.open_section("a", "Topic", occurrence=0)
    other = service.open_section("c", "Other")
    # Fabricate a target grant object that the service never issued.
    forged_target = other.grant
    service._grants.pop(forged_target.grant_id)
    with pytest.raises(AuthorizationError):
        service.submit(
            MoveSectionRequest(
                request_id="forged-move",
                client_id="a",
                grant=source.grant,
                base_revision=0,
                target_grant=forged_target,
                before=True,
            )
        )


# --------------------------------------------------------------------------
# Revision and authorization
# --------------------------------------------------------------------------


def test_stale_revision_rejected_without_mutation(service, doc):
    view = service.open_section("a", "Topic", occurrence=0)
    service.submit(make_append(view, "first", "one\n"))
    with pytest.raises(StaleRevisionError) as info:
        service.submit(make_append(view, "second", "two\n"))
    assert info.value.expected_revision == 0
    assert info.value.actual_revision == 1
    assert service.document_text().count("two\n") == 0


def test_section_boundary_differs_across_versions(service):
    # At revision 0, "Other" spans its level-2 body plus the level-3 nested
    # section. Promoting the nested heading to level 2 splits that boundary.
    old_view = service.open_section("a", "Other")
    old_span = tuple(old_view.grant.anchor.span)
    assert "Nested" in old_view.section_text

    nested = service.open_section("a", "Nested")
    service.submit(
        SetHeadingLevelRequest(
            request_id="split",
            client_id="a",
            grant=nested.grant,
            base_revision=0,
            level=2,
        )
    )

    # The old-version request is rejected against the new revision.
    with pytest.raises(StaleRevisionError):
        service.submit(make_append(old_view, "late", "late\n"))

    # Re-opening shows the new, shorter boundary; "Nested" is now its own
    # top-level section rather than part of "Other".
    new_view = service.open_by_grant("a", old_view.grant)
    assert tuple(new_view.grant.anchor.span) != old_span
    assert "Nested" not in new_view.section_text
    standalone = service.open_section("a", "Nested")
    assert "deep line" in standalone.section_text


def test_revoked_grant_cannot_write(service):
    view = service.open_section("b", "Topic", occurrence=1)
    service.revoke_grant(view.grant.grant_id)
    with pytest.raises(AuthorizationError):
        service.submit(make_append(view, "x", "no\n"))
    assert "no\n" not in service.document_text()


def test_foreign_client_cannot_use_grant(service):
    view = service.open_section("a", "Topic", occurrence=0)
    with pytest.raises(AuthorizationError):
        service.submit(make_append(view, "x", "no\n", client_id="intruder"))
    assert "no\n" not in service.document_text()


def test_invalid_grant_never_hits_same_titled_neighbor(service):
    first = service.open_section("a", "Topic", occurrence=0)
    second = service.open_section("b", "Topic", occurrence=1)
    service.revoke_grant(second.grant.grant_id)
    with pytest.raises(AuthorizationError):
        service.submit(make_append(second, "x", "hijack\n"))
    # Neither same-titled section gained the text.
    assert "hijack" not in service.open_by_grant("a", first.grant).section_text
    assert "hijack" not in service.document_text()


def test_open_missing_section_raises(service):
    with pytest.raises(SectionNotFoundError):
        service.open_section("a", "Ghost")


def test_lead_section_open(service):
    lead = service.open_lead("a")
    assert "lead paragraph" in lead.section_text
    assert lead.grant.anchor.is_lead


# --------------------------------------------------------------------------
# Idempotency
# --------------------------------------------------------------------------


def test_identical_request_is_idempotent(service):
    view = service.open_section("d", "Other")
    request = make_append(view, "idem", "once\n")
    first = service.submit(request)
    second = service.submit(request)
    assert second.replayed is True
    assert second.revision == first.revision
    assert service.document_text().count("once\n") == 1


def test_same_request_id_different_payload_rejected(service):
    view = service.open_section("d", "Other")
    service.submit(make_append(view, "dup", "first\n"))
    with pytest.raises(AuthorizationError):
        service.submit(make_append(view, "dup", "second\n"))
    assert service.document_text().count("second\n") == 0


# --------------------------------------------------------------------------
# Heading index maintenance under edits
# --------------------------------------------------------------------------


def test_heading_index_tracks_inserted_and_removed_headings(service):
    view = service.open_section("a", "Topic", occurrence=0)
    service.submit(
        AppendRequest(
            request_id="new-heading",
            client_id="a",
            grant=view.grant,
            base_revision=0,
            text="=== Brand New ===\nfresh\n",
        )
    )
    found = service.open_section("a", "Brand New")
    assert "fresh" in found.section_text
    heading_fp = found.node_fingerprints[0]

    # Remove the nested heading through the parent Topic grant, where it is a
    # body node rather than the protected section-start heading.
    parent = service.open_by_grant("a", view.grant)
    service.submit(
        RemoveNodeRequest(
            request_id="drop-heading",
            client_id="a",
            grant=parent.grant,
            base_revision=1,
            node_fp=heading_fp,
        )
    )
    with pytest.raises(SectionNotFoundError):
        service.open_section("a", "Brand New")
