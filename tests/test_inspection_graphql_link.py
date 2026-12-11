"""Integration tests for the GraphQL subscription adapter.

The two patrol channels are real graphql-core GraphQL subscription
operations, one per region, running over the installed ``graphql`` package.
"""

from __future__ import annotations

import pytest

from inspection_patrol import ScriptedInspectionGateway
from inspection_patrol.graphql_link import open_graphql_subscription

pytestmark = pytest.mark.anyio


async def _collect(stream, count: int) -> list[dict]:
    collected: list[dict] = []
    async for result in stream:
        assert result.errors is None, result.errors
        assert result.data is not None
        event = result.data["inspectionStream"]
        collected.append(event)
        if len(collected) == count:
            break
    return collected


async def test_graphql_subscriptions_deliver_north_and_south_independently() -> None:
    gateway = ScriptedInspectionGateway(headers={}, details={})
    gateway.open_channel("north", ["N0", "N1"])
    gateway.open_channel("south", ["S1", "S2"])

    north_stream = await open_graphql_subscription(gateway, "north")
    south_stream = await open_graphql_subscription(gateway, "south")

    north_events = await _collect(north_stream, 2)
    south_events = await _collect(south_stream, 2)

    assert [event["eventId"] for event in north_events] == ["N0", "N1"]
    assert all(
        event["subscriptionId"] == "north" and event["zone"] == "北区"
        for event in north_events
    )
    assert all(event["replay"] is False for event in north_events)

    assert [event["eventId"] for event in south_events] == ["S1", "S2"]
    assert all(
        event["subscriptionId"] == "south" and event["zone"] == "南区"
        for event in south_events
    )

    for stream in (north_stream, south_stream):
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()


async def test_graphql_replay_flag_is_preserved_after_reopen() -> None:
    gateway = ScriptedInspectionGateway(headers={}, details={})
    gateway.open_channel("north", ["N0"], replay=False)
    gateway.reopen("north", ["N0", "N1"])

    stream = await open_graphql_subscription(gateway, "north")
    events = await _collect(stream, 2)

    assert [event["eventId"] for event in events] == ["N0", "N1"]
    assert all(event["replay"] is True for event in events)

    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        await aclose()
