"""Constrained shortest-route planning on top of pyvisgraph.

Obstacle polygons are handled by pyvisgraph.  Route vertices are restricted to
an explicit set of approved waypoints; polygon corners only participate in the
visibility test and are never used as turning or stopping points.

Checkpoints must be visited in the given order.  Every waypoint may carry a
maximum absolute heading change in degrees.  The planner returns the shortest
route that satisfies all of those constraints, or explains per checkpoint why
no such route exists.
"""
from __future__ import division

import argparse
import json
import sys
from heapq import heappop, heappush
from itertools import count
from math import atan2, degrees, sqrt

from pyvisgraph.graph import Graph, Point
from pyvisgraph.visible_vertices import visible_vertices

STATUS_OK = 'ok'
STATUS_NO_ROUTE = 'no_route'

FAILURE_HEADING = 'reachable_but_heading_mismatch'
FAILURE_UNREACHABLE = 'unreachable'

CLASS_SATISFIED = 'satisfied'
CLASS_HEADING_DEAD_END = 'reachable_no_heading_continuation'
CLASS_UPSTREAM_HEADING = 'upstream_heading_blocked'
CLASS_UNREACHABLE = 'point_unreachable'
CLASS_ORDER_BLOCKED = 'upstream_geometry_blocked'

EPS = 1e-9


class Leg(object):
    __slots__ = ('start', 'end', 'start_point', 'end_point', 'distance',
                 'heading')

    def __init__(self, start, end, start_point, end_point):
        self.start = start
        self.end = end
        self.start_point = start_point
        self.end_point = end_point
        self.distance = _distance(start_point, end_point)
        self.heading = _heading(start_point, end_point)

    def to_dict(self):
        return {
            'from': self.start,
            'to': self.end,
            'from_point': [self.start_point.x, self.start_point.y],
            'to_point': [self.end_point.x, self.end_point.y],
            'distance_m': self.distance,
            'heading_deg': self.heading,
        }

    def __repr__(self):
        return 'Leg(%r->%r, %.6f m, %.1f deg)' % (
            self.start, self.end, self.distance, self.heading)


class TurnBasis(object):
    __slots__ = ('name', 'is_checkpoint', 'arrival_from', 'departure_to',
                 'arrival_heading', 'departure_heading', 'turn_deg',
                 'limit_deg', 'allowed', 'arrival_leg', 'departure_leg')

    def __init__(self, name, is_checkpoint, arrival_leg, departure_leg,
                 limit_deg):
        self.name = name
        self.is_checkpoint = is_checkpoint
        self.arrival_leg = arrival_leg
        self.departure_leg = departure_leg
        self.arrival_from = arrival_leg.start if arrival_leg else None
        self.departure_to = departure_leg.end if departure_leg else None
        self.arrival_heading = (
            arrival_leg.heading if arrival_leg is not None else None)
        self.departure_heading = (
            departure_leg.heading if departure_leg is not None else None)
        self.limit_deg = limit_deg
        self.turn_deg = None
        if arrival_leg is not None and departure_leg is not None:
            self.turn_deg = turn_angle(self.arrival_heading,
                                       self.departure_heading)
        self.allowed = (self.turn_deg is None or limit_deg is None or
                        self.turn_deg <= limit_deg + EPS)

    @property
    def basis(self):
        if self.arrival_leg is None and self.departure_leg is None:
            return 'start and finish coincide; no turn'
        if self.arrival_leg is None:
            return ('start: depart %s->%s for %.6f m at %.1f deg; '
                    'no arrival leg, so no turn to limit' % (
                        self.name, self.departure_to,
                        self.departure_leg.distance,
                        self.departure_heading))
        if self.departure_leg is None:
            return ('finish: arrive %s->%s for %.6f m at %.1f deg; '
                    'no departure leg, so no turn to limit' % (
                        self.arrival_from, self.name,
                        self.arrival_leg.distance,
                        self.arrival_heading))
        if self.limit_deg is None:
            return ('arrive %s->%s for %.6f m at %.1f deg; depart %s->%s '
                    'for %.6f m at %.1f deg; heading change %.1f deg, '
                    'unlimited' % (
                        self.arrival_from, self.name,
                        self.arrival_leg.distance, self.arrival_heading,
                        self.name, self.departure_to,
                        self.departure_leg.distance, self.departure_heading,
                        self.turn_deg))
        return ('arrive %s->%s for %.6f m at %.1f deg; depart %s->%s '
                'for %.6f m at %.1f deg; heading change %.1f deg vs limit '
                '%.1f deg (%s)' % (
                    self.arrival_from, self.name,
                    self.arrival_leg.distance, self.arrival_heading,
                    self.name, self.departure_to,
                    self.departure_leg.distance, self.departure_heading,
                    self.turn_deg, self.limit_deg,
                    'within' if self.allowed else 'exceeds'))

    def to_dict(self):
        return {
            'name': self.name,
            'is_checkpoint': self.is_checkpoint,
            'arrival_from': self.arrival_from,
            'departure_to': self.departure_to,
            'arrival_heading_deg': self.arrival_heading,
            'departure_heading_deg': self.departure_heading,
            'turn_deg': self.turn_deg,
            'limit_deg': self.limit_deg,
            'allowed': self.allowed,
            'basis': self.basis,
        }

    def __repr__(self):
        return 'TurnBasis(%r, turn=%r, limit=%r, allowed=%r)' % (
            self.name, self.turn_deg, self.limit_deg, self.allowed)


