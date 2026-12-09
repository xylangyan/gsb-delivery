"""Time-aware dispatch on top of the static visibility graph.

The static visibility graph answers "what is geometrically visible?"  This
module answers a different question: "which *approved* corridors may be
issued, with which door permits, and when does the vehicle actually arrive?"

The model is deliberately small and serialisable:

* :class:`MapVersion` - obstacle polygons, doors, approved corridors and a
  lazily built static visibility graph.  Versions are isolated from each
  other, so two sites may reuse the same door id without sharing permits.
* :class:`Door` and :class:`PermitLedger` - a door segment and its ticket
  history.  Tickets are half-open time windows ``[start, end)``.  A crossing
  must fit completely inside one ticket window and uses the ticket that is
  in force when the crossing *starts*.  Tickets are registered with an
  effective time, so a hold, revocation or window change never rewrites a
  crossing that had already begun.
* :class:`Corridor` - an approved sequence of nodes with per-leg travel
  durations.  A leg may be a door leg; every door leg needs its own ticket.
  Only approved corridors are routable, so a geometrically visible shortcut
  cannot be issued by the dispatcher.
* :class:`WorkOrder` and :class:`Dispatcher` - fixed-order mandatory
  waypoints with latest arrival times, earliest-arrival routing, waiting at
  permitted nodes, stop-issue results, replay and historical reopening.

All arithmetic is in seconds.  Coordinates use the existing
:class:`pyvisgraph.graph.Point`.
"""

from __future__ import division

from collections import defaultdict
from heapq import heappop, heappush
from math import sqrt

from pyvisgraph.graph import Point

# Result status values.  The aliases are kept as plain strings so results can
# be serialised without a decoder.
STATUS_DISPATCHED = "dispatched"
STATUS_STOPPED = "stopped"

STOP_NO_ROUTE = "no_approved_route"
STOP_DOOR_REVOKED = "door_permit_revoked_no_detour"
STOP_WINDOW = "door_window_missed"
STOP_WAYPOINT = "waypoint_deadline_missed"
STOP_DUE = "destination_deadline_missed"
STOP_VERSION = "version_mismatch"
STOP_WAIT_LIMIT = "wait_limit_exceeded"


def _as_point(value):
    if isinstance(value, Point):
        return value
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return Point(value[0], value[1])
    raise TypeError("expected Point or (x, y), got %r" % (value,))


def _as_points(values):
    return [_as_point(value) for value in values]


def _distance(p1, p2):
    return sqrt((p2.x - p1.x) ** 2 + (p2.y - p1.y) ** 2)


def _freeze_window(window):
    if window is None:
        return None
    start, end = window
    return (float(start), float(end))


class Door(object):
    """A door segment plus an optional initial permit.

    ``window`` is the initial ticket window.  A Door by itself does not
    create a permit; :meth:`MapVersion.add_door` registers the initial
    window in the version's :class:`PermitLedger`.
    """

    __slots__ = ("door_id", "p1", "p2", "window", "effective_from",
                 "version", "crossing_duration")

    def __init__(self, door_id, p1, p2, window=None, effective_from=0,
                 version=None, crossing_duration=None):
        self.door_id = door_id
        self.p1 = _as_point(p1)
        self.p2 = _as_point(p2)
        self.window = _freeze_window(window)
        self.effective_from = float(effective_from)
        self.version = version
        self.crossing_duration = crossing_duration

    @property
    def points(self):
        return [self.p1, self.p2]

    def __repr__(self):
        return "Door(%r, %r, %r)" % (self.door_id, self.p1, self.p2)


class DoorTicket(object):
    """One concrete permit revision for a door."""

    __slots__ = ("ticket_id", "door_id", "version", "start", "end",
                 "effective_from", "action")

    def __init__(self, ticket_id, door_id, version, start, end,
                 effective_from=0, action="grant"):
        self.ticket_id = ticket_id
        self.door_id = door_id
        self.version = version
        self.start = float(start)
        self.end = float(end)
        self.effective_from = float(effective_from)
        self.action = action

    def contains(self, entry, duration=0):
        """Return True when ``[entry, entry + duration)`` fits the window.

        The right endpoint is not part of the window: a crossing that would
        finish exactly at ``end`` is not permitted.
        """
        return entry >= self.start and entry + duration < self.end

    @property
    def window(self):
        return (self.start, self.end)

    @property
    def window_start(self):
        return self.start

    @property
    def window_end(self):
        return self.end

    def as_dict(self):
        return {
            "ticket_id": self.ticket_id,
            "door_id": self.door_id,
            "version": self.version,
            "window": [self.start, self.end],
            "effective_from": self.effective_from,
            "action": self.action,
        }

    def __repr__(self):
        return "DoorTicket(%r, [%s, %s), effective=%s)" % (
            self.ticket_id, self.start, self.end, self.effective_from)


