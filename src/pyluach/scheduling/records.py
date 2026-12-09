"""Immutable domain records for the joint pavilion scheduling task book.

Every record is a frozen dataclass.  UTC instants are always timezone aware
and normalised to :data:`datetime.timezone.utc`.  Calendar conversion and the
Adar / Adar II leap-year resolution rely on :mod:`pyluach.dates`.
"""

from dataclasses import dataclass, replace
from datetime import date as date_cls
from datetime import datetime, timezone
from typing import Optional, Tuple

from pyluach.dates import GregorianDate, HebrewDate


def _utc(instant):
    """Return ``instant`` as a timezone aware UTC datetime."""
    if not isinstance(instant, datetime):
        raise TypeError('UTC instants must be datetime instances.')
    if instant.tzinfo is None:
        raise ValueError('UTC instants must be timezone aware.')
    return instant.astimezone(timezone.utc)


@dataclass(frozen=True)
class MemorialDay:
    """A memorial day registered on both calendars.

    The Hebrew date is the canonical registration.  The equivalent Gregorian
    date is derived with pyluach so the two can never disagree.

    Attributes
    ----------
    hebrew : HebrewDate
    gregorian : GregorianDate
    source_calendar : str
        ``'hebrew'`` or ``'gregorian'`` depending on which calendar the
        original registration used.
    """

    hebrew: HebrewDate
    gregorian: GregorianDate
    source_calendar: str = 'hebrew'

    @classmethod
    def from_hebrew(cls, year, month, day):
        """Build a memorial day from a Hebrew date (year, month, day)."""
        hebrew = HebrewDate(year, month, day)
        return cls(hebrew, hebrew.to_greg(), 'hebrew')

    @classmethod
    def from_gregorian(cls, year, month, day):
        """Build a memorial day from a Gregorian date (year, month, day)."""
        gregorian = GregorianDate(year, month, day)
        return cls(gregorian.to_heb(), gregorian, 'gregorian')

    @property
    def memorial_year(self):
        """The Hebrew year that identifies the commemoration cycle."""
        return self.hebrew.year

    @property
    def is_leap_year(self):
        """Whether the Hebrew year is a leap year."""
        from pyluach.utils import _is_leap
        return _is_leap(self.hebrew.year)

    def month_name(self, hebrew=False):
        """Return the month name, resolving the Adar leap-month renaming."""
        return self.hebrew.month_name(hebrew)

    @property
    def key(self):
        """Stable identity of the Hebrew day."""
        return self.hebrew.tuple()


@dataclass(frozen=True)
class BoundaryTransition:
    """One row of a pavilion's day-boundary (sunset) approval table.

    The pavilion's business day changes at ``at_utc``.  Every instant at or
    after ``at_utc`` already belongs to ``local_date`` (the next local day),
    even though the Gregorian date may not have rolled over at midnight.

    Attributes
    ----------
    pavilion_id : str
    at_utc : datetime
        The UTC instant of sunset at which the business day changes.
    local_date : datetime.date
        The local business date that begins at ``at_utc``.
    source : str
        Human readable reference to the approving table, kept so the day
        boundary source is always traceable.
    """

    pavilion_id: str
    at_utc: datetime
    local_date: date_cls
    source: str = ''

    def __post_init__(self):
        object.__setattr__(self, 'at_utc', _utc(self.at_utc))
        if not isinstance(self.local_date, date_cls):
            raise TypeError('local_date must be a datetime.date.')


@dataclass(frozen=True)
class OperatingWindow:
    """A real operating window with a finite capacity.

    Attributes
    ----------
    window_id : str
    pavilion_id : str
    start_utc, end_utc : datetime
        Half-open UTC interval ``[start_utc, end_utc)``.
    capacity : int
        Maximum number of reservations the window can hold.
    """

    window_id: str
    pavilion_id: str
    start_utc: datetime
    end_utc: datetime
    capacity: int

    def __post_init__(self):
        object.__setattr__(self, 'start_utc', _utc(self.start_utc))
        object.__setattr__(self, 'end_utc', _utc(self.end_utc))
        if self.end_utc <= self.start_utc:
            raise ValueError('Window must end after it starts.')
        if self.capacity < 0:
            raise ValueError('Capacity cannot be negative.')

    def contains(self, instant):
        """Return whether the window contains the UTC instant."""
        return self.start_utc <= _utc(instant) < self.end_utc

    def intersects(self, start_utc, end_utc):
        """Return whether the window overlaps the given UTC interval."""
        return (
            self.start_utc < _utc(end_utc)
            and _utc(start_utc) < self.end_utc
        )

    def with_interval(self, start_utc, end_utc):
        """Return a copy with a new interval, keeping id and capacity."""
        return replace(self, start_utc=start_utc, end_utc=end_utc)


@dataclass(frozen=True)
class Closure:
    """A closed UTC interval scoped to explicitly linked reservations.

    Only the request numbers in ``linked_request_numbers`` are affected;
    reservations unrelated to the closure ticket keep their signed dates.
    """

    closure_id: str
    pavilion_id: str
    start_utc: datetime
    end_utc: datetime
    linked_request_numbers: Tuple[str, ...] = ()
    reason: str = ''

    def __post_init__(self):
        object.__setattr__(self, 'start_utc', _utc(self.start_utc))
        object.__setattr__(self, 'end_utc', _utc(self.end_utc))
        if self.end_utc <= self.start_utc:
            raise ValueError('Closure must end after it starts.')
        object.__setattr__(
            self,
            'linked_request_numbers',
            tuple(self.linked_request_numbers),
        )

    def affects(self, request_number):
        """Return whether the closure ticket links the given request."""
        return request_number in self.linked_request_numbers


