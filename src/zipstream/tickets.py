#!/usr/bin/env python

"""Multi-ticket data export built on top of sized :class:`ZipStream` objects.

The export office issues "tickets" (sized zip streams) that each freeze their
own approved member order, names, and per-entry/archive comments at issue time.
A ticket's total length is registered from the incoming source lengths alone -
no source content is read while a ticket is being issued.

A single source document may be shared by more than one ticket, but the
underlying source only ever gets one chance to be iterated. The first ticket
that actually sends a shared member causes the :class:`Spool` to open that
source once and drain it fully into a local buffer. Every later ticket replays
the buffered bytes instead of touching the source again. This makes it safe
for one ticket to be cancelled partway through a shared member while another
ticket still delivers the same source in full - the source itself is never
re-opened or consumed twice.

A source that fails while it is being drained is marked as tainted: the
incomplete bytes are never served as a complete member and every ticket that
depends on that source fails to finish instead of producing a truncated zip.
Members that a ticket does not share are only opened when that ticket actually
sends them.
"""

import threading

from zipstream.ng import ZipStream, _encode_comment


__all__ = [
    "SourceError",
    "Member",
    "Source",
    "Spool",
    "Ticket",
    "TicketOffice",
]


class SourceError(RuntimeError):
    """Raised when a source cannot be fully read during its single iteration.

    The original exception is preserved as the ``__cause__``. A source that
    raised this is tainted - it is never re-opened and every later reader gets
    the same failure without consuming the source again.
    """


class Member:
    """A member approved for inclusion on a ticket.

    The order in which members are handed to a ticket is the order they will
    appear in the produced zip. Each member freezes the source it draws from,
    the archive name it gets, and its own per-entry comment.
    """

    __slots__ = ("source_id", "arcname", "comment", "size")

    def __init__(self, source_id, arcname, comment=b"", size=None):
        self.source_id = source_id
        self.arcname = arcname
        self.comment = _encode_comment(comment)
        self.size = size

    def __repr__(self):
        return "Member(source_id={!r}, arcname={!r}, size={!r})".format(
            self.source_id, self.arcname, self.size
        )


class Source:
    """An incoming document registered by its declared length.

    `opener` is a zero-argument callable that returns a fresh iterator of
    bytes for the source. It is only ever invoked once for the lifetime of the
    source - the returned data is spooled locally and replayed afterwards.
    """

    __slots__ = ("source_id", "size", "opener", "open_count")

    def __init__(self, source_id, size, opener):
        if not callable(opener):
            raise TypeError("opener must be a zero-argument callable")
        if size < 0:
            raise ValueError("source size cannot be negative")

        self.source_id = source_id
        self.size = size
        self.opener = opener
        self.open_count = 0

    def __repr__(self):
        return "Source(source_id={!r}, size={!r}, open_count={!r})".format(
            self.source_id, self.size, self.open_count
        )


class _SpooledSource:
    """The local, single-iteration buffer for one source."""

    _PENDING = "pending"
    _COMPLETE = "complete"
    _FAILED = "failed"

    def __init__(self, source):
        self._source = source
        self._chunks = []
        self._state = self._PENDING
        self._error = None
        self._lock = threading.Lock()

    def _drain(self):
        """Open the underlying source once and buffer every byte it yields."""
        with self._lock:
            if self._state != self._PENDING:
                return

            self._source.open_count += 1
            try:
                for chunk in self._source.opener():
                    if not isinstance(chunk, (bytes, bytearray)):
                        raise TypeError(
                            "source {!r} yielded non-bytes data".format(
                                self._source.source_id
                            )
                        )
                    if chunk:
                        self._chunks.append(bytes(chunk))
            except BaseException as exc:
                self._state = self._FAILED
                self._error = exc
                self._chunks = []
                raise SourceError(
                    "source {!r} failed before it could be fully read".format(
                        self._source.source_id
                    )
                ) from exc

            self._state = self._COMPLETE

    def reader(self):
        """Yield the full source contents, draining it once if needed."""
        if self._state == self._PENDING:
            self._drain()

        if self._state == self._FAILED:
            raise SourceError(
                "source {!r} is tainted by an earlier read failure".format(
                    self._source.source_id
                )
            ) from self._error

        for chunk in self._chunks:
            yield chunk

    @property
    def state(self):
        return self._state


class Spool:
    """Holds the local buffers that let shared sources be read just once."""

    def __init__(self):
        self._sources = {}
        self._register_lock = threading.Lock()

    def add(self, source):
        with self._register_lock:
            if source.source_id in self._sources:
                raise ValueError(
                    "source {!r} is already registered".format(source.source_id)
                )
            self._sources[source.source_id] = _SpooledSource(source)

    def _get(self, source_id):
        try:
            return self._sources[source_id]
        except KeyError:
            raise KeyError("unknown source {!r}".format(source_id)) from None

    def reader(self, source_id):
        """Return a fresh one-shot iterator over a source's full contents."""
        return self._get(source_id).reader()

    def state(self, source_id):
        return self._get(source_id).state