class TurnOption(object):
    __slots__ = ('name', 'arrival_from', 'departure_to', 'arrival_heading',
                 'departure_heading', 'turn_deg', 'limit_deg', 'allowed',
                 'arrival_distance', 'departure_distance')

    def __init__(self, name, previous, neighbour, points, limit):
        self.name = name
        self.arrival_from = previous
        self.departure_to = neighbour
        self.arrival_heading = _heading(points[previous], points[name])
        self.departure_heading = _heading(points[name], points[neighbour])
        self.turn_deg = turn_angle(self.arrival_heading,
                                   self.departure_heading)
        self.limit_deg = limit
        self.allowed = limit is None or self.turn_deg <= limit + EPS
        self.arrival_distance = _distance(points[previous], points[name])
        self.departure_distance = _distance(points[name], points[neighbour])

    @property
    def basis(self):
        text = ('arrive %s->%s for %.6f m at %.1f deg; depart %s->%s for '
                '%.6f m at %.1f deg; heading change %.1f deg' % (
                    self.arrival_from, self.name,
                    self.arrival_distance, self.arrival_heading,
                    self.name, self.departure_to,
                    self.departure_distance, self.departure_heading,
                    self.turn_deg))
        if self.limit_deg is None:
            return text + ', unlimited'
        return text + ' vs limit %.1f deg (%s)' % (
            self.limit_deg, 'within' if self.allowed else 'exceeds')

    def to_dict(self):
        return {
            'arrival_from': self.arrival_from,
            'departure_to': self.departure_to,
            'arrival_heading_deg': self.arrival_heading,
            'departure_heading_deg': self.departure_heading,
            'turn_deg': self.turn_deg,
            'limit_deg': self.limit_deg,
            'allowed': self.allowed,
            'arrival_distance_m': self.arrival_distance,
            'departure_distance_m': self.departure_distance,
            'basis': self.basis,
        }

    def __repr__(self):
        return 'TurnOption(%r->...->%r, turn=%r, limit=%r, allowed=%r)' % (
            self.arrival_from, self.departure_to, self.turn_deg,
            self.limit_deg, self.allowed)


