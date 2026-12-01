"""Acceptance tests for the constrained buoy-inspection route planner."""
from __future__ import division

from math import sqrt

import pytest

from pyvisgraph.route import (
    CLASS_HEADING_DEAD_END,
    CLASS_ORDER_BLOCKED,
    CLASS_SATISFIED,
    CLASS_UNREACHABLE,
    CLASS_UPSTREAM_HEADING,
    FAILURE_HEADING,
    FAILURE_UNREACHABLE,
    STATUS_NO_ROUTE,
    STATUS_OK,
    format_plan,
    plan_route,
    turn_angle,
)

WAYPOINTS = {
    'S': (0.0, 0.0),
    'A': (1.0, -1.0),
    'M': (2.0, 0.0),
    'T': (2.0, 2.0),
}
CHECKPOINTS = ['M', 'T']
LIMITS = {'M': 45.0}
RECTANGLE = [[(0.4, -0.6), (0.6, -0.6), (0.6, -0.4), (0.4, -0.4)]]


def checkpoint(plan, name):
    return [item for item in plan.checkpoints if item.name == name][0]


def leg(plan, start, end):
    return [item for item in plan.legs
            if item.start == start and item.end == end][0]


def test_turn_angle_wraps_around_zero():
    assert turn_angle(350.0, 10.0) == pytest.approx(20.0)
    assert turn_angle(45.0, 90.0) == pytest.approx(45.0)
    assert turn_angle(315.0, 45.0) == pytest.approx(90.0)


def test_unobstructed_route_uses_the_approved_waypoint():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS)
    assert plan.status == STATUS_OK
    assert plan.route == ['S', 'A', 'M', 'T']
    assert plan.total_distance == pytest.approx(2.0 + 2.0 * sqrt(2.0))


def test_unobstructed_route_legs_and_headings():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS)
    assert leg(plan, 'S', 'A').distance == pytest.approx(sqrt(2.0))
    assert leg(plan, 'S', 'A').heading == pytest.approx(315.0)
    assert leg(plan, 'A', 'M').distance == pytest.approx(sqrt(2.0))
    assert leg(plan, 'A', 'M').heading == pytest.approx(45.0)
    assert leg(plan, 'M', 'T').distance == pytest.approx(2.0)
    assert leg(plan, 'M', 'T').heading == pytest.approx(90.0)


def test_unobstructed_route_turns_match_the_brief():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS)
    turns = dict((item.name, item) for item in plan.turns)
    assert turns['A'].turn_deg == pytest.approx(90.0)
    assert turns['A'].limit_deg is None
    assert turns['A'].allowed
    assert turns['M'].turn_deg == pytest.approx(45.0)
    assert turns['M'].limit_deg == pytest.approx(45.0)
    assert turns['M'].allowed


def test_m_without_the_approved_waypoint_breaks_the_limit():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS)
    straight = plan_route({'S': (0, 0), 'M': (2, 0), 'T': (2, 2)},
                          'S', 'T', CHECKPOINTS, LIMITS)
    assert plan.route == ['S', 'A', 'M', 'T']
    assert straight.status == STATUS_NO_ROUTE
    assert straight.failure_kind == FAILURE_HEADING
    options = checkpoint(straight, 'M').options
    assert any(option.turn_deg == pytest.approx(90.0) and
               option.departure_to == 'T' for option in options)
    assert not any(option.allowed for option in options)


def test_blocked_rectangle_leaves_individually_visible_legs():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS, RECTANGLE)
    assert plan.status == STATUS_NO_ROUTE
    assert plan.failure_kind == FAILURE_HEADING
    assert plan.geometric_route == ['S', 'M', 'T']
    assert plan.route == []


def test_blocked_rectangle_blocks_only_s_to_a():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS, RECTANGLE)
    options = checkpoint(plan, 'M').options
    arrivals = set(option.arrival_from for option in options)
    departures = set(option.departure_to for option in options)
    assert arrivals == set(['S'])
    assert 'T' in departures
    assert 'A' in departures
    assert 'S' in departures


def test_blocked_rectangle_m_has_no_legal_departure():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS, RECTANGLE)
    report = checkpoint(plan, 'M')
    assert report.classification == CLASS_HEADING_DEAD_END
    assert report.arrived_under_limits
    assert not report.satisfied
    assert not any(option.allowed for option in report.options)
    assert report.turn_allowed is None
    sharpest = [option.turn_deg for option in report.options
                if option.departure_to == 'T'][0]
    assert sharpest == pytest.approx(90.0)