class _SpoolReader:
    """An iterable handed to a ZipStream that stays lazy until generation.

    Iterating it pulls from the shared spool, which is what guarantees the
    underlying source is only opened when the member is actually sent.
    """

    __slots__ = ("_spool", "_source_id")

    def __init__(self, spool, source_id):
        self._spool = spool
        self._source_id = source_id

    def __iter__(self):
        return self._spool.reader(self._source_id)


class Ticket:
    """A sized zip delivery order with a frozen membership manifest."""

    def __init__(self, ticket_id, zstream, members):
        self._ticket_id = ticket_id
        self._zs = zstream
        self._members = list(members)
        self._length = len(zstream)
        self._cancelled = False
        self._delivered = False
        self._current = None
        self._active = None

    @property
    def ticket_id(self):
        return self._ticket_id

    @property
    def members(self):
        """The approved members in their fixed archive order."""
        return list(self._members)

    @property
    def length(self):
        """The registered total zip length, known before any content is read."""
        return self._length

    @property
    def current(self):
        """The member currently being sent, if any."""
        return self._current

    @property
    def cancelled(self):
        return self._cancelled

    @property
    def delivered(self):
        """True once a complete zip (central directory included) was emitted."""
        return self._delivered

    @property
    def complete(self):
        return self._zs._final

    def stream(self):
        """Generate the complete zip, marking the ticket delivered at the end."""
        if self._cancelled:
            raise RuntimeError(
                "ticket {!r} was cancelled and cannot be delivered".format(
                    self._ticket_id
                )
            )
        yield from self._zs.finalize()
        self._delivered = self._zs._final

    def send_member(self):
        """Generate just the next member, tracking which one is being sent."""
        if self._cancelled:
            raise RuntimeError(
                "ticket {!r} was cancelled".format(self._ticket_id)
            )

        index = self._zs.num_streamed()
        if index >= len(self._members):
            return

        self._current = self._members[index]
        gen = self._zs.file()
        self._active = gen
        try:
            yield from gen
        except GeneratorExit:
            raise
        finally:
            if self._active is gen:
                self._active = None

    def finish(self):
        """Write the central directory, completing the ticket."""
        if self._cancelled:
            raise RuntimeError(
                "ticket {!r} was cancelled".format(self._ticket_id)
            )
        yield from self._zs.footer()
        self._delivered = self._zs._final
        self._current = None

    def cancel(self):
        """Abandon the ticket mid-delivery without touching the shared spool."""
        if self._delivered:
            raise RuntimeError(
                "ticket {!r} was already delivered".format(self._ticket_id)
            )
        active = self._active
        self._active = None
        self._cancelled = True
        self._current = None
        if active is not None:
            # Closing the per-member generator stops this ticket only. Any
            # source it was reading stays fully buffered in the shared spool.
            active.close()


class TicketOffice:
    """Registers sources and issues independent, sized delivery tickets."""

    def __init__(self):
        self._spool = Spool()
        self._sources = {}
        self._tickets = {}

    @property
    def spool(self):
        return self._spool

    def register_source(self, source_id, size, opener):
        """Register a source by its declared length without reading any data."""
        if source_id in self._sources:
            raise ValueError("source {!r} is already registered".format(source_id))

        source = Source(source_id, size, opener)
        self._sources[source_id] = source
        self._spool.add(source)
        return source

    def issue(self, ticket_id, members, *, comment=b""):
        """Create a sized ticket from an ordered, already-approved member list.

        The ticket's length is computed purely from the registered source
        lengths and the frozen names/comments. No source content is read.
        """
        if ticket_id in self._tickets:
            raise ValueError("ticket {!r} was already issued".format(ticket_id))
        if not members:
            raise ValueError("a ticket must approve at least one member")

        zs = ZipStream(sized=True)
        zs.comment = comment

        frozen = []
        for member in members:
            if not isinstance(member, Member):
                raise TypeError("each approved entry must be a Member")

            source = self._sources.get(member.source_id)
            if source is None:
                raise KeyError(
                    "member references unregistered source {!r}".format(
                        member.source_id
                    )
                )

            size = source.size if member.size is None else member.size
            spec = Member(member.source_id, member.arcname, member.comment, size)
            frozen.append(spec)

            zs.add(
                _SpoolReader(self._spool, spec.source_id),
                spec.arcname,
                size=size,
                comment=spec.comment,
            )

        ticket = Ticket(ticket_id, zs, frozen)
        self._tickets[ticket_id] = ticket
        return ticket

    def get(self, ticket_id):
        return self._tickets[ticket_id]
