"""Optimisation that turns registered tickets into one joint task book.

The scheduler maximises the number of tickets that are both approved and
actually serviceable.  Constraints, in order of enforcement:

* one unified visitor is served at most once per memorial year (duplicate
  cross-pavilion tickets stay pending with evidence);
* a ticket may only use a permit window that survives the closure tickets
  linked to it, or an explicit replacement permit;
* every window has a finite capacity; windows that both pavilions draw on
  share one quota pool keyed by window id.

Among all maximum-size books it keeps the lexicographically most protected
set of tickets: higher priority first, then the smaller appointment number.
Tickets that cannot be placed stay pending; no replacement date is invented.
"""

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date as date_cls
from typing import Tuple

from pyluach.scheduling.records import LedgerVersion
from pyluach.scheduling.registry import PavilionRegistry


def _number_key(value):
    """Sort appointment numbers numerically when possible, else as text."""
    try:
        return (0, int(value))
    except (TypeError, ValueError):
        return (1, str(value))


class _Dinic:
    """Compact Dinic max-flow used for the feasibility checks."""

    def __init__(self, node_count):
        self._graph = [[] for _ in range(node_count)]

    def add_edge(self, source, target, capacity):
        forward = [target, capacity, len(self._graph[target])]
        reverse = [source, 0, len(self._graph[source])]
        self._graph[source].append(forward)
        self._graph[target].append(reverse)

    def _level_graph(self, source, sink):
        levels = [-1] * len(self._graph)
        levels[source] = 0
        queue = deque([source])
        while queue:
            node = queue.popleft()
            for target, capacity, reverse in self._graph[node]:
                if capacity > 0 and levels[target] < 0:
                    levels[target] = levels[node] + 1
                    queue.append(target)
        self._levels = levels
        return levels[sink] >= 0

    def _augment(self, node, sink, pushed):
        if node == sink:
            return pushed
        while self._pointers[node] < len(self._graph[node]):
            edge = self._graph[node][self._pointers[node]]
            target, capacity, reverse = edge
            if capacity > 0 and self._levels[target] == self._levels[node] + 1:
                flow = self._augment(target, sink, min(pushed, capacity))
                if flow:
                    edge[1] -= flow
                    self._graph[target][reverse][1] += flow
                    return flow
            self._pointers[node] += 1
        return 0

    def max_flow(self, source, sink):
        total = 0
        infinity = float('inf')
        while self._level_graph(source, sink):
            self._pointers = [0] * len(self._graph)
            while True:
                pushed = self._augment(source, sink, infinity)
                if not pushed:
                    break
                total += pushed
        return total


@dataclass(frozen=True)
class Assignment:
    """One confirmed, actually serviceable reservation in the task book."""

    request_number: str
    pavilion_id: str
    visitor_id: str
    memorial_year: int
    permit_id: str
    window_id: str
    counter_day: date_cls
    window_start_utc: object
    window_end_utc: object
    boundary_source: str
    hebrew_memorial: Tuple[int, int, int]
    gregorian_memorial: Tuple[int, int, int]
    memorial_source_calendar: str
    original_utc: object
    priority: int


@dataclass(frozen=True)
class PendingRequest:
    """A ticket that remains queued.

    Carries the reason it could not be confirmed and its supporting evidence.
    """

    request_number: str
    pavilion_id: str
    visitor_id: str
    memorial_year: int
    reason: str
    detail: str
    related_request_numbers: Tuple[str, ...] = ()
    evidence: str = ''


