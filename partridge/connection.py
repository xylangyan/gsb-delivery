"""Joint boarding/alighting opportunity ranges between two stops.

This module answers a question that per-stop paperwork cannot: over the real
trips of one GTFS service day, how many *joint* boarding opportunities connect
an origin stop to a destination stop, and what is the smallest and largest
plausible count once paper observations (tickets) are reconciled?

Why a dedicated module
----------------------
A frequency-based trip (``frequencies.txt``) only declares a headway; the
actual vehicles are materialized by repeating the trip at ``start_time + k *
headway_secs`` offsets. Counting opportunities separately at each stop
overstates what a single, consistent set of real vehicles can deliver, because
the two per-stop maxima are generally not reachable by the same trips at the
same time. This module expands every trip once and pairs origin/destination
stop events on the *same* trip so the minimum and maximum share one replayable
set of vehicles.

Service-day semantics
---------------------
GTFS times are seconds since noon-minus-twelve-hours and may exceed 24 hours.
A trip that departs before midnight and reaches the downstream stop after
midnight still belongs to its original service day. Service days are taken
from ``calendar.txt`` / ``calendar_dates.txt`` and post-midnight stop times are
left untouched (e.g. ``25:30:00`` stays 91800 seconds), preserving the original
GTFS definition of an exact time row.
"""

