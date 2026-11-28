"""Purchasable-itinerary planning across more than one GTFS feed.

Partridge reads timetables.  This module answers the follow-up question:
given the tickets a rider may buy and a spending limit, which journeys are
*actually purchasable*, and which of those arrives earliest?

Times are kept in *absolute* seconds from the origin day's midnight.  A
GTFS ``24:08:00`` stays ``86880``; a feed whose service runs on the next
calendar day is shifted by that day's offset, so ``24:08`` and ``00:20``
compare correctly while the operating day is still recorded on every leg.
"""
import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import pandas as pd

import partridge as ptg

DAY = 86400.0


# --------------------------------------------------------------------------- #
# formatting
# --------------------------------------------------------------------------- #
def hms(value: float) -> str:
    """Render seconds as GTFS ``HH:MM:SS`` (does not fold 24:xx away)."""
    if value is None or pd.isna(value):
        return ""
    value = int(round(float(value)))
    sign = "-" if value < 0 else ""
    value = abs(value)
    return "{}{:02d}:{:02d}:{:02d}".format(
        sign, value // 3600, (value % 3600) // 60, value % 60
    )


def clock(value: float) -> str:
    """Render absolute seconds as a next-day-aware wall clock."""
    if value is None or pd.isna(value):
        return ""
    value = int(round(float(value))) % int(DAY)
    return "{:02d}:{:02d}".format(value // 3600, (value % 3600) // 60)


# --------------------------------------------------------------------------- #
# feed and ticket model
# --------------------------------------------------------------------------- #
@dataclass
class FeedSource:
    """One agency's GTFS package with the lookups the planner needs."""

    feed_id: str
    path: str
    feed: object
    stops: pd.DataFrame
    by_name: Dict[str, List[str]]
    zones: Dict[str, str]
    active: Dict[str, set]

    @classmethod
    def load(cls, feed_id, path, dates):
        feed = ptg.load_feed(path)
        stops = feed.stops.copy()
        by_name = defaultdict(list)
        zones = {}
        for _, row in stops.iterrows():
            by_name[str(row["stop_name"]).strip()].append(str(row["stop_id"]))
            zone = row.get("zone_id")
            zones[str(row["stop_id"])] = "" if pd.isna(zone) else str(zone)
        by_date = ptg.read_service_ids_by_date(path)
        active = {sid: set() for sid in feed.trips.service_id.unique()}
        for d in dates:
            for sid in by_date.get(d, frozenset()):
                if sid in active:
                    active[sid].add(d)
        return cls(feed_id, path, feed, stops, dict(by_name), zones, active)


@dataclass(frozen=True)
class TicketRule:
    """A ticket the rider may buy, scoped to exactly one feed.

    ``kind="single"`` buys one boarding.  ``kind="pass"`` buys one boarding
    and carries ``transfers`` further boardings until ``transfer_duration``
    seconds after the first boarding.

    ``continuation_only`` rules cannot be bought for a lone boarding; they
    only continue a pass that is already active (the express case).
    """

    feed_id: str
    fare_id: str
    price: float
    kind: str = "single"
    transfers: int = 0
    transfer_duration: float = 0.0
    continuation_only: bool = False


@dataclass(frozen=True)
class CrossEdge:
    """Declared free-transfer edge from a pass in one feed to another feed.

    This is separate evidence, never inferred from two feeds reusing the
    same ``fare_id`` string.
    """

    from_feed: str
    from_fare: str
    to_feed: str
    to_fare: str
    window: float


@dataclass(frozen=True)
class Leg:
    feed_id: str
    trip_id: str
    route_id: str
    service_id: str
    board_stop: str
    board_name: str
    alight_stop: str
    alight_name: str
    board_time: float  # absolute, from origin-day midnight
    alight_time: float  # absolute
    board_local: float = 0.0  # the feed's own GTFS time (e.g. 24:08)
    alight_local: float = 0.0
    fare_id: str = ""
    ticket_origin: str = ""  # "bought" | "pass"
    service_date: str = ""

    @property
    def key(self) -> Tuple[str, str, str]:
        return (self.feed_id, self.trip_id, self.board_stop)


@dataclass
class Pass:
    """A pass currently in hand: when its window ends and rides it still covers."""

    start: float
    expires: float
    rides_left: int


@dataclass
class Ledger:
    """Money spent plus the passes currently in hand."""

    budget: float = float("inf")
    day_cap: float = float("inf")
    spent: float = 0.0
    passes: Dict[Tuple[str, str], Pass] = field(default_factory=dict)

    def clone(self):
        return Ledger(
            budget=self.budget,
            day_cap=self.day_cap,
            spent=self.spent,
            passes={k: Pass(p.start, p.expires, p.rides_left) for k, p in self.passes.items()},
        )

    def affordable(self, price: float) -> bool:
        total = self.spent + price
        return total <= self.budget + 1e-9 and total <= self.day_cap + 1e-9


@dataclass(frozen=True)
class Journey:
    legs: Tuple[Leg, ...]
    arrive: float
    cost: float
    tickets: Tuple[dict, ...]
    verdict: str = "purchasable"
    note: str = ""

    @property
    def signature(self) -> Tuple:
        return tuple((leg.feed_id, leg.trip_id) for leg in self.legs)


@dataclass
class PlanResult:
    journey: Optional[Journey]
    candidates: List[Journey]
    rejected: List[dict]
    origin_name: str
    destination_name: str
    origin_date: datetime.date
    active: Dict[str, Dict[str, List[str]]]
    journey_cost_cap: float = float("inf")
    min_transfer: float = 0.0
    earliest_board: float = 0.0


# --------------------------------------------------------------------------- #
# fare applicability (feed-local evidence only)
# --------------------------------------------------------------------------- #
def applicable_fares(src, route_id, board_stop, alight_stop):
    """Fare ids whose own feed rules cover this ride.

    Rules are matched on the feed's own ``fare_rules.txt`` and its own
    zones.  No rule means *missing evidence*, not a free ride.
    """
    rules = src.feed.fare_rules
    if rules is None or rules.empty:
        return []
    bz = src.zones.get(board_stop, "")
    az = src.zones.get(alight_stop, "")
    hits = set()
    for _, rule in rules.iterrows():
        r = "" if pd.isna(rule.get("route_id")) else str(rule["route_id"])
        o = "" if pd.isna(rule.get("origin_id")) else str(rule["origin_id"])
        d = "" if pd.isna(rule.get("destination_id")) else str(rule["destination_id"])
        if r and r != route_id:
            continue
        if o and o != bz:
            continue
        if d and d != az:
            continue
        hits.add(str(rule["fare_id"]))
    return sorted(hits)


# --------------------------------------------------------------------------- #
# segment inventory
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Segment:
    feed_id: str
    trip_id: str
    route_id: str
    service_id: str
    board_stop: str
    board_name: str
    alight_stop: str
    alight_name: str
    board_time: float  # absolute
    alight_time: float  # absolute
    board_local: float  # the feed's own GTFS time
    alight_local: float
    service_date: str


def build_segments(src, origin):
    """Every board->alight pair on every active trip, in absolute time."""
    stop_times = src.feed.stop_times
    stops = src.feed.stops.set_index("stop_id")
    out = []
    for _, trip in src.feed.trips.iterrows():
        dates = src.active.get(str(trip["service_id"]), set())
        if not dates:
            continue
        rows = list(
            stop_times[stop_times.trip_id == trip["trip_id"]]
            .sort_values("stop_sequence")
            .itertuples(index=False)
        )
        for d in sorted(dates):
            offset = (d - origin).days
            for i in range(len(rows) - 1):
                a = rows[i]
                if pd.isna(a.departure_time):
                    continue
                for j in range(i + 1, len(rows)):
                    b = rows[j]
                    if pd.isna(b.arrival_time):
                        continue
                    board = offset * DAY + float(a.departure_time)
                    alight = offset * DAY + float(b.arrival_time)
                    if alight < board:
                        continue
                    out.append(
                        Segment(
                            feed_id=src.feed_id,
                            trip_id=str(trip["trip_id"]),
                            route_id=str(trip["route_id"]),
                            service_id=str(trip["service_id"]),
                            board_stop=str(a.stop_id),
                            board_name=str(stops.loc[a.stop_id, "stop_name"]).strip(),
                            alight_stop=str(b.stop_id),
                            alight_name=str(stops.loc[b.stop_id, "stop_name"]).strip(),
                            board_time=board,
                            alight_time=alight,
                            board_local=float(a.departure_time),
                            alight_local=float(b.arrival_time),
                            service_date=d.strftime("%Y%m%d"),
                        )
                    )
    return out


# --------------------------------------------------------------------------- #
# ticket resolution for one boarding
# --------------------------------------------------------------------------- #
def _active_pass(ledger, src, fare_ids, board_time, edges):
    """Return ``(owner_feed, fare_id)`` of a pass usable on this boarding."""
    for fare_id in fare_ids:
        p = ledger.passes.get((src.feed_id, fare_id))
        if p is not None and p.rides_left >= 1 and board_time <= p.expires + 1e-9:
            return (src.feed_id, fare_id)
    for edge in edges:
        if edge.to_feed != src.feed_id or edge.to_fare not in fare_ids:
            continue
        p = ledger.passes.get((edge.from_feed, edge.from_fare))
        if p is None or p.rides_left < 1:
            continue
        # A declared cross-feed edge is its own evidence: it can reach
        # further than the fare's own transfer_duration, but never beyond
        # the edge's own window from the pass's first boarding.
        if board_time <= p.start + edge.window + 1e-9:
            return (edge.from_feed, edge.from_fare)
    return None


def _consume_pass(ledger, owner_feed, fare_id):
    new = ledger.clone()
    p = new.passes[(owner_feed, fare_id)]
    p.rides_left -= 1
    if p.rides_left <= 0:
        del new.passes[(owner_feed, fare_id)]
    return new


def _buy(ledger, rule, board_time):
    if rule.continuation_only or not ledger.affordable(rule.price):
        return None
    new = ledger.clone()
    new.spent += rule.price
    if rule.kind == "pass" and rule.transfers > 0:
        new.passes[(rule.feed_id, rule.fare_id)] = Pass(
            start=board_time,
            expires=board_time + rule.transfer_duration,
            rides_left=rule.transfers,
        )
    return new


def _boarding_options(ledger, src, seg, catalog, edges):
    """Yield ``(ledger, fare_id, origin, reason)`` for one boarding."""
    fare_ids = applicable_fares(src, seg.route_id, seg.board_stop, seg.alight_stop)
    if not fare_ids:
        yield None, None, None, "missing-fare-evidence"
        return
    known = [f for f in fare_ids if (src.feed_id, f) in catalog]
    if not known:
        yield None, None, None, "missing-fare-evidence"
        return
    hit = _active_pass(ledger, src, known, seg.board_time, edges)
    if hit is not None:
        yield _consume_pass(ledger, hit[0], hit[1]), hit[1], "pass", "ok"
    for fare in known:
        rule = catalog[(src.feed_id, fare)]
        if rule.continuation_only:
            yield None, fare, None, "pass-required"
            continue
        new = _buy(ledger, rule, seg.board_time)
        if new is None:
            yield None, fare, None, "over-budget"
        else:
            yield new, fare, "bought", "ok"


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #
def plan_journeys(
    sources,
    origin_name,
    destination_name,
    origin_date,
    earliest_board=0.0,
    catalog=(),
    edges=(),
    budget=float("inf"),
    min_transfer=0.0,
    max_legs=3,
):
    """Enumerate purchasable journeys and return the earliest arrival."""
    by_feed = {s.feed_id: s for s in sources}
    catalog_by_key = {(r.feed_id, r.fare_id): r for r in catalog}
    segments = []
    for src in sources:
        segments.extend(build_segments(src, origin_date))

    starts = sorted(
        (s for s in segments if s.board_name == origin_name and s.board_time >= earliest_board),
        key=lambda s: (s.board_time, s.feed_id, s.trip_id, s.alight_name),
    )

    completed: Dict[Tuple, Journey] = {}
    rejected: Dict[Tuple, dict] = {}

    def note_rejection(seg, reason, fare_id="", via=()):
        via = tuple(sorted(set(via)))
        key = (seg.feed_id, seg.trip_id, seg.service_date, seg.board_name, seg.alight_name,
               reason, via)
        rejected[key] = {
            "feed_id": seg.feed_id,
            "trip_id": seg.trip_id,
            "route_id": seg.route_id,
            "service_date": seg.service_date,
            "board": seg.board_name,
            "alight": seg.alight_name,
            "board_time": hms(seg.board_time),
            "fare_id": fare_id,
            "reason": reason,
            # Which timetable-consecutive predecessors could not buy into
            # this boarding.  This is what makes a "it connects but cannot
            # be ticketed" candidate auditable after the fact.
            "predecessors": sorted(set(via)),
        }

    def walk(seg, ledger, legs, tickets):
        options = list(
            _boarding_options(ledger, by_feed[seg.feed_id], seg, catalog_by_key, edges)
        )
        successes = [o for o in options if o[2] is not None]
        if not successes:
            # Nothing about this boarding is buyable from this state; the
            # rejection is real and worth recording.  The predecessor label
            # includes the ticket used, because the same trip can be bought
            # as a pass (which then works) or as a single (which does not).
            seen = set()
            via = tuple(
                f"{leg.feed_id}:{leg.trip_id}[{leg.fare_id}/{leg.ticket_origin}]" for leg in legs
            )
            for _new, fare_id, _origin, reason in options:
                if reason in seen:
                    continue
                seen.add(reason)
                note_rejection(seg, reason, fare_id or "", via)
        for new_ledger, fare_id, origin, reason in successes:
            leg = Leg(
                feed_id=seg.feed_id,
                trip_id=seg.trip_id,
                route_id=seg.route_id,
                service_id=seg.service_id,
                board_stop=seg.board_stop,
                board_name=seg.board_name,
                alight_stop=seg.alight_stop,
                alight_name=seg.alight_name,
                board_time=seg.board_time,
                alight_time=seg.alight_time,
                board_local=seg.board_local,
                alight_local=seg.alight_local,
                fare_id=fare_id,
                ticket_origin=origin,
                service_date=seg.service_date,
            )
            rule = catalog_by_key.get((seg.feed_id, fare_id))
            price = 0.0 if origin == "pass" or rule is None else rule.price
            new_legs = legs + (leg,)
            new_tickets = tickets + (
                {
                    "feed_id": seg.feed_id,
                    "trip_id": seg.trip_id,
                    "fare_id": fare_id,
                    "origin": origin,
                    "price": round(price, 2),
                    "service_date": seg.service_date,
                },
            )
            if seg.alight_name == destination_name:
                j = Journey(
                    legs=new_legs,
                    arrive=seg.alight_time,
                    cost=new_ledger.spent,
                    tickets=new_tickets,
                )
                prev = completed.get(j.signature)
                if prev is None or j.cost < prev.cost:
                    completed[j.signature] = j
                continue
            if len(new_legs) >= max_legs:
                continue
            onward = [
                s
                for s in segments
                if s.board_name == seg.alight_name
                and s.board_time >= seg.alight_time + min_transfer
                and (s.feed_id, s.trip_id, s.board_stop)
                != (seg.feed_id, seg.trip_id, seg.board_stop)
            ]
            onward.sort(key=lambda s: (s.board_time, s.feed_id, s.trip_id, s.alight_name))
            for nxt in onward:
                walk(nxt, new_ledger, new_legs, new_tickets)

    for start in starts:
        walk(start, Ledger(budget=budget, day_cap=budget), (), ())

    candidates = sorted(completed.values(), key=lambda j: (j.arrive, j.cost, j.signature))
    ordered = sorted(
        rejected.values(), key=lambda r: (r["board_time"], r["trip_id"], r["reason"])
    )
    return PlanResult(
        journey=candidates[0] if candidates else None,
        candidates=candidates,
        rejected=ordered,
        origin_name=origin_name,
        destination_name=destination_name,
        origin_date=origin_date,
        active={
            s.feed_id: {
                sid: sorted(d.strftime("%Y%m%d") for d in dates) for sid, dates in s.active.items()
            }
            for s in sources
        },
        journey_cost_cap=budget,
        min_transfer=min_transfer,
        earliest_board=earliest_board,
    )