def test_blocked_rectangle_finish_is_blamed_on_upstream_turn():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS, RECTANGLE)
    report = checkpoint(plan, 'T')
    assert report.classification == CLASS_UPSTREAM_HEADING
    assert report.geometrically_reachable
    assert not report.arrived_under_limits
    assert 'M' in report.basis


def test_whole_route_missing_but_checkpoints_geometrically_reachable():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS, RECTANGLE)
    assert plan.failure_kind == FAILURE_HEADING
    assert plan.blocking_checkpoint is None
    assert plan.message.startswith('every checkpoint is geometrically')


def test_geometry_blocked_checkpoint_is_reported_as_unreachable():
    wall = [[(1.5, -0.5), (1.9, -0.5), (1.9, 0.5), (1.5, 0.5)]]
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS, wall)
    assert plan.status == STATUS_NO_ROUTE
    assert plan.blocking_checkpoint == 'M'
    assert plan.failure_kind == FAILURE_UNREACHABLE
    assert not plan.route
    report = checkpoint(plan, 'M')
    assert report.classification in (CLASS_UNREACHABLE, CLASS_ORDER_BLOCKED)
    assert not report.satisfied


def test_iso_blocked_checkpoint_is_classified_unreachable():
    ring = [[(-0.2, -0.2), (0.2, -0.2), (0.2, 0.2), (-0.2, 0.2)]]
    waypoints = {'S': (0, 0), 'A': (1, -1), 'M': (2, 0), 'T': (2, 2)}
    plan = plan_route(waypoints, 'S', 'T', CHECKPOINTS, LIMITS, ring)
    assert plan.status == STATUS_NO_ROUTE
    assert plan.failure_kind == FAILURE_UNREACHABLE
    assert plan.blocking_checkpoint == 'M'


def test_only_approved_waypoints_are_used_as_route_vertices():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS, RECTANGLE)
    assert plan.geometric_route == ['S', 'M', 'T']
    assert set(plan.geometric_route) <= set(WAYPOINTS)
    for item in plan.legs:
        assert item.start in WAYPOINTS
        assert item.end in WAYPOINTS


def test_route_sheet_contains_legs_and_turn_evidence():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS)
    sheet = format_plan(plan, WAYPOINTS)
    assert 'S -> A: 1.414214 m, heading 315.0 deg' in sheet
    assert 'A -> M: 1.414214 m, heading 45.0 deg' in sheet
    assert 'M -> T: 2.000000 m, heading 90.0 deg' in sheet
    assert 'total distance: 4.828427 m' in sheet
    assert 'heading change 45.0 deg vs limit 45.0 deg (within)' in sheet


def test_route_sheet_for_blocked_case_has_no_route_marker():
    plan = plan_route(WAYPOINTS, 'S', 'T', CHECKPOINTS, LIMITS, RECTANGLE)
    sheet = format_plan(plan, WAYPOINTS)
    assert 'route: none' in sheet
    assert 'S -> M -> T' in sheet
    assert 'reachable_no_heading_continuation' in sheet


def test_out_of_order_finish_is_rejected():
    with pytest.raises(ValueError):
        plan_route(WAYPOINTS, 'S', 'T', ['T', 'M'], LIMITS)


def test_unreachable_last_checkpoint_after_finish_is_rejected():
    plan = plan_route(WAYPOINTS, 'S', 'T', ['M', 'T'], LIMITS)
    assert plan.status == STATUS_OK
    with pytest.raises(ValueError):
        plan_route(WAYPOINTS, 'S', 'T', ['M', 'T', 'A'], LIMITS)


def test_finish_need_not_be_a_checkpoint():
    plan = plan_route(WAYPOINTS, 'S', 'T', ['M'], LIMITS)
    assert plan.status == STATUS_OK
    assert plan.route[0] == 'S'
    assert plan.route[-1] == 'T'
    assert 'M' in plan.route


def test_unknown_checkpoint_is_rejected():
    with pytest.raises(ValueError):
        plan_route(WAYPOINTS, 'S', 'T', ['X'], LIMITS)
