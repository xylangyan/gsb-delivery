"""Purchasable-itinerary planning across more than one GTFS feed.

Partridge reads timetables.  This module adds the missing question: given
the tickets a rider is allowed to buy and a spending limit, which journeys
are *actually purchasable*, and which of those arrives earliest?

Everything is built on ``partridge.load_feed`` so the output slice can be
read back with the same reader and audited against the original feeds.
"""
from .plan import (
    CrossEdge,
    FeedSource,
    Journey,
    Ledger,
    Leg,
    PlanResult,
    Segment,
    TicketRule,
    applicable_fares,
    build_segments,
    clock,
    hms,
    plan_journeys,
)
from .slice import write_slice

__all__ = [
    "CrossEdge",
    "FeedSource",
    "Journey",
    "Ledger",
    "Leg",
    "PlanResult",
    "Segment",
    "TicketRule",
    "applicable_fares",
    "build_segments",
    "clock",
    "hms",
    "plan_journeys",
    "write_slice",
]
