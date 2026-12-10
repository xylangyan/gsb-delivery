"""
Segmented, two-receiver delivery for RFC 8785 canonical bytes.

This module adds a step-driven push mode on top of :mod:`rfc8785._impl`.
A caller supplies one ordinary JSON data tree when a document is opened; the
tree is traversed exactly once and its canonical byte stream is fanned out to
one or more receiver sinks. Each receiver is billed by the number of bytes it
actually accepts (a sink's ``write`` may short-write or return ``0`` while the
device is busy), and a configurable *lead* keeps the fastest path from
running more than the handoff-agreed number of bytes ahead of the slowest
accepted prefix.

The canonicalization rules are unchanged: number formatting, ``null`` and
booleans, string escaping and UTF-16BE key ordering are all reused from
:mod:`rfc8785._impl`. The emitter is streaming and keeps its extra pending
memory bounded by ``max_pending_bytes`` (plus one bounded string block), so a
single very large string does not materialize the whole document.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from io import BytesIO
from typing import Any, Protocol

from ._impl import (
    _ESCAPE,
    _ESCAPE_DCT,
    _INT_MAX,
    _INT_MIN,
    CanonicalizationError,
    IntegerDomainError,
    _serialize_float,
)

#: Default maximum size (in bytes) of the shared pending spool per push round.
DEFAULT_CHUNK_SIZE = 64 * 1024

#: Default handoff lead: the fastest path may run at most this many bytes
#: ahead of the slowest accepted prefix. The default is one streaming segment,
#: so healthy receivers complete a small document in a single round; tight
#: handoff agreements (for example ``lead=3``) are passed explicitly.
DEFAULT_LEAD = DEFAULT_CHUNK_SIZE

#: Default digest used for a successfully delivered document's final receipt.
DEFAULT_DIGEST_ALGORITHM = "sha256"

#: Number of source characters processed per streaming string-escape block.
_STRING_BLOCK_CHARS = 1024


class DeliveryError(Exception):
    """Base class for errors specific to segmented delivery coordination."""


class ReceiverExited(DeliveryError):
    """
    Raised by a receiver's ``write`` to signal that the path has permanently
    left the delivery. The bytes already accepted on that path are retained
    in its receipt while the other paths continue.
    """


class DeliveryStalled(DeliveryError):
    """
    Raised by :meth:`DeliverySession.run` when ``max_pumps`` is reached before
    every non-exited path has accepted the full document.
    """


class PathStatus(str, Enum):
    """Lifecycle status of one receiver path."""

    ACTIVE = "active"
    COMPLETED = "completed"
    EXITED = "exited"
    FAILED = "failed"


class DeliveryStatus(str, Enum):
    """Overall status of one document delivery."""

    RUNNING = "running"
    COMPLETED = "completed"
    EXITED = "exited"
    FAILED = "failed"


class ByteReceiver(Protocol):
    """A byte sink that reports how many offered bytes it actually consumed."""

    def write(self, data: bytes) -> int:
        """
        Offer ``data`` to the receiver and return the number of bytes accepted.

        A short write (including ``0`` for a busy device) is a normal partial
        acceptance; the unaccepted tail is offered again from the same prefix
        end on a later push round.
        """


#: Shorter name for the receiver sink protocol.
Receiver = ByteReceiver


@dataclass(frozen=True)
class ByteRange:
    """A half-open range ``[start, end)`` of canonical byte offsets."""

    start: int
    end: int

    @property
    def length(self) -> int:
        """Number of bytes contained in the range."""
        return self.end - self.start

    def as_tuple(self) -> tuple[int, int]:
        """Return the range as a ``(start, end)`` tuple."""
        return (self.start, self.end)

    def __iter__(self) -> Iterator[int]:
        yield self.start
        yield self.end


@dataclass(frozen=True)
class PathReceipt:
    """The acceptance receipt for one receiver path."""

    name: str
    accepted: int
    total: int | None
    status: PathStatus
    digest: str | None = None
    digest_algorithm: str = DEFAULT_DIGEST_ALGORITHM
    error: CanonicalizationError | None = None
    exit_reason: str | None = None
    last_write_accepted: int = 0

    @property
    def received_range(self) -> ByteRange:
        """The half-open canonical range actually received: ``[0, accepted)``."""
        return ByteRange(0, self.accepted)

    @property
    def range(self) -> ByteRange:
        """Alias for :attr:`received_range`."""
        return self.received_range

    @property
    def received(self) -> int:
        """Alias for :attr:`accepted`, the count of truly accepted bytes."""
        return self.accepted

    @property
    def bytes_received(self) -> int:
        """Alias for :attr:`accepted`, the count of truly accepted bytes."""
        return self.accepted

    @property
    def complete(self) -> bool:
        """Whether this path accepted every canonical byte."""
        return self.status is PathStatus.COMPLETED

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly snapshot of this path receipt."""
        return {
            "name": self.name,
            "status": self.status.value,
            "accepted": self.accepted,
            "received_range": [0, self.accepted],
            "range": {"start": 0, "end": self.accepted, "length": self.accepted},
            "total": self.total,
            "complete": self.complete,
            "digest": self.digest,
            "digest_algorithm": self.digest_algorithm,
            "last_write_accepted": self.last_write_accepted,
            "exit_reason": self.exit_reason,
            "error": _error_to_dict(self.error),
        }