class CheckpointReport(object):
    __slots__ = ('name', 'is_finish', 'limit_deg',
                 'geometrically_reachable', 'individually_reachable',
                 'arrived_under_limits', 'satisfied', 'classification',
                 'inbound', 'outbound', 'turn_deg', 'turn_allowed', 'options',
                 'basis')

    def __init__(self, name, is_finish, limit_deg, geometrically_reachable,
                 individually_reachable, arrived_under_limits, satisfied,
                 classification, inbound, outbound, turn_deg, turn_allowed,
                 options, basis):
        self.name = name
        self.is_finish = is_finish
        self.limit_deg = limit_deg
        self.geometrically_reachable = geometrically_reachable
        self.individually_reachable = individually_reachable
        self.arrived_under_limits = arrived_under_limits
        self.satisfied = satisfied
        self.classification = classification
        self.inbound = inbound
        self.outbound = outbound
        self.turn_deg = turn_deg
        self.turn_allowed = turn_allowed
        self.options = options
        self.basis = basis

    def to_dict(self):
        return {
            'name': self.name,
            'is_finish': self.is_finish,
            'limit_deg': self.limit_deg,
            'geometrically_reachable': self.geometrically_reachable,
            'individually_reachable': self.individually_reachable,
            'arrived_under_limits': self.arrived_under_limits,
            'satisfied': self.satisfied,
            'classification': self.classification,
            'inbound': self.inbound.to_dict() if self.inbound else None,
            'outbound': self.outbound.to_dict() if self.outbound else None,
            'turn_deg': self.turn_deg,
            'turn_allowed': self.turn_allowed,
            'options': [option.to_dict() for option in self.options],
            'basis': self.basis,
        }

    def __repr__(self):
        return 'CheckpointReport(%r, classification=%r, satisfied=%r)' % (
            self.name, self.classification, self.satisfied)


class RoutePlan(object):
    __slots__ = ('status', 'failure_kind', 'blocking_checkpoint', 'route',
                 'legs', 'turns', 'checkpoints', 'total_distance', 'message',
                 'geometric_route')

    def __init__(self, status, failure_kind, blocking_checkpoint, route, legs,
                 turns, checkpoints, total_distance, message,
                 geometric_route):
        self.status = status
        self.failure_kind = failure_kind
        self.blocking_checkpoint = blocking_checkpoint
        self.route = route
        self.legs = legs
        self.turns = turns
        self.checkpoints = checkpoints
        self.total_distance = total_distance
        self.message = message
        self.geometric_route = geometric_route

    @property
    def ok(self):
        return self.status == STATUS_OK

    def to_dict(self):
        return {
            'status': self.status,
            'failure_kind': self.failure_kind,
            'blocking_checkpoint': self.blocking_checkpoint,
            'route': self.route,
            'legs': [leg.to_dict() for leg in self.legs],
            'turns': [turn.to_dict() for turn in self.turns],
            'checkpoints': [report.to_dict()
                            for report in self.checkpoints],
            'total_distance_m': self.total_distance,
            'message': self.message,
            'geometric_route': self.geometric_route,
        }

    def __repr__(self):
        return 'RoutePlan(status=%r, route=%r, total_distance=%r)' % (
            self.status, self.route, self.total_distance)


class _SearchResult(object):
    __slots__ = ('path', 'parents', 'distances', 'arrivals',
                 'turn_rejections')

    def __init__(self):
        self.path = None
        self.parents = {}
        self.distances = {}
        self.arrivals = {}
        self.turn_rejections = []


def _as_point(value):
    if isinstance(value, Point):
        return Point(value.x, value.y)
    if isinstance(value, (tuple, list)) and len(value) >= 2:
        return Point(value[0], value[1])
    raise TypeError('a waypoint must be a Point or an (x, y) pair')


def _normalise_polygon(polygon):
    points = [_as_point(point) for point in polygon]
    if len(points) > 1 and points[0] == points[-1]:
        points.pop()
    return points


def _distance(p1, p2):
    dx = p2.x - p1.x
    dy = p2.y - p1.y
    return sqrt(dx * dx + dy * dy)


def _heading(p1, p2):
    """Planar heading in degrees, 0 = +x, counter-clockwise positive."""
    return degrees(atan2(p2.y - p1.y, p2.x - p1.x)) % 360.0


def turn_angle(heading_in, heading_out):
    """Smallest absolute heading change in degrees."""
    difference = abs(heading_in - heading_out) % 360.0
    return min(difference, 360.0 - difference)


def _cross(ax, ay, bx, by):
    return ax * by - ay * bx


def _dot(ax, ay, bx, by):
    return ax * bx + ay * by


def _clamp_unit(value):
    return max(0.0, min(1.0, value))