class _PermitEvent(object):
    __slots__ = ("at", "seq", "action", "ticket", "reason")

    def __init__(self, at, seq, action, ticket, reason=None):
        self.at = float(at)
        self.seq = seq
        self.action = action
        self.ticket = ticket
        self.reason = reason


class PermitLedger(object):
    """Versioned permit history for one door.

    Registrations are immutable history.  ``hold`` keeps the current ticket
    in force, ``revoke`` leaves no usable ticket, and ``change_window``
    starts a new ticket revision.  Every registration carries an effective
    time; a crossing that begins before an effective time keeps using the
    ticket that was in force at its start.
    """

    def __init__(self, door, version=None):
        self.door = door
        self.door_id = door.door_id
        self.version = version if version is not None else door.version
        self._events = []
        self._seq = 0

    # ------------------------------------------------------------------
    # Registration
    def _append(self, action, at, ticket, reason=None):
        event = _PermitEvent(at, self._seq, action, ticket, reason)
        self._seq += 1
        self._events.append(event)
        return event

    def grant(self, start, end, at=0, ticket_id=None):
        if end < start:
            raise ValueError("permit window end precedes start")
        if ticket_id is None:
            ticket_id = "%s@%s" % (self.door_id, at)
        ticket = DoorTicket(ticket_id, self.door_id, self.version,
                            start, end, effective_from=at, action="grant")
        return self._append("grant", at, ticket)

    def hold(self, at, ticket_id=None, reason=None):
        """Keep the ticket in force; records an effective-time boundary."""
        current = self.ticket_at(at)
        if ticket_id is not None and current is not None:
            current = DoorTicket(ticket_id, current.door_id, current.version,
                                 current.start, current.end,
                                 effective_from=at, action="hold")
        return self._append("hold", at, current, reason)

    def revoke(self, at, ticket_id=None, reason=None):
        return self._append("revoke", at, None, reason)

    def change_window(self, start, end, at, ticket_id=None, reason=None):
        if end < start:
            raise ValueError("permit window end precedes start")
        if ticket_id is None:
            ticket_id = "%s@%s" % (self.door_id, at)
        ticket = DoorTicket(ticket_id, self.door_id, self.version,
                            start, end, effective_from=at, action="rewindow")
        event = self._append("rewindow", at, ticket, reason)
        return event

    # ------------------------------------------------------------------
    # Queries
    def events(self):
        return sorted(self._events, key=lambda event: (event.at, event.seq))

    def history(self):
        return [{
            "at": event.at,
            "action": event.action,
            "ticket": event.ticket.as_dict() if event.ticket else None,
            "reason": event.reason,
        } for event in self.events()]

    def _visible_events(self, as_of=None):
        if as_of is None:
            return self.events()
        return [event for event in self.events() if event.at <= as_of]

    def ticket_at(self, at, as_of=None):
        """Return the ticket in force at ``at`` (or None)."""
        ticket = None
        for event in self._visible_events(as_of):
            if event.at > at:
                break
            ticket = event.ticket
        return ticket

    def segments_from(self, now, as_of=None):
        """Yield ``(ticket, segment_start, segment_end)`` from ``now``.

        ``segment_end`` is None for the open-ended final segment.  Only
        non-empty ticket states are returned; callers can therefore simply
        iterate the possible tickets.
        """
        events = self._visible_events(as_of)
        state = None
        for event in events:
            if event.at <= now:
                state = event.ticket
            else:
                break

        out = []
        seg_start = now
        # Group all events at the same effective second; the last one wins.
        index = 0
        while index < len(events) and events[index].at <= now:
            index += 1
        if state is not None:
            out.append([state, seg_start, None])
        while index < len(events):
            boundary = events[index].at
            if out and out[-1][2] is None:
                out[-1][2] = boundary
            state = None
            while index < len(events) and events[index].at == boundary:
                state = events[index].ticket
                index += 1
            if state is not None:
                out.append([state, boundary, None])
        return [tuple(item) for item in out]

    def earliest_crossing(self, now, duration, as_of=None):
        """Earliest ``(entry, ticket)`` that can cross from ``now`` on.

        The whole crossing must sit in one ticket window and must start while
        the ticket is effective.
        """
        best = None
        for ticket, seg_start, seg_end in self.segments_from(now, as_of):
            entry = max(now, seg_start, ticket.start)
            if seg_end is not None and entry >= seg_end:
                continue
            if not ticket.contains(entry, duration):
                continue
            if best is None or entry < best[0]:
                best = (entry, ticket)
        return best

    def seg_start(self, now, as_of=None):
        """Return the first time at or after ``now`` with a ticket state."""
        segments = self.segments_from(now, as_of=as_of)
        return segments[0][1] if segments else None

    def next_crossing(self, now, duration, as_of=None):
        return self.earliest_crossing(now, duration, as_of)


