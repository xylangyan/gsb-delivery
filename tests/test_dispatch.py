"""Dispatch, permit and replay behaviour."""

import json
import time

import pytest

from pyvisgraph import Point
from pyvisgraph.dispatch import (Corridor, Dispatcher, Door, MapVersion,
                                 WorkOrder, build_grid_version,
                                 grid_obstacles)
from pyvisgraph.replay import load_scenario, run_document


def sample_version(version="v1", with_detour=True, window=(100, 104)):
    version_obj = MapVersion(version, [[Point(3, 1), Point(3, 2),
                                        Point(4, 2), Point(4, 1)]])
    version_obj.add_door(Door("D1", Point(2, 0), Point(4, 0)),
                         window=window)
    version_obj.add_corridor(Corridor(
        "straight",
        [Point(0, 0), Point(2, 0), Point(4, 0), Point(5, 0), Point(7, 0)],
        durations=[2, 2, 1, 2], door_legs={1: "D1"}))
    if with_detour:
        version_obj.add_corridor(Corridor(
            "detour",
            [Point(0, 0), Point(2, -1), Point(5, 0), Point(7, 0)],
            durations=[3, 4, 2]))
    return version_obj


def sample_order(order_id="W1", version="v1"):
    return WorkOrder(
        order_id, version, Point(0, 0), Point(7, 0), depart=101,
        waypoints=[(Point(5, 0), 109), (Point(7, 0), 111)])


def test_sample_uses_detour_and_arrives_at_110():
    dispatcher = Dispatcher([sample_version()])
    result = dispatcher.dispatch(sample_order())
    assert result.status == "dispatched"
    assert result.arrival == 110
    assert result.reason is None
    assert result.door_uses == []
    assert [item.kind for item in result.itinerary] == ["move", "move", "move"]
    assert [item.corridor_id for item in result.itinerary] == [
        "detour", "detour", "straight"]
    assert [(w.arrival, w.deadline, w.met) for w in result.waypoints] == [
        (108, 109, True), (110, 111, True)]
    assert dispatcher.validate(result, sample_order()) == []


def test_straight_door_route_cannot_finish_before_close():
    dispatcher = Dispatcher([sample_version(with_detour=False)])
    result = dispatcher.dispatch(sample_order())
    # Departing at 101 reaches the door at 103, and a two-second crossing
    # would end at 105, after the door closes at 104.  With no approved
    # detour the order must be stopped rather than issued.
    assert result.status == "stopped"
    assert result.reason == "door_window_missed"


def test_exact_close_time_is_not_a_permit():
    dispatcher = Dispatcher([sample_version(with_detour=False)])
    order = WorkOrder("W2", "v1", Point(0, 0), Point(7, 0), depart=100)
    result = dispatcher.dispatch(order)
    # Arrival at the door is 102 and crossing takes 2 seconds: exactly 104
    # is outside the half-open window, so the route is not available.
    assert result.status == "stopped"
    assert result.reason == "door_window_missed"


def test_door_crossing_uses_one_ticket_with_evidence():
    dispatcher = Dispatcher([sample_version()])
    order = WorkOrder("W3", "v1", Point(0, 0), Point(7, 0), depart=98)
    result = dispatcher.dispatch(order)
    assert result.status == "dispatched"
    assert result.arrival == 105
    use = result.door_uses[0]
    assert use.door_id == "D1"
    assert (use.entry, use.exit) == (100, 102)
    assert use.ticket.window == (100, 104)
    assert use.ticket.contains(use.entry, use.duration)
    move = [item for item in result.itinerary if item.door][0]
    assert move.ticket is use.ticket


def test_waiting_at_permitted_node_is_recorded():
    version_obj = sample_version(window=(104, 108))
    version_obj.add_corridor(Corridor(
        "only_door",
        [Point(0, 0), Point(2, 0), Point(4, 0), Point(5, 0), Point(7, 0)],
        durations=[2, 2, 1, 2], door_legs={1: "D1"}))
    dispatcher = Dispatcher([version_obj])
    order = WorkOrder("W4", "v1", Point(0, 0), Point(7, 0), depart=96,
                      allowed_corridors=["only_door"])
    result = dispatcher.dispatch(order)
    assert result.status == "dispatched"
    assert result.arrival == 109
    wait = [item for item in result.itinerary if item.kind == "wait"]
    assert len(wait) == 1
    assert wait[0].from_point == Point(2, 0)
    assert (wait[0].start, wait[0].end) == (98, 104)
    assert result.door_uses[0].entry == 104