def _intersection_parameters(a, b, c, d):
    """Parameters along a-b where it meets segment c-d, collinear included."""
    rx = b.x - a.x
    ry = b.y - a.y
    sx = d.x - c.x
    sy = d.y - c.y
    acx = c.x - a.x
    acy = c.y - a.y
    denominator = _cross(rx, ry, sx, sy)

    if abs(denominator) > EPS:
        t = _cross(acx, acy, sx, sy) / denominator
        u = _cross(acx, acy, rx, ry) / denominator
        if -EPS <= t <= 1.0 + EPS and -EPS <= u <= 1.0 + EPS:
            return [_clamp_unit(t)]
        return []

    if abs(_cross(acx, acy, rx, ry)) > EPS:
        return []

    length_squared = _dot(rx, ry, rx, ry)
    if length_squared <= EPS:
        return []
    t1 = _dot(acx, acy, rx, ry) / length_squared
    t2 = _dot(d.x - a.x, d.y - a.y, rx, ry) / length_squared
    low = max(0.0, min(t1, t2))
    high = min(1.0, max(t1, t2))
    if low <= high + EPS:
        return [_clamp_unit(low), _clamp_unit(high)]
    return []


def _point_on_segment(point, first, second):
    rx = second.x - first.x
    ry = second.y - first.y
    length_squared = rx * rx + ry * ry
    if length_squared <= EPS:
        return _distance(point, first) <= EPS
    cross = _cross(rx, ry, point.x - first.x, point.y - first.y)
    if abs(cross) > EPS * max(1.0, sqrt(length_squared)):
        return False
    projection = _dot(point.x - first.x, point.y - first.y, rx, ry)
    return -EPS <= projection <= length_squared + EPS


def _point_in_open_polygon(point, edges):
    """True only for the strict interior; boundary and corners are outside."""
    for edge in edges:
        if _point_on_segment(point, edge.p1, edge.p2):
            return False

    inside = False
    for edge in edges:
        y1 = edge.p1.y
        y2 = edge.p2.y
        if (y1 > point.y) != (y2 > point.y):
            x_intersection = (edge.p2.x - edge.p1.x) * (
                point.y - y1) / (y2 - y1) + edge.p1.x
            if x_intersection > point.x:
                inside = not inside
    return inside


def _segment_obstacle_profile(a, b, graph):
    """Return (enters_interior, touches_boundary) for segment a-b.

    ``enters_interior`` is true when a positive-length part lies strictly
    inside an obstacle.  ``touches_boundary`` is true when the segment meets
    an obstacle edge or corner at all.  Travel along the boundary counts as
    touching but is allowed.
    """
    enters_interior = False
    touches_boundary = False
    for edges in graph.polygons.values():
        parameters = [0.0, 1.0]
        for edge in edges:
            hits = _intersection_parameters(a, b, edge.p1, edge.p2)
            if hits:
                touches_boundary = True
            parameters.extend(hits)
        parameters = sorted(set(round(value, 12) for value in parameters))
        for low, high in zip(parameters, parameters[1:]):
            if high - low <= EPS:
                continue
            fraction = (low + high) / 2.0
            middle = Point(a.x + fraction * (b.x - a.x),
                           a.y + fraction * (b.y - a.y))
            if _point_in_open_polygon(middle, edges):
                enters_interior = True
                break
        if enters_interior:
            break
    return enters_interior, touches_boundary


def _point_strictly_between(point, first, second):
    """True when point lies on the open segment first-second."""
    if point == first or point == second:
        return False
    if not _point_on_segment(point, first, second):
        return False
    rx = second.x - first.x
    ry = second.y - first.y
    projection = _dot(point.x - first.x, point.y - first.y, rx, ry)
    return EPS < projection < _dot(rx, ry, rx, ry) - EPS


