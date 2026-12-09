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

"""Exceptions raised by the collaborative section-editing service."""

from __future__ import annotations

__all__ = [
    "CollabError",
    "StaleRevisionError",
    "SectionNotFoundError",
    "SectionMovedError",
    "BoundaryError",
    "AuthorizationError",
    "AmbiguousAnchorError",
]


class CollabError(Exception):
    """Base class for all collaborative-editing errors."""


class StaleRevisionError(CollabError):
    """A request was built against a revision older than the current one.

    The client must re-open the affected section from a fresh revision
    before retrying. This never mutates the document.
    """

    def __init__(self, expected: int, actual: int):
        super().__init__(
            f"request targets revision {expected}, but the document is at "
            f"revision {actual}; re-open the section before retrying"
        )
        self.expected_revision = expected
        self.actual_revision = actual


class SectionNotFoundError(CollabError):
    """A section anchor cannot be resolved on the current document.

    This covers headings that were deleted (or renamed beyond the recorded
    identity) after the grant was issued.
    """

    def __init__(self, anchor: str, detail: str = ""):
        msg = f"section anchor {anchor!r} cannot be resolved"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)
        self.anchor = anchor


class SectionMovedError(SectionNotFoundError):
    """A section still exists by identity but moved to another place.

    The old grant remains valid: the moved section can be re-opened by
    anchor and read back at its new location. This error is raised when an
    operation assumes the section still occupies its old boundary.
    """

    def __init__(self, anchor: str, old_index: int, new_index: int):
        super().__init__(
            anchor,
            f"section moved from node index {old_index} to {new_index}; "
            "re-open it by anchor to obtain its current boundary",
        )
        self.old_index = old_index
        self.new_index = new_index


class BoundaryError(CollabError):
    """An operation writes outside of the section boundary in its grant.

    The error records both the granted span and the exact index where the
    write landed, so a client can see precisely where the misalignment is.
    Nothing is written when this is raised.
    """

    def __init__(
        self,
        anchor: str,
        granted_span: tuple[int, int],
        offending_index: int,
        detail: str = "",
    ):
        start, stop = granted_span
        msg = (
            f"write for section {anchor!r} escapes its granted boundary "
            f"nodes [{start}:{stop}]; offending node index {offending_index}"
        )
        if detail:
            msg += f" ({detail})"
        super().__init__(msg)
        self.anchor = anchor
        self.granted_start = start
        self.granted_stop = stop
        self.offending_index = offending_index


class AuthorizationError(CollabError):
    """A grant does not cover the requested section or operation.

    Grants bind a section *identity* (node fingerprint chain), not a title.
    If the titled section changed identity (e.g. a same-titled neighbor took
    its place), the stale grant is rejected rather than silently applied to
    the look-alike neighbor.
    """

    def __init__(self, anchor: str, detail: str = ""):
        msg = f"grant for {anchor!r} is not valid on the current document"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)
        self.anchor = anchor


class AmbiguousAnchorError(CollabError):
    """A title-only lookup matches several sections and needs an anchor."""

    def __init__(self, title: str, count: int):
        super().__init__(
            f"title {title!r} matches {count} sections; open the section by "
            "anchor (grant) instead of by title"
        )
        self.title = title
        self.matches = count