import datetime
import math
import os
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from typing import (
    Any,
    DefaultDict,
    Dict,
    FrozenSet,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

import pandas as pd

from .readers import DAY_NAMES, load_raw_feed
from .gtfs import Feed
from .parsers import parse_date, parse_time


# Observation types carried by a supplemental paper ticket.
PRESENT = "present"      # a vehicle was confirmed at the stop
ABSENT = "absent"        # no vehicle was confirmed at the stop
COMBINED = "combined"    # a combined total across the two stops/lines

_OBSERVATION_TYPES = frozenset((PRESENT, ABSENT, COMBINED))

# Files that have to be opened once to build a connection range.
_SOURCE_FILES = (
    "calendar.txt",
    "calendar_dates.txt",
    "trips.txt",
    "stop_times.txt",
    "frequencies.txt",
    "stops.txt",
)


class FrequencyOccurrence(NamedTuple):
    """One materialized vehicle of a frequency-based trip."""

    start_time: float
    end_time: float
    headway_secs: int
    exact_times: int
    offset: float

    @property
    def origin_departure(self) -> float:
        return self.start_time + self.offset


class Connection(NamedTuple):
    """A single, replayable joint boarding/alighting opportunity."""

    origin: str
    destination: str
    date: datetime.date
    trip_id: str
    service_id: str
    route_id: str
    origin_departure: float
    destination_arrival: float
    mode: str
    frequencies: Optional[FrequencyOccurrence] = None


class StopObservation(NamedTuple):
    """A replayable first/last stop event backing an endpoint of a range."""

    stop_id: str
    date: datetime.date
    trip_id: str
    service_id: str
    route_id: str
    arrival: float
    departure: float
    stop_sequence: int


class Conflict(NamedTuple):
    """A contradiction discovered while reconciling paper tickets."""

    kind: str
    message: str
    affected_stops: Tuple[str, ...]


@dataclass(frozen=True)
class SupplementalTicket:
    """A later paper observation that may be retracted on review."""

    ticket_id: str
    stop_id: str
    observation_type: str
    effective_date: datetime.date
    review_cost: float = 1.0
    source_row: int = -1

    def __post_init__(self) -> None:
        if self.observation_type not in _OBSERVATION_TYPES:
            raise ValueError(
                "observation_type must be one of {}; got {!r}".format(
                    sorted(_OBSERVATION_TYPES), self.observation_type
                )
            )
        object.__setattr__(self, "ticket_id", str(self.ticket_id))
        object.__setattr__(self, "stop_id", str(self.stop_id))
        object.__setattr__(self, "review_cost", float(self.review_cost))
        object.__setattr__(self, "source_row", int(self.source_row))


@dataclass(frozen=True)
class ConnectionRange:
    """Minimum and maximum joint opportunity counts for one stop pair/day."""

    origin: str
    destination: str
    date: datetime.date
    minimum: int
    maximum: int
    base_min: int
    base_max: int
    ticket_count: int
    evidence: Tuple[Connection, ...]
    endpoint_observations: Tuple[StopObservation, ...]
    conflicts: Tuple[Conflict, ...] = field(default=())

    @property
    def span(self) -> int:
        return self.maximum - self.minimum


@dataclass(frozen=True)
class ConnectionReconciliation:
    """The least-cost feasible plan after paper tickets are reconciled."""

    connection_range: ConnectionRange
    tickets: Tuple[SupplementalTicket, ...]
    retracted: Tuple[SupplementalTicket, ...]
    retained: Tuple[SupplementalTicket, ...]
    total_review_cost: float
    conflicts: Tuple[Conflict, ...]

    @property
    def feasible(self) -> bool:
        """True when every scoped ticket could be kept without retraction."""
        return not self.retracted


class ConnectionReconciliationError(ValueError):
    """Raised when paper evidence cannot be made consistent with the feed."""


# Cache of previously computed ranges so original ledgers stay queryable.
_CONNECTION_CACHE: Dict[Tuple[str, str, str, str], ConnectionRange] = {}

# One loaded feed per on-disk path, so a feed is read at most once across all
# stop-pair, service-day and ticket queries against it.
_FEED_CACHE: Dict[str, Feed] = {}

# Resolved default service day per feed, so cache hits never re-read calendar.
_DEFAULT_DATE_CACHE: Dict[str, datetime.date] = {}

# Append-only audit trail of reconciliations (historical results stay visible).
_RECONCILIATION_LOG: List[ConnectionReconciliation] = []

# Bytes read while building the most recent range, and the cumulative bytes
# read from disk since the last invalidation (cache hits add nothing).
_LAST_READ_COST: Dict[str, Any] = {
    "bytes_read": 0,
    "cumulative_bytes": 0,
    "files": (),
}


def read_connection_range(
    path: str,
    origin_id: str,
    destination_id: str,
    date: Optional[datetime.date] = None,
    tickets: Iterable[SupplementalTicket] = (),
) -> ConnectionRange:
    """Build the joint opportunity range for a stop pair on one service day.

    Each GTFS table is read at most once. Results are cached by feed path,
    stop pair and service day, so repeated reconciliations do not re-read the
    feed. The underlying feed is never modified.
    """
    feed, feed_key = _get_feed(path)
    resolved_date = _resolve_date(feed, date, feed_key)
    key = (feed_key, str(origin_id), str(destination_id), resolved_date.isoformat())

    if key not in _CONNECTION_CACHE:
        connections, observations = build_connections(
            feed, origin_id, destination_id, resolved_date
        )
        base_min = base_max = len(connections)
        _CONNECTION_CACHE[key] = ConnectionRange(
            origin=str(origin_id),
            destination=str(destination_id),
            date=resolved_date,
            minimum=base_min,
            maximum=base_max,
            base_min=base_min,
            base_max=base_max,
            ticket_count=0,
            evidence=tuple(connections),
            endpoint_observations=tuple(observations),
        )
    else:
        _LAST_READ_COST["bytes_read"] = 0
        _LAST_READ_COST["files"] = ()

    cached = _CONNECTION_CACHE[key]
    ticket_tuple = tuple(tickets)
    return _apply_tickets(cached, ticket_tuple)


def _get_feed(path: str) -> Tuple[Feed, str]:
    """Load a feed once per path and reuse it for every later query."""
    feed_key = os.path.realpath(path)
    if feed_key not in _FEED_CACHE:
        feed = load_raw_feed(path)
        _FEED_CACHE[feed_key] = feed
        bytes_read, files = _source_bytes(path)
        _LAST_READ_COST["bytes_read"] = bytes_read
        _LAST_READ_COST["files"] = files
        _LAST_READ_COST["cumulative_bytes"] += bytes_read
    else:
        _LAST_READ_COST["bytes_read"] = 0
        _LAST_READ_COST["files"] = ()
    return _FEED_CACHE[feed_key], feed_key


def read_connections(
    feed: Feed,
    origin_id: str,
    destination_id: str,
    date: Optional[datetime.date] = None,
) -> Tuple[Connection, ...]:
    """Materialize every joint connection for a stop pair on a service day."""
    resolved_date = _resolve_date(feed, date)
    connections, _ = build_connections(feed, origin_id, destination_id, resolved_date)
    return tuple(connections)


def build_connections(
    feed: Feed,
    origin_id: str,
    destination_id: str,
    date: datetime.date,
) -> Tuple[List[Connection], List[StopObservation]]:
    """Expand real trips and pair same-trip origin/destination stop events."""
    service_ids = _service_ids_for_date(feed, date)
    trips = feed.trips
    if trips.empty or not service_ids:
        return [], []

    trips = trips[trips.service_id.isin(service_ids)]
    trip_ids = set(trips.trip_id.astype(str))
    trip_meta = trips.set_index("trip_id")

    stop_times = feed.stop_times
    stop_times = stop_times[stop_times.trip_id.astype(str).isin(trip_ids)]
    if stop_times.empty:
        return [], []

    origin_rows = stop_times[stop_times.stop_id == str(origin_id)]
    destination_rows = stop_times[stop_times.stop_id == str(destination_id)]
    origin_by_trip = {str(r.trip_id): r for r in origin_rows.itertuples()}
    destination_by_trip = {str(r.trip_id): r for r in destination_rows.itertuples()}
    candidate_trip_ids = sorted(set(origin_by_trip).intersection(destination_by_trip))

    frequencies_by_trip = _frequencies_by_trip(feed.frequencies)

    connections: List[Connection] = []
    observations: List[StopObservation] = []

    for trip_id in candidate_trip_ids:
        origin_event = origin_by_trip[trip_id]
        destination_event = destination_by_trip[trip_id]

        # The origin must be upstream of the destination on the same trip.
        if _to_int(origin_event.stop_sequence) >= _to_int(destination_event.stop_sequence):
            continue

        meta = trip_meta.loc[trip_id]
        service_id = meta.service_id
        route_id = meta.route_id if "route_id" in meta.index else ""

        observations.append(
            _observation(str(origin_id), date, trip_id, service_id, route_id, origin_event)
        )
        observations.append(
            _observation(
                str(destination_id),
                date,
                trip_id,
                service_id,
                route_id,
                destination_event,
            )
        )

        base_departure = _event_time(origin_event, "departure_time", "arrival_time")
        base_arrival = _event_time(
            destination_event, "arrival_time", "departure_time"
        )

        frequency_rows = frequencies_by_trip.get(trip_id)
        if not frequency_rows:
            connections.append(
                Connection(
                    origin=str(origin_id),
                    destination=str(destination_id),
                    date=date,
                    trip_id=trip_id,
                    service_id=service_id,
                    route_id=route_id,
                    origin_departure=base_departure,
                    destination_arrival=base_arrival,
                    mode="scheduled",
                )
            )
            continue

        mode = (
            "exact"
            if all(_to_int(row.exact_times) == 1 for row in frequency_rows)
            else "frequency"
        )
        for occurrence in _expand_frequency(frequency_rows):
            connections.append(
                Connection(
                    origin=str(origin_id),
                    destination=str(destination_id),
                    date=date,
                    trip_id=trip_id,
                    service_id=service_id,
                    route_id=route_id,
                    origin_departure=base_departure + occurrence.offset,
                    destination_arrival=base_arrival + occurrence.offset,
                    mode=mode,
                    frequencies=occurrence,
                )
            )

    connections.sort(key=lambda connection: (connection.origin_departure, connection.trip_id))
    return connections, observations


def reconcile_tickets(
    connection_range: ConnectionRange,
    tickets: Iterable[SupplementalTicket],
) -> ConnectionReconciliation:
    """Return the minimum-review-cost feasible paper evidence plan.

    Tickets that do not concern the range's stops or service day are ignored.
    A ticket is only ever retracted when keeping it would contradict the real
    trips of the feed; the cheapest set of retractions that leaves a feasible,
    jointly-satisfiable plan is chosen.
    """
    scoped = tuple(
        ticket
        for ticket in tickets
        if ticket.effective_date == connection_range.date
        and ticket.stop_id in (connection_range.origin, connection_range.destination)
    )

    absent = [ticket for ticket in scoped if ticket.observation_type == ABSENT]
    uncertain = [
        ticket for ticket in scoped if ticket.observation_type in (PRESENT, COMBINED)
    ]

    conflicts: List[Conflict] = []
    if absent and uncertain:
        conflicts.append(
            Conflict(
                kind="mutually_exclusive_observations",
                message=(
                    "Absent tickets require zero joint opportunities while "
                    "present/combined tickets claim additional vehicles."
                ),
                affected_stops=tuple(
                    sorted({ticket.stop_id for ticket in absent + uncertain})
                ),
            )
        )

    base_min, base_max = connection_range.base_min, connection_range.base_max
    retracted: List[SupplementalTicket] = []

    # A confirmed real joint vehicle makes every "no vehicle" claim impossible.
    if base_min >= 1 and absent:
        conflicts.append(
            Conflict(
                kind="unsatisfiable_absent_evidence",
                message="A real joint trip exists, so absent evidence must be reviewed.",
                affected_stops=tuple(sorted({ticket.stop_id for ticket in absent})),
            )
        )
        retracted.extend(absent)
        absent = []

    # With no confirmed joint vehicle, an absent claim and a present/combined
    # claim can each be made feasible. Retract the cheaper evidence group to
    # minimize the review cost. A newly added ticket changes the group costs,
    # which is why one stop's most economical evidence range can shift after
    # another ticket arrives.
    if absent and uncertain:
        absent_cost = sum(ticket.review_cost for ticket in absent)
        uncertain_cost = sum(ticket.review_cost for ticket in uncertain)
        if absent_cost <= uncertain_cost:
            retracted.extend(absent)
            absent = []
        else:
            retracted.extend(uncertain)
            uncertain = []

    retained = [ticket for ticket in scoped if ticket not in retracted]

    # Unverified present/combined claims widen only the maximum: each is a
    # candidate joint vehicle not yet matched to the same trip at both stops.
    minimum = base_min
    if absent:
        maximum = 0
    else:
        maximum = base_max + len(uncertain)

    if minimum > maximum:
        raise ConnectionReconciliationError(
            "Paper evidence for {}->{} on {} cannot satisfy any real trip count".format(
                connection_range.origin, connection_range.destination, connection_range.date
            )
        )

    adjusted = ConnectionRange(
        origin=connection_range.origin,
        destination=connection_range.destination,
        date=connection_range.date,
        minimum=minimum,
        maximum=maximum,
        base_min=base_min,
        base_max=base_max,
        ticket_count=len(scoped),
        evidence=connection_range.evidence,
        endpoint_observations=connection_range.endpoint_observations,
        conflicts=tuple(conflicts),
    )

    reconciliation = ConnectionReconciliation(
        connection_range=adjusted,
        tickets=tuple(scoped),
        retracted=tuple(retracted),
        retained=tuple(retained),
        total_review_cost=sum(ticket.review_cost for ticket in retracted),
        conflicts=tuple(conflicts),
    )
    _RECONCILIATION_LOG.append(reconciliation)
    return reconciliation


def read_tickets(path: str) -> Tuple[SupplementalTicket, ...]:
    """Read supplemental tickets from a CSV.

    Required columns: ``ticket_id, stop_id, observation_type, effective_date``.
    Optional columns: ``review_cost`` (default 1.0) and ``source_row``.
    """
    frame = pd.read_csv(path, dtype=str, index_col=False)
    tickets: List[SupplementalTicket] = []
    for row_index, row in enumerate(frame.itertuples(index=False)):
        data = row._asdict()
        review_cost = float(data.get("review_cost") or 1.0)
        source_row = int(data["source_row"]) if data.get("source_row") else row_index + 1
        tickets.append(
            SupplementalTicket(
                ticket_id=data["ticket_id"],
                stop_id=data["stop_id"],
                observation_type=data["observation_type"].strip(),
                effective_date=datetime.datetime.strptime(
                    data["effective_date"].strip(), "%Y%m%d"
                ).date(),
                review_cost=review_cost,
                source_row=source_row,
            )
        )
    return tuple(tickets)


def invalidate_connection_cache() -> None:
    """Drop cached feeds/ranges, resolved days and the reconciliation history."""
    _CONNECTION_CACHE.clear()
    _FEED_CACHE.clear()
    _DEFAULT_DATE_CACHE.clear()
    _RECONCILIATION_LOG.clear()
    _LAST_READ_COST["bytes_read"] = 0
    _LAST_READ_COST["cumulative_bytes"] = 0
    _LAST_READ_COST["files"] = ()


def cached_connection_ranges() -> Tuple[ConnectionRange, ...]:
    """Return the ranges currently held in the read cache."""
    return tuple(_CONNECTION_CACHE.values())


def reconciliation_history() -> Tuple[ConnectionReconciliation, ...]:
    """Return every reconciliation computed since the last invalidation."""
    return tuple(_RECONCILIATION_LOG)


def last_connection_read_cost() -> Dict[str, Any]:
    """Disk bytes for the last call and cumulatively since the last reset.

    ``bytes_read`` is zero on a cache hit; ``cumulative_bytes`` only grows when
    a feed is actually loaded, so a batch of related ticket reviews stays well
    under a per-ticket full-feed re-review.
    """
    return dict(_LAST_READ_COST)


def estimate_naive_review_cost(path: str, ticket_count: int) -> int:
    """Bytes a naive per-ticket full-feed re-review would touch."""
    return ticket_count * _feed_bytes(path)


def _apply_tickets(
    cached: ConnectionRange, tickets: Sequence[SupplementalTicket]
) -> ConnectionRange:
    if not tickets:
        return cached
    return reconcile_tickets(cached, tickets).connection_range


def _resolve_date(
    feed: Feed, date: Optional[datetime.date], feed_key: Optional[str] = None
) -> datetime.date:
    if date is not None:
        return date
    if feed_key is not None and feed_key in _DEFAULT_DATE_CACHE:
        return _DEFAULT_DATE_CACHE[feed_key]
    service_by_date = _service_ids_by_date(feed)
    default_date = min(service_by_date)
    if feed_key is not None:
        _DEFAULT_DATE_CACHE[feed_key] = default_date
    return default_date


def _service_ids_for_date(feed: Feed, date: datetime.date) -> FrozenSet[str]:
    return _service_ids_by_date(feed).get(date, frozenset())


def _service_ids_by_date(feed: Feed) -> Dict[datetime.date, FrozenSet[str]]:
    """Service IDs active on each date, tolerating raw or converted dtypes.

    The result is memoized on the feed so repeated stop-pair queries reuse it.
    Post-midnight trips stay attached to the service day that started them.
    """
    cached = getattr(feed, "_connection_service_by_date", None)
    if cached is not None:
        return cached

    results: DefaultDict[datetime.date, Set[str]] = defaultdict(set)
    removals: DefaultDict[datetime.date, Set[str]] = defaultdict(set)
    service_ids = set(feed.trips.service_id.astype(str))

    calendar = feed.calendar
    if not calendar.empty:
        calendar = calendar[calendar.service_id.astype(str).isin(service_ids)]
        for row in calendar.itertuples(index=False):
            start = _as_date(row.start_date)
            end = _as_date(row.end_date)
            for ordinal in range(start.toordinal(), end.toordinal() + 1):
                day = datetime.date.fromordinal(ordinal)
                if int(getattr(row, DAY_NAMES[day.weekday()])):
                    results[day].add(str(row.service_id))

    calendar_dates = feed.calendar_dates
    if not calendar_dates.empty:
        calendar_dates = calendar_dates[
            calendar_dates.service_id.astype(str).isin(service_ids)
        ]
        for row in calendar_dates.itertuples(index=False):
            day = _as_date(row.date)
            service_id = str(row.service_id)
            if _to_int(row.exception_type) == 2:
                removals[day].add(service_id)
            else:
                results[day].add(service_id)

    for day, removed in removals.items():
        for service_id in removed:
            results[day].discard(service_id)
        if not results[day]:
            del results[day]

    resolved = {day: frozenset(ids) for day, ids in results.items()}
    feed._connection_service_by_date = resolved
    return resolved


def _as_date(value: Any) -> datetime.date:
    if isinstance(value, datetime.date):
        return value
    return parse_date(str(value).strip())


def _frequencies_by_trip(
    frequencies: pd.DataFrame,
) -> DefaultDict[str, List[Any]]:
    grouped: DefaultDict[str, List[Any]] = defaultdict(list)
    if frequencies.empty:
        return grouped
    for row in frequencies.itertuples(index=False):
        headway = _to_int(row.headway_secs)
        if headway <= 0:
            continue
        grouped[str(row.trip_id)].append(row)
    return grouped


def _expand_frequency(frequency_rows: Iterable[Any]) -> Iterable[FrequencyOccurrence]:
    for row in frequency_rows:
        start = _to_seconds(row.start_time)
        end = _to_seconds(row.end_time)
        headway = _to_int(row.headway_secs)
        exact_times = _to_int(row.exact_times) if "exact_times" in row._fields else 0
        # Departures at start + k*headway strictly before end (GTFS rule).
        occurrence_count = max(1, math.ceil((end - start) / headway))
        for index in range(occurrence_count):
            offset = index * headway
            if start + offset >= end:
                break
            yield FrequencyOccurrence(
                start_time=start,
                end_time=end,
                headway_secs=headway,
                exact_times=exact_times,
                offset=float(offset),
            )


def _observation(
    stop_id: str,
    date: datetime.date,
    trip_id: str,
    service_id: str,
    route_id: str,
    event: Any,
) -> StopObservation:
    return StopObservation(
        stop_id=stop_id,
        date=date,
        trip_id=trip_id,
        service_id=service_id,
        route_id=route_id,
        arrival=_to_seconds(event.arrival_time),
        departure=_to_seconds(event.departure_time),
        stop_sequence=_to_int(event.stop_sequence),
    )


def _event_time(event: Any, preferred: str, fallback: str) -> float:
    seconds = _to_seconds(getattr(event, preferred))
    if math.isnan(seconds):
        seconds = _to_seconds(getattr(event, fallback))
    return seconds


def _to_seconds(value: Any) -> float:
    """Parse a GTFS time (``HH:MM:SS`` or pre-parsed seconds) to seconds."""
    if value is None:
        return float("nan")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    if text == "" or text.lower() == "nan":
        return float("nan")
    return float(parse_time(text))


def _to_int(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and math.isnan(value):
            return 0
        return int(value)
    text = str(value).strip()
    if text == "" or text.lower() == "nan":
        return 0
    return int(float(text))


def _feed_bytes(path: str) -> int:
    total, _ = _source_bytes(path)
    return total


def _source_bytes(path: str) -> Tuple[int, Tuple[str, ...]]:
    """Sum the bytes of the GTFS tables used by a connection range."""
    if os.path.isdir(path):
        sizes: Dict[str, int] = {}
        for root, _dirs, files in os.walk(path):
            for fname in files:
                if fname in _SOURCE_FILES:
                    sizes[fname] = os.path.getsize(os.path.join(root, fname))
    elif zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            sizes = {}
            for info in archive.infolist():
                name = os.path.basename(info.filename)
                if name in _SOURCE_FILES and info.file_size > 0:
                    sizes[name] = info.file_size
    else:
        sizes = {}

    files = tuple(name for name in _SOURCE_FILES if sizes.get(name, 0) > 0)
    return sum(sizes.get(name, 0) for name in files), files