class _VisibilityMap(object):
    """Visibility between approved waypoints only.

    pyvisgraph supplies the polygons and its visibility scan.  The route
    specification allows travel along obstacle boundaries, so a segment is
    blocked exactly when a positive-length part of it lies strictly inside an
    obstacle.  When a leg touches no obstacle at all, pyvisgraph's normal
    visibility scan decides.
    """

    def __init__(self, names, points, polygons):
        self.names = list(names)
        self.points = points
        self.graph = Graph(polygons)
        self.adjacency = dict((name, []) for name in names)
        self._cache = {}
        for index, first in enumerate(self.names):
            for second in self.names[index + 1:]:
                if self.visible(first, second):
                    self.adjacency[first].append(second)
                    self.adjacency[second].append(first)
        for name in self.adjacency:
            self.adjacency[name].sort()

    def _passes_other_waypoint(self, first, second):
        p1 = self.points[first]
        p2 = self.points[second]
        for name in self.names:
            if name == first or name == second:
                continue
            if _point_strictly_between(self.points[name], p1, p2):
                return True
        return False

    def visible(self, first, second):
        key = (first, second) if first < second else (second, first)
        if key in self._cache:
            return self._cache[key]
        if first == second:
            return False
        p1 = self.points[first]
        p2 = self.points[second]
        # A leg may not silently pass through another approved waypoint: it
        # would skip the checkpoint bookkeeping for that waypoint.
        if self._passes_other_waypoint(first, second):
            result = False
        else:
            enters_interior, touches_boundary = _segment_obstacle_profile(
                p1, p2, self.graph)
            if enters_interior:
                result = False
            elif touches_boundary or not self.graph.polygons:
                # pyvisgraph can reject a boundary-grazing leg.  The
                # specification allows the boundary, so only the strict
                # interior blocks such a leg.
                result = True
            else:
                result = p2 in visible_vertices(
                    p1, self.graph, destination=p2)
        self._cache[key] = result
        return result


def _validate(waypoints, start, goal, checkpoints, turn_limits):
    if start not in waypoints:
        raise ValueError('start must be an approved waypoint')
    if goal not in waypoints:
        raise ValueError('goal must be an approved waypoint')
    if len(set(checkpoints)) != len(checkpoints):
        raise ValueError('checkpoints must be unique')
    for name in checkpoints:
        if name not in waypoints:
            raise ValueError('checkpoint %s is not an approved waypoint'
                             % name)
    if goal in checkpoints and checkpoints[-1] != goal:
        raise ValueError('when the finish is a checkpoint it must be last')
    for name, limit in turn_limits.items():
        if name not in waypoints:
            raise ValueError('turn limit refers to unknown waypoint %s'
                             % name)
        if limit is not None and limit < 0:
            raise ValueError('a turn limit must be non-negative')


def _progress_after(name, progress, checkpoints):
    """Advance checkpoint progress when entering ``name``.

    Earlier checkpoints may be revisited; a later checkpoint may not be
    entered before its turn.  Returns None for an out-of-order entry.
    """
    if progress < len(checkpoints) and name == checkpoints[progress]:
        return progress + 1
    if name in checkpoints:
        index = checkpoints.index(name)
        if index < progress:
            return progress
        return None
    return progress


def _search(visibility, start, goal, checkpoints, limits, enforce_turns):
    """Dijkstra over (waypoint, previous waypoint, checkpoint progress)."""
    result = _SearchResult()
    counter = count()
    progress = _progress_after(start, 0, checkpoints)
    if progress is None:
        return result
    start_state = (start, None, progress)
    queue = [(0.0, next(counter), start_state)]
    result.parents[start_state] = None
    best = {start_state: 0.0}

    while queue:
        distance, _, state = heappop(queue)
        if state in result.distances:
            continue
        result.distances[state] = distance
        current, previous, progress = state

        if current == goal:
            if progress == len(checkpoints):
                result.path = _path_from_states(result.parents, state)
                return result
            continue

        for neighbour in visibility.adjacency[current]:
            next_progress = _progress_after(neighbour, progress, checkpoints)
            if next_progress is None:
                continue
            if neighbour == goal and next_progress != len(checkpoints):
                continue

            limit = limits.get(current)
            if (enforce_turns and previous is not None and
                    limit is not None):
                arrival_heading = _heading(visibility.points[previous],
                                           visibility.points[current])
                departure_heading = _heading(visibility.points[current],
                                             visibility.points[neighbour])
                turn = turn_angle(arrival_heading, departure_heading)
                if turn > limit + EPS:
                    rejection = (current, previous, neighbour, turn, limit)
                    if rejection not in result.turn_rejections:
                        result.turn_rejections.append(rejection)
                    continue

            next_state = (neighbour, current, next_progress)
            next_distance = distance + _distance(
                visibility.points[current], visibility.points[neighbour])
            if next_state in result.distances:
                continue
            if next_distance < best.get(next_state, float('inf')):
                best[next_state] = next_distance
                result.parents[next_state] = state
                heappush(queue, (next_distance, next(counter), next_state))

            if neighbour in checkpoints:
                result.arrivals.setdefault(neighbour, [])
                if next_state not in result.arrivals[neighbour]:
                    result.arrivals[neighbour].append(next_state)

    return result