class ScheduleBook:
    """The executable joint task book for both pavilions."""

    def __init__(
        self,
        version_id,
        assignments,
        pending,
        duplicate_groups,
        window_usage,
        requests_by_number,
        registry,
    ):
        self.version_id = version_id
        self._assignments = tuple(assignments)
        self._pending = tuple(pending)
        self._duplicate_groups = tuple(duplicate_groups)
        self._window_usage = dict(window_usage)
        self._requests = dict(requests_by_number)
        self._registry = registry
        self._by_number = {
            assignment.request_number: assignment
            for assignment in self._assignments
        }

    @property
    def assignments(self):
        """Confirmed reservations in priority / appointment order."""
        return self._assignments

    @property
    def pending(self):
        """Requests that remain queued."""
        return self._pending

    @property
    def confirmed_count(self):
        """Number of approved and actually serviceable reservations."""
        return len(self._assignments)

    def status(self, request_number):
        """Return ``'confirmed'`` or ``'pending'`` for a request number."""
        if request_number in self._by_number:
            return 'confirmed'
        return 'pending'

    def get_assignment(self, request_number):
        """Return the :class:`Assignment`, or ``None`` if pending."""
        return self._by_number.get(request_number)

    def memorial_day(self, request_number):
        """Return the original :class:`MemorialDay` behind any request."""
        return self._requests[request_number].memorial

    def boundary_source(self, request_number):
        """Return the day-boundary row used for a confirmed request."""
        assignment = self._by_number[request_number]
        request = self._requests[request_number]
        return self._registry.boundary_source(
            request.pavilion_id, assignment.window_start_utc
        )

    def counter_day(self, request_number):
        """Return the local counter day actually booked for a request."""
        return self._by_number[request_number].counter_day

    def duplicate_evidence(self):
        """Return duplicate groups: request numbers, linkage and evidence."""
        return self._duplicate_groups

    def window_usage(self):
        """Return ``{window_id: (used, capacity)}`` quota utilisation."""
        return dict(self._window_usage)

    def pending_reason(self, request_number):
        """Return the :class:`PendingRequest` for a queued request number."""
        for item in self._pending:
            if item.request_number == request_number:
                return item
        return None


