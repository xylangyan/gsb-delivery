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

"""Collaborative, section-scoped editing service built on mwparserfromhell.

This package layers a multi-client editing service on top of the parser:

* :class:`.CollabService` owns one authoritative :class:`.Wikicode` tree and
  hands out detached section views bound to identity-based :class:`.Grant`
  objects.
* Client edits arrive as self-contained :mod:`.requests` that are re-bound to
  the live document by section anchor, so titles and indices are never trusted
  on submission.
* Writes outside a granted boundary raise :class:`.BoundaryError` naming the
  exact offending node index; stale grants can never land on a same-titled
  neighbor section.
* Committed requests are journaled, giving idempotent retries and full replay
  after a restart.
"""

from __future__ import annotations

from .errors import (
    AmbiguousAnchorError,
    AuthorizationError,
    BoundaryError,
    CollabError,
    SectionMovedError,
    SectionNotFoundError,
    StaleRevisionError,
)
from .grant import Grant, SectionView
from .identity import SectionAnchor, fingerprint_node, fingerprint_nodes
from .journal import JournalEntry, RequestJournal
from .requests import (
    AppendRequest,
    EditRequest,
    InsertRequest,
    MoveSectionRequest,
    RemoveNodeRequest,
    ReplaceNodeRequest,
    SetHeadingLevelRequest,
    request_from_dict,
)
from .engine import CollabService, CommitResult

__all__ = [
    "AmbiguousAnchorError",
    "AppendRequest",
    "AuthorizationError",
    "BoundaryError",
    "CollabError",
    "CollabService",
    "CommitResult",
    "EditRequest",
    "Grant",
    "InsertRequest",
    "JournalEntry",
    "MoveSectionRequest",
    "RemoveNodeRequest",
    "ReplaceNodeRequest",
    "RequestJournal",
    "SectionAnchor",
    "SectionMovedError",
    "SectionNotFoundError",
    "SectionView",
    "SetHeadingLevelRequest",
    "StaleRevisionError",
    "fingerprint_node",
    "fingerprint_nodes",
    "request_from_dict",
]
