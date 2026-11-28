"""Write a reduced, re-readable GTFS package plus an audit trail.

The reduced package keeps the original identifiers for every row that
supports the answer: origin/destination stations, the chosen trips and
their stop times, the service ids active on the retained operating days,
and the fare rows that made each leg purchasable.  Unrelated rows are
dropped, but nothing identity-bearing is rewritten, so
``partridge.load_feed`` reads the slice back and the same reader can audit
it against the source.

The audit trail is ``audit.json`` beside the GTFS files.  It records the
rejected timetable-consecutive candidates and the predecessor trip that
blocked them, so a reader can see why "the trains connect but you cannot
buy the trip" instead of only the final route name.
"""
import datetime
import json
import os
from typing import Dict, Sequence

import pandas as pd

from .plan import Journey, PlanResult, TicketRule, clock, hms


def _filter(df, column, values):
    if df is None or column not in df.columns:
        return None
    return df[df[column].astype(str).isin(set(map(str, values)))]


def _date(text):
    return datetime.datetime.strptime(text, "%Y%m%d").date()


# Columns partridge converts on read.  A slice must write them back in the
# GTFS textual form or ``load_feed`` cannot parse its own output.
_TIME_COLUMNS = {"arrival_time", "departure_time", "start_time", "end_time"}
_DATE_COLUMNS = {"start_date", "end_date", "date", "feed_start_date", "feed_end_date"}


def _serialize(df):
    """Render converted columns back to canonical GTFS strings."""
    out = df.copy()
    for col in out.columns:
        if col in _TIME_COLUMNS:
            out[col] = out[col].map(lambda v: "" if pd.isna(v) else hms(v))
        elif col in _DATE_COLUMNS:
            out[col] = out[col].map(_date_text)
    return out


def _date_text(value):
    if pd.isna(value):
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y%m%d")
    return str(value)


def write_slice(
    result: PlanResult,
    sources: Sequence[object],
    catalog: Sequence[TicketRule],
    outdir: str,
    extra_days: Sequence[str] = (),
) -> Dict[str, str]:
    """Write one reduced feed directory per source plus ``audit.json``.

    ``extra_days`` retains service active on additional operating dates,
    such as the Sunday a candidate would have run before a temporary
    cancellation removed it.  This keeps the slice diagnosable for the
    alternative the user asks about.
    """
    os.makedirs(outdir, exist_ok=True)
    days = set(extra_days)
    keep = {
        s.feed_id: {"trips": set(), "service": set(), "stops": set(), "fares": set()}
        for s in sources
    }

    journeys = list(result.candidates)
    if result.journey is not None and all(
        j.signature != result.journey.signature for j in journeys
    ):
        journeys.append(result.journey)

    for j in journeys:
        for leg in j.legs:
            days.add(leg.service_date)
            keep[leg.feed_id]["trips"].add(leg.trip_id)
            keep[leg.feed_id]["service"].add(leg.service_id)
            keep[leg.feed_id]["stops"].update({leg.board_stop, leg.alight_stop})
            if leg.fare_id:
                keep[leg.feed_id]["fares"].add(leg.fare_id)

    # The interchange must survive on both sides even if one candidate
    # only ever touches a single side of it.
    for src in sources:
        for name in (result.origin_name, result.destination_name):
            keep[src.feed_id]["stops"].update(src.by_name.get(name, []))

    # Retain every service that is active on any retained operating day,
    # so the slice's own calendar resolves to the same trips.
    wanted_dates = {_date(d) for d in days}
    for src in sources:
        for sid, dates in src.active.items():
            if set(dates) & wanted_dates:
                keep[src.feed_id]["service"].add(sid)

    audit = {
        "question": {
            "origin": result.origin_name,
            "destination": result.destination_name,
            "origin_date": result.origin_date.strftime("%Y%m%d"),
            "operating_days": sorted(days),
            "capacity": round(float(result.journey_cost_cap), 2),
            "min_transfer_seconds": int(result.min_transfer),
            "earliest_board": hms(result.earliest_board),
        },
        "active_service": result.active,
        "answer": _journey_record(result.journey) if result.journey else None,
        "candidates": [_journey_record(j) for j in journeys],
        "rejected": result.rejected,
        "feeds": {},
    }

    written: Dict[str, str] = {}
    for src in sources:
        fid = src.feed_id
        feed = src.feed
        trip_ids = keep[fid]["trips"]
        route_ids = feed.trips[feed.trips.trip_id.isin(trip_ids)].route_id
        sliced = {
            "agency.txt": feed.agency.copy(),
            "stops.txt": _filter(feed.stops, "stop_id", keep[fid]["stops"]),
            "routes.txt": _filter(feed.routes, "route_id", route_ids),
            "trips.txt": _filter(feed.trips, "trip_id", trip_ids),
            "stop_times.txt": _filter(feed.stop_times, "trip_id", trip_ids),
            "calendar.txt": _filter(feed.calendar, "service_id", keep[fid]["service"]),
            "calendar_dates.txt": _filter(feed.calendar_dates, "service_id", keep[fid]["service"]),
            "fare_attributes.txt": _filter(feed.fare_attributes, "fare_id", keep[fid]["fares"]),
            "fare_rules.txt": _filter(feed.fare_rules, "fare_id", keep[fid]["fares"]),
        }
        feed_dir = os.path.join(outdir, fid)
        os.makedirs(feed_dir, exist_ok=True)
        for name, df in sliced.items():
            if df is None:
                continue
            _serialize(df).to_csv(os.path.join(feed_dir, name), index=False)
        written[fid] = feed_dir
        audit["feeds"][fid] = {
            "source": src.path,
            "trips": sorted(trip_ids),
            "service_ids": sorted(keep[fid]["service"]),
            "stops": sorted(keep[fid]["stops"]),
            "fare_ids": sorted(keep[fid]["fares"]),
        }

    with open(os.path.join(outdir, "audit.json"), "w", encoding="utf-8") as f:
        json.dump(audit, f, ensure_ascii=False, indent=2)
    return written


def _journey_record(journey: Journey) -> dict:
    return {
        "arrive": hms(journey.arrive),
        "arrive_clock": clock(journey.arrive),
        "cost": round(float(journey.cost), 2),
        "verdict": journey.verdict,
        "note": journey.note,
        "legs": [
            {
                "feed_id": leg.feed_id,
                "trip_id": leg.trip_id,
                "route_id": leg.route_id,
                "service_id": leg.service_id,
                "service_date": leg.service_date,
                "board_stop": leg.board_stop,
                "board_name": leg.board_name,
                "board_time": hms(leg.board_local),
                "board_wall": hms(leg.board_time),
                "alight_stop": leg.alight_stop,
                "alight_name": leg.alight_name,
                "alight_time": hms(leg.alight_local),
                "alight_wall": hms(leg.alight_time),
                "fare_id": leg.fare_id,
                "ticket_origin": leg.ticket_origin,
            }
            for leg in journey.legs
        ],
        "tickets": list(journey.tickets),
    }