class JointScheduler:
    """Builds joint :class:`ScheduleBook` objects from a pavilion registry."""

    def __init__(self, registry):
        if not isinstance(registry, PavilionRegistry):
            raise TypeError('registry must be a PavilionRegistry.')
        self._registry = registry
        self._history = {}

    @property
    def history(self):
        """Mapping of reopened version ids to their produced schedule books."""
        return dict(self._history)

    def reopen(self, version_id):
        """Reopen a previously produced historical task book by version."""
        try:
            return self._history[version_id]
        except KeyError as error:
            raise KeyError(f'Unknown ledger version {version_id}.') from error

    def _collect_windows(self, requests):
        window_capacity = {}
        permit_by_request_window = defaultdict(list)
        for request in requests:
            for permit in self._registry.eligible_windows(request):
                window = permit.window
                if window.window_id in window_capacity:
                    if window_capacity[window.window_id] != window.capacity:
                        raise ValueError(
                            f'Window {window.window_id} declares conflicting '
                            'capacities across permits.'
                        )
                else:
                    window_capacity[window.window_id] = window.capacity
                permit_by_request_window[request.request_number].append(permit)
        return window_capacity, permit_by_request_window

    @staticmethod
    def _group_requests(requests):
        """Group requests by the one-visitor-per-memorial-year key."""
        grouped = {}
        order = []
        for request in requests:
            if request.dedup_key not in grouped:
                grouped[request.dedup_key] = []
                order.append(request.dedup_key)
            grouped[request.dedup_key].append(request)
        return [grouped[key] for key in order]

    def _flow(
        self, free_requests, options, window_capacity, usage
    ):
        # Network: source -> dedup group (cap 1) -> request (cap 1)
        # -> window (cap 1) -> sink (remaining window capacity).
        groups = self._group_requests(free_requests)
        window_ids = sorted(window_capacity)
        request_count = len(free_requests)
        request_index = {
            request.request_number: index + 1
            for index, request in enumerate(free_requests)
        }
        group_base = request_count + 1
        group_index = {
            tuple(request.request_number for request in members): (
                group_base + index
            )
            for index, members in enumerate(groups)
        }
        window_base = group_base + len(groups)
        window_index = {
            window_id: window_base + index
            for index, window_id in enumerate(window_ids)
        }
        source = 0
        sink = window_base + len(window_ids)
        dinic = _Dinic(sink + 1)
        for members in groups:
            group_node = group_index[
                tuple(request.request_number for request in members)
            ]
            dinic.add_edge(source, group_node, 1)
            for request in members:
                dinic.add_edge(
                    group_node, request_index[request.request_number], 1
                )
        for request in free_requests:
            for permit in options[request.request_number]:
                window_id = permit.window.window_id
                dinic.add_edge(
                    request_index[request.request_number],
                    window_index[window_id],
                    1,
                )
        for window_id in window_ids:
            remaining = window_capacity[window_id] - usage.get(window_id, 0)
            dinic.add_edge(window_index[window_id], sink, max(remaining, 0))
        return dinic.max_flow(source, sink)

    def build(self, requests, version_id='current'):
        """Build a task book from an iterable of :class:`VisitRequest`."""
        requests = tuple(requests)
        numbers = [request.request_number for request in requests]
        if len(numbers) != len(set(numbers)):
            raise ValueError('Appointment numbers must be unique.')

        duplicate_groups = self._registry.duplicate_groups(requests)
        window_capacity, options = self._collect_windows(requests)

        schedulable = [
            request
            for request in requests
            if options[request.request_number]
        ]
        unschedulable = [
            request
            for request in requests
            if not options[request.request_number]
        ]

        maximum = self._flow(
            schedulable, options, window_capacity, {}
        )

        order = sorted(
            schedulable,
            key=lambda request: (
                request.priority, _number_key(request.request_number)
            ),
        )
        committed = {}
        usage = defaultdict(int)
        locked_groups = set()
        for request in order:
            if request.dedup_key in locked_groups:
                continue
            placed = False
            candidate_windows = sorted(
                {
                    permit.window.window_id
                    for permit in options[request.request_number]
                },
                key=_number_key,
            )
            for window_id in candidate_windows:
                if usage[window_id] >= window_capacity[window_id]:
                    continue
                usage[window_id] += 1
                locked_groups.add(request.dedup_key)
                remaining = [
                    other
                    for other in schedulable
                    if other.request_number not in committed
                    and other.request_number != request.request_number
                    and other.dedup_key not in locked_groups
                ]
                flow = self._flow(
                    remaining,
                    options,
                    window_capacity,
                    usage,
                )
                if len(committed) + 1 + flow == maximum:
                    committed[request.request_number] = window_id
                    placed = True
                    break
                usage[window_id] -= 1
                locked_groups.discard(request.dedup_key)

        assignments = self._build_assignments(committed, options, requests)
        pending = self._build_pending(
            requests,
            committed,
            unschedulable,
            duplicate_groups,
        )
        final_usage = {
            window_id: (used, window_capacity[window_id])
            for window_id, used in usage.items()
            if used
        }
        book = ScheduleBook(
            version_id,
            assignments,
            pending,
            self._describe_groups(duplicate_groups),
            final_usage,
            {request.request_number: request for request in requests},
            self._registry,
        )
        self._history[version_id] = book
        return book

    def build_version(self, ledger_version):
        """Build (or reopen) the book for a :class:`LedgerVersion`."""
        if not isinstance(ledger_version, LedgerVersion):
            raise TypeError('ledger_version must be a LedgerVersion.')
        registry = PavilionRegistry(
            boundaries=ledger_version.boundaries,
            permits=ledger_version.permits,
            closure_tickets=ledger_version.closure_tickets,
        )
        scheduler = JointScheduler(registry)
        book = scheduler.build(
            ledger_version.requests, version_id=ledger_version.version_id
        )
        self._history[ledger_version.version_id] = book
        return book

    def _build_assignments(self, committed, options, requests):
        assignments = []
        for request in requests:
            window_id = committed.get(request.request_number)
            if window_id is None:
                continue
            permit = next(
                permit
                for permit in options[request.request_number]
                if permit.window.window_id == window_id
            )
            boundary = self._registry.boundary_source(
                request.pavilion_id, permit.window.start_utc
            )
            memorial = request.memorial
            assignments.append(
                Assignment(
                    request_number=request.request_number,
                    pavilion_id=request.pavilion_id,
                    visitor_id=request.visitor_id,
                    memorial_year=request.memorial_year,
                    permit_id=permit.permit_id,
                    window_id=window_id,
                    counter_day=self._registry.counter_day(
                        request.pavilion_id, permit.window.start_utc
                    ),
                    window_start_utc=permit.window.start_utc,
                    window_end_utc=permit.window.end_utc,
                    boundary_source=(
                        '' if boundary is None else boundary.source
                    ),
                    hebrew_memorial=memorial.hebrew.tuple(),
                    gregorian_memorial=memorial.gregorian.tuple(),
                    memorial_source_calendar=memorial.source_calendar,
                    original_utc=request.original_utc,
                    priority=request.priority,
                )
            )
        assignments.sort(
            key=lambda assignment: (
                assignment.priority, _number_key(assignment.request_number)
            )
        )
        return assignments

    def _describe_groups(self, duplicate_groups):
        described = []
        for group in duplicate_groups:
            described.append(
                {
                    'visitor_id': group[0].visitor_id,
                    'memorial_year': group[0].memorial_year,
                    'request_numbers': tuple(
                        request.request_number for request in group
                    ),
                    'pavilions': tuple(
                        request.pavilion_id for request in group
                    ),
                    'cross_references': tuple(
                        request.cross_reference
                        for request in group
                        if request.cross_reference is not None
                    ),
                    'evidence': tuple(
                        request.evidence
                        for request in group
                        if request.evidence
                    ),
                }
            )
        return described

    def _build_pending(
        self, requests, committed, unschedulable, duplicate_groups
    ):
        group_lookup = {}
        for group in duplicate_groups:
            numbers = {request.request_number for request in group}
            for request in group:
                group_lookup[request.request_number] = (numbers, group)

        pending = []
        unschedulable_numbers = {
            request.request_number for request in unschedulable
        }
        for request in requests:
            if request.request_number in committed:
                continue
            related = ()
            evidence = request.evidence
            if request.request_number in unschedulable_numbers:
                closures = self._registry.closure_evidence(request)
                if closures:
                    detail = (
                        'Window closed by ticket '
                        + ', '.join(ticket_id for ticket_id, _, _ in closures)
                        + ' and no valid replacement permit exists.'
                    )
                    reason = 'closed_without_replacement'
                else:
                    detail = 'No approved operating window is available.'
                    reason = 'no_eligible_window'
            elif request.request_number in group_lookup:
                numbers, group = group_lookup[request.request_number]
                served = next(
                    (
                        other.request_number
                        for other in group
                        if other.request_number in committed
                    ),
                    None,
                )
                related = tuple(sorted(numbers, key=_number_key))
                if served is not None:
                    reason = 'duplicate'
                    detail = (
                        'Same visitor and memorial year already served as '
                        f'{served}.'
                    )
                else:
                    reason = 'capacity'
                    detail = (
                        'Duplicate commemoration group lost the capacity '
                        'contention; only one slot exists per visitor '
                        'and year.'
                    )
            else:
                reason = 'capacity'
                detail = 'All eligible windows reached capacity.'
            pending.append(
                PendingRequest(
                    request_number=request.request_number,
                    pavilion_id=request.pavilion_id,
                    visitor_id=request.visitor_id,
                    memorial_year=request.memorial_year,
                    reason=reason,
                    detail=detail,
                    related_request_numbers=related,
                    evidence=evidence,
                )
            )
        pending.sort(
            key=lambda item: (
                _number_key(item.request_number),
            )
        )
        return pending
