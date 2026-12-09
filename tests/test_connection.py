import datetime as dt

import pytest

import partridge as ptg
from partridge.connection import SupplementalTicket

from .helpers import fixture


NIGHTLINE = "connection-nightline"
O, D, E = "STOP_O", "STOP_D", "STOP_E"
DAY1 = dt.date(2025, 6, 2)
DAY2 = dt.date(2025, 6, 3)


def ticket(ticket_id, stop_id, kind, date, cost=1.0):
    return SupplementalTicket(
        ticket_id=ticket_id,
        stop_id=stop_id,
        observation_type=kind,
        effective_date=date,
        review_cost=cost,
    )


@pytest.fixture(autouse=True)
def reset_cache():
    ptg.invalidate_connection_cache()
    yield
    ptg.invalidate_connection_cache()


def test_frequency_trip_expands_into_individual_vehicles():
    result = ptg.read_connection_range(fixture(NIGHTLINE), O, D, DAY1)

    frequency_connections = [c for c in result.evidence if c.trip_id == "T1"]
    assert len(frequency_connections) == 3
    offsets = [c.frequencies.offset for c in frequency_connections]
    assert offsets == [0.0, 1800.0, 3600.0]
    # 23:00 base departure plus each headway offset.
    assert [c.origin_departure for c in frequency_connections] == [
        23 * 3600,
        23 * 3600 + 1800,
        23 * 3600 + 3600,
    ]
    assert {c.mode for c in frequency_connections} == {"frequency"}
    assert result.minimum == result.maximum == 4


def test_exact_frequency_trip_is_labeled_exact():
    feed = ptg.load_raw_feed(fixture(NIGHTLINE))
    frequencies = feed.frequencies.copy()
    frequencies["exact_times"] = "1"
    feed.set("frequencies.txt", frequencies)

    connections = ptg.read_connections(feed, O, D, DAY1)
    exact = [c for c in connections if c.trip_id == "T1"]
    assert exact and all(c.mode == "exact" for c in exact)
    assert all(c.frequencies.exact_times == 1 for c in exact)


def test_scheduled_trip_has_no_frequency_occurrence():
    feed = ptg.load_raw_feed(fixture(NIGHTLINE))
    connections = ptg.read_connections(feed, O, D, DAY1)
    scheduled = [c for c in connections if c.trip_id == "T3"]
    assert len(scheduled) == 1
    assert scheduled[0].mode == "scheduled"
    assert scheduled[0].frequencies is None


def test_post_midnight_trip_keeps_original_service_day_and_time():
    day1 = ptg.read_connection_range(fixture(NIGHTLINE), O, D, DAY1)
    day2 = ptg.read_connection_range(fixture(NIGHTLINE), O, D, DAY2)

    # The 23:00 frequency trip reaches the downstream stop after midnight
    # (25:30 = 91800 seconds) but still belongs to the 2025-06-02 service day.
    late = [c for c in day1.evidence if c.trip_id == "T1"]
    assert late[0].destination_arrival == 91800.0
    assert all(c.date == DAY1 for c in late)

    # The next service day only contains the S2 trip, not a carry-over T1.
    assert day2.maximum == 1
    assert {c.trip_id for c in day2.evidence} == {"T4"}


def test_joint_maximum_is_below_the_sum_of_per_stop_paperwork():
    feed = ptg.load_raw_feed(fixture(NIGHTLINE))
    service_ids = ptg.read_service_ids_by_date(fixture(NIGHTLINE))[DAY1]
    trip_ids = set(feed.trips[feed.trips.service_id.isin(service_ids)].trip_id)
    stop_times = feed.stop_times[feed.stop_times.trip_id.isin(trip_ids)]

    vehicles_at_o = int((stop_times.stop_id == O).sum())
    vehicles_at_d = int((stop_times.stop_id == D).sum())
    paperwork_total = vehicles_at_o + vehicles_at_d

    joint = ptg.read_connection_range(fixture(NIGHTLINE), O, D, DAY1)
    assert joint.maximum == 4
    assert paperwork_total == 6
    assert joint.maximum < paperwork_total


def test_endpoint_observations_are_replayable():
    result = ptg.read_connection_range(fixture(NIGHTLINE), O, D, DAY1)
    observations = result.endpoint_observations

    t1_origin = next(o for o in observations if o.trip_id == "T1" and o.stop_id == O)
    t1_destination = next(o for o in observations if o.trip_id == "T1" and o.stop_id == D)

    assert t1_origin.departure == 23 * 3600
    assert t1_destination.arrival == 25 * 3600 + 1800
    assert t1_origin.stop_sequence < t1_destination.stop_sequence
    assert t1_origin.service_id == "S1"
    assert t1_origin.route_id == "R1"


def test_reversed_pair_has_no_joint_opportunity():
    result = ptg.read_connection_range(fixture(NIGHTLINE), D, O, DAY1)
    assert result.minimum == result.maximum == 0
    assert result.evidence == ()


def test_date_without_service_returns_empty_range():
    result = ptg.read_connection_range(
        fixture(NIGHTLINE), O, D, dt.date(2025, 6, 9)
    )
    assert result.minimum == result.maximum == 0


def test_present_ticket_widens_only_the_maximum():
    tickets = [ticket("TK", E, "present", DAY1, cost=5.0)]
    result = ptg.read_connection_range(
        fixture(NIGHTLINE), E, O, DAY1, tickets=tickets
    )
    # No real E->O joint trip, but the unverified claim raises the maximum.
    assert result.base_min == result.base_max == 0
    assert result.minimum == 0
    assert result.maximum == 1