def test_unapproved_shortcut_is_never_issued():
    version_obj = sample_version()
    version_obj.add_corridor(Corridor(
        "shortcut", [Point(0, 0), Point(7, 0)], durations=[7]))
    dispatcher = Dispatcher([version_obj])
    order = WorkOrder("W5", "v1", Point(0, 0), Point(7, 0), depart=101,
                      allowed_corridors=["straight", "detour"])
    result = dispatcher.dispatch(order)
    assert result.status == "dispatched"
    assert "shortcut" not in [item.corridor_id for item in result.itinerary]
    assert result.arrival == 110


def test_waypoint_order_and_deadlines():
    dispatcher = Dispatcher([sample_version()])
    order = WorkOrder("W6", "v1", Point(0, 0), Point(7, 0), depart=101,
                      waypoints=[(Point(5, 0), 107), (Point(7, 0), 111)])
    result = dispatcher.dispatch(order)
    assert result.status == "stopped"
    assert result.reason == "waypoint_deadline_missed"


def test_revoke_stops_without_detour():
    version_obj = sample_version(with_detour=False)
    dispatcher = Dispatcher([version_obj])
    dispatcher.revoke_permit("v1", "D1", at=102)
    order = WorkOrder("W7", "v1", Point(0, 0), Point(7, 0), depart=105)
    result = dispatcher.dispatch(order)
    assert result.status == "stopped"
    assert result.reason == "door_permit_revoked_no_detour"


def test_revoke_does_not_stop_crossing_already_under_way():
    version_obj = sample_version(with_detour=False)
    dispatcher = Dispatcher([version_obj])
    dispatcher.revoke_permit("v1", "D1", at=103)
    # Departing at 98 enters the door at 100 and is already inside when the
    # revocation takes effect at 103; the old ticket still applies.
    order = WorkOrder("W7b", "v1", Point(0, 0), Point(7, 0), depart=98)
    result = dispatcher.dispatch(order)
    assert result.status == "dispatched"
    assert result.door_uses[0].ticket.window == (100, 104)
    # A later request that has not started must use the revoked state.
    later = dispatcher.dispatch(WorkOrder("W7c", "v1", Point(0, 0),
                                         Point(7, 0), depart=105))
    assert later.status == "stopped"
    assert later.reason == "door_permit_revoked_no_detour"


def test_hold_keeps_old_ticket_and_rewindow_is_effective():
    version_obj = sample_version(window=(100, 104), with_detour=False)
    dispatcher = Dispatcher([version_obj])
    dispatcher.hold_permit("v1", "D1", at=103)
    before = dispatcher.dispatch(WorkOrder("W8", "v1", Point(0, 0),
                                           Point(7, 0), depart=98))
    assert before.status == "dispatched"
    assert before.door_uses[0].ticket.window == (100, 104)
    assert dispatcher.ticket_at("v1", "D1", 103) is not None

    dispatcher.change_permit_window("v1", "D1", 106, 110, at=104)
    after = dispatcher.dispatch(WorkOrder("W9", "v1", Point(0, 0),
                                          Point(7, 0), depart=101))
    assert after.status == "dispatched"
    assert after.door_uses[0].ticket.window == (106, 110)
    assert after.door_uses[0].entry == 106
    assert dispatcher.ticket_at("v1", "D1", 103).window == (100, 104)
    assert dispatcher.ticket_at("v1", "D1", 105).window == (106, 110)


def test_unknown_door_on_corridor_is_rejected():
    version_obj = MapVersion("v1")
    corridor = Corridor("c", [Point(0, 0), Point(1, 0), Point(2, 0)],
                        durations=[1, 1], door_legs={1: "missing"})
    with pytest.raises(ValueError):
        version_obj.add_corridor(corridor)


def test_as_of_preserves_history_before_revoke():
    version_obj = sample_version()
    dispatcher = Dispatcher([version_obj])
    dispatcher.revoke_permit("v1", "D1", at=102)
    historical = dispatcher.dispatch(
        WorkOrder("W10", "v1", Point(0, 0), Point(7, 0), depart=98),
        as_of=101)
    assert historical.status == "dispatched"
    assert historical.door_uses[0].ticket.window == (100, 104)