class Corridor(object):
    """An approved route made of ordered points and per-leg durations.

    ``door_legs`` maps a leg index to a door id (or :class:`Door`).  The
    duration of such a leg is its door-crossing duration.  A corridor may
    be one-way (``bidirectional=False``) or usable in both directions.
    """

    __slots__ = ("corridor_id", "version", "points", "durations",
                 "door_legs", "bidirectional", "approved")

    def __init__(self, corridor_id, points, durations=None, door_legs=None,
                 version=None, bidirectional=True, approved=True):
        self.corridor_id = corridor_id
        self.version = version
        self.points = _as_points(points)
        if len(self.points) < 2:
            raise ValueError("a corridor needs at least two points")
        if durations is None:
            durations = [_distance(self.points[i], self.points[i + 1])
                         for i in range(len(self.points) - 1)]
        if len(durations) != len(self.points) - 1:
            raise ValueError("expected %d leg durations, got %d" % (
                len(self.points) - 1, len(durations)))
        self.durations = [float(value) for value in durations]
        self.door_legs = {}
        if door_legs:
            items = door_legs.items() if isinstance(door_legs, dict) else door_legs
            for leg, door in items:
                leg = int(leg)
                if leg < 0 or leg >= len(self.durations):
                    raise ValueError("door leg index out of range: %d" % leg)
                self.door_legs[leg] = door.door_id if isinstance(door, Door) else door
        self.bidirectional = bool(bidirectional)
        self.approved = bool(approved)

    def __repr__(self):
        return "Corridor(%r, %r)" % (self.corridor_id, self.points)


class WorkOrder(object):
    """A dispatch request.

    ``waypoints`` may be a list of points, or a list of ``(point, latest)``
    pairs.  Order is fixed.  ``wait_limits`` optionally maps a node to the
    latest time at which the vehicle may depart (wait) there.

    ``allowed_corridors`` optionally narrows the version's approved
    corridors to those named on this work order.  ``leg_durations`` may
    override a leg duration with ``(corridor_id, leg_index) -> seconds``.
    """

    __slots__ = ("order_id", "version", "origin", "destination", "depart",
                 "waypoints", "due", "wait_limits", "allowed_corridors",
                 "leg_durations")

    def __init__(self, order_id, version, origin, destination, depart=0,
                 waypoints=None, due=None, wait_limits=None,
                 allowed_corridors=None, leg_durations=None):
        self.order_id = order_id
        self.version = version
        self.origin = _as_point(origin)
        self.destination = _as_point(destination)
        self.depart = float(depart)
        self.waypoints = []
        for item in (waypoints or []):
            if isinstance(item, (tuple, list)) and len(item) == 2 \
                    and not isinstance(item[0], (int, float)):
                point, latest = item
            else:
                point, latest = item, None
            self.waypoints.append((_as_point(point),
                                   None if latest is None else float(latest)))
        self.due = None if due is None else float(due)
        self.wait_limits = {}
        for point, latest in (wait_limits or {}).items():
            self.wait_limits[_as_point(point)] = float(latest)
        self.allowed_corridors = None
        if allowed_corridors is not None:
            self.allowed_corridors = set(allowed_corridors)
        self.leg_durations = {}
        for key, seconds in (leg_durations or {}).items():
            corridor_id, leg_index = key
            self.leg_durations[(corridor_id, int(leg_index))] = float(seconds)

    def allows(self, corridor_id):
        return (self.allowed_corridors is None
                or corridor_id in self.allowed_corridors)

    def leg_duration(self, corridor_id, leg_index, default):
        return self.leg_durations.get((corridor_id, leg_index), default)


class WaypointArrival(object):
    __slots__ = ("point", "index", "arrival", "deadline", "met", "order_id")

    def __init__(self, point, index, arrival, deadline, met, order_id):
        self.point = point
        self.index = index
        self.arrival = arrival
        self.deadline = deadline
        self.met = met
        self.order_id = order_id

    def as_dict(self):
        return {
            "point": [self.point.x, self.point.y],
            "index": self.index,
            "arrival": self.arrival,
            "deadline": self.deadline,
            "met": self.met,
            "order_id": self.order_id,
        }

    def __repr__(self):
        return "WaypointArrival(%r, arrival=%s, deadline=%s, met=%s)" % (
            self.point, self.arrival, self.deadline, self.met)


class DoorUse(object):
    """Evidence for one actual door crossing."""

    __slots__ = ("door_id", "ticket", "entry", "exit", "duration",
                 "corridor_id", "leg_index", "order_id")

    def __init__(self, door_id, ticket, entry, exit, duration,
                 corridor_id=None, leg_index=None, order_id=None):
        self.door_id = door_id
        self.ticket = ticket
        self.entry = entry
        self.exit = exit
        self.duration = duration
        self.corridor_id = corridor_id
        self.leg_index = leg_index
        self.order_id = order_id

    @property
    def ticket_id(self):
        return None if self.ticket is None else self.ticket.ticket_id

    @property
    def window(self):
        return None if self.ticket is None else (self.ticket.start, self.ticket.end)

    def as_dict(self):
        return {
            "door_id": self.door_id,
            "ticket": self.ticket.as_dict() if self.ticket else None,
            "entry": self.entry,
            "exit": self.exit,
            "duration": self.duration,
            "window": list(self.window) if self.window else None,
            "corridor_id": self.corridor_id,
            "leg_index": self.leg_index,
            "order_id": self.order_id,
        }

    def __repr__(self):
        return "DoorUse(%r, %r, [%s, %s))" % (
            self.door_id, self.ticket_id, self.entry, self.exit)


