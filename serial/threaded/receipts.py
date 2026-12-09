"""\
Generation aware receipt desk for the :mod:`serial.threaded` protocols.

A "generation" is one physical connection of a workstation. Whenever a new
transport is handed to :meth:`connection_made`, a new generation starts and
the payload byte counter restarts at zero. Payload bytes are the bytes of a
frame's content; terminator bytes (NUL for :class:`ReceiptingPacketizer`,
CRLF for :class:`ReceiptingLineReader`) are never counted.

Each completed frame gets a :class:`FrameReceipt` carrying the half open
payload byte range ``[start, end)`` within its generation. A frame that is
still unfinished when its generation ends (operator cancellation or an
actual connection loss) is kept as a separate, unfinished receipt on a
:class:`FieldTicket` instead of being stitched together with data of the
next generation.

Timeouts only write a ticket; they do not close the generation, so bytes
arriving after a timeout still belong to the same generation. A generation
that is confirmed cancelled or lost can no longer deliver new items: bytes
arriving afterwards are quarantined as late data.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Optional

from serial.threaded import LineReader, Packetizer


class Terminal(enum.Enum):
    """Terminal (or stall) situations of a physical connection generation."""

    #: registered read deadline reached without any data; generation stays open
    TIMEOUT = 'timeout'
    #: operator stop confirmed, e.g. ``ReaderThread.stop()``
    CANCELLED = 'cancelled'
    #: the connection itself was lost, reported with an exception
    CONNECTION_LOST = 'connection_lost'


@dataclass(frozen=True)
class PayloadRange:
    """Half open ``[start, end)`` range of payload bytes within a generation.

    Terminator bytes are outside of the range. The range is byte based so
    that it stays verifiable when a multi byte UTF-8 character or a CRLF
    terminator is split across two reads.
    """

    start: int
    end: int

    def __len__(self) -> int:
        return self.end - self.start

    def __iter__(self):
        yield self.start
        yield self.end

    def slice(self, stream) -> bytes:
        """Return the payload bytes this range covers from *stream*."""
        return bytes(stream[self.start:self.end])


@dataclass
class FrameReceipt:
    """Formal receipt for one frame, or the loss record of an unfinished one.

    :param sequence: frame number within the generation
    :param generation: physical connection generation number
    :param source: physical source the frame came from
    :param payload: frame content without the terminator
    :param payload_range: ``[start, end)`` payload bytes within the generation
    :param label: business number / label the frame belongs to, if any
    :param terminated: ``True`` for a completed frame, ``False`` for an
        unfinished frame listed on a terminal ticket
    :param text: decoded text for line based protocols, otherwise ``None``
    :param reopened: set when an unfinished receipt was reopened
    """

    sequence: int
    generation: int
    source: Any
    payload: bytes
    payload_range: PayloadRange
    label: Any = None
    terminated: bool = True
    text: Optional[str] = None
    reopened: bool = False

    @property
    def incomplete_bytes(self) -> int:
        """Number of bytes that were never completed by a terminator."""
        return 0 if self.terminated else len(self.payload)

    def verify(self, generation_stream) -> bool:
        """Re-slice *generation_stream* at the recorded range and compare."""
        return self.payload_range.slice(generation_stream) == bytes(self.payload)


@dataclass
class FieldTicket:
    """On site ticket documenting a timeout, cancellation or connection loss."""

    kind: Terminal
    generation: int
    source: Any
    reason: Optional[str] = None
    unfinished: list[FrameReceipt] = field(default_factory=list)

    @property
    def incomplete_bytes(self) -> int:
        return sum(receipt.incomplete_bytes for receipt in self.unfinished)


class ReceiptError(Exception):
    """Base class for receipt desk errors."""


class LateDeliveryError(ReceiptError):
    """Raised when a finished frame arrives for a generation that is already
    confirmed cancelled or lost."""


class ReceiptingPacketizer(Packetizer):
    """NUL terminated packetizer with per generation payload accounting.

    The class issues :class:`FrameReceipt` objects through
    :meth:`handle_receipt` and :class:`FieldTicket` objects through
    :meth:`handle_ticket`. Receipts and tickets are also kept on
    :attr:`receipts` and :attr:`tickets` for direct use without subclassing.
    """

    def __init__(self, source=None):
        super(ReceiptingPacketizer, self).__init__()
        self.default_source = source
        self.source = None
        self.generation = -1
        self.generation_payload_bytes = 0
        self.frame_sequence = 0
        self.active = False
        self.receipts: list[FrameReceipt] = []
        self.tickets: list[FieldTicket] = []
        self.late_data = bytearray()

    # - - generation lifecycle - -

    def connection_made(self, transport):
        """Open a new generation, replacing any generation still active."""
        if self.active:
            self._terminate(Terminal.CONNECTION_LOST,
                            'generation replaced before connection_lost')
        super(ReceiptingPacketizer, self).connection_made(transport)
        source = getattr(transport, 'source', None)
        self._open_generation(source if source is not None else self.default_source)

    def _open_generation(self, source):
        self.generation += 1
        self.source = source
        self.generation_payload_bytes = 0
        self.frame_sequence = 0
        del self.buffer[:]
        self.late_data = bytearray()
        self.active = True
        self.handle_generation_opened(self.generation, source)

    def connection_lost(self, exc):
        """Close the generation with a cancellation or connection loss ticket."""
        if not self.active:
            super(ReceiptingPacketizer, self).connection_lost(exc)
            return
        if getattr(self.transport, 'cancelled', False):
            kind = Terminal.CANCELLED
            reason = 'operator stop confirmed'
        elif isinstance(exc, Exception):
            kind = Terminal.CONNECTION_LOST
            reason = '{}: {}'.format(type(exc).__name__, exc)
        else:
            kind = Terminal.CANCELLED
            reason = 'operator stop confirmed'
        self._terminate(kind, reason)
        super(ReceiptingPacketizer, self).connection_lost(exc)

    def read_timeout(self):
        """Record a timeout without closing the generation."""
        if not self.active:
            return
        ticket = FieldTicket(Terminal.TIMEOUT, self.generation, self.source)
        self.tickets.append(ticket)
        self.handle_ticket(ticket)

    def _terminate(self, kind, reason=None):
        unfinished = []
        if self.buffer:
            start = self.generation_payload_bytes
            pending = bytes(self.buffer)
            unfinished.append(FrameReceipt(
                sequence=self.frame_sequence,
                generation=self.generation,
                source=self.source,
                payload=pending,
                payload_range=PayloadRange(start, start + len(pending)),
                label=self.extract_label(pending),
                terminated=False,
            ))
        ticket = FieldTicket(kind, self.generation, self.source, reason, unfinished)
        for receipt in unfinished:
            self.receipts.append(receipt)
            self.handle_receipt(receipt)
        # the half frame must never be handed to the next generation
        del self.buffer[:]
        self.active = False
        self.tickets.append(ticket)
        self.handle_ticket(ticket)
        return ticket

    # - - data handling - -

    def data_received(self, data):
        """Buffer data, emit receipts with payload ranges on terminators."""
        if not self.active:
            self.late_data.extend(data)
            self.handle_late_data(bytes(data))
            return
        self.buffer.extend(data)
        terminator = self.TERMINATOR
        while terminator in self.buffer:
            cut = self.buffer.index(terminator)
            packet = bytes(self.buffer[:cut])
            start = self.generation_payload_bytes
            self.generation_payload_bytes += len(packet)
            end = self.generation_payload_bytes
            del self.buffer[:cut + len(terminator)]
            receipt = FrameReceipt(
                sequence=self.frame_sequence,
                generation=self.generation,
                source=self.source,
                payload=packet,
                payload_range=PayloadRange(start, end),
                label=self.extract_label(packet),
            )
            self.frame_sequence += 1
            self.receipts.append(receipt)
            self.handle_receipt(receipt)

    def extract_label(self, payload):
        """Return the label (business number) of *payload*, or ``None``.

        Override to route frames at a :class:`ReceiptDesk`.
        """
        return None

    # - - hooks - -

    def handle_generation_opened(self, generation, source):
        """Called when a new physical connection generation starts."""

    def handle_receipt(self, receipt):
        """Process a completed receipt or an unfinished loss receipt."""

    def handle_ticket(self, ticket):
        """Process a timeout, cancellation or connection loss ticket."""

    def handle_late_data(self, data):
        """Process bytes that arrived after the generation was terminated."""


class ReceiptingLineReader(LineReader, ReceiptingPacketizer):
    """UTF-8 line version of :class:`ReceiptingPacketizer`.

    The terminator is CRLF and is excluded from the payload ranges. Because
    buffering is byte based, a UTF-8 character or the CRLF itself may span
    read chunks without affecting the decoded text or the recorded ranges.
    """

    def handle_receipt(self, receipt):
        if receipt.terminated:
            receipt.text = receipt.payload.decode(self.ENCODING, self.UNICODE_HANDLING)
            self.handle_line(receipt.text)
        super(ReceiptingLineReader, self).handle_receipt(receipt)


class LabelCase:
    """All receipts collected for one label (business number).

    A label can require formal receipts from several devices before it is
    sealed. Receipts keep their individual physical source, so frames with
    the same business number arriving after a reconnect are retained
    separately.
    """

    def __init__(self, label, required_receipts):
        self.label = label
        self.required_receipts = required_receipts
        self.receipts: list[FrameReceipt] = []
        self.sealed = False
        self.archived = False

    @property
    def sources(self):
        sources = []
        for receipt in self.receipts:
            if receipt.source not in sources:
                sources.append(receipt.source)
        return sources

    def add(self, receipt):
        if not receipt.terminated:
            raise ReceiptError('unfinished receipts cannot seal a label')
        self.receipts.append(receipt)
        if len(self.receipts) >= self.required_receipts:
            self.sealed = True
        return self.sealed

    def reopen(self):
        """Reopen a sealed case so further receipts can be collected."""
        self.sealed = False
        self.archived = False

    def active_payload_bytes(self):
        if self.archived:
            return 0
        return sum(len(receipt.payload) for receipt in self.receipts)


class ReceiptDesk:
    """Ledger of receipts, labels and terminal generations.

    The desk keeps the full history in :attr:`ledger` while the *active
    buffer* only covers the unfinished range currently in flight plus the
    labels that are truly active. Sealed cases are archived by :meth:`prune`
    and stop occupying active buffer space.
    """

    def __init__(self):
        self._cases: dict[Any, LabelCase] = {}
        self._terminal_generations: set[int] = set()
        self.ledger: list[FrameReceipt] = []

    def require(self, label, required_receipts):
        """Register a label that needs *required_receipts* formal receipts."""
        case = LabelCase(label, required_receipts)
        self._cases[label] = case
        return case

    def case(self, label):
        return self._cases[label]

    def mark_terminal(self, ticket):
        """Register a field ticket and its terminal generation."""
        self._terminal_generations.add(ticket.generation)
        for receipt in ticket.unfinished:
            self._ledger(receipt)
        self.prune()

    def accept(self, receipt):
        """Ledger a receipt.

        Unfinished receipts are recorded as loss items and never fill a
        label. Finished receipts from a generation already confirmed
        cancelled or lost are refused instead of creating a new item.
        """
        if not receipt.terminated:
            self._ledger(receipt)
            return receipt
        if receipt.generation in self._terminal_generations:
            raise LateDeliveryError(
                'generation {} is already terminated'.format(receipt.generation))
        self._ledger(receipt)
        case = self._cases.get(receipt.label)
        if case is not None and not case.sealed:
            case.add(receipt)
        return receipt

    def reopen_label(self, label):
        """Reopen a sealed (and possibly archived) label case."""
        case = self._cases[label]
        case.reopen()
        return case

    def reopen_receipt(self, receipt):
        """Bring an unfinished loss receipt back into active follow up.

        The receipt stays unfinished: a later frame may not patch the old
        incomplete item into a new one.
        """
        if receipt.terminated:
            raise ReceiptError('only unfinished receipts can be reopened')
        receipt.reopened = True
        return receipt

    def prune(self):
        """Move sealed label cases out of the active buffer."""
        for case in self._cases.values():
            if case.sealed:
                case.archived = True

    def active_buffer_bytes(self, protocol=None):
        """Bytes currently held by the active buffer.

        Only the protocol's unfinished range, the reopened unfinished
        receipts and the labels that are not sealed/archived count. Old
        history and unrelated connections never grow this value.
        """
        total = 0
        if protocol is not None and protocol.active:
            total += len(protocol.buffer)
        total += sum(len(receipt.payload)
                     for receipt in self.ledger
                     if not receipt.terminated and receipt.reopened)
        total += sum(case.active_payload_bytes()
                     for case in self._cases.values()
                     if not case.sealed)
        return total

    def _ledger(self, receipt):
        if receipt not in self.ledger:
            self.ledger.append(receipt)


def bind(desk, protocol):
    """Route a protocol's receipts and tickets into a :class:`ReceiptDesk`.

    The protocol's own hooks (e.g. the UTF-8 decoding in
    :class:`ReceiptingLineReader` or a subclass' ``handle_receipt``) keep
    running; the desk is called around them.
    """
    handle_receipt = protocol.handle_receipt
    handle_ticket = protocol.handle_ticket

    def routed_receipt(receipt):
        handle_receipt(receipt)
        return desk.accept(receipt)

    def routed_ticket(ticket):
        handle_ticket(ticket)
        desk.mark_terminal(ticket)

    protocol.handle_receipt = routed_receipt
    protocol.handle_ticket = routed_ticket
    protocol.desk = desk
    return protocol
