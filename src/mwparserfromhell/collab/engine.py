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

"""The collaborative section-editing service.

The service owns the single authoritative :class:`.Wikicode` tree. Client
tabs never touch it directly: they receive detached snapshots plus a
:class:`.Grant`, and send back self-contained :mod:`.requests` that are
re-bound to the live document by section identity (not by title or index).

All edits are applied incrementally to the live node tree; only the small
wikicode fragment carried by a request is parsed, never the whole document.
A heading-title index (node ids, never positions) is maintained
incrementally so that opening a titled section does not require scanning the
whole document with expensive title normalization. Committed requests are
journaled, which makes replay after restart and idempotent retries possible.
"""

from __future__ import annotations

__all__ = ["CollabService", "CommitResult"]

import threading
import uuid
from dataclasses import dataclass

from ..nodes import Heading
from ..utils import parse_anything
from .errors import (
    AmbiguousAnchorError,
    AuthorizationError,
    BoundaryError,
    SectionMovedError,
    SectionNotFoundError,
    StaleRevisionError,
)
from .grant import Grant, SectionView
from .identity import (
    SectionAnchor,
    fingerprint_node,
    normalize_title,
    prefix_score,
    section_bounds,
)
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


@dataclass
class CommitResult:
    """The outcome of applying one request."""

    revision: int
    request_id: str
    span: tuple[int, int]
    anchor_id: str
    replayed: bool = False

    def to_dict(self) -> dict:
        """Serialize the result to a JSON-safe dict."""
        return {
            "revision": self.revision,
            "request_id": self.request_id,
            "span": list(self.span),
            "anchor_id": self.anchor_id,
            "replayed": self.replayed,
        }