class ItineraryItem(object):
    """One replay item: a corridor traversal or an in-place wait."""

    __slots__ = ("kind", "order_id", "from_point", "to_point", "start",
                 "end", "corridor_id", "leg_index", "door", "ticket")

    def __init__(self, kind, order_id, from_point, to_point, start, end,
                 corridor_id=None, leg_index=None, door=None, ticket=None):
        self.kind = kind
        self.order_id = order_id
        self.from_point = from_point
        self.to_point = to_point
        self.start = start
        self.end = end
        self.corridor_id = corridor_id
        self.leg_index = leg_index
        self.door = door
        self.ticket = ticket

    # Friendly aliases used by callers reading the replay sheet.
    @property
    def start_time(self):
        return self.start

    @property
    def end_time(self):
        return self.end

    @property
    def from_():
        return self.from_point

    @property
    def p1(self):
        return self.from_point

    @property
    def p2(self):
        return self.to_point

    @property
    def door_ticket(self):
        return self.ticket

    @property
    def ticket_id(self):
        return None if self.ticket is None else self.ticket.ticket_id

    def as_dict(self):
        return {
            "kind": self.kind,
            "type": self.kind,
            "order_id": self.order_id,
            "from": [self.from_point.x, self.from_point.y],
            "to": [self.to_point.x, self.to_point.y],
            "start": self.start,
            "end": self.end,
            "duration": self.end - self.start,
            "corridor_id": self.corridor_id,
            "leg_index": self.leg_index,
            "door_id": self.door,
            "ticket": self.ticket.as_dict() if self.ticket else None,
        }

    def __repr__(self):
        return "ItineraryItem(%r, %r -> %r, %s..%s)" % (
            self.kind, self.from_point, self.to_point, self.start, self.end)


class DispatchResult(object):
    """Outcome of one work order: dispatched itinerary or stop-issue."""

    __slots__ = ("order_id", "version", "status", "reason", "itinerary",
                 "arrival", "waypoints", "door_uses", "as_of", "record_id",
                 "reopened", "stage", "_work_order")

    def __init__(self, order_id, version, status, itinerary=None,
                 arrival=None, reason=None, waypoints=None, door_uses=None,
                 as_of=None, record_id=None, stage=None, reopened=False):
        self.order_id = order_id
        self.version = version
        self.status = status
        self.reason = reason
        self.itinerary = itinerary or []
        self.arrival = arrival
        self.waypoints = waypoints or []
        self.door_uses = door_uses or []
        self.as_of = as_of
        self.record_id = record_id
        self.reopened = reopened
        self.stage = stage
        self._work_order = None

    @property
    def ok(self):
        return self.status == STATUS_DISPATCHED

    @property
    def completed(self):
        return self.status == STATUS_DISPATCHED

    @property
    def stopped(self):
        return self.status == STATUS_STOPPED

    @property
    def feasible(self):
        return self.status == STATUS_DISPATCHED

    @property
    def stop_reason(self):
        return self.reason

    @property
    def stop_code(self):
        return self.reason

    @property
    def tickets(self):
        return [use.ticket for use in self.door_uses]

    def items(self):
        return list(self.itinerary)

    def moves(self):
        return [item for item in self.itinerary if item.kind == "move"]

    def waits(self):
        return [item for item in self.itinerary if item.kind == "wait"]

    def as_dict(self):
        return {
            "order_id": self.order_id,
            "version": self.version,
            "status": self.status,
            "reason": self.reason,
            "arrival": self.arrival,
            "itinerary": [item.as_dict() for item in self.itinerary],
            "waypoints": [item.as_dict() for item in self.waypoints],
            "door_uses": [use.as_dict() for use in self.door_uses],
            "as_of": self.as_of,
            "record_id": self.record_id,
            "reopened": self.reopened,
            "stage": self.stage,
        }

    def __repr__(self):
        if self.ok:
            return "DispatchResult(%r, dispatched, arrival=%s)" % (
                self.order_id, self.arrival)
        return "DispatchResult(%r, stopped, reason=%r)" % (
            self.order_id, self.reason)


class _Leg(object):
    __slots__ = ("u", "v", "duration", "corridor_id", "leg_index", "door_id",
                 "ledger")

    def __init__(self, u, v, duration, corridor_id, leg_index, door_id,
                 ledger):
        self.u = u
        self.v = v
        self.duration = duration
        self.corridor_id = corridor_id
        self.leg_index = leg_index
        self.door_id = door_id
        self.ledger = ledger


