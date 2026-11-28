import datetime
import os
import tempfile

import partridge as ptg

from partridge.itinerary import (
    CrossEdge,
    FeedSource,
    TicketRule,
    plan_journeys,
    write_slice,
)

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures", "two-feed-weekend")
SATURDAY = datetime.date(2026, 11, 28)


def _sources():
    days = [SATURDAY, SATURDAY + datetime.timedelta(days=1)]
    return [
        FeedSource.load("A", os.path.join(FIXTURES, "A"), days),
        FeedSource.load("B", os.path.join(FIXTURES, "B"), days),
    ]


def _catalog():
    return [
        TicketRule("A", "F_PASS2", 5.00, "pass", transfers=1, transfer_duration=1500),
        TicketRule("A", "F_SINGLE", 3.50),
        TicketRule(
            "B", "F_PASS2", 5.00, "pass", transfers=1, transfer_duration=1500,
            continuation_only=True,
        ),
        TicketRule("B", "F_SINGLE", 3.50),
    ]


def _edge(window=1800):
    return [CrossEdge("A", "F_PASS2", "B", "F_PASS2", window=window)]


def _plan(budget=5.00, min_transfer=180, edge_window=1800):
    return plan_journeys(
        _sources(),
        "Riverside",
        "Harbor",
        SATURDAY,
        earliest_board=0.0,
        catalog=_catalog(),
        edges=_edge(edge_window),
        budget=budget,
        min_transfer=min_transfer,
    )


def test_cross_midnight_ids_compare_correctly():
    """A's 24:08 and B's next-day 00:20 are on the same absolute axis."""
    sources = _sources()
    a = sources[0]
    active = a.active
    assert active["A_SAT"] == {SATURDAY}
    assert sources[1].active["B_SUN"] == {SATURDAY + datetime.timedelta(days=1)}

    from partridge.itinerary.plan import build_segments

    a_seg = [s for s in build_segments(a, SATURDAY) if s.trip_id == "T901"][0]
    b_seg = [s for s in build_segments(sources[1], SATURDAY) if s.trip_id == "B_X1"][0]
    assert a_seg.alight_time == 86880  # 24:08 stays 24:08
    assert b_seg.board_time == 87600  # next-day 00:20
    assert b_seg.board_time > a_seg.alight_time


def test_earliest_purchasable_uses_edge_and_pass():
    result = _plan()
    best = result.journey
    assert best is not None
    assert [(leg.feed_id, leg.trip_id) for leg in best.legs] == [("A", "T901"), ("B", "B_X1")]
    assert best.cost == 5.00
    assert best.legs[0].ticket_origin == "bought"
    assert best.legs[1].ticket_origin == "pass"
    # 24:45 in GTFS absolute seconds.
    assert best.arrive == 89100


def test_later_first_leg_is_the_one_the_edge_rescues():
    """The 23:55 departure fits the edge window; the 23:48 one does not."""
    result = _plan()
    used = {leg.trip_id for leg in result.journey.legs}
    assert "T901" in used

    # With a window that reaches the earlier departure, both become legal,
    # but the express trip (B_X1) is still the single fastest arrival.
    wide = _plan(edge_window=1920)
    fast = [j for j in wide.candidates if j.arrive == 89100]
    assert {j.legs[0].trip_id for j in fast} == {"T900", "T901"}


def test_timetable_connection_that_cannot_be_ticketed_is_reported():
    result = _plan()
    rejected = {(r["trip_id"], r["reason"]) for r in result.rejected}
    # The local connects later but cannot be bought on top of the pass.
    assert ("T900", "over-budget") in rejected
    # The no-fare-rule express is missing evidence, not free.
    assert ("B_X2", "missing-fare-evidence") in rejected


def test_missing_fare_rule_does_not_suppress_confirmed_answer():
    result = _plan()
    assert result.journey is not None
    assert result.journey.arrive == 89100
    assert any(r["reason"] == "missing-fare-evidence" for r in result.rejected)


def test_same_trip_number_across_feeds_keeps_its_own_rules():
    """T900 exists in both feeds; A's pass validity must not leak into B."""
    catalog = {(r.feed_id, r.fare_id): r for r in _catalog()}
    assert ("A", "F_PASS2") in catalog and ("B", "F_PASS2") in catalog
    assert catalog[("B", "F_PASS2")].continuation_only is True
    assert catalog[("A", "F_PASS2")].continuation_only is False

    # Buying B's local fresh must price at B's single, never A's pass.
    local = _plan(budget=20.0)
    local_legs = [
        leg
        for j in local.candidates
        for leg in j.legs
        if leg.feed_id == "B" and leg.trip_id == "T900"
    ]
    assert local_legs
    assert all(leg.fare_id == "F_SINGLE" for leg in local_legs)


