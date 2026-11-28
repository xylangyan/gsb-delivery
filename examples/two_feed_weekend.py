"""End-to-end example: a weekend cross-feed journey with ticket evidence.

Run from the repository root::

    python -m examples.two_feed_weekend --out /tmp/slice

The inputs mirror the two-agency situation in the task:

* Feed ``A`` (MetroRail) runs Saturday service.  Its last run reaches
  *West Station* at ``24:08:00``; the feed's own operating day keeps that
  as 24:08, so a reader must not silently turn it into the next day.
* Feed ``B`` (CityBus) runs Sunday service.  Its ``00:20`` express is
  already on the next calendar day.
* The express (``B_X1``) only continues a pass that is already in hand.
  The local (``B/T900``) can be bought afresh, but 3.50 on top of 5.00
  exceeds the 5.00 daily cap after the pass is bought.
* A declared free-transfer edge from ``A``'s pass to ``B``'s express is
  what makes the faster arrival legal.  It is evidence in its own right;
  it is never inferred from both feeds happening to use ``F_PASS2``.
* ``B_X2`` is an express with no ``fare_rules`` row: it is reported as
  *missing evidence*, not as free, and it does not stop the confirmed
  purchasable answer from being returned.
* ``T900`` is a trip_id that exists in both feeds under different
  services.  Rules are keyed by ``(feed_id, fare_id)`` so A's validity
  never leaks onto B's identical number.
"""
import argparse
import datetime
import json
import os

from partridge.itinerary import (
    CrossEdge,
    FeedSource,
    TicketRule,
    plan_journeys,
    write_slice,
)

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "..", "tests", "fixtures", "two-feed-weekend")


def build(date="2026-11-28"):
    origin_date = datetime.datetime.strptime(date, "%Y-%m-%d").date()
    days = [origin_date, origin_date + datetime.timedelta(days=1)]
    feed_a = FeedSource.load("A", os.path.join(FIXTURES, "A"), days)
    feed_b = FeedSource.load("B", os.path.join(FIXTURES, "B"), days)

    catalog = [
        # A's pass: one continuation inside 1500 s, feed local.
        TicketRule("A", "F_PASS2", 5.00, "pass", transfers=1, transfer_duration=1500),
        # A's plain single, for riders who do not need a pass.
        TicketRule("A", "F_SINGLE", 3.50),
        # B's express fare: cannot be bought alone, only continues a pass.
        TicketRule(
            "B",
            "F_PASS2",
            5.00,
            "pass",
            transfers=1,
            transfer_duration=1500,
            continuation_only=True,
        ),
        # B's local fare: buyable a la carte.
        TicketRule("B", "F_SINGLE", 3.50),
    ]
    # The declared free-transfer edge.  1800 s from A's pass boarding
    # reaches West Station for the 23:55 departure but not the 23:48 one.
    edges = [CrossEdge("A", "F_PASS2", "B", "F_PASS2", window=1800)]

    result = plan_journeys(
        [feed_a, feed_b],
        origin_name="Riverside",
        destination_name="Harbor",
        origin_date=origin_date,
        earliest_board=0.0,
        catalog=catalog,
        edges=edges,
        budget=5.00,
        min_transfer=180,  # station-to-station walk allowance
    )
    return result, [feed_a, feed_b], catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="market-slice")
    parser.add_argument("--date", default="2026-11-28")
    args = parser.parse_args()

    result, sources, catalog = build(args.date)
    written = write_slice(result, sources, catalog, args.out)

    best = result.journey
    print("Best purchasable arrival:", best and result and _fmt(best.arrive))
    if best is not None:
        for leg in best.legs:
            print(
                "  {feed} {trip} ({date}) {bname} {bt} -> {aname} {at}  "
                "[{fare}, {origin}]".format(
                    feed=leg.feed_id,
                    trip=leg.trip_id,
                    date=leg.service_date,
                    bname=leg.board_name,
                    bt=_fmt(leg.board_time),
                    aname=leg.alight_name,
                    at=_fmt(leg.alight_time),
                    fare=leg.fare_id,
                    origin=leg.ticket_origin,
                )
            )
        print("  total fare: {:.2f}".format(best.cost))
    print("Slice written:", written)
    with open(os.path.join(args.out, "audit.json"), encoding="utf-8") as f:
        audit = json.load(f)
    print("Rejected candidates:")
    for row in audit["rejected"]:
        print("  ", row["trip_id"], row["board"], "->", row["alight"], row["board_time"],
              row["reason"], row["predecessors"])


def _fmt(seconds):
    return "{:02d}:{:02d}".format(int(seconds) // 3600 % 24, int(seconds) % 3600 // 60)


if __name__ == "__main__":
    main()
