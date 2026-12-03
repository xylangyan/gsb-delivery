# Released subject to the New BSD License
# Please see http://en.wikipedia.org/wiki/BSD_licenses

"""Flag ledger for IMAP listening windows.

When a client listens on a selected mailbox (for example via IDLE) the
server sends untagged flag FETCH and EXPUNGE responses.  Flag updates do
not carry a UID, so once EXPUNGE responses have shifted the sequence
numbers it is no longer obvious which message an older flag response
referred to.

This module keeps a *flag ledger* for one listening window.  It is fed
the untagged responses in the exact order the server sent them and
maps every response back to the *original position* the message had
when the window started.  Combined with the initially known UID anchors
and a trusted set of candidate UIDs (expressed as a few integer
intervals) the ledger can then answer, for every recorded flag or
expunge response, the set of UIDs the response may refer to across all
legal UID assignments:

* exactly one possibility: the UID is definite and the ledger returns
  it together with the recorded responses that pin it down,
* several possibilities: the response stays pending and the ledger
  returns two complete, genuinely legal identity assignments that
  differ on the response in question,
* no legal assignment: the window is inconsistent and the ledger
  reports the conflicting original anchors/responses instead of
  silently overwriting earlier evidence with the last response.

Response parsing reuses IMAPClient's own untagged response parser (the
same one used by ``IMAPClient.idle_check``), and
:class:`RecordingStandIn` replays a recorded session locally so the
ledger can be exercised without contacting a mailbox.

The ledger is sparse: it stores only the trusted UID intervals, the
anchored positions and the change events.  Unknown stretches of the
mailbox are never materialised and candidate UIDs are never enumerated
one by one, so windows over very large mailboxes stay cheap.
"""