def test_daily_cap_is_respected():
    # 5.00 budget cannot also pay B's 3.50 local after A's 5.00 pass.
    result = _plan(budget=5.00)
    assert result.journey.cost == 5.00
    assert all(j.cost <= 5.00 for j in result.candidates)


def test_slice_round_trips_through_partridge():
    result = _plan()
    outdir = tempfile.mkdtemp()
    written = write_slice(result, _sources(), _catalog(), outdir)

    for fid in ("A", "B"):
        feed = ptg.load_feed(written[fid])
        assert not feed.trips.empty
        assert not feed.stop_times.empty

    a = ptg.load_feed(written["A"])
    b = ptg.load_feed(written["B"])

    # Original identities survive.
    assert set(a.trips.trip_id) == {"T901"}
    assert set(b.trips.trip_id) == {"B_X1"}
    assert set(a.fare_attributes.fare_id) == {"F_PASS2"}
    assert set(a.stops.stop_name) >= {"Riverside", "West Station"}

    # The 24:08 arrival still reads as 24:08, not as next-day zero.
    a_times = a.stop_times.set_index("stop_id").arrival_time
    assert a_times["A_WEST"] == 86880
    # B keeps its own feed-local clock: 00:20 stays 00:20 on B's service
    # day.  The audit's ``*_wall`` fields carry the cross-feed absolute
    # ordering, so the slice itself is not rewritten to another day.
    b_times = b.stop_times.set_index("stop_id").departure_time
    assert b_times["B_WEST"] == 1200


def test_slice_keeps_operating_days_and_audit_records_rejections():
    import json

    result = _plan()
    outdir = tempfile.mkdtemp()
    write_slice(result, _sources(), _catalog(), outdir)
    with open(os.path.join(outdir, "audit.json"), encoding="utf-8") as f:
        audit = json.load(f)

    assert audit["answer"]["arrive"] == "24:45:00"
    assert {leg["service_date"] for leg in audit["answer"]["legs"]} == {
        "20261128",
        "20261129",
    }
    assert any(r["reason"] == "missing-fare-evidence" for r in audit["rejected"])
    # The blocked predecessor is named with its ticket state, not just the
    # final route: A's 23:55 trip bought as a pass would work, but bought
    # as a single it cannot buy into B's express.
    blocked = [
        r for r in audit["rejected"]
        if r["trip_id"] == "B_X1"
        and r["predecessors"] == ["A:T901[F_SINGLE/bought]"]
    ]
    assert blocked and blocked[0]["reason"] == "pass-required"


def test_temporary_weekend_cancellation_drops_the_sunday_candidate():
    """On 2026-12-06 B's Sunday service is cancelled, so no B-side answer."""
    sunday = datetime.date(2026, 12, 6)
    days = [sunday - datetime.timedelta(days=1), sunday]
    sources = [
        FeedSource.load("A", os.path.join(FIXTURES, "A"), days),
        FeedSource.load("B", os.path.join(FIXTURES, "B"), days),
    ]
    assert sources[1].active["B_SUN"] == set()

    result = plan_journeys(
        sources,
        "Riverside",
        "Harbor",
        sunday,
        catalog=_catalog(),
        edges=_edge(),
        budget=5.00,
        min_transfer=180,
    )
    assert result.journey is None
    assert result.candidates == []


def test_cross_feed_pass_is_charged_once():
    result = _plan()
    best = result.journey
    # A's 5.00 pass covers B's express; B's leg is a continuation at 0.00.
    assert sum(t["price"] for t in best.tickets) == 5.00
    assert best.cost == 5.00
    assert best.tickets[0]["origin"] == "bought"
    assert best.tickets[1]["origin"] == "pass"


def test_changed_origin_station_changes_which_candidate_survives():
    """Starting from Riverside North trades the 23:48/23:55 legs for 24:00."""
    tight = plan_journeys(
        _sources(),
        "Riverside North",
        "Harbor",
        SATURDAY,
        catalog=_catalog(),
        edges=_edge(),
        budget=5.00,
        min_transfer=180,
    )
    # T902 alights West Station at 24:18; the 24:20 express is only 120 s
    # later, so the 3-minute walk allowance rejects the connection.
    assert tight.journey is None

    # The same start works once the station walk is short enough, and the
    # retained evidence is still the original T902 -> B_X1 pair.
    loose = plan_journeys(
        _sources(),
        "Riverside North",
        "Harbor",
        SATURDAY,
        catalog=_catalog(),
        edges=_edge(),
        budget=5.00,
        min_transfer=120,
    )
    assert loose.journey is not None
    assert [(leg.feed_id, leg.trip_id) for leg in loose.journey.legs] == [
        ("A", "T902"),
        ("B", "B_X1"),
    ]
    assert loose.journey.arrive == 89100
