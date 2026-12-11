"""Adapter that serves the scripted channels through real graphql-core
GraphQL subscriptions.

The patrol engine itself is transport agnostic; this module proves that the
two logical streams are genuine GraphQL subscription operations over the
installed ``graphql`` package, one operation per region.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from graphql import (
    GraphQLArgument,
    GraphQLBoolean,
    GraphQLField,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    GraphQLString,
    parse,
    subscribe,
)

from .gateway import ScriptedInspectionGateway
from .model import ZONE_LABELS, StreamEnvelope


def _subscribe_stream(info: Any, zone: str) -> AsyncIterator[StreamEnvelope]:
    gateway: ScriptedInspectionGateway = info.context["inspection_gateway"]
    channel = gateway.current_channel(zone)
    if channel is None:
        raise ValueError(f"no GraphQL subscription channel prepared for {zone}")
    return channel


def _resolve_stream_event(
    event: StreamEnvelope, _info: Any, **_args: Any
) -> dict[str, Any]:
    return {
        "subscriptionId": event.subscription_id,
        "zone": ZONE_LABELS.get(event.subscription_id, event.subscription_id),
        "eventId": event.event_id,
        "replay": event.replay,
    }


INSPECTION_STREAM_EVENT_TYPE = GraphQLObjectType(
    "InspectionStreamEvent",
    {
        "subscriptionId": GraphQLField(GraphQLNonNull(GraphQLString)),
        "zone": GraphQLField(GraphQLNonNull(GraphQLString)),
        "eventId": GraphQLField(GraphQLNonNull(GraphQLString)),
        "replay": GraphQLField(GraphQLNonNull(GraphQLBoolean)),
    },
)

INSPECTION_SUBSCRIPTION_TYPE = GraphQLObjectType(
    "InspectionSubscription",
    {
        "inspectionStream": GraphQLField(
            INSPECTION_STREAM_EVENT_TYPE,
            args={
                "zone": GraphQLArgument(GraphQLNonNull(GraphQLString)),
            },
            subscribe=lambda _root, info, zone: _subscribe_stream(info, zone),
            resolve=_resolve_stream_event,
        )
    },
)

INSPECTION_SCHEMA = GraphQLSchema(
    query=GraphQLObjectType(
        "InspectionQuery",
        {"ping": GraphQLField(GraphQLString, resolve=lambda *_args: "pong")},
    ),
    subscription=INSPECTION_SUBSCRIPTION_TYPE,
)


def build_inspection_schema() -> GraphQLSchema:
    """Return the graphql-core schema exposing the two region streams."""
    return INSPECTION_SCHEMA


SUBSCRIPTION_DOCUMENT = parse(
    """
    subscription InspectionStream($zone: String!) {
        inspectionStream(zone: $zone) {
            subscriptionId
            zone
            eventId
            replay
        }
    }
    """
)


async def open_graphql_subscription(
    gateway: ScriptedInspectionGateway, zone: str
) -> AsyncIterator[Any]:
    """Open a real ``graphql.subscribe`` response stream for one region."""
    result = subscribe(
        INSPECTION_SCHEMA,
        SUBSCRIPTION_DOCUMENT,
        context_value={"inspection_gateway": gateway},
        variable_values={"zone": zone},
    )
    if hasattr(result, "__await__"):
        result = await result
    if not hasattr(result, "__anext__"):
        raise AssertionError(f"subscription failed: {result!r}")
    return result  # type: ignore[return-value]
