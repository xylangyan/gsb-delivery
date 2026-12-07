"""Recoverable round-robin reading over registered supply sources.

This is the crash-recoverable companion of :func:`toolz.itertoolz.interleave`.
Plain ``interleave`` walks single-pass sequences in registration order and
drops a sequence when its iterator is exhausted.  The round reader instead
speaks a small receipt protocol.  Each source (供应匣) is registered once
and visited in that same original order on every round.  A source returns
one of three receipts, each carrying the source id and a monotonic receive
sequence number:

* ``item`` -- a genuine cargo (真件), with a value such as ``"a1"``;
* ``empty`` -- the source has nothing for this round but will send more
  (暂空); this is skip evidence for the round, never termination;
* ``end`` -- the source is truly finished (确实结束) and leaves all later
  rounds.

Every source also exposes a reopenable log, ``source.log.reopen(after)``,
which replays committed records whose sequence is greater than ``after``.
When a receiver restarts after an uncertain failure it resumes from the
committed checkpoint positions and rebuilds the in-flight round through the
logs; the consumed single-pass iterators are never rewound.

Published :class:`RoundReport` objects are immutable.  A late arrival that
names an already reported round (a 补交) is recorded as a separate
:class:`SupplementReceipt` (回单) against the original round; old reports
are never rewritten.  Records are identified by ``(source, seq)`` together
with a content fingerprint -- two genuine items that happen to carry the
same value stay distinct, while a reopened record that reuses a signed
sequence with different content suspends that source's :class:`SeqConflict`
and the other sources keep completing.

Examples
--------
>>> from toolz.recoverable import (
...     ListSupplySource, Record, RecoverableRoundReader)
>>> sources = [
...     ListSupplySource("A", [Record.item("A", 1, "a1"),
...                           Record.item("A", 2, "a2"),
...                           Record.end("A", 3)]),
...     ListSupplySource("B", [Record.empty("B", 1),
...                           Record.item("B", 2, "b2"),
...                           Record.end("B", 3)]),
...     ListSupplySource("C", [Record.item("C", 1, "c1"),
...                           Record.end("C", 2)]),
... ]
>>> reader = RecoverableRoundReader.fresh(sources)
>>> reports = reader.run()
>>> [report.round for report in reports]
[1, 2, 3]
>>> [cargo.value for cargo in reports[0].items]
['a1', 'c1']
>>> reports[0].pending
('B',)
>>> [cargo.value for cargo in reports[1].items]
['a2', 'b2']
>>> reports[1].exited
('C',)
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional, Protocol

ITEM = "item"
EMPTY = "empty"
END = "end"
_RECORD_KINDS = (ITEM, EMPTY, END)

STATE_ACTIVE = "active"
STATE_ENDED = "ended"
STATE_SUSPENDED = "suspended"

_CHECKPOINT_VERSION = "toolz-recoverable-checkpoint/1"

__all__ = (
    "ITEM",
    "EMPTY",
    "END",
    "STATE_ACTIVE",
    "STATE_ENDED",
    "STATE_SUSPENDED",
    "RecoverableInterleaveError",
    "SourceProtocolError",
    "CheckpointError",
    "Record",
    "Cargo",
    "SkipEvidence",
    "SourceExit",
    "RoundReport",
    "SupplementReceipt",
    "SeqConflict",
    "Redelivery",
    "SignedRecord",
    "Checkpoint",
    "CheckpointStore",
    "MemoryCheckpointStore",
    "JsonCheckpointStore",
    "SourceLog",
    "SupplySource",
    "InMemorySourceLog",
    "ListSupplySource",
    "RecoverableRoundReader",
    "RoundReader",
    "RecoverableInterleaver",
    "round_read",
    "recoverable_interleave",
    "interleave_recoverable",
    "signed_key",
)


class RecoverableInterleaveError(RuntimeError):
    """Base class for recoverable round-reader failures."""


class SourceProtocolError(RecoverableInterleaveError):
    """A source violated the item/empty/end receipt protocol."""


class CheckpointError(RecoverableInterleaveError):
    """A checkpoint cannot be serialized or loaded."""


@dataclass(frozen=True)
class Record:
    """One receipt from a supply source.

    Every record carries the source id and a positive, per-source monotonic
    ``seq`` receive number.  ``kind`` is one of :data:`ITEM`, :data:`EMPTY`
    or :data:`END`.  ``origin_round``/``supplement`` mark a late arrival
    that belongs to an earlier scheduling round.
    """

    source: str
    seq: int
    kind: str
    value: Any = None
    origin_round: Optional[int] = None
    supplement: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source:
            raise ValueError("Record.source must be a non-empty string")
        if isinstance(self.seq, bool) or not isinstance(self.seq, int):
            raise ValueError("Record.seq must be a positive integer")
        if self.seq < 1:
            raise ValueError("Record.seq must be a positive integer")
        if self.kind not in _RECORD_KINDS:
            raise ValueError(f"unknown record kind: {self.kind!r}")
        if self.kind == ITEM and self.value is None:
            raise ValueError("item records require a non-None value")

    @classmethod
    def item(cls, source: str, seq: int, value: Any, *,
             origin_round: Optional[int] = None,
             supplement: bool = False) -> "Record":
        """Build a genuine cargo receipt."""
        return cls(source, seq, ITEM, value, origin_round, supplement)

    @classmethod
    def empty(cls, source: str, seq: int, *,
              origin_round: Optional[int] = None) -> "Record":
        """Build a temporary-empty (this-round skip evidence) receipt."""
        return cls(source, seq, EMPTY, None, origin_round, False)

    @classmethod
    def end(cls, source: str, seq: int) -> "Record":
        """Build a true-end receipt."""
        return cls(source, seq, END)

    @property
    def fingerprint(self) -> str:
        """Content identity used to detect same-sequence divergence."""
        value_text = json.dumps(
            self.value, sort_keys=True, default=repr, ensure_ascii=False)
        origin = self.origin_round if self.origin_round is not None else "-"
        late = 1 if self.supplement else 0
        return f"{self.kind}|{value_text}|{origin}|{late}"


@dataclass(frozen=True)
class Cargo:
    """A genuine piece of cargo listed in a :class:`RoundReport`."""

    source: str
    seq: int
    value: Any
    origin_round: Optional[int] = None

    @classmethod
    def from_record(cls, record: Record) -> "Cargo":
        return cls(
            record.source, record.seq, record.value, record.origin_round)


@dataclass(frozen=True)
class SkipEvidence:
    """Evidence that a source was temporarily empty in one round."""

    source: str
    seq: int
    round: int


@dataclass(frozen=True)
class SourceExit:
    """Evidence that a source emitted its terminal ``end`` receipt."""

    source: str
    seq: int
    round: int


@dataclass(frozen=True)
class RoundReport:
    """The immutable report for one scheduling round.

    ``items`` are the cargo actually seen in visit (registration) order;
    ``pending`` lists sources that supplied a temporary-empty receipt and
    therefore still owe deliveries; ``exited`` lists sources that supplied
    an ``end`` receipt and leave later rounds.
    """

    round: int
    items: tuple[Cargo, ...] = ()
    skips: tuple[SkipEvidence, ...] = ()
    exits: tuple[SourceExit, ...] = ()

    @property
    def pending(self) -> tuple[str, ...]:
        return tuple(skip.source for skip in self.skips)

    @property
    def exited(self) -> tuple[str, ...]:
        return tuple(exit_.source for exit_ in self.exits)

    def values(self) -> list[Any]:
        """Return the cargo values in report order."""
        return [cargo.value for cargo in self.items]


@dataclass(frozen=True)
class SupplementReceipt:
    """A separate receipt (回单) for a late补交 against an old round."""

    receipt_id: str
    origin_round: int
    source: str
    seq: int
    value: Any
    issued_round: int

    @staticmethod
    def make_id(origin_round: int, source: str, seq: int) -> str:
        return f"supplement-r{origin_round}-{source}-{seq}"


@dataclass(frozen=True)
class SeqConflict:
    """A reopened record reuses a signed sequence with different content.

    The offending source is suspended; its conflict is held here while the
    remaining sources continue to completion.
    """

    source: str
    seq: int
    round: int
    committed_fingerprint: str
    incoming_fingerprint: str
    committed_value: Any
    incoming_value: Any
    reopen_after: Optional[int] = None
    state: str = STATE_SUSPENDED


@dataclass(frozen=True)
class Redelivery:
    """A repeated delivery of an already signed ``(source, seq)`` record."""

    source: str
    seq: int
    value: Any


@dataclass(frozen=True)
class SignedRecord:
    """The committed content fingerprint for one ``(source, seq)``."""

    fingerprint: str
    value: Any
    kind: str


def signed_key(source: str, seq: int) -> str:
    """Encoding of the stable record identity key."""
    return f"{source}\x1f{seq}"


@dataclass
class Checkpoint:
    """Durable receiver position and ledger of published outcomes.

    The checkpoint is the recovery boundary: ``confirmed_seq`` is the last
    receive sequence accounted for per source, ``signed`` records the
    committed content of every accepted sequence, ``reports`` holds the
    immutable round reports, and the remaining lists hold receipts,
    conflicts and redelivery notices.
    """

    next_round: int = 1
    confirmed_seq: dict[str, int] = field(default_factory=dict)
    signed: dict[str, SignedRecord] = field(default_factory=dict)
    reports: dict[int, RoundReport] = field(default_factory=dict)
    receipts: list[SupplementReceipt] = field(default_factory=list)
    conflicts: list[SeqConflict] = field(default_factory=list)
    redeliveries: list[Redelivery] = field(default_factory=list)
    suspended: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": _CHECKPOINT_VERSION,
            "next_round": self.next_round,
            "confirmed_seq": dict(self.confirmed_seq),
            "signed": {
                key: {
                    "fingerprint": signed.fingerprint,
                    "value": signed.value,
                    "kind": signed.kind,
                }
                for key, signed in self.signed.items()
            },
            "reports": {
                str(round_number): {
                    "round": report.round,
                    "items": [cargo.__dict__ for cargo in report.items],
                    "skips": [skip.__dict__ for skip in report.skips],
                    "exits": [exit_.__dict__ for exit_ in report.exits],
                }
                for round_number, report in self.reports.items()
            },
            "receipts": [receipt.__dict__ for receipt in self.receipts],
            "conflicts": [conflict.__dict__ for conflict in self.conflicts],
            "redeliveries": [
                redelivery.__dict__ for redelivery in self.redeliveries
            ],
            "suspended": list(self.suspended),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Checkpoint":
        version = data.get("version") if isinstance(data, dict) else None
        if not isinstance(data, dict) or version != _CHECKPOINT_VERSION:
            raise CheckpointError("unsupported or missing checkpoint version")
        try:
            return cls(
                next_round=int(data["next_round"]),
                confirmed_seq={
                    str(source): int(seq)
                    for source, seq in data.get("confirmed_seq", {}).items()
                },
                signed={
                    str(key): SignedRecord(
                        fingerprint=str(entry["fingerprint"]),
                        value=entry.get("value"),
                        kind=str(entry.get("kind", ITEM)),
                    )
                    for key, entry in data.get("signed", {}).items()
                },
                reports={
                    int(round_number): RoundReport(
                        round=int(body["round"]),
                        items=tuple(
                            Cargo(**entry) for entry in body.get("items", [])),
                        skips=tuple(
                            SkipEvidence(**entry)
                            for entry in body.get("skips", [])),
                        exits=tuple(
                            SourceExit(**entry)
                            for entry in body.get("exits", [])),
                    )
                    for round_number, body in data.get("reports", {}).items()
                },
                receipts=[
                    SupplementReceipt(**entry)
                    for entry in data.get("receipts", [])
                ],
                conflicts=[
                    SeqConflict(**entry)
                    for entry in data.get("conflicts", [])
                ],
                redeliveries=[
                    Redelivery(**entry)
                    for entry in data.get("redeliveries", [])
                ],
                suspended=[
                    str(source) for source in data.get("suspended", [])],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CheckpointError(
                f"corrupt checkpoint payload: {exc}") from exc


class CheckpointStore(Protocol):
    """Durable storage for :class:`Checkpoint` snapshots."""

    def load(self) -> Optional[Checkpoint]:
        """Return the last committed checkpoint, or ``None``."""

    def save(self, checkpoint: Checkpoint) -> None:
        """Atomically persist a checkpoint snapshot."""


class MemoryCheckpointStore:
    """In-memory checkpoint store with snapshot semantics.

    ``save`` copies the checkpoint data so a later mutation of the reader's
    live checkpoint cannot alter the committed snapshot; ``load`` returns a
    fresh reconstructed checkpoint.
    """

    def __init__(self) -> None:
        self._data: Optional[dict[str, Any]] = None
        self.save_count = 0

    def load(self) -> Optional[Checkpoint]:
        if self._data is None:
            return None
        return Checkpoint.from_dict(copy.deepcopy(self._data))

    def save(self, checkpoint: Checkpoint) -> None:
        self._data = checkpoint.to_dict()
        self.save_count += 1


class JsonCheckpointStore:
    """File-backed checkpoint store writing JSON via atomic replace."""

    def __init__(self, path: os.PathLike[str] | str) -> None:
        self.path = os.fspath(path)

    def load(self) -> Optional[Checkpoint]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            raise CheckpointError(
                f"cannot load checkpoint from {self.path!r}") from exc
        return Checkpoint.from_dict(data)

    def save(self, checkpoint: Checkpoint) -> None:
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        temporary = f"{self.path}.tmp-{os.getpid()}"
        payload = json.dumps(
            checkpoint.to_dict(), ensure_ascii=False, indent=2, default=repr)
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError as exc:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise CheckpointError(
                f"cannot save checkpoint to {self.path!r}") from exc


class SourceLog(Protocol):
    """Reopenable per-source log keyed by monotonic receive sequence."""

    def reopen(self, after: Optional[int] = None) -> Iterator[Record]:
        """Replay committed records with ``seq > after``.

        ``after=None`` replays the whole log.  Implementations record the
        requested position so tests can verify the actual reopen point.
        """


class SupplySource(Protocol):
    """A supply box: one single-pass live iterator plus a reopenable log."""

    id: str
    log: SourceLog

    def __iter__(self) -> Iterator[Record]:
        """Return the single-pass live record iterator."""


class InMemorySourceLog:
    """Append-only in-memory :class:`SourceLog` with position recording."""

    def __init__(self, records: Optional[list[Record]] = None) -> None:
        self._records: list[Record] = (
            records if records is not None else [])
        self.reopen_positions: list[Optional[int]] = []

    def add(self, record: Record) -> Record:
        self._records.append(record)
        return record

    def reopen(self, after: Optional[int] = None) -> Iterator[Record]:
        self.reopen_positions.append(after)
        return self._replay(after)

    def _replay(self, after: Optional[int]) -> Iterator[Record]:
        for record in self._records:
            if after is None or record.seq > after:
                yield record


class ListSupplySource:
    """Concrete :class:`SupplySource` backed by an explicit record list."""

    def __init__(self, source_id: str,
                 records: Optional[list[Record]] = None) -> None:
        self.id = source_id
        self.records: list[Record] = list(records or [])
        self.log = InMemorySourceLog(self.records)

    def add(self, record: Record) -> Record:
        self.records.append(record)
        return record

    def __iter__(self) -> Iterator[Record]:
        return iter(self.records)


@dataclass
class _SourceState:
    source: SupplySource
    status: str = STATE_ACTIVE
    live_iter: Optional[Iterator[Record]] = None
    recovered: Optional[Record] = None


@dataclass
class _Outcome:
    effect: Any
    record: Record


class _RoundBuilder:
    def __init__(self, round_number: int,
                 signed: dict[str, SignedRecord]) -> None:
        self.round_no = round_number
        self.signed = signed
        self.cargo: list[Cargo] = []
        self.skips: list[SkipEvidence] = []
        self.exits: list[SourceExit] = []
        self.outcomes: list[_Outcome] = []

    def add(self, outcome: _Outcome) -> None:
        effect = outcome.effect
        self.outcomes.append(outcome)
        if isinstance(effect, Cargo):
            self.cargo.append(effect)
        elif isinstance(effect, SkipEvidence):
            self.skips.append(effect)
        elif isinstance(effect, SourceExit):
            self.exits.append(effect)


class RecoverableRoundReader:
    """Recoverable round-robin entry point for registered supply sources.

    Build one reader per receiver generation.  A fresh reader consumes the
    sources' single-pass iterators round by round;
    :meth:`recover` builds a restarted reader that reopens every source log
    at the last committed checkpoint position before publishing the
    in-flight round.  Use :meth:`run_round` for one round, :meth:`run` for
    all rounds until every non-suspended source has ended, or iterate the
    reader to yield :class:`RoundReport` objects lazily.

    ``on_visit`` is an optional callback
    ``(round_number, source_id, record)`` invoked after each source visit;
    raising from it simulates a mid-round receiver failure.
    """

    def __init__(self,
                 sources: Any,
                 store: Optional[CheckpointStore] = None,
                 *,
                 checkpoint: Optional[Checkpoint] = None,
                 mode: str = "auto",
                 on_visit: Optional[Any] = None) -> None:
        source_tuple = tuple(sources)
        source_ids = [source.id for source in source_tuple]
        if len(set(source_ids)) != len(source_ids):
            raise ValueError("source ids must be unique")
        self.sources: tuple[SupplySource, ...] = source_tuple
        self.store = store
        self.on_visit = on_visit

        if checkpoint is not None:
            self.checkpoint = checkpoint
            self.mode = "log" if mode == "auto" else mode
        elif store is not None:
            loaded = store.load()
            if loaded is not None:
                self.checkpoint = loaded
                self.mode = "log" if mode == "auto" else mode
            else:
                self.checkpoint = Checkpoint()
                self.mode = "live" if mode == "auto" else mode
        else:
            self.checkpoint = Checkpoint()
            self.mode = "live" if mode == "auto" else mode

        if self.mode not in ("live", "log"):
            raise ValueError("mode must be 'auto', 'live' or 'log'")
        self._states: dict[str, _SourceState] = {
            source.id: _SourceState(source) for source in self.sources
        }
        self._builder: Optional[_RoundBuilder] = None
        self._visited: set[str] = set()

    @classmethod
    def fresh(cls, sources: Any, store: Optional[CheckpointStore] = None, *,
              on_visit: Optional[Any] = None) -> "RecoverableRoundReader":
        """Create a reader that reads the single-pass live iterators."""
        return cls(sources, store=store, mode="live", on_visit=on_visit)

    @classmethod
    def recover(cls, sources: Any, store: CheckpointStore, *,
                on_visit: Optional[Any] = None,
                resync: bool = True) -> "RecoverableRoundReader":
        """Create a restarted reader and reopen logs at committed positions.

        When ``resync`` is true (the default), every active source log is
        reopened once at its ``confirmed_seq`` position and the next
        unconfirmed record is staged for the upcoming round.
        """
        reader = cls(sources, store=store, mode="log", on_visit=on_visit)
        if resync:
            reader.resync()
        return reader

    @property
    def reports(self) -> tuple[RoundReport, ...]:
        return tuple(
            self.checkpoint.reports[number]
            for number in sorted(self.checkpoint.reports))

    @property
    def receipts(self) -> tuple[SupplementReceipt, ...]:
        return tuple(self.checkpoint.receipts)

    @property
    def conflicts(self) -> tuple[SeqConflict, ...]:
        return tuple(self.checkpoint.conflicts)

    @property
    def redeliveries(self) -> tuple[Redelivery, ...]:
        return tuple(self.checkpoint.redeliveries)

    def source_status(self, source_id: str) -> str:
        return self._states[source_id].status

    def resync(self) -> "RecoverableRoundReader":
        """Reopen each active source log at its committed position."""
        if self.mode != "log":
            raise RecoverableInterleaveError(
                "resync is only available in log recovery mode")
        for source in self.sources:
            state = self._states[source.id]
            if state.status != STATE_ACTIVE:
                continue
            after = self.checkpoint.confirmed_seq.get(source.id, 0)
            replay = source.log.reopen(after)
            try:
                record = next(replay)
            except StopIteration:
                state.recovered = None
                continue
            state.recovered = record
        return self

    def begin_round(self) -> int:
        """Open the next round for stepwise driving."""
        if self._builder is not None:
            raise RecoverableInterleaveError(
                "a round is already open; call finish_round first")
        self._builder = _RoundBuilder(
            self.checkpoint.next_round, dict(self.checkpoint.signed))
        self._visited = set()
        return self._builder.round_no

    def visit(self, source_id: Optional[str] = None) -> Any:
        """Read one source visit in the open round and classify its record.

        With ``source_id=None`` the next still-unvisited active source in
        registration order is used, mirroring ``interleave``'s cycle order.
        Returns the classified effect (``Cargo``, ``SkipEvidence``,
        ``SourceExit``, ``SupplementReceipt``, ``Redelivery`` or
        ``SeqConflict``).
        """
        builder = self._require_builder()
        if source_id is None:
            for source in self.sources:
                if (source.id not in self._visited
                        and self._states[source.id].status == STATE_ACTIVE):
                    source_id = source.id
                    break
            else:
                raise RecoverableInterleaveError(
                    "no active source remains to visit in this round")
        source = self._source_by_id(source_id)
        state = self._states[source.id]
        if state.status != STATE_ACTIVE:
            raise RecoverableInterleaveError(
                f"source {source.id!r} is {state.status} "
                "and cannot be visited")
        self._visited.add(source.id)
        record = self._take_record(source, state)
        if self.on_visit is not None:
            self.on_visit(builder.round_no, source.id, record)
        effect = self._classify(record, builder.round_no, builder.signed)
        builder.add(_Outcome(effect, record))
        if isinstance(
                effect,
                (Cargo, SkipEvidence, SourceExit, SupplementReceipt)):
            builder.signed[signed_key(record.source, record.seq)] = (
                SignedRecord(record.fingerprint, record.value, record.kind))
        return effect

    def finish_round(self) -> RoundReport:
        """Publish the open round report and commit the checkpoint."""
        builder = self._require_builder()
        report = RoundReport(
            round=builder.round_no,
            items=tuple(builder.cargo),
            skips=tuple(builder.skips),
            exits=tuple(builder.exits),
        )
        for outcome in builder.outcomes:
            self._apply_outcome(outcome)
        self.checkpoint.reports[report.round] = report
        self.checkpoint.next_round = report.round + 1
        if self.store is not None:
            self.store.save(self.checkpoint)
        self._builder = None
        self._visited = set()
        return report

    def run_round(self) -> RoundReport:
        """Run one complete round over all active sources in order."""
        self.begin_round()
        for source in self.sources:
            if self._states[source.id].status == STATE_ACTIVE:
                self.visit(source.id)
        return self.finish_round()

    def run(self, max_rounds: Optional[int] = None) -> list[RoundReport]:
        """Run rounds until every source has ended or been suspended."""
        reports: list[RoundReport] = []
        while self._has_active():
            reports.append(self.run_round())
            if max_rounds is not None and len(reports) >= max_rounds:
                break
        return reports

    def rounds(
        self, max_rounds: Optional[int] = None
    ) -> Iterator[RoundReport]:
        """Lazily yield :class:`RoundReport` objects round by round."""
        produced = 0
        while self._has_active():
            yield self.run_round()
            produced += 1
            if max_rounds is not None and produced >= max_rounds:
                return

    def ingest(self, record: Record) -> Any:
        """Submit an out-of-band arrival (redelivery/late notice/conflict).

        Ordinary round cargo is consumed through :meth:`run_round`; this
        entry applies the same identity and conflict rules to a message
        pushed between rounds and commits its durable outcome immediately.
        """
        if self._builder is not None:
            raise RecoverableInterleaveError(
                "cannot ingest while a round is open")
        effect = self._classify(
            record, self.checkpoint.next_round, self.checkpoint.signed)
        self._apply_outcome(_Outcome(effect, record))
        if self.store is not None:
            self.store.save(self.checkpoint)
        return effect

    def __iter__(self) -> Iterator[RoundReport]:
        return self.rounds()

    def _require_builder(self) -> _RoundBuilder:
        if self._builder is None:
            raise RecoverableInterleaveError(
                "no round is open; call begin_round or run_round first")
        return self._builder

    def _source_by_id(self, source_id: str) -> SupplySource:
        try:
            return next(
                source for source in self.sources if source.id == source_id)
        except StopIteration as exc:
            raise KeyError(f"unknown source id: {source_id!r}") from exc

    def _has_active(self) -> bool:
        return any(
            state.status == STATE_ACTIVE for state in self._states.values())

    def _take_record(
        self, source: SupplySource, state: _SourceState
    ) -> Record:
        if state.recovered is not None:
            record = state.recovered
            state.recovered = None
            return record
        if self.mode == "live":
            if state.live_iter is None:
                state.live_iter = iter(source)
            try:
                return next(state.live_iter)
            except StopIteration as exc:
                raise SourceProtocolError(
                    f"source {source.id!r} exhausted its single-pass "
                    "iterator without an 'end' receipt") from exc
        after = self.checkpoint.confirmed_seq.get(source.id, 0)
        replay = source.log.reopen(after)
        try:
            return next(replay)
        except StopIteration as exc:
            raise SourceProtocolError(
                f"source {source.id!r} has no committed record after "
                f"sequence {after}") from exc

    def _classify(self, record: Record, round_number: int,
                  signed: dict[str, SignedRecord]) -> Any:
        key = signed_key(record.source, record.seq)
        committed = signed.get(key)
        if committed is not None:
            if committed.fingerprint == record.fingerprint:
                return Redelivery(record.source, record.seq, record.value)
            return SeqConflict(
                source=record.source,
                seq=record.seq,
                round=round_number,
                committed_fingerprint=committed.fingerprint,
                incoming_fingerprint=record.fingerprint,
                committed_value=committed.value,
                incoming_value=record.value,
            )
        if record.kind == EMPTY:
            return SkipEvidence(record.source, record.seq, round_number)
        if record.kind == END:
            return SourceExit(record.source, record.seq, round_number)
        origin_round = record.origin_round
        is_late = record.supplement or (
            origin_round is not None and origin_round < round_number)
        if is_late:
            if origin_round is None:
                origin_round = round_number - 1
            receipt_id = SupplementReceipt.make_id(
                origin_round, record.source, record.seq)
            return SupplementReceipt(
                receipt_id=receipt_id,
                origin_round=origin_round,
                source=record.source,
                seq=record.seq,
                value=record.value,
                issued_round=round_number,
            )
        return Cargo.from_record(record)

    def _apply_outcome(self, outcome: _Outcome) -> None:
        effect = outcome.effect
        record = outcome.record
        checkpoint = self.checkpoint
        key = signed_key(record.source, record.seq)
        if isinstance(effect, SupplementReceipt):
            if not any(
                    receipt.receipt_id == effect.receipt_id
                    for receipt in checkpoint.receipts):
                checkpoint.receipts.append(effect)
            checkpoint.signed[key] = SignedRecord(
                record.fingerprint, record.value, record.kind)
            checkpoint.confirmed_seq[record.source] = max(
                checkpoint.confirmed_seq.get(record.source, 0), record.seq)
        elif isinstance(effect, (Cargo, SkipEvidence, SourceExit)):
            checkpoint.signed[key] = SignedRecord(
                record.fingerprint, record.value, record.kind)
            checkpoint.confirmed_seq[record.source] = max(
                checkpoint.confirmed_seq.get(record.source, 0), record.seq)
        elif isinstance(effect, Redelivery):
            checkpoint.redeliveries.append(effect)
        elif isinstance(effect, SeqConflict):
            checkpoint.conflicts.append(effect)
            if record.source not in checkpoint.suspended:
                checkpoint.suspended.append(record.source)
            self._states[record.source].status = STATE_SUSPENDED
        if isinstance(effect, SourceExit):
            self._states[record.source].status = STATE_ENDED
        elif isinstance(effect, SeqConflict):
            self._states[record.source].status = STATE_SUSPENDED


RoundReader = RecoverableRoundReader
RecoverableInterleaver = RecoverableRoundReader


def round_read(sources: Any,
               store: Optional[CheckpointStore] = None,
               *,
               recover: bool = False,
               on_visit: Optional[Any] = None) -> RecoverableRoundReader:
    """Return a recoverable round-read entry for ``sources``.

    By default a fresh live reader is returned.  With ``recover=True`` the
    reader loads ``store`` and resyncs every source log at its committed
    positions.
    """
    if recover:
        if store is None:
            raise ValueError("recovery requires a CheckpointStore")
        return RecoverableRoundReader.recover(
            sources, store, on_visit=on_visit)
    return RecoverableRoundReader.fresh(sources, store, on_visit=on_visit)


def recoverable_interleave(sources: Any,
                           store: Optional[CheckpointStore] = None,
                           *,
                           on_visit: Optional[Any] = None
                           ) -> RecoverableRoundReader:
    """Entry point mirroring :func:`toolz.interleave` with recovery.

    With no committed checkpoint the reader consumes the single-pass
    iterators in registration order.  When ``store`` already holds a
    checkpoint the reader resumes in log mode and reopens source logs at
    the committed positions.
    """
    return RecoverableRoundReader(
        sources, store=store, mode="auto", on_visit=on_visit)


interleave_recoverable = recoverable_interleave