def _path_from_states(parents, state):
    states = [state]
    while parents.get(state) is not None:
        state = parents[state]
        states.append(state)
    states.reverse()
    return [item[0] for item in states]


def _reachable_states(visibility, start, goal, checkpoints):
    """States reachable without turn limits but respecting checkpoint order."""
    progress = _progress_after(start, 0, checkpoints)
    if progress is None:
        return set()
    states = set([(start, progress)])
    pending = [(start, progress)]
    while pending:
        current, progress = pending.pop()
        if current == goal and progress == len(checkpoints):
            continue
        for neighbour in visibility.adjacency[current]:
            next_progress = _progress_after(neighbour, progress, checkpoints)
            if next_progress is None:
                continue
            if neighbour == goal and next_progress != len(checkpoints):
                continue
            candidate = (neighbour, next_progress)
            if candidate not in states:
                states.add(candidate)
                pending.append(candidate)
    return states


def _free_reachable(visibility, start):
    """Waypoints reachable from the start ignoring checkpoint order."""
    reachable = set([start])
    pending = [start]
    while pending:
        current = pending.pop()
        for neighbour in visibility.adjacency[current]:
            if neighbour not in reachable:
                reachable.add(neighbour)
                pending.append(neighbour)
    return reachable


def _legs_for_route(route, points):
    return [Leg(first, second, points[first], points[second])
            for first, second in zip(route, route[1:])]


def _turn_bases(route, legs, checkpoints, limits):
    checkpoint_set = set(checkpoints)
    bases = []
    for index, name in enumerate(route):
        arrival = legs[index - 1] if index > 0 else None
        departure = legs[index] if index < len(legs) else None
        bases.append(TurnBasis(name, name in checkpoint_set, arrival,
                               departure, limits.get(name)))
    return bases


def _options_at(name, arrivals, visibility, checkpoints, goal, limits):
    options = []
    seen = set()
    for arrival_state in arrivals:
        _, previous, progress = arrival_state
        for neighbour in visibility.adjacency[name]:
            next_progress = _progress_after(neighbour, progress, checkpoints)
            if next_progress is None:
                continue
            if neighbour == goal and next_progress != len(checkpoints):
                continue
            key = (previous, neighbour)
            if key in seen:
                continue
            seen.add(key)
            options.append(TurnOption(
                name, previous, neighbour, visibility.points,
                limits.get(name)))
    return options


