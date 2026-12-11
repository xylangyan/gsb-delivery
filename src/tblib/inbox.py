"""
Intake desk for large ``tblib`` dictionary archives.

A duty shift may open a batch of fault tickets whose headers all reference the same very
long tail (for example 128 distinct heads sharing one 20,000-frame dictionary chain).
Opening the batch and spot-checking the first and a middle frame only walks the raw
dictionaries: no per-ticket copy of the long chain is materialized and the shared tail
stays a single set of records.

Full per-ticket dictionaries and native tracebacks are produced on demand through
:class:`tblib.Traceback`; each export is independent while the historical shallow-copy
behaviour of ``f_locals`` keeps genuinely shared nested values shared.

A ticket whose tail contains a back-reference forming a cycle is reported as unreadable
(the report carries the :class:`~tblib.TracebackCycleError`) and the remaining tickets are
still processed.
"""

from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from typing import Any
from typing import Callable
from typing import NamedTuple
from typing import Optional

from . import Traceback
from . import TracebackCycleError
from . import TracebackParseError

__all__ = (
    'FrameSummary',
    'Inbox',
    'Ticket',
    'TicketError',
    'TicketReport',
    'inspect_tickets',
    'open_inbox',
)


class TicketError(TracebackParseError):
    """A single fault ticket could not be interpreted."""


class FrameSummary(NamedTuple):
    """The real location and function of one archived frame."""

    index: int
    co_filename: str
    tb_lineno: int
    co_name: Optional[str]
    f_lineno: Any


class TicketReport(NamedTuple):
    """Result of spot-checking one ticket; ``error`` is set when the ticket is unreadable."""

    index: Optional[int]
    ok: bool
    length: Optional[int]
    first: Optional[FrameSummary]
    middle: Optional[FrameSummary]
    error: Optional[BaseException]


class Ticket:
    """
    One fault ticket: a root traceback dictionary (the outermost frame node).

    Frame inspection walks the archived dictionary chain directly and never builds
    :class:`~tblib.Traceback` records, which keeps batch opening cheap.  Full exports go
    through a lazily created :class:`~tblib.Traceback` view cached on this ticket so that
    repeated exports observe the same shallow ``f_locals`` convention as a directly loaded
    ``Traceback``.
    """

    def __init__(self, root: Mapping[str, Any], index: Optional[int] = None, inbox: 'Optional[Inbox]' = None):
        if not isinstance(root, Mapping):
            raise TypeError(f'Ticket root must be a mapping, got {type(root).__name__}')
        self._root = root
        self.index = index
        self.inbox = inbox
        self._view: Optional[Traceback] = None

    @property
    def root(self) -> Mapping[str, Any]:
        return self._root

    def __repr__(self) -> str:
        return f'<Ticket index={self.index} root={self._root!r}>'

    def _iter_nodes(self) -> Iterator[tuple[int, Mapping[str, Any]]]:
        seen: set[int] = set()
        node: Any = self._root
        index = 0
        while node is not None:
            marker = id(node)
            if marker in seen:
                raise TracebackCycleError(f'Circular reference detected in ticket {self.index} at frame {index}.')
            seen.add(marker)
            yield index, node
            raw_next = node['tb_next']
            node = raw_next if raw_next else None
            index += 1

    def chain_length(self) -> int:
        return sum(1 for _ in self._iter_nodes())

    def entry_at(self, index: int) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        for current_index, node in self._iter_nodes():
            if current_index == index:
                return node, node['tb_frame']
        raise IndexError(f'Frame index {index} is out of range for ticket {self.index}')

    def frame_at(self, index: int) -> Mapping[str, Any]:
        return self.entry_at(index)[1]

    def summary_at(self, index: int) -> FrameSummary:
        for current_index, node in self._iter_nodes():
            if current_index == index:
                frame = node['tb_frame']
                code = frame['f_code']
                return FrameSummary(
                    index=current_index,
                    co_filename=code['co_filename'],
                    tb_lineno=int(node['tb_lineno']),
                    co_name=code['co_name'],
                    f_lineno=frame['f_lineno'],
                )
        raise IndexError(f'Frame index {index} is out of range for ticket {self.index}')

    def first_summary(self) -> FrameSummary:
        return self.summary_at(0)

    def middle_index(self) -> int:
        return (self.chain_length() - 1) // 2

    def middle_summary(self) -> FrameSummary:
        return self.summary_at(self.middle_index())

    def view(self) -> Traceback:
        """Return the cached :class:`~tblib.Traceback` view used for full exports."""
        if self._view is None:
            self._view = Traceback.from_dict(self._root)
        return self._view

    def as_dict(self) -> dict:
        """Export the complete, independent dictionary representation of this ticket."""
        return self.view().as_dict()

    def as_traceback(self):
        """Export a complete native traceback readable by the standard ``traceback`` module."""
        return self.view().as_traceback()

    export_dict = as_dict
    export_traceback = as_traceback