class MapVersion(object):
    """Obstacles, doors and approved corridors for one drawing revision."""

    def __init__(self, version, obstacles=None):
        self.version = version
        self.obstacles = [list(polygon) for polygon in (obstacles or [])]
        self.obstacles = [[_as_point(p) for p in polygon]
                          for polygon in self.obstacles]
        self.doors = {}
        self.corridors = []
        self.corridor_revision = 0
        self.permit_ledgers = {}
        self._static_graph = None
        self._static_workers = 1

    # ------------------------------------------------------------------
    # Registration
    def add_door(self, door, window=None, effective_from=None):
        if door.version is None:
            door.version = self.version
        if door.door_id in self.doors:
            if self.doors[door.door_id] is door:
                return door
            raise ValueError("duplicate door id %r for version %r" %
                             (door.door_id, self.version))
        self.doors[door.door_id] = door
        ledger = PermitLedger(door, self.version)
        self.permit_ledgers[door.door_id] = ledger
        window = window if window is not None else door.window
        if window is not None:
            at = door.effective_from if effective_from is None else effective_from
            ledger.grant(window[0], window[1], at=at)
        return door

    def add_corridor(self, corridor, approved=None):
        if corridor.version is None:
            corridor.version = self.version
        if approved is not None:
            corridor.approved = bool(approved)
        for leg_index, door_id in corridor.door_legs.items():
            if door_id not in self.doors:
                raise ValueError(
                    "corridor %r references unknown door %r" % (
                        corridor.corridor_id, door_id))
        self.corridors.append(corridor)
        self.corridor_revision += 1
        return corridor

    def ledger(self, door_id):
        return self.permit_ledgers[door_id]

    def door(self, door_id):
        return self.doors[door_id]

    def approved_corridors(self):
        return [corridor for corridor in self.corridors if corridor.approved]

    # ------------------------------------------------------------------
    # Static visibility route (completely independent of permits)
    def static_graph(self, workers=1, status=False):
        if self._static_graph is None:
            from pyvisgraph.vis_graph import VisGraph
            graph = VisGraph()
            graph.build(self.obstacles, workers=workers, status=status)
            self._static_graph = graph
            self._static_workers = workers
        return self._static_graph

    def static_route(self, origin, destination, workers=1, status=False):
        graph = self.static_graph(workers=workers, status=status)
        return graph.shortest_path(_as_point(origin), _as_point(destination))

    def visible_route(self, origin, destination, workers=1, status=False):
        return self.static_route(origin, destination, workers=workers,
                                 status=status)

    # ------------------------------------------------------------------
    # Permit convenience methods
    def grant_permit(self, door_id, start, end, at=0, ticket_id=None):
        return self.ledger(door_id).grant(start, end, at=at,
                                          ticket_id=ticket_id)

    def hold_permit(self, door_id, at, ticket_id=None, reason=None):
        return self.ledger(door_id).hold(at, ticket_id=ticket_id,
                                         reason=reason)

    def revoke_permit(self, door_id, at, ticket_id=None, reason=None):
        return self.ledger(door_id).revoke(at, ticket_id=ticket_id,
                                           reason=reason)

    def change_permit_window(self, door_id, start, end, at, ticket_id=None,
                             reason=None):
        return self.ledger(door_id).change_window(start, end, at,
                                                  ticket_id=ticket_id,
                                                  reason=reason)

    def ticket_at(self, door_id, at, as_of=None):
        return self.ledger(door_id).ticket_at(at, as_of=as_of)