def _checkpoint_reports(waypoints, goal, checkpoints, limits, visibility,
                        constrained, geometry_states, free_reachable,
                        route_turns):
    """Build one report per required checkpoint.

    The report separates individual reachability, ordered geometric
    reachability, arrival under the turn limits, and local turn validity.
    """
    route_turns = dict((turn.name, turn)
                       for turn in route_turns if turn.is_checkpoint)
    drafts = []
    for position, name in enumerate(checkpoints):
        ordered_state = (name, position + 1)
        geometrically_reachable = ordered_state in geometry_states
        individually_reachable = name in free_reachable
        arrivals = constrained.arrivals.get(name, [])
        earned = route_turns.get(name)
        if earned is not None and earned.allowed:
            classification = CLASS_SATISFIED
        elif not geometrically_reachable:
            if individually_reachable:
                classification = CLASS_ORDER_BLOCKED
            else:
                classification = CLASS_UNREACHABLE
        elif not arrivals:
            classification = CLASS_UPSTREAM_HEADING
        else:
            classification = CLASS_HEADING_DEAD_END
        drafts.append({
            'name': name,
            'position': position,
            'geometrically_reachable': geometrically_reachable,
            'individually_reachable': individually_reachable,
            'arrivals': arrivals,
            'earned': earned,
            'classification': classification,
        })

    first_heading_block = None
    for draft in drafts:
        if (draft['classification'] in (CLASS_HEADING_DEAD_END,
                                        CLASS_UPSTREAM_HEADING) and
                first_heading_block is None):
            first_heading_block = draft['name']
    reports = []
    for draft in drafts:
        name = draft['name']
        position = draft['position']
        arrivals = draft['arrivals']
        classification = draft['classification']
        options = _options_at(name, arrivals, visibility, checkpoints, goal,
                              limits)
        allowed_options = [option for option in options if option.allowed]
        earned = draft['earned']

        if classification == CLASS_UNREACHABLE:
            basis = ('no visible path from the start reaches %s, even with '
                     'the checkpoint order and all turn limits removed'
                     % name)
        elif classification == CLASS_ORDER_BLOCKED:
            earlier = None
            for index, candidate in enumerate(checkpoints[:position]):
                if (candidate, index + 1) not in geometry_states:
                    earlier = candidate
                    break
            if earlier is not None:
                basis = ('%s cannot be reached in checklist order even with '
                         'the turn limits removed because the earlier '
                         'checkpoint %s is not reachable in order' % (
                             name, earlier))
            else:
                basis = ('%s is individually reachable, but only by passing '
                         'a later checkpoint first; the required checklist '
                         'order forbids that, so no ordered path reaches it'
                         % name)
        elif classification == CLASS_SATISFIED:
            basis = earned.basis
        elif classification == CLASS_UPSTREAM_HEADING:
            blocker = first_heading_block if first_heading_block is not None \
                else name
            basis = ('%s is reachable in checklist order with the turn '
                     'limits removed, but no heading-compliant route reaches '
                     'it; the required departure from checkpoint %s cannot '
                     'meet its turn limit' % (name, blocker))
        else:
            if allowed_options:
                basis = ('arrives under the heading limits and some local '
                         'departure is allowed (%s), but none of those '
                         'departures can complete the remaining ordered '
                         'checkpoints' % '; '.join(
                             option.basis for option in allowed_options))
            elif options:
                basis = ('arrives under the heading limits, but every visible '
                         'departure breaks the limit: %s' % '; '.join(
                             option.basis for option in options))
            else:
                basis = ('arrives under the heading limits, but has no '
                         'visible departure at all')

        inbound = earned.arrival_leg if earned is not None else None
        outbound = earned.departure_leg if earned is not None else None
        if inbound is None and arrivals:
            _, previous, _ = arrivals[0]
            inbound = Leg(previous, name, visibility.points[previous],
                          visibility.points[name])
        turn_deg = earned.turn_deg if earned is not None else None
        turn_allowed = earned.allowed if earned is not None else None

        reports.append(CheckpointReport(
            name, name == goal, limits.get(name),
            draft['geometrically_reachable'],
            draft['individually_reachable'], bool(arrivals),
            classification == CLASS_SATISFIED, classification, inbound,
            outbound, turn_deg, turn_allowed, options, basis))
    return reports


def _first_missing_checkpoint(checkpoints, geometry_states):
    for position, name in enumerate(checkpoints):
        if (name, position + 1) not in geometry_states:
            return name
    return None