class CollabService:
    """Owns a document and arbitrates section-scoped multi-client edits."""

    def __init__(
        self,
        text: str,
        journal_path: str | None = None,
    ):
        self._code = parse_anything(text)
        self._revision = 0
        self._lock = threading.RLock()
        # anchor id -> the exact heading node object currently backing it
        self._registry: dict[str, object] = {}
        self._grants: dict[str, Grant] = {}
        self._journal = RequestJournal(journal_path)
        self._responses: dict[str, tuple[dict, dict]] = {}
        # normalized title -> heading node, or list of nodes for duplicates.
        # Node objects (not ids or positions) are stored, so inserts, deletes
        # and moves never require re-indexing or position bookkeeping.
        self._heading_index: dict[str, Heading | list[Heading]] = {}
        self._build_heading_index()
        # Grant ids revoked through :meth:`revoke_grant`; durable across
        # restarts because revocations are journaled like edit requests.
        self._revoked_ids: set[str] = set()
        # True only while replaying the durable journal, where grants are
        # reconstructed from the log rather than re-issued.
        self._replaying = False

    @property
    def revision(self) -> int:
        """Current document revision, starting at zero."""
        return self._revision

    @property
    def code(self):
        """The authoritative parsed document (use for assertions/tests)."""
        return self._code

    @property
    def journal(self) -> RequestJournal:
        """The durable request journal."""
        return self._journal

    @property
    def heading_index_size(self) -> int:
        """Number of distinct titles in the heading index."""
        return len(self._heading_index)

    def document_text(self) -> str:
        """Render the full current document as wikicode."""
        return str(self._code)

    # ------------------------------------------------------------------
    # Incremental heading index and node-position helpers
    # ------------------------------------------------------------------

    def _build_heading_index(self) -> None:
        index = self._heading_index
        for node in self._code.nodes:
            if isinstance(node, Heading):
                self._index_put(
                    index, normalize_title(str(node.title).strip()), node
                )

    @staticmethod
    def _index_put(
        index: dict[str, Heading | list[Heading]],
        key: str,
        node: Heading,
    ) -> None:
        existing = index.get(key)
        if existing is None:
            index[key] = node
        elif isinstance(existing, list):
            existing.append(node)
        else:
            index[key] = [existing, node]

    @staticmethod
    def _index_discard(
        index: dict[str, Heading | list[Heading]],
        key: str,
        node: Heading,
    ) -> None:
        existing = index.get(key)
        if existing is None:
            return
        if isinstance(existing, list):
            existing.remove(node)
            if len(existing) == 1:
                index[key] = existing[0]
        elif existing is node:
            del index[key]

    def _register_headings(self, nodes) -> None:
        for node in nodes:
            if isinstance(node, Heading):
                self._index_put(
                    self._heading_index,
                    normalize_title(str(node.title).strip()),
                    node,
                )

    def _unregister_headings(self, nodes) -> None:
        for node in nodes:
            if isinstance(node, Heading):
                self._index_discard(
                    self._heading_index,
                    normalize_title(str(node.title).strip()),
                    node,
                )

    def _index_of_node(self, node) -> int:
        """Return the root index of a node using identity (``is``) lookup."""
        for index, candidate in enumerate(self._code.nodes):
            if candidate is node:
                return index
        raise ValueError("node is not present in the document")

    def _heading_matches(self, title: str) -> list[int]:
        """Return root indices of headings matching a normalized title.

        The common single-match path is a pure identity (``is``) scan; only
        duplicate titles pay for an id-keyed lookup set.
        """
        value = self._heading_index.get(normalize_title(title))
        if value is None:
            return []
        nodes = self._code.nodes
        if not isinstance(value, list):
            for index, node in enumerate(nodes):
                if node is value:
                    return [index]
            return []
        remaining = {id(node) for node in value}
        positions: dict[int, int] = {}
        for index, node in enumerate(nodes):
            node_id = id(node)
            if node_id in remaining:
                positions[node_id] = index
                remaining.discard(node_id)
                if not remaining:
                    break
        return sorted(positions[id(node)] for node in value if id(node) in positions)

    # ------------------------------------------------------------------
    # Section views and grants
    # ------------------------------------------------------------------

    def _snapshot(
        self, grant: Grant, start: int, stop: int
    ) -> SectionView:
        live_nodes = self._code.nodes[start:stop]
        section_text = "".join(str(node) for node in live_nodes)
        # Fingerprints are taken from the authoritative tree's actual nodes,
        # not from a re-parse of the rendered text: re-parsing can merge
        # adjacent Text nodes (or split markup differently), which would make
        # client markers unresolvable. The draft text itself is only a string,
        # so the client never shares a node list with the authoritative tree.
        fingerprints = [fingerprint_node(node) for node in live_nodes]
        return SectionView(
            grant=grant,
            revision=self._revision,
            section_text=section_text,
            node_fingerprints=fingerprints,
        )

    def open_section(
        self,
        client_id: str,
        title: str,
        *,
        level: int | None = None,
        occurrence: int | None = None,
    ) -> SectionView:
        """Open a titled section and return a detached, granted view.

        Raises :class:`.AmbiguousAnchorError` if several sections share the
        title and no *occurrence* (zero-based among the matches) is given.
        Once a grant has been issued, prefer :meth:`open_by_grant` over
        title-based lookups so the tab follows the section by identity.
        """
        with self._lock:
            matches = self._heading_matches(title)
            if level is not None:
                matches = [
                    index
                    for index in matches
                    if self._code.nodes[index].level == level
                ]
            if not matches:
                raise SectionNotFoundError(
                    title, "no heading with that title on the current document"
                )
            if occurrence is None:
                if len(matches) > 1:
                    raise AmbiguousAnchorError(title, len(matches))
                heading_index = matches[0]
            else:
                if occurrence < 0 or occurrence >= len(matches):
                    raise SectionNotFoundError(
                        title,
                        f"occurrence {occurrence} does not exist; "
                        f"{len(matches)} section(s) match",
                    )
                heading_index = matches[occurrence]
            return self._open_at(client_id, heading_index)

    def open_lead(self, client_id: str) -> SectionView:
        """Open the lead section (everything before the first heading)."""
        with self._lock:
            first_heading = len(self._code.nodes)
            for index, node in enumerate(self._code.nodes):
                if isinstance(node, Heading):
                    first_heading = index
                    break
            anchor = SectionAnchor.for_span(
                self._code,
                0,
                first_heading,
                self._revision,
                is_lead=True,
            )
            return self._issue_view(client_id, anchor, 0, first_heading)

    def open_by_grant(self, client_id: str, grant: Grant) -> SectionView:
        """Re-open a section through a previously issued grant/anchor.

        This is how a tab follows a section that moved: the grant's anchor is
        re-bound to the live document by identity, never by title. The
        returned view carries a refreshed anchor (current span and boundary)
        with the same stable ``anchor_id``.
        """
        with self._lock:
            start, stop = self._resolve(grant.anchor)
            anchor = self._refresh_anchor(grant.anchor, start, stop)
            return self._issue_view(client_id, anchor, start, stop)

    def _refresh_anchor(
        self, anchor: SectionAnchor, start: int, stop: int
    ) -> SectionAnchor:
        """Rebuild an anchor's current fields while keeping its identity."""
        if anchor.is_lead:
            refreshed = SectionAnchor.for_span(
                self._code, start, stop, self._revision, is_lead=True
            )
        else:
            refreshed = SectionAnchor.for_span(
                self._code, start, stop, self._revision
            )
        # Preserve the stable identity and any tombstone state.
        refreshed.anchor_id = anchor.anchor_id
        refreshed.tombstone = anchor.tombstone
        return refreshed

    def read_granted(self, grant: Grant) -> SectionView:
        """Read a section at its issued position, or report the move.

        Unlike :meth:`open_by_grant`, this raises :class:`.SectionMovedError`
        (with the old and current node indices) when the section has moved
        since the grant was issued; the grant itself stays valid and can be
        re-opened with :meth:`open_by_grant`.
        """
        with self._lock:
            start, stop = self._resolve(grant.anchor)
            issued_start = grant.anchor.span[0]
            if start != issued_start:
                raise SectionMovedError(
                    grant.anchor.anchor_id, issued_start, start
                )
            return self._issue_view(grant.client_id, grant.anchor, start, stop)

    def _open_at(self, client_id: str, heading_index: int) -> SectionView:
        start, stop = section_bounds(self._code.nodes, heading_index)
        anchor = SectionAnchor.for_span(
            self._code, start, stop, self._revision
        )
        return self._issue_view(client_id, anchor, start, stop)

    def _issue_view(
        self,
        client_id: str,
        anchor: SectionAnchor,
        start: int,
        stop: int,
    ) -> SectionView:
        if not anchor.is_lead:
            self._registry.setdefault(
                anchor.anchor_id, self._code.nodes[start]
            )
        grant = Grant(
            grant_id=uuid.uuid4().hex,
            client_id=client_id,
            anchor=anchor,
            issued_revision=self._revision,
        )
        self._grants[grant.grant_id] = grant
        return self._snapshot(grant, start, stop)

    def revoke_grant(self, grant_id: str) -> None:
        """Revoke a grant server-side; subsequent submissions are rejected.

        The revocation is journaled like an edit, so it remains in force
        after a restart.
        """
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                raise AuthorizationError(grant_id, "unknown grant")
            grant.revoked = True
            if grant_id in self._revoked_ids:
                return
            self._revoked_ids.add(grant_id)
            payload = {"op": "revoke", "grant_id": grant_id}
            self._journal.append(
                JournalEntry(
                    revision=self._revision,
                    request_id=f"revoke:{grant_id}",
                    request=payload,
                    response={"revoked": True},
                )
            )

    def _seed_registry(self, anchor: SectionAnchor) -> None:
        """Bind an anchor seen only in a journal to its live heading node."""
        if anchor.is_lead or anchor.anchor_id in self._registry:
            return
        candidates = self._heading_matches(anchor.title)
        if not candidates:
            raise SectionNotFoundError(
                anchor.anchor_id,
                "heading disappeared before the journal could be replayed",
            )
        matching = [
            index
            for index in candidates
            if fingerprint_node(self._code.nodes[index]) == anchor.heading_fp
        ]
        if not matching:
            raise SectionNotFoundError(
                anchor.anchor_id,
                "heading identity changed beyond the recorded anchor",
            )
        if len(matching) > 1:
            ranked = sorted(
                matching,
                key=lambda index: prefix_score(
                    self._code.nodes, index, anchor.prefix_fps
                ),
                reverse=True,
            )
            if prefix_score(
                self._code.nodes, ranked[0], anchor.prefix_fps
            ) == prefix_score(self._code.nodes, ranked[1], anchor.prefix_fps):
                raise SectionNotFoundError(
                    anchor.anchor_id, "anchor is ambiguous during replay"
                )
            heading_index = ranked[0]
        else:
            heading_index = matching[0]
        self._registry[anchor.anchor_id] = self._code.nodes[heading_index]

    def _resolve(self, anchor: SectionAnchor) -> tuple[int, int]:
        if anchor.is_lead:
            first_heading = len(self._code.nodes)
            for index, node in enumerate(self._code.nodes):
                if isinstance(node, Heading):
                    first_heading = index
                    break
            return 0, first_heading

        tracked = self._registry.get(anchor.anchor_id)
        if tracked is None:
            if anchor.anchor_id in self._registry:
                raise SectionNotFoundError(
                    anchor.anchor_id,
                    "section heading was replaced and its identity retired",
                )
            self._seed_registry(anchor)
            tracked = self._registry[anchor.anchor_id]
        try:
            heading_index = self._index_of_node(tracked)
        except ValueError as exc:
            raise SectionNotFoundError(
                anchor.anchor_id, "tracked heading node vanished"
            ) from exc
        return section_bounds(self._code.nodes, heading_index)

    def _authorize(self, request: EditRequest) -> Grant:
        server_grant = self._grants.get(request.grant.grant_id)
        if server_grant is None:
            raise AuthorizationError(
                request.grant.anchor.anchor_id, "grant was never issued"
            )
        if server_grant.revoked:
            raise AuthorizationError(
                request.grant.anchor.anchor_id, "grant has been revoked"
            )
        if server_grant.client_id != request.client_id:
            raise AuthorizationError(
                request.grant.anchor.anchor_id,
                "grant belongs to another client",
            )
        if (
            server_grant.anchor.anchor_id
            != request.grant.anchor.anchor_id
        ):
            raise AuthorizationError(
                request.grant.anchor.anchor_id,
                "request anchor does not match the issued grant",
            )
        return server_grant

    def _find_within(
        self, node_fp: str, start: int, stop: int
    ) -> int | None:
        nodes = self._code.nodes
        for index in range(start, stop):
            if fingerprint_node(nodes[index]) == node_fp:
                return index
        return None

    def _require_node(
        self, anchor: SectionAnchor, node_fp: str, start: int, stop: int
    ) -> int:
        """Resolve a node fingerprint to an index inside the granted span.

        If the node exists elsewhere, report its exact position via
        :class:`.BoundaryError`; if it no longer exists at all, raise
        :class:`.SectionNotFoundError`.
        """
        index = self._find_within(node_fp, start, stop)
        if index is not None:
            return index
        for index, node in enumerate(self._code.nodes):
            if fingerprint_node(node) == node_fp:
                raise BoundaryError(
                    anchor.anchor_id,
                    (start, stop),
                    index,
                    "target node lives outside the granted section",
                )
        raise SectionNotFoundError(
            anchor.anchor_id,
            "target node no longer exists in the document; re-open the "
            "section and rebuild the request",
        )

    # ------------------------------------------------------------------
    # Submission and incremental application
    # ------------------------------------------------------------------

    def submit(self, request: EditRequest) -> CommitResult:
        """Validate and apply one edit request; journal the commit."""
        payload = request.to_dict()
        with self._lock:
            cached = self._responses.get(request.request_id)
            if cached is not None:
                stored_request, stored_response = cached
                if stored_request != payload:
                    raise AuthorizationError(
                        request.grant.anchor.anchor_id,
                        "request id was already used with a different payload",
                    )
                return CommitResult(
                    revision=stored_response["revision"],
                    request_id=request.request_id,
                    span=tuple(stored_response["span"]),
                    anchor_id=stored_response["anchor_id"],
                    replayed=True,
                )

            if request.base_revision != self._revision:
                raise StaleRevisionError(
                    request.base_revision, self._revision
                )
            grant = self._authorize(request)
            start, stop = self._resolve(grant.anchor)
            new_span = self._apply(request, grant, start, stop)

            self._revision += 1
            result = CommitResult(
                revision=self._revision,
                request_id=request.request_id,
                span=new_span,
                anchor_id=grant.anchor.anchor_id,
            )
            response = result.to_dict()
            self._responses[request.request_id] = (payload, response)
            self._journal.append(
                JournalEntry(
                    revision=self._revision,
                    request_id=request.request_id,
                    request=payload,
                    response=response,
                )
            )
            return result

    def _apply(
        self,
        request: EditRequest,
        grant: Grant,
        start: int,
        stop: int,
    ) -> tuple[int, int]:
        nodes = self._code.nodes
        anchor = grant.anchor

        if isinstance(request, AppendRequest):
            new_nodes = parse_anything(request.text).nodes
            for offset, node in enumerate(new_nodes):
                nodes.insert(stop + offset, node)
            self._register_headings(new_nodes)
            return start, stop + len(new_nodes)

        if isinstance(request, InsertRequest):
            index = self._require_node(
                anchor, request.marker_fp, start, stop
            )
            insert_at = index if request.before else index + 1
            new_nodes = parse_anything(request.text).nodes
            for offset, node in enumerate(new_nodes):
                nodes.insert(insert_at + offset, node)
            self._register_headings(new_nodes)
            return start, stop + len(new_nodes)

        if isinstance(request, ReplaceNodeRequest):
            index = self._require_node(anchor, request.node_fp, start, stop)
            old_node = nodes[index]
            new_nodes = parse_anything(request.text).nodes
            del nodes[index]
            for offset, node in enumerate(new_nodes):
                nodes.insert(index + offset, node)
            self._unregister_headings([old_node])
            self._register_headings(new_nodes)
            if index == start and not anchor.is_lead:
                if isinstance(new_nodes[0], Heading):
                    self._registry[anchor.anchor_id] = new_nodes[0]
                else:
                    # The heading identity no longer exists; tombstone it so
                    # later requests fail loudly instead of binding a neighbor.
                    self._registry[anchor.anchor_id] = None
            return start, stop - 1 + len(new_nodes)

        if isinstance(request, RemoveNodeRequest):
            index = self._require_node(anchor, request.node_fp, start, stop)
            if index == start and not anchor.is_lead:
                raise BoundaryError(
                    anchor.anchor_id,
                    (start, stop),
                    index,
                    "removing the section heading would destroy the "
                    "section identity; use a move instead",
                )
            old_node = nodes[index]
            del nodes[index]
            self._unregister_headings([old_node])
            return start, stop - 1

        if isinstance(request, SetHeadingLevelRequest):
            if anchor.is_lead:
                raise BoundaryError(
                    anchor.anchor_id,
                    (start, stop),
                    start,
                    "lead section has no heading to promote or demote",
                )
            heading = nodes[start]
            if not isinstance(heading, Heading):
                raise BoundaryError(
                    anchor.anchor_id,
                    (start, stop),
                    start,
                    "section start is no longer a heading",
                )
            new_heading = Heading(heading.title, request.level)
            del nodes[start]
            nodes.insert(start, new_heading)
            self._unregister_headings([heading])
            self._register_headings([new_heading])
            # Repoint the identity registry so tabs opened under older
            # revisions keep reading the same (now promoted) section.
            self._registry[anchor.anchor_id] = new_heading
            return start, stop

        if isinstance(request, MoveSectionRequest):
            return self._apply_move(request, grant, start, stop)

        raise ValueError(f"unsupported request type {type(request).__name__}")

    def _apply_move(
        self,
        request: MoveSectionRequest,
        grant: Grant,
        start: int,
        stop: int,
    ) -> tuple[int, int]:
        if request.target_grant is None:
            raise AuthorizationError(
                grant.anchor.anchor_id, "move requires a target grant"
            )
        target = self._grants.get(request.target_grant.grant_id)
        if target is None:
            if self._replaying:
                # The grant was issued in a previous process and only
                # survives inside the journaled request.
                target = request.target_grant
            else:
                raise AuthorizationError(
                    request.target_grant.anchor.anchor_id,
                    "target grant was never issued by this service",
                )
        if target.revoked:
            raise AuthorizationError(
                target.anchor.anchor_id, "target grant has been revoked"
            )
        target_start, target_stop = self._resolve(target.anchor)

        if request.before:
            destination = target_start
        else:
            destination = target_stop
        if start < destination <= stop:
            raise BoundaryError(
                grant.anchor.anchor_id,
                (start, stop),
                destination,
                "move destination lies inside the section being moved",
            )

        nodes = self._code.nodes
        moving = list(nodes[start:stop])
        length = len(moving)
        del nodes[start:stop]
        if destination > start:
            destination -= length
        for node in reversed(moving):
            nodes.insert(destination, node)
        # Heading node objects move with the slice and the heading index keys
        # on node ids, so no index update is needed; registry identities stay
        # valid even though root indices changed.
        return destination, destination + length

    @classmethod
    def from_journal(
        cls, base_text: str, journal_path: str
    ) -> CollabService:
        """Rebuild a service from base text plus a durable journal.

        Each journaled request is re-applied in order without rewriting the
        journal, and the idempotency table is restored so that retried
        requests after restart are verified against the same payload and
        return the originally recorded response.
        """
        entries = RequestJournal.read_all(journal_path)
        service = cls(base_text, journal_path)
        service._replaying = True
        try:
            for entry in entries:
                if entry.request.get("op") == "revoke":
                    grant_id = entry.request["grant_id"]
                    service._revoked_ids.add(grant_id)
                    grant = service._grants.get(grant_id)
                    if grant is not None:
                        grant.revoked = True
                    service._responses[entry.request_id] = (
                        entry.request,
                        entry.response,
                    )
                    continue
                request = request_from_dict(entry.request)
                grant = Grant(
                    grant_id=request.grant.grant_id,
                    client_id=request.grant.client_id,
                    anchor=request.grant.anchor,
                    issued_revision=request.grant.issued_revision,
                    revoked=request.grant.revoked
                    or request.grant.grant_id in service._revoked_ids,
                )
                service._grants.setdefault(grant.grant_id, grant)
                start, stop = service._resolve(grant.anchor)
                new_span = service._apply(request, grant, start, stop)
                service._revision = entry.revision
                service._responses[entry.request_id] = (
                    entry.request,
                    entry.response,
                )
                if not grant.anchor.is_lead:
                    heading = service._code.nodes[new_span[0]]
                    if isinstance(heading, Heading):
                        service._registry[grant.anchor.anchor_id] = heading
        finally:
            service._replaying = False
        return service

    def close(self) -> None:
        """Close the underlying journal file."""
        self._journal.close()