@dataclass(frozen=True)
class ClosureTicket:
    """A signed ticket recording a temporary :class:`Closure`."""

    ticket_id: str
    closure: Closure
    issued_utc: datetime
    evidence: str = ''

    def __post_init__(self):
        object.__setattr__(self, 'issued_utc', _utc(self.issued_utc))


@dataclass(frozen=True)
class Permit:
    """One row of a pavilion's approval (permit) table.

    A permit authorises one real operating :class:`OperatingWindow` on a local
    business day and points at the boundary transition that defines the day.
    Replacement permits issued after a closure list the requests they replace.

    Attributes
    ----------
    permit_id : str
    pavilion_id : str
    business_day_local : datetime.date
    window : OperatingWindow
    boundary : BoundaryTransition or None
        The day-boundary row that maps the window's UTC instants to the local
        business day.
    replaces : tuple of str
        Request numbers this permit replaces (closure replacement permits).
    approved_utc : datetime or None
    """

    permit_id: str
    pavilion_id: str
    business_day_local: date_cls
    window: OperatingWindow
    boundary: Optional[BoundaryTransition] = None
    replaces: Tuple[str, ...] = ()
    approved_utc: Optional[datetime] = None

    def __post_init__(self):
        if self.window.pavilion_id != self.pavilion_id:
            raise ValueError('Permit and window pavilion must match.')
        if (
            self.boundary is not None
            and self.boundary.pavilion_id != self.pavilion_id
        ):
            raise ValueError('Permit and boundary pavilion must match.')
        object.__setattr__(self, 'replaces', tuple(self.replaces))
        if self.approved_utc is not None:
            object.__setattr__(
                self, 'approved_utc', _utc(self.approved_utc)
            )

    def replaces_request(self, request_number):
        """Return whether this is a replacement permit for the request."""
        return request_number in self.replaces


@dataclass(frozen=True)
class VisitRequest:
    """An incoming commemoration ticket (one stable appointment number).

    Attributes
    ----------
    request_number : str
        Stable appointment number on the pavilion's own books.
    pavilion_id : str
        The pavilion that received the ticket.
    visitor_id : str
        Unified visitor number shared across both pavilions.
    memorial : MemorialDay
    original_utc : datetime
        The original UTC instant carried by the incoming ticket.
    priority : int
        Ticket priority; smaller numbers are higher priority.
    cross_reference : str or None
        The appointment number of the matching ticket at the other pavilion
        for a cross-pavilion reservation.
    evidence : str
        Free-text linkage evidence (batch id, paper ledger reference, ...).
    """

    request_number: str
    pavilion_id: str
    visitor_id: str
    memorial: MemorialDay
    original_utc: datetime
    priority: int = 100
    cross_reference: Optional[str] = None
    evidence: str = ''

    def __post_init__(self):
        object.__setattr__(self, 'original_utc', _utc(self.original_utc))

    @property
    def memorial_year(self):
        """The commemoration year (Hebrew year of the memorial day)."""
        return self.memorial.memorial_year

    @property
    def dedup_key(self):
        """One visitor may only be served once per memorial year."""
        return (self.visitor_id, self.memorial_year)


@dataclass(frozen=True)
class LedgerVersion:
    """An immutable, reopenable historical version of all the input books.

    Versions are append-only: amend a closed version with :meth:`amend`, which
    returns a new version pointing back at its parent.  A closure ticket only
    needs to carry its linked requests and time segment; unrelated signed
    dates are not required to reopen a version.
    """

    version_id: str
    created_utc: datetime
    requests: Tuple[VisitRequest, ...] = ()
    permits: Tuple[Permit, ...] = ()
    closure_tickets: Tuple[ClosureTicket, ...] = ()
    boundaries: Tuple[BoundaryTransition, ...] = ()
    note: str = ''
    parent_version: Optional[str] = None

    def __post_init__(self):
        object.__setattr__(self, 'created_utc', _utc(self.created_utc))
        object.__setattr__(self, 'requests', tuple(self.requests))
        object.__setattr__(self, 'permits', tuple(self.permits))
        object.__setattr__(
            self, 'closure_tickets', tuple(self.closure_tickets)
        )
        object.__setattr__(self, 'boundaries', tuple(self.boundaries))

    def amend(
        self,
        version_id,
        created_utc,
        requests=None,
        permits=None,
        closure_tickets=None,
        boundaries=None,
        note='',
    ):
        """Return a child version replacing only the supplied books."""
        return LedgerVersion(
            version_id=version_id,
            created_utc=created_utc,
            requests=self.requests if requests is None else tuple(requests),
            permits=self.permits if permits is None else tuple(permits),
            closure_tickets=(
                self.closure_tickets
                if closure_tickets is None
                else tuple(closure_tickets)
            ),
            boundaries=(
                self.boundaries if boundaries is None else tuple(boundaries)
            ),
            note=note,
            parent_version=self.version_id,
        )
