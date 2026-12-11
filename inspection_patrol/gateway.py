"""Scripted simulation of the upstream GraphQL inspection service.

The gateway exposes the same shape as the real GraphQL subscription
transport: two independent subscription channels (``north``/``south``)
plus the header/detail query endpoints used while processing an event.

The script encodes the incident from the task:

* N1's first detail call blocks until the north connection is dropped;
  the retried call after reopen returns the missing detail rows;
* dropping north fails the blocked call and the north channel only;
* reopening north replays N0 (already confirmed) and unfinished N1;
* south events S1/S2 are immediately ready and are never affected by the
  north reconnect.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .model import (
    EVENT_SUBSCRIPTION,
    ConnectionLost,
    DetailRow,
    InspectionHeader,
    StreamEnvelope,
)

_ERROR_SENTINEL = object()


@dataclass
class ReadyDetails:
    """A detail endpoint call that returns immediately with prepared rows."""

    rows: list[DetailRow]


@dataclass
class BlockedDetails:
    """A detail endpoint call that blocks until failed or resolved."""

    future: asyncio.Future[list[DetailRow]] | None = field(default=None, repr=False)


DetailBehavior = ReadyDetails | BlockedDetails


class SubscriptionChannel:
    """An async iterator of stream envelopes for one subscription."""

    def __init__(self, subscription_id: str) -> None:
        self.subscription_id = subscription_id
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._error: BaseException | None = None

    def push(self, envelope: StreamEnvelope) -> None:
        self._queue.put_nowait(envelope)

    def fail(self, error: BaseException) -> None:
        self._error = error
        self._queue.put_nowait(_ERROR_SENTINEL)

    def close(self) -> None:
        self._queue.put_nowait(None)

    def __aiter__(self) -> SubscriptionChannel:
        return self

    async def __anext__(self) -> StreamEnvelope:
        item = await self._queue.get()
        if item is _ERROR_SENTINEL:
            assert self._error is not None
            raise self._error
        if item is None:
            raise StopAsyncIteration
        return item  # type: ignore[return-value]

    async def aclose(self) -> None:
        self.close()


class ScriptedInspectionGateway:
    """Deterministic, gate-controlled upstream for the patrol scenario."""

    def __init__(
        self,
        headers: Mapping[str, InspectionHeader],
        details: Mapping[str, Sequence[DetailBehavior]],
        event_subscription: Mapping[str, str] | None = None,
    ) -> None:
        self._headers = dict(headers)
        self._details: dict[str, list[DetailBehavior]] = {
            event_id: list(behaviors) for event_id, behaviors in details.items()
        }
        self._detail_calls: dict[str, int] = {event_id: 0 for event_id in self._details}
        self.event_subscription = dict(event_subscription or EVENT_SUBSCRIPTION)
        self.header_requests: list[str] = []
        self.detail_requests: list[str] = []
        self.channels: dict[str, SubscriptionChannel] = {}
        self._pending_blocked: dict[str, asyncio.Future[list[DetailRow]]] = {}

    def open_channel(
        self,
        subscription_id: str,
        event_ids: Sequence[str],
        *,
        replay: bool = False,
    ) -> SubscriptionChannel:
        channel = SubscriptionChannel(subscription_id)
        self.channels[subscription_id] = channel
        for event_id in event_ids:
            channel.push(
                StreamEnvelope(
                    subscription_id=subscription_id,
                    event_id=event_id,
                    replay=replay,
                )
            )
        return channel

    def current_channel(self, subscription_id: str) -> SubscriptionChannel | None:
        return self.channels.get(subscription_id)

    def reopen(
        self, subscription_id: str, replay_event_ids: Sequence[str]
    ) -> SubscriptionChannel:
        """Reopen a subscription and let the upstream replay its backlog."""
        return self.open_channel(subscription_id, replay_event_ids, replay=True)

    def pending_blocked_events(self) -> list[str]:
        return [
            event_id
            for event_id, future in self._pending_blocked.items()
            if not future.done()
        ]

    def resolve_blocked(self, event_id: str, rows: list[DetailRow]) -> None:
        """Resolve a currently blocked detail call with the missing rows."""
        future = self._pending_blocked.get(event_id)
        if future is not None and not future.done():
            future.set_result(list(rows))

    def drop_connection(
        self, subscription_id: str, detail: str = "simulated connection reset"
    ) -> ConnectionLost:
        """Drop one subscription only; fail its blocked calls and channel."""
        error = ConnectionLost(subscription_id, detail)
        for event_id, owner in self.event_subscription.items():
            if owner != subscription_id:
                continue
            future = self._pending_blocked.get(event_id)
            if future is not None and not future.done():
                future.set_exception(
                    ConnectionLost(subscription_id, f"{detail} (detail call)")
                )
        channel = self.channels.get(subscription_id)
        if channel is not None:
            channel.fail(
                ConnectionLost(subscription_id, f"{detail} (subscription stream)")
            )
        return error

    async def fetch_header(self, event_id: str) -> InspectionHeader:
        """Fetch an event header from the upstream GraphQL endpoint."""
        self.header_requests.append(event_id)
        await asyncio.sleep(0)
        return self._headers[event_id]

    async def fetch_details(self, event_id: str) -> list[DetailRow]:
        """Fetch detail rows; each call consumes the next scripted behavior."""
        self.detail_requests.append(event_id)
        call_index = self._detail_calls.get(event_id, 0)
        behaviors = self._details.get(event_id, [])
        if behaviors:
            behavior = behaviors[min(call_index, len(behaviors) - 1)]
        else:
            behavior = ReadyDetails([])
        self._detail_calls[event_id] = call_index + 1

        if isinstance(behavior, BlockedDetails):
            future: asyncio.Future[list[DetailRow]] = (
                asyncio.get_running_loop().create_future()
            )
            behavior.future = future
            self._pending_blocked[event_id] = future
            try:
                return await future
            finally:
                self._pending_blocked.pop(event_id, None)

        await asyncio.sleep(0)
        return list(behavior.rows)
