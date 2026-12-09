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

"""Serialization round-trip tests for grants, anchors and requests."""

from __future__ import annotations

import pytest

from mwparserfromhell.collab import (
    AppendRequest,
    Grant,
    InsertRequest,
    MoveSectionRequest,
    RemoveNodeRequest,
    ReplaceNodeRequest,
    SetHeadingLevelRequest,
    request_from_dict,
)


def _view(service, title="Other", **kwargs):
    return service.open_section("a", title, **kwargs)


def test_grant_round_trip(service):
    view = _view(service)
    data = view.grant.to_dict()
    rebuilt = Grant.from_dict(data)
    assert rebuilt.grant_id == view.grant.grant_id
    assert rebuilt.anchor.anchor_id == view.grant.anchor.anchor_id
    assert rebuilt.issued_revision == view.grant.issued_revision


@pytest.mark.parametrize(
    "factory",
    [
        lambda v: AppendRequest(
            request_id="r", client_id="a", grant=v.grant,
            base_revision=v.revision, text="t\n",
        ),
        lambda v: InsertRequest(
            request_id="r", client_id="a", grant=v.grant,
            base_revision=v.revision, marker_fp=v.node_fingerprints[1],
            text="t\n", before=True,
        ),
        lambda v: ReplaceNodeRequest(
            request_id="r", client_id="a", grant=v.grant,
            base_revision=v.revision, node_fp=v.node_fingerprints[1],
            text="t\n",
        ),
        lambda v: RemoveNodeRequest(
            request_id="r", client_id="a", grant=v.grant,
            base_revision=v.revision, node_fp=v.node_fingerprints[1],
        ),
        lambda v: SetHeadingLevelRequest(
            request_id="r", client_id="a", grant=v.grant,
            base_revision=v.revision, level=3,
        ),
    ],
)
def test_request_round_trip(service, factory):
    view = _view(service)
    request = factory(view)
    rebuilt = request_from_dict(request.to_dict())
    assert rebuilt.to_dict() == request.to_dict()
    assert type(rebuilt) is type(request)


def test_move_request_round_trip(service):
    source = service.open_section("a", "Topic", occurrence=0)
    target = service.open_section("c", "Other")
    request = MoveSectionRequest(
        request_id="r",
        client_id="a",
        grant=source.grant,
        base_revision=0,
        target_grant=target.grant,
        before=True,
    )
    rebuilt = request_from_dict(request.to_dict())
    assert isinstance(rebuilt, MoveSectionRequest)
    assert rebuilt.before is True
    assert (
        rebuilt.target_grant.anchor.anchor_id
        == target.grant.anchor.anchor_id
    )


def test_unknown_operation_rejected(service):
    view = _view(service)
    data = view.grant.to_dict()
    with pytest.raises(ValueError):
        request_from_dict(
            {
                "request_id": "r",
                "client_id": "a",
                "grant": data,
                "base_revision": 0,
                "op": "teleport",
            }
        )