@dataclass(frozen=True)
class DeliveryReport:
    """A snapshot of one document's fan-out delivery."""

    status: DeliveryStatus
    produced: int
    total: int | None
    lead: int
    gap: int
    digest: str | None
    digest_algorithm: str
    error: CanonicalizationError | None
    receipts: dict[str, PathReceipt]
    document_id: str | None = None

    @property
    def completed(self) -> bool:
        """Whether the delivery reached a terminal success state."""
        return self.status is DeliveryStatus.COMPLETED

    @property
    def paths(self) -> list[PathReceipt]:
        """Return all path receipts in registration order."""
        return list(self.receipts.values())

    def receipt(self, name: str) -> PathReceipt:
        """Return the receipt for the named receiver path."""
        try:
            return self.receipts[name]
        except KeyError as exc:
            raise KeyError(f"no receiver path named {name!r}") from exc

    def __getitem__(self, key: str | int) -> PathReceipt:
        if isinstance(key, int):
            return self.paths[key]
        return self.receipt(key)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly snapshot of the whole delivery report."""
        return {
            "status": self.status.value,
            "document_id": self.document_id,
            "produced": self.produced,
            "total": self.total,
            "lead": self.lead,
            "gap": self.gap,
            "digest": self.digest,
            "digest_algorithm": self.digest_algorithm,
            "error": _error_to_dict(self.error),
            "receipts": {name: receipt.to_dict() for name, receipt in self.receipts.items()},
        }


def _error_to_dict(error: CanonicalizationError | None) -> dict[str, str] | None:
    if error is None:
        return None
    return {"type": type(error).__name__, "message": str(error)}


def _escape_replace(match: re.Match[str]) -> str:
    return _ESCAPE_DCT[match.group(0)]


def _iter_string_fragments(value: str) -> Iterator[bytes]:
    """
    Yield the exact UTF-8/escaped bytes of a JSON string, in bounded blocks.

    The output is byte-identical to :func:`rfc8785._impl._serialize_str` but
    never builds the whole escaped string or its encoded form at once.
    """
    yield b'"'
    for start in range(0, len(value), _STRING_BLOCK_CHARS):
        block = value[start : start + _STRING_BLOCK_CHARS]
        try:
            escaped = _ESCAPE.sub(_escape_replace, block)
            yield escaped.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise CanonicalizationError("input contains non-UTF-8 codepoints") from exc
    yield b'"'


def _iter_float_fragments(value: float) -> Iterator[bytes]:
    """Yield the canonical bytes of a float via the original formatter."""
    sink = BytesIO()
    _serialize_float(value, sink)
    yield sink.getvalue()


def _iter_canonical_fragments(obj: Any) -> Iterator[bytes]:
    """
    Traverse ``obj`` once and yield its RFC 8785 encoding as byte fragments.

    This is the streaming counterpart of :func:`rfc8785._impl.dump`; the
    branching order and every emission rule are kept identical.
    """
    if obj is None:
        yield b"null"
    elif isinstance(obj, bool):
        yield b"true" if obj else b"false"
    elif isinstance(obj, int):
        normalized = int(obj)
        if normalized < _INT_MIN or normalized > _INT_MAX:
            raise IntegerDomainError(normalized)
        yield str(normalized).encode("utf-8")
    elif isinstance(obj, str):
        yield from _iter_string_fragments(obj)
    elif isinstance(obj, float):
        yield from _iter_float_fragments(obj)
    elif isinstance(obj, (list, tuple)):
        items = list(obj)
        if not items:
            yield b"[]"
            return
        yield b"["
        for index, element in enumerate(items):
            if index > 0:
                yield b","
            yield from _iter_canonical_fragments(element)
        yield b"]"
    elif isinstance(obj, dict):
        mapping_items = dict(obj)
        if not mapping_items:
            yield b"{}"
            return

        # RFC 8785 3.2.3: keys are ordered by their UTF-16BE encoding.
        try:
            sorted_items = sorted(mapping_items.items(), key=lambda kv: kv[0].encode("utf-16be"))
        except AttributeError as exc:
            raise CanonicalizationError("object keys must be strings") from exc

        yield b"{"
        for index, (key, value) in enumerate(sorted_items):
            if index > 0:
                yield b","
            yield from _iter_string_fragments(key)
            yield b":"
            yield from _iter_canonical_fragments(value)
        yield b"}"
    else:
        raise CanonicalizationError(f"unsupported type: {type(obj)}")


def canonical_chunks(obj: Any, chunk_size: int = DEFAULT_CHUNK_SIZE) -> Iterator[bytes]:
    """
    Yield the RFC 8785 canonical encoding of ``obj`` as bounded byte chunks.

    The tree is traversed exactly once. Every yielded chunk except possibly
    the last is exactly ``chunk_size`` bytes; callers that need the two-device
    lead coordination should use :class:`DeliverySession` instead. Serialization
    failures are raised when the offending fragment is reached, matching
    :func:`rfc8785.dumps`.
    """
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")

    pending = bytearray()
    for fragment in _iter_canonical_fragments(obj):
        pending.extend(fragment)
        while len(pending) >= chunk_size:
            yield bytes(pending[:chunk_size])
            del pending[:chunk_size]
    if pending:
        yield bytes(pending)


def _is_receiver(value: Any) -> bool:
    return callable(getattr(value, "write", None))


def _normalize_receivers(specs: list[Any]) -> dict[str, ByteReceiver]:
    """
    Normalize the many accepted receiver specification forms into an ordered
    mapping of path name to receiver sink.
    """
    explicit: list[tuple[str, ByteReceiver]] = []
    unnamed: list[ByteReceiver] = []

    for spec in specs:
        if spec is None:
            continue
        if isinstance(spec, Mapping):
            for name, sink in spec.items():
                if not isinstance(name, str):
                    raise CanonicalizationError("receiver path names must be strings")
                if not _is_receiver(sink):
                    raise CanonicalizationError(f"receiver path {name!r} has no write() method")
                explicit.append((name, sink))
        elif isinstance(spec, (list, tuple)):
            for item in spec:
                if (
                    isinstance(item, tuple)
                    and len(item) == 2
                    and isinstance(item[0], str)
                    and _is_receiver(item[1])
                ):
                    explicit.append((item[0], item[1]))
                elif _is_receiver(item):
                    unnamed.append(item)
                else:
                    raise CanonicalizationError(
                        "receiver sequences must contain sinks or (name, sink) pairs"
                    )
        elif _is_receiver(spec):
            unnamed.append(spec)
        else:
            raise CanonicalizationError(
                f"unsupported receiver specification: {type(spec).__name__}"
            )

    paths: dict[str, ByteReceiver] = {}
    for name, sink in explicit:
        if name in paths:
            raise CanonicalizationError(f"duplicate receiver path name: {name!r}")
        paths[name] = sink

    role_names = ("front", "back")
    for index, sink in enumerate(unnamed):
        candidate = role_names[index] if index < len(role_names) else f"receiver-{index}"
        if candidate in paths:
            candidate = f"receiver-{len(paths)}"
            while candidate in paths:
                candidate = f"receiver-{len(paths)}-{index}"
        paths[candidate] = sink

    if not paths:
        raise ValueError("at least one receiver is required")
    return paths


def _resolve_options(
    *,
    lead: int,
    lead_bytes: int | None,
    max_lead: int | None,
    chunk_size: int,
    block_size: int | None,
    segment_size: int | None,
    max_pending_bytes: int | None,
    buffer_size: int | None,
    max_buffer: int | None,
    pending_limit: int | None,
    digest_algorithm: str,
    digest: str | None,
    document_id: str | None,
    doc_id: str | None,
) -> tuple[int, int, int | None, str, str | None]:
    """Resolve the primary option names plus common descriptive aliases."""
    if lead_bytes is not None:
        lead = lead_bytes
    elif max_lead is not None:
        lead = max_lead

    if block_size is not None:
        chunk_size = block_size
    elif segment_size is not None:
        chunk_size = segment_size

    if max_pending_bytes is None:
        if buffer_size is not None:
            max_pending_bytes = buffer_size
        elif max_buffer is not None:
            max_pending_bytes = max_buffer
        elif pending_limit is not None:
            max_pending_bytes = pending_limit

    if digest is not None:
        digest_algorithm = digest
    if doc_id is not None:
        document_id = doc_id

    return lead, chunk_size, max_pending_bytes, digest_algorithm, document_id


@dataclass
class _PathState:
    """Mutable per-path coordinator state."""

    name: str
    sink: ByteReceiver
    accepted: int = 0
    status: PathStatus = PathStatus.ACTIVE
    last_write_accepted: int = 0
    error: CanonicalizationError | None = None
    exit_reason: str | None = None


class DeliverySession:
    """
    A stateful segmented push of one canonical document to multiple receivers.

    Construct a session once per document with the stable JSON tree and the
    receiver sinks, then call :meth:`pump` repeatedly (or :meth:`run` to drive
    to a terminal state). Each pump produces at most one bounded spool fill
    and offers the next window to every active path. Progress is never lost
    when a write is short or returns ``0``: the path's accepted cursor only
    advances by the count its sink returned.

    The lead invariant is enforced proactively: before offering bytes to a
    path, the offer end is capped at the smallest accepted cursor among all
    paths plus ``lead``, so no path can accept more than the agreed lead ahead
    of the slowest path.
    """

    def __init__(
        self,
        obj: Any,
        receivers: Any = None,
        *,
        lead: int = DEFAULT_LEAD,
        lead_bytes: int | None = None,
        max_lead: int | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        block_size: int | None = None,
        segment_size: int | None = None,
        max_pending_bytes: int | None = None,
        buffer_size: int | None = None,
        max_buffer: int | None = None,
        pending_limit: int | None = None,
        digest_algorithm: str = DEFAULT_DIGEST_ALGORITHM,
        digest: str | None = None,
        document_id: str | None = None,
        doc_id: str | None = None,
        front: ByteReceiver | None = None,
        back: ByteReceiver | None = None,
        **named_receivers: ByteReceiver,
    ) -> None:
        (
            lead,
            chunk_size,
            max_pending_bytes,
            digest_algorithm,
            document_id,
        ) = _resolve_options(
            lead=lead,
            lead_bytes=lead_bytes,
            max_lead=max_lead,
            chunk_size=chunk_size,
            block_size=block_size,
            segment_size=segment_size,
            max_pending_bytes=max_pending_bytes,
            buffer_size=buffer_size,
            max_buffer=max_buffer,
            pending_limit=pending_limit,
            digest_algorithm=digest_algorithm,
            digest=digest,
            document_id=document_id,
            doc_id=doc_id,
        )

        if isinstance(lead, bool) or not isinstance(lead, int) or lead < 0:
            raise ValueError("lead must be a non-negative integer")
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
            raise ValueError("chunk_size must be a positive integer")
        if max_pending_bytes is None:
            max_pending_bytes = chunk_size
        if (
            isinstance(max_pending_bytes, bool)
            or not isinstance(max_pending_bytes, int)
            or max_pending_bytes <= 0
        ):
            raise ValueError("max_pending_bytes must be a positive integer")

        named: dict[str, ByteReceiver] = dict(named_receivers)
        if front is not None:
            named["front"] = front
        if back is not None:
            named["back"] = back

        specs: list[Any] = []
        if receivers is not None:
            specs.append(receivers)
        if named:
            specs.append(named)
        paths = _normalize_receivers(specs)

        self._paths: dict[str, _PathState] = {
            name: _PathState(name=name, sink=sink) for name, sink in paths.items()
        }
        self._stream = _iter_canonical_fragments(obj)
        self._lead = lead
        self._chunk_size = chunk_size
        self._max_pending = max_pending_bytes
        self._digest_name = digest_algorithm
        self._hasher = hashlib.new(digest_algorithm)
        self._document_id = document_id

        # Shared replay spool: bytes[0] corresponds to absolute offset
        # ``_base`` in the canonical stream. It is compacted to the slowest
        # active cursor after every round, keeping retained pending memory
        # bounded by ``max_pending_bytes`` plus one fragment.
        self._spool = bytearray()
        self._base = 0
        self._produced = 0
        self._exhausted = False
        self._error: CanonicalizationError | None = None
        self._digest_hex: str | None = None
        self._paused = False
        self._pump_count = 0

    @property
    def lead(self) -> int:
        """The configured maximum accepted-byte lead between paths."""
        return self._lead

    @property
    def chunk_size(self) -> int:
        """The configured streaming chunk quantum."""
        return self._chunk_size

    @property
    def max_pending_bytes(self) -> int:
        """The configured hard cap on shared retained pending bytes."""
        return self._max_pending

    @property
    def document_id(self) -> str | None:
        """The caller-supplied document identifier, if any."""
        return self._document_id

    @property
    def produced(self) -> int:
        """Total canonical bytes produced by the single traversal so far."""
        return self._produced

    @property
    def total(self) -> int | None:
        """The full canonical length once traversal finished, else ``None``."""
        return self._produced if self._exhausted else None

    @property
    def pending_bytes(self) -> int:
        """Bytes currently retained in the shared spool for slow paths."""
        return len(self._spool)

    @property
    def pump_count(self) -> int:
        """Number of completed :meth:`pump` rounds."""
        return self._pump_count

    @property
    def paused(self) -> bool:
        """Whether :meth:`pause` has halted further pump work."""
        return self._paused

    @property
    def error(self) -> CanonicalizationError | None:
        """The captured canonicalization failure, if the document is invalid."""
        return self._error

    @property
    def path_names(self) -> list[str]:
        """Receiver path names in registration order."""
        return list(self._paths)

    def pause(self) -> None:
        """Pause the session; subsequent :meth:`pump` calls are no-ops."""
        self._paused = True

    def resume(self) -> None:
        """Clear a prior :meth:`pause` so the next :meth:`pump` advances."""
        self._paused = False

    def exit_path(self, name: str, reason: str | None = None) -> PathReceipt:
        """
        Mark one path as explicitly exited. Its accepted count and prefix are
        retained; every other active path keeps delivering the document.
        """
        state = self._require_path(name)
        if state.status is PathStatus.ACTIVE:
            state.status = PathStatus.EXITED
            state.exit_reason = reason
        self._compact()
        return self._path_receipt(state)

    # Descriptive aliases for the explicit-exit operation.
    close_path = exit_path
    stop_path = exit_path
    abort_path = exit_path
    withdraw_path = exit_path

    def receipt(self, name: str) -> PathReceipt:
        """Return a current snapshot receipt for one path."""
        return self._path_receipt(self._require_path(name))

    def receipts(self) -> dict[str, PathReceipt]:
        """Return current snapshot receipts keyed by path name."""
        return {name: self._path_receipt(state) for name, state in self._paths.items()}

    def report(self) -> DeliveryReport:
        """Build a snapshot report of the current delivery state."""
        return self._build_report()

    def pump(self, raise_on_error: bool = False) -> DeliveryReport:
        """
        Advance the delivery by one scheduling round.

        The round fills the shared spool up to the pending cap (or until the
        document ends/fails), then offers the lead-windowed next bytes to each
        active receiver once. Short writes and zero acceptance simply leave
        the path cursor where it was; this is never a document failure.

        Serialization failures are captured on the report by default so the
        retained prefixes and reason stay inspectable; pass
        ``raise_on_error=True`` to re-raise the captured
        :class:`CanonicalizationError` after the round's prefixes are fanned
        out and the state is recorded.
        """
        if self._paused or self._error is not None:
            return self._build_report()

        self._compact()
        slowest = self._slowest_active_cursor()
        if slowest is None:
            return self._build_report()

        self._produce()
        self._fan_out()
        self._finalize_round()
        self._compact()
        self._pump_count += 1
        report = self._build_report()
        if raise_on_error and self._error is not None:
            raise self._error
        return report

    # Descriptive aliases for the single-round push operation.
    step = pump
    advance = pump
    push = pump
    drive = pump

    def run(self, max_pumps: int | None = None, raise_on_error: bool = False) -> DeliveryReport:
        """
        Pump until the delivery reaches a terminal status and return the final
        report. A receiver that stays permanently busy makes this loop wait
        forever unless ``max_pumps`` is given, in which case
        :class:`DeliveryStalled` is raised.

        With ``raise_on_error=True`` a canonicalization failure is re-raised
        after the failing round records the retained prefixes and reason.
        """
        pumps = 0
        while True:
            report = self.pump(raise_on_error=raise_on_error)
            if report.status is not DeliveryStatus.RUNNING:
                return report
            pumps += 1
            if max_pumps is not None and pumps >= max_pumps:
                raise DeliveryStalled(
                    f"delivery {self._document_id or '<document>'} did not finish within "
                    f"{max_pumps} pump rounds"
                )

    def __iter__(self) -> Iterator[DeliveryReport]:
        while True:
            report = self.pump()
            yield report
            if report.status is not DeliveryStatus.RUNNING:
                return

    def _require_path(self, name: str) -> _PathState:
        try:
            return self._paths[name]
        except KeyError as exc:
            raise KeyError(f"no receiver path named {name!r}") from exc

    def _slowest_active_cursor(self) -> int | None:
        cursors = [
            state.accepted for state in self._paths.values() if state.status is PathStatus.ACTIVE
        ]
        return min(cursors) if cursors else None

    def _compact(self) -> None:
        """Drop spool bytes already accepted by every remaining active path."""
        slowest = self._slowest_active_cursor()
        if slowest is None:
            self._spool.clear()
            self._base = self._produced
            return
        if slowest > self._base:
            cut = slowest - self._base
            del self._spool[:cut]
            self._base = slowest

    def _produce(self) -> None:
        """Pull canonical fragments into the spool and hash them once."""
        while not self._exhausted and len(self._spool) < self._max_pending:
            try:
                fragment = next(self._stream)
            except StopIteration:
                self._exhausted = True
                self._digest_hex = self._hasher.hexdigest()
                return
            except CanonicalizationError as exc:
                # The produced prefix stays in the spool and is fanned out in
                # the same round; the failure reason is captured on the report.
                self._error = exc
                return
            self._spool.extend(fragment)
            self._produced += len(fragment)
            self._hasher.update(fragment)

    def _fan_out(self) -> None:
        """Offer the lead-windowed next bytes to every active path."""
        for state in self._paths.values():
            if state.status is not PathStatus.ACTIVE:
                continue

            if getattr(state.sink, "rfc8785_exited", False) is True:
                state.status = PathStatus.EXITED
                state.exit_reason = "receiver reported rfc8785_exited"
                continue

            # Recompute the slowest cursor before every offer so the lead
            # ceiling reflects acceptances made earlier in this same round.
            slowest = self._slowest_active_cursor()
            assert slowest is not None
            ceiling = min(self._produced, slowest + self._lead)
            cursor = state.accepted
            if ceiling <= cursor:
                state.last_write_accepted = 0
                continue

            start_index = cursor - self._base
            end_index = ceiling - self._base
            data = bytes(self._spool[start_index:end_index])

            try:
                accepted: Any = state.sink.write(data)
            except ReceiverExited as exc:
                state.status = PathStatus.EXITED
                state.exit_reason = str(exc)
                continue
            except OSError as exc:
                state.status = PathStatus.EXITED
                state.exit_reason = f"{type(exc).__name__}: {exc}"
                continue

            if accepted is None:
                # Tolerate sinks that write all bytes but return no count.
                accepted = len(data)
            if not isinstance(accepted, int) or isinstance(accepted, bool):
                raise CanonicalizationError(
                    f"receiver path {state.name!r} write() returned {accepted!r}; "
                    "expected an integer accepted-byte count"
                )
            if accepted < 0 or accepted > len(data):
                raise CanonicalizationError(
                    f"receiver path {state.name!r} reported {accepted} accepted bytes "
                    f"for a {len(data)}-byte offer"
                )

            state.accepted += accepted
            state.last_write_accepted = accepted

    def _finalize_round(self) -> None:
        if self._error is not None:
            for state in self._paths.values():
                if state.status is PathStatus.ACTIVE:
                    state.status = PathStatus.FAILED
                    state.error = self._error
            return

        if self._exhausted:
            for state in self._paths.values():
                if state.status is PathStatus.ACTIVE and state.accepted == self._produced:
                    state.status = PathStatus.COMPLETED

    def _current_gap(self) -> int:
        cursors = [
            state.accepted for state in self._paths.values() if state.status is PathStatus.ACTIVE
        ]
        return max(cursors) - min(cursors) if len(cursors) >= 2 else 0

    def _path_receipt(self, state: _PathState) -> PathReceipt:
        digest = (
            self._digest_hex if state.status is PathStatus.COMPLETED and self._exhausted else None
        )
        return PathReceipt(
            name=state.name,
            accepted=state.accepted,
            total=self._produced if self._exhausted else None,
            status=state.status,
            digest=digest,
            digest_algorithm=self._digest_name,
            error=state.error if state.status is PathStatus.FAILED else None,
            exit_reason=state.exit_reason,
            last_write_accepted=state.last_write_accepted,
        )

    def _build_report(self) -> DeliveryReport:
        receipts = {name: self._path_receipt(state) for name, state in self._paths.items()}

        if self._error is not None:
            status = DeliveryStatus.FAILED
        elif all(state.status is PathStatus.EXITED for state in self._paths.values()):
            status = DeliveryStatus.EXITED
        elif (
            self._exhausted
            and all(
                state.status in (PathStatus.COMPLETED, PathStatus.EXITED)
                for state in self._paths.values()
            )
            and any(state.status is PathStatus.COMPLETED for state in self._paths.values())
        ):
            status = DeliveryStatus.COMPLETED
        else:
            status = DeliveryStatus.RUNNING

        return DeliveryReport(
            status=status,
            produced=self._produced,
            total=self._produced if self._exhausted else None,
            lead=self._lead,
            gap=self._current_gap(),
            digest=self._digest_hex if self._exhausted and self._error is None else None,
            digest_algorithm=self._digest_name,
            error=self._error,
            receipts=receipts,
            document_id=self._document_id,
        )


class DeliveryBook:
    """
    A small reconciliation book that opens one :class:`DeliverySession` per
    document ("文书").

    The JSON tree is supplied only when a document is opened. Each session and
    each report is independent: a failed or partially received document never
    contributes a completion digest that a later document could reuse.
    """

    def __init__(
        self,
        *,
        lead: int = DEFAULT_LEAD,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_pending_bytes: int | None = None,
        digest_algorithm: str = DEFAULT_DIGEST_ALGORITHM,
    ) -> None:
        self._options: dict[str, Any] = {
            "lead": lead,
            "chunk_size": chunk_size,
            "max_pending_bytes": max_pending_bytes,
            "digest_algorithm": digest_algorithm,
        }
        self._sessions: list[DeliverySession] = []
        self._reports: list[DeliveryReport] = []

    @property
    def sessions(self) -> list[DeliverySession]:
        """All sessions opened from this book, in order."""
        return list(self._sessions)

    @property
    def reports(self) -> tuple[DeliveryReport, ...]:
        """All final reports recorded via :meth:`run_document`, in order."""
        return tuple(self._reports)

    def __len__(self) -> int:
        return len(self._sessions)

    def open_document(
        self,
        obj: Any,
        receivers: Any = None,
        *,
        document_id: str | None = None,
        **overrides: Any,
    ) -> DeliverySession:
        """Open a new document delivery with its stable JSON data tree."""
        options = {**self._options, **overrides}
        session = DeliverySession(
            obj,
            receivers,
            document_id=document_id,
            **options,
        )
        self._sessions.append(session)
        return session

    # Concise aliases for opening a new entry.
    open = open_document
    new_document = open_document
    issue = open_document

    def run_document(
        self, session: DeliverySession, *, max_pumps: int | None = None
    ) -> DeliveryReport:
        """Drive an opened session to terminal state and record its report."""
        report = session.run(max_pumps=max_pumps)
        self._reports.append(report)
        return report

    def deliver_document(
        self,
        obj: Any,
        receivers: Any = None,
        *,
        document_id: str | None = None,
        max_pumps: int | None = None,
        **overrides: Any,
    ) -> DeliveryReport:
        """Open a document, run it to completion and record the final report."""
        session = self.open_document(obj, receivers, document_id=document_id, **overrides)
        return self.run_document(session, max_pumps=max_pumps)


def deliver(
    obj: Any,
    receivers: Any = None,
    *,
    lead: int = DEFAULT_LEAD,
    lead_bytes: int | None = None,
    max_lead: int | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    block_size: int | None = None,
    segment_size: int | None = None,
    max_pending_bytes: int | None = None,
    buffer_size: int | None = None,
    max_buffer: int | None = None,
    pending_limit: int | None = None,
    digest_algorithm: str = DEFAULT_DIGEST_ALGORITHM,
    digest: str | None = None,
    document_id: str | None = None,
    doc_id: str | None = None,
    front: ByteReceiver | None = None,
    back: ByteReceiver | None = None,
    max_pumps: int | None = None,
    raise_on_error: bool = False,
    **named_receivers: Any,
) -> DeliveryReport:
    """
    Open a :class:`DeliverySession` for ``obj``, run it to a terminal state
    and return the final :class:`DeliveryReport`.

    This is the one-call convenience form of the segmented push; callers that
    need to interleave device availability notifications should construct
    :class:`DeliverySession` and call :meth:`DeliverySession.pump` themselves.
    """
    (
        lead,
        chunk_size,
        max_pending_bytes,
        digest_algorithm,
        document_id,
    ) = _resolve_options(
        lead=lead,
        lead_bytes=lead_bytes,
        max_lead=max_lead,
        chunk_size=chunk_size,
        block_size=block_size,
        segment_size=segment_size,
        max_pending_bytes=max_pending_bytes,
        buffer_size=buffer_size,
        max_buffer=max_buffer,
        pending_limit=pending_limit,
        digest_algorithm=digest_algorithm,
        digest=digest,
        document_id=document_id,
        doc_id=doc_id,
    )
    session = DeliverySession(
        obj,
        receivers,
        lead=lead,
        chunk_size=chunk_size,
        max_pending_bytes=max_pending_bytes,
        digest_algorithm=digest_algorithm,
        document_id=document_id,
        front=front,
        back=back,
        **named_receivers,
    )
    return session.run(max_pumps=max_pumps, raise_on_error=raise_on_error)


def open_delivery(
    obj: Any,
    receivers: Any = None,
    **options: Any,
) -> DeliverySession:
    """
    Open a new segmented delivery for ``obj`` and return its session.

    This is a factory form of :class:`DeliverySession` for callers that want
    to drive :meth:`DeliverySession.pump` themselves around device
    availability notifications.
    """
    return DeliverySession(obj, receivers, **options)
