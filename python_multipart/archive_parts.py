"""Archive sub-table extraction for a complete ``multipart/form-data`` message.

The archive room holds one complete original multipart form (the "original message")
and must cut smaller multipart tables from it for two real receiving endpoints.

Vocabulary used here, mapped from the archive story:

* **original part** (原部件) -- one part of the original message.  Its header block
  and body bytes are kept as exact slices of the original message; only the
  boundary frame lines may be rewritten when a sub-table is issued.
* **sub-table** (小表) -- a new, still legal ``multipart/form-data`` body built from
  a subset of the original parts, in their original order.  Whole original parts may
  be dropped; retained bytes are never rewritten.
* **pairing manifest** (配件单/签条) -- cross-name bundles: when an original main part
  is selected, the same approved attachment set must be present, and both receivers
  must read that identical set.
* **joint issuance** (同批签发) -- one sub-table served to both receivers at once.

Two selection policies are modelled (see :mod:`python_multipart.receivers`):

* the legacy receiver takes the first or last callback of the same kind for a name;
* the indexed receiver takes the nth actual occurrence for a name.

A part carrying ``filename=""`` still goes through ``on_file`` at the parser level
(an empty filename is still a filename parameter), but it is not an *actual file*
candidate for legacy file selection -- only parts with a non-empty filename are.
It still counts as a same-name occurrence for the indexed receiver, so retaining one
ahead of the wanted first occurrence changes what the indexed receiver reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import TYPE_CHECKING, Literal

from .exceptions import MultipartParseError
from .multipart import parse_options_header

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

PartKind = Literal["field", "file"]
ReceiverId = Literal["legacy", "indexed"]

RECEIVER_LEGACY: ReceiverId = "legacy"
RECEIVER_INDEXED: ReceiverId = "indexed"
ALL_RECEIVERS: frozenset[ReceiverId] = frozenset((RECEIVER_LEGACY, RECEIVER_INDEXED))


@dataclass(frozen=True)
class Part:
    """One original part, located inside the original message.

    ``header_block`` and ``body`` are exact byte slices of the original message,
    so retaining a part means retaining its original headers and body verbatim.

    Attributes:
        occurrence: 1-based position of this part among all parts of the original
            message, regardless of name.
        name: the ``name`` parameter of the Content-Disposition header.
        kind: ``"file"`` when a ``filename`` parameter is present (even if it is
            the empty string), otherwise ``"field"``.
        filename: the filename parameter value, or ``None`` when the parameter is
            absent.  An empty filename is ``b""``, never ``None``.
        header_block: raw header lines of the part, joined by CRLF, excluding the
            blank line that ends the header section.
        body: raw part body bytes, exactly what the parser delivers as part data.
        frame_start: index of the opening ``--boundary`` line in the original message.
        frame_end: index just past the trailing CRLF before the next boundary.
    """

    occurrence: int
    name: bytes
    kind: PartKind
    filename: bytes | None
    header_block: bytes
    body: bytes
    frame_start: int
    frame_end: int

    @property
    def is_actual_file(self) -> bool:
        """Whether the part is an actual file candidate (non-empty filename)."""
        return self.kind == "file" and self.filename is not None and self.filename != b""


@dataclass(frozen=True)
class Pairing:
    """One cross-name bundle from the pairing manifest.

    A bundle is all-or-none inside an issued table: either every member is retained
    or none of them is.  ``receivers`` states which receivers may be served when
    this bundle is used; a joint issuance requires every participating receiver to
    be listed.
    """

    main: int
    attachments: frozenset[int]
    receivers: frozenset[ReceiverId]

    @property
    def members(self) -> frozenset[int]:
        return frozenset((self.main, *self.attachments))


@dataclass(frozen=True)
class _BaseRequest:
    name: bytes
    allowed: frozenset[int]


@dataclass(frozen=True)
class LegacyRequest(_BaseRequest):
    """What the legacy receiver must read for one name from the issued table.

    The legacy receiver only sees actual files for ``kind="file"`` (an empty
    filename part still fires ``on_file`` but is not a selectable file candidate).
    The picked occurrence must be one of ``allowed`` original occurrences.
    """

    kind: PartKind = "field"
    position: Literal["first", "last"] = "first"


@dataclass(frozen=True)
class IndexedRequest(_BaseRequest):
    """What the indexed receiver must read: the nth same-name occurrence.

    Every part carrying the name counts, including empty-filename files.
    """

    ordinal: int = 1


@dataclass(frozen=True)
class IssuePlan:
    """A chosen minimal sub-table and what each receiver reads from it."""

    kept: tuple[Part, ...]
    legacy_deliveries: dict[bytes, Part]
    indexed_deliveries: dict[bytes, Part]
    receivers: frozenset[ReceiverId]


class JointIssuanceError(ValueError):
    """Raised when no single table can be jointly issued to all receivers."""


class UnknownPickError(ValueError):
    """Raised when a request or manifest references an unknown occurrence/name."""


def _classify(header_block: bytes) -> tuple[bytes, bytes | None, PartKind]:
    disposition: bytes | None = None
    for line in header_block.split(b"\r\n"):
        if line[:20].lower() == b"content-disposition:":
            disposition = line.split(b":", 1)[1].strip()
            break
    if disposition is None:
        raise MultipartParseError("Part without Content-Disposition header")
    _, options = parse_options_header(disposition)
    name = options.get(b"name")
    if name is None:
        raise MultipartParseError("Content-Disposition without a name parameter")
    if b"filename" in options:
        return name, options[b"filename"], "file"
    return name, None, "field"


def split_parts(message: bytes, boundary: bytes) -> list[Part]:
    """Split one complete multipart message into located original parts.

    The framing scan is deliberately hand-rolled on the exact boundary delimiter so
    that header and body slices stay byte-identical to ``message``.
    """
    delim = b"--" + boundary
    crlf_delim = b"\r\n" + delim

    first = message.find(delim)
    if first == -1:
        raise MultipartParseError("Opening boundary not found")
    if first != 0 and message[max(0, first - 2) : first] != b"\r\n":
        raise MultipartParseError("Unexpected bytes before opening boundary")

    parts: list[Part] = []
    pos = first
    occurrence = 0
    while True:
        if message.startswith(delim + b"--", pos):
            break
        if not message.startswith(delim + b"\r\n", pos):
            raise MultipartParseError("Malformed boundary line at %d" % pos)

        header_start = pos + len(delim) + 2
        separator = message.find(b"\r\n\r\n", header_start)
        if separator == -1:
            raise MultipartParseError("Header/body separator not found for part at %d" % pos)
        header_block = message[header_start:separator]

        body_start = separator + 4
        next_delim = message.find(crlf_delim, body_start)
        if next_delim == -1:
            raise MultipartParseError("Closing boundary not found for part at %d" % pos)
        body = message[body_start:next_delim]

        occurrence += 1
        name, filename, kind = _classify(header_block)
        parts.append(
            Part(
                occurrence=occurrence,
                name=name,
                kind=kind,
                filename=filename,
                header_block=header_block,
                body=body,
                frame_start=pos,
                # The trailing CRLF in front of the next boundary is frame, not body.
                frame_end=next_delim + 2,
            )
        )
        pos = next_delim + 2

    if not parts:
        raise MultipartParseError("Message contained no parts")
    return parts


def build_message(parts: Sequence[Part], boundary: bytes) -> bytes:
    """Rebuild a legal multipart body from retained parts.

    Retained header and body bytes are copied untouched in original order; only the
    boundary frame lines are (re)written.
    """
    delim = b"--" + boundary
    chunks: list[bytes] = []
    for part in parts:
        chunks.append(delim + b"\r\n" + part.header_block + b"\r\n\r\n" + part.body + b"\r\n")
    chunks.append(delim + b"--\r\n")
    return b"".join(chunks)


def legacy_pick(table: Sequence[Part], name: bytes, kind: PartKind, position: str) -> Part | None:
    """Resolve a first/last same-kind callback pick the way the legacy receiver does."""
    if kind == "file":
        candidates = [part for part in table if part.name == name and part.is_actual_file]
    else:
        candidates = [part for part in table if part.name == name and part.kind == "field"]
    if not candidates:
        return None
    return candidates[0] if position == "first" else candidates[-1]


def indexed_pick(table: Sequence[Part], name: bytes, ordinal: int) -> Part | None:
    """Resolve a same-name ordinal pick the way the indexed receiver does."""
    candidates = [part for part in table if part.name == name]
    if ordinal < 1 or ordinal > len(candidates):
        return None
    return candidates[ordinal - 1]


def _validate_manifest(parts: Sequence[Part], manifest: Iterable[Pairing]) -> None:
    known = {part.occurrence for part in parts}
    for entry in manifest:
        unknown = entry.members - known
        if unknown:
            raise UnknownPickError("Manifest references unknown occurrence(s): %s" % sorted(unknown))


def _validate_requests(
    parts: Sequence[Part], legacy_requests: Sequence[LegacyRequest], indexed_requests: Sequence[IndexedRequest]
) -> None:
    by_occurrence = {part.occurrence: part for part in parts}
    known = set(by_occurrence)
    all_requests: list[_BaseRequest] = [*legacy_requests, *indexed_requests]
    for request in all_requests:
        unknown = request.allowed - known
        if unknown:
            raise UnknownPickError("Request for %r allows unknown occurrence(s): %s" % (request.name, sorted(unknown)))
        allowed_parts = [by_occurrence[number] for number in request.allowed]
        if any(part.name != request.name for part in allowed_parts):
            raise UnknownPickError("Request for %r allows an occurrence with a different name" % request.name)
    for request in legacy_requests:
        if request.position not in ("first", "last"):
            raise ValueError("LegacyRequest position must be 'first' or 'last', not %r" % request.position)
        if any(by_occurrence[number].kind != request.kind for number in request.allowed):
            raise UnknownPickError("Request for %r allows an occurrence of the wrong kind" % request.name)
    for request in indexed_requests:
        if request.ordinal < 1:
            raise ValueError("IndexedRequest ordinal must be positive, not %d" % request.ordinal)


def _bundle_is_satisfied(kept_occurrences: frozenset[int], entry: Pairing, receivers: frozenset[ReceiverId]) -> bool:
    touched = entry.members & kept_occurrences
    if not touched:
        return True
    if entry.members != entry.members & kept_occurrences:
        return False
    return receivers <= entry.receivers


def _requests_hold(
    table: Sequence[Part], legacy_requests: Sequence[LegacyRequest], indexed_requests: Sequence[IndexedRequest]
) -> bool:
    for legacy_request in legacy_requests:
        picked = legacy_pick(table, legacy_request.name, legacy_request.kind, legacy_request.position)
        if picked is None or picked.occurrence not in legacy_request.allowed:
            return False
    for indexed_request in indexed_requests:
        picked = indexed_pick(table, indexed_request.name, indexed_request.ordinal)
        if picked is None or picked.occurrence not in indexed_request.allowed:
            return False
    return True


def _plan_for(
    parts: Sequence[Part],
    receivers: frozenset[ReceiverId],
    legacy_requests: Sequence[LegacyRequest],
    indexed_requests: Sequence[IndexedRequest],
    must_keep: frozenset[int],
    manifest: Sequence[Pairing],
) -> IssuePlan:
    _validate_manifest(parts, manifest)
    _validate_requests(parts, legacy_requests, indexed_requests)
    known = {part.occurrence for part in parts}
    if not must_keep <= known:
        raise UnknownPickError("must_keep references unknown occurrence(s): %s" % sorted(must_keep - known))

    active_legacy = legacy_requests if RECEIVER_LEGACY in receivers else ()
    active_indexed = indexed_requests if RECEIVER_INDEXED in receivers else ()

    # Fewest retained original parts wins; on equal size, prefer the candidate built
    # from the lowest original occurrence numbers.
    for size in range(1, len(parts) + 1):
        for subset in combinations(parts, size):
            occurrences = frozenset(part.occurrence for part in subset)
            if not must_keep <= occurrences:
                continue
            if any(not _bundle_is_satisfied(occurrences, entry, receivers) for entry in manifest):
                continue
            if not _requests_hold(subset, active_legacy, active_indexed):
                continue

            legacy_deliveries = {
                request.name: picked
                for request in active_legacy
                if (picked := legacy_pick(subset, request.name, request.kind, request.position)) is not None
            }
            indexed_deliveries = {
                request.name: picked
                for request in active_indexed
                if (picked := indexed_pick(subset, request.name, request.ordinal)) is not None
            }
            return IssuePlan(
                kept=tuple(subset),
                legacy_deliveries=legacy_deliveries,
                indexed_deliveries=indexed_deliveries,
                receivers=receivers,
            )

    all_requests: list[_BaseRequest] = [*legacy_requests, *indexed_requests]
    requested = sorted(
        part.occurrence
        for part in parts
        if part.occurrence in must_keep or any(part.occurrence in request.allowed for request in all_requests)
    )
    if receivers == ALL_RECEIVERS:
        raise JointIssuanceError(
            "No jointly issuable table satisfies the requests and manifest (wanted occurrences: %s)" % requested
        )
    raise UnknownPickError("No issuable table satisfies the requests and manifest (wanted occurrences: %s)" % requested)


def plan_joint_issue(
    parts: Sequence[Part],
    legacy_requests: Sequence[LegacyRequest],
    indexed_requests: Sequence[IndexedRequest],
    must_keep: frozenset[int],
    manifest: Sequence[Pairing],
) -> IssuePlan:
    """Find the minimal table that can be signed and issued to both receivers at once."""
    return _plan_for(parts, ALL_RECEIVERS, legacy_requests, indexed_requests, must_keep, manifest)


def plan_for_receiver(
    receiver: ReceiverId,
    parts: Sequence[Part],
    legacy_requests: Sequence[LegacyRequest],
    indexed_requests: Sequence[IndexedRequest],
    must_keep: frozenset[int],
    manifest: Sequence[Pairing],
) -> IssuePlan:
    """Find a minimal table for one receiver alone, using only its approved bundles."""
    if receiver not in ALL_RECEIVERS:
        raise ValueError("receiver must be RECEIVER_LEGACY or RECEIVER_INDEXED, not %r" % receiver)
    receivers = frozenset((receiver,))
    return _plan_for(
        parts,
        receivers,
        legacy_requests if receiver == RECEIVER_LEGACY else (),
        indexed_requests if receiver == RECEIVER_INDEXED else (),
        must_keep,
        manifest,
    )