class Dispatcher(object):
    """Earliest-arrival dispatcher over approved, permit-aware corridors."""

    def __init__(self, versions=None):
        self.versions = {}
        self._adjacency = {}
        self._adjacency_versions = {}
        self.records = {}
        self._record_seq = 0
        for version in (versions or []):
            self.add_version(version)

    # ------------------------------------------------------------------
    # Version and permit registration
    def add_version(self, version):
        self.versions[version.version] = version
        self._adjacency_versions[version.version] = None
        return version

    def add_map_version(self, version):
        return self.add_version(version)

    def _resolve_version(self, version):
        if isinstance(version, MapVersion):
            return version
        return self.versions[version]

    def grant_permit(self, version, door_id, start, end, at=0,
                     ticket_id=None):
        return self._resolve_version(version).grant_permit(
            door_id, start, end, at=at, ticket_id=ticket_id)

    def hold_permit(self, version, door_id, at, ticket_id=None, reason=None):
        return self._resolve_version(version).hold_permit(
            door_id, at, ticket_id=ticket_id, reason=reason)

    def revoke_permit(self, version, door_id, at, ticket_id=None,
                      reason=None):
        return self._resolve_version(version).revoke_permit(
            door_id, at, ticket_id=ticket_id, reason=reason)

    def change_permit_window(self, version, door_id, start, end, at,
                             ticket_id=None, reason=None):
        return self._resolve_version(version).change_permit_window(
            door_id, start, end, at, ticket_id=ticket_id, reason=reason)

    def ticket_at(self, version, door_id, at, as_of=None):
        return self._resolve_version(version).ticket_at(
            door_id, at, as_of=as_of)

    # ------------------------------------------------------------------
    # Static visibility query remains available independently.
    def static_route(self, version, origin, destination, workers=1,
                     status=False):
        return self._resolve_version(version).static_route(
            origin, destination, workers=workers, status=status)

    def visible_route(self, version, origin, destination, workers=1,
                      status=False):
        return self.static_route(version, origin, destination,
                                 workers=workers, status=status)

    # ------------------------------------------------------------------
    # Adjacency is corridor topology only; permit state is evaluated per
    # query so a newly registered revision takes effect without rebuilding.
    def _get_adjacency(self, version):
        cached = self._adjacency.get(version.version)
        if cached is not None and cached[0] == version.corridor_revision:
            return cached[1]
        adjacency = defaultdict(list)
        for corridor in version.approved_corridors():
            for index in range(len(corridor.durations)):
                u = corridor.points[index]
                v = corridor.points[index + 1]
                door_id = corridor.door_legs.get(index)
                ledger = version.permit_ledgers.get(door_id) if door_id else None
                duration = corridor.durations[index]
                adjacency[u].append(_Leg(
                    u, v, duration, corridor.corridor_id, index, door_id,
                    ledger))
                if corridor.bidirectional:
                    adjacency[v].append(_Leg(
                        v, u, duration, corridor.corridor_id, index, door_id,
                        ledger))
        self._adjacency[version.version] = (version.corridor_revision,
                                           adjacency)
        return adjacency

    def _wait_limit(self, work_order, point):
        return work_order.wait_limits.get(point)

    def _relax(self, leg, now, as_of, work_order):
        """Return ``(departure, arrival, ticket)`` for this leg."""
        if leg.door_id is None:
            return now, now + leg.duration, None
        if leg.ledger is None:
            return None
        duration = work_order.leg_duration(leg.corridor_id, leg.leg_index,
                                           leg.duration)
        crossing = leg.ledger.earliest_crossing(now, duration,
                                                as_of=as_of)
        if crossing is None:
            return None
        entry, ticket = crossing
        return entry, entry + duration, ticket

    def _leg_failure(self, leg, now, as_of, work_order):
        """Return a stop code for an unusable door leg, else None."""
        if leg.door_id is None or leg.ledger is None:
            return STOP_NO_ROUTE
        if leg.ledger.ticket_at(now, as_of=as_of) is None:
            revoked = any(event.action == "revoke" and event.at <= now
                          for event in leg.ledger.events())
            if revoked:
                return STOP_DOOR_REVOKED
            return STOP_WINDOW
        return STOP_WINDOW

    def _earliest_path(self, version, origin, start_time, destination,
                       work_order, as_of=None):
        """Dijkstra over earliest-arrival labels.

        Waiting is allowed at corridor nodes, so an earlier label dominates a
        later one.  Edge relaxation applies the door permit window and the
        node's departure deadline.  Returns ``(path, arrival, failures)``
        where ``failures`` records the stop codes of blocked legs.
        """
        adjacency = self._get_adjacency(version)
        if origin == destination:
            return [], start_time, set()
        best = {origin: start_time}
        previous = {}
        failures = set()
        heap = [(start_time, 0, origin)]
        counter = 1
        while heap:
            now, _, node = heappop(heap)
            if now != best.get(node):
                continue
            if node == destination:
                break
            for leg in adjacency.get(node, ()):
                if not work_order.allows(leg.corridor_id):
                    continue
                relaxed = self._relax(leg, now, as_of, work_order)
                if relaxed is None:
                    failures.add(self._leg_failure(leg, now, as_of,
                                                   work_order))
                    continue
                departure, arrival, ticket = relaxed
                limit = self._wait_limit(work_order, node)
                if limit is not None and departure > limit:
                    failures.add(STOP_WAIT_LIMIT)
                    continue
                if arrival < best.get(leg.v, float("inf")):
                    best[leg.v] = arrival
                    previous[leg.v] = (node, leg, departure, arrival, ticket)
                    heappush(heap, (arrival, counter, leg.v))
                    counter += 1
        if destination not in best:
            return None, None, failures
        path = []
        node = destination
        while node in previous:
            node_edge = previous[node]
            prev_node, leg, departure, arrival, ticket = node_edge
            path.append((prev_node, leg, departure, arrival, ticket))
            node = prev_node
        path.reverse()
        return path, best[destination], failures

    def _append_path(self, path, current_time, items, door_uses, order_id):
        for prev_node, leg, departure, arrival, ticket in path:
            if departure > current_time:
                items.append(ItineraryItem(
                    "wait", order_id, prev_node, prev_node,
                    current_time, departure))
            items.append(ItineraryItem(
                "move", order_id, prev_node, leg.v, departure, arrival,
                corridor_id=leg.corridor_id, leg_index=leg.leg_index,
                door=leg.door_id, ticket=ticket))
            if leg.door_id is not None and ticket is not None:
                duration = arrival - departure
                door_uses.append(DoorUse(
                    leg.door_id, ticket, departure, arrival, duration,
                    corridor_id=leg.corridor_id, leg_index=leg.leg_index,
                    order_id=order_id))
            current_time = arrival
        return current_time

    # ------------------------------------------------------------------
    # Public dispatch
    def dispatch(self, work_order, as_of=None, record=True):
        if work_order.version not in self.versions:
            result = DispatchResult(
                work_order.order_id, work_order.version, STATUS_STOPPED,
                reason=STOP_VERSION, as_of=as_of, stage="version")
            return self._store(result, record)
        version = self._resolve_version(work_order.version)
        items = []
        door_uses = []
        waypoint_evidence = []
        current = work_order.origin
        now = work_order.depart
        stage = "origin"

        stages = list(work_order.waypoints)
        final_is_waypoint = bool(
            stages and stages[-1][0] == work_order.destination)
        if not final_is_waypoint and current != work_order.destination:
            stages.append((work_order.destination, work_order.due))
        elif not stages and work_order.due is not None \
                and now > work_order.due:
            result = DispatchResult(
                work_order.order_id, version.version, STATUS_STOPPED,
                reason=STOP_DUE, as_of=as_of, stage="destination")
            return self._store(result, record)

        for index, (point, deadline) in enumerate(stages):
            is_waypoint = index < len(work_order.waypoints)
            is_destination = point == work_order.destination
            path, earliest, failures = self._earliest_path(
                version, current, now, point, work_order, as_of=as_of)
            if path is None:
                reason = self._stop_reason(failures, version, current, point,
                                           work_order, as_of)
                result = DispatchResult(
                    work_order.order_id, version.version, STATUS_STOPPED,
                    itinerary=items, arrival=None, reason=reason,
                    waypoints=waypoint_evidence, door_uses=door_uses,
                    as_of=as_of, stage="destination" if is_destination
                    else "waypoint:%d" % index)
                return self._store(result, record)
            if deadline is not None and earliest > deadline:
                result = DispatchResult(
                    work_order.order_id, version.version, STATUS_STOPPED,
                    itinerary=items, arrival=None,
                    reason=STOP_DUE if is_destination else STOP_WAYPOINT,
                    waypoints=waypoint_evidence, door_uses=door_uses,
                    as_of=as_of, stage="destination" if is_destination
                    else "waypoint:%d" % index)
                return self._store(result, record)
            now = self._append_path(path, now, items, door_uses,
                                    work_order.order_id)
            current = point
            if is_waypoint:
                waypoint_evidence.append(WaypointArrival(
                    point, index, now, deadline, True, work_order.order_id))
                stage = "waypoint:%d" % index
            if is_destination:
                stage = "destination"

        if work_order.due is not None and final_is_waypoint \
                and now > work_order.due:
            result = DispatchResult(
                work_order.order_id, version.version, STATUS_STOPPED,
                itinerary=items, arrival=None, reason=STOP_DUE,
                waypoints=waypoint_evidence, door_uses=door_uses,
                as_of=as_of, stage="destination")
            return self._store(result, record)

        result = DispatchResult(
            work_order.order_id, version.version, STATUS_DISPATCHED,
            itinerary=items, arrival=now, waypoints=waypoint_evidence,
            door_uses=door_uses, as_of=as_of, stage=stage)
        result._work_order = work_order
        return self._store(result, record)

    def _stop_reason(self, failures, version, origin, destination, work_order,
                     as_of):
        """Choose the most specific stop code among blocked legs."""
        if not failures and not self._reachable(version, origin, destination,
                                                work_order):
            return STOP_NO_ROUTE
        for code in (STOP_DOOR_REVOKED, STOP_WAIT_LIMIT, STOP_WINDOW,
                     STOP_NO_ROUTE):
            if code in failures:
                return code
        return STOP_NO_ROUTE

    def _reachable(self, version, origin, destination, work_order):
        adjacency = self._get_adjacency(version)
        reachable = {origin}
        frontier = [origin]
        while frontier:
            node = frontier.pop()
            for leg in adjacency.get(node, ()):
                if not work_order.allows(leg.corridor_id):
                    continue
                if leg.v not in reachable:
                    reachable.add(leg.v)
                    frontier.append(leg.v)
        return destination in reachable

    def dispatch_many(self, work_orders, as_of=None):
        return [self.dispatch(order, as_of=as_of) for order in work_orders]

    def dispatch_many_as_of(self, work_orders, as_of=None):
        return self.dispatch_many(work_orders, as_of=as_of)

    def validate(self, result, work_order=None):
        """Return a list of human-readable violations for a result.

        A compliant itinerary starts at the order's origin and departure
        time, moves only along approved corridor legs, never overlaps items,
        keeps every door crossing inside exactly one ticket window, honours
        wait limits, arrives at waypoints in order no later than their
        deadlines, and finishes at the destination.
        """
        problems = []
        if result.status != STATUS_DISPATCHED:
            return problems
        order = work_order
        if order is None:
            order = getattr(result, "_work_order", None)
        itinerary = result.itinerary
        if not itinerary:
            if order is not None and order.origin != order.destination:
                problems.append("empty itinerary")
            return problems
        if order is not None:
            if itinerary[0].from_point != order.origin:
                problems.append("itinerary does not start at origin")
            if itinerary[0].start < order.depart:
                problems.append("itinerary starts before departure")
            if itinerary[-1].to_point != order.destination:
                problems.append("itinerary does not end at destination")
        previous_end = None
        previous_point = None
        waypoint_hits = []
        arrival_by_point = {}
        expected_points = ([point for point, _ in order.waypoints]
                           if order is not None else [])
        for item in itinerary:
            if previous_end is not None and item.start < previous_end:
                problems.append("overlapping item at %s" % item.start)
            if previous_point is not None and item.from_point != previous_point:
                problems.append("discontinuous item at %s" % item.start)
            if item.kind == "wait":
                if item.from_point != item.to_point:
                    problems.append("wait changes position")
                if order is not None:
                    limit = order.wait_limits.get(item.from_point)
                    if limit is not None and item.end > limit:
                        problems.append(
                            "wait exceeds limit at %r" % (item.from_point,))
            elif item.kind == "move":
                door_id = item.door
                if door_id is not None:
                    ticket = item.ticket
                    if ticket is None:
                        problems.append("door move without ticket")
                    elif not ticket.contains(item.start, item.end - item.start):
                        problems.append(
                            "door crossing outside ticket at %s" % item.start)
            else:
                problems.append("unknown item kind %r" % (item.kind,))
            arrival_by_point[item.to_point] = item.end
            if item.to_point in expected_points:
                waypoint_hits.append(item.to_point)
            previous_end = item.end
            previous_point = item.to_point
        if order is not None:
            # Points may be revisited; only the next required waypoint
            # advances the sequence.
            position = 0
            for point in waypoint_hits:
                if position < len(expected_points) \
                        and point == expected_points[position]:
                    position += 1
            if position != len(expected_points):
                problems.append("waypoints not visited in order")
            for point, deadline in order.waypoints:
                arrival = arrival_by_point.get(point)
                if deadline is not None and arrival is not None \
                        and arrival > deadline:
                    problems.append("waypoint %r late" % (point,))
            if order.due is not None and result.arrival is not None \
                    and result.arrival > order.due:
                problems.append("destination late")
        return problems

    def _store(self, result, record):
        if not record:
            return result
        self._record_seq += 1
        result.record_id = "%s#%d" % (result.order_id, self._record_seq)
        self.records[result.record_id] = result
        return result

    def reopen(self, record_id):
        """Return the recorded result, preserving historical permit evidence."""
        if record_id not in self.records:
            raise KeyError(record_id)
        original = self.records[record_id]
        # Return a shallow copy so callers cannot mutate the archive.
        copy = DispatchResult(
            original.order_id, original.version, original.status,
            itinerary=list(original.itinerary), arrival=original.arrival,
            reason=original.reason, waypoints=list(original.waypoints),
            door_uses=list(original.door_uses), as_of=original.as_of,
            record_id=original.record_id, stage=original.stage,
            reopened=True)
        copy._work_order = original._work_order
        return copy

    def reopen_version(self, record_id, version=None):
        """Reopen a historical record for a named map version.

        The historical approval and passage evidence is never recalculated.
        Asking for a different version is reported explicitly.
        """
        result = self.reopen(record_id)
        if version is not None and version != result.version:
            result.status = STATUS_STOPPED
            result.reason = STOP_VERSION
            result.stage = "reopen"
        return result

    def replay(self, record_id):
        return self.reopen(record_id).itinerary

    def replay_items(self, record_id):
        return [item.as_dict() for item in self.replay(record_id)]

    def records_for_order(self, order_id):
        return [result for result in self.records.values()
                if result.order_id == order_id]


def grid_obstacles(rows, cols, cell_size=1.0, clearance=2.0, origin=(0, 0)):
    """Unit-square obstacle grid with ``clearance`` metres between cells.

    Returns one polygon per cell, suitable for :class:`MapVersion`.
    """
    ox, oy = origin
    pitch_x = cell_size + clearance
    pitch_y = cell_size + clearance
    obstacles = []
    for row in range(rows):
        for col in range(cols):
            x = ox + col * pitch_x
            y = oy + row * pitch_y
            obstacles.append([
                Point(x, y),
                Point(x + cell_size, y),
                Point(x + cell_size, y + cell_size),
                Point(x, y + cell_size),
            ])
    return obstacles


def build_grid_version(version, rows, cols, cell_size=1.0, clearance=2.0,
                       origin=(0, 0)):
    return MapVersion(version, grid_obstacles(rows, cols, cell_size,
                                              clearance, origin))
