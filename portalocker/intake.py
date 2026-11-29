"""Recoverable, local-disk intake of originals submitted by work order.

The supplier publishes originals by renaming, hard linking or swapping in a
new file; it never rewrites an already visible original in place. This module
turns that convention into a small two-phase protocol for collectors and the
warehouse side of an intake pipeline:

- a collector opens a work order against a source path with
  `Intake.begin` (or `IntakeTicket.begin`). The source is read once through
  an open descriptor, its file identity (device and inode) is recorded, and
  its bytes are staged durably under the intake root. Nothing is visible to
  the warehouse yet.
- `IntakeTicket.submit` publishes the staged bytes and one formal
  `Receipt`. Publication is a hard-link/rename into the object store followed
  by the receipt file, so a warehouse query sees either nothing or a
  complete original plus its receipt.
- `IntakeTicket.status` reports the durable state, `cancel` records a
  cancellation tombstone, and `retry` resumes a ticket left behind by a
  crashed process. Retrying a ticket whose receipt is already visible
  returns that same receipt.

Receipts are keyed by file identity, not by path or content. Two tickets
that receive the same inode - including two hard links to one original -
therefore share one formal receipt, while a byte-identical file swapped in
under the same name has a new inode and is received separately.

All state lives in one directory on the local filesystem. Short critical
sections are serialized with `portalocker.Lock`; sources are never locked or
rewritten, so a paused collector cannot block another ticket that reads a
hard link to the same original.

Example:
    >>> import pathlib
    >>> import portalocker
    >>> intake = portalocker.Intake('intake-root')
    >>> _ = pathlib.Path('incoming.csv').write_bytes(b'original bytes')
    >>> ticket = intake.begin('incoming.csv', work_order='A17')
    >>> receipt = ticket.submit()
    >>> received = intake.fetch(receipt.receipt_id)
    >>> received.receipt.work_order, received.content
    ('A17', b'original bytes')
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import enum
import hashlib
import json
import os
import pathlib
import re
import typing

from .types import Filename
from .utils import Lock

__all__ = [
    'Intake',
    'IntakeError',
    'IntakeTicket',
    'Receipt',
    'ReceivedFile',
    'TicketCancelled',
    'TicketConflict',
    'TicketState',
    'TicketStatus',
    'UnknownReceipt',
    'UnknownTicket',
]

_SCHEMA = 1
_WORK_ORDER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$')
_COPY_CHUNK = 1024 * 1024


class IntakeError(Exception):
    """Base class for intake failures other than locking failures."""


class UnknownTicket(IntakeError):  # noqa: N818
    """Raised when a work order has no durable record in this intake."""


class UnknownReceipt(IntakeError):  # noqa: N818
    """Raised when a receipt identifier does not name a formal receipt."""


class TicketConflict(IntakeError):  # noqa: N818
    """Raised when a work order is reused for a different file identity.

    A ticket that already staged or received one original must be retried
    with that original. Receiving a different inode requires a new work
    order, which is exactly what keeps a same-name swapped file separate.
    """


class TicketState(enum.Enum):
    """Durable state of a work order."""

    PENDING = 'pending'
    """The ticket exists but no complete source is staged yet."""

    STAGED = 'staged'
    """The original is read and durable, but no formal receipt exists."""

    RECEIVED = 'received'
    """A formal receipt exists for the original."""

    CANCELLED = 'cancelled'
    """The ticket was cancelled and can never publish a receipt."""


@dataclasses.dataclass(frozen=True)
class Receipt:
    """A formal statement that one original was received.

    Attributes:
        receipt_id: Stable identifier derived from the file identity.
        work_order: The work order that created the receipt.
        work_orders: Every work order linked to this receipt, in the order
            they were first observed.
        device: Device number of the received inode.
        inode: Inode number of the received inode.
        size: Number of received bytes.
        sha256: Lowercase hexadecimal SHA-256 of the received bytes.
        created_at: UTC creation time in ISO-8601 form.
    """

    receipt_id: str
    work_order: str
    work_orders: tuple[str, ...]
    device: int
    inode: int
    size: int
    sha256: str
    created_at: str

    @property
    def identity(self) -> tuple[int, int]:
        """Return the ``(device, inode)`` pair this receipt names."""
        return self.device, self.inode

    @property
    def cancelled(self) -> bool:
        """Return `False`; a formal receipt is never cancelled.

        Present so a `Receipt` and a `TicketStatus` can answer the same
        cancellation question without an ``is None`` check first.
        """
        return False

    def to_json(self) -> dict[str, typing.Any]:
        """Return a JSON-serializable representation of this receipt."""
        return {
            'schema': _SCHEMA,
            'receipt_id': self.receipt_id,
            'work_order': self.work_order,
            'work_orders': list(self.work_orders),
            'device': self.device,
            'inode': self.inode,
            'size': self.size,
            'sha256': self.sha256,
            'created_at': self.created_at,
        }

    @classmethod
    def from_json(cls, data: typing.Mapping[str, typing.Any]) -> Receipt:
        """Build a receipt from its stored JSON representation.

        Args:
            data: A mapping previously produced by `Receipt.to_json`.

        Returns:
            The decoded receipt.

        Raises:
            IntakeError: A required field is missing or has the wrong type.
        """
        try:
            work_orders = tuple(
                str(item) for item in data.get('work_orders', ())
            )
            receipt = cls(
                receipt_id=str(data['receipt_id']),
                work_order=str(data['work_order']),
                work_orders=work_orders,
                device=int(data['device']),
                inode=int(data['inode']),
                size=int(data['size']),
                sha256=str(data['sha256']),
                created_at=str(data['created_at']),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise IntakeError(f'invalid receipt record: {error}') from error
        return receipt


@dataclasses.dataclass(frozen=True)
class ReceivedFile:
    """The complete bytes of a received original and its formal receipt."""

    content: bytes
    receipt: Receipt

    @property
    def data(self) -> bytes:
        """Alias for `content`."""
        return self.content

    @property
    def receipt_id(self) -> str:
        """Return the identifier of the accompanying receipt."""
        return self.receipt.receipt_id

    @property
    def work_order(self) -> str:
        """Return the work order that created the receipt."""
        return self.receipt.work_order


@dataclasses.dataclass(frozen=True)
class TicketStatus:
    """The durable state of one work order, as observed by a query."""

    work_order: str
    state: TicketState
    receipt: Receipt | None
    device: int | None
    inode: int | None
    source: str | None
    staged: bool

    @property
    def cancelled(self) -> bool:
        """Return whether the work order has a cancellation tombstone."""
        return self.state is TicketState.CANCELLED

    @property
    def received(self) -> bool:
        """Return whether a formal receipt exists for the work order."""
        return self.state is TicketState.RECEIVED

    @property
    def pending(self) -> bool:
        """Return whether the work order has not reached a final state."""
        return self.state in (TicketState.PENDING, TicketState.STAGED)


@dataclasses.dataclass
class _TicketRecord:
    work_order: str
    state: TicketState
    source: str | None = None
    device: int | None = None
    inode: int | None = None
    size: int | None = None
    sha256: str | None = None
    receipt_id: str | None = None
    created_at: str = ''
    updated_at: str = ''
    cancelled_at: str | None = None

    @property
    def identity(self) -> tuple[int, int] | None:
        """Return the recorded identity, or `None` before staging."""
        if self.device is None or self.inode is None:
            return None
        return self.device, self.inode

    def to_json(self) -> dict[str, typing.Any]:
        """Return a JSON-serializable representation of this record."""
        return {
            'schema': _SCHEMA,
            'work_order': self.work_order,
            'state': self.state.value,
            'source': self.source,
            'device': self.device,
            'inode': self.inode,
            'size': self.size,
            'sha256': self.sha256,
            'receipt_id': self.receipt_id,
            'created_at': self.created_at,
            'updated_at': self.updated_at,
            'cancelled_at': self.cancelled_at,
        }

    @classmethod
    def from_json(
        cls,
        data: typing.Mapping[str, typing.Any],
    ) -> _TicketRecord:
        """Build a ticket record from stored JSON.

        Args:
            data: A mapping previously produced by `to_json`.

        Returns:
            The decoded record.

        Raises:
            IntakeError: The record is malformed.
        """
        try:
            record = cls(
                work_order=str(data['work_order']),
                state=TicketState(str(data['state'])),
                source=(
                    None if data.get('source') is None else str(data['source'])
                ),
                device=(
                    None if data.get('device') is None else int(data['device'])
                ),
                inode=(
                    None if data.get('inode') is None else int(data['inode'])
                ),
                size=(None if data.get('size') is None else int(data['size'])),
                sha256=(
                    None if data.get('sha256') is None else str(data['sha256'])
                ),
                receipt_id=(
                    None
                    if data.get('receipt_id') is None
                    else str(data['receipt_id'])
                ),
                created_at=str(data.get('created_at', '')),
                updated_at=str(data.get('updated_at', '')),
                cancelled_at=(
                    None
                    if data.get('cancelled_at') is None
                    else str(data['cancelled_at'])
                ),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise IntakeError(f'invalid ticket record: {error}') from error
        return record


@dataclasses.dataclass(frozen=True)
class _StagedSource:
    path: pathlib.Path
    source: str
    device: int
    inode: int
    size: int
    sha256: str

    def to_json(self) -> dict[str, typing.Any]:
        """Return a JSON-serializable representation of this stage."""
        return {
            'schema': _SCHEMA,
            'source': self.source,
            'device': self.device,
            'inode': self.inode,
            'size': self.size,
            'sha256': self.sha256,
        }


class Intake:
    """A durable local store for work-order submissions and receipts.

    The store owns a directory tree with tickets, staged bytes, received
    objects and receipts. It is safe to use from several processes sharing
    one filesystem. Every metadata transition is written through a
    temporary file, synchronized, and published with an atomic rename or
    hard link; byte publication happens before the receipt that makes it
    visible to `fetch` and `result`.

    Attributes:
        root: Absolute path of the intake directory.
        timeout: Seconds a metadata lock waits for another process.
    """

    def __init__(
        self,
        root: Filename,
        *,
        timeout: float | None = None,
    ) -> None:
        """Create (or reopen) an intake rooted at `root`.

        Args:
            root: Directory holding all intake state. It is created when it
                does not exist.
            timeout: Lock timeout, in seconds. `None` uses
                `portalocker.utils.DEFAULT_TIMEOUT`.
        """
        self.root = pathlib.Path(root).absolute()
        self.timeout = timeout
        self._tickets = self.root / 'tickets'
        self._staging = self.root / 'staging'
        self._objects = self.root / 'objects'
        self._receipts = self.root / 'receipts'
        self._locks = self.root / 'locks'
        self._temporary = self.root / 'tmp'
        for directory in (
            self.root,
            self._tickets,
            self._staging,
            self._objects,
            self._receipts,
            self._locks,
            self._temporary,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def __repr__(self) -> str:
        """Return a concise representation naming the intake root."""
        return f'{type(self).__name__}({str(self.root)!r})'

    def allocate(self) -> str:
        """Allocate a new independent work-order number.

        The counter is advanced under a store-wide lock and made durable
        before the number is returned, so two scans cannot receive the same
        number and a restart does not reuse an older one.

        Returns:
            A filename-safe work-order number, for example ``WO-000001``.
        """
        counter_path = self.root / 'allocate.seq'
        with self._lock('allocate'):
            try:
                current = int(counter_path.read_text(encoding='ascii'))
            except (FileNotFoundError, ValueError):
                current = 0
            current += 1
            self._write_text(counter_path, f'{current}\n', replace=True)
        return f'WO-{current:06d}'

    def new_work_order(self) -> str:
        """Allocate an independent work-order number.

        Alias for `allocate`; the name spells out what the number is for.

        Returns:
            A fresh filename-safe work-order number.
        """
        return self.allocate()

    def begin(
        self,
        source: Filename,
        *,
        work_order: str | None = None,
    ) -> IntakeTicket:
        """Read `source` and stage it under a work order.

        When `work_order` is omitted a fresh number is allocated with
        `allocate`. When it names an existing ticket, that ticket's original
        is reused: a restart with the same number and the same inode neither
        re-reads the source nor changes the staged identity. A cancelled or
        already received ticket is returned without touching `source`.

        Args:
            source: Original to read. The file is opened once and read
                through that descriptor, so a concurrent rename or swap of
                the path cannot splice two files together.
            work_order: Existing or new work-order number. It must be
                filename-safe: letters, digits, dot, underscore, colon,
                at-sign, plus or hyphen, starting with a letter or digit.

        Returns:
            The ticket, in `TicketState.STAGED`, `RECEIVED` or
            `TicketState.CANCELLED` state.

        Raises:
            TicketConflict: The work order already names a different inode.
            OSError: The source cannot be opened or read.
        """
        number = self.allocate() if work_order is None else work_order
        return IntakeTicket(self, number).begin(source)

    def scan(
        self,
        source: Filename,
        *,
        work_order: str | None = None,
    ) -> IntakeTicket:
        """Register one scan result and stage its original.

        Alias for `begin`, named from the collector's side of the pipeline.
        A fresh work order is allocated unless `work_order` names the
        number a restarted scan must keep.

        Args:
            source: Original found by the scan.
            work_order: Existing number to resume, or `None` to allocate.

        Returns:
            The staged ticket.
        """
        return self.begin(source, work_order=work_order)

    def ticket(self, work_order: str) -> IntakeTicket:
        """Return a ticket handle for an existing or future work order.

        No state is created until the ticket is staged or cancelled.

        Args:
            work_order: Work-order number to address.

        Returns:
            A lightweight `IntakeTicket` handle.
        """
        return IntakeTicket(self, work_order)

    def open_ticket(self, work_order: str) -> IntakeTicket:
        """Return a ticket handle for `work_order`.

        Alias for `ticket`.

        Args:
            work_order: Work-order number to address.

        Returns:
            A lightweight `IntakeTicket` handle.
        """
        return self.ticket(work_order)

    def submit(
        self,
        work_order: str,
        source: Filename | None = None,
    ) -> Receipt:
        """Submit `source` under `work_order` and return its receipt.

        This is `begin` followed by `IntakeTicket.submit`, with one
        recovery wrinkle: when the ticket already has durable staged bytes,
        `source` may be omitted and the staged original is published.

        Args:
            work_order: Work-order number.
            source: Original to stage when the ticket has no staged bytes.

        Returns:
            The formal receipt, either newly published or the existing one
            for the same original.

        Raises:
            TicketCancelled: The work order has a cancellation tombstone.
            UnknownTicket: No staged bytes exist and no `source` was given.
        """
        ticket = IntakeTicket(self, work_order)
        return ticket.submit(source)

    def receive(
        self,
        work_order: str,
        source: Filename | None = None,
    ) -> Receipt:
        """Receive `source` under `work_order`.

        Alias for `submit`, named from the collector's point of view.

        Args:
            work_order: Work-order number.
            source: Original to read when nothing is staged yet.

        Returns:
            The formal receipt.
        """
        return self.submit(work_order, source)

    def retry(
        self,
        work_order: str,
        source: Filename | None = None,
    ) -> Receipt:
        """Resume a ticket after a process exited mid-submission.

        Query the ticket first with `status`; then call this to complete a
        staged submission or to recover a receipt that was already published
        before the collector observed it.

        Args:
            work_order: Work-order number to resume.
            source: Fallback source when the original was never fully
                staged, or when its staging file is missing.

        Returns:
            The ticket's formal receipt.

        Raises:
            TicketCancelled: The work order was cancelled.
            UnknownTicket: The ticket is unknown and no source was given.
        """
        ticket = IntakeTicket(self, work_order)
        return ticket.retry(source)

    def status(self, work_order: str) -> TicketStatus:
        """Return the durable state of `work_order`.

        Args:
            work_order: Work-order number to query.

        Returns:
            The current status. A receipt found by file identity is
            reported even when a crash left the ticket's own state one
            transition behind.

        Raises:
            UnknownTicket: No record exists for the work order.
        """
        return IntakeTicket(self, work_order).status()

    def cancel(self, work_order: str) -> TicketStatus:
        """Cancel a work order and return the durable cancellation status.

        Cancelling is idempotent. A ticket that already has a formal
        receipt is not cancelled: its receipt remains authoritative, and
        the returned status is `TicketState.RECEIVED`.

        Args:
            work_order: Work-order number to cancel.

        Returns:
            The status after the cancellation tombstone was synchronized.
        """
        return IntakeTicket(self, work_order).cancel()

    def receipt(self, receipt_id: str) -> Receipt:
        """Load one formal receipt by identifier.

        Args:
            receipt_id: Stem of the receipt file.

        Returns:
            The decoded receipt.

        Raises:
            UnknownReceipt: No formal receipt has that identifier.
            IntakeError: The receipt file is malformed.
        """
        if not receipt_id or '/' in receipt_id or '\\' in receipt_id:
            raise UnknownReceipt(f'invalid receipt id {receipt_id!r}')
        path = self._receipts / f'{receipt_id}.json'
        data = self._read_json(path)
        if data is None:
            raise UnknownReceipt(f'unknown receipt {receipt_id!r}')
        return Receipt.from_json(data)

    def fetch(self, receipt_id: str) -> ReceivedFile:
        """Return the complete bytes and receipt for one formal receipt.

        The argument is normally a receipt id, but a work-order number is
        accepted as well: when no receipt file has that name, the work
        order is resolved through `status` first. This keeps the warehouse
        side to one call whichever identifier it holds.

        Args:
            receipt_id: Receipt identifier to fetch.

        Returns:
            The received bytes together with their receipt. The object and
            receipt were published atomically, so the bytes are always the
            complete original that the receipt describes.

        Raises:
            UnknownReceipt: No formal receipt has that identifier.
            IntakeError: The receipt or its object is missing or corrupt.
        """
        try:
            receipt = self.receipt(receipt_id)
        except UnknownReceipt:
            if not _WORK_ORDER_RE.fullmatch(receipt_id):
                raise
            try:
                status = self.status(receipt_id)
            except UnknownTicket:
                raise UnknownReceipt(
                    f'unknown receipt {receipt_id!r}',
                ) from None
            if status.receipt is None:
                raise UnknownReceipt(
                    f'unknown receipt {receipt_id!r}',
                ) from None
            receipt = status.receipt
        content = self._object_path(receipt.receipt_id).read_bytes()
        if len(content) != receipt.size:
            raise IntakeError(
                f'receipt {receipt.receipt_id!r} has {receipt.size} bytes '
                f'but its object has {len(content)}',
            )
        if hashlib.sha256(content).hexdigest() != receipt.sha256:
            raise IntakeError(
                f'receipt {receipt.receipt_id!r} does not match its object',
            )
        return ReceivedFile(content=content, receipt=receipt)

    def fetch_work_order(self, work_order: str) -> ReceivedFile | None:
        """Return the received file for `work_order`, or `None`.

        Alias for `result`.

        Args:
            work_order: Work-order number to look up.

        Returns:
            The received bytes and receipt, or `None`.
        """
        return self.result(work_order)

    def result(self, work_order: str) -> ReceivedFile | None:
        """Return the received file for `work_order`, or `None`.

        This is the warehouse-side single query: a ticket that is pending,
        staged or cancelled yields `None`, while a received ticket yields
        the complete bytes plus its formal receipt.

        Args:
            work_order: Work-order number to look up.

        Returns:
            A `ReceivedFile`, or `None` when no formal receipt exists.

        Raises:
            UnknownTicket: No record exists for the work order.
        """
        status = self.status(work_order)
        if status.receipt is None:
            return None
        return self.fetch(status.receipt.receipt_id)

    def lookup(self, work_order: str) -> ReceivedFile | None:
        """Return the received file for `work_order`, or `None`.

        Alias for `result`.

        Args:
            work_order: Work-order number to look up.

        Returns:
            The received bytes and receipt, or `None`.
        """
        return self.result(work_order)

    def receipts(self) -> tuple[Receipt, ...]:
        """Return every formal receipt in creation order.

        Returns:
            All receipts currently published, sorted by creation time and
            identifier.
        """
        receipts: list[Receipt] = []
        for path in self._receipts.glob('*.json'):
            data = self._read_json(path)
            if data is not None:
                receipts.append(Receipt.from_json(data))
        receipts.sort(key=lambda item: (item.created_at, item.receipt_id))
        return tuple(receipts)

    def _read_record(self, work_order: str) -> _TicketRecord | None:
        """Return the durable record for `work_order`, if any."""
        data = self._read_json(self._ticket_path(work_order))
        return None if data is None else _TicketRecord.from_json(data)

    def _write_record(self, record: _TicketRecord) -> None:
        """Atomically publish `record`, replacing its previous version."""
        self._write_json(
            self._ticket_path(record.work_order),
            record.to_json(),
            replace=True,
        )

    def _load_receipt_for_identity(
        self,
        identity: tuple[int, int],
        *,
        sha256: str | None = None,
        size: int | None = None,
    ) -> Receipt | None:
        """Return the receipt for `identity`, when it has been published.

        Args:
            identity: ``(device, inode)`` pair naming the original.
            sha256: Digest the caller staged for that identity. Required:
                it is part of the receipt key, so the same inode number
                holding different bytes has a different receipt.
            size: Size the caller staged. Required, for the same reason.

        Returns:
            The matching receipt, or `None`.

        Raises:
            IntakeError: The stored receipt names another identity.
        """
        if sha256 is None or size is None:  # pragma: no cover - private guard
            raise IntakeError(
                'receipt lookup needs the staged digest and size',
            )
        receipt_id = _receipt_id(identity, size, sha256)
        data = self._read_json(self._receipts / f'{receipt_id}.json')
        if data is None:
            return None
        receipt = Receipt.from_json(data)
        if receipt.identity != identity:
            raise IntakeError(
                f'receipt {receipt_id!r} names {receipt.identity!r}, '
                f'expected {identity!r}',
            )
        if receipt.sha256 != sha256 or receipt.size != size:
            return None
        return receipt

    def _status(self, record: _TicketRecord) -> TicketStatus:
        """Build a status from `record`, consulting the receipt store."""
        record = self._recover_stage(record.work_order, record) or record
        receipt: Receipt | None = None
        if record.state is not TicketState.CANCELLED and record.identity:
            receipt = self._load_receipt_for_identity(
                record.identity,
                sha256=record.sha256,
                size=record.size,
            )
        if receipt is not None:
            state = TicketState.RECEIVED
        else:
            state = record.state
        return TicketStatus(
            work_order=record.work_order,
            state=state,
            receipt=receipt,
            device=record.device,
            inode=record.inode,
            source=record.source,
            staged=self._staging_path(record.work_order).exists(),
        )

    def _recover_stage(
        self,
        work_order: str,
        record: _TicketRecord | None,
    ) -> _TicketRecord | None:
        """Finish a staging step interrupted between its two publications.

        Staging writes the original's identity sidecar first and the bytes
        second, both atomically. A process that exits in between can
        therefore leave either a sidecar without bytes (the source still
        needs to be read) or both without the ticket record that describes
        them. This reconciles the second shape into a `TicketState.STAGED`
        record, so a later `status` or `retry` can finish the receipt
        without the collector's original process.

        Args:
            work_order: Ticket being inspected or retried.
            record: Its current durable record, or `None`.

        Returns:
            The record to use, refreshed from the sidecar when needed.
        """
        if record is not None and record.state in (
            TicketState.CANCELLED,
            TicketState.RECEIVED,
        ):
            return record
        metadata = self._read_json(self._staging_meta_path(work_order))
        if metadata is None:
            return record
        staged = self._staged_from_json(metadata)
        if staged is None or not self._staging_path(work_order).exists():
            return record
        if record is not None and record.identity not in (
            None,
            (staged.device, staged.inode),
        ):
            return record
        now = _utc_now()
        if record is None:
            record = _TicketRecord(
                work_order=work_order,
                state=TicketState.STAGED,
                created_at=now,
                updated_at=now,
            )
        record.source = staged.source
        record.device = staged.device
        record.inode = staged.inode
        record.size = staged.size
        record.sha256 = staged.sha256
        record.state = TicketState.STAGED
        if record.created_at == '':
            record.created_at = now
        record.updated_at = now
        self._write_record(record)
        return record

    def _staged_from_json(
        self,
        data: typing.Mapping[str, typing.Any],
    ) -> _StagedSource | None:
        """Decode a staging sidecar, or `None` when it is incomplete."""
        try:
            return _StagedSource(
                path=self._temporary / 'unused',
                source=str(data['source']),
                device=int(data['device']),
                inode=int(data['inode']),
                size=int(data['size']),
                sha256=str(data['sha256']),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _staging_metadata(
        self,
        work_order: str,
        identity: tuple[int, int],
    ) -> _StagedSource | None:
        """Return a durable stage for `identity`, when one already exists."""
        data = self._read_json(self._staging_meta_path(work_order))
        if data is None:
            return None
        staged = self._staged_from_json(data)
        if staged is None or (staged.device, staged.inode) != identity:
            return None
        return staged

    def _adopt_metadata(
        self,
        record: _TicketRecord,
        staged: _StagedSource,
    ) -> _TicketRecord:
        """Promote an already-staged sidecar into the ticket record."""
        now = _utc_now()
        record.source = staged.source
        record.device = staged.device
        record.inode = staged.inode
        record.size = staged.size
        record.sha256 = staged.sha256
        record.state = TicketState.STAGED
        record.updated_at = now
        self._write_record(record)
        return record

    def _stage_source(self, source: Filename) -> _StagedSource:
        """Copy `source` into a private temporary file and hash it."""
        source_path = pathlib.Path(source).absolute()
        descriptor = os.open(source_path, os.O_RDONLY)
        temporary = self._temporary_path()
        digest = hashlib.sha256()
        size = 0
        try:
            stat = os.fstat(descriptor)
            output = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            try:
                while True:
                    chunk = os.read(descriptor, _COPY_CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                    _write_all(output, chunk)
                os.fsync(output)
            finally:
                os.close(output)
        except BaseException:
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise
        finally:
            os.close(descriptor)
        return _StagedSource(
            path=temporary,
            source=str(source_path),
            device=stat.st_dev,
            inode=stat.st_ino,
            size=size,
            sha256=digest.hexdigest(),
        )

    def _adopt_stage(
        self,
        record: _TicketRecord,
        staged: _StagedSource,
    ) -> _TicketRecord:
        """Move `staged` into the ticket's durable staging slot."""
        destination = self._staging_path(record.work_order)
        self._write_json(
            self._staging_meta_path(record.work_order),
            staged.to_json(),
            replace=True,
        )
        os.replace(staged.path, destination)
        _fsync_directory(self._staging)
        now = _utc_now()
        record.source = staged.source
        record.device = staged.device
        record.inode = staged.inode
        record.size = staged.size
        record.sha256 = staged.sha256
        record.state = TicketState.STAGED
        record.updated_at = now
        self._write_record(record)
        return record

    def _publish(
        self,
        record: _TicketRecord,
        receipt: Receipt,
    ) -> Receipt:
        """Publish the stored object and then the formal receipt.

        The receipt is the commit point. A crash before it leaves the
        object durable but invisible, which `retry` completes; a crash
        after it leaves the receipt visible, which `status` and `retry`
        return without republishing. The receipt is written with a
        no-replace link, so two publishers cannot disagree about it.

        Args:
            record: Ticket whose staged bytes are being published.
            receipt: Receipt to publish after the bytes are visible.

        Returns:
            `receipt` when this call published it, or the existing receipt
            when another process won the publication race.

        Raises:
            IntakeError: There are no staged bytes to publish.
        """
        object_path = self._object_path(receipt.receipt_id)
        if not object_path.exists():
            staging = self._staging_path(record.work_order)
            if staging.exists():
                os.replace(staging, object_path)
                _fsync_directory(self._objects)
            else:
                raise IntakeError(
                    f'work order {record.work_order!r} has no staged bytes',
                )
        try:
            self._write_json(
                self._receipts / f'{receipt.receipt_id}.json',
                receipt.to_json(),
                replace=False,
            )
        except FileExistsError:
            existing = self._load_receipt_for_identity(
                receipt.identity,
                sha256=receipt.sha256,
                size=receipt.size,
            )
            if existing is None:
                raise
            return existing
        return receipt

    def _link_ticket(self, record: _TicketRecord, receipt: Receipt) -> Receipt:
        """Record that `record` is now linked to `receipt`."""
        work_orders = receipt.work_orders
        if record.work_order not in work_orders:
            work_orders = (*work_orders, record.work_order)
            receipt = dataclasses.replace(receipt, work_orders=work_orders)
            self._write_json(
                self._receipts / f'{receipt.receipt_id}.json',
                receipt.to_json(),
                replace=True,
            )
        record.state = TicketState.RECEIVED
        record.receipt_id = receipt.receipt_id
        record.updated_at = _utc_now()
        self._write_record(record)
        with contextlib.suppress(FileNotFoundError):
            self._staging_path(record.work_order).unlink()
        with contextlib.suppress(FileNotFoundError):
            self._staging_meta_path(record.work_order).unlink()
        return receipt

    def _ticket_path(self, work_order: str) -> pathlib.Path:
        """Return the JSON path for `work_order`."""
        return self._tickets / f'{_valid_work_order(work_order)}.json'

    def _staging_path(self, work_order: str) -> pathlib.Path:
        """Return the staged-bytes path for `work_order`."""
        return self._staging / f'{_valid_work_order(work_order)}.bin'

    def _staging_meta_path(self, work_order: str) -> pathlib.Path:
        """Return the staged-identity sidecar path for `work_order`."""
        return self._staging / f'{_valid_work_order(work_order)}.json'

    def _object_path(self, receipt_id: str) -> pathlib.Path:
        """Return the object-store path for `receipt_id`."""
        return self._objects / f'{receipt_id}.bin'

    def _temporary_path(self) -> pathlib.Path:
        """Return a fresh private temporary path inside the intake root."""
        return self._temporary / f'.intake-{os.urandom(12).hex()}.tmp'

    @contextlib.contextmanager
    def _lock(self, name: str) -> typing.Iterator[typing.IO[str]]:
        """Hold a named portalocker lock for one short critical section."""
        path = self._locks / f'{name}.lock'
        with Lock(
            path,
            mode='a+',
            timeout=self.timeout,
        ) as handle:
            yield handle

    def _identity_lock(self, identity: tuple[int, int]) -> str:
        """Return the lock name that serializes one file identity."""
        return f'identity-{identity[0]}-{identity[1]}'

    def _read_json(
        self,
        path: pathlib.Path,
    ) -> dict[str, typing.Any] | None:
        """Read a JSON mapping, returning `None` when `path` is absent."""
        try:
            raw = path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as error:
            raise IntakeError(f'invalid JSON in {str(path)!r}') from error
        if not isinstance(data, dict):
            raise IntakeError(f'expected a JSON object in {str(path)!r}')
        return data

    def _write_json(
        self,
        path: pathlib.Path,
        data: typing.Mapping[str, typing.Any],
        *,
        replace: bool,
    ) -> None:
        """Atomically write a JSON mapping, optionally replacing a file."""
        payload = json.dumps(
            data,
            sort_keys=True,
            separators=(',', ':'),
        ).encode('utf-8')
        self._write_bytes(path, payload + b'\n', replace=replace)

    def _write_text(
        self,
        path: pathlib.Path,
        text: str,
        *,
        replace: bool,
    ) -> None:
        """Atomically write UTF-8 text to `path`."""
        self._write_bytes(path, text.encode('utf-8'), replace=replace)

    def _write_bytes(
        self,
        path: pathlib.Path,
        payload: bytes,
        *,
        replace: bool,
    ) -> None:
        """Publish `payload` durably, optionally refusing an existing file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._temporary_path()
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            try:
                _write_all(descriptor, payload)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            if replace:
                os.replace(temporary, path)
            else:
                try:
                    os.link(temporary, path)
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        temporary.unlink()
            _fsync_directory(path.parent)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
            raise


class IntakeTicket:
    """A handle for one work order in an `Intake`.

    Tickets are lightweight and may be created in any process that shares
    the intake root. Durable state lives in the store, so a fresh instance
    with the same `work_order` resumes exactly where a crashed process
    stopped.
    """

    def __init__(self, intake: Intake, work_order: str) -> None:
        """Bind this handle to `work_order` in `intake`.

        Args:
            intake: Store holding the ticket.
            work_order: Filename-safe work-order number.

        Raises:
            ValueError: `work_order` is empty or not filename-safe.
        """
        self.intake = intake
        self.work_order = _valid_work_order(work_order)

    def __repr__(self) -> str:
        """Return a concise representation naming the work order."""
        return f'{type(self).__name__}({self.work_order!r})'

    def begin(self, source: Filename) -> IntakeTicket:
        """Stage `source` for this ticket, unless it is already final.

        Restarting with the same work order is deliberately cheap: when the
        ticket already has complete staged bytes, the source is only
        ``stat``-ed to detect a different original. A source that has since
        been renamed away is therefore not a reason to fail a restart.

        Args:
            source: Original to read and stage.

        Returns:
            This ticket, for chaining.

        Raises:
            TicketConflict: The ticket already names a different inode.
            OSError: The source cannot be opened or read.
        """
        record = self.intake._read_record(self.work_order)
        if record is not None:
            record = self.intake._recover_stage(self.work_order, record)
        if record is not None and record.state in (
            TicketState.CANCELLED,
            TicketState.RECEIVED,
        ):
            return self
        if record is not None and record.state is TicketState.STAGED:
            self._check_staged_source(source, record)
            return self
        staged = self.intake._stage_source(source)
        try:
            with self.intake._lock(self._lock_name()):
                record = self.intake._read_record(self.work_order)
                now = _utc_now()
                if record is None:
                    record = _TicketRecord(
                        work_order=self.work_order,
                        state=TicketState.PENDING,
                        created_at=now,
                        updated_at=now,
                    )
                if record.state in (
                    TicketState.CANCELLED,
                    TicketState.RECEIVED,
                ):
                    return self
                identity = (staged.device, staged.inode)
                if record.identity is not None and record.identity != identity:
                    raise TicketConflict(
                        f'work order {self.work_order!r} already names '
                        f'{record.identity!r}, not {identity!r}',
                    )
                if (
                    record.identity == identity
                    and self.intake._staging_path(self.work_order).exists()
                ):
                    return self
                if (
                    record.identity is None
                    and self.intake._staging_path(self.work_order).exists()
                ):
                    known = self.intake._staging_metadata(
                        self.work_order,
                        identity,
                    )
                    if known is not None:
                        self.intake._adopt_metadata(record, known)
                        return self
                self.intake._adopt_stage(record, staged)
        finally:
            with contextlib.suppress(FileNotFoundError):
                staged.path.unlink()
        return self

    def stage(self, source: Filename) -> IntakeTicket:
        """Stage `source` for this ticket.

        Alias for `begin`.

        Args:
            source: Original to read and stage.

        Returns:
            This ticket, for chaining.
        """
        return self.begin(source)

    def _check_staged_source(
        self,
        source: Filename,
        record: _TicketRecord,
    ) -> None:
        """Reject a restart that names a different original than the stage.

        A missing source path is tolerated: the staged bytes are already
        durable, which is the whole point of a restart. A present path with
        a different inode is a real work-order conflict and is reported.

        Args:
            source: Path supplied by the caller on restart.
            record: Ticket record already in `TicketState.STAGED`.

        Raises:
            TicketConflict: `source` exists and has another identity.
        """
        try:
            stat = os.stat(source)
        except FileNotFoundError:
            return
        identity = (stat.st_dev, stat.st_ino)
        if record.identity is not None and record.identity != identity:
            raise TicketConflict(
                f'work order {self.work_order!r} already names '
                f'{record.identity!r}, not {identity!r}',
            )

    def status(self) -> TicketStatus:
        """Return this ticket's durable status.

        A status query never mutates a ticket that already reached a final
        state, but it does finish an interrupted staging step: when both
        the staged bytes and their identity sidecar are durable and only
        the ticket record is missing, the record is reconciled before the
        status is returned.

        Returns:
            The current status, with any already-published receipt folded
            in.

        Raises:
            UnknownTicket: No record exists for this work order.
        """
        with self.intake._lock(self._lock_name()):
            record = self.intake._read_record(self.work_order)
            record = self.intake._recover_stage(self.work_order, record)
            if record is None:
                raise UnknownTicket(
                    f'unknown work order {self.work_order!r}',
                )
            return self.intake._status(record)

    def cancel(self) -> TicketStatus:
        """Cancel this ticket and return its durable status.

        Creating the tombstone for a work order that never staged anything
        is allowed, so an operator can cancel before the collector starts.
        Cancelling an already received ticket leaves the receipt untouched.

        Returns:
            The status after synchronization.
        """
        with self.intake._lock(self._lock_name()):
            record = self.intake._read_record(self.work_order)
            now = _utc_now()
            if record is None:
                record = _TicketRecord(
                    work_order=self.work_order,
                    state=TicketState.PENDING,
                    created_at=now,
                    updated_at=now,
                )
            record = (
                self.intake._recover_stage(self.work_order, record) or record
            )
            status = self.intake._status(record)
            if status.receipt is not None:
                return status
            record.state = TicketState.CANCELLED
            record.cancelled_at = now
            record.updated_at = now
            self.intake._write_record(record)
        with contextlib.suppress(FileNotFoundError):
            self.intake._staging_path(self.work_order).unlink()
        with contextlib.suppress(FileNotFoundError):
            self.intake._staging_meta_path(self.work_order).unlink()
        with self.intake._lock(self._lock_name()):
            record = self.intake._read_record(self.work_order)
            assert record is not None
            return self.intake._status(record)

    def submit(self, source: Filename | None = None) -> Receipt:
        """Publish this ticket's staged original and return its receipt.

        When the ticket has no staged bytes yet, `source` is staged first.
        Submitting is idempotent: an existing receipt for the same inode is
        returned as-is, and a ticket that lost a race to another ticket
        with the same original is linked to that winning receipt.

        Args:
            source: Original to stage when nothing is staged yet.

        Returns:
            The formal receipt.

        Raises:
            TicketCancelled: The work order has a cancellation tombstone.
            UnknownTicket: Nothing is staged and no `source` was given.
            TicketConflict: The recorded inode and `source` disagree.
            IntakeError: Staged metadata is incomplete or inconsistent.
        """
        if source is None:
            status = self.status()
            if status.state is TicketState.PENDING:
                source = status.source
        if source is not None:
            self.begin(source)
        with self.intake._lock(self._lock_name()):
            record = self.intake._read_record(self.work_order)
            record = self.intake._recover_stage(self.work_order, record)
            if record is None:
                raise UnknownTicket(
                    f'unknown work order {self.work_order!r}',
                )
            if record.state is TicketState.CANCELLED:
                raise TicketCancelled(self.intake._status(record))
            if record.identity is None:
                raise UnknownTicket(
                    f'work order {self.work_order!r} has no staged original; '
                    'pass source to submit()',
                )
            identity = record.identity
            with self.intake._lock(self.intake._identity_lock(identity)):
                receipt = self.intake._load_receipt_for_identity(
                    identity,
                    sha256=record.sha256,
                    size=record.size,
                )
                if receipt is None:
                    receipt = self._new_receipt(record)
                    receipt = self.intake._publish(record, receipt)
                return self.intake._link_ticket(record, receipt)

    def retry(self, source: Filename | None = None) -> Receipt:
        """Resume this ticket after a crash or an interrupted submit.

        Args:
            source: Fallback source when nothing complete was staged.

        Returns:
            The formal receipt, newly completed or recovered.

        Raises:
            TicketCancelled: The work order was cancelled.
            UnknownTicket: The ticket is unknown and `source` is missing.
        """
        status = self.status()
        if status.cancelled:
            raise TicketCancelled(status)
        if status.state is TicketState.PENDING:
            if source is None:
                source = status.source
                if source is None:
                    raise UnknownTicket(
                        f'work order {self.work_order!r} has no staged '
                        'original; pass source to retry()',
                    )
            self.begin(source)
        return self.submit()

    def _new_receipt(self, record: _TicketRecord) -> Receipt:
        """Create the receipt value for a fully staged `record`."""
        if (
            record.device is None
            or record.inode is None
            or record.size is None
            or record.sha256 is None
        ):
            raise IntakeError(
                f'work order {self.work_order!r} has incomplete staged '
                'metadata',
            )
        identity = (record.device, record.inode)
        return Receipt(
            receipt_id=_receipt_id(identity, record.size, record.sha256),
            work_order=record.work_order,
            work_orders=(record.work_order,),
            device=record.device,
            inode=record.inode,
            size=record.size,
            sha256=record.sha256,
            created_at=_utc_now(),
        )

    def _lock_name(self) -> str:
        """Return the per-ticket metadata lock name."""
        return f'ticket-{self.work_order}'


class TicketCancelled(IntakeError):  # noqa: N818
    """Raised when a cancelled work order is submitted or retried."""

    def __init__(self, status: TicketStatus) -> None:
        """Record the cancelled ticket's final status.

        Args:
            status: Status observed for the cancelled work order.
        """
        super().__init__(f'work order {status.work_order!r} was cancelled')
        self.status = status
        self.work_order = status.work_order


def _valid_work_order(work_order: object) -> str:
    """Validate and return a filename-safe work-order number.

    Args:
        work_order: Candidate work-order number.

    Returns:
        The unchanged number when it is safe.

    Raises:
        ValueError: The number is empty or contains a path separator or
            another character outside the documented alphabet.
    """
    if not isinstance(work_order, str) or not _WORK_ORDER_RE.fullmatch(
        work_order,
    ):
        raise ValueError(
            f'invalid work order {work_order!r}: use letters, digits, '
            "'.', '_', ':', '@', '+' or '-', starting with a letter or digit",
        )
    return work_order


def _receipt_id(
    identity: tuple[int, int],
    size: int,
    sha256: str,
) -> str:
    """Return the stable receipt identifier for one received original.

    The identifier names the inode *generation*: device, inode, size and
    digest. Two hard links to the same untouched original produce the same
    identifier, while a recycled inode number holding other bytes does not
    inherit the older receipt.
    """
    material = f'{identity[0]}:{identity[1]}:{size}:{sha256}'.encode('ascii')
    return hashlib.sha256(material).hexdigest()[:32]


def _utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec='microseconds',
    )


def _write_all(descriptor: int, payload: bytes) -> None:
    """Write every byte of `payload` to `descriptor`."""
    view = memoryview(payload)
    while view:
        written = os.write(descriptor, view)
        view = view[written:]


def _fsync_directory(path: pathlib.Path) -> None:
    """Synchronize a directory entry after an atomic publication."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        with contextlib.suppress(OSError):
            os.fsync(descriptor)
    finally:
        os.close(descriptor)
