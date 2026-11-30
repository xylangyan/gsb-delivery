"""Classification of archived observations against a UTC investigation window.

Instrument archives commonly store Ion timestamps with different amounts of
precision.  A field sheet may only contain a month (for example ``2020-03T``)
while a logger may contain a value to the second (for example
``2020-11-01T01:30:00-00:00``).  The receiver of a record also records the site
at which it was observed, which in turn identifies the local time zone that was
in force at the observation.

This module answers a single ingest question: *given an investigation window
expressed in UTC, which observations are definitely inside it, which are only
possibly inside it, and which are outside it?*

The answer is deliberately conservative:

* A timestamp whose original UTC offset is known denotes exactly the instant
  obtained from that offset.  The site's time zone is not used to second-guess
  the recorded offset.
* A timestamp whose original UTC offset is unknown (Ion ``-00:00``) denotes a
  local wall time.  The site's time zone is used to resolve that wall time to
  one or more UTC instants.  During a daylight-saving fall-back the same wall
  time occurs twice, so both instants are retained.  If the window contains
  only one of them the result is :attr:`Verdict.POSSIBLE`, never
  :attr:`Verdict.DEFINITE`.
* A wall time skipped by a daylight-saving spring-forward has no deliverable
  UTC instant.  Such a record gets :attr:`Verdict.GAP`, which is distinct from
  :attr:`Verdict.SITE_UNRESOLVED` (no usable site/time-zone information).
* Month, day, year, and minute precision denote local calendar ranges.  A
  month-only record denotes the entire local calendar month, from the first
  instant of the first day to (but not including) the first instant of the
  following month.

Windows are half-open: the start is included and the end is excluded.  Every
classification produces a :class:`Receipt` which retains the original Ion
:class:`~amazon.ion.core.Timestamp` unchanged, together with the precision,
whether the offset was originally known, the site information used, and the
candidate instants or UTC ranges.  Receipts can therefore be persisted (using
the existing Ion text/binary readers and writers) and recomputed later.

The module deliberately builds on the existing Ion readers and writers:
:func:`dump_receipts`, :func:`dumps_receipts`, :func:`load_observations`, and
:func:`loads_observations` are thin wrappers around
:mod:`amazon.ion.simpleion`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum
from typing import Any, Iterable, Mapping, Optional, Sequence, Tuple, Union

from amazon.ion.core import (
    TIMESTAMP_FRACTIONAL_SECONDS_FIELD,
    Timestamp,
    TimestampPrecision,
)

UTC = timezone.utc
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_SECONDS_PER_DAY = 86400
_MICROSECONDS_PER_SECOND = Decimal(1000000)
_MAX_SEARCH_PADDING = timedelta(hours=48)
_OFFSET_SAMPLE_STEP = timedelta(hours=6)


class Verdict(Enum):
    """The result of comparing an observation with an investigation window.

    ``DEFINITE`` means every instant the record can denote is inside the
    window.  ``POSSIBLE`` means at least one but not all of the record's
    candidate instants (or any part of its local calendar range) is inside the
    window.  ``EXCLUDED`` means no candidate lies inside the window.

    ``GAP`` is used when the record denotes a local wall time that does not
    exist because of a spring-forward transition.  ``SITE_UNRESOLVED`` is used
    when an offset-unknown record cannot be resolved because no usable site or
    time zone was supplied.
    """

    DEFINITE = 'definite'
    POSSIBLE = 'possible'
    EXCLUDED = 'excluded'
    GAP = 'gap'
    SITE_UNRESOLVED = 'site-unresolved'

    # Descriptive aliases.  These intentionally share the canonical values so
    # that callers can use the vocabulary that best fits their ingest code.
    INSIDE = 'definite'
    IN_WINDOW = 'definite'
    CERTAIN = 'definite'
    MAYBE = 'possible'
    UNCERTAIN = 'possible'
    OUTSIDE = 'excluded'
    NONEXISTENT = 'gap'
    NONEXISTENT_LOCAL_TIME = 'gap'
    MISSING_SITE = 'site-unresolved'
    NO_SITE = 'site-unresolved'
    INVALID_SITE = 'site-unresolved'
    UNRESOLVED_SITE = 'site-unresolved'

    @property
    def has_utc_interpretation(self) -> bool:
        """Whether the record mapped to at least one UTC instant or range.

        This is false for :attr:`GAP` and :attr:`SITE_UNRESOLVED`; it is true
        for ``EXCLUDED`` because an excluded record still has a definite UTC
        interpretation, just one outside the window.
        """
        return self in (Verdict.DEFINITE, Verdict.POSSIBLE, Verdict.EXCLUDED)

    @property
    def is_deliverable(self) -> bool:
        """Alias for :attr:`has_utc_interpretation`."""
        return self.has_utc_interpretation


@dataclass(frozen=True)
class InvestigationWindow:
    """A half-open UTC interval ``[start, end)``.

    ``start`` and ``end`` may be any :class:`datetime` values.  Naive values
    are interpreted as UTC; aware values are converted to UTC.  The start is
    inclusive and the end is exclusive.

    Raises:
        ValueError: If either value is not a datetime, or if ``start >= end``.
    """

    start: datetime
    end: datetime

    def __post_init__(self):
        if not isinstance(self.start, datetime) or not isinstance(self.end, datetime):
            raise TypeError('Investigation window boundaries must be datetimes.')
        start = _as_utc(self.start)
        end = _as_utc(self.end)
        if start >= end:
            raise ValueError('Investigation window start must be before its end.')
        object.__setattr__(self, 'start', start)
        object.__setattr__(self, 'end', end)

    @property
    def start_utc(self) -> datetime:
        return self.start

    @property
    def end_utc(self) -> datetime:
        return self.end

    @property
    def start_inclusive(self) -> datetime:
        return self.start

    @property
    def end_exclusive(self) -> datetime:
        return self.end

    def contains(self, instant: datetime) -> bool:
        """Returns whether a UTC instant is inside ``[start, end)``."""
        key = _datetime_key(_as_utc(instant))
        return _datetime_key(self.start) <= key < _datetime_key(self.end)


@dataclass(frozen=True)
class Site:
    """The site attached to an observation and the time zone used for it.

    Args:
        site_id: Identifier of the site/station, as recorded by the receiver.
        timezone: An IANA time-zone key (for example ``'America/New_York'``)
            or a :class:`datetime.tzinfo` instance.  IANA keys are resolved
            through :class:`zoneinfo.ZoneInfo`, which applies the historical
            daylight-saving rules in force at the observation time.
        basis: Free-form provenance describing where the site mapping came
            from (for example a site catalog version or receiving note).  It
            is copied to the receipt as the site basis that was used.
    """

    site_id: Optional[str]
    timezone: Union[str, tzinfo]
    basis: Optional[str] = None

    @property
    def id(self) -> Optional[str]:
        return self.site_id

    @property
    def zone(self) -> Union[str, tzinfo]:
        return self.timezone

    @property
    def timezone_name(self) -> Optional[str]:
        if isinstance(self.timezone, str):
            return self.timezone
        key = getattr(self.timezone, 'key', None)
        return key if key is not None else str(self.timezone)


class SiteCatalog:
    """A small site-id to time-zone catalog.

    The receiver can attach a site id to each record and provide one catalog
    for the ingest run.  A catalog-level ``basis`` is used when an individual
    site does not declare its own basis.
    """

    def __init__(self, sites: Optional[Mapping[str, Union[Site, str, tzinfo]]] = None,
                 basis: Optional[str] = None):
        self._sites = {}
        self.basis = basis
        if sites:
            for site_id, value in sites.items():
                self.add(site_id, value)

    def add(self, site_id: str, value: Union[Site, str, tzinfo], basis: Optional[str] = None) -> Site:
        if isinstance(value, Site):
            site = value
            if site.site_id is None:
                site = Site(site_id, site.timezone, site.basis)
        else:
            site = Site(site_id, value, basis)
        self._sites[site_id] = site
        return site

    def resolve(self, site: Union[Site, str, tzinfo, None]) -> Tuple[Optional[Site], Optional[str]]:
        """Resolves a site reference.

        Returns:
            A ``(site, error)`` pair.  On success ``error`` is ``None``.  On
            failure ``site`` is ``None`` and ``error`` explains why the site
            was not usable.
        """
        if site is None:
            return None, 'no site was supplied'
        if isinstance(site, Site):
            resolved = site
        elif isinstance(site, str):
            resolved = self._sites.get(site)
            if resolved is None:
                return None, 'site %r is not present in the site catalog' % (site,)
        else:
            return None, 'site must be a Site instance or a site id'
        if resolved.timezone is None:
            return None, 'site %r has no time zone' % (resolved.site_id,)
        if resolved.basis is None and self.basis is not None:
            resolved = Site(resolved.site_id, resolved.timezone, self.basis)
        try:
            _zone_info(resolved.timezone)
        except Exception as exc:
            return None, 'site %r has an unusable time zone %r: %s' % (
                resolved.site_id, resolved.timezone, exc)
        return resolved, None


@dataclass(frozen=True, init=False)
class Observation:
    """An archived observation and its attached site.

    Args:
        timestamp: The original Ion timestamp (any :class:`datetime`
            subclass).  It is retained verbatim.
        site: A :class:`Site`, a site id to resolve through a
            :class:`SiteCatalog`, or ``None``.
        record_id: Optional identifier carried through to the receipt.
    """

    timestamp: datetime
    site: Union[Site, str, tzinfo, None]
    record_id: Any

    def __init__(self, timestamp: Optional[datetime] = None,
                 site: Union[Site, str, tzinfo, None] = None,
                 record_id: Any = None,
                 value: Optional[datetime] = None,
                 time: Optional[datetime] = None):
        aliases = [item for item in (timestamp, value, time) if item is not None]
        if len(aliases) != 1:
            raise TypeError('Observation requires exactly one timestamp value.')
        timestamp = aliases[0]
        if not isinstance(timestamp, datetime):
            raise TypeError('Observation timestamp must be a datetime.')
        object.__setattr__(self, 'timestamp', timestamp)
        object.__setattr__(self, 'site', site)
        object.__setattr__(self, 'record_id', record_id)

    @property
    def value(self) -> datetime:
        return self.timestamp

    @property
    def time(self) -> datetime:
        return self.timestamp

    @property
    def original_timestamp(self) -> datetime:
        return self.timestamp


@dataclass(frozen=True)
class TimeRange:
    """A half-open UTC interval used for a precision-derived record range."""

    start: datetime
    end: datetime

    def __post_init__(self):
        start = _as_utc(self.start)
        end = _as_utc(self.end)
        if start >= end:
            raise ValueError('Time range start must be before its end.')
        object.__setattr__(self, 'start', start)
        object.__setattr__(self, 'end', end)


@dataclass(frozen=True)
class Receipt:
    """The per-record result of comparing an observation with a window.

    The receipt is a complete record of the classification inputs and output.
    It keeps the original Ion timestamp, the precision, whether the timestamp
    originally carried a known offset, the site and site basis used, the
    window, and the candidate instants or UTC ranges.  :meth:`reclassify`
    recomputes the verdict against a new window without losing any of that
    information.
    """

    record_id: Any
    timestamp: datetime
    precision: TimestampPrecision
    offset_known: bool
    offset: Optional[timedelta]
    site: Optional[Site]
    site_basis: Optional[str]
    timezone: Optional[str]
    verdict: Verdict
    window: InvestigationWindow
    site_ref: Union[Site, str, tzinfo, None] = None
    candidates: Tuple[datetime, ...] = ()
    candidate_offsets: Tuple[Optional[timedelta], ...] = ()
    ranges: Tuple[TimeRange, ...] = ()
    local_start: Optional[datetime] = None
    local_end: Optional[datetime] = None
    detail: Optional[str] = None

    @property
    def original_timestamp(self) -> datetime:
        return self.timestamp

    @property
    def site_id(self) -> Optional[str]:
        return self.site.site_id if self.site is not None else None

    @property
    def zone(self) -> Optional[str]:
        return self.timezone

    @property
    def status(self) -> Verdict:
        return self.verdict

    @property
    def definite(self) -> bool:
        return self.verdict is Verdict.DEFINITE

    @property
    def possible(self) -> bool:
        return self.verdict is Verdict.POSSIBLE

    @property
    def excluded(self) -> bool:
        return self.verdict is Verdict.EXCLUDED

    @property
    def is_gap(self) -> bool:
        return self.verdict is Verdict.GAP

    @property
    def site_unresolved(self) -> bool:
        return self.verdict is Verdict.SITE_UNRESOLVED

    @property
    def possible_instants(self) -> Tuple[datetime, ...]:
        """Alias for the candidate instants of an offset-unknown record."""
        return self.candidates

    def reclassify(self, window: Optional[InvestigationWindow] = None,
                   catalog: Optional[SiteCatalog] = None) -> 'Receipt':
        """Recomputes this receipt, optionally against a new window or catalog."""
        site = self.site if self.site is not None else self.site_ref
        observation = Observation(self.timestamp, site, self.record_id)
        return classify_observation(observation,
                                    window if window is not None else self.window,
                                    catalog)

    def recompute(self, window: Optional[InvestigationWindow] = None,
                  catalog: Optional[SiteCatalog] = None) -> 'Receipt':
        """Alias for :meth:`reclassify`."""
        return self.reclassify(window, catalog)

    def with_window(self, window: InvestigationWindow) -> 'Receipt':
        """Alias for :meth:`reclassify` with an explicit window."""
        return self.reclassify(window)

    def to_struct(self) -> dict:
        """Returns an Ion-struct-compatible mapping.

        Timestamps are the original :class:`~amazon.ion.core.Timestamp`
        objects, so the existing Ion writers preserve their precision and
        known/unknown offset exactly.  Candidate instants and ranges are
        additional UTC fields for review and recomputation.
        """
        struct = {
            'timestamp': self.timestamp,
            'precision': self.precision.name.lower() if self.precision is not None else None,
            'offset_known': self.offset_known,
            'offset_minutes': _offset_minutes(self.offset),
            'verdict': self.verdict.value,
            'window_start': _plain_timestamp(self.window.start),
            'window_end': _plain_timestamp(self.window.end),
            'candidates': [_plain_timestamp(value) for value in self.candidates],
            'candidate_offsets_minutes': [_offset_minutes(value) for value in self.candidate_offsets],
            'ranges': [{'start': _plain_timestamp(item.start),
                        'end': _plain_timestamp(item.end)} for item in self.ranges],
        }
        if self.record_id is not None:
            struct['record_id'] = self.record_id
        if self.site_ref is not None:
            struct['site'] = self.site_ref if isinstance(self.site_ref, str) else self.site_ref.site_id
        if self.site is not None:
            struct['site_id'] = self.site.site_id
            struct['site_basis'] = self.site_basis
            struct['timezone'] = self.timezone
        if self.local_start is not None:
            struct['local_start'] = _plain_datetime(self.local_start)
        if self.local_end is not None:
            struct['local_end'] = _plain_datetime(self.local_end)
        if self.detail is not None:
            struct['detail'] = self.detail
        return struct


def classify_observation(observation: Observation,
                         window: InvestigationWindow,
                         catalog: Optional[SiteCatalog] = None) -> Receipt:
    """Classifies one observation against a UTC investigation window.

    Args:
        observation: The observation, including its original Ion timestamp.
        window: The half-open UTC investigation window ``[start, end)``.
        catalog: Optional catalog used when ``observation.site`` is a site id.

    Returns:
        A :class:`Receipt` retaining the original timestamp and all evidence
        used in the determination.
    """
    if not isinstance(window, InvestigationWindow):
        window = _coerce_window(window)
    if not isinstance(observation, Observation):
        if isinstance(observation, datetime):
            observation = Observation(observation)
        else:
            raise TypeError('observation must be an Observation or datetime.')

    timestamp = observation.timestamp
    precision = _precision_of(timestamp)
    offset_known = timestamp.tzinfo is not None and timestamp.utcoffset() is not None
    offset = timestamp.utcoffset() if offset_known else None
    resolved_site, site_error = _resolve_site(observation.site, catalog)
    site_basis = resolved_site.basis if resolved_site is not None else None
    timezone_name = resolved_site.timezone_name if resolved_site is not None else None

    if precision is TimestampPrecision.SECOND:
        return _classify_instant(
            observation, window, precision, offset_known, offset,
            resolved_site, site_error, site_basis, timezone_name)

    return _classify_local_range(
        observation, window, precision, offset_known, offset,
        resolved_site, site_error, site_basis, timezone_name)


def classify_timestamp(timestamp: datetime,
                       window: InvestigationWindow,
                       site: Union[Site, str, tzinfo, None] = None,
                       catalog: Optional[SiteCatalog] = None,
                       record_id: Any = None) -> Receipt:
    """Convenience wrapper around :func:`classify_observation`."""
    return classify_observation(
        Observation(timestamp, site=site, record_id=record_id), window, catalog)


def classify_observations(observations: Iterable[Observation],
                          window: InvestigationWindow,
                          catalog: Optional[SiteCatalog] = None) -> Tuple[Receipt, ...]:
    """Classifies a sequence of observations, returning one receipt per record."""
    return tuple(classify_observation(item, window, catalog) for item in observations)


def reclassify_receipt(receipt: Receipt,
                       window: Optional[InvestigationWindow] = None) -> Receipt:
    """Recomputes a receipt, optionally against a new window."""
    if not isinstance(receipt, Receipt):
        raise TypeError('receipt must be a Receipt.')
    return receipt.reclassify(window)


def load_observations(fp,
                      timestamp_field: str = 'timestamp',
                      site_field: str = 'site',
                      record_id_field: str = 'record_id') -> Tuple[Observation, ...]:
    """Loads observations from an Ion stream using the existing Ion reader.

    Each top-level value must be a struct containing at least a timestamp
    field.  The site field may be a symbol/string site id or a struct with
    ``site_id``, ``timezone``/``zone``, and optional ``basis`` fields.
    """
    from amazon.ion import simpleion

    values = simpleion.load(fp, single_value=False, parse_eagerly=True)
    if isinstance(values, dict):
        values = [values]
    return tuple(_observation_from_struct(value, timestamp_field, site_field, record_id_field)
                 for value in values)


def loads_observations(data: Union[str, bytes],
                       timestamp_field: str = 'timestamp',
                       site_field: str = 'site',
                       record_id_field: str = 'record_id') -> Tuple[Observation, ...]:
    """Loads observations from Ion text or binary using the existing Ion reader."""
    from amazon.ion import simpleion

    values = simpleion.loads(data, single_value=False, parse_eagerly=True)
    if isinstance(values, dict):
        values = [values]
    return tuple(_observation_from_struct(value, timestamp_field, site_field, record_id_field)
                 for value in values)


def dump_receipts(receipts: Iterable[Receipt], fp, binary: bool = True) -> None:
    """Writes receipts as a stream of Ion structs using the existing writer."""
    from amazon.ion import simpleion

    simpleion.dump([receipt.to_struct() for receipt in receipts], fp,
                   binary=binary, sequence_as_stream=True)


def dumps_receipts(receipts: Iterable[Receipt], binary: bool = True):
    """Serializes receipts as Ion text or binary using the existing writer."""
    from amazon.ion import simpleion

    return simpleion.dumps([receipt.to_struct() for receipt in receipts],
                           binary=binary, sequence_as_stream=True)


def receipt_from_struct(value: Mapping[str, Any],
                        window: Optional[InvestigationWindow] = None,
                        catalog: Optional[SiteCatalog] = None) -> Receipt:
    """Rebuilds and recomputes a receipt from its Ion struct representation.

    If the receipt was written before its site could be resolved, the original
    site reference is retained under the ``site`` field and can be resolved by
    passing a completed ``catalog`` here.
    """
    if 'timestamp' not in value:
        raise ValueError('Receipt struct has no timestamp.')
    site = None
    site_id = value.get('site_id')
    timezone_value = value.get('timezone')
    if site_id is not None or timezone_value is not None:
        site = Site(site_id, timezone_value, value.get('site_basis'))
    else:
        site = _site_ref(value.get('site'))
    observation = Observation(value['timestamp'], site, value.get('record_id'))
    if window is None:
        if 'window_start' not in value or 'window_end' not in value:
            raise ValueError('Receipt struct has no window and no window was supplied.')
        window = InvestigationWindow(value['window_start'], value['window_end'])
    return classify_observation(observation, window, catalog)


def load_receipts(fp, window: Optional[InvestigationWindow] = None,
                  catalog: Optional[SiteCatalog] = None) -> Tuple[Receipt, ...]:
    """Loads receipt structs from Ion and recomputes them."""
    from amazon.ion import simpleion

    values = simpleion.load(fp, single_value=False, parse_eagerly=True)
    if isinstance(values, dict):
        values = [values]
    return tuple(receipt_from_struct(value, window, catalog) for value in values)


def loads_receipts(data: Union[str, bytes],
                   window: Optional[InvestigationWindow] = None,
                   catalog: Optional[SiteCatalog] = None) -> Tuple[Receipt, ...]:
    """Loads receipt structs from Ion text or binary and recomputes them."""
    from amazon.ion import simpleion

    values = simpleion.loads(data, single_value=False, parse_eagerly=True)
    if isinstance(values, dict):
        values = [values]
    return tuple(receipt_from_struct(value, window, catalog) for value in values)


class ArchiveClassifier:
    """A reusable classifier bound to a site catalog.

    This is convenient for an ingest script that processes many records with
    the same catalog::

        classifier = ArchiveClassifier(catalog)
        receipts = classifier.classify(observations, window)
    """

    def __init__(self, catalog: Optional[SiteCatalog] = None):
        self.catalog = catalog

    def classify(self, observation: Observation,
                 window: InvestigationWindow) -> Receipt:
        return classify_observation(observation, window, self.catalog)

    def classify_all(self, observations: Iterable[Observation],
                     window: InvestigationWindow) -> Tuple[Receipt, ...]:
        return classify_observations(observations, window, self.catalog)


# Backwards-friendly short aliases.
classify = classify_observation
classify_record = classify_observation
classify_records = classify_observations


# ---------------------------------------------------------------------------
# Classification internals


def _classify_instant(observation, window, precision, offset_known, offset,
                      site, site_error, site_basis, timezone_name):
    timestamp = observation.timestamp
    naive_local = _naive_timestamp(timestamp)
    fraction = _fractional_seconds(timestamp)

    if offset_known:
        instant = _instant_from_known_offset(naive_local, fraction, offset)
        key = _instant_key(naive_local, fraction, offset)
        verdict = _verdict_for_keys((key,), window)
        return Receipt(
            record_id=observation.record_id,
            timestamp=timestamp,
            precision=precision,
            offset_known=True,
            offset=offset,
            site=site,
            site_basis=site_basis,
            timezone=timezone_name,
            verdict=verdict,
            window=window,
            site_ref=observation.site,
            candidates=(instant,),
            candidate_offsets=(offset,),
            local_start=naive_local,
            detail='offset was present on the original Ion timestamp',
        )

    if site is None:
        return Receipt(
            record_id=observation.record_id,
            timestamp=timestamp,
            precision=precision,
            offset_known=False,
            offset=None,
            site=None,
            site_basis=None,
            timezone=None,
            verdict=Verdict.SITE_UNRESOLVED,
            window=window,
            site_ref=observation.site,
            local_start=naive_local,
            detail=site_error,
        )

    zone = _zone_info(site.timezone)
    candidates = _fold_candidates(zone, naive_local, fraction)
    if not candidates:
        return Receipt(
            record_id=observation.record_id,
            timestamp=timestamp,
            precision=precision,
            offset_known=False,
            offset=None,
            site=site,
            site_basis=site_basis,
            timezone=timezone_name,
            verdict=Verdict.GAP,
            window=window,
            local_start=naive_local,
            detail='local time does not exist at site %r because of a spring-forward transition'
                   % (site.site_id,),
        )

    instants = tuple(item[0] for item in candidates)
    candidate_offsets = tuple(item[1] for item in candidates)
    keys = tuple(_datetime_key(item) for item in instants)
    verdict = _verdict_for_keys(keys, window)
    return Receipt(
        record_id=observation.record_id,
        timestamp=timestamp,
        precision=precision,
        offset_known=False,
        offset=None,
        site=site,
        site_basis=site_basis,
        timezone=timezone_name,
        verdict=verdict,
        window=window,
        candidates=instants,
        candidate_offsets=candidate_offsets,
        local_start=naive_local,
        detail='original Ion offset was unknown; site time zone applied',
    )


def _classify_local_range(observation, window, precision, offset_known, offset,
                          site, site_error, site_basis, timezone_name):
    timestamp = observation.timestamp
    local_start, local_end = _local_calendar_range(timestamp, precision)

    if offset_known:
        ranges = (_range_from_known_offset(local_start, local_end, offset),)
        verdict = _verdict_for_ranges(ranges, window)
        detail = 'offset was present on the original Ion timestamp'
        return Receipt(
            record_id=observation.record_id,
            timestamp=timestamp,
            precision=precision,
            offset_known=True,
            offset=offset,
            site=site,
            site_basis=site_basis,
            timezone=timezone_name,
            verdict=verdict,
            window=window,
            site_ref=observation.site,
            ranges=ranges,
            local_start=local_start,
            local_end=local_end,
            detail=detail,
        )

    if site is None:
        return Receipt(
            record_id=observation.record_id,
            timestamp=timestamp,
            precision=precision,
            offset_known=False,
            offset=None,
            site=None,
            site_basis=None,
            timezone=None,
            verdict=Verdict.SITE_UNRESOLVED,
            window=window,
            site_ref=observation.site,
            local_start=local_start,
            local_end=local_end,
            detail=site_error,
        )

    zone = _zone_info(site.timezone)
    ranges = tuple(_local_interval_ranges(zone, local_start, local_end))
    if not ranges:
        return Receipt(
            record_id=observation.record_id,
            timestamp=timestamp,
            precision=precision,
            offset_known=False,
            offset=None,
            site=site,
            site_basis=site_basis,
            timezone=timezone_name,
            verdict=Verdict.GAP,
            window=window,
            local_start=local_start,
            local_end=local_end,
            detail='local calendar range has no deliverable UTC instants at site %r'
                   % (site.site_id,),
        )

    return Receipt(
        record_id=observation.record_id,
        timestamp=timestamp,
        precision=precision,
        offset_known=False,
        offset=None,
        site=site,
        site_basis=site_basis,
        timezone=timezone_name,
        verdict=_verdict_for_ranges(ranges, window),
        window=window,
        ranges=ranges,
        local_start=local_start,
        local_end=local_end,
        detail='original Ion offset was unknown; site time zone applied to the local calendar range',
    )


def _verdict_for_keys(keys: Sequence[Decimal], window: InvestigationWindow) -> Verdict:
    start = _datetime_key(window.start)
    end = _datetime_key(window.end)
    inside = tuple(start <= key < end for key in keys)
    if all(inside):
        return Verdict.DEFINITE
    if any(inside):
        return Verdict.POSSIBLE
    return Verdict.EXCLUDED


def _verdict_for_ranges(ranges: Sequence[TimeRange], window: InvestigationWindow) -> Verdict:
    start = _datetime_key(window.start)
    end = _datetime_key(window.end)
    inside = []
    for item in ranges:
        range_start = _datetime_key(item.start)
        range_end = _datetime_key(item.end)
        inside.append(start <= range_start and range_end <= end)
    if all(inside):
        return Verdict.DEFINITE
    if any(_range_overlaps(item, start, end) for item in ranges):
        return Verdict.POSSIBLE
    return Verdict.EXCLUDED


def _range_overlaps(item: TimeRange, window_start: Decimal, window_end: Decimal) -> bool:
    return _datetime_key(item.start) < window_end and _datetime_key(item.end) > window_start


def _coerce_window(window: Any) -> InvestigationWindow:
    if isinstance(window, InvestigationWindow):
        return window
    if isinstance(window, (tuple, list)) and len(window) == 2:
        return InvestigationWindow(window[0], window[1])
    raise TypeError('window must be an InvestigationWindow or a (start, end) pair.')


def _precision_of(timestamp: datetime) -> TimestampPrecision:
    precision = getattr(timestamp, 'precision', None)
    if precision is None:
        return TimestampPrecision.SECOND
    return precision


def _fractional_seconds(timestamp: datetime) -> Decimal:
    fraction = getattr(timestamp, TIMESTAMP_FRACTIONAL_SECONDS_FIELD, None)
    if fraction is not None:
        return Decimal(fraction)
    return Decimal(timestamp.microsecond).scaleb(-6)


def _naive_timestamp(timestamp: datetime) -> datetime:
    return datetime(timestamp.year, timestamp.month, timestamp.day,
                    timestamp.hour, timestamp.minute, timestamp.second,
                    timestamp.microsecond)


def _instant_from_known_offset(naive_local: datetime, fraction: Decimal,
                               offset: timedelta) -> datetime:
    base = naive_local.replace(microsecond=0) - offset
    base = base.replace(tzinfo=UTC)
    return base + _microseconds_for_fraction(fraction)


def _range_from_known_offset(local_start: datetime, local_end: datetime,
                             offset: timedelta) -> TimeRange:
    return TimeRange((local_start - offset).replace(tzinfo=UTC),
                     (local_end - offset).replace(tzinfo=UTC))


def _fold_candidates(zone: tzinfo, naive_local: datetime,
                     fraction: Decimal) -> Tuple[Tuple[datetime, timedelta], ...]:
    """Returns the distinct UTC instants denoted by a local wall time.

    Both PEP 495 folds are considered.  A candidate is kept only when
    converting it back to the site's zone reproduces the original wall time;
    this rejects wall times that fall in a spring-forward gap.  Duplicate
    instants (the normal, non-ambiguous case) are removed.
    """
    base = naive_local.replace(microsecond=0)
    candidates = []
    seen = set()
    for fold in (0, 1):
        aware = base.replace(tzinfo=zone, fold=fold)
        utc = aware.astimezone(UTC)
        roundtrip = utc.astimezone(zone).replace(tzinfo=None)
        if roundtrip != base:
            continue
        instant = utc + _microseconds_for_fraction(fraction)
        if instant in seen:
            continue
        seen.add(instant)
        candidates.append((instant, aware.utcoffset()))
    candidates.sort(key=lambda item: item[0])
    return tuple(candidates)


def _local_calendar_range(timestamp: datetime,
                          precision: TimestampPrecision) -> Tuple[datetime, datetime]:
    year = timestamp.year
    month = timestamp.month
    day = timestamp.day
    if precision is TimestampPrecision.YEAR:
        start = datetime(year, 1, 1)
        end = datetime(year + 1, 1, 1) if year < datetime.max.year else datetime.max
    elif precision is TimestampPrecision.MONTH:
        start = datetime(year, month, 1)
        end = _next_month(start)
    elif precision is TimestampPrecision.DAY:
        start = datetime(year, month, day)
        end = _add_day(start)
    elif precision is TimestampPrecision.MINUTE:
        start = datetime(year, month, day, timestamp.hour, timestamp.minute)
        end = start + timedelta(minutes=1)
    else:
        raise ValueError('Precision %r does not denote a local calendar range.' % (precision,))
    return start, end


def _next_month(value: datetime) -> datetime:
    if value.month == 12:
        if value.year == datetime.max.year:
            return datetime.max
        return value.replace(year=value.year + 1, month=1)
    return value.replace(month=value.month + 1)


def _add_day(value: datetime) -> datetime:
    try:
        return value + timedelta(days=1)
    except OverflowError:
        return datetime.max


def _local_interval_ranges(zone: tzinfo, local_start: datetime,
                           local_end: datetime) -> Tuple[TimeRange, ...]:
    """Maps a half-open local calendar interval to UTC range(s).

    The mapping is exact across daylight-saving transitions.  A fall-back
    transition can split one local interval into two UTC intervals; a
    spring-forward gap can make a local interval have no corresponding UTC
    instants at all.
    """
    search_start = _safe_shift(local_start.replace(tzinfo=UTC), -_MAX_SEARCH_PADDING)
    search_end = _safe_shift(local_end.replace(tzinfo=UTC), _MAX_SEARCH_PADDING)

    ranges = []
    for segment_start, segment_end, offset in _offset_segments(zone, search_start, search_end):
        local_segment_start = (segment_start + offset).replace(tzinfo=None)
        local_segment_end = (segment_end + offset).replace(tzinfo=None)
        overlap_start = max(local_start, local_segment_start)
        overlap_end = min(local_end, local_segment_end)
        if overlap_start >= overlap_end:
            continue
        utc_start = (overlap_start - offset).replace(tzinfo=UTC)
        utc_end = (overlap_end - offset).replace(tzinfo=UTC)
        if utc_start >= utc_end:
            continue
        ranges.append(TimeRange(utc_start, utc_end))

    return tuple(_merge_ranges(ranges))


def _offset_segments(zone: tzinfo, start: datetime, end: datetime):
    """Yields ``(utc_start, utc_end, offset)`` for constant-offset segments."""
    if start >= end:
        return
    boundaries = [start]
    previous = start
    previous_offset = _offset_at(zone, start)
    sample = start
    while sample < end:
        sample = min(sample + _OFFSET_SAMPLE_STEP, end)
        current_offset = _offset_at(zone, sample)
        if current_offset != previous_offset:
            transition = _find_transition(zone, previous, sample, previous_offset)
            if transition > boundaries[-1] and transition < end:
                boundaries.append(transition)
            previous_offset = current_offset
        previous = sample
    boundaries.append(end)

    for index in range(len(boundaries) - 1):
        segment_start = boundaries[index]
        segment_end = boundaries[index + 1]
        if segment_start >= segment_end:
            continue
        offset = _offset_at(zone, segment_start)
        yield segment_start, segment_end, offset


def _find_transition(zone: tzinfo, low: datetime, high: datetime,
                     low_offset: timedelta) -> datetime:
    while high - low > _MICROSECOND:
        midpoint = low + (high - low) / 2
        if _offset_at(zone, midpoint) == low_offset:
            low = midpoint
        else:
            high = midpoint
    return high


def _offset_at(zone: tzinfo, instant: datetime) -> timedelta:
    return instant.astimezone(zone).utcoffset()


def _merge_ranges(ranges: Sequence[TimeRange]) -> Tuple[TimeRange, ...]:
    if not ranges:
        return ()
    ordered = sorted(ranges, key=lambda item: item.start)
    merged = [ordered[0]]
    for item in ordered[1:]:
        previous = merged[-1]
        if item.start <= previous.end:
            if item.end > previous.end:
                merged[-1] = TimeRange(previous.start, item.end)
        else:
            merged.append(item)
    return tuple(merged)


def _datetime_key(value: datetime) -> Decimal:
    utc = _as_utc(value)
    delta = utc - _EPOCH
    return (Decimal(delta.days * _SECONDS_PER_DAY + delta.seconds)
            + Decimal(delta.microseconds) / _MICROSECONDS_PER_SECOND)


def _instant_key(naive_local: datetime, fraction: Decimal,
                 offset: timedelta) -> Decimal:
    delta = naive_local.replace(microsecond=0, tzinfo=UTC) - offset - _EPOCH
    return Decimal(delta.days * _SECONDS_PER_DAY + delta.seconds) + Decimal(fraction)


def _microseconds_for_fraction(fraction: Decimal) -> timedelta:
    if not fraction:
        return timedelta(0)
    return timedelta(microseconds=int(fraction * _MICROSECONDS_PER_SECOND))


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _safe_shift(value: datetime, delta: timedelta) -> datetime:
    try:
        return value + delta
    except OverflowError:
        return datetime.max.replace(tzinfo=UTC) if delta.total_seconds() > 0 \
            else datetime.min.replace(tzinfo=UTC)


def _zone_info(value: Union[str, tzinfo]) -> tzinfo:
    if isinstance(value, str):
        from zoneinfo import ZoneInfo
        return ZoneInfo(value)
    if isinstance(value, tzinfo):
        return value
    raise TypeError('Not a time zone: %r' % (value,))


def _resolve_site(site: Union[Site, str, tzinfo, None],
                  catalog: Optional[SiteCatalog]) -> Tuple[Optional[Site], Optional[str]]:
    if isinstance(site, Site) or site is None:
        return SiteCatalog().resolve(site)
    if isinstance(site, tzinfo):
        return SiteCatalog().resolve(Site(None, site))
    if isinstance(site, str):
        if _looks_like_timezone(site):
            return SiteCatalog().resolve(Site(None, site))
        if catalog is None:
            return None, 'site %r was supplied but no site catalog was provided' % (site,)
        return catalog.resolve(site)
    return None, 'site must be a Site instance, a site id, or a tzinfo'


def _looks_like_timezone(value: str) -> bool:
    if '/' not in value and value.upper() not in ('UTC', 'GMT'):
        return False
    try:
        _zone_info(value)
        return True
    except Exception:
        return False


def _offset_minutes(value: Optional[timedelta]) -> Optional[int]:
    if value is None:
        return None
    return int(value.total_seconds() // 60)


def _plain_timestamp(value: datetime) -> Timestamp:
    """Converts a UTC instant to a second-precision Ion timestamp.

    Using an explicit second-precision timestamp keeps the auxiliary receipt
    fields unambiguous.  The record's original timestamp is stored separately
    and is never replaced by these derived values.
    """
    return Timestamp(
        value.year, value.month, value.day,
        value.hour, value.minute, value.second,
        value.microsecond, UTC, precision=TimestampPrecision.SECOND)


def _plain_datetime(value: datetime) -> datetime:
    """Converts a local wall time to a naive utc/none datetime for Ion output."""
    return value.replace(tzinfo=None)


def _observation_from_struct(value: Mapping[str, Any], timestamp_field: str,
                             site_field: str, record_id_field: str) -> Observation:
    if not isinstance(value, Mapping):
        raise TypeError('Observation records must be Ion structs.')
    if timestamp_field not in value:
        raise ValueError('Observation struct has no %r field.' % (timestamp_field,))
    site_value = value.get(site_field)
    site = None
    if isinstance(site_value, Mapping):
        site_id = site_value.get('site_id', site_value.get('id'))
        zone = site_value.get('timezone', site_value.get('zone'))
        site = Site(site_id, zone, site_value.get('basis'))
    elif site_value is not None:
        site = _site_ref(site_value)
    return Observation(value[timestamp_field], site, value.get(record_id_field))


def _site_ref(value: Any) -> Union[Site, str, tzinfo, None]:
    if value is None or isinstance(value, Site):
        return value
    if isinstance(value, str):
        return value
    text = getattr(value, 'text', None)
    if isinstance(text, str):
        return text
    return value