class Inbox:
    """
    A batch (收件台) of fault tickets.

    Args:
        tickets: Iterable of root traceback dictionaries, or pre-built :class:`Ticket`
            objects.  Dictionaries that share the same tail object keep sharing that single
            archived tail; the inbox never copies chains on open.
        name: Optional label for the batch, useful in diagnostics.
    """

    def __init__(self, tickets: Iterable[Any], *, name: Optional[str] = None):
        prepared = []
        for index, ticket in enumerate(tickets):
            if isinstance(ticket, Ticket):
                ticket.inbox = self
                if ticket.index is None:
                    ticket.index = index
                prepared.append(ticket)
            else:
                prepared.append(Ticket(ticket, index=index, inbox=self))
        self._tickets: tuple[Ticket, ...] = tuple(prepared)
        self.name = name

    @classmethod
    def open(cls, tickets: Iterable[Any], *, name: Optional[str] = None) -> 'Inbox':
        return cls(tickets, name=name)

    @classmethod
    def from_headers_and_tail(
        cls,
        headers: Iterable[Mapping[str, Any]],
        tail: Mapping[str, Any],
        *,
        name: Optional[str] = None,
    ) -> 'Inbox':
        """
        Build a batch from distinct head node dictionaries all referencing one shared tail.

        Each header is a ``tb`` node mapping (with ``tb_frame``/``tb_lineno``); a shallow
        copy of the header node is made and its ``tb_next`` is pointed at ``tail``.  The
        shared tail mapping itself is never copied.
        """
        roots = []
        for header in headers:
            root = dict(header)
            root['tb_next'] = tail
            roots.append(root)
        return cls(roots, name=name)

    def __len__(self) -> int:
        return len(self._tickets)

    def __iter__(self) -> Iterator[Ticket]:
        return iter(self._tickets)

    def __getitem__(self, index: int) -> Ticket:
        return self._tickets[index]

    def __repr__(self) -> str:
        return f'<Inbox name={self.name!r} tickets={len(self._tickets)}>'

    def inspect_ticket(self, ticket: Ticket, *, middle: bool = True) -> TicketReport:
        """
        Spot-check one ticket: total frame count plus the first and a middle frame.

        Any failure (notably a cyclic tail) is captured in the returned
        :class:`TicketReport` instead of propagating, so batch processing can continue.
        """
        try:
            length = ticket.chain_length()
            first = ticket.first_summary()
            middle_summary = ticket.middle_summary() if middle and length > 1 else first
            return TicketReport(ticket.index, True, length, first, middle_summary, None)
        except Exception as exc:
            return TicketReport(ticket.index, False, None, None, None, exc)

    def inspect_all(self, *, middle: bool = True) -> list[TicketReport]:
        """Spot-check every ticket, isolating unreadable ones."""
        return [self.inspect_ticket(ticket, middle=middle) for ticket in self]

    def export_dicts(self) -> Iterator[dict]:
        """Yield one complete exported dictionary per ticket, on demand."""
        for ticket in self:
            yield ticket.as_dict()

    def export_tracebacks(self) -> Iterator[Any]:
        """Yield one complete native traceback per ticket, on demand."""
        for ticket in self:
            yield ticket.as_traceback()

    def process(self, handler: Callable[[Ticket], Any]) -> list[tuple[Any, Any]]:
        """
        Run ``handler`` over every ticket.

        Returns a list of ``(status, value)`` pairs where status is ``'ok'`` with the
        handler result or ``'error'`` with the captured exception.  One bad ticket never
        aborts the batch.
        """
        results = []
        for ticket in self:
            try:
                results.append(('ok', handler(ticket)))
            except Exception as exc:
                results.append(('error', exc))
        return results

    def healthy_reports(self, *, middle: bool = True) -> list[TicketReport]:
        return [report for report in self.inspect_all(middle=middle) if report.ok]

    def broken_reports(self, *, middle: bool = True) -> list[TicketReport]:
        return [report for report in self.inspect_all(middle=middle) if not report.ok]


def open_inbox(tickets: Iterable[Any], *, name: Optional[str] = None) -> Inbox:
    """Convenience wrapper for :meth:`Inbox.open`."""
    return Inbox.open(tickets, name=name)


def inspect_tickets(tickets: Iterable[Any], *, middle: bool = True) -> list[TicketReport]:
    """Open ``tickets`` as an :class:`Inbox` and return one report per ticket."""
    return Inbox.open(tickets).inspect_all(middle=middle)