def plan_route(waypoints, start, goal, checkpoints=None, turn_limits=None,
               obstacles=None):
    """Plan a shortest route through ordered checkpoints.

    ``waypoints`` maps names to points and is the complete set of permitted
    turning/stopping vertices.  ``checkpoints`` is the required visiting
    order.  ``turn_limits`` maps a waypoint name to the maximum absolute
    heading change in degrees; a missing name means unlimited.  ``obstacles``
    is a list of polygons used only by the visibility test.
    """
    checkpoints = list(checkpoints or [])
    turn_limits = dict(turn_limits or {})
    obstacles = list(obstacles or [])

    waypoints = dict((name, _as_point(point))
                     for name, point in waypoints.items())
    _validate(waypoints, start, goal, checkpoints, turn_limits)
    limits = dict((name, turn_limits.get(name))
                  for name in waypoints if name in turn_limits)

    names = sorted(waypoints)
    polygons = [_normalise_polygon(polygon) for polygon in obstacles]
    visibility = _VisibilityMap(names, waypoints, polygons)

    constrained = _search(visibility, start, goal, checkpoints, limits, True)
    geometric = _search(visibility, start, goal, checkpoints, limits, False)
    geometry_states = _reachable_states(visibility, start, goal, checkpoints)
    free_reachable = _free_reachable(visibility, start)
    geometric_route = geometric.path or []

    if constrained.path is not None:
        route = constrained.path
        legs = _legs_for_route(route, waypoints)
        turns = _turn_bases(route, legs, checkpoints, limits)
        checkpoint_reports = _checkpoint_reports(
            waypoints, goal, checkpoints, limits, visibility, constrained,
            geometry_states, free_reachable, turns)
        total = sum(leg.distance for leg in legs)
        return RoutePlan(
            STATUS_OK, None, None, route, legs, turns, checkpoint_reports,
            total, 'shortest route satisfies every checkpoint order and '
            'heading limit', geometric_route)

    checkpoint_reports = _checkpoint_reports(
        waypoints, goal, checkpoints, limits, visibility, constrained,
        geometry_states, free_reachable, [])
    blocking = _first_missing_checkpoint(checkpoints, geometry_states)
    if geometric.path is None:
        failure_kind = FAILURE_UNREACHABLE
        if blocking is not None:
            report = [item for item in checkpoint_reports
                      if item.name == blocking][0]
            if report.individually_reachable:
                message = ('checkpoint %s exists on the map and can be '
                           'reached on its own, but not after the earlier '
                           'checkpoints in the checklist; the ordering makes '
                           'the remaining route impossible' % blocking)
            else:
                message = ('checkpoint %s cannot be reached from the start '
                           'even with the turn limits removed' % blocking)
        else:
            message = ('finish %s cannot be reached after all checkpoints, '
                       'even with the turn limits removed' % goal)
    else:
        failure_kind = FAILURE_HEADING
        message = ('every checkpoint is geometrically reachable in order and '
                   'a route exists when turn limits are ignored, but no '
                   'single route satisfies all heading limits')
    return RoutePlan(
        STATUS_NO_ROUTE, failure_kind, blocking, [], [], [],
        checkpoint_reports, None, message, geometric_route)


def format_plan(plan, waypoints):
    """Human-readable route sheet suitable for handing to a boat crew."""
    points = dict((name, _as_point(point))
                  for name, point in waypoints.items())
    lines = ['status: %s' % plan.status]
    if plan.failure_kind:
        lines.append('failure: %s' % plan.failure_kind)

    if plan.route:
        lines.append('route: %s' % ' -> '.join(
            '%s(%.3f, %.3f)' % (name, points[name].x, points[name].y)
            for name in plan.route))
        for leg in plan.legs:
            lines.append('leg %s -> %s: %.6f m, heading %.1f deg' % (
                leg.start, leg.end, leg.distance, leg.heading))
        lines.append('total distance: %.6f m' % plan.total_distance)
        for turn in plan.turns:
            lines.append('waypoint %s: %s' % (turn.name, turn.basis))
    else:
        lines.append('route: none')
        if plan.geometric_route:
            lines.append('route ignoring heading limits (reference only): %s'
                         % ' -> '.join(plan.geometric_route))
        if plan.blocking_checkpoint is not None:
            lines.append('blocking checkpoint: %s' % plan.blocking_checkpoint)
        for report in plan.checkpoints:
            lines.append('checkpoint %s [%s]: %s' % (
                report.name, report.classification, report.basis))

    lines.append('summary: %s' % plan.message)
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Plan a constrained buoy-inspection route.')
    parser.add_argument(
        'scenario', help="JSON scenario file, or '-' to read standard input")
    parser.add_argument('--json', action='store_true',
                        help='emit the complete plan as JSON')
    args = parser.parse_args(argv)

    if args.scenario == '-':
        scenario = json.loads(sys.stdin.read())
    else:
        with open(args.scenario) as handle:
            scenario = json.load(handle)

    obstacles = scenario.get('obstacles', [])
    plan = plan_route(
        scenario['waypoints'], scenario['start'], scenario['goal'],
        scenario.get('checkpoints'), scenario.get('turn_limits'), obstacles)
    if args.json:
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_plan(plan, scenario['waypoints']))


if __name__ == '__main__':
    import sys
    main()