from bisect import bisect_right, insort
from dataclasses import dataclass
from typing import (
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from .imapclient import _parse_untagged_response
from .typing_imapclient import _Atom

__all__ = [
    "Anchor",
    "CompleteAssignment",
    "Definite",
    "FlagEvent",
    "FlagLedger",
    "LedgerBook",
    "LedgerConflict",
    "LedgerConflictError",
    "Pending",
    "RecordingStandIn",
    "Resolution",
    "UidSet",
]

_MAX_UID = 2 ** 32 - 1

# IMAPClient's own untagged response parser (as used by idle_check);
# bound with a signature because imapclient.py is not type checked.
_parse_untagged: Callable[[bytes], Tuple[_Atom, ...]] = _parse_untagged_response


class _UidDomain:
    """The trusted UID set, stored as sorted disjoint inclusive intervals.

    All queries are answered with interval arithmetic; individual UIDs
    are never enumerated.
    """

    def __init__(self, intervals: Iterable[Tuple[int, int]]) -> None:
        merged: List[Tuple[int, int]] = []
        for lo, hi in sorted(intervals):
            if lo < 1 or hi < lo:
                raise ValueError("bad UID interval: %r" % ((lo, hi),))
            if merged and lo <= merged[-1][1] + 1:
                prev_lo, prev_hi = merged[-1]
                merged[-1] = (prev_lo, max(prev_hi, hi))
            else:
                merged.append((lo, hi))
        if not merged:
            raise ValueError("trusted UID set must not be empty")
        self.intervals: Tuple[Tuple[int, int], ...] = tuple(merged)

    def contains(self, value: int) -> bool:
        for lo, hi in self.intervals:
            if lo <= value <= hi:
                return True
            if value < lo:
                break
        return False

    def count_between(self, lo_excl: int, hi_excl: int) -> int:
        """Number of trusted UIDs strictly between the two bounds."""
        total = 0
        for lo, hi in self.intervals:
            start = max(lo, lo_excl + 1)
            stop = min(hi, hi_excl - 1)
            if start <= stop:
                total += stop - start + 1
        return total

    def smallest_gt(self, value: int) -> Optional[int]:
        for lo, hi in self.intervals:
            if hi > value:
                return max(lo, value + 1)
        return None

    def largest_lt(self, value: int) -> Optional[int]:
        for lo, hi in reversed(self.intervals):
            if lo < value:
                return min(hi, value - 1)
        return None

    def advance_up(self, value: int, steps: int) -> Optional[int]:
        """The *steps*-th trusted UID strictly greater than *value*."""
        for lo, hi in self.intervals:
            if hi <= value:
                continue
            first = max(lo, value + 1)
            available = hi - first + 1
            if steps <= available:
                return first + steps - 1
            steps -= available
        return None

    def advance_down(self, value: int, steps: int) -> Optional[int]:
        """The *steps*-th trusted UID strictly smaller than *value*."""
        for lo, hi in reversed(self.intervals):
            if lo >= value:
                continue
            first = min(hi, value - 1)
            available = first - lo + 1
            if steps <= available:
                return first - steps + 1
            steps -= available
        return None

    def between(self, lo_excl: int, hi_excl: int) -> "UidSet":
        """Trusted UIDs strictly between the two bounds, as a UidSet."""
        out = []
        for lo, hi in self.intervals:
            start = max(lo, lo_excl + 1)
            stop = min(hi, hi_excl - 1)
            if start <= stop:
                out.append((start, stop))
        return UidSet(out)


class UidSet:
    """A set of candidate UIDs as sorted disjoint inclusive intervals."""

    def __init__(self, intervals: Iterable[Tuple[int, int]]) -> None:
        self.intervals: Tuple[Tuple[int, int], ...] = tuple(intervals)

    @property
    def count(self) -> int:
        return sum(hi - lo + 1 for lo, hi in self.intervals)

    @property
    def minimum(self) -> int:
        return self.intervals[0][0]

    @property
    def maximum(self) -> int:
        return self.intervals[-1][1]

    def __contains__(self, value: object) -> bool:
        return any(lo <= value <= hi for lo, hi in self.intervals)  # type: ignore[operator]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, UidSet):
            return NotImplemented
        return self.intervals == other.intervals

    def __repr__(self) -> str:
        return "UidSet(%r)" % (self.intervals,)


@dataclass(frozen=True)
class Anchor:
    """A position whose UID is pinned down.

    ``origin`` is ``"known"`` for anchors approved when the window
    started and ``"response"`` for anchors learned from a recorded
    FETCH response.  Response anchors keep the index of the event and
    the raw recorded line so the evidence can be re-checked.
    """

    position: int
    uid: int
    origin: str
    event_index: Optional[int] = None
    raw: Optional[bytes] = None


@dataclass(frozen=True)
class FlagEvent:
    """One recorded untagged response, mapped to its original position.

    ``kind`` is ``"flag"`` (FETCH without UID), ``"uid_fetch"`` (FETCH
    with UID) or ``"expunge"``.  ``seq`` is the sequence number as it
    appeared on the wire; ``position`` is the original position of the
    message at the start of the window.
    """

    index: int
    kind: str
    seq: int
    position: int
    uid: Optional[int]
    raw: Optional[bytes]


@dataclass(frozen=True)
class LedgerConflict:
    """An inconsistency inside a window.

    ``evidence`` holds the original anchors/responses that cannot hold
    simultaneously; earlier evidence is never overwritten by later
    responses.
    """

    reason: str
    evidence: Tuple[Anchor, ...]


class LedgerConflictError(Exception):
    """Raised when resolving a response in an inconsistent window."""

    def __init__(self, conflicts: Sequence[LedgerConflict]) -> None:
        self.conflicts = tuple(conflicts)
        super().__init__(
            "; ".join(conflict.reason for conflict in self.conflicts)
        )


class CompleteAssignment:
    """One complete legal position-to-UID assignment for a window.

    The assignment is computed lazily: only anchored and event
    positions are stored explicitly, every other position is derived
    from the trusted UID intervals on demand.  Two instances handed out
    for a pending response are guaranteed to be genuinely legal and to
    disagree on that response's position.
    """

    def __init__(
        self,
        domain: _UidDomain,
        exists: int,
        fixed: Dict[int, int],
        interesting: Iterable[int],
    ) -> None:
        self._domain = domain
        self._exists = exists
        self._fixed = dict(fixed)
        self._positions = sorted(self._fixed)
        self._interesting = sorted(set(self._fixed) | set(interesting))

    def uid_at(self, position: int) -> int:
        """The UID this assignment places at *position* (1-based)."""
        if not 1 <= position <= self._exists:
            raise ValueError("position out of range: %r" % (position,))
        if position in self._fixed:
            return self._fixed[position]
        index = bisect_right(self._positions, position)
        if index:
            prev_position = self._positions[index - 1]
            prev_uid = self._fixed[prev_position]
        else:
            prev_position, prev_uid = 0, 0
        uid = self._domain.advance_up(prev_uid, position - prev_position)
        if uid is None:  # pragma: no cover - impossible for a legal assignment
            raise AssertionError("assignment is not legal")
        return uid

    def explicit(self) -> Dict[int, int]:
        """UIDs for every anchored and every event position."""
        return {pos: self.uid_at(pos) for pos in self._interesting}

    def as_dict(self) -> Dict[int, int]:
        """UIDs for all positions.  Only sensible for small mailboxes."""
        return {pos: self.uid_at(pos) for pos in range(1, self._exists + 1)}


@dataclass(frozen=True)
class Definite:
    """Resolution of a response whose UID is pinned to a single value."""

    event: FlagEvent
    uid: int
    evidence: Tuple[Anchor, ...]

    @property
    def verifying_responses(self) -> Tuple[bytes, ...]:
        """Raw recorded responses that allow re-checking this UID."""
        raws = []
        if self.event.raw is not None:
            raws.append(self.event.raw)
        for anchor in self.evidence:
            if anchor.raw is not None and anchor.raw is not self.event.raw:
                raws.append(anchor.raw)
        return tuple(raws)


@dataclass(frozen=True)
class Pending:
    """Resolution of a response whose UID is not (yet) pinned down."""

    event: FlagEvent
    possible: UidSet
    assignments: Tuple[CompleteAssignment, CompleteAssignment]


Resolution = Union[Definite, Pending]


class FlagLedger:
    """The flag ledger for one listening window.

    * ``uidvalidity``: UIDVALIDITY reported when the mailbox was
      (re-)selected for this window.
    * ``exists``: number of messages in the mailbox at window start.
    * ``uid_intervals``: trusted set of UIDs that may appear, as
      ``(low, high)`` inclusive integer intervals.
    * ``known_uids``: already approved UIDs, mapping original position
      (1-based) to UID.  They must be strictly increasing.
    """

    def __init__(
        self,
        uidvalidity: int,
        exists: int,
        uid_intervals: Iterable[Tuple[int, int]],
        known_uids: Optional[Dict[int, int]] = None,
    ) -> None:
        if exists < 1:
            raise ValueError("mailbox must contain at least one message")
        self.uidvalidity = uidvalidity
        self.exists = exists
        self._domain = _UidDomain(uid_intervals)
        self._fixed: Dict[int, Anchor] = {}
        self._contradictions: List[Tuple[Anchor, Anchor]] = []
        self._expunged: List[int] = []
        self._events: List[FlagEvent] = []
        self._closed = False
        for position, uid in sorted((known_uids or {}).items()):
            if not 1 <= position <= exists:
                raise ValueError("known UID position out of range: %r" % (position,))
            if uid < 1:
                raise ValueError("bad known UID: %r" % (uid,))
            self._fixed[position] = Anchor(position, uid, "known")

    @property
    def events(self) -> Tuple[FlagEvent, ...]:
        """All recorded responses, in server order."""
        return tuple(self._events)

    def anchor_at(self, position: int) -> Optional[Anchor]:
        """The anchor pinning *position*, if there is one."""
        return self._fixed.get(position)

    # -- recording -----------------------------------------------------

    def record_line(self, raw: bytes) -> FlagEvent:
        """Record one raw untagged response line (e.g. ``b"* 1 EXPUNGE"``).

        Parsing is delegated to IMAPClient's own untagged response
        parser, the same one used by ``IMAPClient.idle_check``.
        """
        return self.record_parsed(_parse_untagged(raw), raw=raw)

    def record_parsed(
        self, parsed: Tuple[_Atom, ...], raw: Optional[bytes] = None
    ) -> FlagEvent:
        """Record one already parsed untagged response.

        Accepts items exactly as returned by ``IMAPClient.idle_check``.
        """
        self._check_open()
        if len(parsed) == 2 and parsed[1] == b"EXPUNGE":
            seq = _require_seq(parsed[0], parsed)
            return self._add_event("expunge", seq, None, raw)
        if len(parsed) == 3 and parsed[1] == b"FETCH":
            seq = _require_seq(parsed[0], parsed)
            data = parsed[2]
            if not isinstance(data, tuple):
                raise ValueError("bad FETCH response: %r" % (parsed,))
            uid = _extract_uid(data)
            kind = "uid_fetch" if uid is not None else "flag"
            return self._add_event(kind, seq, uid, raw)
        raise ValueError(
            "unsupported untagged response in a flag ledger window: %r" % (parsed,)
        )

    def record_responses(
        self, responses: Iterable[Tuple[_Atom, ...]]
    ) -> List[FlagEvent]:
        """Record a batch of parsed responses, e.g. an idle_check() result."""
        return [self.record_parsed(parsed) for parsed in responses]

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError(
                "this window was closed by a later SELECT; "
                "record new responses on the current window"
            )

    def _close(self) -> None:
        self._closed = True

    def _position_for_seq(self, seq: int) -> int:
        live = self.exists - len(self._expunged)
        if not 1 <= seq <= live:
            raise ValueError(
                "sequence number %d out of range: %d messages exist" % (seq, live)
            )
        position = seq
        while True:
            shifted = seq + bisect_right(self._expunged, position)
            if shifted == position:
                return position
            position = shifted

    def _add_event(
        self, kind: str, seq: int, uid: Optional[int], raw: Optional[bytes]
    ) -> FlagEvent:
        position = self._position_for_seq(seq)
        event = FlagEvent(len(self._events), kind, seq, position, uid, raw)
        self._events.append(event)
        if kind == "expunge":
            insort(self._expunged, position)
        elif kind == "uid_fetch":
            if uid is None:  # pragma: no cover - implied by the kind
                raise AssertionError("uid_fetch event without a UID")
            self._fix(position, uid, event)
        return event

    def _fix(self, position: int, uid: int, event: FlagEvent) -> None:
        anchor = Anchor(position, uid, "response", event.index, event.raw)
        existing = self._fixed.get(position)
        if existing is None:
            self._fixed[position] = anchor
        elif existing.uid != uid:
            # Keep the original anchor; record both pieces of evidence
            # instead of letting the last response win.
            self._contradictions.append((existing, anchor))

    # -- consistency ---------------------------------------------------

    def conflicts(self) -> List[LedgerConflict]:
        """All inconsistencies visible in the window so far."""
        out: List[LedgerConflict] = []
        for earlier, later in self._contradictions:
            out.append(
                LedgerConflict(
                    "position %d reported with UID %d and UID %d"
                    % (earlier.position, earlier.uid, later.uid),
                    (earlier, later),
                )
            )
        anchors = [self._fixed[pos] for pos in sorted(self._fixed)]
        for anchor in anchors:
            if anchor.origin == "response" and not self._domain.contains(anchor.uid):
                out.append(
                    LedgerConflict(
                        "reported UID %d at position %d is outside the "
                        "trusted UID set" % (anchor.uid, anchor.position),
                        (anchor,),
                    )
                )
        prev_position, prev_uid = 0, 0
        prev_anchor: Optional[Anchor] = None
        for anchor in anchors:
            gap = anchor.position - prev_position - 1
            if anchor.uid <= prev_uid:
                out.append(
                    LedgerConflict(
                        "UID %d at position %d is not larger than UID %d "
                        "at position %d"
                        % (anchor.uid, anchor.position, prev_uid, prev_position),
                        _evidence(prev_anchor, anchor),
                    )
                )
            elif self._domain.count_between(prev_uid, anchor.uid) < gap:
                out.append(
                    LedgerConflict(
                        "trusted UID set cannot fill %d positions between "
                        "UID %d and UID %d" % (gap, prev_uid, anchor.uid),
                        _evidence(prev_anchor, anchor),
                    )
                )
            prev_position, prev_uid, prev_anchor = (
                anchor.position,
                anchor.uid,
                anchor,
            )
        tail = self.exists - prev_position
        if self._domain.count_between(prev_uid, _MAX_UID + 1) < tail:
            out.append(
                LedgerConflict(
                    "trusted UID set cannot fill %d positions after UID %d"
                    % (tail, prev_uid),
                    _evidence(prev_anchor, None),
                )
            )
        return out

    def is_consistent(self) -> bool:
        return not self.conflicts()

    # -- resolution ----------------------------------------------------

    def possible_uids(self, position: int) -> UidSet:
        """UIDs *position* may have across all legal assignments."""
        low = self._fill_up(position)
        high = self._fill_down(position)
        if low is None or high is None:
            raise LedgerConflictError(self.conflicts())
        anchor = self._fixed.get(position)
        if anchor is not None:
            if not low < anchor.uid < high:
                raise LedgerConflictError(self.conflicts())
            return UidSet([(anchor.uid, anchor.uid)])
        return self._domain.between(low, high)

    def resolve(self, event: Union[int, FlagEvent]) -> Resolution:
        """Resolve one recorded response to its possible UID set.

        Raises :class:`LedgerConflictError` if the window is
        inconsistent; the error carries the conflicting original
        anchors/responses.
        """
        if isinstance(event, int):
            event = self._events[event]
        conflicts = self.conflicts()
        if conflicts:
            raise LedgerConflictError(conflicts)
        possible = self.possible_uids(event.position)
        if possible.count == 1:
            return Definite(event, possible.minimum, self._evidence_for(event))
        assignments = (
            self._assignment(event.position, possible.minimum),
            self._assignment(event.position, possible.maximum),
        )
        return Pending(event, possible, assignments)

    def resolutions(self) -> List[Resolution]:
        """Resolutions for every recorded flag and expunge response."""
        return [
            self.resolve(event)
            for event in self._events
            if event.kind in ("flag", "expunge")
        ]

    def _evidence_for(self, event: FlagEvent) -> Tuple[Anchor, ...]:
        position = event.position
        evidence = []
        own = self._fixed.get(position)
        left = right = None
        for pos in sorted(self._fixed):
            if pos < position:
                left = self._fixed[pos]
            elif pos > position:
                right = self._fixed[pos]
                break
        for anchor in (left, own, right):
            if anchor is not None:
                evidence.append(anchor)
        return tuple(evidence)

    def _assignment(self, position: int, uid: int) -> CompleteAssignment:
        fixed = {pos: anchor.uid for pos, anchor in self._fixed.items()}
        fixed[position] = uid
        interesting = [event.position for event in self._events]
        return CompleteAssignment(self._domain, self.exists, fixed, interesting)

    # -- sparse greedy fills --------------------------------------------
    #
    # Positions between anchors are never stored; the fills below jump
    # over whole stretches of unknown messages with interval arithmetic.

    def _fill_up(self, position: int) -> Optional[int]:
        """Smallest possible UID directly left of *position*.

        Greedily fills positions 1..position-1 with the smallest legal
        UIDs and returns the value landing just before *position* (0 if
        there is nothing to fill).  Returns None if no legal fill
        exists.
        """
        current = 0
        previous_position = 0
        for pos in sorted(self._fixed):
            if pos >= position:
                break
            uid = self._fixed[pos].uid
            gap = pos - previous_position - 1
            if gap:
                filled = self._domain.advance_up(current, gap)
                if filled is None:
                    return None
                current = filled
            if uid <= current:
                return None
            current, previous_position = uid, pos
        gap = position - previous_position - 1
        if gap:
            return self._domain.advance_up(current, gap)
        return current

    def _fill_down(self, position: int) -> Optional[int]:
        """Largest possible UID directly right of *position*.

        Mirror of :meth:`_fill_up` for positions position+1..exists.
        Returns a sentinel above every UID when there is nothing to
        fill.  Returns None if no legal fill exists.
        """
        current = _MAX_UID + 1
        previous_position = self.exists + 1
        for pos in sorted(self._fixed, reverse=True):
            if pos <= position:
                break
            uid = self._fixed[pos].uid
            gap = previous_position - pos - 1
            if gap:
                filled = self._domain.advance_down(current, gap)
                if filled is None:
                    return None
                current = filled
            if uid >= current:
                return None
            current, previous_position = uid, pos
        gap = previous_position - position - 1
        if gap:
            return self._domain.advance_down(current, gap)
        return current


class LedgerBook:
    """A sequence of flag ledgers, one per SELECT of the mailbox.

    Every SELECT opens a new window.  If UIDVALIDITY changed the old
    ledger is finished and a fresh one starts; even when the reported
    UIDVALIDITY is numerically equal, the new window never backfills
    evidence into the old ledger.
    """

    def __init__(self) -> None:
        self._windows: List[FlagLedger] = []

    def select(
        self,
        uidvalidity: int,
        exists: int,
        uid_intervals: Iterable[Tuple[int, int]],
        known_uids: Optional[Dict[int, int]] = None,
    ) -> FlagLedger:
        """Open a new window and return its ledger."""
        if self._windows:
            self._windows[-1]._close()
        ledger = FlagLedger(uidvalidity, exists, uid_intervals, known_uids)
        self._windows.append(ledger)
        return ledger

    @property
    def current(self) -> Optional[FlagLedger]:
        return self._windows[-1] if self._windows else None

    @property
    def windows(self) -> Tuple[FlagLedger, ...]:
        return tuple(self._windows)


class RecordingStandIn:
    """Local stand-in that replays a recorded listening session.

    Takes the raw untagged response lines captured from a server and
    replays them without contacting any mailbox.  ``idle_check``
    mirrors ``IMAPClient.idle_check``: it returns the next batch of
    responses parsed with IMAPClient's own parser.  ``feed`` records
    everything straight into a ledger, keeping the raw lines attached
    to the events so definite answers stay verifiable.
    """

    def __init__(self, lines: Iterable[bytes]) -> None:
        self._lines = list(lines)

    def idle_check(self, timeout: Optional[float] = None) -> List[Tuple[_Atom, ...]]:
        responses = [_parse_untagged(line) for line in self._lines]
        del self._lines[:]
        return responses

    def feed(self, ledger: FlagLedger) -> List[FlagEvent]:
        events = [ledger.record_line(line) for line in self._lines]
        del self._lines[:]
        return events


def _require_seq(value: _Atom, parsed: Tuple[_Atom, ...]) -> int:
    if not isinstance(value, int):
        raise ValueError("bad sequence number in response: %r" % (parsed,))
    return value


def _extract_uid(data: Tuple[_Atom, ...]) -> Optional[int]:
    for i in range(0, len(data) - 1, 2):
        key = data[i]
        if isinstance(key, bytes) and key.upper() == b"UID":
            value = data[i + 1]
            if not isinstance(value, (int, bytes)):
                raise ValueError("bad UID value in FETCH response: %r" % (value,))
            return int(value)
    return None


def _evidence(
    first: Optional[Anchor], second: Optional[Anchor]
) -> Tuple[Anchor, ...]:
    return tuple(anchor for anchor in (first, second) if anchor is not None)