def test_absent_ticket_on_empty_pair_forces_zero():
    tickets = [ticket("TK", O, "absent", DAY1, cost=2.0)]
    result = ptg.read_connection_range(
        fixture(NIGHTLINE), E, O, DAY1, tickets=tickets
    )
    assert result.minimum == result.maximum == 0


def test_absent_ticket_against_a_real_trip_must_be_retracted():
    tickets = [ticket("TK", O, "absent", DAY1, cost=2.0)]
    reconciliation = ptg.reconcile_tickets(
        ptg.read_connection_range(fixture(NIGHTLINE), O, D, DAY1), tickets
    )

    assert [t.ticket_id for t in reconciliation.retracted] == ["TK"]
    assert reconciliation.feasible is False
    assert reconciliation.conflicts[0].kind == "unsatisfiable_absent_evidence"
    assert reconciliation.connection_range.maximum == 4


def test_least_cost_evidence_group_is_retracted():
    first_absent = ticket("ABS1", E, "absent", DAY1, cost=2.0)
    present = ticket("PRE", O, "present", DAY1, cost=5.0)

    initial = ptg.reconcile_tickets(
        ptg.read_connection_range(fixture(NIGHTLINE), E, O, DAY1),
        [first_absent, present],
    )
    # The absent group is cheaper to retract (2 vs 5), so the present claim
    # stays and the unverified vehicle widens only the maximum.
    assert [t.ticket_id for t in initial.retracted] == ["ABS1"]
    assert initial.connection_range.maximum == 1
    assert initial.total_review_cost == 2.0

    # A later absent ticket makes that group pricier than the present group,
    # flipping which evidence is cheapest and changing the feasible range.
    later_absent = ticket("ABS2", E, "absent", DAY1, cost=4.0)
    flipped = ptg.reconcile_tickets(
        ptg.read_connection_range(fixture(NIGHTLINE), E, O, DAY1),
        [first_absent, present, later_absent],
    )
    assert [t.ticket_id for t in flipped.retracted] == ["PRE"]
    assert flipped.connection_range.maximum == 0
    assert flipped.total_review_cost == 5.0


def test_tickets_for_other_stops_or_days_are_ignored():
    tickets = ptg.read_tickets(fixture(NIGHTLINE) + "/tickets.csv")
    assert len(tickets) == 10

    result = ptg.read_connection_range(
        fixture(NIGHTLINE), O, D, DAY1, tickets=tickets
    )
    # Only O/D tickets on DAY1 are in scope; the STOP_E tickets and the DAY2
    # tickets are excluded.
    scoped = [t for t in tickets if t.effective_date == DAY1 and t.stop_id in (O, D)]
    assert result.ticket_count == len(scoped) == 4


def test_invalid_observation_type_is_rejected():
    with pytest.raises(ValueError, match="observation_type"):
        SupplementalTicket("X", O, "maybe", DAY1)


def test_reconciliation_history_is_retained():
    tickets = [ticket("TK", O, "absent", DAY1)]
    ptg.read_connection_range(fixture(NIGHTLINE), O, D, DAY1, tickets=tickets)
    ptg.read_connection_range(fixture(NIGHTLINE), E, O, DAY1, tickets=tickets)

    history = ptg.reconciliation_history()
    assert len(history) == 2
    assert {h.connection_range.origin for h in history} == {O, E}


def test_cache_serves_repeat_queries_without_disk_reads():
    path = fixture(NIGHTLINE)
    ptg.read_connection_range(path, O, D, DAY1)
    first = ptg.last_connection_read_cost()
    assert first["bytes_read"] > 0

    ptg.read_connection_range(path, O, D, DAY1)
    second = ptg.last_connection_read_cost()
    assert second["bytes_read"] == 0
    assert second["cumulative_bytes"] == first["bytes_read"]


def test_cumulative_reads_stay_under_twenty_percent_of_naive_review():
    path = fixture(NIGHTLINE)
    tickets = ptg.read_tickets(path + "/tickets.csv")

    queries = [
        (O, D, DAY1),
        (O, E, DAY1),
        (E, D, DAY1),
        (D, O, DAY1),
        (O, D, DAY2),
        (E, O, DAY1),
    ]
    for origin, destination, date in queries:
        ptg.read_connection_range(path, origin, destination, date, tickets=tickets)

    cumulative = ptg.last_connection_read_cost()["cumulative_bytes"]
    naive = ptg.estimate_naive_review_cost(path, len(tickets))
    assert cumulative < 0.20 * naive


def test_invalidation_resets_caches_and_history():
    path = fixture(NIGHTLINE)
    ptg.read_connection_range(path, O, D, DAY1, tickets=[ticket("TK", O, "absent", DAY1)])
    assert ptg.cached_connection_ranges()
    assert ptg.reconciliation_history()

    ptg.invalidate_connection_cache()
    assert not ptg.cached_connection_ranges()
    assert not ptg.reconciliation_history()
    assert ptg.last_connection_read_cost()["cumulative_bytes"] == 0


def test_real_feed_connection_range():
    path = fixture("amazon-2017-08-06")
    feed = ptg.load_raw_feed(path)
    first_trip = feed.stop_times.trip_id.iloc[0]
    rows = feed.stop_times[feed.stop_times.trip_id == first_trip].sort_values(
        "stop_sequence"
    )
    origin, destination = rows.stop_id.iloc[0], rows.stop_id.iloc[1]

    result = ptg.read_connection_range(
        path, origin, destination, dt.date(2017, 8, 1)
    )
    assert result.maximum >= 1
    departures = [c.origin_departure for c in result.evidence]
    assert departures == sorted(departures)
    assert all(c.trip_id for c in result.evidence)