def test_reopen_shows_original_evidence_after_later_changes():
    version_obj = sample_version()
    dispatcher = Dispatcher([version_obj])
    original = dispatcher.dispatch(sample_order())
    dispatcher.revoke_permit("v1", "D1", at=103)
    dispatcher.change_permit_window("v1", "D1", 120, 130, at=104)
    reopened = dispatcher.reopen(original.record_id)
    assert reopened.status == "dispatched"
    assert reopened.reopened is True
    assert reopened.arrival == 110
    assert reopened.itinerary == original.itinerary
    # A version mismatch is explicit and does not rewrite the record.
    mismatch = dispatcher.reopen_version(original.record_id, "v2")
    assert mismatch.status == "stopped"
    assert mismatch.reason == "version_mismatch"


def test_versions_are_isolated():
    v1 = sample_version("v1", window=(100, 104))
    v2 = sample_version("v2", with_detour=False, window=(120, 124))
    dispatcher = Dispatcher([v1, v2])
    dispatcher.revoke_permit("v1", "D1", at=102)
    order = WorkOrder("W11", "v2", Point(0, 0), Point(7, 0), depart=98)
    result = dispatcher.dispatch(order)
    assert result.status == "dispatched"
    assert result.door_uses[0].ticket.window == (120, 124)
    # v1 is revoked but v2's identically named door is unaffected.
    assert dispatcher.ticket_at("v1", "D1", 105) is None


def test_static_route_remains_independently_queryable():
    version_obj = sample_version()
    assert version_obj.static_route(Point(0, 0), Point(7, 0)) == [
        Point(0, 0), Point(7, 0)]
    dispatcher = Dispatcher([version_obj])
    assert dispatcher.static_route("v1", Point(0, 0), Point(7, 0)) == [
        Point(0, 0), Point(7, 0)]
    # Dispatching and permit changes never mutate the static graph.
    dispatcher.dispatch(sample_order())
    dispatcher.revoke_permit("v1", "D1", at=102)
    assert dispatcher.static_route("v1", Point(0, 0), Point(7, 0)) == [
        Point(0, 0), Point(7, 0)]
    assert version_obj._static_graph is not None


def test_grid_obstacles_geometry():
    obstacles = grid_obstacles(8, 9)
    assert len(obstacles) == 72
    first = obstacles[0]
    assert [(p.x, p.y) for p in first] == [(0, 0), (1, 0), (1, 1), (0, 1)]
    # Adjacent squares are two metres apart.
    second_col = obstacles[1]
    assert second_col[0].x - first[1].x == 2
    second_row = obstacles[9]
    assert second_row[0].y - first[2].y == 2


def test_hundred_orders_and_performance():
    dispatcher = Dispatcher([sample_version()])
    orders = [WorkOrder("Q%d" % i, "v1", Point(0, 0), Point(7, 0),
                        depart=96 + i) for i in range(100)]
    started = time.perf_counter()
    results = dispatcher.dispatch_many(orders)
    elapsed = time.perf_counter() - started
    assert len(results) == 100
    assert elapsed < 0.3
    assert all(result.ok for result in results)
    assert results[0].arrival == 105
    assert results[-1].arrival < 205


def test_json_scenario_round_trip():
    document = {
        "versions": [{
            "version": "v1",
            "obstacles": [[[3, 1], [3, 2], [4, 2], [4, 1]]],
            "doors": [{"door_id": "D1", "p1": [2, 0], "p2": [4, 0],
                       "window": [100, 104]}],
            "corridors": [
                {"corridor_id": "straight",
                 "points": [[0, 0], [2, 0], [4, 0], [5, 0], [7, 0]],
                 "durations": [2, 2, 1, 2], "door_legs": {"1": "D1"}},
                {"corridor_id": "detour",
                 "points": [[0, 0], [2, -1], [5, 0], [7, 0]],
                 "durations": [3, 4, 2]},
            ],
        }],
        "orders": [{"order_id": "W1", "version": "v1",
                    "origin": [0, 0], "destination": [7, 0], "depart": 101,
                    "waypoints": [[[5, 0], 109], [[7, 0], 111]]}],
    }
    _, results = run_document(document)
    payload = json.loads(json.dumps(results[0]))
    assert payload["status"] == "dispatched"
    assert payload["arrival"] == 110
    assert payload["door_uses"] == []
    dispatcher, orders = load_scenario(document)
    assert orders[0].waypoints[0][1] == 109


def test_grid_version_builds_without_visibility_build():
    version_obj = build_grid_version("g1", 8, 9)
    assert len(version_obj.obstacles) == 72
    assert version_obj._static_graph is None
